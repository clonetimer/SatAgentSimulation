# 用途为核对连续机动中的动量管理和控制授权。
# 参数包括姿态归档、训练目录和严格检查选项。
# 输出为逐次运行和分段核验结果。
"""Audit ZIP exports from V5 continuous slews without loading simulator or policies.

For a fresh assessment provide its training ZIP as well (or keep it beside
the export). One CSV row per seed and strategy, with an optional stage CSV.
All timestamps refer to original 0.5 s samples.
"""

import argparse
import csv
import json
import re
import zipfile
from functools import lru_cache
from pathlib import Path

import numpy as np

if __package__:
    from .validate_v5_attitude import check, near, quat, relative, target_quat, infer
    from .validate_v5_robust_attitude import inputs, measurements
    from . import validate_v5_momentum_dynamics as dyn
else:
    from validate_v5_attitude import check, near, quat, relative, target_quat, infer
    from validate_v5_robust_attitude import inputs, measurements
    import validate_v5_momentum_dynamics as dyn

BRANCHES = ("baseline", "fixed", "projected", "learned")
RPM = 30 / np.pi
MAX = 200 * np.pi
DT = 0.5
JW = dyn.JW


def schedule(m):
    targets = m["targets_deg"]
    check(
        "hold_history" not in m
        or (m["rest_s"] and m["hold_history"] == "continuous-v1"),
        "hold history",
    )
    check(
        1 <= len(targets) <= 6
        and m["target_deg"] == targets[0]
        and m["target_mrp"] == m["targets_mrp"][0],
        "initial target",
    )
    check(
        all(
            len(t) == 3
            and all(
                -limit <= a <= limit for a, limit in zip(t, (180, 90, 180), strict=True)
            )
            for t in targets
        ),
        "target angles",
    )
    rows = []
    t = 0
    for cycle in range(m["cycles"]):
        for idx, goal in enumerate(m["targets_deg"]):
            rows.append(
                dict(
                    start=t,
                    end=t + m["leg_steps"],
                    target=idx,
                    target_deg=goal,
                    cycle=cycle,
                    kind="slew",
                )
            )
            t = rows[-1]["end"]
        if m["rest_s"]:
            t += m["rest_s"] // 4
            rows.append(dict(rows[-1], start=rows[-1]["end"], end=t, kind="rest"))
    check(
        rows == m["timeline"] and t == m["steps"] and t * 4 == m["duration_s"],
        "timeline",
    )
    for angle, mrp in zip(m["targets_deg"], m["targets_mrp"], strict=True):
        near("target attitude", abs(quat(mrp) @ target_quat(angle)), 1.0)
    return rows


def brake_envelope(error, ratio, transport):
    """Independently bisect each frame's feasible rate, without the flight root."""
    radius = np.linalg.norm(error, axis=1)
    axis = -error / np.maximum(radius[:, None], 1e-20)
    angle = 4 * np.arctan(radius)
    requested = ratio * radius
    coupling = abs(np.cross(axis, transport))
    inertia = abs(axis) * dyn.LOCKED_INERTIA
    lo = np.zeros_like(radius)
    hi = np.ones_like(radius)
    for _ in range(36):
        fraction = (lo + hi) * 0.5
        rate = requested * fraction
        reserve = 0.186 - rate[:, None] * coupling
        decel = np.min(0.8 * reserve / np.maximum(1e-20, inertia), axis=1)
        # One half-second command delay and one control sample before braking.
        feasible = (decel > 0) & (
            rate + rate**2 / (2 * np.maximum(1e-20, decel)) <= angle
        )
        lo = np.where(feasible, fraction, lo)
        hi = np.where(feasible, hi, fraction)
    return lo


def verify_selector(field, actions, policy, state, start, *, observation_only=False):
    """Rebuild noisy decision inputs, categorical logits and the winning request."""
    rate = dyn.norm(state[:, 3:6])
    expected = np.column_stack(
        (
            4 * (state[:, 9] - 0.65),
            2 * field("cmg_active")[start] - 1,
            rate,
            rate * state[:, 11],
            np.abs(state[:, 6:9]).max(axis=1) * 80 / MAX,
            dyn.norm(field("cmg_h_nms")[start]) / 17,
            state[:, -1],
            field("cmg_hold_remaining_s")[start] / 10,
        )
    )
    x = np.array([a["selector_input"] for a in actions], dtype=np.float32)
    near("selector observation", x, expected, 3e-6)
    if observation_only:
        return
    if policy is None:
        # Reconstruct the 4 s rule, including the new reference on a boundary.
        angle = np.degrees(
            4 * np.arctan(dyn.norm(state[:, :3].astype(np.float32).astype(float)) / 2)
        )
        choice = np.where(field("cmg_active")[start], angle > 5, angle >= 25)
        check(
            all(
                type(a["request_cmg"]) is bool and "cmg_probability" not in a
                for a in actions
            )
            and np.array_equal(choice, [a["request_cmg"] for a in actions]),
            "sampled threshold request",
        )
        return
    for i, (layer, width) in enumerate(zip(policy["layers"], (32, 32, 2), strict=True)):
        w, b = [np.asarray(layer[k], dtype=np.float32) for k in ("weights", "bias")]
        check(
            w.shape == (width, x.shape[1]) and b.shape == (width,), "selector weights"
        )
        x = x @ w.T + b
        if i != 2:
            x = np.tanh(x)
    probability = np.exp(x[:, 1].astype(float) - np.logaddexp(*x.astype(float).T))
    near(
        "selector probabilities",
        [a["cmg_probability"] for a in actions],
        probability,
        2e-6,
    )
    check(all(type(a["request_cmg"]) is bool for a in actions), "selector request type")
    check(
        np.array_equal(np.argmax(x, axis=1), [a["request_cmg"] for a in actions]),
        "categorical handover",
    )


def inputs_and_commands(
    field,
    frames,
    actions,
    branch,
    mission,
    streams,
    policy,
    armed,
    adaptive=False,
    reserve=False,
    cruise=False,
    *,
    autonomy=None,
):
    n = len(frames)
    index = np.arange(n)
    decision = (index - 1) // 8
    near("clock", field("seconds"), DT * index)
    near("owner", [-1 if x is None else x for x in field("decision")], decision)
    steps = np.arange(len(actions))
    near("decision clock", [a["seconds"] for a in actions], 4 * steps)
    check(len(steps) == decision[-1] + 1, "incomplete actions")
    ends = np.array([r["end"] for r in mission["timeline"]])
    which = np.searchsorted(ends, steps, side="right")
    near("decision reference", which, [a["stage"] for a in actions])
    stage = np.searchsorted(ends * 8, index, side="left")
    near("frame reference", stage, field("stage"))
    rate = np.degrees(dyn.norm(field("omega_rad_s")))
    near("angular speed", rate, field("rate_dps"))
    relative_mrp = np.empty((n, 3))
    angle = np.empty(n)
    for i, leg in enumerate(mission["timeline"]):
        start, end = 8 * leg["start"], min(8 * leg["end"] + 1, n)
        if start >= n - 1:
            break
        target = target_quat(leg["target_deg"])
        sl = slice(start + int(i > 0), end)
        angle[sl], _ = relative(quat(field("sigma_bn")[sl]), target)
        relative_mrp[sl], _ = measurements(
            frames[sl], leg, tuple(x[sl] for x in streams)
        )
    near("true pointing", field("error_deg"), angle)
    inside = (angle <= 0.1) & (rate <= 0.01)
    near("instantaneous gate", inside, field("inside"))
    # At a target change the previous interval owns the boundary telemetry,
    # but the action selected there must observe the NEW target.
    start = steps * 8
    rel = relative_mrp[start].copy()
    for j, leg in enumerate(mission["timeline"]):
        if j > 0 and leg["start"] < len(actions):
            boundary = 8 * leg["start"]
            _, e = relative(
                quat(field("measured_sigma_bn")[boundary : boundary + 1]),
                target_quat(leg["target_deg"]),
            )
            rel[leg["start"]] = e[0]
    body = field("measured_omega_rad_s")
    w = body[start]
    speed = field("wheel_rad_s")
    spin = speed[start]
    err = dyn.norm(rel)
    theta = np.degrees(4 * np.arctan(err))
    remaining = (ends[which] - steps) / np.diff(np.r_[0, ends])[which]
    state = np.column_stack(
        (
            rel * 2,
            w / 0.06,
            spin / 80,
            np.log1p(theta / 0.1) / 7,
            np.log1p(np.degrees(dyn.norm(w)) / 0.01) / 6,
            -dyn.dot(rel, w) / np.maximum(err * dyn.norm(w), 1e-9),
            remaining,
        )
    )
    near("slew state", [a["input"] for a in actions], state, 2e-6)
    b = field("field_b_t")[start]
    aligned = abs(dyn.dot(spin, b)) / np.maximum(1e-12, dyn.norm(spin))
    transverse = dyn.norm(np.cross(spin, b)) / np.maximum(1e-12, dyn.norm(spin))
    obs = np.column_stack(
        (
            transverse / 3e-5,
            dyn.norm(spin) / MAX,
            abs(spin).max(axis=1) / MAX,
            aligned / dyn.norm(b),
            dyn.norm(b) / 3e-5,
            field("soc")[start],
            state[:, 9:11],
            armed[start],
        )
    )
    joint = policy["format"] == "v5-momentum-2"
    hybrid = branch.startswith("cmg_")
    if joint:
        obs = np.column_stack(
            (
                obs,
                np.full(len(actions), hybrid),
                field("cmg_active")[start] if hybrid else np.zeros(len(actions)),
                spin / MAX,
                field("cmg_h_nms")[start] / 17.0 if hybrid else np.zeros_like(spin),
                state[:, :3],
                remaining,
            )
        )
    near("unload state", obs, [a["unload_input"] for a in actions], 2e-6)
    mode = branch.removeprefix("cmg_")
    throttle = np.array([a["throttle"] for a in actions])
    if autonomy:
        verify_selector(field, actions, None, state, start, observation_only=True)
    elif mode in ("rla", "cost", "dynamic", "cadence"):
        verify_selector(
            field, actions, None if mode == "cadence" else policy, state, start
        )
    elif mission.get("switching"):
        check(
            not any(
                {"selector_input", "cmg_probability", "request_cmg"} & a.keys()
                for a in actions
            ),
            "policy leaked into reference",
        )
    if mode in ("learned", "eco", "joint"):
        actor = (1 + infer(obs, policy)) / 2
        prediction = actor[:, 0]
    elif autonomy or mode in ("projected", "rla", "cost", "dynamic", "cadence"):
        prediction = np.clip(
            1.55
            * (0.5 + 0.5 * np.clip((obs[:, 2] - 0.2) / 0.7, 0, 1))
            * obs[:, 0]
            / 2.1,
            0,
            1,
        )
    else:
        prediction = np.full(len(actions), float(mode == "fixed"))
    near("frozen magnetic policy", prediction, throttle, 5e-6)
    share = None
    if autonomy == "C":
        share = field("share_request")[1:]
    elif joint and hybrid:
        expected = (
            actor[:, 1]
            if mode == "joint"
            else np.full(len(actions), float(mode != "eco"))
        )
        share = np.array([a["wheel_share"] for a in actions])
        near("frozen allocation policy", expected, share, 5e-6)
        check(((share >= 0) & (share <= 1)).all(), "allocation outside envelope")
        share = np.repeat(share, 8)[: len(frames) - 1]
        near("allocation clock", np.r_[1.0, share], field("cmg_wheel_share"))
    else:
        check(all("wheel_share" not in a for a in actions), "unexpected share")
    loaded = np.clip((abs(spin).max(axis=1, keepdims=True) * RPM - 3600) / 1500, 0, 1)
    far = np.clip((theta[:, None] - 4) / 4, 0, 1)
    normalized = (1 - far) * [0.84, -0.27] + far * (
        loaded * [-0.95, -0.46] + (1 - loaded) * [0.43, -0.46]
    )
    near("inner control", normalized, [a["action"] for a in actions], 3.0e-6)
    near(
        "no learned inner gain",
        np.zeros_like(normalized),
        [a["actor_action"] for a in actions],
    )
    gains = np.array([[a["k"], a["p"]] for a in actions])
    near(
        "feedback gains", gains, [7.0, 35.0] * np.exp(normalized * [0.65, 0.4]), 2.0e-5
    )
    check(all(f["request_s"] is None for f in frames[:2]), "initial command")
    near("bus delay", field("request_s")[2:], field("seconds")[1:-1])
    k, p = gains[decision[1:]].T
    transport = body[1:] * dyn.LOCKED_INERTIA + JW * (body[1:] + speed[1:])
    scale = field("rate_scale")[1:]
    if not branch.startswith("cmg_") or not mission["governed"]:
        limit = abs(np.cross(-relative_mrp[1:] * (k / p)[:, None], transport)).max(
            axis=1
        )
        expected = (
            np.minimum(1.0, 0.186 / np.maximum(1e-20, limit))
            if mission["governed"]
            else np.ones_like(limit)
        )
        if mission.get("wheel_brake") and not hybrid:
            expected = np.minimum(
                expected, brake_envelope(relative_mrp[1:], k / p, transport)
            )
        near("body rate governor", scale, expected, 1e-7)
    effective = (
        (k * scale)[:, None] * relative_mrp[1:]
        + p[:, None] * body[1:]
        - np.cross(body[1:], transport)
    )
    demand = np.vstack((np.zeros((2, 3)), effective[:-1])) - field("feedforward_nm")
    near(
        "FSW demand",
        demand,
        field("cmg_request_nm" if branch.startswith("cmg_") else "request_nm"),
        2e-8,
    )
    if branch.startswith("cmg_"):
        dyn.steer(
            field,
            relative_mrp[1:],
            (k, p),
            demand,
            mission["governed"],
            adaptive,
            share,
            reserve,
            cruise,
            autonomy=autonomy,
        )
    request = field("request_nm")
    clipped = np.clip(request, -0.2, 0.2)
    safe = (
        (np.clip(speed + clipped * DT / JW, -5999.5 / RPM, 5999.5 / RPM) - speed)
        * JW
        / DT
    )
    if autonomy == "D":
        safe[field("offline_wheel")[:, None] == np.arange(1, 4)] = 0.0
    near("speed guard", safe, field("safe_nm"), 2.0e-9)
    near("wheel transfer", safe, field("motor_nm"), 2.0e-9)
    near("wheel reaction", -safe, field("torque_nm"), 2.0e-9)
    near("guard event", abs(safe - clipped) > 1e-10, field("speed_limited"))
    return angle, rate, inside


def power(field, hybrid, interval=False, *, initial_soc=0.725):
    v, u = field("wheel_rad_s"), field("motor_nm")
    if interval:
        work = dyn.positive_average(v[:-1] * u[:-1], v[1:] * u[:-1])
        power = 0.4 + 2 * np.vstack((np.zeros(3), work))
    else:
        power = 0.4 + 2 * np.maximum(0, v * u)
    near("RW power", field("wheel_w"), power)
    total = power.sum(axis=1)
    near("RW energy", field("energy_wh"), np.r_[0, total[1:].cumsum() / 7200])
    load = total + field("coil_w") + 22
    if hybrid:
        load += field("cmg_w")
    expected = np.clip(
        field("soc")[:-1] + (field("solar_w")[1:] - load[1:]) / 576000, 0.0, 1.0
    )
    near("SOC balance", field("soc"), np.r_[initial_soc, expected], 1e-11)
    return total


def wheel_bound(frame, goal, dist):
    """Optimistic all-axis wheel limit with a worst-direction external impulse."""
    h = dyn.LOCKED_INERTIA * np.array(frame["omega_rad_s"]) + JW * np.array(
        frame["wheel_rad_s"]
    )
    target = dyn.rotate(target_quat(goal), dyn.rotate(quat(frame["sigma_bn"]), h, True))
    residual = abs(
        target - JW * (np.array(frame["wheel_rad_s"]) + frame["omega_rad_s"])
    ).max()
    allowance = 2 * dyn.norm(h) * np.sin(np.radians(0.05)) + (
        max(dyn.LOCKED_INERTIA) - JW
    ) * np.radians(0.01)
    return max(0.0, residual - allowance) / (0.2 + dist / 1000 + 0.0007) + 20.0


def cluster_bound(field, start, stop, goal, external):
    """Conditional bound using the observed peak spin of each rotor.
    Includes the gimbal rate envelope, even if all four best projections
    would be mutually infeasible. Not an assertion of reachability.
    """
    w = field("omega_rad_s")[start]
    rw = JW * (field("wheel_rad_s")[start] + w)
    hull = np.diag(dyn.LOCKED_INERTIA - JW) - dyn.CENTRE
    initial = hull @ w + rw + field("cmg_total_h_nms")[start]
    inertial = dyn.rotate(quat(field("sigma_bn")[start]), initial, True)
    delta = abs(dyn.rotate(target_quat(goal), inertial) - rw)
    spin = abs(field("cmg_spin_rad_s")[start : stop + 1]).max(axis=0)
    rates = max(1.0, abs(field("cmg_rate_rad_s")[start : stop + 1]).max())
    envelope = spin @ dyn.norm(
        np.cross(dyn.G[:, None], np.eye(3))
    ) + dyn.JG * rates * abs(dyn.G).sum(axis=0)
    slack = 2 * dyn.norm(initial) * np.sin(np.radians(0.05)) + (
        max(np.diag(hull)) + 4
    ) * np.radians(0.01)
    axis = np.argmax(delta - envelope)
    bound = (
        max(0.0, delta[axis] - envelope[axis] - slack)
        / (0.2 + 0.0007 + external / 1000)
        + 20
    )
    return dict(
        conditional_bound_s=bound,
        limiting_axis="XYZ"[axis],
        transfer_nms=delta[axis],
        capacity_nms=envelope[axis],
    )


def stages(field, frames, summary, m, inside, rpm, elapsed, hybrid):
    outputs = []
    planned = m["timeline"]
    stopped = summary["stop_reason"]
    check(elapsed == m["duration_s"] or stopped, "silent truncation")
    if stopped:
        check(stopped in ("battery", "wheel"), "unknown termination")
        check(
            (frames[-1]["soc"] <= 0 if stopped == "battery" else rpm[-1] >= 6000),
            "termination condition",
        )
    terminals = np.zeros(int(np.ceil(elapsed / 4)))
    for j, leg in enumerate(planned):
        start = leg["start"] * 8
        if start >= len(frames) - 1:
            break
        stop = min(len(frames) - 1, leg["end"] * 8)
        row = summary["legs"][j]
        sl = slice(start + 1, stop + 1)
        complete = stop == leg["end"] * 8 and not (stopped and stop == len(frames) - 1)
        bad = np.flatnonzero(~inside[sl])
        first = start + 1 + (bad[-1] + 1 if len(bad) else 0)
        carry = leg["kind"] == "rest" and m.get("hold_history") == "continuous-v1"
        if carry:
            # Scan through the preceding maneuver without trusting its
            # reported dwell. Earlier cycles cannot qualify this hold.
            prior = planned[j - 1]["start"] * 8
            bad = np.flatnonzero(~inside[prior + 1 : stop + 1])
            first = prior + 1 + (bad[-1] + 1 if len(bad) else 0)
        lock = max(0, stop - first) * DT
        when = max(0.0, float(first - start) * DT) if complete and lock >= 20 else None
        terminals[(stop - 1) // 8] = 4 if when is not None else -4
        bound = (
            None
            if hybrid or carry
            else wheel_bound(
                frames[start], leg["target_deg"], m["uncertainty"]["disturbance_mnm"]
            )
        )
        check(
            (row["kind"], row["target_deg"], row["window_short"])
            == (
                leg["kind"],
                leg["target_deg"],
                bound is not None and bound > (leg["end"] - leg["start"]) * 4,
            ),
            "leg contract",
        )
        data = dict(
            stage=j,
            start_s=start * DT,
            end_s=stop * DT,
            complete=complete,
            settled_s=when,
            lower_bound_s=bound,
            hold_s=lock,
            tail_rms_deg=np.mean(
                field("error_deg")[max(start + 1, stop - 40) : stop + 1] ** 2
            )
            ** 0.5,
            peak_rpm=max(rpm[start : stop + 1]),
            final_h_nms=field("momentum_nms")[stop],
            soc=field("soc")[stop],
            guard_s=field("speed_limited")[sl].any(axis=1).sum() * DT,
            rate_limited_s=np.sum(field("rate_scale")[sl] < 1 - 1e-10) * DT,
            active_s=np.sum(field("coil_w")[sl] > 1e-12) * DT,
        )
        for k in ["energy_wh", "coil_wh", "impulse_nms", "cmg_wh"]:
            if k in row:
                data[k] = frames[stop].get(k, 0.0) - frames[start].get(k, 0.0)
        switches = [
            dict(seconds=f["seconds"], reason=f["cmg_switch"])
            for f in frames[sl]
            if f.get("cmg_switch")
        ]
        check(switches == row.get("switches", []), "switch times")
        if "cmg_s" in row:
            data["cmg_s"] = (
                sum(f.get("cmg_active", False) for f in frames[start:stop]) * DT
            )
        for key, value in data.items():
            near("leg " + key, row[key], value)
        if hybrid and leg["kind"] == "slew":
            data.update(
                cluster_bound(
                    field,
                    start,
                    stop,
                    leg["target_deg"],
                    m["uncertainty"]["disturbance_mnm"],
                )
            )
            if when is not None:
                check(
                    when + 20 >= data["conditional_bound_s"] - 1e-5,
                    "violated momentum bound",
                )
        outputs.append(
            dict(
                data,
                kind=leg["kind"],
                switch_events=";".join(
                    str(x["seconds"]) + " " + x["reason"] for x in switches
                ),
            )
        )
    check(len(outputs) == len(summary["legs"]), "extra phase")
    return outputs, terminals


def verify_grants(m, events, samples=None):
    """Independent calculation from the transition clock and sensor output."""
    price = m["handover_cost"]
    goals = [target_quat(s["target_deg"]) for s in m["timeline"]]
    times = [s["end"] * 4 for s in m["timeline"]]
    prev = None
    last = 0
    total = 0.0
    for i, event in enumerate(events):
        if samples is None:
            ts = event["seconds"]
            err = event["measured_error_deg"]
            rate = event["measured_rate_dps"]
        else:
            ts, err, rate = samples[i]
        cmg = i % 2 == 0
        j = int(np.searchsorted(times, ts, side="left"))
        check(
            ts - last >= 10
            and ts % 0.5 == 0
            and j < len(times)
            and 0 <= err <= 180
            and rate >= 0
            and event["cmg"] is cmg
            and event["seconds"] == ts
            and event["stage"] == j,
            "invalid grant timing or direction",
        )
        last = ts
        measure = float(np.hypot(err, 10 * rate))
        need = float(np.clip(((err - 5) if cmg else (25 - err)) / 20, 0, 1))
        value = (1 - need) ** 2
        category = "necessary" if need == 1 else "partial"
        gain = benefit = earlier = None
        if prev is not None and all(
            abs(goals[k - 1] @ goals[k]) >= 1 - 1e-14 for k in range(prev[0] + 1, j + 1)
        ):
            earlier = prev[1]
            gain = prev[2] - measure
            benefit = float(
                np.clip((gain - price["noise_band_deg"]) / max(5, prev[2] * 0.5), 0, 1)
            )
            value += (1 - benefit) ** 2
            if not benefit:
                category = "low_return"
            elif benefit < 1:
                category = "partial"
        prev = (j, ts, measure)
        amount = price["points"] * value
        check(
            event["kind"] == category and event["previous_s"] == earlier,
            "wrong handover class or cross-target pairing",
        )
        expected = dict(
            measured_error_deg=err,
            measured_rate_dps=rate,
            burden_deg=measure,
            need=need,
            gain_deg=gain,
            progress=benefit,
            penalty=amount,
        )
        for name, v in expected.items():
            if v is None:
                check(event[name] is None, "unexpected return credit")
            else:
                near("grant " + name, event[name], v, 1e-8)
        total += amount
    return total


def dynamic_charges(field, actions, m):
    indexes = np.flatnonzero(np.diff(field("cmg_active"))) + 1
    readings = list(
        zip(
            field("seconds")[indexes],
            field("measured_error_deg")[indexes],
            field("measured_rate_dps")[indexes],
            strict=True,
        )
    )
    charged = [j for j, a in enumerate(actions) if "handover" in a]
    check(charged == ((indexes - 1) // 8).tolist(), "charged outside grant step")
    grants = [actions[j]["handover"] for j in charged]
    total = verify_grants(m, grants, readings)
    deductions = np.zeros(len(actions))
    deductions[charged] = [e["penalty"] for e in grants]
    extra = {
        kind + "_count": sum(e["kind"] == kind for e in grants)
        for kind in ("necessary", "partial", "low_return")
    }
    extra["return_count"] = sum(e["previous_s"] is not None for e in grants)
    return deductions, total, extra


def rewards(
    field,
    actions,
    angle,
    rate,
    inside,
    projection,
    draw,
    rpm,
    terminals,
    hybrid,
    motors,
    handover=None,
    charges=None,
    *,
    additions=None,
):
    def steps(a):
        return np.add.reduceat(a[1:], np.arange(0, len(a) - 1, 8)) / 8

    cost = steps(-0.048 * np.maximum(0.0, draw - 1.2))
    urgency = 0.5 + 0.5 * np.clip((rpm / 6000 - 0.2) / 0.7, 0, 1)
    spans = np.diff(np.r_[np.arange(0, len(angle) - 1, 8), len(angle) - 1])
    terms = {
        "tracking": steps(-0.30 * np.log1p(10 * angle) / np.log(901)),
        "holding": steps(np.where(inside, 0.85, -0.75)),
        "damping": steps(-0.25 * np.minimum(rate / 0.01, 4) / (1 + 10 * angle)),
        "effort": steps(np.r_[0, -3 * np.sum(motors**2, axis=1)]),
        "energy": cost / (1 - cost / 1.5),
        "terminal": terminals,
        "headroom": steps(-0.35 * field("speed_limited").any(axis=1)),
        "unloading": steps(1.55 * urgency * projection / 0.00030) * 8 / spans,
        "rods": steps(-1.05 * field("coil_w") / 2) * 8 / spans,
    }
    if hybrid:
        terms["cmg"] = steps(-0.048 * field("cmg_w"))
    if charges is not None:
        terms["handover"] = -charges
    elif handover:
        # Recount from changes of the *applied* mode, independently of
        # request logs, switch annotations and reported summary totals.
        transitions = np.not_equal(
            field("cmg_active")[1:], field("cmg_active")[:-1]
        ).astype(int)
        terms["handover"] = -handover["points"] * np.add.reduceat(
            transitions, np.arange(0, len(transitions), 8)
        )
    if additions:
        check(not terms.keys() & additions.keys(), "replacement of existing reward")
        terms.update(additions)
    for key, expected in terms.items():
        near("reward " + key, [x["terms"][key] for x in actions], expected)
    check(all(set(x["terms"]) == set(terms) for x in actions), "unattributed reward")
    score = sum(terms.values())
    near("step reward", [s["reward"] for s in actions], score)
    near("score", [s["cumulative"] for s in actions], score.cumsum(), 1.0e-7)
    return score.sum()


def audit_run(data, case, branch, run):
    check(run["seed"] == case["seed"] and run["strategy"] == branch, "trace identity")
    frames, actions = run["frames"], run["actions"]
    n = len(frames)
    m = data["mission"]
    first, end = frames[0], frames[-1]
    check(2 <= n <= m["duration_s"] * 2 + 1, "trace length")
    initial = case["case"]
    streams = inputs(case["seed"], n, m["uncertainty"], data["wheel_profile"], initial)
    near("initial attitude", first["sigma_bn"], initial["sigma_init"])
    near("initial omega", first["omega_rad_s"], initial["omega_init"])
    near(
        "initial wheel speed",
        np.array(first["wheel_rad_s"]) * RPM,
        initial["wheelSpeeds"],
    )
    near("initial position", first["position_m"], initial["rN"], 1e-6)

    @lru_cache(maxsize=None)
    def field(k):
        return np.array([f[k] for f in frames])

    hybrid = branch.startswith("cmg_")
    interval = bool(m.get("motor_work"))
    if hybrid:
        requests = (
            [a["request_cmg"] for a in actions]
            if branch in ("cmg_rla", "cmg_cadence", "cmg_cost", "cmg_dynamic")
            else None
        )
        handovers = dyn.cluster(
            field, interval, selector=bool(m.get("switching")), requests=requests
        )
        for line, expected in zip(frames, handovers, strict=True):
            check(
                (line["cmg_active"], line["cmg_switch"]) == expected,
                "actuator handover",
            )
    mode = (data.get("cmg") or {}).get("steering", {}).get("mode") if hybrid else None
    reserve = bool(mode)
    cruise = (data.get("cmg") or {}).get("cruise", {}).get("mode") if hybrid else None
    assisted = mode == "share-guard-v4"
    guarded = assisted or mode in ("margin-guard-v2", "bounded-guard-v3")
    check(
        all(
            ("cmg_cruise_rad_s" in f) == bool(cruise)
            and ("cmg_extra_nm" in f) == bool(cruise)
            and ("cmg_null_rad_s" in f) == reserve
            and ("cmg_scale_cut" in f) == reserve
            and ("cmg_guard_rad_s" in f) == guarded
            and ("cmg_share_relief" in f) == assisted
            and ("cmg_applied_share" in f) == assisted
            and (
                not assisted
                or ((f["cmg_applied_share"] is not None) == bool(f["cmg_active"]))
            )
            for f in frames
        ),
        "steering telemetry does not match selected mode",
    )
    armed, projected = dyn.magnetic(field, actions)
    angle, rate, inside = inputs_and_commands(
        field,
        frames,
        actions,
        branch,
        m,
        streams,
        data["reference"]["policy"]
        if m.get("handover_cost") and branch == "cmg_rla"
        else data["fixed_reference"]["policy"]
        if data["settings"].get("dynamic_cost") and branch == "cmg_cost"
        else data["policy"],
        armed,
        (data.get("cmg") or {}).get("rate_law") == "adaptive-v1",
        mode,
        cruise,
    )
    error = dyn.integrate(field, hybrid, m.get("integrator"))
    watts = power(field, hybrid, interval)
    summary = case[branch]
    rpm = abs(field("wheel_rad_s")).max(axis=1) * RPM
    elapsed = end["seconds"]
    legs, terminals = stages(field, frames, summary, m, inside, rpm, elapsed, hybrid)
    motors = field("motor_nm")[:-1] if interval else field("motor_nm")[1:]
    charges = None
    if data["settings"].get("dynamic_cost"):
        charges, penalty, extra_counts = dynamic_charges(field, actions, m)
    else:
        check(not any("handover" in a for a in actions), "unpriced event record")
    score = rewards(
        field,
        actions,
        angle,
        rate,
        inside,
        projected,
        watts,
        rpm,
        terminals,
        hybrid,
        motors,
        m.get("handover_cost"),
        charges,
    )
    turns = [leg for leg in legs if leg["kind"] == "slew"]
    times = [leg["settled_s"] for leg in turns if leg["settled_s"] is not None]
    torque = dyn.norm(motors)
    count = len(m["targets_deg"]) * m["cycles"]
    metrics = dict(
        elapsed_s=elapsed,
        terminal_error_deg=angle[-1],
        tail_rms_deg=np.mean(angle[-41:] ** 2) ** 0.5,
        tail_peak_deg=max(angle[-41:]),
        tail_peak_rate_dps=max(rate[-41:]),
        mean_error_deg=np.mean(angle[1:]),
        torque_rms_nm=np.mean(torque**2) ** 0.5,
        torque_peak_nm=max(torque),
        motor_peak_nm=abs(motors).max(),
        saturated_s=(abs(motors).max(axis=1) >= 0.2 - 1e-10).sum() * DT,
        energy_wh=end["energy_wh"],
        terminal_soc=end["soc"],
        peak_speed_rad_s=max(rpm) / RPM,
        leg_count=count,
        passed=len(times),
        success=int(len(times) == count and summary["stop_reason"] is None),
        completed_legs=sum(x["complete"] for x in turns),
        stopped=int(summary["stop_reason"] is not None),
        rate_limited_s=sum(leg["rate_limited_s"] for leg in legs),
        settle_mean_s=np.mean(times) if times else None,
        leg_tail_rms_deg=np.mean([leg["tail_rms_deg"] for leg in turns]),
        score=score,
        initial_h_nms=first["momentum_nms"],
        final_h_nms=end["momentum_nms"],
        peak_h_nms=field("momentum_nms").max(),
        removed_nms=first["momentum_nms"] - end["momentum_nms"],
        impulse_nms=end["impulse_nms"],
        coil_wh=end["coil_wh"],
        total_wh=end["energy_wh"] + end["coil_wh"] + end.get("cmg_wh", 0.0),
        active_s=DT * (field("coil_w")[1:] > 1.0e-12).sum(),
        guard_s=field("speed_limited")[1:].any(axis=1).sum() * DT,
        peak_rpm=max(rpm),
        end_rpm=rpm[-1],
        speed_saturated_s=DT * (rpm[1:] >= 6000).sum(),
        min_soc=min(field("soc")),
    )
    if "cmg_wh" in summary:
        metrics.update(
            cmg_wh=end.get("cmg_wh", 0.0),
            cmg_s=sum(leg["cmg_s"] for leg in legs),
            switch_count=sum(bool(f.get("cmg_switch")) for f in frames),
            gimbal_peak_rad_s=abs(field("cmg_rate_rad_s")).max() if hybrid else 0.0,
            cmg_peak_nm=dyn.norm(field("cmg_torque_nm")).max() if hybrid else 0.0,
            cmg_peak_h_nms=dyn.norm(field("cmg_h_nms")).max() if hybrid else 0.0,
            gimbal_over_s=DT
            * (abs(field("cmg_rate_rad_s")[1:]).max(axis=1) > 1.0).sum()
            if hybrid
            else 0.0,
        )
    if m.get("handover_cost"):
        if charges is None:
            penalty = m["handover_cost"]["points"] * np.count_nonzero(
                np.diff(field("cmg_active"))
            )
        else:
            metrics.update(extra_counts)
        metrics.update(switch_penalty=penalty, score_before_cost=score + penalty)
    check(
        set(metrics) == set(summary) - {"legs", "stop_reason"},
        "incomplete summary coverage",
    )
    for key, value in metrics.items():
        near(key, summary[key], value, 1e-7)
    # The gimbal torque command is held to the right of a sample. Simultaneous
    # limits on several units count once. The last sample has no elapsed time.
    if hybrid:
        motor_limit = data["cmg"]["max_motor_nm"]
        limited = abs(field("cmg_ug_nm")[:-1]).max(axis=1) >= motor_limit - 1e-10
    extra = dict(
        **dyn.reactions(field, hybrid),
        samples=n,
        step_residual=error,
        stop_reason=summary["stop_reason"],
        min_steering=min(field("cmg_steering_margin")) if hybrid else None,
        gimbal_limit_s=DT * limited.sum() if hybrid else None,
        first_gimbal_limit_s=field("seconds")[np.argmax(limited)]
        if hybrid and limited.any()
        else None,
        cruise_gimbal_limit_s=DT * (limited & (field("cmg_extra_nm")[:-1] > 0)).sum()
        if cruise
        else None,
        peak_null_rate_rad_s=dyn.norm(field("cmg_null_rad_s")).max()
        if reserve
        else None,
        peak_guard_rate_rad_s=abs(field("cmg_guard_rad_s")).max() if guarded else None,
        peak_scale_cut=field("cmg_scale_cut").max() if reserve else None,
        cruise_s=DT * (field("cmg_extra_nm")[:-1] > 0).sum() if cruise else None,
        peak_extra_nm=field("cmg_extra_nm").max() if cruise else None,
        peak_cruise_rad_s=dyn.norm(field("cmg_cruise_rad_s")).max() if cruise else None,
        extra_slowdown_s=DT * (field("cmg_scale_cut")[:-1] > 1e-9).sum()
        if reserve
        else None,
    )
    field.cache_clear()
    return metrics, legs, extra


def archived_summary(ident, base, training_dir):
    for folder in [base] + ([Path(training_dir)] if training_dir else []):
        for name in (ident, "v5-momentum-" + ident):
            path = folder / (name + ".zip")
            if path.is_file():
                with zipfile.ZipFile(path) as z:
                    return json.loads(z.read("summary.json"))
    return None


def verify_fixed(d, base, training_dir, strict, nominal):
    fixed = d["fixed_reference"]
    p = d["policy"]
    q = fixed["policy"]
    check(
        q["format"] == "v5-momentum-rla-cost-1"
        and q["mission"] == dict(p["mission"], handover_cost=nominal)
        and all(
            q[k] == p[k]
            for k in (
                "training_seed",
                "features",
                "algorithm",
                "episodes",
                "hyperparameters",
                "activation",
                "distribution",
                "ppo_steps",
                "warm_start",
            )
        )
        and len(fixed["training"]) == len(fixed["training_handovers"]) == p["episodes"]
        and np.isfinite(fixed["training"]).all(),
        "different fixed selector",
    )
    if fixed["id"] is not None:
        check(re.fullmatch("[a-f0-9]{32}", fixed["id"]), "fixed selector archive ID")
        prior = archived_summary(fixed["id"], base, training_dir)
        check(not strict or prior is not None, "missing fixed selector training ZIP")
        if prior is not None:
            check(
                not prior.get("policy_source")
                and all(
                    fixed[k] == prior[k]
                    for k in ("id", "policy", "training", "training_handovers")
                )
                and prior["settings"]
                == {k: v for k, v in d["settings"].items() if k != "dynamic_cost"},
                "fixed RL-A archive changed",
            )
    events = d["training_events"]
    check(list(map(len, events)) == d["training_handovers"], "training event count")
    costs = np.array([verify_grants(p["mission"], episode) for episode in events])
    n = 2 if p["episodes"] == 4 else 6
    check(
        fixed["training_handovers"][:n] == d["training_handovers"][:n],
        "different starting rollout",
    )
    near(
        "fixed first PPO batch",
        np.asarray(d["reference"]["training"][:n]) - fixed["training"][:n],
        nominal["points"] * np.asarray(d["training_handovers"][:n]),
        1e-7,
    )
    return costs


def verify_contract(d, base, training_dir=None, strict=False):
    """Validate sample separation, spacecraft, hardware and policy provenance."""
    p, m, cfg = d["policy"], d["mission"], d["settings"]
    source = d.get("policy_source")
    check(
        d["task"] == "momentum" and re.fullmatch("[a-f0-9]{32}", d["id"]),
        "task or archive ID",
    )
    joint = cfg.get("joint_allocation", False)
    check(m.get("integrator") in (None, "bsk-dop853-fixed-v1"), "unknown integrator")
    check(m.get("motor_work") in (None, "interval-positive-v1"), "unknown power model")
    if m.get("integrator"):
        check(d["packages"].get("scipy"), "missing tableau version")
    check(m["reward"] == "v5-momentum-1", "unexpected reward")
    switching = cfg.get("autonomous_switching", False)
    points = cfg.get("handover_cost")
    dynamic = cfg.get("dynamic_cost", False)
    check(not dynamic or points is not None, "missing dynamic price")
    check(
        ("handover_cost" in m)
        == ("handover_cost" in p["mission"])
        == (points is not None),
        "handover metadata",
    )
    if points is not None:
        nominal = dict(
            event="actual_handover",
            points=points,
            decision_s=4,
            enter_deg=25,
            leave_deg=5,
            base="v5-momentum-1",
        )
        expected = nominal.copy()
        if dynamic:
            u = cfg["uncertainty"]
            band = max(
                0.1,
                3
                * 2**0.5
                * float(np.hypot(u["attitude_sigma_deg"], 10 * u["gyro_sigma_dps"])),
            )
            expected.update(
                mode="maneuver-benefit-v1",
                rate_horizon_s=10,
                full_progress_fraction=0.5,
                noise_band_deg=m["handover_cost"]["noise_band_deg"],
            )
            near("noise floor", expected["noise_band_deg"], band)
            training_charges = verify_fixed(d, base, training_dir, strict, nominal)
        check(
            switching and 0 < points <= 10 and m["handover_cost"] == expected,
            "handover contract",
        )
        ref = d["reference"]
        old = ref["policy"]
        check(
            old["format"] == "v5-momentum-rla-1"
            and old["mission"]
            == {k: v for k, v in p["mission"].items() if k != "handover_cost"}
            and all(
                old[k] == p[k]
                for k in (
                    "training_seed",
                    "features",
                    "algorithm",
                    "episodes",
                    "hyperparameters",
                    "activation",
                    "distribution",
                    "ppo_steps",
                    "warm_start",
                )
            )
            and len(ref["training"]) == len(d["training_handovers"]) == p["episodes"]
            and np.isfinite(ref["training"]).all()
            and all(
                type(n) is int and 0 <= n <= p["mission"]["duration_s"] // 10
                for n in d["training_handovers"]
            ),
            "original selector or training handovers",
        )
        if ref["id"] is not None:
            check(
                re.fullmatch("[a-f0-9]{32}", ref["id"]), "original selector archive ID"
            )
            baseline = archived_summary(ref["id"], base, training_dir)
            check(
                not strict or baseline is not None, "missing original RL-A training ZIP"
            )
            if baseline is not None:
                check(
                    not baseline.get("policy_source")
                    and all(ref[k] == baseline[k] for k in ("id", "policy", "training"))
                    and baseline["settings"]
                    == {
                        k: v
                        for k, v in cfg.items()
                        if k not in ("handover_cost", "dynamic_cost")
                    },
                    "original RL-A archive changed",
                )
    schema = (
        "v5-momentum-rla-benefit-1"
        if dynamic
        else "v5-momentum-rla-cost-1"
        if points is not None
        else "v5-momentum-rla-1"
        if switching
        else "v5-momentum-2"
        if joint
        else "v5-momentum-1"
    )
    check(p["format"] == schema, "wrong actor")
    check(("switching" in m) == switching, "selector metadata")
    names = [
        "transverse_field",
        "wheel_momentum",
        "peak_speed",
        "aligned_fraction",
        "field_strength",
        "soc",
        "attitude_error",
        "body_rate",
        "unload_available",
    ]
    if joint:
        names.extend(
            [
                "cmg_installed",
                "cmg_active",
                "wheel_x",
                "wheel_y",
                "wheel_z",
                "cluster_x",
                "cluster_y",
                "cluster_z",
                "error_x",
                "error_y",
                "error_z",
                "leg_remaining",
            ]
        )
        check(
            cfg.get("mixed_platforms")
            and m.get("allocation")
            == dict(
                law="positive-work-v1",
                full_authority_nms=11.0,
                reserve_nms=17.0,
                actions=["magnetic_throttle", "wheel_share"],
            ),
            "allocation limits",
        )
    else:
        check("allocation" not in m, "unexpected allocation")
    if switching:
        names = [
            "log_error_centered",
            "cmg_active",
            "rate",
            "approach_rate",
            "wheel_peak",
            "cluster_momentum",
            "leg_remaining",
            "hold_remaining",
        ]
        check(
            not joint
            and not cfg["mixed_platforms"]
            and m["governed"]
            and "wheel_brake" not in m
            and d["cmg"] == m["cmg_training"]
            and bool(d["cmg"].get("rate_law")) == cfg["adaptive_slew"]
            and m["switching"]
            == dict(
                actions=["reaction_wheels", "cmg"],
                decision_s=4,
                interlock_s=0.5,
                minimum_hold_s=10,
                magnetic="projected",
                wheel_share=1,
                initial="reaction_wheels",
                training_preload_fraction=0.25,
                training_scale=[0.5, 1.5],
            ),
            "selector configuration",
        )
        check(
            p["distribution"] == "categorical"
            and p["algorithm"] == "PPO"
            and p["activation"] == "tanh"
            and p["ppo_steps"] == p["episodes"] * p["mission"]["steps"]
            and p["ppo_actor_change_l2"] > 0
            and p["warm_start"]["method"] == "synthetic-hysteresis-v1",
            "selector training",
        )
    check(
        p["features"] == names
        and len(p["layers"][-1]["bias"]) == (2 if joint or switching else 1),
        "actor inputs or outputs",
    )
    check(
        p["episodes"] == cfg["episodes"] == len(d["training"])
        and np.isfinite(d["training"]).all(),
        "training curve",
    )
    check(p["training_seed"] == d["training_seed"], "training seed")
    if points is not None:
        # The two actors start with identical weights and RNG. Until the first
        # PPO update the sampled actions must match, so ONLY grants change the
        # return. Subsequent rollouts may diverge as a result of learning.
        batch = 2 if p["episodes"] == 4 else 6
        check(
            p["hyperparameters"]["n_steps"] == batch * p["mission"]["steps"],
            "selector rollout length",
        )
        near(
            "first rollout handover charge",
            np.asarray(d["reference"]["training"][:batch]) - d["training"][:batch],
            training_charges[:batch]
            if dynamic
            else points * np.asarray(d["training_handovers"][:batch]),
            1e-7,
        )
    changed = m["targets_deg"] != cfg["targets_deg"]
    check(
        d.get("target_source") == ("custom" if changed else None)
        and (not changed or source),
        "independent target provenance",
    )
    check(
        cfg["targets_deg"] == p["mission"]["targets_deg"]
        and cfg["uncertainty"] == m["uncertainty"],
        "conditions",
    )
    check(
        d["steps"] == m["leg_steps"]
        and (m["sample_s"], m["period_s"], m["angle_deg"], m["rate_dps"], m["hold_s"])
        == (0.5, 4, 0.1, 0.01, 20),
        "gate",
    )
    check(d["wheel_profile"] in ("normal", "preloaded"), "wheel profile")
    near("wheel inertia", m["wheel_inertia"], JW)
    near("wheel guard", m["guard_rpm"], 0.5)
    near(
        "bus/actuators",
        [m["spacecraft"][k] for k in ("mass", "width", "depth", "height", "u_max")],
        [330, 1.38, 1.04, 1.58, 0.2],
    )
    near(
        "rods",
        [
            m["magnetic"][k]
            for k in (
                "limit_am2",
                "gain",
                "am2_per_a",
                "coil_ohm",
                "start",
                "stop",
                "rate_fraction",
            )
        ],
        [10, 0.005, 10, 2, 0.2, 0.1, 0.93],
    )
    schedule(m)
    schedule(p["mission"])
    check("wheel_brake" not in p["mission"], "no brake preset during training")
    if "wheel_brake" in m:
        check(
            source
            and m["governed"]
            and m["wheel_brake"]
            == dict(
                mode="stopping-distance-v1", acceleration_fraction=0.8, response_s=1.0
            ),
            "wheel-only braking contract",
        )
    for installation in (d.get("cmg"), m.get("cmg_training")):
        if installation and "steering" in installation:
            mode = installation["steering"].get("mode")
            guard = (
                dict(
                    guard_arm_nms=4.0,
                    guard_target_nms=1.5,
                    guard_gain_s_inv=0.75,
                    guard_torque_nm=0.45,
                    guard_rate_rad_s=0.14,
                )
                if mode in ("margin-guard-v2", "bounded-guard-v3", "share-guard-v4")
                else {}
            )
            if mode == "share-guard-v4":
                guard["share_lookahead_s"] = 1.0
            check(
                mode
                in (
                    "null-motion-v1",
                    "margin-guard-v2",
                    "bounded-guard-v3",
                    "share-guard-v4",
                )
                and installation.get("rate_law") == "adaptive-v1"
                and installation["steering"]
                == dict(
                    mode=mode,
                    **guard,
                    target_nms=5.0,
                    ramp_nms=1.0,
                    reserve_nms=3.0,
                    min_factor=0.25,
                    null_rate_rad_s=0.1,
                    null_gain_s_inv=0.4,
                    null_damping_nms=1.0,
                    rate_gain_s_inv=0.25,
                    high_load_nms=9.0,
                    damping_sq=0.6,
                    command_limit_rad_s=0.65,
                ),
                "steering reserve configuration",
            )
    check(
        bool(cfg.get("steering_reserve"))
        == bool((m.get("cmg_training") or {}).get("steering")),
        "original training steering",
    )
    check("cruise" not in (m.get("cmg_training") or {}), "cruise in training hardware")
    if d.get("cmg"):
        hw = d["cmg"]
        if "cruise" in hw:
            # Retain the first quick-slew experiments as independently auditable controls.
            law = hw["cruise"].get("mode") if isinstance(hw["cruise"], dict) else None
            check(
                d.get("policy_source")
                and hw.get("rate_law") == "adaptive-v1"
                and hw.get("steering", {}).get("mode") == "share-guard-v4"
                and law in {"cruise-v1", "cruise-v2"}
                and hw["cruise"]
                == dict(
                    mode=law,
                    **({"null_accel_nm": 0.012} if law == "cruise-v2" else {}),
                    entry_s=4,
                    ramp_s=3,
                    gyro_max_nm=0.38,
                    frame_rate_norm_rad_s=0.2,
                    max_h_nms=12,
                    min_steering_nms=5.4,
                    search_rad=1,
                    samples=21,
                    null_cap_rad_s=0.06,
                    return_cap_rad_s=0.08,
                ),
                "cruise steering contract",
            )
        check(hw.get("rate_law") in (None, "adaptive-v1"), "unrecognized steering law")
        if hw.get("rate_law"):
            check(m["governed"], "agile slews require governance")
            near(
                "adaptive slew",
                [hw["max_slew_rate_rad_s"], hw["gyro_fraction"], hw["damping_sq"]],
                [0.052, 0.85, 0.70],
            )
        near("CMG axes", hw["gimbal_axes"], dyn.G)
        near("wheel axes", hw["spin_axes"], dyn.S)
        near(
            "CMG constants",
            [
                hw[k]
                for k in (
                    "spin_inertia",
                    "transverse_inertia",
                    "gimbal_inertia",
                    "spin_rad_s",
                    "max_motor_nm",
                    "max_rate_rad_s",
                    "enter_deg",
                    "leave_deg",
                    "hold_s",
                    "base_power_w",
                    "efficiency",
                    "slew_rate_rad_s",
                )
            ],
            [1, 0.5, 0.01, 10, 0.4, 1, 25, 5, 10, 0.4, 0.5, 0.029],
        )
        check(
            hw["centred_inclusive_inertia"]
            and hw["native"] == "Basilisk.VSCMGStateEffector",
            "native cluster",
        )
    for key, value in p["mission"].items():
        if changed and key in {
            "target_deg",
            "target_mrp",
            "targets_deg",
            "targets_mrp",
        }:
            continue
        if key not in {
            "timeline",
            "leg_steps",
            "cycles",
            "rest_s",
            "governed",
            "duration_s",
            "steps",
        }:
            check(m[key] == value, "training configuration " + key)
    samples = [c["seed"] for c in d["cases"]]
    check(
        len(set(samples)) == len(samples) == d["evaluation"]["count"]
        and samples[0] == d["seed"],
        "batch samples",
    )
    if not source:
        check(
            bool(cfg.get("adaptive_slew"))
            == bool((d.get("cmg") or {}).get("rate_law")),
            "training envelope",
        )
        check(
            m.get("cmg_training") == d.get("cmg")
            if cfg.get("mixed_platforms") or switching
            else not (d.get("cmg") or {}).get("steering"),
            "training steering",
        )
        check(d["training_seed"] == d["seed"] and m == p["mission"], "training run")
        return "training"
    check(
        source != d["id"] and re.fullmatch("[a-f0-9]{32}", source),
        "training archive ID",
    )
    first = d["training_seed"]
    check(
        not any(first <= s <= first + p["episodes"] for s in samples),
        "training seed reused",
    )
    original = archived_summary(source, base, training_dir)
    if original is not None:
        check(
            original["id"] == source and not original.get("policy_source"),
            "origin",
        )
        for key in (
            "policy",
            "training",
            "training_seed",
            "settings",
            "task",
            "reference",
            "training_handovers",
            "training_events",
            "fixed_reference",
        ):
            check(original.get(key) == d.get(key), "frozen " + key)
        return "matched"
    check(not strict, "missing training ZIP " + source)
    return "embedded_only"


def aggregate(rows, legs, reference):
    summed = {"passed", "completed_legs", "leg_count", "success", "stopped"}
    check(set(reference) == set(rows[0]), "aggregate schema")
    for key in reference:
        if key == "settle_mean_s":
            times = [
                x["settled_s"]
                for x in legs
                if x["kind"] == "slew" and x["settled_s"] is not None
            ]
            value = np.mean(times) if times else None
        else:
            fn = sum if key in summed else np.mean
            value = fn([r[key] for r in rows])
        near("aggregate " + key, reference[key], value, 1e-7)


def audit(path, training_dir=None, strict=False):
    """Process one branch at a time, avoiding loading entire long histories."""
    path = Path(path)
    records, stages_out = [], []
    with zipfile.ZipFile(path) as z:
        d = json.loads(z.read("summary.json"))
        if path.with_suffix(".json").exists():
            check(
                d == json.loads(path.with_suffix(".json").read_bytes()),
                "server summary differs",
            )
        provenance = verify_contract(d, path.parent, training_dir, strict)
        branches = (
            BRANCHES + tuple("cmg_" + k for k in BRANCHES) if d.get("cmg") else BRANCHES
        )
        if d["settings"].get("autonomous_switching"):
            branches = (
                ("cmg_cadence", "cmg_rla", "cmg_cost", "cmg_dynamic")
                if d["settings"].get("dynamic_cost")
                else ("cmg_cadence", "cmg_rla", "cmg_cost")
                if d["settings"].get("handover_cost")
                else ("cmg_projected", "cmg_rla")
            )
        if d.get("cmg") and d["settings"].get("joint_allocation"):
            branches += ("cmg_eco", "cmg_joint")
        check(set(d["evaluation"]) == {"count", *branches}, "batch strategies")
        expected = {"summary.json"} | {
            f"{c['seed']}/{k}.json" for c in d["cases"] for k in branches
        }
        check(
            len(expected) == len(z.namelist()) and set(z.namelist()) == expected,
            "archive layout",
        )
        for branch in branches:
            rows, legs = [], []
            for c in d["cases"]:
                key = f"{c['seed']}/{branch}.json"
                check(set(c) == {"seed", "case", *branches}, "sample strategies")
                try:
                    with z.open(key) as stream:
                        metrics, turns, extra = audit_run(
                            d, c, branch, json.load(stream)
                        )
                except (KeyError, ValueError, IndexError) as e:
                    raise ValueError(f"{path.name} / {key}: {e}") from e
                ident = dict(
                    archive=d["id"],
                    origin=d.get("policy_source", d["id"]),
                    source=provenance,
                    training_seed=d["training_seed"],
                    seed=c["seed"],
                    branch=branch,
                    profile=d["wheel_profile"],
                    integrator=d["mission"].get("integrator", "bsk-rk4"),
                    motor_work=d["mission"].get("motor_work", "legacy"),
                    training_integrator=d["policy"]["mission"].get(
                        "integrator", "bsk-rk4"
                    ),
                )
                records.append(dict(**ident, **metrics, **extra))
                stages_out.extend(dict(**ident, **t) for t in turns)
                rows.append(metrics)
                legs.extend(turns)
            aggregate(rows, legs, d["evaluation"][branch])
    return records, stages_out


def write_rows(output, rows):
    if not rows:
        return
    with open(output, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(
            f, fieldnames=list(dict.fromkeys(k for row in rows for k in row))
        )
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("archives", nargs="+", type=Path)
    ap.add_argument("--training-dir", type=Path)
    ap.add_argument(
        "--strict",
        action="store_true",
        help="Require source policy ZIP for each reassessment",
    )
    ap.add_argument(
        "--runs", type=Path, help="Write one CSV record per seed and controller"
    )
    ap.add_argument(
        "--stages",
        type=Path,
        help="Write settling, power and handovers by scheduled stage",
    )
    args = ap.parse_args()
    records, stages_out = [], []
    for path in args.archives:
        rows, legs = audit(path, args.training_dir, args.strict)
        records.extend(rows)
        stages_out.extend(legs)
        print(
            f"{path.name} OK ({rows[0]['source']}) {len(rows)} traces, "
            f"{sum(x['samples'] for x in rows)} frames, "
            f"max {rows[0]['integrator']} residual "
            f"{max(x['step_residual'] for x in rows):.3g}",
            flush=True,
        )
    if args.runs:
        write_rows(args.runs, records)
    if args.stages:
        write_rows(args.stages, stages_out)


if __name__ == "__main__":
    main()
