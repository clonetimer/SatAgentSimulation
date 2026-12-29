# 用途为核验含噪声和外扰的鲁棒姿态控制。
# 参数包括鲁棒姿控归档与可选结果路径。
# 输出为逐样本测量、动力学和耗电核对结果。
"""Audit V5 robust attitude JSON exports without the simulator, Torch or training code.

Place the original PPO and robust training archives beside the assessments.
Use --csv for one line per run, sample, wheel profile and controller.
"""

import argparse
import csv
import json
import math
import re
from pathlib import Path
from statistics import mean

import numpy as np

if __package__:
    from .validate_v5_attitude import (
        actor_inputs,
        audit_contract,
        audit_path,
        check,
        fingerprint,
        infer,
        near,
        quat,
        relative,
        target_quat,
    )
else:
    from validate_v5_attitude import (
        actor_inputs,
        audit_contract,
        audit_path,
        check,
        fingerprint,
        infer,
        near,
        quat,
        relative,
        target_quat,
    )

BRANCHES = ("baseline", "nominal", "compensated", "learned")
SPIN_INERTIA = 50 / (200 * math.pi)
LOCKED_INERTIA = (
    330 / 12 * np.array([1.38**2 + 1.04**2, 1.04**2 + 1.58**2, 1.38**2 + 1.58**2])
)
RPM = 30 / math.pi


def inputs(seed, n, config, profile, initial):
    # Replay the original draw order. The orbit phase consumes one draw.
    rng = np.random.default_rng(seed)
    axis = rng.normal(size=3)
    tilt = np.deg2rad(rng.uniform(0, 12))
    near(
        "initial rotation",
        initial["sigma_init"],
        axis * np.tan(tilt / 4) / np.linalg.norm(axis),
    )
    phase = rng.uniform(0, 2 * np.pi)
    near(
        "orbit phase",
        np.array(initial["rN"])[0] / np.linalg.norm(initial["rN"]),
        np.cos(phase),
    )
    near(
        "initial rates", initial["omega_init"], np.deg2rad(rng.uniform(-0.12, 0.12, 3))
    )
    wheels = rng.uniform(-120, 120, 3)
    if profile == "preloaded":
        wheels[0] = -np.random.default_rng([seed, 0xB517]).uniform(5700, 5960)
    near("initial rotor RPM", initial["wheelSpeeds"], wheels)
    streams = np.random.SeedSequence([seed, 0xA775]).spawn(3)
    a, g, d = map(np.random.default_rng, streams)
    rotation = np.deg2rad(a.normal(0, config["attitude_sigma_deg"], (n, 3)))
    gyro = np.deg2rad(g.normal(0, config["gyro_sigma_dps"], (n, 3)))
    axis = d.normal(size=3)
    unit = axis / np.linalg.norm(axis)
    angle = d.uniform(0, 2 * np.pi, 3) + np.pi * np.arange(n)[:, None] / np.array(
        [37, 59, 83]
    )
    load = (
        config["disturbance_mnm"]
        * 1e-3
        * (0.65 * unit + 0.35 * np.sin(angle) / np.sqrt(3))
    )
    return rotation, gyro, load


def measurements(frames, mission, streams):
    def field(name):
        return np.array([f[name] for f in frames])

    rotation, gyro, load = streams
    near("external body torque", field("disturbance_nm"), load)
    q = quat(field("sigma_bn"))
    magnitude = np.linalg.norm(rotation, axis=1, keepdims=True)
    # Compose body-frame noise in quaternion space independently of BSK's MRPs.
    vector = 0.5 * np.sinc(magnitude / (2 * np.pi)) * rotation
    scalar = np.cos(magnitude / 2)
    truth = q[:, 1:]
    noisy = np.column_stack(
        (
            q[:, 0] * scalar[:, 0] - (truth * vector).sum(axis=1),
            truth * scalar + vector * q[:, :1] + np.cross(truth, vector),
        )
    )
    actual = quat(field("measured_sigma_bn"))
    near("sensor quaternion", actual, noisy * np.sign(noisy[:, :1]))
    omega = field("omega_rad_s") + gyro
    near("sensor angular rate", omega, field("measured_omega_rad_s"))
    angle, mrp = relative(actual, target_quat(mission["target_deg"]))
    near("measured angle", angle, field("measured_error_deg"))
    near(
        "measured spin",
        np.rad2deg(np.linalg.norm(omega, axis=1)),
        field("measured_rate_dps"),
    )
    return mrp, omega


def audit_gains(steps, branch, policy, measurement, speed):
    mrp, omega = measurement
    obs = actor_inputs(steps, mrp, omega, speed)
    if branch == "baseline":
        output = np.tile([0.5, -0.5], (len(steps), 1))
    elif branch == "compensated":
        output = np.zeros((len(steps), 2))
    else:
        actor = (
            policy["actor"] if branch == "learned" else policy["reference"]["policy"]
        )
        output = infer(obs, actor)
    actual = np.array([s["actor_action"] for s in steps])
    near("frozen actor", output, actual, 6e-6)
    mapped = actual
    if branch in ("compensated", "learned"):
        rpm = np.abs(obs[:, 6:9]).max(axis=1, keepdims=True) * 80 * RPM
        weight = np.clip((rpm - 3600) / 1500, 0, 1)
        theta = np.rad2deg(
            4 * np.arctan(np.linalg.norm(obs[:, :3], axis=1, keepdims=True) / 2)
        )
        far = np.clip((theta - 4) / 4, 0, 1)
        fine = [0.84, -0.27] + actual * [0.24, 0.25]
        regular = [0.43, -0.46] + actual * [0.75, 0.47]
        high = [-0.95, -0.46] + actual * [0.09, 0.23]
        mapped = np.clip(
            fine * (1 - far) + (regular * (1 - weight) + high * weight) * far, -1, 1
        )
    command = np.array([s["action"] for s in steps])
    near("scheduled feedback", mapped, command, 2e-6)
    near(
        "gain bounds",
        np.exp(command * [0.65, 0.4]) * [7, 35],
        [[s["k"], s["p"]] for s in steps],
    )


def body_dynamics(mrp, omega, wheel, motor, disturbance):
    """Integrate the balanced-wheel Euler and MRP equations over each native interval.

    The wheel command at t is held forward, while the external load is set
    immediately before propagation to t + dt and is recorded at that endpoint.
    """
    dt = 0.5
    s, w = mrp[:-1], omega[:-1]
    # Use absolute rotor momentum, removing its axial inertia from the locked hub.
    inertia = LOCKED_INERTIA - SPIN_INERTIA
    h = SPIN_INERTIA * (wheel[:-1] + w)
    u = motor[:-1]
    load = disturbance[1:]

    def rhs(x, v, t):
        momentum = inertia * v + h + t * u
        spin = (load - u - np.cross(v, momentum)) / inertia
        angle = (
            (1 - np.sum(x * x, axis=1, keepdims=True)) * v
            + 2 * np.cross(x, v)
            + 2 * np.sum(x * v, axis=1, keepdims=True) * x
        ) / 4
        return angle, spin

    a, p = rhs(s, w, 0)
    b, q = rhs(s + a * dt / 2, w + p * dt / 2, dt / 2)
    c, r = rhs(s + b * dt / 2, w + q * dt / 2, dt / 2)
    d, z = rhs(s + c * dt, w + r * dt, dt)
    predicted = s + dt / 6 * (a + 2 * b + 2 * c + d)
    near(
        "body angular impulse",
        inertia * (omega[1:] - w),
        inertia * (p + 2 * q + 2 * r + z) * dt / 6,
        1e-10,
    )
    # MRP shadow-set switching changes quaternion sign only.
    original, estimate = quat(mrp[1:]), quat(predicted)
    sign = np.sign(np.sum(original * estimate, axis=1, keepdims=True))
    near("integrated orientation", original, estimate * sign, 1e-10)


def actuator_path(run, branch, measurement):
    frames, steps = run["frames"], run["actions"]
    n = len(frames)

    def field(k):
        return np.array([f[k] for f in frames])

    rpm = field("wheel_rad_s") * RPM
    # Native flight software runs after the dynamics task. The incoming
    # request is the preceding half-second tick. The first two are unwritten.
    check(all(f["request_s"] is None for f in frames[:2]), "unexpected initial command")
    near("native flight software clock", field("request_s")[2:], field("seconds")[1:-1])
    k, p = np.array([[s["k"], s["p"]] for s in steps])[np.arange(n - 2) // 8].T
    mrp, omega = measurement
    body = omega[1:-1]
    requested = np.zeros_like(omega)
    requested[2:] = k[:, None] * mrp[1:-1] + p[:, None] * body
    if branch in ("learned", "compensated"):
        momentum = body * LOCKED_INERTIA + (rpm[1:-1] / RPM + body) * SPIN_INERTIA
        requested[2:] -= np.cross(body, momentum)
    near(
        "measured feedback and gyro compensation", requested, field("request_nm"), 2e-8
    )
    motor = np.clip(requested, -0.2, 0.2)
    next_rpm = rpm + motor * 0.5 * RPM / SPIN_INERTIA
    safe = (np.clip(next_rpm, -5999.5, 5999.5) - rpm) * SPIN_INERTIA / (0.5 * RPM)
    near("protected request", safe, field("safe_nm"), 2e-8)
    near("native torque", safe, field("motor_nm"), 2e-8)
    # The balanced wheels integrate the held motor torque *after* this bus
    # sample. Check angular impulse with inertial, not relative, rotor speed.
    absolute_spin = field("wheel_rad_s") + field("omega_rad_s")
    near(
        "rotor momentum increments",
        SPIN_INERTIA * np.diff(absolute_spin, axis=0),
        field("motor_nm")[:-1] * 0.5,
        1e-10,
    )
    body_dynamics(
        field("sigma_bn"),
        field("omega_rad_s"),
        field("wheel_rad_s"),
        field("motor_nm"),
        field("disturbance_nm"),
    )
    active = abs(safe - motor) > 1e-10
    check(np.array_equal(active, field("speed_limited")), "per-wheel intervention")
    near("guard duration per wheel", run["guard_axis_s"], active[1:].sum(axis=0) * 0.5)
    peak = np.abs(rpm).max(axis=0)
    near("peak speed per wheel", run["peak_axis_rpm"], peak)
    metrics = dict(
        guard_s=float(active[1:].any(axis=1).sum() * 0.5),
        speed_saturated_s=float((abs(rpm[1:]) >= 6000).any(axis=1).sum() * 0.5),
        peak_rpm=peak.max(),
        speed_margin_rpm=6000 - peak.max(),
    )
    for key, value in metrics.items():
        near(key, run[key], value)
    return metrics


def adjust_costs(components, frames):
    raw = components["energy"]
    components["energy"] = raw * 1.5 / (1.5 - raw)
    triggered = np.array([any(f["speed_limited"]) for f in frames[1:]])
    components["headroom"] = -0.35 * triggered.reshape(-1, 8).mean(axis=1)


def audit_case(data, case):
    mission = data["mission"]
    policy = data["policy"]
    streams = inputs(
        case["seed"],
        1 + 8 * mission["steps"],
        mission["uncertainty"],
        data["wheel_profile"],
        case["case"],
    )
    rows = []
    for branch in BRANCHES:
        run = case[branch]
        check(
            run["frames"][0] == case["baseline"]["frames"][0], "unpaired initial frame"
        )
        measured = measurements(run["frames"], mission, streams)

        def validate(steps, name, saved, _mrp, _omega, speed, obs=measured):
            audit_gains(steps, name, saved, obs, speed)

        metrics = audit_path(
            run,
            branch,
            mission,
            policy,
            case["case"],
            check_commands=validate,
            adjust_costs=adjust_costs,
        )
        metrics.update(actuator_path(run, branch, measured))
        rows.append(
            dict(
                archive=data["id"],
                stage="independent" if data.get("policy_source") else "initial",
                origin=data["training_seed"],
                seed=case["seed"],
                profile=data["wheel_profile"],
                strategy=branch,
                samples=len(run["frames"]),
                first_entry_s=run["first_entry_s"],
                initial_x_rpm=case["case"]["wheelSpeeds"][0],
                digest=fingerprint(run),
                **metrics,
            )
        )
    return rows, tuple(metrics)


def audit(data, source=None, nominal=None):
    policy = data["policy"]
    mission = data["mission"]
    check(
        policy["format"] == mission["reward"] == "v5-robust-attitude-1"
        and data["task"] == "robust_attitude",
        "unexpected schema",
    )
    cases = audit_contract(data, source)
    check(data["wheel_profile"] in ("normal", "preloaded"), "wheel profile")
    near(
        "body size and mass",
        [mission["spacecraft"][k] for k in ("width", "depth", "height", "mass")],
        [1.38, 1.04, 1.58, 330],
    )
    near("rotor inertia", data["wheel_inertia"], np.full(3, SPIN_INERTIA))
    near("fixed gains", mission["retuned_gains"], np.exp([0.325, -0.2]) * [7, 35])
    near("guard", mission["guard_rpm"], 0.5)
    ref = policy["reference"]
    if ref["id"]:
        check(
            nominal is not None
            and nominal["id"] == ref["id"]
            and nominal["policy"] == ref["policy"]
            and nominal["task"] == "attitude"
            and not nominal.get("policy_source"),
            "changed original PPO",
        )
    else:
        check(len(ref["scores"]) == policy["episodes"], "missing ideal training")
    check(policy["actor"]["mission"] == mission, "actor mission")
    for actor in (ref["policy"], policy["actor"]):
        check(
            actor["format"] == "v5-attitude-1"
            and actor["training_seed"] == policy["training_seed"]
            and actor["episodes"] == policy["episodes"],
            "unmatched training",
        )
    check(
        all(
            v == mission[k]
            for k, v in ref["policy"]["mission"].items()
            if k != "reward"
        ),
        "changed hardware, target or cadence",
    )
    if source is not None:
        check(
            not set(range(43, 55)).intersection(p["seed"] for p in cases),
            "retuning seed leak",
        )
    rows = []
    for case in cases:
        results, keys = audit_case(data, case)
        rows.extend(results)
    summary = data["evaluation"]
    common = {
        p["seed"]
        for p in cases
        if all(
            p[b]["settled_s"] is not None for b in ("baseline", "nominal", "learned")
        )
    }
    near("all settled", summary["all_settled"], len(common))
    for b in BRANCHES:
        r = summary[b]
        records = [x for x in rows if x["strategy"] == b]
        times = [x["settled_s"] for x in records if x["settled_s"] is not None]
        paired = [x["settled_s"] for x in records if x["seed"] in common]
        near("settled count", r["settled_count"], len(times))
        near("settled time", r["settled_s"], mean(times) if times else None)
        near(
            "paired time",
            r["paired_settled_s"],
            mean(paired) if paired and None not in paired else None,
        )
        for limit, field in (
            ("guard_count", "guard_s"),
            ("overspeed_count", "speed_saturated_s"),
        ):
            near(limit, r[limit], sum(x[field] > 0 for x in records))
        for k in keys:
            if k != "settled_s":
                near(k, r[k], mean(float(x[k]) for x in records))
    return rows


def read_neighbor(path, ident, task):
    check(re.fullmatch(r"[0-9a-f]{32}", ident), "invalid origin ID")
    for name in (ident, "v5-" + task + "-" + ident):
        neighbor = path.with_name(name + ".json")
        if neighbor.is_file():
            return json.loads(neighbor.read_text("utf-8-sig"))
    raise ValueError("missing source archive " + ident)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    rows = []
    fixed = {}
    for path in args.archives:
        data = json.loads(path.read_text("utf-8-sig"))
        source = nominal = None
        if ident := data.get("policy_source"):
            source = read_neighbor(path, ident, "robust_attitude")
        if ident := data["policy"]["reference"]["id"]:
            nominal = read_neighbor(path, ident, "attitude")
        results = audit(data, source, nominal)
        for row in results:
            if row["strategy"] in ("baseline", "compensated"):
                key = (
                    row["seed"],
                    row["profile"],
                    row["strategy"],
                    fingerprint(data["mission"]),
                )
                check(
                    fixed.setdefault(key, row["digest"]) == row["digest"],
                    "non-reproducible fixed controller",
                )
        print(data["id"], len(results), "trajectories verified")
        rows.extend(results)
    if args.csv:
        with args.csv.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    print(
        "Verified",
        len(rows),
        "trajectories,",
        sum(row["samples"] for row in rows),
        "native frames",
    )


if __name__ == "__main__":
    main()
