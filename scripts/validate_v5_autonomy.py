# 用途为从原始帧复算 RL-A 至 RL-F 的训练与复评结果。
# 参数包括归档文件或清单、训练目录与分组选项。
# 输出为策略核验结果、样本表和归档索引。
"""Reconstruct V5 RL-A to RL-F native archives. Runs without BSK-RL or torch.

Supply an exported ZIP, or an entire batch. Frozen evaluation requires
its parent training ZIP in the same directory (or --training-dir).
"""

from __future__ import annotations
import argparse
import csv
import hashlib
from functools import lru_cache
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
from zipfile import ZipFile
import numpy as np

if __package__:
    from . import validate_v5_momentum as audit, validate_v5_hierarchy as hierarchy
    from . import validate_v5_joint as joint, validate_v5_energy as energy
else:
    import validate_v5_momentum as audit
    import validate_v5_hierarchy as hierarchy
    import validate_v5_joint as joint
    import validate_v5_energy as energy

# The native BSK-RL interpreter deliberately has no web dependencies.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "sat_sim"))
import learning_autonomy as task
import learning_autonomy_guidance as guidance
import learning_momentum_core as cfg

check, near, dyn = audit.check, audit.near, audit.dyn
ARMS = ("rule", "prior", "ppo")


def check_values(label, actual, expected):
    if isinstance(expected, dict):
        check(set(actual) == set(expected), label + " fields")
        for k, v in expected.items():
            check_values(label + "." + k, actual[k], v)
    elif isinstance(expected, list):
        for a, b in zip(actual, expected, strict=True):
            check_values(label, a, b)
    elif isinstance(expected, (float, np.floating)):
        near(label, actual, expected, 1e-7)
    else:
        check(actual == expected, label)


def check_policy(mode, arm, actions, policy):
    for a in actions:
        check(task.decision(mode, a["choice"]) == a["commands"], "action names")
    if arm in ("rule", "hierarchy", "joint", "fixed", "energy"):
        return
    hierarchy.check_network(
        mode,
        policy[arm],
        [a["observation"] for a in actions],
        [a["choice"] for a in actions],
    )


def attitude(d, c, arm, t, field):
    frames, actions = t["frames"], t["actions"]
    m = dict(d["mission"], governed=True)
    mode = d["stage"]
    rollout = c[arm]
    first = frames[0]
    init = dict(
        sigma_init=first["sigma_bn"],
        omega_init=first["omega_rad_s"],
        wheelSpeeds=np.array(first["wheel_rad_s"]) * audit.RPM,
        rN=first["position_m"],
    )
    n = len(frames)
    streams = audit.inputs(
        c["seed"], n, m["uncertainty"], d["settings"]["profile"], init
    )
    check(
        m["uncertainty"] == task.NOISE
        and m["targets_deg"] == d["settings"]["targets_deg"],
        "targets or perturbations",
    )
    near("battery at reset", m["initial_soc"], d["settings"].get("initial_soc", 0.725))
    check(m["fault"] == d["settings"].get("fault"), "motor event mismatch")
    for i, leg in enumerate(m["timeline"]):
        check(
            leg["target_deg"] == m["targets_deg"][i]
            and (leg["end"] - leg["start"]) * 4 == d["settings"]["window_s"],
            "reference duration",
        )
    transitions = dyn.cluster(
        field, True, selector=True, requests=[bool(a["choice"][0]) for a in actions]
    )
    for line, expected in zip(frames, transitions, strict=True):
        check((line["cmg_active"], line["cmg_switch"]) == expected, "actuator handover")
    armed, projection = dyn.magnetic(field, actions)
    angle, rate, inside = audit.inputs_and_commands(
        field,
        frames,
        actions,
        "cmg_autonomy",
        m,
        streams,
        d["policy"]["ppo"],
        armed,
        True,
        m["cmg"]["steering"]["mode"],
        autonomy=mode,
    )
    error = dyn.integrate(field, True, m["integrator"])
    draw = audit.power(field, True, True, initial_soc=m["initial_soc"])
    near("actual load", field("attitude_w"), draw + field("cmg_w") + field("coil_w"))
    near(
        "integral of power",
        field("total_wh"),
        np.r_[0, field("attitude_w")[1:].cumsum() / 7200],
    )
    rpm = abs(field("wheel_rad_s")).max(axis=1) * audit.RPM
    legs, terminals = audit.stages(
        field, frames, rollout, m, inside, rpm, frames[-1]["seconds"], True
    )
    charges, penalty, counts = audit.dynamic_charges(field, actions, m)
    for key, value in counts.items():
        check(rollout[key] == value, key)
    near("applied handover penalties", rollout["switch_penalty"], penalty)
    idx = np.arange(len(actions)) * 8
    ticks = np.arange(n) * 0.5
    fault = m["fault"]
    offline = np.zeros(n, dtype=int)
    if mode == "D":
        offline[(ticks >= fault["start_s"]) & (ticks < fault["end_s"])] = fault["wheel"]
        mask = offline != 0
        near(
            "open motor",
            field("motor_nm")[mask, fault["wheel"] - 1],
            np.zeros(mask.sum()),
        )
    near("motor failure timeline", field("offline_wheel"), offline)
    cut = np.add.reduceat((offline[:-1] != 0).astype(float), idx) / 8
    near("elapsed failure", cut, [a["cut_fraction"] for a in actions])
    wheel_wh = np.add.reduceat(draw[1:], idx) / 7200
    near("wheel work", wheel_wh, [a["wheel_work_wh"] for a in actions])
    for a, j in zip(actions, idx, strict=True):
        missed = int(offline[j])
        x = a["input"]
        expected = [
            *a["selector_input"],
            min(2.0, wheel_wh[j // 8 - 1] * 9) if j else 0.0,
            4 * (frames[j]["soc"] - 0.6),
            frames[j]["solar_w"] / 100.0,
            x[11],
            float(bool(missed)),
            missed / 3.0,
            x[5 + missed] / 8 if missed else 0.0,
        ]
        near("additional observations", a["observation"], expected, 5e-6)
        check(bool(a["choice"][0]) == a["request_cmg"], "selection")
        if arm == "rule":
            err = math.degrees(4 * math.atan(math.hypot(*x[:3]) / 2))
            pick = err > 5 if frames[j]["cmg_active"] else err >= 25
            truth = [int(pick or bool(missed))] + [0] * (len(task.HEADS[mode]) - 1)
            if missed:
                truth[1] = 2
            check(truth == a["choice"], "same-rate rule")
        phase = a["commands"][1] if mode in ("B", "C") else None
        repair = 0.5 * a["choice"][1] if mode == "D" else 0.0
        share = 1.0 - 0.5 * a["choice"][2] if mode == "C" else 1.0
        check(
            all(
                (f["phase"], f["repair_request"], f["share_request"])
                == (phase, repair, share)
                for f in frames[j + 1 : j + 9]
            ),
            "request clock",
        )
    extra = {}
    active = 0.012 * np.maximum(0.0, wheel_wh * 3600 - 4.8)
    if mode in ("A", "C", "D"):
        extra["wheel_work"] = -0.45 * np.maximum(
            0.0, active + [a["terms"]["energy"] for a in actions]
        )
    if mode == "B":
        extra["agility"] = np.array(
            [
                0.55 * a["terms"]["holding"] + 0.6 * a["terms"]["damping"]
                for a in actions
            ]
        )
    if mode == "C":
        # Reprice stored energy on the same basis across training revisions.
        start_charge = field("soc")[idx]
        joules = (field("soc")[np.minimum(idx + 8, n - 1)] - start_charge) * 288000
        balance = joules * (1 + np.clip((0.65 - start_charge) / 0.15, 0, 2)) / 800
    if mode == "C" and m.get("curriculum"):
        extra["balance"] = balance
    elif mode == "C":
        scarcity = 1 + np.clip(
            (0.65 - field("soc")[np.minimum(idx + 8, n - 1)]) / 0.15, 0, 2
        )
        extra["reserve"] = (
            -0.35
            * scarcity
            * (active - [a["terms"]["cmg"] + a["terms"]["rods"] for a in actions])
        )
    if mode == "D":
        extra["continuity"] = cut * np.array(
            [a["terms"]["holding"] + a["terms"]["tracking"] for a in actions]
        )
        near(
            "redistributed request",
            rollout["reassigned_nms"],
            abs(field("redirect_nm")[:-1]).sum() / 2,
        )
        near(
            "blocked residual",
            rollout["unavailable_nms"],
            abs(field("unavailable_nm")[:-1]).sum() / 2,
        )
        near(
            "failed RMS",
            rollout["failed_rms_deg"],
            np.sqrt(np.mean(angle[1:][mask[:-1]] ** 2)) if any(mask[:-1]) else None,
        )
        near("motor outage", rollout["fault_s"], mask[:-1].sum() / 2)
        end = 2 * fault["end_s"]
        post = inside[end : 1 + m["timeline"][0]["end"] * 8]
        recovered = next(
            (i * 0.5 for i in range(len(post) - 40) if all(post[i : i + 41])), None
        )
        near("recovery delay", rollout["recovery_s"], recovered)
        near("post-fault dwell", rollout["post_fault_s"], post[1:].sum() / 2)
    score = audit.rewards(
        field,
        actions,
        angle,
        rate,
        inside,
        projection,
        draw,
        rpm,
        terminals,
        True,
        field("motor_nm")[:-1],
        charges=charges,
        additions=extra,
    )
    near("total reward", rollout["score"], score, 1e-6)
    recomputed = cfg.summarize(frames, actions, m, rollout["stop_reason"])
    recomputed.update(
        final_soc=frames[-1]["soc"],
        peak_wheel_w=max(draw[1:]),
        high_work_wh=draw[1:][draw[1:] > 40].sum() / 7200,
        phase_s={
            k: 0.5 * sum(f["phase"] == k for f in frames[:-1]) for k in task.PHASES
        },
    )
    for k, v in recomputed.items():
        check_values(k, rollout[k], v)
    solar = field("solar_w")[1:].sum() / 7200
    battery = (field("soc")[-1] - field("soc")[0]) * 80
    load_wh = (field("attitude_w")[1:].sum() + 22 * (n - 1)) / 7200
    clipped = solar - load_wh - battery
    if np.all((field("soc")[1:] > 0) & (field("soc")[1:] < 1)):
        near("unclipped energy", clipped, 0, 1e-8)
    comparable = score
    if mode == "C" and not m.get("curriculum"):
        comparable += float(np.sum(balance - extra["reserve"]))
    return dict(
        comparable_score=comparable,
        solar_wh=solar,
        net_wh=battery,
        load_wh=load_wh,
        clipped_wh=clipped,
        peak_state_difference=error,
        passed=len([leg for leg in legs if leg["settled_s"] is not None]),
    )


def rows_unit(x):
    return x / np.linalg.norm(x, axis=-1, keepdims=True)


def orbit_rk4(r, v, a, mu):
    """One step from each archived state, using only gravity and the applied COM force."""

    def grav(q):
        return (-mu / dyn.norm(q) ** 3)[:, None] * q + a

    k1 = grav(r)
    k2 = grav(r + v / 2)
    k3 = grav(r + v / 2 + k1 / 4)
    k4 = grav(r + v + k2 / 2)
    return r + v + (k1 + k2 + k3) / 6, v + (k1 + 2 * k2 + 2 * k3 + k4) / 6


def earth_site(epoch, t, start, velocity):
    angle = epoch * np.linalg.norm(velocity) / np.linalg.norm(start)
    axis = math.cos(angle) * rows_unit(start) + math.sin(angle) * rows_unit(velocity)
    omega = (t - epoch) * 7.292115e-5
    co, si = math.cos(omega), math.sin(omega)
    return 6378136.6 * np.array(
        [axis[0] * co - axis[1] * si, axis[1] * co + axis[0] * si, axis[2]]
    )


def check_operations(field, mode, r, v, aim, rate, executed, targets, stations):
    images = np.zeros(len(targets))
    sent = np.zeros(len(targets))
    collected = [images.copy()]
    received = [sent.copy()]
    service = []
    sites = field("site_epoch_s")
    los = field("sight_cos")
    el = field("elevation_sin")
    for t, label in enumerate(executed[1:]):
        camera = label == "observe"
        epoch = None
        watts = 0.0
        sight = elevation = None
        if camera or label == "downlink":
            possible = targets if camera else stations
            epoch = next(
                (p for p in possible if abs(p - t - 0.5) <= (36 if camera else 210)),
                None,
            )
            if epoch is not None:
                pos = earth_site(epoch, t, r[0], v[0])
                direction = rows_unit(pos - r[t])
                sight = aim[t] @ direction
                elevation = -direction @ rows_unit(pos)
                on_target = (
                    rate[t] <= 0.5
                    and elevation >= np.sin(np.deg2rad(10))
                    and sight >= np.cos(np.deg2rad(25 if camera else 70))
                )
                if on_target and camera:
                    n = possible.index(epoch)
                    space = min(1.0, 24 - images[n], 72 - (images - sent).sum())
                    if space > 1e-8:
                        images[n] += space
                        watts = 12.0
                elif on_target:
                    for j, x in enumerate(images):
                        if x == 24 and sent[j] < 24:
                            sent[j] = min(24, round(sent[j] + 0.3, 3))
                            watts = 20.0
                            break
        check(sites[t + 1] == epoch, "service window")
        if sight is not None:
            near("boresight", los[t + 1], sight)
            near("elevation", el[t + 1], elevation)
        else:
            check(los[t + 1] is None and el[t + 1] is None, "unobserved ground pass")
        collected.append(images.copy())
        received.append(sent.copy())
        service.append(watts)
    generated = np.array(collected).sum(axis=1)
    delivered = np.array(received).sum(axis=1)
    near("capture", field("image_mb"), collected)
    near("products", field("received_mb"), received)
    near("generated", field("generated_mb"), generated)
    near("delivered", field("delivered_mb"), delivered)
    near("storage", field("backlog_mb"), generated - delivered)
    near(
        "delivery gate",
        field("full_deliveries"),
        (np.asarray(received) == 24).sum(axis=1),
    )
    near("service bus", field("service_w"), [0] + service)


def orbit(d, c, arm, trace, field, *, sampled=False):
    actions, frames = trace["actions"], trace["frames"]
    m = d["mission"]
    mode = d["stage"]
    profile = d["settings"].get("energy")
    targets = energy.epochs(profile) if profile else [1280, 3160, 5440]
    stations = energy.stations(profile)
    duration = 7200 * energy.blocks(profile)
    length = len(frames) - 1
    exhausted = bool(profile and frames[-1]["soc"] == 0)
    if profile:
        check(
            m["energy"] == profile
            and m["target_epochs_s"] == targets
            and m["duration_s"] == duration
            and m["station_epochs_s"] == stations
            and m["minimum_soc"] == 0.25,
            "energy settings",
        )
        near(
            "initial charge",
            m["spacecraft"]["storedCharge_Init"],
            profile["initial_soc"] * 288000,
        )
        check(all(f["soc"] > 0 for f in frames[:-1]), "samples after battery depletion")
    check(
        len(actions) == (length + 39) // 40
        and (length == duration or (0 < length < duration and exhausted))
        and m["spacecraft"]["mass"] == 330
        and m["propellant_kg"] == 2,
        "orbital horizon and installation",
    )
    near("native clock", field("seconds"), np.arange(1 + length))
    near("owners", field("decision")[1:], np.arange(length) // 40)
    near("cadence", [a["seconds"] for a in actions], np.arange(0, length, 40))
    check(frames[0]["decision"] is None, "reset action")
    r = field("position_m")
    v = field("velocity_mps")
    radius = dyn.norm(r)
    mu = 398600436000000.0
    target = 6928136.6 + 1000 * d["settings"]["delta_km"]
    near("target", m["target_axis_m"], target)
    near("launch radius", radius[0], 6928136.6, 1e-6)
    near("circular speed", np.linalg.norm(v[0]), math.sqrt(mu / 6928136.6))
    near("launch tangent", r[0] @ v[0], 0, 1e-4)
    start = frames[0]
    if profile:
        energy.initial(c["seed"], profile, start)
    else:
        audit.inputs(
            c["seed"],
            1,
            task.NOISE,
            "normal",
            dict(
                sigma_init=start["sigma_bn"],
                omega_init=start["omega_rad_s"],
                wheelSpeeds=np.array(start["wheel_rad_s"]) * audit.RPM,
                rN=start["position_m"],
            ),
        )
    # Specific angular momentum and energy are independent of the in-app eccentric anomaly.
    h = np.cross(r, v)
    normal = rows_unit(h)
    axis = mu / (2 * mu / radius - dyn.dot(v, v))
    ampl = dyn.norm(np.cross(v, h) / mu - rows_unit(r)) * axis
    gap = target - axis
    near("semimajor axis", field("axis_m"), axis, 5e-8)
    near("axis error", field("axis_error_m"), -gap, 5e-8)
    near("radius error", field("radial_error_m"), radius - target, 5e-8)
    near("eccentricity amplitude", field("ecc_amplitude_m"), ampl, 5e-8)
    ok = (np.abs(gap) <= 100) & (ampl <= 100)
    near("orbit gate", field("inside"), ok)
    q = audit.quat(field("sigma_bn"))
    goal = audit.quat(field("goal_mrp"))
    aim = dyn.rotate(q, np.broadcast_to([0.0, 0.0, 1.0], r.shape), True)
    rate = np.degrees(dyn.norm(field("omega_rad_s")))
    err = np.degrees(
        4
        * np.arctan2(
            dyn.norm(q - np.sign(dyn.dot(q, goal))[:, None] * goal),
            dyn.norm(q + np.sign(dyn.dot(q, goal))[:, None] * goal),
        )
    )
    near("attitude", field("error_deg"), err)
    near("angular rate", field("rate_dps"), rate)
    near(
        "goal",
        np.repeat(np.array([a["target_mrp"] for a in actions]), 40, axis=0)[:length],
        field("goal_mrp")[1:],
    )
    sun = field("sun_n")
    light = field("sunlight")
    near("sun unit", dyn.norm(sun), np.ones_like(light))
    check(
        np.all((light >= 0) & (light <= 1)) and np.all(field("solar_w") >= 0),
        "illumination",
    )
    check(not np.any((light == 0) & (field("solar_w") > 1e-8)), "eclipse generation")
    near(
        "battery rate",
        field("net_w")[1:],
        (field("solar_w") - field("wheel_w").sum(axis=1) - 22 - field("activity_w"))[
            1:
        ],
        1e-7,
    )
    soc = field("soc")
    near(
        "battery state",
        soc,
        np.r_[
            profile["initial_soc"] if profile else 0.725,
            np.clip(soc[:-1] + field("net_w")[1:] / 288000, 0, 1),
        ],
    )
    near("motor envelope", np.clip(field("motor_nm"), -0.2, 0.2), field("motor_nm"))
    near(
        "electrical wheel load",
        field("wheel_w"),
        0.4 + 2 * np.maximum(0, field("motor_nm") * field("wheel_rad_s")),
    )
    check(np.max(np.abs(field("wheel_rad_s"))) <= 200 * np.pi + 1e-9, "wheel speed")
    # Legacy traces do not include the SPICE Sun distance. Bound the illumination at this
    # fixed epoch and verify array orientation, including back-face shadow.
    incident = np.maximum(0, -dyn.dot(aim, sun)) * light
    check(
        np.all(field("solar_w") <= 275 * incident + 1e-7)
        and np.all(field("solar_w") >= 274 * incident - 1e-7),
        "array pointing",
    )
    executed = field("executed")
    thrust = field("thrust_n")
    fuel = np.cumsum(abs(thrust)) / (9.80665 * 220)
    near("propellant", field("fuel_used_g"), fuel * 1000, 1e-7)
    near("remaining", field("fuel_left_g"), (2 - fuel) * 1000, 1e-7)
    near(
        "ideal velocity increment",
        field("dv_mps"),
        -9.80665 * 220 * np.log1p(-fuel / 330),
    )
    near(
        "operations power", field("activity_w"), field("service_w") + 4 * (thrust != 0)
    )
    expected = (thrust[1:] / (330 - (fuel[:-1] + fuel[1:]) / 2))[:, None] * np.cross(
        normal[:-1], rows_unit(r[:-1])
    )
    near("actual force", field("force_n")[1:], expected * 330)
    pos, vel = orbit_rk4(r[:-1], v[:-1], expected, mu)
    peak = dyn.norm(pos - r[1:]).max()
    near("orbit propagation", pos, r[1:], 1e-5)
    near("velocity propagation", vel, v[1:], 2e-8)
    check_operations(field, mode, r, v, aim, rate, executed, targets, stations)
    modes = {
        "prograde": (1, 40),
        "retrograde": (-1, 40),
        "prograde_short": (1, 10),
        "retrograde_short": (-1, 10),
    }
    score = 0.0
    prior_pointing = dyn.rotate(goal[:1], np.array([[0.0, 0.0, 1.0]]), True)[0]
    requested = dyn.rotate(goal, np.broadcast_to([0.0, 0.0, 1.0], r.shape), True)
    for j, a in enumerate(actions):
        i = j * 40
        end = min(i + 40, length)
        sl = slice(i + 1, end + 1)
        x = a["observation"]
        w = r[i] @ v[i] * math.sqrt(axis[i] / mu)
        u = axis[i] - radius[i]
        expected_state = [
            gap[i] / 1000,
            u / 1000,
            np.clip(w / 100, -2, 2),
            np.clip((gap[i] - u) / 200, -3, 3),
            (gap[i] + u) / 1000,
            min(3, abs(w) / 100),
            ampl[i] / 1000,
            1 - i / duration,
            1 - fuel[i] / 2,
            soc[i],
            light[i],
            rows_unit(r[i]) @ rows_unit(np.cross(normal[i], [1, 0, 0])),
            r[i, 0] / radius[i],
        ]
        if mode == "F":
            take = next(
                (
                    p
                    for n, p in enumerate(targets)
                    if p + 36 > i and frames[i]["image_mb"][n] < 24
                ),
                None,
            )
            send = next((p for p in stations if p + 210 > i), None)

            def align(t):
                return (
                    0.0
                    if t is None
                    else 0.5
                    + 0.5 * aim[i] @ rows_unit(earth_site(t, i, r[0], v[0]) - r[i])
                )

            def ahead(t, s):
                return 1.0 if t is None else np.clip((t - s - i) / 600.0, 0, 1)

            def remaining(t, s):
                return 0.0 if t is None else np.clip((t + s - i) / 600.0, 0, 1)

            pending = 24 * frames[i]["image_mb"].count(24) - frames[i]["delivered_mb"]
            expected_state.extend(
                [
                    int(ahead(take, 36) == 0),
                    int(ahead(send, 210) == 0),
                    pending / 72,
                    frames[i]["generated_mb"] / (24 * len(targets)),
                    frames[i]["delivered_mb"] / (24 * len(targets)),
                    ahead(take, 36),
                    ahead(send, 210),
                    align(take),
                    align(send),
                    0.5 - 0.5 * aim[i] @ sun[i],
                    min(1.0, rate[i] / 3),
                    remaining(take, 36),
                    remaining(send, 210),
                ]
            )
        near("orbital observation", x, expected_state, 2e-6)
        if arm == "rule":
            # The worker compares normalized times in float32. At exactly
            # 390 s the stored JSON decimal displays 0.649999976... .
            obs = np.array(x, dtype=np.float32)
            want = 0 if mode == "E" else 7
            if obs[9] >= np.float32(0.25):
                serve = 0
                if mode == "F":
                    if obs[15] > 0 and obs[19] < np.float32(0.65):
                        serve = 6
                    elif obs[18] < np.float32(0.65):
                        serve = 5
                want = serve or want
                burn_allowed = not serve or obs[19 if serve == 6 else 18] >= np.float32(
                    0.067
                )
                delta = obs[3] * np.float32(100)
                if (
                    burn_allowed
                    and abs(delta) > 18
                    and (abs(obs[2]) < np.float32(0.58) or obs[7] < np.float32(0.065))
                ):
                    want = (1 if delta > 0 else 3) + int(abs(delta) >= 65)
            check(a["choice"] == [want], "orbital reference")
        label = a["commands"][0]
        if label in ("downlink", "observe"):
            prior_pointing = -rows_unit(r[i] + 20 * v[i])
        elif mode == "E" or label == "charge":
            prior_pointing = -sun[i]
        near("requested activity axis", requested[i + 1], prior_pointing, 1e-8)
        blocked = False
        for second in range(i + 1, end + 1):
            applied = label
            physical = 0.0
            if label not in ("coast", "charge") and soc[second - 1] < 0.25:
                blocked = True
                applied = "coast"
            elif label in modes:
                direction, span = modes[label]
                if second > i + span:
                    applied = "coast"
                elif fuel[second - 1] + 0.45 / (9.80665 * 220) > 2:
                    blocked = True
                    applied = "coast"
                else:
                    physical = direction * 0.45
            check(
                executed[second] == applied and thrust[second] == physical,
                "gate or thrust duration",
            )
        check(blocked == a["inhibited"], "inhibit flag")
        captured = end >= 120 and bool(ok[end - 120 : end + 1].all())
        last = end == length
        if last and exhausted:
            captured = False
        low = soc[sl].min()
        dist = np.hypot(gap[end], ampl[end])
        expected_reward = dict(
            progress=0.007 * (np.hypot(gap[i], ampl[i]) - dist),
            accuracy=-0.025 * min(3.0, dist / 200.0),
            fuel=-90 * (fuel[end] - fuel[i]),
            capture=0.06 * ok[sl].mean(),
            terminal=(8 if captured else -8 - min(8, dist / 100)) if last else 0.0,
            reserve=min(0.0, low - 0.45),
            idle=-0.2 if blocked else 0.0,
        )
        if mode == "F":

            def change(key):
                return frames[end][key] - frames[i][key]

            expected_reward.update(
                imaging=0.025 * change("generated_mb"),
                data=0.03 * change("delivered_mb"),
                delivery=6 * change("full_deliveries"),
                slew=-0.02 * np.mean((err[sl] > 3) | (rate[sl] > 0.5)),
                power=-0.0001 * field("activity_w")[sl].sum(),
            )
        check_values("orbital terms", a["terms"], expected_reward)
        score += sum(expected_reward.values())
        near("step reward", a["reward"], sum(expected_reward.values()))
        near("episode reward", a["cumulative"], score, 1e-6)
    summary = c[arm]
    expected_summary = guidance.summarize(
        m, frames, actions, "battery" if exhausted else None
    )
    loop = {}
    if d.get("hierarchy"):
        expected_summary["attitude_wh"] = float(field("wheel_w")[1:].sum() / 3600)
        loop = hierarchy.verify_loop(d, trace, field, sampled=sampled)
        if d.get("joint"):
            loop.update(joint.activity(trace, field))
        if profile:
            loop.update(energy.diagnostics(trace, field, aim))
        loop.update(
            {
                "reward_" + name: math.fsum(a["terms"][name] for a in actions)
                for name in actions[0]["terms"]
            }
        )
        # Cross-check the paired outcome directly from state vectors,
        # without relying on summarize() to define a passing trajectory.
        near("absolute axis error", summary["axis_error_m"], abs(gap[-1]), 1e-7)
        near("terminal eccentric amplitude", summary["ecc_amplitude_m"], ampl[-1], 1e-7)
        near("consumption from force", summary["fuel_used_g"], fuel[-1] * 1000, 1e-7)
        near("step total", summary["score"], score, 1e-6)
        check(
            summary["slew_s"] == np.count_nonzero((err[1:] > 3) | (rate[1:] > 0.5)),
            "slew time",
        )
        near(
            "wheel energy from mechanical work",
            summary["attitude_wh"],
            (
                1.2 * length
                + 2
                * np.maximum(0, field("motor_nm")[1:] * field("wheel_rad_s")[1:]).sum()
            )
            / 3600,
        )
    check_values("orbital metrics", summary, expected_summary)
    check(
        summary["success"]
        == bool(
            not exhausted
            and ok[-121:].all()
            and (mode == "E" or frames[-1]["delivered_mb"] == 24 * len(targets))
        ),
        "success gate",
    )
    return dict(
        peak_position_residual_m=peak,
        peak_velocity_residual_mps=dyn.norm(vel - v[1:]).max(),
        **loop,
    )


def read_summary(p):
    with ZipFile(p) as z:
        return json.loads(z.read("summary.json"))


def parent_path(parent, root):
    check(
        isinstance(parent, str)
        and len(parent) == 32
        and all(ch in "0123456789abcdef" for ch in parent),
        "invalid archive id",
    )
    for suffix in (parent + ".zip", "v5-autonomy-" + parent + ".zip"):
        if (root / suffix).is_file():
            return root / suffix
    raise ValueError("Missing parent training ZIP " + parent)


def verify(path, training_dir=None, *, training_rows=None):
    d = read_summary(path)
    mode = d["stage"]
    check(
        mode in task.STAGES
        and d["settings"]["stage"] == d["mission"]["stage"] == mode
        and d["task"] == "autonomy"
        and d["format"] == task.FORMAT,
        "contract",
    )
    vehicle = dict(
        mass=330.0,
        width=1.38,
        depth=1.04,
        height=1.58,
        K=7.0,
        P=35.0,
        Ki=-1.0,
        u_max=0.2,
        maxWheelSpeed=6000.0,
        rwBasePower=0.4,
        rwElecToMechEfficiency=0.5,
        rwMechToElecEfficiency=0.0,
        basePowerDraw=-22.0,
        storedCharge_Init=288000
        * d["settings"].get("energy", d["settings"]).get("initial_soc", 0.725),
        batteryStorageCapacity=288000.0,
    )
    if mode in task.ORBIT:
        vehicle["dragCoeff"] = 0.0
        contract = dict(
            sample_s=1.0,
            interval_s=40,
            duration_s=7200 * energy.blocks(d["settings"].get("energy")),
            capacity_wh=80.0,
            thrust_n=0.45,
            isp_s=220.0,
            g0=9.80665,
            engine_w=4.0,
            tolerance_m=100.0,
            dwell_s=120,
            minimum_soc=0.25,
            solar_normal_b=[0, 0, -1],
            panel_area_m2=1.0,
            panel_efficiency=0.2,
        )
        if mode == "F":
            contract.update(
                target_epochs_s=energy.epochs(d["settings"]["energy"])
                if "energy" in d
                else [1280, 3160, 5440],
                station_epochs_s=energy.stations(d["settings"].get("energy")),
                observation_half_s=36.0,
                pass_half_s=210.0,
                image_mb=24.0,
                capture_mb_s=1.0,
                down_mb_s=0.3,
                storage_mb=72.0,
                payload_w=12.0,
                tx_w=20.0,
                min_elevation_deg=10.0,
                max_camera_angle_deg=25.0,
                max_antenna_angle_deg=70.0,
                max_rate_dps=0.5,
            )
        check_values(
            "mission contract", {k: d["mission"][k] for k in contract}, contract
        )
    check_values("hardware", d["mission"]["spacecraft"], vehicle)
    p = d["policy"]
    training = d["training_settings"]

    def steps(spec):
        return (
            180 * energy.blocks(spec.get("energy"))
            if mode in task.ORBIT
            else len(spec["targets_deg"]) * spec["window_s"] // 4
        )

    check(
        training["stage"] == mode
        and d["steps"] == steps(d["settings"])
        and p["settings"]["batch_size"] == steps(training)
        and 1 <= len(d["cases"]) <= 10
        and d["seed"] == d["cases"][0]["seed"]
        and p["algorithm"] == "PPO"
        and p["seed"] == d["training_seed"]
        and p["steps"] == len(d["training"]) * p["settings"]["batch_size"],
        "training steps",
    )
    curriculum = p.get("curriculum")
    check(
        d["mission"].get("curriculum") == curriculum
        and (curriculum is None or curriculum == task.curriculum_for(mode)),
        "training curriculum",
    )
    if curriculum == task.ORBIT_CURRICULUM:
        planned = guidance.orbit_deltas(
            p["seed"], training["delta_km"], len(d["training"])
        )
        check(
            p["settings"]["target_kl"] == 0.012
            and p["settings"]["learning_rate"] == 0.00025,
            "unrecognised orbit PPO update",
        )
        check(
            len(p["training_deltas_km"]) == len(planned), "partial altitude curriculum"
        )
        near("training altitude offsets", p["training_deltas_km"], planned, 1e-10)
    else:
        check("training_deltas_km" not in p, "unexpected training offsets")
    before, after = p["prior"], p["ppo"]
    for part in (before, after):
        expected_map = (
            "decision-40s-v1"
            if mode == "F" and curriculum == task.ORBIT_CURRICULUM
            else None
        )
        check(part.get("feature_map") == expected_map, "mission decision horizon")
        task.actor(part, mode)
    norm = sum(
        np.sum((np.array(a[k]) - np.array(b[k])) ** 2)
        for a, b in zip(before["layers"], after["layers"], strict=True)
        for k in ("weight", "bias")
    )
    near("policy update", math.sqrt(norm), p["actor_change"], 1e-6)
    check(norm > 0 and all(map(math.isfinite, d["training"])), "incomplete training")
    seen = set(range(d["training_seed"], d["training_seed"] + len(d["training"]) + 1))
    if origin := d["policy_source"]:
        source = read_summary(parent_path(origin, training_dir or path.parent))
        check(
            source["id"] == origin
            and not source["policy_source"]
            and all(
                source[k] == d[k] for k in ("training_settings", "training", "policy")
            ),
            "different parent",
        )
        seen.update(c["seed"] for c in source["cases"])
    else:
        check(d["settings"] == d["training_settings"], "training configuration changed")
    arms = ARMS
    if "hierarchy" in d:
        hierarchy.verify_sources(
            d, lambda key: read_summary(parent_path(key, training_dir or path.parent))
        )
        arms = ("rule", "ppo", "hierarchy")
    if "joint" in d:
        joint.sources(
            d,
            lambda key: read_summary(parent_path(key, training_dir or path.parent)),
            seen,
        )
        arms = (*arms, "joint")
    check(
        ("energy" in d) == ("energy" in d["settings"]), "missing energy configuration"
    )
    if "energy" in d:
        energy.sources(
            d,
            lambda key: read_summary(parent_path(key, training_dir or path.parent)),
            seen,
        )
        arms = energy.ARMS
    check(all(set(c) == {"seed", *arms} for c in d["cases"]), "branch labels")
    check_values("aggregate", d["evaluation"], task.aggregate(mode, d["cases"]))
    imitation = task.actor(before, mode)
    rows = []
    with ZipFile(path) as z:
        entries = [f"{c['seed']}/{a}.json" for c in d["cases"] for a in arms]
        if "energy" in d and not d["energy"]["source"]:
            entries.extend(
                f"training/{r['seed']}/energy{code}.json"
                for r in d["energy"]["history"]
                for code in r["results"]
            )
            for row in energy.training(z, d, check_policy, orbit):
                if training_rows is not None:
                    training_rows.append(row)
        if "joint" in d and not d["joint"]["source"]:
            entries.extend(
                f"training/{sample['seed']}/{arm}.json"
                for sample in d["joint"]["history"]
                for arm in ("hierarchy", "joint")
            )
            for row in joint.training(z, d, check_policy, orbit):
                if training_rows is not None:
                    training_rows.append(row)
        check(
            sorted(entries + ["summary.json"]) == sorted(z.namelist()),
            "unexpected trace entries",
        )
        for c in d["cases"]:
            seed = c["seed"]
            check(seed not in seen, "duplicate seed or evaluation leak")
            seen.add(seed)
            initial = None
            for arm in arms:
                raw = z.read(f"{seed}/{arm}.json")
                trace = json.loads(raw)
                check(
                    (trace["strategy"], trace["seed"], trace["stage"])
                    == (arm, seed, mode),
                    "identity",
                )
                frames, actions = trace["frames"], trace["actions"]
                if initial is None:
                    initial = frames[0]
                check(initial == frames[0], "arms did not share initial conditions")
                check_policy(mode, arm, actions, p)

                @lru_cache(None)
                def field(k):
                    return np.array([f[k] for f in frames])

                validate = attitude if mode in task.ATTITUDE else orbit
                item = validate(d, c, arm, trace, field)
                # Use the exact observation encountered by PPO for both
                # actors. Divergent trajectories are not matched states.
                if arm == "ppo":
                    different = [
                        a["seconds"]
                        for a in actions
                        if imitation(a["observation"]) != a["choice"]
                    ]
                    item["changed_vs_prior"] = len(different)
                    item["first_policy_change_s"] = different[0] if different else None
                if mode in ("B", "C"):
                    item.update(
                        {
                            name + "_s": seconds
                            for name, seconds in c[arm]["phase_s"].items()
                        }
                    )
                if mode == "C":
                    active = field("cmg_active")[:-1]
                    item["cmg_derated_s"] = (
                        sum(
                            f["cmg_applied_share"] is not None
                            and f["cmg_applied_share"] < 1 - 1e-9
                            for f in frames[:-1]
                        )
                        * 0.5
                    )
                    item["cmg_duty_s"] = active.sum() * 0.5
                if mode == "D":
                    item["motor_offline_s"] = 0.5 * np.count_nonzero(
                        field("offline_wheel")[:-1]
                    )
                field.cache_clear()
                rows.append(
                    dict(
                        id=d["id"],
                        stage=mode,
                        curriculum=curriculum,
                        training_seed=d["training_seed"],
                        policy_source=origin,
                        seed=seed,
                        arm=arm,
                        frames=len(frames),
                        decisions=len(actions),
                        raw_sha256=sha256(raw).hexdigest(),
                        **{
                            k: v
                            for k, v in c[arm].items()
                            if not isinstance(v, (list, dict))
                        },
                    )
                )
                rows[-1].update(item)
    return rows


def write_table(path, rows):
    if not path:
        return
    with path.open("w", encoding="utf-8-sig", newline="") as out:
        w = csv.DictWriter(out, list(dict.fromkeys(k for row in rows for k in row)))
        w.writeheader()
        w.writerows(rows)


def inventory(path, d, rows):
    with path.open("rb") as raw:
        digest = hashlib.file_digest(raw, "sha256").hexdigest()
    return dict(
        stage=d["stage"],
        archive=d["id"],
        curriculum=d["policy"].get("curriculum"),
        training_seed=d["training_seed"],
        policy_source=d["policy_source"],
        episodes=len(d["training"]),
        samples=" ".join(str(c["seed"]) for c in d["cases"]),
        settings=json.dumps(d["settings"], sort_keys=True, separators=(",", ":")),
        frames=sum(r["frames"] for r in rows),
        decisions=sum(r["decisions"] for r in rows),
        sha256=digest,
    )


def group_holdouts(runs):
    # Never mix initial evaluation into held-out performance. A scenario may
    # deliberately reuse seeds across models; report distinct seed counts.
    batches = {}
    for d, rows in runs:
        if (
            not d["policy_source"]
            or ("joint" in d and not d["joint"]["source"])
            or ("energy" in d and not d["energy"]["source"])
        ):
            continue
        key = json.dumps(
            [
                d["training_settings"],
                d["settings"],
                len(d["training"]),
                d["packages"],
                d["policy"].get("curriculum"),
                d.get("hierarchy", {}).get("version"),
                d.get("joint", {}).get("actor", {}).get("version"),
                d.get("joint", {}).get("episodes"),
                d.get("energy", {}).get("episodes"),
                d.get("energy", {}).get("actor", {}).get("version"),
            ],
            sort_keys=True,
        )
        batches.setdefault(key, []).append((d, rows))
    out = []
    for items in batches.values():
        d = items[0][0]
        all_cases = [case for report, _ in items for case in report["cases"]]

        def run_seed(report):
            if report.get("energy"):
                return report["energy"]["training_seed"]
            return (
                report["joint"]["training_seed"]
                if report.get("joint")
                else report["training_seed"]
            )

        unique = {
            (run_seed(report), case["seed"])
            for report, _ in items
            for case in report["cases"]
        }
        check(
            len(unique) == len(all_cases),
            "duplicate training and holdout seed in comparison",
        )
        seeds = sorted({run_seed(report) for report, _ in items})
        metrics = task.aggregate(d["stage"], all_cases)
        for branch, values in metrics.items():
            traces = [r for _, subset in items for r in subset if r["arm"] == branch]
            record = dict(
                stage=d["stage"],
                curriculum=d["policy"].get("curriculum"),
                arm=branch,
                settings=json.dumps(
                    d["settings"], sort_keys=True, separators=(",", ":")
                ),
                training_settings=json.dumps(
                    d["training_settings"], sort_keys=True, separators=(",", ":")
                ),
                packages=json.dumps(
                    d["packages"], sort_keys=True, separators=(",", ":")
                ),
                training_seeds=" ".join(map(str, seeds)),
                episodes=(d.get("energy") or d.get("joint") or {}).get(
                    "episodes", len(d["training"])
                ),
                unique_holdouts=len({c["seed"] for c in all_cases}),
                frames=sum(r["frames"] for r in traces),
                decisions=sum(r["decisions"] for r in traces),
                **{k: v for k, v in values.items() if v is not None},
            )
            if d["stage"] in task.ATTITUDE:
                for name in (
                    "solar_wh",
                    "net_wh",
                    "load_wh",
                    "clipped_wh",
                    "comparable_score",
                ):
                    record[name] = math.fsum(t[name] for t in traces) / len(traces)
            for name in ("recovery_s", "captured_s"):
                if name in values:
                    record[name.removesuffix("_s") + "_count"] = sum(
                        r.get(name) is not None for r in traces
                    )
            if branch == "ppo":
                record["changed_vs_prior"] = sum(r["changed_vs_prior"] for r in traces)
                record["sequences_changed"] = sum(
                    r["changed_vs_prior"] > 0 for r in traces
                )
            out.append(record)
    return out


def curriculum_pairs(runs, paths):
    """Pair curriculum versions by *both* seeds and the complete training and holdout conditions.

    An old C reward and a new C reward cannot be compared directly. Check
    the full physical reference trace, and use the audited per-step repricing.
    """
    pairs = {}
    for report, traces in runs:
        stage = report["stage"]
        if (
            report.get("hierarchy")
            or not report["policy_source"]
            or stage not in ("B", "C", "E", "F")
        ):
            continue
        version = "current" if report["policy"].get("curriculum") else "initial"
        condition = json.dumps(
            [report["training_settings"], report["settings"], report["packages"]],
            sort_keys=True,
        )
        for case in report["cases"]:
            seed = case["seed"]
            key = (condition, len(report["training"]), report["training_seed"], seed)
            sides = pairs.setdefault(key, {})
            check(version not in sides, "duplicate curriculum pair")
            rows = {r["arm"]: r for r in traces if r["seed"] == seed}
            check(set(rows) == set(ARMS), "incomplete curriculum comparison")
            sides[version] = (report, case, rows)
    check(pairs, "no curriculum holdout pairs")
    out = []
    for (_, episodes, train, seed), sides in pairs.items():
        check(len(sides) == 2, "unmatched curriculum holdout")
        old, a, prev = sides["initial"]
        new, b, curr = sides["current"]
        rule = f"{seed}/rule.json"
        with ZipFile(paths[old["id"]]) as z1, ZipFile(paths[new["id"]]) as z2:
            left, right = (json.loads(z.read(rule)) for z in (z1, z2))
        check(left["frames"] == right["frames"], "different reference physics")
        for x, y in zip(left["actions"], right["actions"], strict=True):
            check(
                x["choice"] == y["choice"] and x["observation"] == y["observation"],
                "different reference decisions",
            )
        orbital = old["stage"] in task.ORBIT
        score = "score" if orbital else "comparable_score"
        near(
            "matched reference score",
            prev["rule"][score],
            curr["rule"][score],
            1e-6,
        )
        arms = {
            "rule": a["rule"],
            "prior_v1": a["prior"],
            "ppo_v1": a["ppo"],
            "prior_v2": b["prior"],
            "ppo_v2": b["ppo"],
        }
        common = [
            i
            for i in range(a["rule"].get("leg_count", 0))
            if all(v["legs"][i]["settled_s"] is not None for v in arms.values())
        ]
        record = dict(
            stage=old["stage"],
            initial_soc=old["mission"].get("initial_soc"),
            delta_km=old["settings"].get("delta_km"),
            train=train,
            seed=seed,
            episodes=episodes,
            initial=old["id"],
            current=new["id"],
            reference_frames=len(left["frames"]),
            common_legs=None if orbital else len(common),
        )
        for name, item in arms.items():
            row = (curr if name.endswith("_v2") else prev)[name.split("_")[0]]
            if orbital:
                for k in (
                    "success",
                    "orbit_success",
                    "captured_s",
                    "axis_error_m",
                    "ecc_amplitude_m",
                    "firings",
                    "fuel_used_g",
                    "dv_mps",
                    "delivered_mb",
                    "full_deliveries",
                    "min_soc",
                    "score",
                ):
                    record[name + "_" + k] = item[k]
                continue
            record[name + "_passed"] = item["passed"]
            record[name + "_settled_s"] = (
                math.fsum(item["legs"][i]["settled_s"] for i in common) / len(common)
                if common
                else None
            )
            for k in ("total_wh", "solar_wh", "net_wh", "comparable_score"):
                record[name + "_" + k] = row[k]
        out.append(record)
    return out


def indexed_archives(manifest, root):
    """Resolve by V5 archive ID only. Ignore unrelated files in the data directory."""
    with manifest.open(encoding="utf-8-sig", newline="") as stream:
        expected = list(csv.DictReader(stream))
    check(expected, "empty index")
    seen = set()
    paths = []
    for row in expected:
        key = row["archive"]
        path = parent_path(key, root)
        check(key not in seen, "duplicate archive in index")
        seen.add(key)
        with path.open("rb") as raw:
            check(
                hashlib.file_digest(raw, "sha256").hexdigest() == row["sha256"],
                f"archive digest mismatch {key}",
            )
        check(read_summary(path)["id"] == key, f"wrong archive id {key}")
        paths.append(path)
    return paths, expected


def main():
    cmd = argparse.ArgumentParser(description=__doc__)
    cmd.add_argument("archives", nargs="*", type=Path)
    cmd.add_argument(
        "--from-manifest",
        type=Path,
        help="verify the ZIPs and metadata of a previous --manifest in --training-dir",
    )
    cmd.add_argument("--training-dir", type=Path)
    cmd.add_argument("--csv", type=Path)
    cmd.add_argument(
        "--manifest", type=Path, help="archive IDs, conditions, sample IDs and SHA-256"
    )
    cmd.add_argument(
        "--groups",
        type=Path,
        help="pool held-out cases by training and test conditions",
    )
    cmd.add_argument(
        "--curriculum-pairs",
        type=Path,
        help="require matched B/C/E/F holdouts and check their reference frames",
    )
    args = cmd.parse_args()
    expected = None
    if args.from_manifest:
        if args.archives or args.training_dir is None:
            cmd.error("use --from-manifest with --training-dir and no positional ZIPs")
        args.archives, expected = indexed_archives(
            args.from_manifest, args.training_dir
        )
    elif not args.archives:
        cmd.error("provide at least one archive or --from-manifest")
    runs = []
    index = []
    for path in args.archives:
        subset = verify(path, args.training_dir)
        d = read_summary(path)
        runs.append((d, subset))
        if args.manifest or expected is not None:
            entry = inventory(path, d, subset)
            if expected is not None:
                actual = {k: "" if v is None else str(v) for k, v in entry.items()}
                check(
                    actual == expected[len(index)],
                    f"archive metadata mismatch {d['id']}",
                )
            index.append(entry)
        print(
            path.stem,
            len(subset),
            "trajectories",
            sum(r["frames"] for r in subset),
            "frames",
            flush=True,
        )
    if args.curriculum_pairs:
        paths = {
            report["id"]: p for (report, _), p in zip(runs, args.archives, strict=True)
        }
        write_table(args.curriculum_pairs, curriculum_pairs(runs, paths))
    if args.groups:
        write_table(args.groups, group_holdouts(runs))
    write_table(args.manifest, index)
    write_table(args.csv, [row for _, subset in runs for row in subset])


if __name__ == "__main__":
    main()
