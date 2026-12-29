"""RL-A handover charging, frozen paired evaluation and trace fidelity."""

import copy
import math
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim import learning_momentum_core as cfg
from sat_sim.learning_api import MomentumTraining, learning_router
from scripts.validate_v5_momentum import audit, audit_run, verify_contract
from scripts.validate_v5_switching import paired
from scripts.validate_v5_switching_history import compare_trace


def test_cost_mode_requires_two_installed_actuators_and_finite_weight():
    params = dict(seed=606, targets=[{}])
    with pytest.raises(ValidationError):
        MomentumTraining(**params, handover_cost=1.0)
    for invalid in (0, -1, 11, True, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            MomentumTraining(**params, autonomous_switching=True, handover_cost=invalid)
    assert cfg.branches(True, switching=True, cost=True) == (
        "cmg_cadence",
        "cmg_rla",
        "cmg_cost",
    )
    for active, angle, expected in (
        (-1, 24.999, False),
        (-1, 25.001, True),
        (1, 5.001, True),
        (1, 4.999, False),
    ):
        current = [2 * math.tan(math.radians(angle) / 4), 0, 0]
        assert cfg.cadence_request([0, active], current) is expected


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_fresh_and_existing_reference_cost_replay(tmp_path):
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    client = TestClient(app)
    route = "/learning-v5"
    slew = dict(roll_deg=0, pitch_deg=0, yaw_deg=110)
    options = dict(
        steps=30, adaptive_slew=True, steering_reserve=True, wheel_profile="normal"
    )
    spec = options | dict(
        seed=106, episodes=4, targets=[slew], autonomous_switching=True
    )
    actual = spec | dict(handover_cost=2.0)

    def post(body, path="/momentum"):
        response = client.post(route + path, json=body)
        assert response.status_code == 200, response.text[:250]
        return response.json()

    fresh = post(actual)
    original = post(spec)
    cached = post(actual)
    assert fresh["reference"]["id"] is None
    assert cached["reference"]["id"] == original["id"]
    assert (
        cached["reference"]["policy"]
        == fresh["reference"]["policy"]
        == original["policy"]
    )
    assert cached["policy"] == fresh["policy"]
    assert cached["training_handovers"] == fresh["training_handovers"]
    assert cached["training_handovers"][0] >= 1
    assert cached["policy"]["layers"] != original["policy"]["layers"]
    assert cached["policy"]["format"] == cfg.COST_FORMAT
    assert cached["policy"]["mission"]["handover_cost"] == cfg.cost_contract(2)

    def original_trace(record):
        path = route + f"/archives/{record['id']}/momentum/106/cmg_rla"
        response = client.get(path)
        assert response.status_code == 200
        return response.json()

    rescored, prior = original_trace(cached), original_trace(original)
    compare_trace(rescored, prior)
    changed = copy.deepcopy(rescored)
    changed["frames"][20]["cmg_active"] = not prior["frames"][20]["cmg_active"]
    with pytest.raises(ValueError, match="reference raw frames changed"):
        compare_trace(changed, prior)
    changed = copy.deepcopy(rescored)
    changed["actions"][0]["request_cmg"] = not prior["actions"][0]["request_cmg"]
    with pytest.raises(ValueError, match="reference action changed"):
        compare_trace(changed, prior)
    endpoint = "/archives/" + cached["id"] + "/momentum"
    assert (
        client.post(route + endpoint, json=options | dict(seed=110)).status_code == 422
    )
    assert (
        client.post(
            route + endpoint, json=options | dict(seed=111, handover_cost=1)
        ).status_code
        == 422
    )
    report = post(
        options
        | dict(
            seed=701,
            samples=[701, 702],
            targets=[slew, dict(slew, yaw_deg=90)],
            rest_s=12,
        ),
        endpoint,
    )
    for k in ("reference", "policy", "training", "training_handovers"):
        assert report[k] == cached[k]
    for train in (fresh, cached):
        audit(tmp_path / (train["id"] + ".zip"), strict=True)
    stats, rows, legs, events = paired([tmp_path / (report["id"] + ".zip")])
    assert len(rows) == 6 and len(legs) == 18
    assert {r["branch"] for r in stats} == set(cfg.COST_BRANCHES)
    assert len({r["matched_legs"] for r in stats}) == 1
    assert len(events) == sum(r["switch_count"] for r in rows)
    assert all(r["handover"] == -2 for r in events)
    changed = copy.deepcopy(report)
    changed["reference"]["policy"]["layers"][0]["bias"][0] += 0.01
    with pytest.raises(ValueError, match="original RL-A"):
        verify_contract(changed, tmp_path, strict=True)
    changed = copy.deepcopy(report)
    changed["training_handovers"][0] -= 1
    with pytest.raises(ValueError, match="first rollout handover charge"):
        verify_contract(changed, tmp_path, strict=True)
    for k in cfg.COST_BRANCHES:
        summary = report["cases"][0][k]
        trace = client.get(f"{route}/archives/{report['id']}/momentum/701/{k}").json()
        assert (
            trace["frames"][1]["cmg_requested"] and not trace["frames"][1]["cmg_active"]
        )
        assert trace["frames"][20]["cmg_switch"] == "slew"
        assert [a["terms"]["handover"] for a in trace["actions"][:3]] == [0, 0, -2]
        assert ("cmg_probability" in trace["actions"][0]) is (k != "cmg_cadence")
        assert summary["switch_penalty"] == 2 * sum(
            bool(f["cmg_switch"]) for f in trace["frames"]
        )
        assert summary["score_before_cost"] == pytest.approx(
            summary["score"] + summary["switch_penalty"]
        )
        for tamper in ("request", "switch", "charge"):
            bad = copy.deepcopy(trace)
            if tamper == "request":
                bad["actions"][0]["request_cmg"] = False
            elif tamper == "switch":
                bad["frames"][20]["cmg_switch"] = None
            else:
                # Same total, but the blocked request is incorrectly charged.
                bad["actions"][0]["terms"]["handover"] = -2
                bad["actions"][2]["terms"]["handover"] = 0
            with pytest.raises(ValueError):
                audit_run(report, report["cases"][0], k, bad)
    assert (
        client.get(
            f"{route}/archives/{report['id']}/momentum/701/cmg_projected"
        ).status_code
        == 404
    )
