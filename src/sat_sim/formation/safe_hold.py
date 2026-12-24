"""Independent, actuator-aware first-slot acceptance for D/E geometry control."""

import numpy as np
from scipy.interpolate import CubicSpline
from scipy.optimize import linprog
from .geometry import LEFT, RIGHT, INCIDENCE, CLEARANCE, SafetyStop, response
from .minfuel import WEEK_G, frames, optimize, VALVE


def proposal(r, *args):
    try:
        return optimize(r, *args)
    except SafetyStop:
        return np.zeros_like(r), None, None


def supervise(
    r,
    v,
    future,
    target,
    tol,
    mass,
    spent,
    isp,
    limit,
    rotations,
    fuel,
    window,
    diagnostics,
    layout,
):
    dist = np.linalg.norm(future[:, LEFT] - future[:, RIGHT], axis=2)
    peak = float(abs(dist / target - 1).max())
    gap = float(dist.min())
    diagnostics["guard_mode"] = "hold"
    if (
        "_local_command" not in diagnostics
        and peak < 0.9 * tol
        and swept(future[:, LEFT] - future[:, RIGHT], r[LEFT] - r[RIGHT])
        > CLEARANCE + 1
    ):
        diagnostics["released"] = False
        return np.zeros_like(r), peak, gap
    # Stop exhausting the weekly allocation on unreachable geometry. Once
    # displaced by another half-tolerance, wait for a feasible return arc.
    now = np.linalg.norm(r[LEFT] - r[RIGHT], axis=1)
    # A first-sample recovery would require more displacement than
    # both endpoints could generate even at peak thrust for five seconds.
    travel = np.r_[0.0, 12.5 * limit / mass]
    rel = r[LEFT] - r[RIGHT]
    vel = v[LEFT] - v[RIGHT]
    from .geometry import gravity

    g = gravity(r)
    at5 = np.linalg.norm(rel + 5 * vel + 12.5 * (g[LEFT] - g[RIGHT]), axis=1)
    unreachable = np.any(
        abs(at5 - target) > tol * target + travel[LEFT] + travel[RIGHT] + 0.05
    )
    displaced = abs(now / target - 1).max() > 1.5 * tol and unreachable
    released = diagnostics.get("released", False)
    if released and peak <= tol:
        released = False
    local_command = diagnostics.pop("_local_command", None)
    if released or displaced:
        diagnostics["released"] = True
        base = np.zeros_like(r)
    else:
        diagnostics["released"] = False
        base = local_command
        if base is None:
            base, _, _ = proposal(
                r,
                v,
                future,
                target,
                tol,
                mass,
                spent,
                isp,
                limit,
                rotations,
                fuel,
                window,
                diagnostics,
                layout,
            )
    # Interpolate relative coordinates, never scalar distance across a close pass.
    count = len(future)
    near = min(96, count * 12)
    span = min(192, count * 12)
    seconds = np.arange(5, span * 5 + 1, 5)
    times = np.r_[seconds, np.arange(span * 5 + 60, count * 60 + 1, 60)]
    xyz = np.concatenate((r[None], future))
    edges = xyz[:, LEFT] - xyz[:, RIGHT]
    spline = CubicSpline(
        np.arange(count + 1) * 60,
        edges,
        bc_type=((1, v[LEFT] - v[RIGHT]), "not-a-knot"),
    )
    nominal = spline(times)
    basis = frames(r, v, future)
    local = CubicSpline(np.arange(count + 1) * 60, basis)(times)
    axes = basis[0] @ rotations
    influence = np.einsum(
        "tji,tjk,skl->tsil",
        local,
        response(np.maximum(0, times - 2.5)),
        axes / mass[:, None, None],
    )

    def arc(q):
        shift = np.einsum("tsil,sl->tsi", influence, q)
        return nominal + np.einsum("ks,tsi->tki", INCIDENCE, shift)

    def check(path):
        d = np.linalg.norm(path, axis=-1)
        err = abs(d / target - 1)
        return err[:near].max(), err[:span].max(), swept(path, edges[0])

    cmd = np.einsum("sji,sj->si", rotations, base[1:] * mass[:, None])
    original = check(arc(cmd))
    if diagnostics.pop("screen_coast", False) and base.any():
        _, coast_error, coast_gap = check(nominal)
        diagnostics.update(
            coast_pct=float(100 * coast_error),
            coast_ok=bool(coast_error < 0.97 * tol and coast_gap >= 350),
        )
    diagnostics.update(
        before_pct=float(100 * original[0]),
        passive_min_m=float(swept(nominal, edges[0])),
    )
    # Reserve space for projection and valve timing errors. If the natural
    # path approaches the keep-out sphere, also screen the two-orbit coast.
    if local_command is not None and not diagnostics["released"]:
        # Escalate if a local pulse would push a baseline outside its envelope
        # over the coming orbit, or allow a predicted breach to persist.
        if (
            original[1] >= tol
            or abs(np.linalg.norm(arc(cmd)[: span + 79], axis=-1) / target - 1).max()
            >= tol
        ):
            diagnostics["guard_override"] = True
            return supervise(
                r,
                v,
                future,
                target,
                tol,
                mass,
                spent,
                isp,
                limit,
                rotations,
                fuel,
                window,
                diagnostics,
                layout,
            )
    emergency = min(original[2], diagnostics["passive_min_m"]) < 350
    if diagnostics["released"] and not emergency and original[0] > tol:
        diagnostics.update(guard_mode="drift")
        return base, peak, gap
    if diagnostics["released"] and not emergency:
        diagnostics["released"] = False
    if (
        original[0] < tol
        and original[1] < tol
        and not emergency
        and (
            original[0] < tol - 0.0001
            or abs(
                np.linalg.norm(
                    verify_slot(r, v, cmd, mass, rotations, limit, near), axis=2
                )
                / target
                - 1
            ).max()
            <= tol
        )
    ):
        return base, peak, gap
    cap = np.minimum(
        limit * 4.4,
        np.maximum(0, np.minimum(fuel, (WEEK_G - window) / 1000)) * isp * 9.80665,
    )
    bit = limit * VALVE.min_pulse_s
    unit = nominal / np.maximum(1e-9, np.linalg.norm(nominal, axis=2)[:, :, None])
    sensitivity = np.einsum("tki,tsil,ks->tksl", unit, influence, INCIDENCE).reshape(
        len(times), 6, 9
    )
    distances = np.linalg.norm(nominal, axis=2)
    group = np.repeat(np.eye(3), 3, axis=1)
    options = [cmd, np.zeros_like(cmd)]
    # Shape and separation have distinct bounds. No shared slack.
    for horizon in (span, near):
        mat = sensitivity[:horizon].reshape(-1, 9)
        delta = distances[:horizon] - target
        room = target * (tol - 0.0001)
        a = np.vstack((group, mat, -mat, -sensitivity.reshape(-1, 9)))
        b = np.r_[
            cap,
            (room - delta).ravel(),
            (room + delta).ravel(),
            distances.ravel() - CLEARANCE - 2,
        ]
        sol = linprog(
            np.ones(18),
            A_ub=np.vstack((np.c_[group, group], np.c_[a[3:], -a[3:]])),
            b_ub=b,
            method="highs",
        )
        if sol.success:
            q = (sol.x[:9] - sol.x[9:]).reshape(3, 3)
            for threshold in (0.0, 0.5, 1.0):
                candidate = np.where(
                    abs(q) > threshold * bit[:, None],
                    np.sign(q) * np.maximum(abs(q), bit[:, None] * 1.000001),
                    0.0,
                )
                if np.all(abs(candidate).sum(1) <= cap + 1e-12):
                    options.append(candidate)
            if check(arc(options[-1]))[1] < tol:
                break
    if emergency:
        # Seek separation independently, even when the shape LP is infeasible.
        # Maximise the minimum projected clearance up to a 400 m buffer.
        a = sensitivity.reshape(-1, 9)
        sol = linprog(
            np.r_[np.full(18, 0.001), -1.0],
            A_ub=np.vstack(
                (np.c_[group, group, np.zeros(3)], np.c_[-a, a, np.ones(len(a))])
            ),
            b_ub=np.r_[cap, distances.ravel()],
            bounds=[(0, None)] * 18 + [(CLEARANCE + 1, 400)],
            method="highs",
        )
        if sol.success:
            q = (sol.x[:9] - sol.x[9:18]).reshape(3, 3)
            q[abs(q) < bit[:, None]] = 0
            if np.all(abs(q).sum(1) <= cap + 1e-12):
                options.append(q)
    # Discrete single-nozzle alternatives, including a no-burn decision.
    if emergency or not any(check(arc(q))[0] < tol for q in options):
        for s in range(3):
            for value in np.unique(
                np.minimum(cap[s], [bit[s] * 1.001, 0.05, 0.1, 0.2, 0.4, 0.8, cap[s]])
            ):
                if value < bit[s]:
                    continue
                for axis in range(3):
                    for sign in (-1, 1):
                        q = np.zeros_like(cmd)
                        q[s, axis] = value * sign
                        options.append(q)
    ranked = []
    for i, q in enumerate(options):
        first, second, clear = check(arc(q))
        if clear < CLEARANCE + 1 or np.any(abs(q).sum(1) > cap + 1e-9):
            continue
        cost = abs(q).sum()
        # In a degraded state favour passive separation over chasing shape.
        if emergency:
            key = (max(0, 400 - clear), first > tol, second > tol, cost)
        else:
            key = (
                first > tol,
                second > tol,
                int(i != 0 and (second > tol or first > tol)),
                cost,
            )
        ranked.append((key, i, first, second, clear))
    fallback = None
    for _, i, first, second, clear in sorted(ranked):
        q = options[i]
        dv = np.zeros_like(r)
        dv[1:] = np.einsum("sij,sj->si", rotations, q) / mass[:, None]
        if clear < 400 or first >= tol - 0.0002 or i:
            exact = verify_slot(r, v, q, mass, rotations, limit, near)
            if swept(exact, edges[0]) < CLEARANCE:
                continue
            first = float(abs(np.linalg.norm(exact, axis=2) / target - 1).max())
            if (
                first > tol
                and any(a[2] < tol - 0.00001 for a in ranked if a[1] != i)
                and not emergency
            ):
                if fallback is None:
                    fallback = (dv, first, clear)
                continue
        diagnostics.update(
            guard_mode=(
                "drift" if not dv.any() else "separate" if first > tol else "avoid"
            )
            if emergency
            else ("recover" if first > tol else "advance" if i else "hold"),
            after_pct=float(100 * first),
            guard_clearance_m=float(clear),
            guard_override=bool(i or diagnostics.get("guard_override")),
        )
        return dv, peak, gap
    if fallback is not None:
        dv, first, clear = fallback
        diagnostics.update(
            guard_mode="recover",
            after_pct=100 * first,
            guard_clearance_m=float(clear),
            guard_override=True,
        )
        return dv, peak, gap
    raise SafetyStop("安全分离候选均未通过星间距离复核")


def swept(path, initial):
    start = np.concatenate((initial[None], path[:-1]))
    delta = path - start
    fraction = np.clip(
        -(start * delta).sum(2) / np.maximum(1e-20, (delta * delta).sum(2)), 0, 1
    )
    return np.sqrt(((start + fraction[:, :, None] * delta) ** 2).sum(2).min())


def verify_slot(r, v, q, mass, rotations, limit, steps):
    from .fleet_jets import schedule
    from .geometry import gravity

    pulses = []
    knots = {0.0, 5.0}
    for s, row in enumerate(q):
        for pulse in schedule(0, 5, row, limit[s], 100):
            a, b = np.array(pulse["profile"]).T
            knots.update(a)
            j = pulse["nozzle"]
            pulses.append((s, a, b, rotations[s, :, j % 3] * (1 if j < 3 else -1)))
    grid = sorted(knots) + list(range(10, steps * 5 + 1, 5))
    path = []
    for start, end in zip(grid, grid[1:]):
        h = end - start
        acc = np.zeros_like(v)
        if start < 5:
            for s, a, b, axis in pulses:
                acc[s + 1] += axis * np.interp((start + end) / 2, a, b) / mass[s]
        a = gravity(r) + acc
        b = gravity(r + h * v / 2) + acc
        c = gravity(r + h * v / 2 + h * h * a / 4) + acc
        d = gravity(r + h * v + h * h * b / 2) + acc
        r = r + h * v + h * h * (a + b + c) / 6
        v = v + h * (a + 2 * b + 2 * c + d) / 6
        path.append(r[LEFT] - r[RIGHT])
    return np.array(path)
