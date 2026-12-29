# 用途为独立核验整星分层控制器的模型来源与决策。
# 参数包括调用方传入的模型权重、状态与动作记录。
# 输出为分层决策和控制量校验结果。
"""Independent RL-F hierarchy checks called by validate_v5_autonomy.

Only archived samples and frozen network coefficients are used. Neither
the native simulator nor the flight arbiter is called for reconstruction.
"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

import numpy as np

if __package__:
    from . import validate_v5_momentum as audit
    from . import validate_v5_energy as energy
else:
    import validate_v5_momentum as audit
    import validate_v5_energy as energy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "sat_sim"))
import learning_autonomy as task

check, near, dyn = audit.check, audit.near, audit.dyn
norm, dot = dyn.norm, dyn.dot


def digest(actor):
    raw = json.dumps(actor, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def verify_sources(d, load):
    h = d["hierarchy"]
    check(
        d["stage"] == "F"
        and d["policy_source"]
        and h["version"] in ("rw-mission-v1", "rw-mission-v2")
        and h["mission_sha256"] == digest(d["policy"]["ppo"])
        and set(h["experts"]) == set("ABCDE"),
        "hierarchy mission source",
    )
    for s, entry in h["experts"].items():
        source = load(entry["id"])
        p = source["policy"]
        check(
            source["id"] == entry["id"]
            and source["stage"] == s
            and not source["policy_source"]
            and source["task"] == "autonomy"
            and source["format"] == task.FORMAT
            and source["settings"] == source["training_settings"]
            and source["settings"]["stage"] == s == source["mission"]["stage"]
            and p["ppo"] == entry["actor"]
            and entry["sha256"] == digest(p["ppo"])
            and p.get("curriculum")
            == entry["curriculum"]
            == source["mission"].get("curriculum")
            and p["algorithm"] == "PPO"
            and p["actor_change"] > 0
            and len(source["training"]) == entry["episodes"]
            and source["training_seed"] == p["seed"] == entry["training_seed"],
            "expert provenance " + s,
        )
        task.actor(p["ppo"], s)
        seen = {c["seed"] for c in source["cases"]} | set(
            range(p["seed"], p["seed"] + entry["episodes"] + 1)
        )
        check(
            not seen.intersection(c["seed"] for c in d["cases"]),
            "expert evaluation leak " + s,
        )


def check_network(mode, actor, observations, choices):
    """Check every action head against a separate dense-network replay."""
    cooperative = mode == "joint"
    original = (
        task.dense_actor(actor, 17, [2, 3]) if cooperative else task.actor(actor, mode)
    )
    x = np.asarray(observations, dtype=np.float32)
    check(
        x.shape == (len(choices), len(actor["schema"]["features"]))
        and np.isfinite(x).all(),
        "actor inputs",
    )
    if actor.get("feature_map"):
        # Independently reconstruct the fraction of the next decision after
        # opening, and how much of a full 40 s transmission remains available.
        x = np.column_stack(
            (
                x,
                np.clip((40.0 - 600.0 * x[:, 18:20]) / 40.0, 0, 1),
                np.clip(x[:, 15] * 72.0 / 12.0, 0, 1),
            )
        )
    for i, layer in enumerate(actor["layers"]):
        x = x @ np.transpose(np.array(layer["weight"], np.float32)) + np.array(
            layer["bias"], np.float32
        )
        if i < 2:
            x = np.tanh(x)
    limits = np.cumsum([2, 3] if cooperative else [len(g) for g in task.HEADS[mode]])
    winners = np.column_stack(
        [group.argmax(axis=1) for group in np.split(x, limits[:-1], axis=1)]
    )
    check(winners.shape == np.shape(choices), "action head count")
    # When batched float32 arithmetic puts a near tie in a different order,
    # require the single-sample result that was used in flight.
    for j in np.flatnonzero(np.any(winners != np.asarray(choices), axis=1)):
        check(original(observations[j]) == choices[j], "frozen actor")


def relative(sigma, target):
    body, goal = dyn.quat(sigma), dyn.quat(target)
    real = dot(body, goal)[:, None]
    vector = (
        body[:, 1:] * goal[:, :1]
        - body[:, :1] * goal[:, 1:]
        - np.cross(goal[:, 1:], body[:, 1:])
    )
    return vector * np.where(real < 0, -1, 1) / (1 + np.abs(real))


def attitude_step(sigma, omega, wheel, motor):
    """One second, explicit momentum equations. The recorded torque is
    latched at t and changes rotor momentum over [t,t+1)."""
    x = np.column_stack((sigma[:-1], omega[:-1]))
    torque = motor[:-1]
    h = dyn.JW * (wheel[:-1] + omega[:-1])
    inertia = dyn.LOCKED_INERTIA - dyn.JW

    def slope(y, t):
        s, w = y[:, :3], y[:, 3:]
        k = (
            (1 - dot(s, s)[:, None]) * w
            + 2 * np.cross(s, w)
            + 2 * dot(s, w)[:, None] * s
        ) / 4
        a = (-torque - np.cross(w, inertia * w + h + t * torque)) / inertia
        return np.column_stack((k, a))

    k1 = slope(x, 0)
    k2 = slope(x + k1 / 2, 0.5)
    k3 = slope(x + k2 / 2, 0.5)
    k4 = slope(x + k3, 1)
    end = x + (k1 + 2 * (k2 + k3) + k4) / 6
    q, expected = dyn.quat(sigma[1:]), dyn.quat(end[:, :3])
    near(
        "body attitude propagation",
        q,
        np.sign(dot(q, expected))[:, None] * expected,
        1e-9,
    )
    near("body rate propagation", omega[1:], end[:, 3:], 1e-9)
    near(
        "wheel angular impulse", np.diff(omega + wheel, axis=0) * dyn.JW, torque, 1e-10
    )
    return float(abs(omega[1:] - end[:, 3:]).max())


def decision(x, mission, orbit, prepared, version):
    seconds = float(x[18]) * 600
    if x[9] < 0.25:
        return 7, "reserve"
    if mission in [5, 6]:
        if float(x[mission + 13]) * 600 <= 40.0001:
            return mission, "window"
        if orbit and x[mission + 15] >= 0.5:
            return orbit, "transit"
        return mission, "acquire"
    if not prepared and (seconds <= 160 or (seconds <= 320 and not orbit)):
        return 5, "prepoint"
    if orbit:
        return orbit, "agree" if orbit == mission else "orbit"
    if mission in (1, 2, 3, 4):
        if version == "rw-mission-v2" and x[15] > 0 and x[14] == 1:
            return 6, "resume"
        return 0, "coast"
    return mission, "idle"


def small_angle_error(sigma, target):
    """Match the controller's DCM arithmetic when the two MRPs nearly agree.

    A projection divided by squared attitude error magnifies last-bit rotation
    differences. Check the DCM result against the independently formed
    relative quaternion before using it to test the same strict gain bound.
    """

    def basis(s):
        magnitude = np.linalg.norm(s)
        square = magnitude * magnitude
        t = 1.0 - square
        mat = 8.0 * np.outer(s, s)
        for i in range(3):
            j, k = (i + 1) % 3, (i + 2) % 3
            mat[i, i] = 4.0 * (2.0 * s[i] * s[i] - square) + t * t
            cross = 4.0 * s[k] * t
            mat[i, j] += cross
            mat[j, i] -= cross
        return mat / ((1.0 + square) * (1.0 + square))

    rel = basis(sigma) @ basis(target).T
    real = np.sqrt((1.0 + rel.trace()) / 4.0)
    skew = rel - rel.T
    return skew[[1, 2, 0], [2, 0, 1]] / 4 / real / (1 + real)


def gain_error(sigma, target):
    error = relative(sigma, target)
    for i in np.flatnonzero(norm(error) < 1e-7):
        directed = small_angle_error(sigma[i], target[i])
        near("DCM vs quaternion", directed, error[i], 2.0e-15)
        error[i] = directed
    return error


def verify_choices(d, trace, field, *, sampled=False):
    """Replay A–F on each actual observation, then derive mission & gain independently."""
    experts = d["hierarchy"]["experts"]
    outer = trace["actions"]
    x_all = [a["observation"] for a in outer]
    check_network(
        "F", d["policy"]["ppo"], x_all, [[a["arbitration"]["mission"]] for a in outer]
    )
    check_network(
        "E",
        experts["E"]["actor"],
        [x[:13] for x in x_all],
        [[a["arbitration"]["orbit"]] for a in outer],
    )
    prepared = False
    tracking = None
    length = len(trace["frames"]) - 1
    cooperative = trace["strategy"] in ("joint", "fixed", "energy")
    evaluator = energy.Decisions(d) if trace["strategy"] == "energy" else None
    if trace["strategy"] == "fixed":
        check(
            all(a["arbitration"]["joint"]["heads"] == [1, 0] for a in outer),
            "fixed 58% rule and expert pace",
        )
    elif cooperative and not sampled:
        co = [a["arbitration"]["joint"] for a in outer]
        check_network(
            "joint",
            d["joint"]["actor"],
            [v["observation"] for v in co],
            [v["heads"] for v in co],
        )
    counts = Counter()
    inner = []
    for action in trace["actions"]:
        v = action["arbitration"]
        x = action["observation"]
        mission, orbit = v["mission"], v["orbit"]
        final, reason = decision(x, mission, orbit, prepared, d["hierarchy"]["version"])
        if cooperative:
            co = v["joint"]
            choice, pace = co["heads"]
            check(
                type(choice) is int
                and choice in range(2)
                and type(pace) is int
                and pace in range(3),
                "joint heads",
            )
            eligible = (
                reason == "idle"
                and final == 7
                and x[9] >= np.float32(0.58)
                and x[17] < 1
            )
            opened = bool(eligible and tracking is None)
            features = [
                (x[9] - 0.75) * 4,
                x[10],
                x[22],
                x[20],
                x[21],
                x[23],
                x[15],
                x[17],
                x[18],
                x[19],
                x[7],
                int(0 < final < 5),
                int(final in (5, 6)),
                int(eligible),
                int(opened),
                int(bool(tracking)),
                inner[-1]["observation"][8] if inner else 0.0,
            ]
            near("joint observation", co["observation"], features, 2e-7)
            if opened:
                tracking = choice == 1
                counts["options"] += 1
                counts["track"] += int(tracking)
            if not eligible:
                tracking = None
            check(
                co["base"] == final
                and co["new_option"] is opened
                and co["tracking"] is tracking,
                "joint option, reserve and hold",
            )
            if tracking:
                final = 6 if x[15] > 0 and x[19] <= x[18] else 5
            if evaluator:
                final = evaluator.check_step(
                    x, final, opened, tracking, v["energy"], inner[-10:]
                )
            if tracking and final in (5, 6):
                counts["deferred"] += min(40, length - action["seconds"])
        check(
            action["choice"] == [final] and v["reason"] == reason,
            "arbitration",
        )
        periods = min(10, (length - action["seconds"] + 3) // 4)
        check(len(v["attitude"]) == periods, "inner cadence")
        inner.extend(v["attitude"])
        if final >= 5:
            prepared = final == 5
        counts[reason] += 1
        counts["changed"] += final != mission
        counts["veto"] += mission in (1, 2, 3, 4) and final not in (1, 2, 3, 4)
    start = np.arange(0, length, 4)
    near("inner decision clock", [v["seconds"] for v in inner], start)
    # New reference applies immediately to the decision at the boundary,
    # while frame t itself still describes the preceding interval.
    error = gain_error(field("sigma_bn")[start], field("goal_mrp")[start + 1])
    w = field("omega_rad_s")[start]
    rate = norm(w)
    m = norm(error)
    closing = -dot(error, w) / np.maximum(m * rate, 1.0e-9)
    power = np.r_[
        0.0,
        field("wheel_w")[1 : 1 + start[-1]].reshape((-1, 4, 3)).sum(axis=(1, 2)) / 4,
    ]
    zero = np.zeros_like(rate)
    obs = np.column_stack(
        (
            4 * (np.log1p(np.degrees(4 * np.arctan(m)) / 0.1) / 7 - 0.65),
            zero - 1,
            rate / 0.06,
            rate / 0.06 * closing,
            abs(field("wheel_rad_s")[start]).max(axis=1) / (200 * np.pi),
            zero,
            1 - start % 40 / 40,
            zero,
            np.minimum(2, power / 100),
            4 * (field("soc")[start] - 0.6),
            field("solar_w")[start] / 100,
            closing,
            zero,
            zero,
            zero,
        )
    )
    measured = [v["observation"] for v in inner]
    near("inner observation", measured, obs, 2.0e-6)
    check(all(set(v["votes"]) == set("ABCD") for v in inner), "inner actor labels")
    for stage in "ABCD":
        check_network(
            stage, experts[stage]["actor"], measured, [v["votes"][stage] for v in inner]
        )
    for v in inner:
        check(
            v["actuator"] == "rw"
            and v["recovery"]
            == ("no_failed_wheel" if v["votes"]["D"][1] else "nominal"),
            "unavailable actuator",
        )
    a, phase, c, demand = [
        np.array([v["votes"][s][j] for v in inner])
        for s, j in zip("ABCD", [0, 1, 2, 1])
    ]
    matched = np.maximum(0, -5 * dot(error, w) / np.maximum(m, 1e-12) ** 2)
    ceiling = np.where(a, np.minimum(1, np.radians(2) * 5 / np.maximum(m, 1e-12)), 1.0)
    bound = np.choose(phase, [np.ones_like(m), matched, zero, zero + 0.88])
    unpriced = np.minimum(ceiling, bound)
    gains = unpriced - c * 0.5 * np.maximum(0, unpriced - matched)
    power_limited = int(sum(gains < unpriced))
    extra = {}
    if cooperative:
        near("expert gain", [v["expert_gain"] for v in inner], gains, 2e-7)
        pace = np.repeat(
            [item["arbitration"]["joint"]["heads"][1] for item in outer], 10
        )[: len(start)]
        full = ceiling - c * 0.5 * np.maximum(0, ceiling - matched)
        capped = np.maximum(matched, np.radians(1.4) * 5 / np.maximum(m, 1e-12))
        original = gains
        gains = np.select(
            [(pace == 1) & (phase == 1), pace == 2],
            [
                np.maximum(original, original * 0.25 + full * 0.75),
                np.minimum(original, capped),
            ],
            default=original,
        )
        gains = energy.sun_start(
            trace,
            field,
            inner,
            obs,
            error,
            w,
            gains,
            pace,
            experts,
            check_network,
            evaluator is not None
            and d["settings"]["energy"].get("sun_start") in ("step", "early"),
            prepoint=evaluator is not None
            and d["settings"]["energy"].get("sun_start") == "early",
        )
        extra = dict(
            optional_slots=counts["options"],
            tracking_slots=counts["track"],
            reoriented_s=counts["deferred"],
            gain_raised=int(np.count_nonzero(gains - original > 1e-7)),
            gain_lowered=int(np.count_nonzero(original - gains > 1e-7)),
        )
    near("inner proportional gain", [v["gain_scale"] for v in inner], gains, 2.0e-7)
    check(np.all((gains >= 0) & (gains <= 1)), "gain range")
    return np.repeat(gains * 7, 4)[:length], dict(
        attitude_steps=len(inner),
        replanned=counts["changed"],
        vetoed_burn=counts["veto"],
        coast_instead=counts["coast"],
        downlink_instead=counts["resume"],
        prepoint=counts["prepoint"],
        service_reserved=counts["window"],
        cmg_requested=int(sum(a)),
        rate_limited=int(sum(ceiling < 1)),
        phase_modified=int(sum(unpriced < ceiling)),
        power_limited=power_limited,
        **extra,
        recovery_blocked=int(sum(demand > 0)),
    )


def verify_loop(d, trace, field, *, sampled=False):
    """Check RW-only dynamics independently in each arm."""
    frames = trace["frames"]
    s, w, v, u = map(field, ("sigma_bn", "omega_rad_s", "wheel_rad_s", "motor_nm"))
    peak = attitude_step(s, w, v, u)
    err = relative(s[1:-1], field("goal_mrp")[1:-1])
    k = np.full(len(frames) - 1, 7.0)
    info = {}
    combined = trace["strategy"] in ("hierarchy", "joint", "fixed", "energy")
    if combined:
        k, info = verify_choices(d, trace, field, sampled=sampled)
    # Motor command time is one sample after selecting the reference.
    # Momentum starts changing in the interval after latching that command.
    request = err * k[:-1, None] + 35 * w[1:-1]
    if combined:
        check(
            frames[1]["request_s"] is None and frames[1]["applied_k"] is None,
            "initial control",
        )
        near("initial motor request", frames[1]["requested_nm"], [0, 0, 0])
        near(
            "request clock",
            [f["request_s"] for f in frames[2:]],
            np.arange(1, len(frames) - 1),
        )
        near("applied K", [f["applied_k"] for f in frames[2:]], k[:-1], 2.0e-6)
        near("native demand", request, [f["requested_nm"] for f in frames[2:]], 2.0e-7)
    near("initial wheel torque", u[:2], np.zeros((2, 3)))
    predicted = np.clip(request, -0.2, 0.2)
    near("limited wheel torque", predicted, u[2:], 2.0e-7)
    return dict(
        peak_rate_residual_rad_s=peak,
        peak_motor_residual_nm=float(np.max(abs(predicted - u[2:]))),
        peak_speed_rpm=float(np.max(abs(v)) * 30 / np.pi),
        peak_motor_nm=float(np.max(abs(u))),
        **info,
    )
