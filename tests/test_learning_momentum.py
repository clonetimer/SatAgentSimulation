"""V5 multi-slew controls, isolated from the original slew and mission endpoints."""

import copy
import json
import os
import zipfile

import numpy as np
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim import learning_momentum_core as cfg
from sat_sim import learning_momentum_api as store
from sat_sim.learning_api import (
    Experiment,
    MomentumRepeat,
    MomentumTraining,
    learning_router,
)
from scripts.validate_v5_momentum import audit, audit_run, aggregate, dyn


def client(root):
    app = FastAPI()
    app.include_router(learning_router(root))
    return TestClient(app)


def test_brake_envelope_matches_per_axis_stopping_distance():
    from scripts.validate_v5_momentum import brake_envelope

    rng = np.random.default_rng(314159)
    n = 256
    errors = rng.normal(size=(n, 3))
    errors /= np.linalg.norm(errors, axis=1, keepdims=True)
    errors *= np.geomspace(1e-7, 1, n)[:, None]
    errors[:4] = [[0, 0, 0], [1, 0, 0], [0, -1, 0], [0, 0, 1]]
    h = rng.uniform(-50, 50, (n, 3))
    h[:4] = [[0, 0, 0], [50, 0, 0], [50, 0, 0], [0, 0, 0]]
    k_over_p = rng.uniform(0.09, 0.65, n)
    limits = [
        cfg.wheel_brake_scale(e, -e * ratio, transport, dyn.LOCKED_INERTIA)
        for e, ratio, transport in zip(errors, k_over_p, h, strict=True)
    ]
    np.testing.assert_allclose(limits, brake_envelope(errors, k_over_p, h), atol=1e-10)
    assert limits[0] == 1 and all(0 < scale <= 1 for scale in limits)
    assert limits[2] * k_over_p[2] == pytest.approx(0.186 / 50)
    assert limits[3] < 1
    with pytest.raises(ValidationError):
        MomentumRepeat(seed=30, governed=False, brake_wheels=True)
    with pytest.raises(ValidationError):
        MomentumTraining(seed=30, brake_wheels=True)


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_brake_reassessment_keeps_cmg_and_training_identical(tmp_path):
    from scripts.validate_v5_momentum import verify_contract

    api = client(tmp_path)
    base = "/learning-v5/archives/"
    params = dict(steps=45, wheel_profile="normal", adaptive_slew=True)
    source = api.post(
        "/learning-v5/momentum",
        json=params
        | dict(
            seed=126, episodes=4, targets=[dict(roll_deg=0, pitch_deg=0, yaw_deg=180)]
        ),
    )
    assert source.status_code == 200, source.text[:250]
    original = source.json()
    previous = original["id"]
    traces = []
    for brake in (True, False):
        reply = api.post(
            base + previous + "/momentum",
            json=params | dict(seed=312672, brake_wheels=brake),
        )
        assert reply.status_code == 200, reply.text[:250]
        data = reply.json()
        previous = data["id"]
        assert data["policy"] == original["policy"]
        assert data["policy_source"] == original["id"]
        assert data["mission"].get("wheel_brake") == (
            cfg.WHEEL_BRAKE if brake else None
        )
        assert "wheel_brake" not in data["policy"]["mission"]
        audit(tmp_path / (previous + ".zip"), strict=True)
        traces.append(data["cases"][0])
        history = {r["id"]: r for r in api.get("/learning-v5/archives").json()}
        assert history[previous]["brake_wheels"] is brake
        if brake:
            altered = copy.deepcopy(data)
            altered["mission"]["wheel_brake"]["response_s"] = 0
            with pytest.raises(ValueError, match="wheel-only braking"):
                verify_contract(altered, tmp_path, strict=True)
    for key in ("case", *cfg.HYBRID):
        assert traces[0][key] == traces[1][key]
    assert (
        traces[0]["learned"]["rate_limited_s"] > traces[1]["learned"]["rate_limited_s"]
    )
    assert traces[0]["learned"]["peak_rpm"] < traces[1]["learned"]["peak_rpm"]
    assert traces[0]["learned"]["passed"] == 1


def test_cruise_steering_stays_in_null_space_and_disengages():
    from sat_sim import learning_cmg_steering as law

    good = dict(
        seed=64000, cruise_steering=True, adaptive_slew=True, steering_reserve=True
    )
    MomentumRepeat(**good)
    for bad in ["governed", "include_cmg", "adaptive_slew", "steering_reserve"]:
        with pytest.raises(ValidationError):
            MomentumRepeat(**(good | {bad: False}))
    with pytest.raises(ValidationError):
        MomentumTraining(**good, targets=[dict(roll_deg=0, pitch_deg=0, yaw_deg=90)])
    rng = np.random.default_rng(222)
    peak = 0
    count = 0
    for _ in range(72):
        angles = rng.uniform(-0.12, 0.12, 4)
        rotor, tangent = dyn.components(angles)
        moment = np.full(4, 10.0)
        axis = rng.normal(size=3)
        p = dict(
            error=0.75 * axis / np.linalg.norm(axis),
            elapsed=12.0,
            angles=angles,
            rates=np.zeros(4),
            spin=rotor,
            tangent=tangent,
            momentum=moment,
            cluster_h=moment @ rotor,
            wheel_h=np.zeros(3),
            demand=np.zeros(4),
            dt=dyn.DT,
            gimbal_inertia=dyn.JG,
        )
        shift, extra = law.cruise_adjustment(**p)
        np.testing.assert_allclose((moment * shift) @ tangent, np.zeros(3), atol=1e-12)
        assert np.linalg.norm(shift) <= 0.06 + 1e-10
        assert max(abs(shift)) * dyn.JG / dyn.DT <= 0.012 + 1e-12
        # Project from the actual nonzero velocity even if the optimizer
        # wants to reverse immediately. Preserve the zero torque direction.
        reverse, _ = law.cruise_adjustment(**(p | dict(rates=-shift)))
        assert max(abs(reverse + shift)) * dyn.JG / dyn.DT <= 0.012 + 1e-12
        np.testing.assert_allclose(
            (moment * reverse) @ tangent, np.zeros(3), atol=1e-12
        )
        count += np.linalg.norm(shift) > 0
        peak = max(peak, extra)
        assert 0 <= extra <= 0.04 + 1e-10
        for change in (
            dict(elapsed=3.5),
            dict(error=np.zeros(3)),
            dict(wheel_h=np.full(3, 20.0)),
            dict(demand=np.full(4, 0.2)),
            dict(cluster_h=np.full(3, 5.3)),
        ):
            rate, extra = law.cruise_adjustment(**(p | change))
            assert not rate.any() and extra == 0
        assert law.cruise_adjustment(**(p | dict(rates=np.full(4, 0.15))))[1] == 0
    assert count > 0 and peak == pytest.approx(0.04)


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_cruise_reassessment_raw_rates_and_unchanged_references(tmp_path):
    from scripts.validate_v5_momentum import verify_contract

    api = client(tmp_path)
    params = dict(
        steps=45, wheel_profile="normal", adaptive_slew=True, steering_reserve=True
    )
    src = api.post(
        "/learning-v5/momentum",
        json=params
        | dict(
            seed=9100,
            episodes=4,
            targets=[dict(roll_deg=120, pitch_deg=-45, yaw_deg=-60)],
        ),
    )
    assert src.status_code == 200, src.text[:250]
    original = src.json()
    variants = []
    for mode in (False, True):
        trial = api.post(
            "/learning-v5/archives/" + original["id"] + "/momentum",
            json=params | dict(seed=254002, cruise_steering=mode, brake_wheels=True),
        )
        assert trial.status_code == 200, trial.text[:250]
        info = trial.json()
        variants.append(info)
        assert original["policy"] == info["policy"]
        assert "cruise" not in info["mission"]["cmg_training"]
        path = tmp_path / (info["id"] + ".zip")
        rows, _ = audit(path, strict=True)
        assert bool(info["cmg"].get("cruise")) is mode
        if mode:
            assert info["cmg"]["cruise"]["mode"] == "cruise-v2"
            assert info["cmg"]["cruise"]["null_accel_nm"] == 0.012
            active = next(row for row in rows if row["branch"] == "cmg_learned")
            assert 0 < active["peak_extra_nm"] <= 0.04 + 1e-8
            assert 0 < active["peak_cruise_rad_s"] <= 0.08 + 1e-8
            altered = copy.deepcopy(info)
            altered["cmg"]["cruise"]["gyro_max_nm"] = 0.41
            with pytest.raises(ValueError, match="cruise steering contract"):
                verify_contract(altered, tmp_path, strict=True)
            with zipfile.ZipFile(path) as z:
                raw = json.loads(z.read("254002/cmg_learned.json"))
            hits = [
                f
                for f in raw["frames"][:-1]
                if max(map(abs, f["cmg_ug_nm"])) >= 0.4 - 1e-10
            ]
            assert active["gimbal_limit_s"] == len(hits) * dyn.DT
            assert active["first_gimbal_limit_s"] == (
                hits[0]["seconds"] if hits else None
            )
            assert active["cruise_gimbal_limit_s"] == dyn.DT * sum(
                f["cmg_extra_nm"] > 0 for f in hits
            )
            assert all(
                r["gimbal_limit_s"] is None
                for r in rows
                if not r["branch"].startswith("cmg_")
            )
            for key in ("cmg_cruise_rad_s", "cmg_extra_nm"):
                altered = copy.deepcopy(raw)
                sample = next(r for r in altered["frames"] if r["cmg_extra_nm"] > 0)
                if key == "cmg_extra_nm":
                    sample[key] += 0.01
                else:
                    sample[key][1] += 0.01
                with pytest.raises(ValueError):
                    audit_run(info, info["cases"][0], "cmg_learned", altered)
    for key in ("case", *cfg.BRANCHES):
        assert variants[0]["cases"][0][key] == variants[1]["cases"][0][key]
    assert variants[0]["mission"] == variants[1]["mission"]
    entries = {z["id"]: z for z in api.get("/learning-v5/archives").json()}
    assert entries[variants[1]["id"]]["cruise_steering"]
    assert not entries[variants[0]["id"]]["cruise_steering"]


def test_archive_picker_upgrades_cached_target_and_steering_without_touching_raw(
    tmp_path,
):
    old = {}
    for offset, mode in enumerate(["cruise-v1", "cruise-v2", None], start=1):
        ident = f"{offset:032x}"
        raw = dict(
            id=ident,
            task="momentum",
            seed=1,
            steps=45,
            cases=[{}],
            training=[],
            settings={},
            mission=dict(
                cycles=1,
                duration_s=180,
                governed=True,
                targets_deg=[[0, 0, 120 + offset]],
            ),
            cmg=dict(cruise=dict(mode=mode)) if mode else None,
        )
        path = tmp_path / (ident + ".json")
        path.write_text(json.dumps(raw), encoding="utf-8")
        stat = path.stat()
        key = f"{ident}:{stat.st_mtime_ns}:{stat.st_size}"
        old[key] = dict(id=ident, task="momentum", joint_allocation=False)
    (tmp_path / ".v5-list-v1.cache").write_text(json.dumps(old), encoding="utf-8")
    api = client(tmp_path)
    entries = api.get("/learning-v5/archives").json()
    by_id = {int(x["id"], 16): x for x in entries}
    assert [by_id[i]["cruise_mode"] for i in (1, 2, 3)] == [
        "cruise-v1",
        "cruise-v2",
        None,
    ]
    assert by_id[2]["targets_deg"] == [[0, 0, 122]]
    assert not by_id[3]["include_cmg"]
    assert client(tmp_path).get("/learning-v5/archives").json() == entries
    for p in tmp_path.glob("*.json"):
        meta = p.stat()
        assert f"{p.stem}:{meta.st_mtime_ns}:{meta.st_size}" in old


def test_train_only_options_and_limits():
    request = dict(seed=93, targets=[{}, dict(roll_deg=0.0)])
    s = MomentumTraining(**request)
    assert s.include_cmg and s.steps == 75 and s.wheel_profile == "preloaded"
    params = store.inputs(s, None)
    assert params["settings"]["mixed_platforms"] and params["samples"] == [93]
    for override in (
        dict(targets=[]),
        dict(targets=[{}] * 7),
        dict(targets=[{}, dict(pitch_deg=91)]),
        dict(steps=150, targets=[{}] * 4),
        dict(steps=225, targets=[{}] * 3),
        dict(steps=151),
        dict(include_cmg=1),
        dict(seed=-1),
        dict(episodes=2),
    ):
        with pytest.raises(ValidationError):
            MomentumTraining(**(request | override))
    for task in ("attitude", "robust_attitude", "dynamic", "momentum"):
        with pytest.raises(ValidationError):
            Experiment(task=task, include_cmg=True)
    for override in (
        dict(samples=[40, 40]),
        dict(samples=[41]),
        dict(samples=[]),
        dict(cycles=0),
        dict(steps=18),
        dict(rest_s=15),
        dict(targets=[{}, {}]),
        dict(uncertainty={}),
        dict(episodes=12),
    ):
        with pytest.raises(ValidationError):
            store.Repeat(seed=40, **override)


def test_independent_maneuver_references_validate_before_running():
    angles = dict(roll_deg=0, pitch_deg=0, yaw_deg=150)
    for override in (
        [],
        [{}],
        [dict(yaw_deg=150)],
        [angles] * 7,
        [angles | dict(pitch_deg=91)],
        [angles | dict(yaw_deg=np.nan)],
    ):
        with pytest.raises(ValidationError):
            MomentumRepeat(seed=330, targets=override)
    original = dict(
        task=cfg.TASK,
        id="3" * 32,
        training_seed=5,
        training=[0] * 4,
        policy=dict(format=cfg.FORMAT),
        settings=dict(episodes=4, targets_deg=[[6, 0, 0]]),
    )
    for options in [
        dict(cycles=3, targets=[angles] * 6),
        dict(cycles=1, targets=[angles] * 4, samples=list(range(330, 340))),
        dict(targets=[angles], samples=[330, 6]),
    ]:
        with pytest.raises(HTTPException) as exc:
            store.inputs(MomentumRepeat(seed=330, steps=225, **options), original)
        assert exc.value.status_code == 422
    for targets in (None, [angles]):
        result = store.inputs(MomentumRepeat(seed=330, targets=targets), original)
        assert result["evaluation_targets_deg"] == (
            [[0, 0, 150]] if targets else [[6, 0, 0]]
        )
        assert result["settings"]["targets_deg"] == [[6, 0, 0]]


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_independent_turn_keeps_training_trajectory_and_uses_the_new_reference(
    tmp_path,
):
    from scripts.validate_v5_momentum import verify_contract

    api = client(tmp_path)
    base = "/learning-v5/archives/"
    reference = dict(roll_deg=6, pitch_deg=0, yaw_deg=0)
    target = dict(roll_deg=0, pitch_deg=0, yaw_deg=150)
    res = api.post(
        "/learning-v5/momentum",
        json=dict(
            seed=54,
            steps=30,
            episodes=4,
            targets=[reference],
            joint_allocation=True,
            adaptive_slew=True,
            steering_reserve=True,
            wheel_profile="normal",
        ),
    )
    assert res.status_code == 200, res.text[:250]
    trained = res.json()
    path = base + trained["id"] + "/momentum"
    options = dict(
        seed=80023,
        steps=30,
        wheel_profile="normal",
        adaptive_slew=True,
        steering_reserve=True,
    )
    for changes in (
        dict(seed=55),
        dict(targets=[dict(yaw_deg=100)]),
        dict(uncertainty={}),
        dict(policy={}),
    ):
        assert api.post(path, json=options | changes).status_code == 422
    res = api.post(path, json=options | dict(targets=[target, reference]))
    assert res.status_code == 200, res.text[:250]
    custom = res.json()
    assert custom["target_source"] == "custom"
    assert custom["mission"]["targets_deg"] == [[0, 0, 150], [6, 0, 0]]
    assert custom["policy"]["mission"]["targets_deg"] == [[6, 0, 0]]
    assert custom["mission"]["duration_s"] == 240
    assert custom["mission"]["target_deg"] == [0, 0, 150]
    frame = api.get(base + custom["id"] + "/momentum/80023/cmg_joint").json()["frames"]
    assert (
        frame[0]["error_deg"] > 130
        and frame[240]["stage"] == 0
        and frame[241]["stage"] == 1
    )
    again = api.post(base + custom["id"] + "/momentum", json=options)
    assert again.status_code == 200, again.text[:250]
    reset = again.json()
    assert "target_source" not in reset and reset["mission"] == trained["mission"]
    for report in (custom, reset):
        assert report["policy_source"] == trained["id"]
        for key in ("policy", "settings", "training", "training_seed"):
            assert report[key] == trained[key]
        assert api.get(base + report["id"]).json() == report
        audit(tmp_path / (report["id"] + ".zip"), strict=True)
    history = {r["id"]: r for r in api.get("/learning-v5/archives").json()}
    assert (
        history[custom["id"]]["new_targets"] and not history[reset["id"]]["new_targets"]
    )
    # Reject a forged source, an inconsistent reference and a hidden
    # transfer even if the requested trajectory is itself attainable.
    for key in ("label", "first", "policy"):
        tampered = copy.deepcopy(custom)
        if key == "label":
            del tampered["target_source"]
        elif key == "first":
            tampered["mission"]["target_mrp"] = [0, 0, 0]
        else:
            tampered["settings"]["targets_deg"] = [[0, 0, 151]]
        with pytest.raises(ValueError):
            verify_contract(tampered, tmp_path, strict=True)


def test_frozen_identity_limits_and_independence():
    p = store.inputs(MomentumTraining(seed=11, targets=[{}, {}], episodes=30), None)
    training = dict(
        task=cfg.TASK,
        id="a" * 32,
        training_seed=11,
        training=[0] * 30,
        policy=dict(format=cfg.FORMAT),
        settings=p["settings"],
    )
    for s in [11, 17, 41]:
        with pytest.raises(HTTPException) as error:
            store.inputs(store.Repeat(seed=48, samples=[48, s]), training)
        assert error.value.status_code == 422
    for opts in [
        dict(cycles=16, steps=225),
        dict(cycles=8, steps=225, samples=[52, 53, 54]),
    ]:
        with pytest.raises(HTTPException):
            store.inputs(store.Repeat(seed=52, **opts), training)
    child = training | dict(policy_source="b" * 32)
    result = store.inputs(
        store.Repeat(seed=42, cycles=8, steps=225, samples=[42, 43], include_cmg=False),
        child,
    )
    assert (
        result["source"]["id"] == "b" * 32
        and result["settings"] == training["settings"]
    )
    assert result["samples"] == [42, 43] and not result["include_cmg"]
    with pytest.raises(HTTPException):
        store.inputs(store.Repeat(seed=42), training | dict(task="attitude"))


def test_first_window_advisory_without_starting_native_task(tmp_path):
    api = client(tmp_path)
    url = "/learning-v5/momentum/window"
    case = dict(
        seed=251234, profile="preloaded", roll=0, pitch=0, yaw=150, disturbance=1
    )
    demand = api.get(url, params=case)
    assert demand.status_code == 200
    w = demand.json()
    assert w["axis"] == "X" and w["hold_s"] == 20
    assert 480 < w["wheel_s"] < 500 and 320 < w["hybrid_s"] < 345
    assert w["room_nms"] == pytest.approx(32.3798318963)
    normal = api.get(url, params=case | dict(profile="normal")).json()
    assert normal["wheel_s"] < 45 and normal["hybrid_s"] == 20
    parallel = api.get(url, params=case | dict(yaw=0, roll=150)).json()
    assert parallel["wheel_s"] < 100
    for arg in [
        dict(seed=-1),
        dict(roll=181),
        dict(profile="all"),
        dict(pitch=91),
        dict(disturbance=-1),
    ]:
        assert api.get(url, params=case | arg).status_code == 422
    assert not list(tmp_path.glob("*.zip"))
    assert not list(tmp_path.glob("*.json"))
    for target_count, steps in [(1, 225), (2, 225), (3, 150), (5, 90), (6, 75)]:
        assert (
            MomentumTraining(seed=72, targets=[{}] * target_count, steps=steps).steps
            == steps
        )


def test_motor_work_counts_positive_power_on_both_sides_of_zero_speed():
    # A reversal from -3 W to +1 W draws only during the last quarter.
    assert cfg.positive_work_rate(-3, 1) == 0.125
    assert cfg.positive_work_rate(1, -3) == 0.125
    assert cfg.positive_work_rate(-3, 0) == 0
    assert cfg.positive_work_rate(1, 3) == 2
    assert cfg.positive_work_rate(0, 0) == 0
    # A gimbal may brake, reverse, and return to its original angle.
    # The signed work is zero but the forward stroke still draws power.
    for sign in (1, -1):
        assert cfg.gimbal_work_rate(sign * 0.2, 1, -1, 0, 0.5) == pytest.approx(0.05)
    assert cfg.gimbal_work_rate(0.2, 0.1, 0.7, 0.15, 0.5) == pytest.approx(0.06)
    assert cfg.gimbal_work_rate(-0.2, 0.1, 0.7, 0.15, 0.5) == 0


def test_observations_rewards_and_projected_controller():
    state = np.zeros(13)
    state[6] = cfg.OMEGA_MAX / 80
    # Aligned field cannot remove angular momentum. A perpendicular
    # field earns credit only for actual torque against wheel momentum.
    h = cfg.observation(state, [30e-6, 0, 0], 0.5, True)
    v = cfg.observation(state, [0, 30e-6, 0], 0.5, True)
    assert cfg.analytic(h) == 0 and cfg.analytic(v) == pytest.approx(1.55 / 2.1)
    terms, impulse = cfg.rewards(
        np.array([[1.0, 0, 0], [0.0, 0.0, 0]]),
        np.array([[-0.0001, 0, 0], [0, 0, 0]]),
        np.array([2, 0]),
    )
    assert (
        np.allclose(impulse, [0.0001, 0])
        and terms["unloading"] > 0
        and terms["rods"] == pytest.approx(-0.525)
    )
    drain, _ = cfg.rewards(
        np.array([[11.0, 0.0, 0.0]]), np.array([[0.0001, 0, 0]]), np.zeros(1)
    )
    assert drain["unloading"] < 0


def test_stage_timing_and_optimistic_duration_bounds():
    goals = [[0, 0, 0], [0, 0, 150]]
    plan = cfg.timeline(goals, 45, 2, 48)
    assert [(p["start"], p["end"]) for p in plan] == [
        (0, 45),
        (45, 90),
        (90, 102),
        (102, 147),
        (147, 192),
        (192, 204),
    ]
    assert [p["kind"] for p in plan] == ["slew", "slew", "rest"] * 2
    initial = dict(sigma_bn=[0] * 3, omega_rad_s=[0] * 3, wheel_rad_s=[-600, 0, 0])
    assert cfg.duration_bound(initial, goals[0], 1) == 20
    assert cfg.duration_bound(initial, goals[1], 1) > 440
    assert cfg.duration_bound(initial, [150, 0, 0], 1) == 20
    # Aggregate by all successful maneuvers rather than averaging run averages.
    with pytest.raises(ValueError):
        aggregate([{"passed": 2}, {"passed": 1}], [], {"passed": 1.5})


def test_hold_uses_unbroken_dwell_and_never_extends_a_slew_deadline():
    plan = cfg.timeline([[0, 0, 0]], 30, 2, 4)
    frames = [
        dict(
            seconds=i * 0.5,
            inside=i >= 208,
            wheel_rad_s=[0] * 3,
            sigma_bn=[0] * 3,
            omega_rad_s=[0] * 3,
            momentum_nms=0,
            impulse_nms=0,
            rate_scale=1,
            error_deg=0,
            energy_wh=0,
            coil_wh=0,
            soc=1,
            speed_limited=[False] * 3,
            coil_w=0,
        )
        for i in range(489)
    ]

    def stage(index, prior=0):
        return cfg.leg_metrics(frames, index, plan[index], 0, None, prior)

    # Last 16 s of the first slew plus 4 s of uninterrupted hold. The
    # hold qualifies, but the maneuver still missed its own deadline.
    first = stage(0)
    assert first["hold_s"] == 16 and first["settled_s"] is None
    hold = stage(1, first["hold_s"])
    assert hold["hold_s"] == 20 and hold["settled_s"] == 0
    assert hold["lower_bound_s"] is None and not hold["window_short"]
    assert stage(2, hold["hold_s"])["settled_s"] == 0.5
    frames[240]["inside"] = False
    assert stage(1)["hold_s"] == 3.5
    frames[240]["inside"] = True
    frames[243]["inside"] = False
    broken = stage(1, 16)
    assert broken["hold_s"] == 2 and broken["settled_s"] is None
    frames[248]["inside"] = False
    assert stage(1, 16)["hold_s"] == 0


def test_trace_names_and_partial_cleanup(tmp_path, monkeypatch):
    path = tmp_path / ("1" * 32 + ".json")
    with pytest.raises(HTTPException):
        store.response(path)
    with zipfile.ZipFile(path.with_suffix(".zip"), "w") as z:
        z.writestr("6/baseline.json", "{}")
    for seed, arm in [(7, "baseline"), (6, "../baseline"), (6, "cmg_fixed")]:
        with pytest.raises(HTTPException):
            store.response(path, seed, arm)

    def fail(args, **kwargs):
        from pathlib import Path

        Path(args[-1]).write_bytes(b"stopped")
        return store.subprocess.CompletedProcess(args, 1, b"", b"driver stopped")

    monkeypatch.setattr(store.subprocess, "run", fail)
    with pytest.raises(HTTPException):
        store.run(
            tmp_path, "python", {}, MomentumTraining(seed=42, targets=[{}, {}]), None
        )
    assert list(tmp_path.iterdir()) == [path.with_suffix(".zip")]


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_native_cmg_motor_dynamics_and_untouched_reevaluation(tmp_path):
    api = client(tmp_path)
    url = "/learning-v5/archives/"
    request = dict(
        seed=38,
        steps=30,
        episodes=4,
        targets=[
            dict(roll_deg=70, pitch_deg=0, yaw_deg=0),
            dict(roll_deg=0, pitch_deg=0, yaw_deg=0),
        ],
    )
    response = api.post("/learning-v5/momentum", json=request)
    assert response.status_code == 200, response.text[:300]
    src = response.json()
    assert src["mission"]["integrator"] == cfg.INTEGRATOR
    assert src["mission"]["motor_work"] == cfg.MOTOR_WORK
    assert src["policy"]["mission"]["integrator"] == cfg.INTEGRATOR
    assert src["packages"]["scipy"]
    assert (
        src["settings"]["mixed_platforms"]
        and src["cmg"]["native"] == "Basilisk.VSCMGStateEffector"
    )
    assert (
        api.post(url + src["id"] + "/evaluate", json=dict(seed=63001)).status_code
        == 422
    )
    assert (
        api.post(url + src["id"] + "/momentum", json=dict(seed=39)).status_code == 422
    )
    r = api.post(
        url + src["id"] + "/momentum", json=dict(seed=63001, steps=30, rest_s=24)
    )
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["policy_source"] == src["id"] and d["policy"] == src["policy"]
    assert d["settings"] == src["settings"]
    exports = tmp_path / "download"
    exports.mkdir()
    for s in (src, d):
        name = s["id"]
        assert api.get(url + name).json() == s
        bundle = api.get(url + name + "/momentum.zip")
        path = exports / ("v5-momentum-" + name + ".zip")
        path.write_bytes(bundle.content)
        traces, legs = audit(path, strict=True)
        assert len(traces) == 8 and len(legs) == 8 * len(s["mission"]["timeline"])
        assert all(
            r["integrator"] == r["training_integrator"] == cfg.INTEGRATOR
            for r in traces + legs
        )
        assert all(t["step_residual"] < 1e-7 for t in traces)
    base = url + d["id"] + "/momentum/63001/"
    assert api.get(base + "bogus").status_code == 404
    run = api.get(base + "cmg_learned").json()
    assert d["mission"]["hold_history"] == "continuous-v1"
    last_turn, rest = d["cases"][0]["cmg_learned"]["legs"][-2:]
    assert rest["kind"] == "rest" and rest["hold_s"] == last_turn["hold_s"] + 24
    assert rest["settled_s"] == 0 and run["actions"][-1]["terms"]["terminal"] == 4
    with zipfile.ZipFile(path) as z:
        assert json.loads(z.read("63001/cmg_learned.json")) == run
    frames = run["frames"]
    w = cfg.first_window(63001, "preloaded", src["settings"]["targets_deg"][0], 1)
    expected = d["cases"][0]["learned"]["legs"][0]["lower_bound_s"]
    assert w["wheel_s"] == pytest.approx(expected, abs=1.0e-10)
    changes = [(f["seconds"], f["cmg_switch"]) for f in frames if f["cmg_switch"]]
    assert changes[0] == (10.0, "slew") and changes[1][1] == "fine"
    assert all(b[0] - a[0] >= 10 for a, b in zip(changes, changes[1:]))
    assert frames[240]["stage"] == 0 and frames[241]["stage"] == 1
    assert max(abs(v) for f in frames for v in f["cmg_rate_rad_s"]) < 1
    assert d["cases"][0]["cmg_learned"]["cmg_wh"] > 0
    for marker in ("unknown", None):
        altered = copy.deepcopy(d)
        if marker:
            altered["mission"]["integrator"] = marker
        else:
            del altered["mission"]["integrator"]
        with pytest.raises(ValueError, match="integrat|MTB"):
            audit_run(altered, d["cases"][0], "cmg_learned", run)
    obsolete = copy.deepcopy(d)
    del obsolete["mission"]["motor_work"]
    with pytest.raises(ValueError, match="power"):
        audit_run(obsolete, d["cases"][0], "cmg_learned", run)
    for key in (
        "cmg_rate_rad_s",
        "cmg_torque_nm",
        "wheel_rad_s",
        "wheel_w",
        "cmg_unit_w",
    ):
        corrupt = copy.deepcopy(run)
        corrupt["frames"][50][key][0] += 0.001
        with pytest.raises(ValueError):
            audit_run(d, d["cases"][0], "cmg_learned", corrupt)
    # Removing the cluster for a new evaluation leaves all four original runs identical.
    other = api.post(
        url + d["id"] + "/momentum",
        json=dict(seed=63001, steps=30, rest_s=24, include_cmg=False),
    )
    assert other.status_code == 200, other.text[:200]
    wheels = other.json()
    assert wheels["policy_source"] == src["id"] and wheels["policy"] == src["policy"]
    assert not wheels.get("cmg") and len(wheels["evaluation"]) == 5
    for k in cfg.BRANCHES:
        assert wheels["cases"][0][k] == d["cases"][0][k]


def test_redundant_gimbal_command_is_in_the_measured_null_space():
    from sat_sim import learning_cmg_steering as law

    gamma = np.array([0.15, 1.38, -0.02, -1.21])
    momentum = np.array([10.01, 9.98, 10.02, 10.0])

    def state(a):
        spin, tangent = dyn.components(a)
        return spin, (momentum[:, None] * tangent).T

    def weakest(a):
        return np.linalg.svd(state(a)[1], compute_uv=False)[-1]

    spin, matrix = state(gamma)
    margin, gradient, _ = law.geometry(matrix, spin, momentum)
    assert margin == pytest.approx(weakest(gamma))
    eps = np.eye(4) * 1e-6
    numeric = [(weakest(gamma + d) - weakest(gamma - d)) / 2e-6 for d in eps]
    np.testing.assert_allclose(gradient, numeric, atol=1e-6)
    primary = np.array([0.03, 0.04, 0.01, -0.04])
    correction = law.null_correction(matrix, spin, momentum, np.zeros(4), primary, 0.5)
    assert 0 < np.linalg.norm(correction) <= 0.1 + 1e-10
    assert correction @ gradient > 0
    np.testing.assert_allclose(matrix @ correction, np.zeros(3), atol=1e-11)
    assert not law.null_correction(
        matrix, spin, momentum, np.zeros(4), primary * 17, 0.5
    ).any()
    for speed in [0.0, 0.3, 0.92]:
        for direction in np.r_[np.eye(3), -np.eye(3)]:
            actual = law.limit_scale(
                matrix, spin, momentum, direction, np.zeros(3), speed
            )
            assert speed * 0.25 - 1e-12 <= actual <= speed


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_steering_reserve_on_off_without_changing_frozen_policy(tmp_path):
    api = client(tmp_path)
    spec = dict(
        seed=62000,
        steps=60,
        episodes=4,
        adaptive_slew=True,
        targets=[dict(roll_deg=35, pitch_deg=-88, yaw_deg=100)],
        joint_allocation=True,
        steering_reserve=True,
    )
    result = api.post("/learning-v5/momentum", json=spec)
    assert result.status_code == 200, result.text[:320]
    src = result.json()
    archive = tmp_path / (src["id"] + ".zip")
    rows, _ = audit(archive, strict=True)
    assert src["cmg"]["steering"] == src["mission"]["cmg_training"]["steering"]
    assert src["cmg"]["steering"]["mode"] == "share-guard-v4"
    assert src["cmg"]["steering"]["share_lookahead_s"] == 1.0
    assert max(r["peak_guard_rate_rad_s"] or 0 for r in rows) <= 0.14 + 1e-8
    assert max(r["peak_null_rate_rad_s"] or 0 for r in rows) <= 0.1 + 1e-8
    assert any(r["extra_slowdown_s"] for r in rows)
    with zipfile.ZipFile(archive) as data:
        raw = json.loads(data.read("62000/cmg_joint.json"))
    active = [x for x in raw["frames"] if x["cmg_active"]]
    assert active and all(
        x["cmg_wheel_share"] - 1e-12 <= x["cmg_applied_share"] <= 1.0
        and 0.0 <= x["cmg_share_relief"] <= 1 - x["cmg_wheel_share"] + 1e-12
        for x in active
    )
    assert all(
        x["cmg_applied_share"] is None for x in raw["frames"] if not x["cmg_active"]
    )
    for field in (
        "cmg_null_rad_s",
        "cmg_guard_rad_s",
        "cmg_scale_cut",
        "cmg_share_relief",
        "cmg_applied_share",
    ):
        damaged = copy.deepcopy(raw)
        item = next(f for f in damaged["frames"] if f["cmg_active"])
        if isinstance(item[field], list):
            item[field][3] += 0.01
        else:
            item[field] += 0.01
        with pytest.raises(ValueError):
            audit_run(src, src["cases"][0], "cmg_joint", damaged)
    url = "/learning-v5/archives/" + src["id"] + "/momentum"
    settings = dict(seed=62041, steps=60, adaptive_slew=True)
    assisted = api.post(url, json=settings | dict(steering_reserve=True)).json()
    ordinary = api.post(url, json=settings).json()
    assert "steering" not in ordinary["cmg"]
    assert ordinary["policy"] == assisted["policy"] == src["policy"]
    assert ordinary["mission"] == assisted["mission"]
    for branch in cfg.BRANCHES:
        assert assisted["cases"][0][branch] == ordinary["cases"][0][branch]
    for r in (assisted, ordinary):
        audit(tmp_path / (r["id"] + ".zip"), strict=True)
    index = api.get("/learning-v5/archives").json()
    assert {r["id"] for r in index if r["steering_reserve"]} == {
        src["id"],
        assisted["id"],
    }


def test_gradient_guard_limits_the_heading_deficit_without_changing_the_motor_ratings():
    from sat_sim import learning_cmg_steering as law

    gamma = np.array([0.24, -1.37, -0.19, 1.33])
    h = np.full(4, 10.0)
    axes, tangent = dyn.components(gamma)
    matrix = (h[:, None] * tangent).T
    sigma, grad, _ = law.geometry(matrix, axes, h)
    assert 0 < sigma < 4
    opening = 0.18 * grad / np.linalg.norm(grad)
    for speed in (0.0, 0.2, 1.0, 2.0, 5.0):
        rate = -speed * opening
        correction = law.margin_correction(matrix, axes, h, rate, rate, 0.5)
        assert np.max(abs(correction)) <= 0.14 + 1e-12
        assert np.linalg.norm(matrix @ correction) <= 0.45 + 1e-12
        assert grad @ correction >= 0
        if speed >= 1:
            assert grad @ correction > 0
    assert not law.margin_correction(matrix, axes, h, opening, opening, 0.5).any()
    assert law.specification(mode="null-motion-v1")["mode"] == "null-motion-v1"


def test_share_guard_restores_only_the_required_fraction_and_keeps_v3_metadata():
    from sat_sim import learning_cmg_steering as law

    # Independent eigenvalue/gradient calculation. A closing margin is
    # detected even before the threshold is reached. No credit for opening.
    base = np.array([0.24, -1.37, -0.19, 1.33])
    h = np.full(4, 10.0)
    for extent in (0.5, 0.6, 0.8):
        a = extent * base
        axes, tangent = dyn.components(a)
        J = (tangent * h[:, None]).T
        sigma, g, *_ = dyn.steering_geometry(a[None], h[None])
        for projected in (3.8, 4.0, 5.0, 5.75, 6.0, 6.5):
            speed = (projected - sigma[0]) * g[0] / (g[0] @ g[0])
            fraction = law.restore_fraction(J, axes, h, speed)
            assert fraction == pytest.approx(
                np.interp(min(projected, sigma[0]), [4.0, 6.0], [1.0, 0.0]), abs=1e-10
            )
    previous = law.specification(mode="bounded-guard-v3")
    assert "share_lookahead_s" not in previous
    assert law.specification() == dict(
        previous, mode="share-guard-v4", share_lookahead_s=1.0
    )


def test_saturated_margin_control_uses_the_remaining_gimbals():
    from sat_sim import learning_cmg_steering as law

    # Fixing one saturated gimbal leaves the others able to oppose the
    # weak-direction drift. Shuffle the columns to avoid a rotor-index bias.
    rng = np.random.default_rng(235653)
    reassigned = 0
    hit_torque_limit = 0
    for _ in range(300):
        a = rng.uniform(-np.pi, np.pi, size=4)
        axes, tangent = dyn.components(a)
        h = np.full(4, 10.0)
        matrix = (tangent * h[:, None]).T
        sigma, g, _ = law.geometry(matrix, axes, h)
        if sigma > 4:
            continue
        for need in (0.03, 0.4, 0.8, 1.6, 3.5):
            u = np.linalg.solve(matrix.T @ matrix + 0.6 * np.eye(4), g)
            trial = u * (need / (g @ u))
            base = trial / max(
                1.0, max(abs(trial)) / 0.14, np.linalg.norm(matrix @ trial) / 0.45
            )
            du = law._bounded_projection(matrix, g, need)
            assert np.max(abs(du)) <= 0.14 + 1e-12
            torque = np.linalg.norm(matrix @ du)
            assert torque <= 0.45 + 1e-12
            assert g @ (du - base) >= -1e-11
            perm = rng.permutation(4)
            np.testing.assert_allclose(
                law._bounded_projection(matrix[:, perm], g[perm], need),
                du[perm],
                atol=1e-10,
            )
            if np.max(abs(trial)) <= 0.14:
                np.testing.assert_allclose(base, du, atol=1e-12)
            if g @ (du - base) > 1e-6:
                reassigned += 1
                hit_torque_limit += int(torque > 0.449999)
            np.testing.assert_allclose(
                dyn.redistribute_guard(matrix.T, g, need, trial, base)
                if np.max(abs(base)) >= 0.14 - 1e-12
                else base,
                du,
                atol=1e-9,
            )
    assert reassigned > 0 and hit_torque_limit > 0
    assert law.specification(mode="margin-guard-v2")["mode"] == "margin-guard-v2"
    with pytest.raises(ValueError):
        law.specification(mode="unknown")


def test_steering_recovery_distinguishes_absent_and_inactive_and_excludes_last_interval():
    from scripts.compare_v5_cmg import share_recovery

    assert share_recovery([{}]) == {}
    records = [
        dict(seconds=t, cmg_share_relief=extra)
        for t, extra in [(0, 0.0), (0.5, 0.4), (1.0, 0.2), (1.5, 0.0), (2.0, 0.4)]
    ]
    assert share_recovery(records[:1]) == dict(
        share_recovery_s=0, share_peak_pp=0, share_peak_s=None
    )
    assert share_recovery(records) == dict(
        share_recovery_s=1.0, share_peak_pp=40, share_peak_s=0.5
    )


def test_guard_diagnostic_counts_held_intervals_and_only_pairs_shared_success():
    from scripts.compare_v5_cmg import common, exposure, identity

    frames = [
        dict(seconds=i / 2, cmg_active=(i != 1), cmg_steering_margin=x)
        for i, x in enumerate((1.0, 0.3, 0.5, 1.01, 0.999, 0.2))
    ]
    assert exposure(frames) == (1.0, 1.0)
    assert exposure(frames[:2]) == (0.0, None)
    a = [
        dict(stage=i, start_s=i * 10, end_s=(i + 1) * 10, kind="slew", settled_s=x)
        for i, x in enumerate((4.0, None, 0.0))
    ]
    b = [s | dict(settled_s=t) for s, t in zip(a, (None, 2.0, 3.0))]
    assert common(a, b) == (1, 0.0, 3.0)
    assert common(a[:2], b[:2]) == (0, None, None)
    with pytest.raises(ValueError):
        common(a, b[::-1])
    base = dict(
        id="a",
        training_seed=99,
        policy={},
        settings={},
        mission={},
        wheel_profile="normal",
        cases=[dict(seed=1, case={}), dict(seed=2, case={})],
    )
    second = base | dict(policy_source="a", id="b", cases=list(reversed(base["cases"])))
    identity(base, second)
    for changed in (
        dict(wheel_profile="preloaded"),
        dict(policy={"fake": 1}),
        dict(cases=second["cases"][:1]),
        dict(training_seed=98),
        dict(policy_source="z"),
        dict(mission={"leg_steps": 45}),
    ):
        with pytest.raises(ValueError):
            identity(base, second | changed)


def test_comparison_excludes_rest_and_preserves_unstarted_maneuvers():
    from scripts.compare_v5_cmg import maneuvers

    timeline = [
        dict(start=i * 3, end=i * 3 + 3, kind=k)
        for i, k in enumerate(("slew", "rest", "slew", "slew"))
    ]
    m = dict(period_s=4, timeline=timeline)
    r = dict(stopped=1, elapsed_s=25, leg_count=3, passed=1)
    events = [
        dict(
            stage=i,
            kind=t["kind"],
            start_s=12 * i,
            end_s=min(12 * i + 12, 25),
            complete=i < 2,
            settled_s=2 if i < 2 else None,
        )
        for i, t in enumerate(timeline[:3])
    ]
    out = maneuvers(m, r, events)
    assert [s["settled_s"] for s in out] == [2, None, None]
    assert out[1]["end_s"] == 36
    for broken in [events[1:], events + events[:1], events[:-1]]:
        with pytest.raises(ValueError):
            maneuvers(m, r, broken)


def test_joint_contract_and_policy_freeze():
    spec = MomentumTraining(seed=45, targets=[{}], joint_allocation=True)
    frozen = store.inputs(spec, None)
    with pytest.raises(HTTPException):
        store.inputs(spec.model_copy(update={"steering_reserve": True}), None)
    assert frozen["settings"]["joint_allocation"]
    assert len(cfg.branches(True, True)) == 10
    assert len(cfg.branches(False, True)) == 4
    with pytest.raises(HTTPException):
        store.inputs(spec.model_copy(update={"include_cmg": False}), None)
    with pytest.raises(ValidationError):
        store.Repeat(seed=100, joint_allocation=True)
    wrong = dict(
        task=cfg.TASK, policy=dict(format=cfg.FORMAT), settings=frozen["settings"]
    )
    with pytest.raises(HTTPException):
        store.inputs(store.Repeat(seed=100), wrong)


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs isolated BSK-RL")
def test_joint_allocation_learned_and_analytic_arms(tmp_path):
    api = client(tmp_path)
    resp = api.post(
        "/learning-v5/momentum",
        json=dict(
            seed=38,
            steps=30,
            episodes=4,
            targets=[dict(roll_deg=90)],
            joint_allocation=True,
            adaptive_slew=True,
        ),
    )
    assert resp.status_code == 200, resp.text[:240]
    src = resp.json()
    assert src["policy"]["format"] == cfg.JOINT_FORMAT
    assert src["mission"]["reward"] == cfg.FORMAT
    assert len(src["policy"]["features"]) == len(cfg.JOINT_FEATURES)
    assert len(src["policy"]["layers"][-1]["bias"]) == 2
    url = "/learning-v5/archives/" + src["id"] + "/momentum"
    resp = api.post(url, json=dict(seed=63001, steps=30, adaptive_slew=True))
    assert resp.status_code == 200, resp.text[:240]
    data = resp.json()
    assert data["policy"] == src["policy"]
    event = api.get("/learning-v5/archives").json()
    assert all(r["joint_allocation"] and r["adaptive_slew"] for r in event)
    root = tmp_path / (data["id"] + ".zip")
    assert len(audit(root, strict=True)[0]) == 10
    runs = {}
    for arm in ("cmg_learned", "cmg_eco", "cmg_joint"):
        runs[arm] = api.get(
            "/learning-v5/archives/" + data["id"] + "/momentum/63001/" + arm
        ).json()
    assert {a["wheel_share"] for a in runs["cmg_learned"]["actions"]} == {1}
    assert {a["wheel_share"] for a in runs["cmg_eco"]["actions"]} == {0}
    j = runs["cmg_joint"]
    assert len(set(a["wheel_share"] for a in j["actions"])) > 1
    for f in j["frames"]:
        assert max(abs(x) for x in f["motor_nm"]) <= 0.2 + 1e-10
    assert any(
        a["wheel_rad_s"] != b["wheel_rad_s"]
        for a, b in zip(j["frames"], runs["cmg_learned"]["frames"], strict=True)
    )
    for key in ("wheel_share", "unload_input"):
        bad = copy.deepcopy(j)
        a = bad["actions"][3]
        if key == "wheel_share":
            a[key] += 0.01
        else:
            a[key][-1] += 0.1
        with pytest.raises(ValueError):
            audit_run(data, data["cases"][0], "cmg_joint", bad)
    j["frames"][30]["cmg_wheel_share"] += 0.01
    with pytest.raises(ValueError):
        audit_run(data, data["cases"][0], "cmg_joint", j)
    wheels = api.post(url, json=dict(seed=63001, steps=30, include_cmg=False)).json()
    assert not wheels["cmg"] and wheels["policy"] == src["policy"]
    assert len(audit(tmp_path / (wheels["id"] + ".zip"), strict=True)[0]) == 4
    for key in cfg.BRANCHES:
        assert wheels["cases"][0][key] == data["cases"][0][key]
