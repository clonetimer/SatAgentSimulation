# 用途为独立核对惯性指向控制和姿态轨迹。
# 参数包括姿态归档与可选结果路径。
# 输出为逐样本姿态和动作核对结果。
"""Independently audit V5 inertial-pointing archives without a Basilisk installation.

Reconstruct the target as a ZYX quaternion, project each MRP into the target
frame, replay the actor with NumPy, and integrate native motor/battery samples.
Only the public JSON contract is used, not any training or scoring helpers.
"""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
from statistics import mean

import numpy as np


def check(condition, label):
    if not condition:
        raise ValueError(label)


def near(name, a, b, tol=2e-9):
    if a is None or b is None:
        check(a is b, f"{name}: unexpected timeout")
        return
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    if (
        a.shape != b.shape
        or not np.all(np.isfinite(a))
        or not np.all(np.abs(a - b) <= tol)
    ):
        raise ValueError(f"{name}: mismatch, shapes {a.shape}, {b.shape}")


def quat(sigma):
    s = np.asarray(sigma)
    s2 = np.sum(s * s, axis=-1)
    q = np.concatenate(((1 - s2)[..., None], 2 * s), axis=-1)
    return q / np.linalg.norm(q, axis=-1, keepdims=True)


def target_quat(degrees):
    r, p, y = np.deg2rad(degrees) * 0.5
    a, b, c = np.cos([r, p, y])
    x, z, w = np.sin([r, p, y])
    return np.array(
        [
            a * b * c + x * z * w,
            x * b * c - a * z * w,
            a * z * c + x * b * w,
            a * b * w - x * z * c,
        ]
    )


def relative(q, target):
    # Hamilton product of target conjugate with the actual orientation.
    real = q @ target
    vector = (
        q[:, 1:] * target[0] - q[:, :1] * target[1:] - np.cross(target[1:], q[:, 1:])
    )
    angle = np.degrees(2 * np.arctan2(np.linalg.norm(vector, axis=1), np.abs(real)))
    e = vector * np.where(real[:, None] >= 0, 1, -1) / (1 + abs(real[:, None]))
    return angle, e


def actor_inputs(steps, relative_mrp, omega, speed):
    start = np.arange(len(steps)) * 8
    near("action clock", [s["seconds"] for s in steps], start * 0.5)
    principal = relative_mrp[start]
    spin = omega[start]
    w, e = np.linalg.norm(spin, axis=1), np.linalg.norm(principal, axis=1)
    obs = np.column_stack(
        (
            2 * principal,
            spin / 0.06,
            speed[start] / 80,
            np.log1p(np.rad2deg(4 * np.arctan(e)) / 0.1) / 7,
            np.log1p(np.rad2deg(w) / 0.01) / 6,
            -np.sum(principal * spin, axis=1) / np.maximum(e * w, 1e-9),
            1 - start / (len(steps) * 8),
        )
    )
    near("controller inputs", obs, [s["input"] for s in steps], 2e-6)
    return obs


def infer(obs, policy):
    hidden = obs
    for layer in policy["layers"][:-1]:
        hidden = np.tanh(hidden @ np.array(layer["weights"]).T + layer["bias"])
    last = policy["layers"][-1]
    return np.clip(hidden @ np.array(last["weights"]).T + last["bias"], -1, 1)


def audit_commands(steps, name, policy, relative_mrp, omega, speed):
    obs = actor_inputs(steps, relative_mrp, omega, speed)
    actions = np.zeros((len(steps), 2)) if name == "baseline" else infer(obs, policy)
    original = np.array([s["action"] for s in steps])
    near("actor outputs", actions, original, 4e-6)
    near(
        "positive feedback gains",
        np.exp(original * [0.65, 0.4]) * [7, 35],
        [[s["k"], s["p"]] for s in steps],
    )


def audit_path(
    run,
    name,
    mission,
    policy,
    initial,
    *,
    check_commands=audit_commands,
    adjust_costs=None,
):
    frames = run["frames"]
    steps = run["actions"]
    horizon = mission["duration_s"]
    check(
        len(steps) == mission["steps"] == horizon / 4
        and len(frames) == horizon * 2 + 1,
        "raw frame count",
    )

    def field(k):
        return np.array([f[k] for f in frames])

    time = field("seconds")
    near("native sample clock", time, np.arange(0, horizon + 0.5, 0.5))
    near(
        "decision ownership",
        [-1 if x is None else x for x in field("decision")],
        (np.arange(len(time)) - 1) // 8,
    )
    sigma = field("sigma_bn")
    omega = field("omega_rad_s")
    speed = field("wheel_rad_s")
    near("initial attitude", sigma[0], initial["sigma_init"])
    near("initial body rate", omega[0], initial["omega_init"])
    near("initial wheel speed", speed[0], np.array(initial["wheelSpeeds"]) * np.pi / 30)
    target = target_quat(mission["target_deg"])
    near("target MRP", abs(target @ quat(mission["target_mrp"])), 1)
    angle, relative_mrp = relative(quat(sigma), target)
    rate = np.rad2deg(np.linalg.norm(omega, axis=1))
    near("angle", angle, field("error_deg"))
    near("angular rate", rate, field("rate_dps"))
    inside = (angle <= 0.1) & (rate <= 0.01)
    check(np.array_equal(field("inside"), inside), "instantaneous pointing gate")
    outside = np.flatnonzero(~inside)
    first = int(outside[-1]) + 1 if len(outside) else 0
    settled = float(time[first]) if first < len(time) - 40 else None
    near("continuous hold", settled, run["settled_s"])
    near(
        "first entry",
        float(time[inside][0]) if inside.any() else None,
        run["first_entry_s"],
    )
    motors = field("motor_nm")
    near("body torque", field("torque_nm"), -motors)
    check(np.max(abs(motors)) <= 0.2 + 1e-12, "per-wheel torque bound")
    check(np.max(abs(speed)) <= 200 * math.pi + 1e-9, "wheel speed bound")
    draw = 0.4 + np.maximum(0, motors * speed) * 2
    near("native electrical power", field("wheel_w"), draw)
    watts = draw.sum(axis=1)
    energy = np.r_[0, np.cumsum(watts[1:]) / 7200]
    near("energy integral", field("energy_wh"), energy)
    soc = 58 / 80 + np.r_[0, np.cumsum(field("solar_w")[1:] - 22 - watts[1:])] / (
        7200 * 80
    )
    near("battery balance", field("soc"), soc)
    check_commands(steps, name, policy, relative_mrp, omega, speed)
    reward = {
        "tracking": -0.3 * np.log1p(10 * angle) / np.log(901),
        "holding": np.where(inside, 0.85, -0.75),
        "damping": -0.25 * np.minimum(100 * rate, 4) / (1 + 10 * angle),
        "effort": -3 * (motors**2).sum(axis=1),
        "energy": -0.048 * np.maximum(0, watts - 1.2),
    }
    components = {k: v[1:].reshape((-1, 8)).mean(axis=1) for k, v in reward.items()}
    if adjust_costs is not None:
        adjust_costs(components, frames)
    components["terminal"] = np.zeros(len(steps))
    components["terminal"][-1] = 4 if settled is not None else -4
    for key, values in components.items():
        near(key, values, [step["terms"][key] for step in steps])
    scores = sum(components.values())
    near("step reward", scores, [s["reward"] for s in steps])
    near("cumulative reward", scores.cumsum(), [s["cumulative"] for s in steps])
    torque = np.linalg.norm(motors[1:], axis=1)
    metrics = dict(
        settled_s=settled,
        terminal_error_deg=angle[-1],
        tail_rms_deg=np.linalg.norm(angle[-41:]) / np.sqrt(41),
        tail_peak_deg=angle[-41:].max(),
        tail_peak_rate_dps=rate[-41:].max(),
        mean_error_deg=angle[1:].mean(),
        torque_rms_nm=np.linalg.norm(torque) / np.sqrt(len(torque)),
        torque_peak_nm=torque.max(),
        motor_peak_nm=np.abs(motors).max(),
        saturated_s=0.5 * np.sum(np.abs(motors[1:]).max(axis=1) >= 0.2 - 1e-10),
        peak_speed_rad_s=np.abs(speed).max(),
        energy_wh=energy[-1],
        terminal_soc=soc[-1],
        score=scores.sum(),
    )
    for key, value in metrics.items():
        near(key, value, run[key])
    return metrics


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, allow_nan=False).encode("utf8")
    ).hexdigest()


def audit_contract(data, source):
    policy = data["policy"]
    mission = data["mission"]
    check(
        policy["mission"] == mission and data["steps"] == mission["steps"],
        "changed mission",
    )
    near(
        "contract",
        [
            mission[k]
            for k in ("period_s", "sample_s", "angle_deg", "rate_dps", "hold_s")
        ],
        [4, 0.5, 0.1, 0.01, 20],
    )
    spacecraft = mission["spacecraft"]
    near(
        "hardware",
        [
            spacecraft[k]
            for k in (
                "K",
                "P",
                "Ki",
                "u_max",
                "maxWheelSpeed",
                "rwBasePower",
                "rwElecToMechEfficiency",
                "rwMechToElecEfficiency",
                "basePowerDraw",
                "storedCharge_Init",
                "batteryStorageCapacity",
            )
        ],
        [7, 35, -1, 0.2, 6000, 0.4, 0.5, 0, -22, 58 * 3600, 80 * 3600],
    )
    origin = data["training_seed"]
    check(
        origin == policy["training_seed"]
        and len(data["training"]) == policy["episodes"],
        "training mismatch",
    )
    frozen = bool(data.get("policy_source"))
    cases = [data, *data["holdouts"]]
    seeds = {p["seed"] for p in cases}
    check(len(seeds) == len(cases) == data["evaluation"]["count"], "evaluation count")
    check(
        not seeds.intersection(range(origin + 1, origin + policy["episodes"] + 1)),
        "training data leak",
    )
    validation = {origin, *range(origin + 1001, origin + 1010)}
    if frozen:
        check(not seeds.intersection(validation), "initial evaluation data leak")
        check(
            source is not None
            and source["id"] == data["policy_source"]
            and not source.get("policy_source"),
            "missing training archive",
        )
        check(
            source["training"] == data["training"] and source["policy"] == policy,
            "retraining or changed actor",
        )
    else:
        check(seeds == validation, "unexpected initial evaluation")
    return cases


def audit(data, source=None):
    policy = data["policy"]
    mission = data["mission"]
    check(
        policy["format"] == "v5-attitude-1" and data["task"] == "attitude",
        "unexpected contract",
    )
    cases = audit_contract(data, source)
    rows = []
    for case in cases:
        check(
            case["learned"]["frames"][0] == case["baseline"]["frames"][0],
            "different initial truth",
        )
        for name in ("baseline", "learned"):
            run = case[name]
            metrics = audit_path(run, name, mission, policy, case["case"])
            rows.append(
                dict(
                    archive=data["id"],
                    origin=data["training_seed"],
                    seed=case["seed"],
                    strategy=name,
                    samples=len(run["frames"]),
                    digest=fingerprint(run),
                    **metrics,
                )
            )
    matched = [
        p["seed"]
        for p in cases
        if p["learned"]["settled_s"] is not None
        and p["baseline"]["settled_s"] is not None
    ]
    check(len(matched) == data["evaluation"]["both_settled"], "paired count")
    for name in ("baseline", "learned"):
        summary = data["evaluation"][name]
        items = [r for r in rows if r["strategy"] == name]
        times = [r["settled_s"] for r in items if r["settled_s"] is not None]
        paired = [r["settled_s"] for r in items if r["seed"] in matched]
        near("success count", summary["settled_count"], len(times))
        near("settled average", summary["settled_s"], mean(times) if times else None)
        near(
            "paired average",
            summary["paired_settled_s"],
            mean(paired) if paired else None,
        )
        for key in metrics:
            if key != "settled_s":
                near(key, summary[key], mean(float(r[key]) for r in items))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "archives", type=Path, nargs="+", help="Exported JSON or local archive files"
    )
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    baselines = {}
    rows = []
    for path in args.archives:
        data = json.loads(path.read_text("utf-8-sig"))
        source = None
        if ident := data.get("policy_source"):
            check(
                len(ident) == 32 and all(ch in "0123456789abcdef" for ch in ident),
                "source id",
            )
            file = path.with_name(ident + ".json")
            if not file.exists():
                file = path.with_name("v5-attitude-" + ident + ".json")
            source = json.loads(file.read_text("utf-8-sig"))
        results = audit(data, source)
        for row in results:
            if row["strategy"] == "baseline":
                key = (row["seed"], fingerprint(data["mission"]))
                check(
                    baselines.setdefault(key, row["digest"]) == row["digest"],
                    "baseline not reproducible",
                )
        rows.extend(results)
        print(data["id"], "pairs", len(results) // 2, "verified")
    if args.csv:
        with args.csv.open("w", encoding="utf8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    print(
        "Verified",
        len(rows) // 2,
        "pairs,",
        sum(r["samples"] for r in rows),
        "raw frames",
    )


if __name__ == "__main__":
    main()
