"""Standalone V5 inertial pointing contract. No simulator in the API process."""

import importlib.util
import json
import os
from pathlib import Path

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim import learning_attitude_core as core
from sat_sim.learning_api import Experiment, learning_router

ROOT = Path(__file__).resolve().parents[1]


def test_default_inertial_task_does_not_change_old_tasks():
    assert Experiment().steps == 10
    assert Experiment().target is None
    spec = Experiment(task="attitude")
    assert spec.target.angles() == list(core.GOAL)
    assert spec.steps == 45
    assert Experiment(task="attitude", episodes=120, steps=60).steps == 60
    assert Experiment(
        task="attitude", target=dict(roll_deg=-180, pitch_deg=90, yaw_deg=180)
    ).target.angles() == [-180, 90, 180]
    for spec in [
        dict(task="attitude", steps=10),
        dict(task="attitude", episodes=1000),
        dict(task="attitude", target=dict(pitch_deg=91)),
        dict(task="attitude", target=dict(yaw_deg=-181)),
        dict(task="attitude", target=dict(roll_deg="4")),
        dict(task="attitude", target=dict(roll_deg=float("nan"))),
        dict(task="attitude", target=dict(yaw_deg=10, unknown=5)),
        dict(task="attitude", fleet_size=2),
        dict(task="attitude", feedback_course=True),
        dict(task="dynamic", target=dict(pitch_deg=10)),
        dict(task="ppo", episodes=120),
        dict(task="joint", steps=45),
    ]:
        with pytest.raises(ValidationError):
            Experiment(**spec)


def test_shortest_rotation_and_shadow():
    s = np.array([0.3, -0.1, 0.65])
    target = np.array([s, -s / (s @ s)])
    angle, rate = core.errors(target, np.zeros((2, 3)), s)
    assert np.allclose(angle, 0, atol=1e-12)
    assert rate.tolist() == [0, 0]
    angle, rate = core.errors(np.eye(3), np.diag([np.pi / 180, 0, 0]), [0, 0, 0])
    assert np.allclose(angle, 180)
    assert rate.tolist() == pytest.approx([1, 0, 0])
    assert core.gains([0, 0]) == core.FIXED
    assert np.all(np.isfinite(core.features(np.zeros(3), np.zeros(3), np.zeros(3), 1)))
    with pytest.raises(ValueError):
        core.gains([1.01, -0.5])


def test_reward_is_mission_specific_and_time_consistent():
    def score(theta=0, spin=0, tau=0, power=0, dt=0.5, success=True):
        n = round(4 / dt)
        return core.reward_terms(
            np.full(n, theta),
            np.full(n, spin),
            np.full((n, 3), tau),
            np.full((n, 3), 0.4 + power),
            dt,
            True,
            success,
        )

    good, ok = score()
    assert ok.all() and sum(good.values()) == pytest.approx(4.85)
    fast, inside = score(0.1, 0.010001, success=False)
    assert not inside.any() and fast["damping"] < 0 and fast["terminal"] == -4
    assert score(0.1, 0.01)[1].all()
    assert score(0.10001, 0.01)[0]["holding"] < 0
    assert score(60)[0]["tracking"] < score(0.5)[0]["tracking"] < 0
    penalty, _ = score(tau=0.2, power=1)
    assert penalty["effort"] == pytest.approx(-0.36)
    assert penalty["energy"] == pytest.approx(-0.144)
    assert score(20, 0.003, 0.10, 1, dt=0.25)[0] == pytest.approx(
        score(20, 0.003, 0.10, 1)[0]
    )


def test_settling_needs_final_uninterrupted_hold_and_matched_denominator():
    def simulate(violations):
        rows = [
            dict(
                seconds=i * 0.5,
                inside=i not in violations,
                error_deg=1.0 if i in violations else 0.01,
                rate_dps=0.001,
                motor_nm=[0.1, -0.2, 0.0],
                energy_wh=0.01,
                soc=0.9,
                wheel_rad_s=[1, 2, 3],
            )
            for i in range(81)
        ]
        return dict(core.summarize(rows), score=0)

    ok = simulate([0, 39])
    timeout = simulate([0, 40])
    assert ok["first_entry_s"] == 0.5
    assert ok["settled_s"] == 20
    assert timeout["settled_s"] is None and simulate([80])["settled_s"] is None
    assert ok["torque_rms_nm"] == pytest.approx(0.05**0.5)
    assert ok["saturated_s"] == 40
    stats = core.aggregate(
        [dict(baseline=ok, learned=simulate([])), dict(baseline=timeout, learned=ok)]
    )
    assert stats["both_settled"] == 1 and stats["baseline"]["settled_count"] == 1
    assert stats["learned"]["settled_s"] == 10
    assert stats["learned"]["paired_settled_s"] == 0


def client(folder):
    app = FastAPI()
    app.include_router(learning_router(folder))
    return TestClient(app)


def test_reassessment_isolated_from_training_and_validation_seeds(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("SAT_SIM_RL_PYTHON", raising=False)
    archive = "d" * 32
    spec = dict(
        task="attitude",
        steps=45,
        seed=42,
        id=archive,
        training=[0] * 300,
        policy={"format": core.FORMAT},
    )
    (tmp_path / (archive + ".json")).write_text(json.dumps(spec), encoding="utf8")
    api = client(tmp_path)
    endpoint = "/learning-v5/archives/" + archive + "/evaluate"
    for value in (
        dict(seed=342),
        dict(seed=42),
        dict(seed=1044),
        dict(seed=42000, samples=[42000, 1043]),
        dict(seed=42000, comparison="centralized"),
        dict(seed=42000, with_solver=True),
        dict(seed=42000, target=dict(roll_deg=12)),
    ):
        assert api.post(endpoint, json=value).status_code == 422
    assert api.post(endpoint, json={"seed": 9000}).status_code == 503


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="requires isolated BSK-RL"
)
def test_native_attitude_export_and_frozen_replay(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "attitude_audit", ROOT / "scripts/validate_v5_attitude.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    api = client(tmp_path)
    res = api.post(
        "/learning-v5",
        json=dict(
            task="attitude",
            seed=201,
            episodes=4,
            steps=30,
            target=dict(roll_deg=-32, pitch_deg=14, yaw_deg=27),
        ),
    )
    assert res.status_code == 200, res.text[:200]
    trained = res.json()
    assert len(module.audit(trained)) == 20
    assert trained["policy"]["episodes"] == 4
    assert trained["mission"]["target_deg"] == [-32, 14, 27]
    key = trained["id"]
    path = "/learning-v5/archives/"
    trials = []
    for _ in range(2):
        res = api.post(
            path + key + "/evaluate", json=dict(seed=4444, samples=[4444, 7080])
        )
        assert res.status_code == 200, res.text[:200]
        data = res.json()
        assert data == api.get(path + data["id"]).json()
        assert len(module.audit(data, trained)) == 4
        assert data["policy_source"] == key
        assert data["policy"] == trained["policy"]
        trials.append(data["learned"])
    assert trials[0] == trials[1]
    data["learned"]["frames"][10]["motor_nm"][0] += 0.01
    with pytest.raises(ValueError, match="torque"):
        module.audit(data, trained)
