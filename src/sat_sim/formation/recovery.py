"""V4 finite-horizon recovery in chief RTN coordinates."""

from math import sin, cos
import numpy as np


def transition(n, t):
    u = n * t
    c, s = cos(u), sin(u)
    return np.array(
        [
            [4 - 3 * c, 0, 0, s / n, 2 * (1 - c) / n, 0],
            [6 * (s - u), 1, 0, -2 * (1 - c) / n, (4 * s - 3 * u) / n, 0],
            [0, 0, c, 0, 0, s / n],
            [3 * n * s, 0, 0, c, 2 * s, 0],
            [6 * n * (c - 1), 0, 0, -2 * s, 4 * c - 3, 0],
            [0, 0, -n * s, 0, 0, c],
        ]
    )


def plan(n, x, v, target, seconds, dt, amax, budget, bounds=None, constraints=None):
    """Search bounded HCW impulse sequences. Keep a 10% tracking allowance."""
    initial = np.r_[x, v]
    dest = np.r_[target, [0.0] * 3]
    best = None
    horizon = min(3600, seconds)
    for end in sorted(set(range(180, horizon, 120)) | {horizon}):
        count = min(30, end // dt)
        width = end / count
        reach = np.hstack(
            [transition(n, end - (i + 0.5) * width)[:, 3:] for i in range(count)]
        )
        delta = dest - transition(n, end) @ initial
        # Projections between terminal equality and per-burn balls with
        # vector soft thresholding to favour coast intervals.
        pinv = np.linalg.pinv(reach)
        free = pinv @ delta
        total = budget * 0.90
        caps = width * amax * np.minimum(0.94, 0.45 + 0.004 * np.arange(count) * width)
        if bounds is not None:
            caps = 0.96 * amax * bounds(width, free)
        cost = float("inf")
        if np.linalg.norm(free) <= np.linalg.norm(caps):
            z = np.zeros_like(free)
            dual = z.copy()
            for _ in range(160):
                p = z - dual
                u = (p + pinv @ (delta - reach @ p) + dual).reshape(-1, 3)
                mag = np.maximum(np.linalg.norm(u, axis=1), 1e-15)
                z = (
                    u
                    * (
                        np.minimum(caps, np.maximum(0, mag - 0.025 * width * amax))
                        / mag
                    )[:, None]
                ).ravel()
                dual = u.ravel() - z
            exact = (z + pinv @ (delta - reach @ z)).reshape(-1, 3)
            norm = np.linalg.norm(exact, axis=1)
            if np.all(norm <= caps * 1.03):
                if constraints and not certified(
                    n, initial, exact, width, target, constraints
                ):
                    continue
                cost = float(norm.sum())
                if cost <= total and (
                    best is None or cost + 0.001 * end < best[0] + 0.001 * best[1]
                ):
                    best = cost, end, exact / width
    if best:
        return "return", *best
    # No certified rendezvous. Minimise terminal miss with bounded fuel,
    # weighting final relative speed as another 120 seconds of drift.
    reach[3:] *= 120
    delta[3:] *= 120
    scale = np.linalg.norm(reach, 2) ** 2
    z = np.zeros(count * 3)
    for _ in range(120):
        u = (z + reach.T @ (delta - reach @ z) / scale).reshape(-1, 3)
        mag = np.maximum(np.linalg.norm(u, axis=1), 1e-15)
        norm = np.minimum(caps, mag)
        if bounds is not None and norm.sum() > total:
            # Projection onto a capped sum of impulse magnitudes.
            low, high = 0.0, mag.max()
            for _ in range(30):
                mid = (low + high) / 2
                if np.minimum(caps, np.maximum(mag - mid, 0.0)).sum() > total:
                    low = mid
                else:
                    high = mid
            norm = np.minimum(caps, np.maximum(mag - high, 0.0))
        z = (u * (norm / mag)[:, None]).ravel() * min(1, total / max(1e-15, norm.sum()))
    if constraints and not certified(
        n, initial, z.reshape(-1, 3), width, target, constraints
    ):
        return "infeasible", 0.0, end, np.zeros((count, 3))
    return (
        "mitigate",
        float(np.linalg.norm(z.reshape(-1, 3), axis=1).sum()),
        end,
        z.reshape(-1, 3) / width,
    )


def forecast(state, panel, cfg, jets, radius, n, dt, horizon, axis, epoch):
    """Predict the deputy's pulse authority on a circular orbit in the current plane."""
    from copy import deepcopy
    from .valves import fire

    pair = deepcopy(jets)
    r = np.array(state["r_n_m"], dtype=float)
    v = np.array(state["v_n_m_s"])
    normal = np.cross(r, v)
    normal /= np.linalg.norm(normal)
    tangent = np.cross(normal, r)
    ps = state["power"]
    soc = ps["soc"]
    active = ps["protected"]
    impulse = [0.0]
    eclipse = None
    minimum = soc
    for t in range(0, horizon, dt):
        x, y, z = r * np.cos(n * t) + tangent * np.sin(n * t)
        dark = x < 0 and y * y + z * z < radius**2
        if dark and eclipse is None:
            eclipse = t
        fraction = (
            0 if active else 0.4 + 0.6 * min(1, max(0, (soc - panel.trip) / 0.05))
        )
        request = cfg.max_thrust_n * fraction
        records = fire(pair, epoch + t, dt, [request / 2] * 2, cfg, float("inf"))
        impulse.append(
            impulse[-1] + sum(j["impulse_ns"] for j in records) / cfg.max_thrust_n
        )
        # Assume the array recovers its normal illumination over a slew.
        pv = (
            0
            if dark
            else panel.array_w
            * (1 - (1 - ps["solar_w"] / max(panel.array_w, 1e-9)) * max(0, 1 - t / 60))
        )
        net = pv - panel.base_w - ps["adcs_w"] - (0 if active else panel.service_w)
        soc = np.clip(
            soc
            + (net * 0.95 if net >= 0 else net / 0.95)
            * dt
            / (3600 * panel.capacity_wh),
            0,
            1,
        )
        minimum = min(minimum, soc)
        active = soc < panel.release if active else soc <= panel.trip
    summary = dict(eclipse_in_s=eclipse, min_soc=float(minimum), horizon_s=horizon)

    def bounds(width, free):
        # Slew from measured body +X through the unconstrained reference directions.
        u = free.reshape(-1, 3)
        lengths = np.linalg.norm(u, axis=1)
        u = u / np.maximum(lengths, 1e-15)[:, None]
        angles = np.arccos(
            np.clip(np.sum(u * np.vstack([axis, u[:-1]]), axis=1), -1, 1)
        )
        slew = angles / 0.075 + np.minimum(1, angles) * 6
        # Projection during a turn, including complete loss beyond 90 degrees.
        loss = slew * (
            1 - np.sin(np.minimum(angles, np.pi / 2)) / np.maximum(angles, 1e-12)
        )
        loss[lengths < 1e-12] = 0
        edges = np.arange(len(u) + 1) * width
        start = np.minimum(edges[:-1] + loss, edges[1:])
        return np.maximum(
            0, np.interp(edges[1:], times, impulse) - np.interp(start, times, impulse)
        )

    times = np.arange(len(impulse)) * dt
    return bounds, summary


def predict_gap(state, panel, radius, n, dt, t, horizon=420):
    """Forecast the first eclipse and low-power interval over one orbit."""
    r = np.array(state["r_n_m"], float)
    normal = np.cross(r, state["v_n_m_s"])
    tangent = np.cross(normal / np.linalg.norm(normal), r)
    ps = state["power"]
    times = np.arange(0, 2 * np.pi / n + 1800, dt)
    xyz = r * np.cos(n * times[:, None]) + tangent * np.sin(n * times[:, None])
    dark = (xyz[:, 0] < 0) & ((xyz[:, 1:] ** 2).sum(axis=1) < radius**2)
    if not dark.any():
        return None
    start = int(np.argmax(dark))
    if start * dt > horizon:
        return None
    if dark[start:].all():
        return None
    end = start + int(np.argmax(~dark[start:]))
    base = panel.base_w + ps["adcs_w"]
    load = base + panel.service_w
    net = panel.array_w - load
    entry_soc = min(
        1.0,
        ps["soc"]
        + (net * 0.95 if net > 0 else net / 0.95)
        * start
        * dt
        / (3600 * panel.capacity_wh),
    )
    if load <= 0 or panel.array_w <= base:
        return None
    trigger = start + max(
        0,
        int(
            np.ceil(
                (entry_soc - panel.trip) * 3600 * panel.capacity_wh * 0.95 / load / dt
            )
        ),
    )
    if trigger >= end:
        return None
    exit_soc = max(
        0.0,
        entry_soc
        - ((trigger - start) * load + (end - trigger) * base)
        * dt
        / (0.95 * 3600 * panel.capacity_wh),
    )
    release = end + int(
        np.ceil(
            (panel.release - exit_soc)
            * panel.capacity_wh
            * 3600
            / (panel.array_w - base)
            / 0.95
            / dt
        )
    )
    return dict(
        entry_s=t + start * dt,
        exit_s=t + end * dt,
        trip_s=t + trigger * dt,
        release_s=t + release * dt,
    )


def coast_target(n, target, duration):
    """Balance weighted RTN position and velocity at both ends of a free drift."""
    phi = transition(n, duration)
    weight = np.diag([1.0, 1.0, 1.0, 300.0, 300.0, 300.0])
    dest = weight @ np.r_[target, [0.0] * 3]
    return np.linalg.lstsq(
        np.vstack([weight, weight @ phi]), np.r_[dest, dest], rcond=None
    )[0]


def screen(n, x, v, target, goal, lead, span, limit, keepout, prior=None):
    """Compare cubic approaches and their unpowered HCW arcs in RTN."""
    target = np.asarray(target)
    # Radial and tangential corrections scaled to the coast curvature.
    scale = max(1.0, np.linalg.norm(goal[:3] - target))
    offsets = np.array(
        [
            [r, s, 0.0, 0.0, 0.0, 0.0]
            for r in (0, 0.3, 0.5, 0.75, -0.25, -0.5)
            for s in (0, -0.25, 0.25, -0.5, 0.5, -0.75, 0.75)
        ]
    )
    candidates = goal + offsets * scale
    u = np.linspace(0, 1, 81)[:, None, None]
    pre = (
        (1 - 3 * u**2 + 2 * u**3) * x
        + (u - 2 * u**2 + u**3) * lead * v
        + (3 * u**2 - 2 * u**3) * candidates[:, :3]
        + (u**3 - u**2) * lead * candidates[:, 3:]
    )
    phi = np.array([transition(n, t)[:3] for t in np.linspace(0, span, 81)])
    path = np.concatenate([pre, np.einsum("tij,kj->tki", phi, candidates)])
    # Nearest point on each segment, including interior crossings.
    step = np.diff(path, axis=0)
    start = path[:-1]
    frac = np.clip(
        -(start * step).sum(axis=2) / np.maximum(1e-20, (step * step).sum(axis=2)), 0, 1
    )
    near = np.linalg.norm(start + step * frac[:, :, None], axis=2).min(axis=0)
    peak = np.linalg.norm(path - target, axis=2).max(axis=0)
    margin = min(0.09 * limit, 45.0)
    risk = np.maximum(0, peak - limit + 0.20 * limit) + np.maximum(
        0, keepout + margin - near
    )
    i = int(np.argmin(risk + np.linalg.norm(offsets, axis=1)))
    feasible = (near >= keepout) & (peak <= limit)
    if feasible.any() and not feasible[i]:
        i = int(
            np.argmin(
                np.where(feasible, risk + np.linalg.norm(offsets, axis=1), np.inf)
            )
        )
    if prior is not None and peak[prior] <= limit and near[prior] >= keepout:
        i = prior
    return candidates[i], dict(
        candidate=i,
        nominal_min_m=float(near[0]),
        nominal_peak_m=float(peak[0]),
        predicted_min_m=float(near[i]),
        predicted_peak_m=float(peak[i]),
        conflict=bool(near[i] < keepout or peak[i] > limit),
    )


def clearance(paths, target):
    step = np.diff(paths, axis=0)
    a = paths[:-1]
    frac = np.clip(
        -(a * step).sum(axis=-1) / np.maximum(1e-20, (step * step).sum(axis=-1)), 0, 1
    )
    return np.linalg.norm(a + step * frac[..., None], axis=-1).min(
        axis=0
    ), np.linalg.norm(paths - target, axis=-1).max(axis=0)


def certified(n, state, impulses, width, target, constraints):
    limit, keepout = constraints
    phi = transition(n, width / 2)
    path = [state[:3]]
    for impulse in impulses:
        mid = phi @ state
        mid[3:] += impulse
        state = phi @ mid
        path.extend([mid[:3], state[:3]])
    near, peak = clearance(np.asarray(path), target)
    return near >= keepout and peak <= limit


def constrained_goal(
    n, x, v, target, lead, span, limit, keepout, degrade=False, extended=False
):
    # Reserve a ballistic extension after release for slew and braking.
    target = np.asarray(target)
    goals = np.array(
        [
            transition(n, pad) @ coast_target(n, target, span + 2 * pad)
            for pad in (0, 40, 80, 120, 160)
        ]
    )
    choices = (
        goals[:, None, :]
        + np.array([[0, s, 0, 0, 0, 0] for s in (0, -30, -60, -90, -120, -150)])
    ).reshape(-1, 6)
    u = np.linspace(0, 1, 61)[:, None, None]
    pre = (
        (1 - 3 * u * u + 2 * u**3) * x
        + (u - 2 * u * u + u**3) * lead * v
        + (3 * u * u - 2 * u**3) * choices[:, :3]
        + (u**3 - u * u) * lead * choices[:, 3:]
    )
    phi = np.array([transition(n, t)[:3] for t in np.linspace(0, span + 220, 101)])
    paths = np.concatenate([pre, np.einsum("tij,kj->tki", phi, choices)])
    near, peak = clearance(paths, target)
    valid = (near >= keepout) & (peak <= limit)
    score = peak + 2 * np.maximum(0, keepout + 45 - near)
    i = (
        int(np.argmin(np.where(valid, score, np.inf)))
        if valid.any()
        else int(np.argmin(np.maximum(0, peak - limit) + np.maximum(0, keepout - near)))
    )
    conflict = not bool(valid[i])
    if degrade and conflict:
        # Prefer a buffered separation, then minimize formation excursion.
        shifts = np.arange(0, 601, 30)
        outward = target / max(1e-9, np.linalg.norm(target))
        delta = shifts[:, None] * outward
        additions = np.column_stack((delta, np.zeros_like(delta)))
        candidates = (goals[:, None, :] + additions).reshape(-1, 6)
        coast = np.einsum("tij,kj->tki", phi, candidates)
        z = (
            (1 - 3 * u * u + 2 * u**3) * x
            + (u - 2 * u * u + u**3) * lead * v
            + (3 * u * u - 2 * u**3) * candidates[:, :3]
            + (u**3 - u * u) * lead * candidates[:, 3:]
        )
        near, peak = clearance(np.concatenate([z, coast]), target)
        choices = candidates
        i = int(np.lexsort((peak, np.maximum(0, keepout + 35 - near)))[0])
    if extended and conflict and abs(target[1]) > 1:
        # Move the chosen arc along a bounded Hill solution. No late
        # switching between isolated optimized departure velocities.
        # Search bounded in-plane translations, including the unchanged arc.
        shifts = np.sign(target[0]) * np.linspace(
            0, min(limit * 0.04, 0.04 / (1.5 * n)), 17
        )
        offsets = np.zeros((len(shifts), 6))
        offsets[:, 0] = shifts
        offsets[:, 4] = -1.5 * n * shifts
        arc = coast[:, i : i + 1] + np.einsum("tij,kj->tki", phi, offsets)
        approach = (
            z[:, i : i + 1]
            + (3 * u**2 - 2 * u**3) * offsets[:, :3]
            + (u**3 - u**2) * lead * offsets[:, 3:]
        )
        d, e = clearance(np.concatenate([approach, arc]), target)
        pick = int(np.argmin(np.where(d >= min(keepout + 20, near[i]), e, np.inf)))
        if e[pick] < peak[i]:
            choices[i] += offsets[pick]
            near[i], peak[i] = d[pick], e[pick]
    return choices[i], dict(
        candidate=i,
        nominal_min_m=float(near[0]),
        nominal_peak_m=float(peak[0]),
        predicted_min_m=float(near[i]),
        predicted_peak_m=float(peak[i]),
        conflict=conflict,
        hard=True,
    )
