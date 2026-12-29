"""RL-A reward attribution and immutable four-policy comparison."""

import copy
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim import learning_momentum_core as cfg
from sat_sim.learning_api import MomentumTraining, learning_router
from sat_sim.learning_momentum_api import verify_dynamic
from scripts.validate_v5_momentum import audit, audit_run, verify_contract
from scripts.validate_v5_switching import paired
from scripts.replay_v5_switching_omissions import classify, omit
from scripts.validate_v5_switching_benefit import compare_trace


def test_dynamic_grant_accounting():
    for bad in ({}, {"autonomous_switching": True}, {"handover_cost": 2}):
        with pytest.raises(ValidationError):
            MomentumTraining(seed=205, targets=[{}], dynamic_cost=True, **bad)
    with pytest.raises(ValueError):
        cfg.branches(True, switching=True, dynamic=True)
    policy = cfg.dynamic_contract(
        2, dict(attitude_sigma_deg=0.012, gyro_sigma_dps=0.002)
    )

    def charge(event, t, active, angle, rate=0):
        return cfg.charge_handover(policy, event, 0, t, active, angle, rate)

    start = charge(None, 10, True, 96)
    assert start["kind"] == "necessary" and start["penalty"] == 0
    fine = charge(start, 35, False, 4, 0.2)
    assert fine["kind"] == "necessary" and fine["penalty"] == 0
    mid = charge(None, 10, True, 15)
    assert mid["penalty"] == 0.5 and mid["kind"] == "partial"
    slow = charge(mid, 20, False, 12)
    assert slow["kind"] == "partial" and 0 < slow["progress"] < 1
    for angle, rate in [(14.96, 0), (3, 2)]:
        waste = charge(mid, 20, False, angle, rate)
        assert waste["kind"] == "low_return" and waste["penalty"] >= 2
    with pytest.raises(ValueError):
        charge(start, 19.5, False, 6)
    with pytest.raises(ValueError):
        charge(start, 20, True, 6)
    assert cfg.same_reference([2, 0, 0], [-0.5, 0, 0])
    assert not cfg.same_reference([2, 0, 0], [0, 0, 0])


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_dynamic_paired_native_experiment(tmp_path):
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    client = TestClient(app)
    options = dict(
        steps=30, adaptive_slew=True, steering_reserve=True, wheel_profile="normal"
    )
    slew = dict(roll_deg=0, pitch_deg=0, yaw_deg=120)
    original = options | dict(
        seed=111, episodes=4, targets=[slew], autonomous_switching=True
    )
    fixed = original | dict(handover_cost=2.0)
    dynamic = fixed | dict(dynamic_cost=True)

    def post(body, path="/momentum", code=200):
        r = client.post("/learning-v5" + path, json=body)
        assert r.status_code == code, r.text[:250]
        return r.json()

    fresh = post(dynamic)
    assert fresh["reference"]["id"] is None and fresh["fixed_reference"]["id"] is None
    ref = post(original)
    flat = post(fixed)
    trained = post(dynamic)
    assert trained["reference"]["id"] == ref["id"]
    assert trained["fixed_reference"]["id"] == flat["id"]
    assert trained["policy"]["format"] == cfg.DYNAMIC_FORMAT
    for k in ("policy", "training", "training_handovers", "training_events"):
        assert fresh[k] == trained[k]
    endpoint = "/archives/" + trained["id"] + "/momentum"
    post(options | dict(seed=115), endpoint, 422)
    post(options | dict(seed=256, dynamic_cost=False), endpoint, 422)
    result = post(
        options | dict(seed=260, targets=[slew, dict(slew, yaw_deg=96)], rest_s=12),
        endpoint,
    )
    for k in (
        "policy",
        "training",
        "training_handovers",
        "training_events",
        "reference",
        "fixed_reference",
    ):
        assert result[k] == trained[k]
    assert set(result["evaluation"]) == {"count", *cfg.DYNAMIC_BRANCHES}
    for training in (fresh, trained):
        audit(tmp_path / (training["id"] + ".zip"), strict=True)
    stats, rows, legs, events = paired([tmp_path / (result["id"] + ".zip")])
    assert len(stats) == len(rows) == 4 and len(legs) == 12
    assert len(events) == sum(r["switch_count"] for r in rows)
    assert all(e["handover"] == -e["penalty"] for e in events)
    for field in ("training_events", "fixed_reference"):
        changed = copy.deepcopy(result)
        if field == "training_events":
            changed[field][-1][0]["penalty"] += 0.05
            with pytest.raises(ValueError, match="handover benefit"):
                verify_dynamic(changed, changed["settings"])
        else:
            changed[field]["policy"]["layers"][0]["bias"][0] += 0.05
        with pytest.raises(ValueError):
            verify_contract(changed, tmp_path, strict=True)
    for branch in cfg.COST_BRANCHES:

        def get_trace(record):
            return client.get(
                f"/learning-v5/archives/{record['id']}/momentum/111/{branch}"
            ).json()

        now, before = get_trace(trained), get_trace(flat)
        compare_trace(now, before)
        now["actions"][1]["request_cmg"] = False
        with pytest.raises(ValueError, match="reference decisions"):
            compare_trace(now, before)
    for branch in cfg.DYNAMIC_BRANCHES:
        trace = client.get(
            f"/learning-v5/archives/{result['id']}/momentum/260/{branch}"
        ).json()
        actions = trace["actions"]
        assert all("handover" not in a for a in actions[:2])
        assert actions[2]["handover"]["seconds"] == 10.0
        assert actions[2]["handover"]["kind"] == "necessary"
        summary = result["cases"][0][branch]
        assert summary["switch_count"] == sum(
            summary[k + "_count"] for k in ("necessary", "partial", "low_return")
        )
        assert sum(
            a.get("handover", {}).get("penalty", 0) for a in actions
        ) == pytest.approx(summary["switch_penalty"])
        assert len(actions) == 63
        for tamper in ("time", "measurement", "kind", "penalty", "step"):
            bad = copy.deepcopy(trace)
            a = bad["actions"]
            event = a[2]["handover"]
            if tamper == "time":
                event["seconds"] = 9.5
            elif tamper == "measurement":
                event["measured_error_deg"] += 0.002
            elif tamper == "kind":
                event["kind"] = "low_return"
            elif tamper == "penalty":
                event["penalty"] += 0.1
            else:
                a[1]["handover"] = a[2].pop("handover")
            with pytest.raises(ValueError):
                audit_run(result, result["cases"][0], branch, bad)
        assert all(
            a["handover"]["previous_s"] is None
            for a in actions
            if a.get("handover", {}).get("cmg")
            and a["stage"] == 1
            and a["seconds"] == 120
        )
    altered = copy.deepcopy(result)
    altered["fixed_reference"]["policy"]["mission"]["handover_cost"]["points"] = 5

    with pytest.raises(ValueError):
        verify_dynamic(altered, altered["settings"])


def test_omit_only_the_requested_excursion_and_do_not_label_savings_as_waste():
    trace = dict(
        frames=[dict(cmg_active=i >= 20 and i < 40) for i in range(50)],
        actions=[dict(request_cmg=x) for x in [True] * 4 + [False, False, True]],
    )
    assert omit(trace, 20, 40, 7) == [True, True, False, False, False, False, True]

    def outcome(t, e):
        return dict(settled_s=t, wh=e)

    observed = outcome(40, 1)
    assert classify(observed, outcome(40, 1.00005)) == "beneficial"
    assert classify(observed, outcome(39, 0.999)) == "no_advantage"
    assert classify(observed, outcome(41, 0.999)) == "tradeoff"
    assert classify(observed, outcome(None, 0.5)) == "required"
    assert classify(outcome(None, 0.4), outcome(None, 0.5)) == "unresolved"
