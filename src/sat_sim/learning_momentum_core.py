"""V5 momentum experiments. Common hardware and limits, in SI units."""

from math import atan, degrees, hypot, pi
from statistics import mean

import numpy as np

if __package__:
    from . import learning_attitude_core as ac
else:
    import learning_attitude_core as ac

OMEGA_MAX = 200 * pi
M_MAX = 10.0
# Nominal rotor speed and axes are shared by the first-window estimate
# and the actual native CMG installation.
CMG_JS, CMG_JT, CMG_IG = 1.0, 0.5, 0.01
CMG_SPIN, CMG_MAX_RATE = 10.0, 1.0
BETA = np.arctan(np.sqrt(2.0))
AZ = np.arange(4) * np.pi / 2
CMG_S0 = np.stack([-np.sin(AZ), np.cos(AZ), np.zeros(4)], axis=1)
CMG_G = np.stack(
    [np.sin(BETA) * np.cos(AZ), np.sin(BETA) * np.sin(AZ), np.full(4, np.cos(BETA))],
    axis=1,
)
GAIN = 1 / 200
AM2_PER_A = 10.0
OHM = 2.0
TORQUE_RESERVE = 0.93
START = 0.20
STOP = 0.10


TASK = "momentum"
HOLD_HISTORY = "continuous-v1"
INTEGRATOR = "bsk-dop853-fixed-v1"
MOTOR_WORK = "interval-positive-v1"
# Optional reassessment of the wheel-only reference, independent of the
# trained policy. Leave one command delay and one sampling interval to react.
WHEEL_BRAKE = dict(
    mode="stopping-distance-v1",
    acceleration_fraction=0.8,
    response_s=2 * ac.SAMPLE,
)
FORMAT = "v5-momentum-1"
JOINT_FORMAT = "v5-momentum-2"
SWITCH_FORMAT = "v5-momentum-rla-1"
COST_FORMAT = "v5-momentum-rla-cost-1"
CMG_ENTER, CMG_LEAVE, CMG_HOLD = 25.0, 5.0, 10.0
SWITCHING = {
    "actions": ["reaction_wheels", "cmg"],
    "decision_s": ac.PERIOD,
    "interlock_s": ac.SAMPLE,
    "minimum_hold_s": CMG_HOLD,
    "magnetic": "projected",
    "wheel_share": 1.0,
    "initial": "reaction_wheels",
    "training_preload_fraction": 0.25,
    "training_scale": [0.5, 1.5],
}
SWITCH_FEATURES = (
    "log_error_centered",
    "cmg_active",
    "rate",
    "approach_rate",
    "wheel_peak",
    "cluster_momentum",
    "leg_remaining",
    "hold_remaining",
)
SWITCH_BRANCHES = ("cmg_projected", "cmg_rla")
COST_BRANCHES = ("cmg_cadence", "cmg_rla", "cmg_cost")
DYNAMIC_BRANCHES = (*COST_BRANCHES, "cmg_dynamic")
DYNAMIC_FORMAT = "v5-momentum-rla-benefit-1"


def cost_contract(points):
    """Score the executed handover once, independent of the requesting policy."""
    if not 0 < points <= 10:
        raise ValueError("Invalid cost per executed handover")
    return dict(
        event="actual_handover",
        points=points,
        decision_s=ac.PERIOD,
        enter_deg=CMG_ENTER,
        leave_deg=CMG_LEAVE,
        base=FORMAT,
    )


def dynamic_contract(points, uncertainty):
    """Only the score changes. Use configured sensor scales, not privileged truth."""
    band = max(
        ac.ANGLE_DEG,
        3
        * 2**0.5
        * hypot(
            uncertainty["attitude_sigma_deg"], CMG_HOLD * uncertainty["gyro_sigma_dps"]
        ),
    )
    return dict(
        **cost_contract(points),
        mode="maneuver-benefit-v1",
        rate_horizon_s=CMG_HOLD,
        noise_band_deg=band,
        full_progress_fraction=0.5,
    )


def charge_handover(contract, previous, stage, seconds, active, angle, rate):
    """Price an executed transfer using only samples available at its grant.

    Between the nominal thresholds retain partial credit for useful authority.
    A return on the same reference must also reduce the pointing and braking
    burden. Do not reward gratuitous switching even at maximum benefit.
    """
    span = CMG_ENTER - CMG_LEAVE
    demand = min(1.0, max(0.0, (angle - CMG_LEAVE) / span))
    need = demand if active else 1.0 - demand
    burden = hypot(angle, contract["rate_horizon_s"] * rate)
    progress = gain = None
    kind = "necessary" if need == 1.0 else "partial"
    charge = (1 - need) ** 2
    if previous is not None:
        if previous["cmg"] == active or seconds - previous["seconds"] < CMG_HOLD:
            raise ValueError("Invalid handover sequence")
        gain = previous["burden_deg"] - burden
        scale = max(
            CMG_LEAVE, contract["full_progress_fraction"] * previous["burden_deg"]
        )
        progress = min(1.0, max(0.0, (gain - contract["noise_band_deg"]) / scale))
        charge += (1 - progress) ** 2
        if progress == 0.0:
            kind = "low_return"
        elif progress < 1.0:
            kind = "partial"
    return dict(
        seconds=seconds,
        stage=stage,
        cmg=active,
        measured_error_deg=angle,
        measured_rate_dps=rate,
        burden_deg=burden,
        previous_s=previous["seconds"] if previous is not None else None,
        gain_deg=gain,
        progress=progress,
        need=need,
        kind=kind,
        penalty=contract["points"] * charge,
    )


def same_reference(a, b):
    # A dwell, a repeated target or an equivalent Euler description is no
    # change in demand. Returning to an earlier target after a slew is.
    return abs(float(ac.quaternion(a) @ ac.quaternion(b))) >= 1 - 1e-14


def cadence_request(state, current):
    # Use the measured attitude against the *new* reference at leg boundaries.
    angle = degrees(4 * atan(hypot(*current[:3]) / 2))
    return angle > CMG_LEAVE if state[1] > 0 else angle >= CMG_ENTER


# The same energy costs and pointing criteria apply to both policies.
ALLOCATION = {
    "law": "positive-work-v1",
    "full_authority_nms": 11.0,
    "reserve_nms": 17.0,
    "actions": ["magnetic_throttle", "wheel_share"],
}
BRANCHES = ("baseline", "fixed", "projected", "learned")
HYBRID = tuple("cmg_" + name for name in BRANCHES)


JOINT = ("cmg_eco", "cmg_joint")


def branches(with_cmg, joint=False, switching=False, cost=False, dynamic=False):
    if dynamic and not cost:
        raise ValueError("Benefit pricing requires a base switching cost")
    if cost and not switching:
        raise ValueError("Handover cost requires RL-A")
    if switching:
        if not with_cmg or joint:
            raise ValueError("RL-A requires a hybrid vehicle and a single selector")
        if dynamic:
            return DYNAMIC_BRANCHES
        return COST_BRANCHES if cost else SWITCH_BRANCHES
    if not with_cmg:
        return BRANCHES
    return BRANCHES + HYBRID + (JOINT if joint else ())


FEATURES = (
    "transverse_field",
    "wheel_momentum",
    "peak_speed",
    "aligned_fraction",
    "field_strength",
    "soc",
    "attitude_error",
    "body_rate",
    "unload_available",
)
JOINT_FEATURES = FEATURES + (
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
)
REFERENCE_T = 30e-6
POWER_MAX = OHM * (M_MAX / AM2_PER_A) ** 2
JS = 50 / OMEGA_MAX
DEFAULT_TARGETS = (ac.GOAL, (25.0, -8.0, 30.0), (0.0, 0.0, 0.0))
BENEFIT = 1.55
COST = 1.05


def positive_work_rate(p0, p1):
    """Mean positive mechanical power, linear speed under a held command.

    Split a shaft reversal at zero speed. Discarding the negative area after
    integrating the whole interval would credit braking as regeneration.
    """
    if p0 <= 0 and p1 <= 0:
        return 0.0
    if p0 >= 0 and p1 >= 0:
        return 0.5 * (p0 + p1)
    peak = max(p0, p1)
    return 0.5 * peak * (peak / abs(p1 - p0))


def gimbal_work_rate(torque, v0, v1, displacement, dt):
    """Two linear speed segments constrained by measured gimbal travel."""
    mid = 2 * displacement / dt - 0.5 * (v0 + v1)
    power = torque * mid
    return 0.5 * (
        positive_work_rate(torque * v0, power) + positive_work_rate(power, torque * v1)
    )


def observation(state, field, soc, available):
    speed = np.asarray(state[6:9], dtype=float) * 80
    n = np.linalg.norm(speed)
    total = np.linalg.norm(field)
    parallel = abs(float(speed @ field)) / max(1e-12, n)
    transverse = max(0.0, total**2 - parallel**2) ** 0.5
    return np.array(
        [
            transverse / REFERENCE_T,
            n / OMEGA_MAX,
            max(abs(speed)) / OMEGA_MAX,
            parallel / max(1e-20, total),
            total / REFERENCE_T,
            soc,
            state[9],
            state[10],
            float(available),
        ],
        dtype=np.float32,
    )


def allocation_observation(obs, state, cluster):
    """Use only instantaneous motor telemetry and the current measured error."""
    return np.array(
        [
            *obs,
            float(cluster is not None),
            float(cluster is not None and cluster.active),
            *(np.asarray(state[6:9], dtype=float) * (80.0 / OMEGA_MAX)),
            *(
                cluster.h / ALLOCATION["reserve_nms"]
                if cluster is not None
                else (0.0, 0.0, 0.0)
            ),
            *state[:3],
            state[-1],
        ],
        dtype=np.float32,
    )


def switch_observation(state, cluster, now):
    """No truth signals or next targets. Use the current noisy tracking sample."""
    speed = float(np.linalg.norm(state[3:6]))
    return np.asarray(
        [
            4 * (state[9] - 0.65),
            1.0 if cluster.active else -1.0,
            speed,
            speed * state[11],
            np.max(np.abs(state[6:9])) * 80 / OMEGA_MAX,
            np.linalg.norm(cluster.h) / ALLOCATION["reserve_nms"],
            state[-1],
            max(0.0, cluster.last_switch + CMG_HOLD - now) / CMG_HOLD,
        ],
        dtype=np.float32,
    )


def urgency(fraction):
    return 0.5 + 0.5 * np.clip((fraction - START) / (0.9 - START), 0.0, 1.0)


def analytic(obs):
    # Myopic optimum for a quadratic coil loss and local transverse B.
    return float(
        np.clip(BENEFIT * urgency(float(obs[2])) * float(obs[0]) / (2 * COST), 0, 1)
    )


def rewards(omega, magnetic, power):
    # Achieved torque projected against momentum over each completed interval.
    # No reward for increasing wheel speed during a slew.
    n = np.linalg.norm(omega, axis=1)
    projection = -np.einsum("ij,ij->i", omega, magnetic) / np.maximum(n, 1e-12)
    value = BENEFIT * urgency(np.max(abs(omega), axis=1) / OMEGA_MAX)
    return dict(
        unloading=float(np.mean(value * projection) / (M_MAX * REFERENCE_T)),
        rods=-COST * float(np.mean(power)) / POWER_MAX,
    ), projection


def timeline(targets, leg_steps, repeats, rest_s=0):
    legs = []
    start = 0
    for cycle in range(repeats):
        for i, angles in enumerate(targets):
            legs.append(
                dict(
                    start=start,
                    end=start + leg_steps,
                    cycle=cycle,
                    target=i,
                    kind="slew",
                    target_deg=list(angles),
                )
            )
            start += leg_steps
        if rest_s:
            legs.append(
                dict(
                    start=start,
                    end=start + rest_s // 4,
                    cycle=cycle,
                    target=len(targets) - 1,
                    kind="rest",
                    target_deg=list(targets[-1]),
                )
            )
            start += rest_s // 4
    return legs


def wheel_brake_scale(error, rate, momentum, inertia):
    """Cap the reference rate using the measured principal rotation.

    For axis i and slew direction u, reserve |u x H|_i v of the torque
    budget for gyroscopic coupling. With remaining angle theta, response
    delay d and acceleration fraction f, constrain the rate v by

        I_i |u_i| v^2 <= 2 f (T - |u x H|_i v) (theta - d v).

    Use the smaller positive root in rationalized form, including nearly
    transverse axes. The estimate is local, not a guarantee of settling.
    Only reduce the original proportional demand. The wheel guards remain
    independent and the command bus retains its normal delay.
    """
    speed = np.linalg.norm(rate)
    if speed < 1e-12:
        return 1.0
    u = rate / speed
    theta = 4 * np.arctan(np.linalg.norm(error))
    torque = ac.MOTOR_LIMIT * TORQUE_RESERVE
    delay = WHEEL_BRAKE["response_s"]
    fraction = WHEEL_BRAKE["acceleration_fraction"]
    gyro = abs(np.cross(u, momentum)) * theta
    reaction = torque * delay
    braking = 2 * torque * theta * inertia * abs(u) / fraction
    denominator = gyro + reaction + np.sqrt((gyro - reaction) ** 2 + braking)
    return min(1.0, float(2 * torque * theta / (speed * denominator.max())))


def momentum_change(frame, target_deg, external_mnm):
    """Momentum to redistribute at the desired attitude, with zero initial CMG sum."""
    s = ac.quaternion(frame["sigma_bn"])

    def rotate(q, v):
        vq = q[1:]
        return v + 2 * np.cross(vq, np.cross(vq, v) + q[0] * v)

    cr, cp, cy = np.cos(np.deg2rad(target_deg) / 2)
    sr, sp, sy = np.sin(np.deg2rad(target_deg) / 2)
    goal = np.array(
        [
            cr * cp * cy + sr * sp * sy,
            -sr * cp * cy + cr * sp * sy,
            -cr * sp * cy - sr * cp * sy,
            -cr * cp * sy + sr * sp * cy,
        ]
    )
    omega = np.array(frame["omega_rad_s"])
    h = JS * np.array(frame["wheel_rad_s"])
    inertia = (
        330 / 12 * np.array([1.38**2 + 1.04**2, 1.04**2 + 1.58**2, 1.38**2 + 1.58**2])
    )
    total = rotate(s, inertia * omega + h)
    final = rotate(goal, total)
    # The final attitude and spin may still be anywhere inside the lock cone.
    tolerance = 2 * np.linalg.norm(total) * np.sin(
        np.deg2rad(ac.ANGLE_DEG) / 2
    ) + np.max(inertia - JS) * np.deg2rad(ac.RATE_DPS)
    delta = abs(final - h - JS * omega)
    # At and above the surface, the V5 centred dipole is below 70 μT.
    authority = ac.MOTOR_LIMIT + external_mnm * 1e-3 + M_MAX * 70e-6
    return delta, tolerance, authority


def duration_bound(frame, target_deg, external_mnm):
    """Necessary condition only, assuming full continuous torque on all axes."""
    delta, tolerance, authority = momentum_change(frame, target_deg, external_mnm)
    return float(max(0.0, max(delta) - tolerance) / authority + ac.LOCK_SECONDS)


def first_window(seed, profile, target_deg, external_mnm):
    """Advisory for the initial evaluation only. No propagation or training.

    Starting at zero gimbal angles, the four rotors have zero vector sum.
    Allow every gimbal its most favourable instantaneous projection, even
    when the four projections could not be realised simultaneously.
    """
    _, initial = ac.attitude_sample(seed)
    if profile == "preloaded":
        initial["wheelSpeeds"][0] = ac.preload_rpm(
            np.random.default_rng([seed, 0xB517])
        )
    frame = dict(
        sigma_bn=initial["sigma_init"],
        omega_rad_s=initial["omega_init"],
        wheel_rad_s=np.array(initial["wheelSpeeds"]) * (pi / 30),
    )
    delta, slack, authority = momentum_change(frame, target_deg, external_mnm)
    room = np.sum(
        CMG_JS * CMG_SPIN * np.sqrt(1 - CMG_G**2)
        + (CMG_JT + CMG_IG) * CMG_MAX_RATE * abs(CMG_G),
        axis=0,
    )
    # For the hybrid, allow rotation of the transverse rotor inertia
    # within the final attitude-rate tolerance.
    allowance = len(CMG_G) * (CMG_JS - CMG_JT) * np.deg2rad(ac.RATE_DPS)
    residual = delta - room - slack - allowance
    k = int(np.argmax(residual))
    return dict(
        seed=seed,
        profile=profile,
        wheel_s=float(max(0.0, max(delta) - slack) / authority + ac.LOCK_SECONDS),
        hybrid_s=float(max(0.0, residual[k]) / authority + ac.LOCK_SECONDS),
        axis="XYZ"[k],
        demand_nms=float(delta[k]),
        room_nms=float(room[k]),
        nominal_spin_rad_s=CMG_SPIN,
        hold_s=ac.LOCK_SECONDS,
    )


def leg_metrics(frames, stage, leg, external, reason, prior_hold=0.0):
    start = leg["start"] * 8
    end = min(leg["end"] * 8, len(frames) - 1)
    target = leg["target_deg"]
    # The wheel-only lower bound does not apply to a gimballed cluster.
    bound = (
        None
        if leg["kind"] == "rest" or "cmg_active" in frames[0]
        else duration_bound(frames[start], target, external)
    )
    complete = end == leg["end"] * 8 and not (reason and end == len(frames) - 1)
    part = frames[start + 1 : end + 1]
    last_bad = max((i for i, f in enumerate(part) if not f["inside"]), default=-1)
    enter = part[last_bad + 1]["seconds"] if last_bad + 1 < len(part) else None
    tail = part[-1 - round(ac.LOCK_SECONDS / ac.SAMPLE) :]
    since = frames[start]["seconds"]
    until = frames[end]["seconds"]
    if leg["kind"] == "rest" and last_bad < 0 and frames[start]["inside"]:
        # The boundary belongs to the last slew. Count it once, even if it
        # was the very first in-tolerance sample of the continuous dwell.
        enter = since - prior_hold
    duration = until - enter if enter is not None else 0.0
    settled = complete and duration >= ac.LOCK_SECONDS
    return dict(
        stage=stage,
        kind=leg["kind"],
        complete=complete,
        lower_bound_s=bound,
        window_short=bound is not None and bound > (leg["end"] - leg["start"]) * 4,
        rate_limited_s=sum(f["rate_scale"] < 1.0 - 1e-10 for f in part) * ac.SAMPLE,
        target_deg=list(target),
        start_s=since,
        end_s=until,
        hold_s=duration,
        settled_s=max(0.0, enter - since) if settled else None,
        tail_rms_deg=mean(f["error_deg"] ** 2 for f in tail) ** 0.5,
        peak_rpm=max(max(map(abs, f["wheel_rad_s"])) for f in frames[start : end + 1])
        * 30
        / pi,
        final_h_nms=frames[end]["momentum_nms"],
        guard_s=sum(any(f["speed_limited"]) for f in part) * ac.SAMPLE,
        active_s=sum(f["coil_w"] > 1e-12 for f in part) * ac.SAMPLE,
        impulse_nms=frames[end]["impulse_nms"] - frames[start]["impulse_nms"],
        coil_wh=frames[end]["coil_wh"] - frames[start]["coil_wh"],
        energy_wh=frames[end]["energy_wh"] - frames[start]["energy_wh"],
        soc=frames[end]["soc"],
        cmg_wh=frames[end].get("cmg_wh", 0.0) - frames[start].get("cmg_wh", 0.0),
        cmg_s=sum(f.get("cmg_active", False) for f in frames[start:end]) * ac.SAMPLE,
        switches=[
            dict(seconds=f["seconds"], reason=f["cmg_switch"])
            for f in part
            if f.get("cmg_switch")
        ],
    )


def summarize(frames, actions, mission, reason):
    schedule = mission["timeline"]
    legs = []
    external = mission["uncertainty"]["disturbance_mnm"]
    for i, leg in enumerate(schedule):
        if leg["start"] * 8 >= len(frames) - 1:
            break
        prior = legs[-1]["hold_s"] if legs else 0.0
        legs.append(leg_metrics(frames, i, leg, external, reason, prior))
    count = sum(x["kind"] == "slew" for x in schedule)
    turns = [x for x in legs if x["kind"] == "slew"]
    passed = [x["settled_s"] for x in turns if x["settled_s"] is not None]
    result = ac.summarize(frames, held_motors=bool(mission.get("motor_work")))
    for key in ("first_entry_s", "settled_s"):
        del result[key]
    end = frames[-1]
    switches = sum(len(x["switches"]) for x in legs)
    extra = {}
    if contract := mission.get("handover_cost"):
        if contract.get("mode"):
            events = [a["handover"] for a in actions if "handover" in a]
            if len(events) != switches:
                raise ValueError("Missing handover measurements")
            penalty = sum(e["penalty"] for e in events)
            extra.update(
                necessary_count=sum(e["kind"] == "necessary" for e in events),
                partial_count=sum(e["kind"] == "partial" for e in events),
                low_return_count=sum(e["kind"] == "low_return" for e in events),
                return_count=sum(e["previous_s"] is not None for e in events),
            )
        else:
            penalty = switches * contract["points"]
        if abs(sum(a["terms"]["handover"] for a in actions) + penalty) > 1e-8:
            raise ValueError("Actual switches and charged handovers differ")
        extra.update(
            switch_penalty=penalty,
            score_before_cost=actions[-1]["cumulative"] + penalty,
        )
    return dict(
        **extra,
        **result,
        legs=legs,
        leg_count=count,
        passed=len(passed),
        success=int(len(passed) == count and not reason),
        completed_legs=sum(x["complete"] for x in turns),
        stopped=int(reason is not None),
        stop_reason=reason,
        elapsed_s=end["seconds"],
        rate_limited_s=sum(x["rate_limited_s"] for x in legs),
        settle_mean_s=mean(passed) if passed else None,
        leg_tail_rms_deg=mean(x["tail_rms_deg"] for x in turns),
        score=actions[-1]["cumulative"],
        initial_h_nms=frames[0]["momentum_nms"],
        final_h_nms=end["momentum_nms"],
        peak_h_nms=max(f["momentum_nms"] for f in frames),
        removed_nms=frames[0]["momentum_nms"] - end["momentum_nms"],
        impulse_nms=end["impulse_nms"],
        coil_wh=end["coil_wh"],
        total_wh=end["coil_wh"] + end["energy_wh"] + end.get("cmg_wh", 0.0),
        cmg_wh=end.get("cmg_wh", 0.0),
        cmg_s=sum(x["cmg_s"] for x in legs),
        switch_count=switches,
        gimbal_peak_rad_s=max(
            max(map(abs, f.get("cmg_rate_rad_s", (0.0,)))) for f in frames
        ),
        cmg_peak_nm=max(
            sum(v * v for v in f.get("cmg_torque_nm", ())) ** 0.5 for f in frames
        ),
        cmg_peak_h_nms=max(
            sum(v * v for v in f.get("cmg_h_nms", ())) ** 0.5 for f in frames
        ),
        gimbal_over_s=sum(
            max(map(abs, f.get("cmg_rate_rad_s", (0.0,)))) > 1.0 for f in frames[1:]
        )
        * ac.SAMPLE,
        active_s=sum(x["active_s"] for x in legs),
        guard_s=sum(x["guard_s"] for x in legs),
        peak_rpm=max(x["peak_rpm"] for x in legs),
        end_rpm=max(map(abs, end["wheel_rad_s"])) * 30 / pi,
        speed_saturated_s=sum(
            max(map(abs, f["wheel_rad_s"])) >= OMEGA_MAX for f in frames[1:]
        )
        * ac.SAMPLE,
        min_soc=min(f["soc"] for f in frames),
    )


def aggregate(cases):
    result = dict(count=len(cases))
    for name in branches(
        "cmg_projected" in cases[0] or "cmg_cadence" in cases[0],
        "cmg_joint" in cases[0],
        "cmg_rla" in cases[0],
        "cmg_cost" in cases[0],
        "cmg_dynamic" in cases[0],
    ):
        rows = [case[name] for case in cases]
        totals = ("success", "stopped", "passed", "leg_count", "completed_legs")
        skips = ("legs", "settle_mean_s", "stop_reason", *totals)
        times = [
            x["settled_s"]
            for r in rows
            for x in r["legs"]
            if x["kind"] == "slew" and x["settled_s"] is not None
        ]
        result[name] = dict(
            **{k: mean(r[k] for r in rows) for k in rows[0] if k not in skips},
            **{k: sum(r[k] for r in rows) for k in totals},
            settle_mean_s=mean(times) if times else None,
        )
    return result
