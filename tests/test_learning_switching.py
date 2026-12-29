"""RL-A model identity, guarded handover and independent native replay."""

import copy
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim import learning_momentum_api as api, learning_momentum_core as cfg
from sat_sim.learning_api import MomentumRepeat, MomentumTraining, learning_router
from scripts.validate_v5_momentum import audit, audit_run, verify_contract
from scripts.validate_v5_switching import paired, summarize


def test_selector_excludes_allocation_and_freezes_governance():
    training = dict(seed=100, targets=[{}], autonomous_switching=True)
    for changes in (dict(include_cmg=False), dict(joint_allocation=True)):
        with pytest.raises(HTTPException):
            api.inputs(MomentumTraining(**training, **changes), None)
    with pytest.raises(ValidationError):
        MomentumTraining(**(training | dict(autonomous_switching=1)))
    spec = MomentumTraining(**training, adaptive_slew=True, steering_reserve=True)
    settings = api.inputs(spec, None)["settings"]
    assert not settings["mixed_platforms"]
    source = dict(
        task="momentum",
        id="abc",
        settings=settings,
        training_seed=100,
        policy=dict(format=cfg.SWITCH_FORMAT),
        training=[],
    )
    params = dict(seed=201, adaptive_slew=True, steering_reserve=True)
    assert api.inputs(MomentumRepeat(**params), source)["samples"] == [201]
    for changes in (
        dict(seed=100),
        dict(seed=100 + spec.episodes),
        dict(samples=[201, 102]),
        dict(include_cmg=False, adaptive_slew=False, steering_reserve=False),
        dict(steering_reserve=False),
        dict(governed=False, adaptive_slew=False, steering_reserve=False),
        dict(brake_wheels=True),
        dict(cruise_steering=True),
    ):
        with pytest.raises(HTTPException):
            api.inputs(MomentumRepeat(**(params | changes)), source)
    with pytest.raises(HTTPException):
        api.inputs(
            MomentumRepeat(**params), source | dict(policy=dict(format=cfg.FORMAT))
        )
    assert cfg.branches(True, False, True) == ("cmg_projected", "cmg_rla")
    assert "cmg_rla" not in cfg.branches(True, True)


def test_observation_is_local_and_dwell_is_not_a_decision_counter():
    a = SimpleNamespace(h=np.array([0.0, 3.0, 4.0]), active=True, last_switch=10.0)
    state = cfg.ac.features([0.01, 0, 0], [-0.012, 0, 0], [-20, 5, 10], 0.625)
    x = cfg.switch_observation(state, a, 16.0)
    assert x.dtype == np.float32
    np.testing.assert_allclose(
        x[1:], [1, 0.2, 0.2, 20 / cfg.OMEGA_MAX, 5 / 17, 0.625, 0.4]
    )
    assert cfg.switch_observation(state, a, 20.0)[-1] == 0


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_native_selector_cancels_superseded_requests_even_above_enter_angle():
    # Force contradictory commands. A threshold fallback at 10 s or a stale
    # pending command at 22.5 s would both change the handover history.
    subprocess.run(
        [os.environ["SAT_SIM_RL_PYTHON"], "-"],
        cwd=Path(__file__).resolve().parents[1],
        input="""
import sys
sys.path[:0] = ["src/sat_sim", "src"]
from learning_momentum_native import MomentumEnv
from learning_attitude_robust_core import DEFAULTS

env=MomentumEnv([[0, 0, 150]],30,1,6105,DEFAULTS,"normal",switching=True)
env.adaptive_slew = env.steering_reserve = True
env.handover_cost = 2.0
try:
    env.reset(options=dict(record=True,case_seed=711272))
    for choice in (1,1,0,1,0,1,0):
        env.step(choice)
    frames = env.frames
    # Neither the canceled request at 8 s nor the intervening blocked request is charged.
    assert [a["terms"]["handover"] for a in env.actions] == [0, 0, 0, -2, 0, 0, -2]
    assert all(f["measured_error_deg"] > 25 for f in frames)
    assert frames[20]["seconds"] == 10 and not frames[20]["cmg_active"]
    assert frames[45]["seconds"] == 22.5 and frames[45]["cmg_active"]
    assert [(f["seconds"],f["cmg_active"]) for f in frames if f["cmg_switch"]] == [
        (12.5, True), (24.5, False)
    ]
finally:
    env.close()
""",
        text=True,
        check=True,
        timeout=120,
    )


def test_paired_times_use_the_same_slew_and_penalize_unreached_goals():
    base = dict(origin="a", seed=901)
    rows = [
        dict(
            base,
            branch=k,
            leg_count=4,
            success=0,
            passed=2,
            stopped=0,
            samples=480,
            score=6,
            peak_rpm=180,
            speed_saturated_s=0,
            gimbal_peak_rad_s=0.1,
            gimbal_over_s=0,
            switch_count=2,
            total_wh=0.4,
        )
        for k in cfg.SWITCH_BRANCHES
    ]
    legs = [
        dict(base, branch=k, kind="slew", stage=j, settled_s=v)
        for k, t in zip(
            cfg.SWITCH_BRANCHES, ((21, None, 70), (None, 32, 72)), strict=True
        )
        for j, v in enumerate(t)
    ]
    reports = list(summarize(rows, legs))
    assert all(row["percent"] == 50 and row["matched_legs"] == 1 for row in reports)
    assert [row["matched_settle_s"] for row in reports] == [70, 72]
    with pytest.raises(ValueError):
        list(summarize(rows + rows, legs))
    with pytest.raises(ValueError):
        list(summarize(rows[:1], legs))


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_categorical_training_transfer_and_corruption(tmp_path):
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    client = TestClient(app)
    route = "/learning-v5"
    slew = dict(roll_deg=0, pitch_deg=0, yaw_deg=110)
    options = dict(
        steps=30, adaptive_slew=True, steering_reserve=True, wheel_profile="normal"
    )
    res = client.post(
        route + "/momentum",
        json=options
        | dict(seed=106, episodes=4, targets=[slew], autonomous_switching=True),
    )
    assert res.status_code == 200, res.text[:250]
    original = res.json()
    actor = original["policy"]
    assert actor["format"] == cfg.SWITCH_FORMAT
    assert actor["ppo_steps"] == 120 and actor["ppo_actor_change_l2"] > 0
    entry = route + "/archives/" + original["id"] + "/momentum"
    assert client.post(entry, json=options | dict(seed=107)).status_code == 422
    res = client.post(
        entry,
        json=options
        | dict(
            seed=2027,
            samples=[2027, 2028],
            targets=[slew, dict(roll_deg=10, pitch_deg=10, yaw_deg=100)],
            rest_s=12,
        ),
    )
    assert res.status_code == 200, res.text[:250]
    report = res.json()
    assert report["policy"] == actor and report["policy_source"] == original["id"]
    assert report["mission"]["switching"] == cfg.SWITCHING
    assert report["cmg"] == original["cmg"]
    assert all(
        arc["autonomous_switching"] for arc in client.get(route + "/archives").json()
    )
    audit(tmp_path / (original["id"] + ".zip"), strict=True)
    path = tmp_path / (report["id"] + ".zip")
    stats, records, stages, switches = paired([path])
    assert len(records) == 4 and len(stages) == 12 and len(stats) == 2
    assert len(switches) == sum(r["switch_count"] for r in records)
    assert all(r["scheduled"] == 4 and r["unique_seeds"] == 2 for r in stats)
    assert all(r["effective_s"] >= r["latest_decision_s"] for r in switches)
    assert all(
        r["same_state_disagreements"] <= r["selector_decisions"]
        for r in records
        if r["branch"] == "cmg_rla"
    )
    with pytest.raises(ValueError, match="duplicate assessment"):
        paired([path, path])
    frame_url = route + "/archives/" + report["id"] + "/momentum/2027/"
    assert client.get(frame_url + "cmg_joint").status_code == 404
    trace, baseline = [
        client.get(frame_url + k).json() for k in ("cmg_rla", "cmg_projected")
    ]
    for run in (trace, baseline):
        assert run["frames"][1]["cmg_requested"] and not run["frames"][1]["cmg_active"]
        events = [f["seconds"] for f in run["frames"] if f["cmg_switch"]]
        assert events[0] == 10 and all(t - s >= 10 for s, t in zip(events, events[1:]))
    assert "cmg_probability" not in baseline["actions"][0]
    for collection, i, k, value in (
        ("frames", 19, "cmg_active", True),
        ("frames", 23, "cmg_requested", False),
        ("frames", 20, "cmg_hold_remaining_s", 0.0),
        ("frames", 20, "cmg_switch", None),
        ("actions", 0, "request_cmg", False),
        ("actions", 0, "cmg_probability", -1.0),
        ("actions", 30, "selector_input", [0.0] * 8),
        ("actions", 1, "reward", 1e6),
    ):
        bad = copy.deepcopy(trace)
        assert bad[collection][i][k] != value
        bad[collection][i][k] = value
        with pytest.raises(ValueError):
            audit_run(report, report["cases"][0], "cmg_rla", bad)
    bad = copy.deepcopy(report)
    bad["mission"]["switching"]["minimum_hold_s"] = 1
    with pytest.raises(ValueError):
        verify_contract(bad, tmp_path, strict=True)
