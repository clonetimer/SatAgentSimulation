# 用途为独立积分反作用轮、磁力矩器和控制力矩陀螺动力学。
# 参数包括调用方提供的姿态、执行机构状态与控制指令。
# 输出为积分参考状态和物理量核对结果。
"""Independent RK4 / DOP853 reconstruction of V5 wheel, magnetic and gimballed actuation.

Uses NumPy and, for newer runs, SciPy's eighth-order tableau.
The equations are expressed directly in terms of
spacecraft angular momentum, not Basilisk state-effector back-substitution.
"""

import numpy as np

if __package__:
    from .validate_v5_attitude import near, check, quat
else:
    from validate_v5_attitude import near, check, quat

DT = 0.5
LOCKED_INERTIA = (330.0 / 12) * np.array(
    [1.38**2 + 1.04**2, 1.04**2 + 1.58**2, 1.38**2 + 1.58**2]
)
JW = 50 / (200 * np.pi)
JS, JT, JG = 1.0, 0.5, 0.51  # third axis is the transverse disk plus its frame
G = np.array(
    [[np.sqrt(2), 0, 1], [0, np.sqrt(2), 1], [-np.sqrt(2), 0, 1], [0, -np.sqrt(2), 1]]
) / np.sqrt(3)
S = np.array([[0.0, 1.0, 0.0], [-1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [1.0, 0.0, 0.0]])
T = np.cross(G, S)
CENTRE = 4 * JG * np.eye(3) + (JS - JT) * S.T @ S


def norm(values):
    return np.linalg.norm(values, axis=-1)


def dot(a, b):
    return np.sum(a * b, axis=-1)


def rotate(q, v, inverse=False):
    z = q[..., 1:]
    return v + 2 * np.cross(z, np.cross(z, v) + (1 if inverse else -1) * q[..., :1] * v)


def components(theta):
    c, s = np.cos(theta[..., None]), np.sin(theta[..., None])
    return c * S + s * T, c * T - s * S


def integrate(field, hybrid, method=None):
    sigma = field("sigma_bn")
    omega = field("omega_rad_s")
    wheel = field("wheel_rad_s")
    motor = field("motor_nm")[:-1]
    disturbance = field("disturbance_nm")[1:]
    inertial = field("field_n_t")[:-1]
    dipole = field("dipole_am2")[:-1]
    rw = JW * (wheel[:-1] + omega[:-1])
    near("rotor impulse", JW * np.diff(wheel + omega, axis=0), DT * motor, 1e-10)
    inertia = LOCKED_INERTIA - JW
    if hybrid:
        theta = field("cmg_angle_rad")
        rates = field("cmg_rate_rad_s")
        rpm = field("cmg_spin_rad_s")
        us = field("cmg_us_nm")[:-1]
        ug = field("cmg_ug_nm")[:-1]
        # The original locked inertia is inclusive of the centred pyramid.
        rest = np.diag(inertia) - CENTRE + 4 * JG * np.eye(3)
        out = np.column_stack((sigma, omega, theta, rates, rpm))
    else:
        out = np.column_stack((sigma, omega))

    def project(a, b):
        return np.einsum("nki,ni->nk", a, b)

    def combine(a, b):
        return np.einsum("nki,nk->ni", a, b)

    def rhs(y, time):
        mrp, w = y[:, :3], y[:, 3:6]
        ds = (
            (1 - dot(mrp, mrp)[:, None]) * w
            + 2 * np.cross(mrp, w)
            + 2 * dot(mrp, w)[:, None] * mrp
        ) / 4
        applied = np.cross(dipole, rotate(quat(mrp), inertial))
        force = disturbance + applied - motor
        h = rw + time * motor
        if not hybrid:
            accel = (force - np.cross(w, inertia * w + h)) / inertia
            return np.column_stack((ds, accel)), applied
        g, v, o = y[:, 6:10], y[:, 10:14], y[:, 14:18]
        s, t = components(g)
        ws, wt = project(s, w), project(t, w)
        h += w @ rest + combine(s, (JS - JT) * ws + JS * o) + JG * v @ G
        # Solve the coupled wheel and gimbal equations by eliminating
        # the body derivatives. Dotted axes satisfy dS/dt = gammaDot T.
        spin0 = us / JS - v * wt
        rate0 = (ug + ((JS - JT) * ws + JS * o) * wt) / JG
        dh0 = (
            combine(s, JS * spin0 + (JS - JT) * v * wt)
            + JG * rate0 @ G
            + combine(t, v * (JS * o + (JS - JT) * ws))
        )
        system = rest - JG * G.T @ G - JT * np.einsum("nki,nkj->nij", s, s)
        accel = np.linalg.solve(system, (force - np.cross(w, h) - dh0)[..., None])[
            ..., 0
        ]
        return np.column_stack(
            (ds, accel, v, rate0 - accel @ G.T, spin0 - project(s, accel))
        ), applied

    y0 = out[:-1]
    if method == "bsk-dop853-fixed-v1":
        from scipy.integrate import DOP853

        # Integrate the explicit angular momentum equations above. The
        # final stage only updates the torque port at the accepted state.
        slopes = []
        for i, c in enumerate(DOP853.C):
            stage = y0.copy()
            for weight, slope in zip(DOP853.A[i, :i], slopes, strict=True):
                if weight:
                    stage += (DT * weight) * slope
            slopes.append(rhs(stage, c * DT)[0])
        expected = y0.copy()
        for weight, slope in zip(DOP853.B, slopes, strict=True):
            if weight:
                expected += (DT * weight) * slope
        _, tau = rhs(expected, DT)
    else:
        check(method is None, "unknown attitude integrator")
        k1, _ = rhs(y0, 0.0)
        k2, _ = rhs(y0 + DT * k1 / 2, DT / 2)
        k3, _ = rhs(y0 + DT * k2 / 2, DT / 2)
        k4, tau = rhs(y0 + DT * k3, DT)
        expected = y0 + DT * (k1 + 2 * k2 + 2 * k3 + k4) / 6
    near(
        "MTB force port (final integrator stage)", field("magnetic_nm")[1:], tau, 1e-11
    )
    truth, pred = quat(sigma[1:]), quat(expected[:, :3])
    near(
        "native attitude integration",
        truth,
        pred * np.sign(dot(truth, pred))[:, None],
        1.0e-10,
    )
    near(
        "angular velocity and servo integration", out[1:, 3:], expected[:, 3:], 1.0e-10
    )
    return float(np.max(abs(out[1:, 3:] - expected[:, 3:])))


def magnetic(field, actions):
    pos, axis = field("position_m"), field("earth_dipole_t")
    radius = norm(pos)[:, None]
    r = pos / radius
    near(
        "dipole magnitude",
        norm(axis),
        np.full(len(r), norm(np.array([-2318, 5817, -30926])) * 1e-9),
        1e-12,
    )
    magnetic = (6371200.0 / radius) ** 3 * (3 * dot(axis, r)[:, None] * r - axis)
    near("field in N", field("field_n_t"), magnetic, 1e-13)
    b = rotate(quat(field("sigma_bn")), magnetic)
    near("magnetometer in B", field("field_b_t"), b, 1e-13)
    speed = field("wheel_rad_s")
    load = abs(speed).max(axis=1) / (200 * np.pi)
    active = False
    armed = []
    for x in load:
        active = x > 0.10 if active else x >= 0.20
        armed.append(active)
    request = np.cross(b, -0.005 * JW * speed) / dot(b, b)[:, None]
    throttle = np.r_[0.0, np.repeat([f["throttle"] for f in actions], 8)][: len(load)]
    m = (
        request
        * np.minimum(1.0, 10 / np.maximum(norm(request), 1e-30))[:, None]
        * (np.array(armed) * throttle)[:, None]
    )
    near("rod output", field("dipole_am2"), m, 1.0e-8)
    near("magnetic feedforward", field("feedforward_nm"), -np.cross(m, b), 1e-11)
    power = np.r_[0.0, 0.02 * dot(m, m)[:-1]]
    near("coil power", field("coil_w"), power, 1.0e-9)
    near("integrated coil power", field("coil_wh"), np.cumsum(power) / 7200)
    projected = -dot(speed, field("magnetic_nm")) / np.maximum(norm(speed), 1e-12)
    near("counter-momentum impulse", field("impulse_nms"), DT * np.cumsum(projected))
    near("wheel momentum", field("momentum_nms"), JW * norm(speed))
    return np.array(armed), projected


def positive_average(p0, p1):
    """Trapezoidal positive power minus the excess triangle across zero."""
    p0, p1 = np.asarray(p0, dtype=float), np.asarray(p1, dtype=float)
    width = abs(p1 - p0)
    excess = np.divide(
        np.maximum(0, -p0 * p1), width, out=np.zeros_like(width), where=width > 0
    )
    return (np.maximum(0, p0) + np.maximum(0, p1) - excess) / 2


def cluster(field, interval=False, *, selector=False, requests=None):
    g, v, o = field("cmg_angle_rad"), field("cmg_rate_rad_s"), field("cmg_spin_rad_s")
    ug, us = field("cmg_ug_nm"), field("cmg_us_nm")
    near("centred gimbals", g[0], np.zeros(4))
    near("gimbal rest", v[0], np.zeros(4))
    near("spin bias", o[0], np.full(4, 10.0))
    check(max(abs(us).max(), abs(ug).max()) <= 0.4 + 1e-12, "motor limit")
    s, t = components(g)
    h = JS * np.einsum("nki,nk->ni", s, o) + JG * v @ G
    near("cluster momentum", field("cmg_h_nms"), h)
    w = field("omega_rad_s")
    total = h + 4 * JG * w + (JS - JT) * np.einsum("nki,nkj,nj->ni", s, s, w)
    near("cluster carried momentum", field("cmg_total_h_nms"), total)
    q = quat(field("sigma_bn"))
    impulse = -np.diff(rotate(q, total, True), axis=0)
    torque = rotate(q[1:], impulse) / DT
    near("CMG torque", field("cmg_torque_nm"), np.vstack((np.zeros(3), torque)))
    margin = np.linalg.svd(JS * o[..., None] * t, compute_uv=False)[:, -1]
    near("steering singular value", margin, field("cmg_steering_margin"))
    if interval:
        spin = positive_average(us[:-1] * o[:-1], us[:-1] * o[1:])
        left, right = ug[:-1] * v[:-1], ug[:-1] * v[1:]
        mean_w = ug[:-1] * np.diff(g, axis=0) / DT
        midpoint = 2 * mean_w - (left + right) / 2
        pw = 0.4 + 2 * spin + positive_average(left, midpoint)
        pw += positive_average(midpoint, right)
    else:
        pw = (
            0.4
            + 2 * np.maximum(0, us[:-1] * (o[1:] + o[:-1]) / 2)
            + 2 * np.maximum(0, ug[:-1] * np.diff(g, axis=0) / DT)
        )
    unit = np.vstack((np.zeros(4), pw))
    near("CMG motor power", field("cmg_unit_w"), unit)
    near("cluster power", field("cmg_w"), unit.sum(axis=1))
    near("cluster work", field("cmg_wh"), unit.sum(axis=1).cumsum() / 7200)
    active = False
    last = 0
    if selector:
        asked, held = field("cmg_requested"), field("cmg_hold_remaining_s")
        check(asked.dtype.kind == "b", "nonbinary actuator request")
    for i, err in enumerate(field("measured_error_deg")):
        reason = None
        # Native reset precedes the first policy request. The next eight
        # samples belong to a single decision, including its right endpoint.
        want = bool(i and (err > 5 if active else err >= 25))
        if requests is not None:
            want = False if i == 0 else requests[(i - 1) // 8]
        if i - last >= 20 and want != active:
            active = want
            last = i
            reason = "slew" if active else "fine"
        if selector:
            check(asked[i] == want, "actuator request clock")
            check(held[i] == max(0, 20 + last - i) * DT, "actuator dwell clock")
        yield active, reason


def steering_geometry(angles, spin):
    """Recover the weakest direction from the Gramian and the null vector
    from signed 3x3 minors. No dependency on the controller's SVD code.
    """
    axes, tangents = components(angles)
    moment = JS * spin
    jt = tangents * moment[..., None]
    gram = jt.transpose(0, 2, 1) @ jt
    values, vectors = np.linalg.eigh(gram)
    sigma = np.sqrt(np.maximum(0, values[:, 0]))
    direction = vectors[..., 0]
    jac = (jt @ direction[..., None])[..., 0] / np.maximum(sigma[:, None], 1e-12)
    grad = -moment * jac * (axes @ direction[..., None])[..., 0]
    null = np.column_stack(
        [(-1) ** i * np.linalg.det(np.delete(jt, i, axis=1)) for i in range(4)]
    )
    null /= np.maximum(norm(null)[:, None], 1e-12)
    # A repeated or vanishing minimum has no unique derivative. Use the
    # archived algorithm's basis convention only at that degeneracy.
    for i in np.flatnonzero((sigma < 1e-6) | (values[:, 1] - values[:, 0] < 1e-8)):
        if sigma[i] >= 7:
            continue
        u, sv, vt = np.linalg.svd(jt[i].T)
        sigma[i] = sv[2]
        grad[i] = -moment[i] * vt[2] * (axes[i] @ u[:, 2])
        null[i] = vt[3]
    return sigma, grad, null, jt, gram


def steering_reduction(field, angle, speed, spin, active, growth, trim, base):
    cut = np.zeros(len(active))
    if active.any():
        sigma, grad, null, jt, gram = steering_geometry(
            (angle + speed * DT)[active], spin[active]
        )
        inv = np.linalg.solve(gram + 0.6 * np.eye(3), jt.transpose(0, 2, 1))
        price = (inv @ grad[..., None])[..., 0]
        loss = -dot(price, growth[active])
        allowed = (
            (sigma - 3) / 4 - dot(price, trim[active]) + 0.05 * abs(dot(grad, null))
        )
        cut[active] = np.clip(5.5 - sigma, 0, 1) * np.where(
            loss > 0,
            np.clip(
                base[active] - allowed / np.maximum(loss, 1e-40), 0, 0.75 * base[active]
            ),
            0,
        )
    near("CMG predicted slowdown", field("cmg_scale_cut"), np.r_[0.0, cut], 2e-8)
    return cut


def null_steering(field, angle, speed, spin, active, primary):
    expected = np.zeros_like(primary)
    if active.any():
        sigma, grad, null, jt, _ = steering_geometry(angle[active], spin[active])
        v = primary[active]
        projected = sigma + DT / 2 * dot(grad, v + speed[active])
        duty = np.clip(6 - projected, 0, 1)
        rate = np.maximum(0.0, 0.4 * (5 - projected) - dot(grad, v))
        slope = dot(grad, null)
        cap = np.clip(0.65 - np.max(abs(v), axis=1), 0, 0.1)
        expected[active] = (
            null
            * (duty * np.clip(rate * slope / (1 + slope * slope), -cap, cap))[:, None]
        )
        near(
            "no extra first-order CMG torque",
            dot(jt.transpose(0, 2, 1), field("cmg_null_rad_s")[1:][active, None, :]),
            np.zeros((len(jt), 3)),
            1e-8,
        )
    near(
        "CMG null steering",
        field("cmg_null_rad_s"),
        np.vstack((np.zeros(4), expected)),
        2e-8,
    )
    return expected


def redistribute_guard(jt, gradient, need, trial, base):
    """Verify binding gimbals with a reduced KKT solve and bisection.

    Independent of the flight-side offset/axis factorization and line/ball
    intersection. The uniformly scaled command remains the feasible fallback.
    """
    limited = {}
    target = trial.copy()
    while np.max(abs(target)) > 0.14 and len(limited) < 4:
        i = int(np.argmax(abs(target)))
        limited[i] = np.copysign(0.14, target[i])
        target[i] = limited[i]
        if len(limited) == 4:
            break
        free = [j for j in range(4) if j not in limited]
        bound = list(limited)
        known = target[bound]
        direction = gradient[free]
        lower = jt[free] @ jt[free].T + 0.6 * np.eye(len(free))
        shift = -jt[free] @ (jt[bound].T @ known)
        remainder = need - gradient[bound] @ known
        if direction @ np.linalg.solve(lower, direction) <= 1e-12:
            unconstrained = np.linalg.solve(lower, shift)
            shift += direction * (remainder - direction @ unconstrained) / 1e-12
            target[free] = np.linalg.solve(lower, shift)
        else:
            kkt = np.block(
                [[lower, direction[:, None]], [direction[None, :], np.zeros((1, 1))]]
            )
            target[free] = np.linalg.solve(kkt, np.r_[shift, remainder])[:-1]
    if gradient @ (target - base) <= 0:
        return base
    if np.linalg.norm(target @ jt) <= 0.45:
        return target
    ok, hi = 0.0, 1.0
    for _ in range(48):
        mid = (ok + hi) / 2
        if np.linalg.norm((base + mid * (target - base)) @ jt) <= 0.45:
            ok = mid
        else:
            hi = mid
    return base + ok * (target - base)


def steering_guard(field, angle, speed, spin, active, rates, *, redistribute):
    """Solve the margin correction in task space using the Woodbury identity."""
    expected = np.zeros_like(rates)
    if active.any():
        sigma, grad, _, jt, gram = steering_geometry(angle[active], spin[active])
        v = rates[active]
        forecast = sigma + DT * 0.5 * dot(grad, v + speed[active])
        deficit = np.where(
            sigma <= 4, np.maximum(0, 0.75 * (1.5 - forecast) - dot(grad, v)), 0
        )
        q = jt.transpose(0, 2, 1) @ grad[..., None]
        solved = np.linalg.solve(gram + 0.6 * np.eye(3), q)
        direction = (grad - (jt @ solved)[..., 0]) / 0.6
        step = direction * (deficit / np.maximum(1e-12, dot(grad, direction)))[:, None]
        impulse_rate = norm((jt.transpose(0, 2, 1) @ step[..., None])[..., 0])
        factor = np.maximum(
            1, np.maximum(impulse_rate / 0.45, abs(step).max(axis=1) / 0.14)
        )
        bounded = step / factor[:, None]
        if redistribute:
            peak = abs(step).max(axis=1)
            for i in np.flatnonzero((peak > 0.14) & (peak / factor >= 0.14 - 1e-12)):
                bounded[i] = redistribute_guard(
                    jt[i], grad[i], deficit[i], step[i], bounded[i]
                )
        actual = field("cmg_guard_rad_s")[1:][active]
        if (
            abs(actual).max() > 0.14 + 1e-9
            or norm((jt.transpose(0, 2, 1) @ actual[..., None])[..., 0]).max()
            > 0.45 + 1e-9
        ):
            raise ValueError("CMG steering correction exceeds its hardware budget")
        expected[active] = bounded
    near(
        "CMG steering margin guard",
        field("cmg_guard_rad_s"),
        np.vstack((np.zeros(4), expected)),
        2e-8,
    )
    return expected


def cruise_steering(field, error, h, wheels, active, rates, *, smooth):
    """Independently check the recovered torque allowance and null projection."""
    seconds = field("seconds")[1:]
    changed = active & ~np.r_[False, active[:-1]]
    elapsed = seconds - np.maximum.accumulate(np.where(changed, seconds, 0))
    theta = np.degrees(4 * np.arctan(norm(error)))
    stored = norm(h + wheels)
    gamma = field("cmg_angle_rad")[1:]
    velocity = field("cmg_rate_rad_s")[1:]
    spin = field("cmg_spin_rad_s")[1:]
    correction = np.zeros_like(rates)
    allowance = np.zeros_like(theta)
    valid = (
        active
        & (elapsed >= 4)
        & (theta > 6)
        & (stored < 12)
        & (norm(h) <= 9)
        & (abs(rates).max(axis=1) <= 0.15)
    )
    if valid.any():
        sigma, _, null, jt, _ = steering_geometry(gamma[valid], spin[valid])
        strength = np.interp(sigma, [5.4, 6], [0, 1])
        allowance[valid] = (
            0.04
            * strength
            * np.interp(elapsed[valid], [4, 7], [0, 1])
            * np.interp(theta[valid], [25, 40], [0, 1])
            * np.interp(stored[valid], [10, 12], [1, 0])
            * np.interp(norm(velocity[valid]), [0, 0.2], [1, 0])
        )
        # Cofactors give the signed redundant axis. Rebuild trial attitudes
        # directly from the absolute angles instead of rotating a tangent.
        slew = theta[valid]
        direction = error[valid] / norm(error[valid])[:, None]
        costs = []
        for step in range(-10, 11):
            a = gamma[valid] + (step / 10) * null
            jac = (components(a)[1] * spin[valid, :, None]).transpose(0, 2, 1)
            weak = np.sqrt(
                np.maximum(0, np.linalg.eigvalsh(jac @ jac.transpose(0, 2, 1))[:, 0])
            )
            lever = abs((direction[:, None, :] @ jac)[:, 0]).max(axis=1)
            costs.append(
                np.maximum(0.38 / 0.052, lever)
                + 0.0022 * step**2
                + 3 * np.maximum(0, 6 - weak)
            )
        winner = np.argmin(costs, axis=0) - 10
        winner[costs[10] - np.min(costs, axis=0) < 0.025] = 0
        shaping = np.clip(0.013 * winner, -0.06, 0.06) * np.interp(
            slew, [40, 64], [0, 1]
        )
        centering = np.clip(0.32 * dot(null, np.sin(gamma[valid])), -0.08, 0.08)
        shaping -= centering * np.interp(slew, [34, 52], [1, 0])
        command = shaping * strength
        if smooth:
            # Rebuild the projected velocity change as individual motor
            # torques. Rescale the vector by its largest component.
            projection = dot(velocity[valid] - rates[valid], null)
            torque = (JG / DT) * abs((command - projection)[:, None] * null)
            factor = 0.012 / np.maximum(0.012, torque.max(axis=1))
            command = projection + factor * (command - projection)
            cap = np.where(slew >= 52, 0.06, 0.08) * strength
            command = np.clip(command, -cap, cap)
        correction[valid] = command[:, None] * null
        near(
            "cruise null torque",
            (correction[valid, None, :] @ jt)[:, 0],
            np.zeros((valid.sum(), 3)),
            1e-9,
        )
    near("cruise gyro allowance", field("cmg_extra_nm"), np.r_[0, allowance], 2e-9)
    near(
        "cruise null rate",
        field("cmg_cruise_rad_s"),
        np.vstack((np.zeros(4), correction)),
        2e-8,
    )
    return correction


def steer(
    field,
    error,
    gains,
    demand,
    governed,
    adaptive=False,
    share=None,
    reserve=False,
    cruise=False,
    *,
    autonomy=None,
):
    """Check momentum sharing, damped pseudoinverse, servo and the rate cap.
    Samples 1..end see the current reference, with a one-step FSW demand lag.
    """

    def read(k):
        return field(k)[1:]

    speed, w = read("wheel_rad_s"), read("measured_omega_rad_s")
    h = read("cmg_h_nms")
    hr = JW * speed
    total = w * LOCKED_INERTIA + hr + h
    active = read("cmg_active")
    target = rotate(quat(error), total, True)
    limit = 0.191
    pref = np.clip((target - hr) / 50, -limit, limit)
    mag = norm(h)
    angle, v, o = read("cmg_angle_rad"), read("cmg_rate_rad_s"), read("cmg_spin_rad_s")
    reduction = (
        (1 - share) * np.clip(1 - (mag - 11) / 6, 0, 1)
        if share is not None
        else np.zeros_like(mag)
    )
    if reserve == "share-guard-v4":
        extra = np.zeros_like(mag)
        if active.any():
            sigma, grad, *_ = steering_geometry(angle[active], o[active])
            # One second of closing motion. Opening motion gives no credit.
            forecast = sigma + np.minimum(0.0, dot(grad, v[active]))
            extra[active] = reduction[active] * np.interp(
                forecast, [4.0, 6.0], [1.0, 0.0]
            )
        near(
            "steering share recovery",
            np.r_[0.0, extra],
            field("cmg_share_relief"),
            1e-8,
        )
        reduction -= extra
        near(
            "applied wheel weight",
            1.0 - reduction[active],
            read("cmg_applied_share")[active].astype(float),
            1e-8,
        )
    if share is not None:
        pref -= np.where(
            (hr * pref > 0) & active[:, None], pref * reduction[:, None], 0
        )
    nh = h / np.maximum(mag[:, None], 1e-20)
    for _ in range(3):
        short = np.clip((mag - 17) / 6, 0, 1) * limit - dot(pref, nh)
        mask = (mag > 17) & (short >= 1e-9) & active
        if not mask.any():
            break
        free = nh[mask] * (np.sign(nh[mask]) * pref[mask] < limit - 1e-9)
        pref[mask] = np.clip(
            pref[mask]
            + (short[mask] / np.maximum(1e-10, dot(free, free)))[:, None] * free,
            -limit,
            limit,
        )
    if autonomy == "D":
        lost = (read("offline_wheel")[:, None] == np.arange(1, 4)) & active[:, None]
        redirected = pref * lost * read("repair_request")[:, None]
        near(
            "requested redistribution",
            read("redirect_nm"),
            redirected.sum(axis=1),
            1e-8,
        )
        pref -= redirected
    k, p = gains
    rate = -error * (k / p)[:, None]
    scale = np.minimum(
        1.0,
        0.186 / np.maximum(1e-20, np.abs(np.cross(rate, total + JW * w)).max(axis=1)),
    )
    scale[active] = np.minimum(9.0 / k, 0.029 / np.maximum(1e-20, norm(rate)))[active]
    outward = dot(-np.cross(rate, total), nh)
    m = active & (outward > 0) & (mag > 1)
    available = np.clip((24.0 - mag) / 8, -0.16, 3) + dot(pref, nh)
    scale[m] = np.minimum(scale[m], np.maximum(0, available[m]) / outward[m])
    if adaptive:
        norm_r = norm(rate)
        axis = rate / np.maximum(norm_r[:, None], 1e-10)
        predict = read("cmg_angle_rad") + DT * read("cmg_rate_rad_s")
        tangent = components(predict)[1]
        scale_t = (tangent @ axis[..., None])[..., 0]
        cost = abs(read("cmg_spin_rad_s") * scale_t).max(axis=1)
        budget = 0.34 + read("cmg_extra_nm") if cruise else 0.34
        cap = np.minimum(0.052, budget / np.maximum(cost, 1.0e-12))
        inertia = (axis**2) @ LOCKED_INERTIA
        gain = np.clip(p**2 / np.maximum(inertia * 0.7, 1e-12), 9.0, 13.0)
        alpha = np.clip((22.0 - norm(h + hr)) * 0.1, 0, 1)
        flexible = active & (mag <= 9.0) & (alpha > 0.0)
        scaled = np.minimum(
            (9.0 + alpha * (gain - 9.0)) / k,
            (0.029 + alpha * (cap - 0.029)) / np.maximum(norm_r, 1e-10),
        )
        scale[flexible] = scaled[flexible]
        scale[active & (norm_r < 1.0e-10)] = 1.0
    if reserve:
        scale -= steering_reduction(
            field, angle, v, o, active & (mag > 9), -np.cross(rate, total), pref, scale
        )
    if autonomy in ("B", "C"):
        phase = read("phase")
        scale[phase == "brake"] = 0.0
        coast = np.maximum(
            0.0, -dot(error, w) * p / (np.maximum(dot(error, error), 1e-15) * k)
        )
        scale = np.minimum(
            scale,
            np.where(phase == "fine", 0.88, np.where(phase == "coast", coast, np.inf)),
        )
    near(
        "CMG rate governor",
        read("rate_scale"),
        scale if governed else np.ones_like(scale),
        1e-7,
    )
    derivative = JS * o[:, :, None] * components(angle)[1]
    desired = demand[1:] - np.cross(w, h)
    solution = np.linalg.solve(
        derivative.transpose(0, 2, 1) @ derivative + 0.6 * np.eye(3),
        (desired - pref)[..., None],
    )
    rates = (derivative @ solution)[..., 0]
    if reserve:
        rates += null_steering(field, angle, v, o, active, rates)
        if reserve in ("margin-guard-v2", "bounded-guard-v3", "share-guard-v4"):
            rates += steering_guard(
                field,
                angle,
                v,
                o,
                active,
                rates,
                redistribute=reserve in ("bounded-guard-v3", "share-guard-v4"),
            )
    if cruise:
        rates += cruise_steering(
            field, error, h, hr, active, rates, smooth=cruise == "cruise-v2"
        )
    rates = np.clip(rates, -0.65, 0.65)
    rates[~active] = 0
    near("gimbal steering", read("cmg_rate_command"), rates, 2e-8)
    acc = (
        -(
            np.where(active[:, None], desired, np.clip(desired, -0.2, 0.2))
            + np.cross(w, total)
        )
        / LOCKED_INERTIA
    )
    mid = w + acc * DT / 2
    s, t = components(angle + DT * (3 * v + rates) / 8)
    wt = (t @ mid[..., None])[..., 0]
    spin_bias = (JS * o + (JS - JT) * (s @ mid[..., None])[..., 0]) * wt
    ug = np.clip(JG * ((rates - v) / DT + acc @ G.T) - spin_bias, -0.4, 0.4)
    accel = (ug + spin_bias) / JG - acc @ G.T
    mean = v + accel * DT / 2
    us = np.clip(
        JS * ((10.0 - o) / DT + (s @ acc[..., None])[..., 0] + mean * wt), -0.4, 0.4
    )
    near("gimbal motor", read("cmg_ug_nm"), ug, 2.0e-8)
    near("rotor motor", read("cmg_us_nm"), us, 2.0e-8)
    cmg = (
        JS * np.einsum("nk,nkj->nj", (10.0 - o) / DT, s)
        + JG * accel @ G
        + JS * np.einsum("nk,nkj->nj", o * mean, t)
    )
    residual = desired - cmg
    if autonomy == "D":
        open_drive = read("offline_wheel")[:, None] == np.arange(1, 4)
        near(
            "blocked drive",
            read("unavailable_nm"),
            (residual * open_drive).sum(axis=1),
            3e-8,
        )
        residual[open_drive] = 0.0
    near("wheel residual", read("request_nm"), residual, 3e-8)


def reactions(field, hybrid):
    """Mean exchanging torque over each completed interval, in end body axes."""
    q = quat(field("sigma_bn"))
    wheel = JW * (field("wheel_rad_s") + field("omega_rad_s"))
    inertial = rotate(q, wheel, True)
    reaction = rotate(q[1:], -np.diff(inertial, axis=0) / DT)
    full = wheel
    if hybrid:
        full = full + field("cmg_total_h_nms")
    combined = rotate(q[1:], -np.diff(rotate(q, full, True), axis=0) / DT)
    near(
        "exchange torque",
        combined,
        reaction + (field("cmg_torque_nm")[1:] if hybrid else 0),
    )
    # Triangle inequality deficit / 2 reduces to the smaller impulse for
    # pure counter-torque. This measures vector overlap, not electrical loss.
    opposed = None
    minimum = at = None
    if hybrid:
        opposed = (
            0.5
            * DT
            * np.maximum(
                0.0, norm(reaction) + norm(field("cmg_torque_nm")[1:]) - norm(combined)
            ).sum()
        )
        active = np.flatnonzero(field("cmg_active"))
        if active.size:
            steering = field("cmg_steering_margin")
            i = active[np.argmin(steering[active])]
            minimum = steering[i]
            at = i * DT
    return dict(
        opposition_nms=opposed,
        active_min_steering=minimum,
        t_min_steering_s=at,
        wheel_reaction_peak_nm=norm(reaction).max(),
        combined_peak_nm=norm(combined).max(),
    )
