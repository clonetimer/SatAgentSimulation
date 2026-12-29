"""Optional CMG steering reserve for the V5 adaptive slew controller.

The four measured gimbal states provide one redundant direction. Use that
direction first. If the angular momentum demand still drives the pyramid
towards a weak axis at high load, limit the requested body rate on that axis.
All decisions are causal. These are soft margins, not a reachability test.
"""

import numpy as np

# Largest nominal column length is 10 N m s. Work at half that level and
# blend in over 1 N m s. The gimbal motors always retain their own limits.
TARGET = 5.0
RAMP = 1.0
RESERVE = 3.0
MIN_FACTOR = 0.25
NULL_RATE = 0.10
NULL_GAIN = 0.4
NULL_DAMPING = 1.0
RATE_GAIN = 0.25
HIGH_LOAD = 9.0
RATE_DAMPING_SQ = 0.6
STEER_CAP = 0.65


# Soft correction if null motion and slew-rate limiting alone are insufficient.
# The torque tolerance bounds the change in the *requested* momentum rate.
# It does not increase any motor rating. The native plant supplies any mismatch.
GUARD_MODE = "share-guard-v4"
SHARE_LOOKAHEAD = 1.0
GUARD_ARM = 4.0
GUARD_TARGET = 1.5
GUARD_GAIN = 0.75
GUARD_TORQUE = 0.45
GUARD_SPEED = 0.14


# Frozen reassessments only. A separate version keeps the trained plant and
# earlier arm-by-arm comparisons unchanged. Angles below are measured errors.
CRUISE = dict(
    mode="cruise-v2",
    null_accel_nm=0.012,
    entry_s=4.0,
    ramp_s=3.0,
    gyro_max_nm=0.38,
    frame_rate_norm_rad_s=0.2,
    max_h_nms=12.0,
    min_steering_nms=5.4,
    search_rad=1.0,
    samples=21,
    null_cap_rad_s=0.06,
    return_cap_rad_s=0.08,
)


def cruise_adjustment(
    error,
    elapsed,
    angles,
    rates,
    spin,
    tangent,
    momentum,
    cluster_h,
    wheel_h,
    demand,
    *,
    dt,
    gimbal_inertia,
):
    """Return an additive null rate and additional gyroscopic budget in N m.

    Forecast the leverage along the requested turn, not future telemetry.
    A non-zero rate lies in the instantaneous Jacobian null space, not the
    null space at all points along the forecast. Replan every sample.
    """
    zero = np.zeros(4)
    size = np.linalg.norm(error)
    angle = np.degrees(4.0 * np.arctan(size))
    stored = np.linalg.norm(cluster_h + wheel_h)
    if (
        elapsed < CRUISE["entry_s"]
        or angle <= 6
        or stored >= CRUISE["max_h_nms"]
        or np.linalg.norm(cluster_h) > HIGH_LOAD
        or max(abs(demand)) > 0.15
    ):
        return zero, 0.0
    matrix = (momentum[:, None] * tangent).T
    _, sv, vt = np.linalg.svd(matrix)
    if sv[-1] <= CRUISE["min_steering_nms"]:
        return zero, 0.0

    strength = float(np.clip((sv[-1] - CRUISE["min_steering_nms"]) / 0.6, 0, 1))
    # Restore the regular 15% motor allowance at handoff, near a weak
    # direction and during rapid gimbal motion. Motor clamps are unchanged.
    extra = (
        (CRUISE["gyro_max_nm"] - 0.34)
        * strength
        * np.clip((elapsed - CRUISE["entry_s"]) / CRUISE["ramp_s"], 0, 1)
        * np.clip((angle - 25) / 15, 0, 1)
        * np.clip((CRUISE["max_h_nms"] - stored) / 2, 0, 1)
        * np.clip(1 - np.linalg.norm(rates) / CRUISE["frame_rate_norm_rad_s"], 0, 1)
    )
    null = vt[-1]
    shift = 0.0
    if angle > 40:
        candidates = np.linspace(
            -CRUISE["search_rad"], CRUISE["search_rad"], CRUISE["samples"]
        )
        offset = candidates[:, None, None] * null[None, :, None]
        future = np.cos(offset) * tangent - np.sin(offset) * spin
        future *= momentum[None, :, None]
        # Once the 0.052 rad/s rate cap is reachable, extra travel has no
        # benefit. Penalize long detours and weak predicted steering axes.
        lever = abs(future @ (error / size)).max(axis=1)
        margin = np.linalg.svd(future, compute_uv=False)[:, -1]
        cost = (
            np.maximum(CRUISE["gyro_max_nm"] / 0.052, lever)
            + 0.22 * candidates**2
            + 3.0 * np.maximum(0, 6 - margin)
        )
        i = int(np.argmin(cost))
        if cost[len(cost) // 2] - cost[i] >= 0.025:
            cap = CRUISE["null_cap_rad_s"]
            shift = np.clip(0.13 * candidates[i], -cap, cap) * np.clip(
                (angle - 40) / 24, 0, 1
            )
    # Project the gradient of sum(1-cos(gamma)) onto the redundant axis.
    # Gently unwind as the vehicle slows, before handing back to the wheels.
    cap = CRUISE["return_cap_rad_s"]
    unwind = np.clip(0.32 * (null @ np.sin(angles)), -cap, cap)
    shift -= unwind * np.clip((52 - angle) / 18, 0, 1)
    # The best sampled axis can change sides abruptly near a tie. Slew the
    # redundant motion from its measured projection, not the last command.
    # Only this component receives the soft 12 mN m acceleration allowance.
    # Primary steering, unwinding limits and the hard motor clamps take priority.
    previous = float(null @ (rates - demand))
    delta = CRUISE["null_accel_nm"] * dt / (gimbal_inertia * abs(null).max())
    adjusted = np.clip(strength * shift, previous - delta, previous + delta)
    limit = strength * (CRUISE["null_cap_rad_s"] if angle >= 52 else cap)
    return null * np.clip(adjusted, -limit, limit), float(extra)


def specification(*, mode=None):
    """The active law is used for evaluation. Preserve archived training metadata."""
    if mode not in (
        None,
        "null-motion-v1",
        "margin-guard-v2",
        "bounded-guard-v3",
        GUARD_MODE,
    ):
        raise ValueError("Unknown CMG steering law")
    config = dict(
        mode="null-motion-v1",
        target_nms=TARGET,
        ramp_nms=RAMP,
        reserve_nms=RESERVE,
        min_factor=MIN_FACTOR,
        null_rate_rad_s=NULL_RATE,
        null_gain_s_inv=NULL_GAIN,
        null_damping_nms=NULL_DAMPING,
        rate_gain_s_inv=RATE_GAIN,
        high_load_nms=HIGH_LOAD,
        damping_sq=RATE_DAMPING_SQ,
        command_limit_rad_s=STEER_CAP,
    )
    if mode != "null-motion-v1":
        config.update(
            mode=mode or GUARD_MODE,
            guard_arm_nms=GUARD_ARM,
            guard_target_nms=GUARD_TARGET,
            guard_gain_s_inv=GUARD_GAIN,
            guard_torque_nm=GUARD_TORQUE,
            guard_rate_rad_s=GUARD_SPEED,
        )
    if config["mode"] == GUARD_MODE:
        config["share_lookahead_s"] = SHARE_LOOKAHEAD
    return config


def restore_fraction(matrix, rotor_axes, momentum, speed):
    """Withdraw the energy discount as a weak direction closes.

    Forecast from measured gimbal motion, without assuming a favourable
    acceleration. At the margin guard's entry threshold restore the
    full nominal positive-work preference. Braking is never attenuated.
    """
    margin, gradient, _ = geometry(matrix, rotor_axes, momentum)
    closing = min(0.0, gradient @ speed)
    ahead = margin + SHARE_LOOKAHEAD * closing
    high = TARGET + RAMP
    return float(np.clip((high - ahead) / (high - GUARD_ARM), 0.0, 1.0))


def margin_correction(matrix, rotor_axes, momentum, speed, command, dt):
    """Smallest local change to arrest a closing weak direction.

    Minimise |J du|² + damping² |du|² subject to grad(sigma) du >= deficit.
    A bounded soft correction is allowed to miss this target. It is not null
    motion. The residual goes to the ordinary flywheel allocator and its
    original limits. Only current measurements enter the projection.
    """
    margin, gradient, _ = geometry(matrix, rotor_axes, momentum)
    if margin > GUARD_ARM:
        return np.zeros_like(command)
    slope = gradient @ command
    predicted = margin + 0.5 * dt * (gradient @ speed + slope)
    deficit = GUARD_GAIN * (GUARD_TARGET - predicted) - slope
    if deficit <= 0.0:
        return np.zeros_like(command)

    return _bounded_projection(matrix, gradient, deficit)


def _bounded_projection(matrix, gradient, deficit):
    """Reallocate across free gimbals when a single component binds.

    Start with the damped least-effort equality solution. The uniformly
    scaled result is feasible. Freeze the most overloaded gimbal at its
    signed limit, account for its torque, and solve on the free subset.
    If the equality is infeasible, retain only a bounded improvement along
    the segment between the two commands. No new motor authority is used.
    """
    metric = matrix.T @ matrix + RATE_DAMPING_SQ * np.eye(4)
    step = np.linalg.solve(metric, gradient)
    step *= deficit / max(1e-12, gradient @ step)
    peak = np.max(abs(step))
    torque_factor = GUARD_TORQUE / max(1e-10, np.linalg.norm(matrix @ step))
    factor = min(1.0, torque_factor, GUARD_SPEED / max(1e-10, peak))
    base = factor * step
    if peak <= GUARD_SPEED or factor * peak < GUARD_SPEED - 1e-12:
        return base

    free = np.ones(4, dtype=bool)
    for _ in range(4):
        j = int(np.argmax(abs(step)))
        if abs(step[j]) <= GUARD_SPEED:
            break
        free[j] = False
        step[j] = np.copysign(GUARD_SPEED, step[j])
        if not free.any():
            break
        reduced = metric[np.ix_(free, free)]
        cross = metric[free][:, ~free] @ step[~free]
        missing = deficit - gradient[~free] @ step[~free]
        offset, axis = np.linalg.solve(
            reduced, np.column_stack((-cross, gradient[free]))
        ).T
        step[free] = offset + axis * (
            (missing - gradient[free] @ offset) / max(1e-12, gradient[free] @ axis)
        )
    delta = step - base
    if gradient @ delta <= 0:
        return base
    if np.linalg.norm(matrix @ step) <= GUARD_TORQUE:
        return step
    origin, change = matrix @ base, matrix @ delta
    # Intersect the line with the requested torque ball.
    a = change @ change
    b = origin @ change
    room = max(0.0, GUARD_TORQUE**2 - origin @ origin)
    fraction = (np.sqrt(b * b + a * room) - b) / max(1e-14, a)
    return base + np.clip(fraction, 0.0, 1.0) * delta


def geometry(matrix, rotor_axes, momentum):
    """d sigma_min / d gamma_i = -h_i (u_min . s_i) v_min_i.

    SVD of the 3x4 matrix returns three right singular vectors plus the
    orthogonal unit vector spanning its kinematic null space.
    """
    left, values, right = np.linalg.svd(matrix, full_matrices=True)
    grad = -(rotor_axes @ left[:, -1]) * momentum * right[-2]
    return values[-1], grad, right[-1]


def null_correction(matrix, rotor_axes, momentum, speed, command, dt):
    """Preserve the primary steering request, including at the rate clamps."""
    room = min(NULL_RATE, STEER_CAP - max(abs(command)))
    if room <= 0:
        return np.zeros_like(command)
    margin, gradient, null = geometry(matrix, rotor_axes, momentum)
    # Predict through the speed servo using its trapezoidal angle advance.
    projected = margin + dt / 2 * (gradient @ (speed + command))
    blend = np.clip((TARGET + RAMP - projected) / RAMP, 0.0, 1.0)
    needed = max(0.0, NULL_GAIN * (TARGET - projected) - gradient @ command)
    slope = gradient @ null
    rate = needed * slope / (slope**2 + NULL_DAMPING**2)
    return null * blend * np.clip(rate, -room, room)


def limit_scale(matrix, rotor_axes, momentum, growth, wheel_trim, allowed):
    """Use the next measured-state projection to slow only closing motion."""
    margin, gradient, null = geometry(matrix, rotor_axes, momentum)
    blend = np.clip((TARGET + RAMP / 2 - margin) / RAMP, 0.0, 1.0)
    if not blend:
        return allowed
    # Map angular momentum growth into predicted margin change under the
    # damped inverse. Credit only half the available null rate to retain
    # servo authority during acceleration and reversal.
    cost = np.linalg.solve(
        matrix @ matrix.T + RATE_DAMPING_SQ * np.eye(3), matrix @ gradient
    )
    closing = -cost @ growth
    if closing <= 0.0:
        return allowed
    budget = (
        RATE_GAIN * (margin - RESERVE)
        - cost @ wheel_trim
        + 0.5 * NULL_RATE * abs(gradient @ null)
    )
    # A soft preference must never zero the reference by itself. The
    # existing momentum, braking and motor limits are upstream of allowed.
    reduction = max(0.0, allowed - max(MIN_FACTOR * allowed, budget / closing))
    return allowed - blend * reduction
