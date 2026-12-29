"""Robust attitude controls are isolated from mission scheduling and ideal slews."""

import json
import math
import os

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim import learning_attitude_robust_core as robust
from sat_sim.learning_api import Experiment, learning_router
from scripts.validate_v5_robust_attitude import audit, body_dynamics


def client(folder):
    app = FastAPI()
    app.include_router(learning_router(folder))
    return TestClient(app)


def test_robust_task_limits_and_scope():
    default = Experiment(task=robust.TASK)
    assert default.steps == 45 and default.uncertainty.model_dump() == robust.DEFAULTS
    assert default.target.angles() == [60.0, 10.0, -15.0]
    for task in ("attitude", "pointing", "dynamic", "distributed"):
        with pytest.raises(ValidationError):
            Experiment(task=task, uncertainty=robust.DEFAULTS)
        with pytest.raises(ValidationError):
            Experiment(task=task, wheel_profile="preloaded")
    for params in (
        dict(gyro_sigma_dps=-0.001),
        dict(attitude_sigma_deg=float("nan")),
        dict(disturbance_mnm=11.0),
        dict(maxWheelSpeed=9000),
    ):
        with pytest.raises(ValidationError):
            Experiment(task=robust.TASK, uncertainty=params)
    with pytest.raises(ValidationError):
        Experiment(task=robust.TASK, episodes=1000)


def test_seeded_disturbances_are_exogenous_and_bounded():
    first = robust.environment(27, 361, 0.5, robust.DEFAULTS)
    second = robust.environment(27, 361, 0.5, robust.DEFAULTS)
    other = robust.environment(37, 361, 0.5, robust.DEFAULTS)
    for a, b, c in zip(first, second, other, strict=True):
        assert np.array_equal(a, b)
        assert not np.array_equal(a, c)
    assert np.linalg.norm(first[2], axis=1).max() <= 0.001
    quiet = robust.environment(27, 361, 0.5, dict.fromkeys(robust.DEFAULTS, 0))
    assert not np.any(quiet)
    no_gyro = robust.environment(27, 361, 0.5, dict(robust.DEFAULTS, gyro_sigma_dps=0))
    assert not no_gyro[1].any()
    assert np.array_equal(first[0], no_gyro[0]) and np.array_equal(first[2], no_gyro[2])


def test_outgoing_torque_and_braking_are_not_confused_with_overspeed():
    inertia = np.full(3, 50 / (200 * math.pi))
    speed = np.array([5999.0, -5999.0, 0.0]) / robust.RPM
    safe, flags = robust.protect(
        np.array([2.0, -0.19, 1.0]), speed, inertia, 0.5, 200 * math.pi
    )
    assert flags.tolist() == [True, True, False]
    assert safe[2] == 0.2
    np.testing.assert_allclose(
        (speed + safe * 0.5 / inertia) * robust.RPM, [5999.5, -5999.5, 12.0]
    )
    brake, flags = robust.protect(
        np.array([-0.18, 0.19, -0.2]), speed, inertia, 0.5, 200 * math.pi
    )
    assert not flags.any()
    np.testing.assert_allclose(brake, [-0.18, 0.19, -0.2])
    # Count one intervention window even when several wheels are protected.
    f = dict(wheel_rad_s=speed.tolist(), speed_limited=[False] * 3)
    stats = robust.wheel_metrics(
        [f, dict(f, speed_limited=[True, True, False])], 200 * math.pi, 0.5
    )
    assert stats["guard_axis_s"] == [0.5, 0.5, 0] and stats["guard_s"] == 0.5
    assert stats["speed_saturated_s"] == 0


def test_independent_rotation_audit_distinguishes_load_and_motor_timestamps():
    # Single-axis slew from rest. The two unintegrated endpoints deliberately
    # contain different torques, so a one-frame shift cannot pass this check.
    inertia = 330 / 12 * (1.38**2 + 1.04**2) - 50 / (200 * math.pi)
    alpha = (0.02 - 0.01) / inertia
    wheel = np.zeros((2, 3))
    omega, sigma = wheel.copy(), wheel.copy()
    omega[1, 0] = alpha * 0.5
    sigma[1, 0] = math.tan(0.5 * alpha * 0.5**2 / 4)
    motor = np.array([[0.01, 0, 0], [0, 0, 0]])
    external = np.array([[0, 0, 0], [0.02, 0, 0]])
    body_dynamics(sigma, omega, wheel, motor, external)
    for command, load in ((motor[::-1], external), (motor, external[::-1])):
        with pytest.raises(ValueError, match="body angular impulse"):
            body_dynamics(sigma, omega, wheel, command, load)
    with pytest.raises(ValueError, match="integrated orientation"):
        body_dynamics(sigma * 0, omega, wheel, motor, external)


def test_schedule_uses_measured_error_and_momentum():
    state = np.zeros(13)
    state[0] = 0.5
    steady = robust.gain_command(state, np.zeros(2))
    state[6] = -5850 / robust.RPM / 80
    high = robust.gain_command(state, np.zeros(2))
    assert high[0] < steady[0]
    state[0] = 0
    assert robust.gain_command(state, np.zeros(2))[0] > steady[0]
    for value in (-1, 1):
        assert np.max(abs(robust.gain_command(state, np.full(2, value)))) <= 1


def test_robust_reevaluation_rejects_training_tuning_and_changed_environments(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("SAT_SIM_RL_PYTHON", raising=False)
    key = "c" * 32
    archive = dict(
        id=key,
        task=robust.TASK,
        seed=2026,
        steps=45,
        training=[0] * 300,
        policy={"format": robust.FORMAT},
    )
    (tmp_path / (key + ".json")).write_text(json.dumps(archive), encoding="utf8")
    api = client(tmp_path)
    url = f"/learning-v5/archives/{key}/evaluate"
    for message in (
        dict(seed=43),
        dict(seed=2027),
        dict(seed=3028),
        dict(seed=90000, samples=[90000, 54]),
        dict(seed=90000, wheel_profile="invalid"),
        dict(seed=90000, uncertainty=dict(gyro_sigma_dps=0.0)),
    ):
        assert api.post(url, json=message).status_code == 422
    assert (
        api.post(url, json=dict(seed=90000, wheel_profile="preloaded")).status_code
        == 503
    )


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_native_robust_and_ideal_actuator_replay(tmp_path):
    api = client(tmp_path)
    spec = dict(
        seed=921,
        episodes=4,
        steps=30,
        target=dict(roll_deg=50.0, pitch_deg=5.0, yaw_deg=-9.0),
    )
    run = api.post("/learning-v5", json=dict(spec, task="attitude"))
    assert run.status_code == 200, run.text[:210]
    ideal = run.json()
    quiet = dict.fromkeys(robust.DEFAULTS, 0.0)
    run = api.post("/learning-v5", json=dict(spec, task=robust.TASK, uncertainty=quiet))
    assert run.status_code == 200, run.text[:210]
    source = run.json()
    assert source["policy"]["reference"]["policy"] == ideal["policy"]
    assert len(audit(source, nominal=ideal)) == 40
    # The same ideal actor should still reproduce its original physical response.
    for a, b in zip(
        ideal["learned"]["frames"], source["nominal"]["frames"], strict=True
    ):
        for field in (
            "error_deg",
            "omega_rad_s",
            "wheel_rad_s",
            "motor_nm",
            "energy_wh",
        ):
            np.testing.assert_allclose(a[field], b[field], atol=1e-8)
    url = "/learning-v5/archives/" + source["id"] + "/evaluate"
    run = api.post(
        url, json=dict(seed=44601, samples=[44601, 44602], wheel_profile="preloaded")
    )
    assert run.status_code == 200, run.text[:210]
    data = run.json()
    assert data == api.get("/learning-v5/archives/" + data["id"]).json()
    assert len(audit(data, source, ideal)) == 8
    assert data["baseline"]["guard_s"] > 0
    assert 0 < data["baseline"]["speed_margin_rpm"] < 1
    assert data["policy"] == source["policy"]
    for key in ("request_nm", "measured_omega_rad_s", "disturbance_nm", "motor_nm"):
        frame = data["learned"]["frames"][4]
        frame[key][0] += 0.001
        with pytest.raises(ValueError):
            audit(data, source, ideal)
        frame[key][0] -= 0.001
