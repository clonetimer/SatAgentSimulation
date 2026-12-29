"""Two-orbit receding-horizon minimum propellant control for four spacecraft."""

from collections import deque

import numpy as np
from scipy.optimize import linprog
from .triangle import VALVE
from .geometry import SafetyStop, LEFT, RIGHT, CLEARANCE, INCIDENCE, coast, response

INTERVAL = 480
STEPS = 190
# Objective in grams. Favor the limiting deputy over a lower fleet sum.
BOTTLENECK_WEIGHT = 4.0
# Plan toward 4.5% with a 5% external tolerance.
INNER_RATIO = 0.90


WEEK = 7 * 86400
# Leave margin below both 5.48 g/day and 2 kg / 365 days.
WEEK_G = 38.32
WINDOW_WEIGHT = 0.35


class RollingFuel:
    """Charge actual expenditure to its dispatch slot, including both endpoints.

    All burns finish within five seconds. With 480 s slots and WEEK an
    exact multiple, this also bounds windows that cut through a pulse.
    """

    def __init__(self):
        self.history = deque()

    def usage(self, t, cumulative_g):
        self.history.append((t, cumulative_g.copy()))
        while self.history[0][0] < t - WEEK:
            self.history.popleft()
        return cumulative_g - self.history[0][1]

    def allowances(self, slots):
        """Cumulative grams available through each future dispatch, before new burns.

        History entries are pre-burn readings. A pulse at t-WEEK is still
        charged at t, and is released only at the next dispatch. Do not use
        a later allowance to fund an earlier burn.
        """
        now, spent = self.history[-1]
        if slots < 1 or (slots - 1) * INTERVAL > WEEK:
            raise ValueError("燃料预测时域须在滚动七天内")
        history = iter(self.history)
        _, prior = next(history)
        entry = next(history, None)
        out = []
        for k in range(slots):
            cutoff = now - WEEK + k * INTERVAL
            while entry is not None and entry[0] <= cutoff:
                _, prior = entry
                entry = next(history, None)
            out.append(WEEK_G - (spent - prior))
        return np.maximum(0.0, out)


# The midpoint in a triangle has less work than the two outer deputies.
# Balance lifetime fuel there. The ring needs weekly headroom for all three.
# Values are dispatch thresholds in hardware minimum impulse bits.
DISPATCH_BITS = {"triangle": 1.75, "ring": 2.5}
MAX_STARTS = 2


def balance_weight(layout):
    return BOTTLENECK_WEIGHT if layout == "triangle" else WINDOW_WEIGHT


def sparse_dispatch(demand, minimum, layout):
    """Defer small components and keep at most two nozzle starts per deputy.

    Residuals enter the next solve through measured state, never as extra
    impulse carried over from an obsolete plan.
    """
    sparse = demand.copy()
    sparse[abs(sparse) < DISPATCH_BITS[layout] * minimum[:, None]] = 0
    order = np.argsort(-abs(sparse), axis=1, kind="stable")
    np.put_along_axis(sparse, order[:, MAX_STARTS:], 0, axis=1)
    return sparse


def frames(r, v, future):
    h = np.cross(r[0], v[0])
    h /= np.linalg.norm(h)
    radial = np.vstack((r[0], future[:, 0]))
    radial /= np.linalg.norm(radial, axis=1)[:, None]
    return np.stack(
        [radial, np.cross(h, radial), np.broadcast_to(h, radial.shape)], axis=1
    )


def optimize(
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
    window=None,
    diagnostics=None,
    layout=None,
):
    edges = future[:, LEFT] - future[:, RIGHT]
    dist = np.linalg.norm(edges, axis=2)
    peak = float(abs(dist / target - 1).max())
    gap = float(dist.min())
    dv = np.zeros((4, 3))
    if peak < (tol if window is None else INNER_RATIO * tol) and gap > CLEARANCE + 1:
        return dv, peak, gap
    # Future thrust axes approximate the current inertially held body axes.
    basis = frames(r, v, future)
    times = 60 * np.arange(1, len(future) + 1)
    burns = np.arange(0, times[-1], INTERVAL)
    direction = np.einsum(
        "tij,tkj->tki", basis[1:], edges / np.maximum(dist[:, :, None], 1e-12)
    )
    lag = np.maximum(0, times[:, None] - burns - 2.5)
    sens = np.einsum("tki,tbij->tkbj", direction, response(lag))
    axes = basis[burns // 60, None] @ rotations
    # Decision variables are signed nozzle impulse magnitudes, in N s.
    mat = np.einsum(
        "tkbj,bsji,ks->tkbsi", sens, axes / mass[None, :, None, None], INCIDENCE
    ).reshape(dist.size, -1)
    dim = mat.shape[1]
    costs = 1000 / (isp * 9.80665)
    allocation = np.tile(np.repeat(np.diag(costs), 3, axis=1), (1, len(burns)))
    # Joint L1 fuel cost and epigraph of largest cumulative per-satellite use.
    weight = BOTTLENECK_WEIGHT
    prior = spent * 1000
    available = fuel * 1000
    prices = np.ones(3)
    if window is not None:
        # Reduce concentration before a deputy runs out of weekly headroom.
        # Do not borrow any future expiries for the current horizon.
        available = np.minimum(available, np.maximum(0, WEEK_G - window))
        prices += 0.75 * (window / WEEK_G) ** 4 + 0.25 * prior / max(1, prior.mean())
        if layout != "triangle":
            prior = window
        weight = balance_weight(layout)
    if diagnostics and "allocation_preference" in diagnostics:
        # Reprice the flight plan without changing hardware or constraint matrices.
        preferred, strength = diagnostics["allocation_preference"]
        prices *= 1 + strength
        prices[preferred] *= (1 - strength) / (1 + strength)
    if diagnostics and "allocation_price" in diagnostics:
        prices *= diagnostics["allocation_price"]
    costs_all = np.tile(prices @ allocation, 2)
    slot = np.kron(np.eye(len(burns) * 3), np.ones((1, 3)))
    cap = np.tile(limit * 4.4, len(burns))
    if diagnostics and "allocation_cap_ns" in diagnostics:
        cap[:3] = np.minimum(cap[:3], diagnostics["allocation_cap_ns"])
    bounds = np.vstack(
        [
            np.c_[slot, slot, np.zeros((len(cap), 2))],
            np.c_[allocation, allocation, -np.ones(3), np.zeros(3)],
            np.c_[allocation, allocation, np.zeros((3, 2))],
        ]
    )
    budget = np.r_[cap, -prior, available]
    # Ease toward the inner objective over a quarter orbit. An immediate
    # 4.5% demand at the first 60 s knot can saturate all three deputies
    # even while the actual geometry is still within the 5% envelope.
    margin = INNER_RATIO * tol
    if window is not None:
        margin += (0.96 - INNER_RATIO) * tol * np.maximum(0, 1 - times[:, None] / 1440)
    lower = (np.maximum(target * (1 - margin), CLEARANCE + 1) - dist).ravel()
    upper = (target * (1 + margin) - dist).ravel()
    # Start at local extrema of each edge. Add violated constraints from the
    # full 60 s grid before accepting a plan. Penalize inner-envelope slack.
    ids = np.arange(dist.size).reshape(dist.shape)
    selected = np.unique(
        np.r_[
            ids[0],
            ids[-1],
            ids[dist.argmin(0), np.arange(6)],
            ids[dist.argmax(0), np.arange(6)],
        ]
    )
    for _ in range(8):
        m = mat[selected]
        a = np.c_[m, -m, np.zeros(len(m))]
        limits = np.c_[np.vstack([a, -a]), -np.ones(len(m) * 2)]
        sol = linprog(
            np.r_[costs_all, weight, 100.0],
            A_ub=np.vstack([bounds, limits]),
            b_ub=np.r_[budget, upper[selected], -lower[selected]],
            method="highs",
        )
        if not sol.success:
            raise RuntimeError("多轨燃料规划失败：" + sol.message)
        x = sol.x[:dim] - sol.x[dim : 2 * dim]
        move = np.einsum("ij,j->i", mat, x)
        violation = np.maximum(lower - move, move - upper) - sol.x[-1]
        if violation.max() < 0.001:
            break
        selected = np.union1d(selected, np.flatnonzero(violation > 0.0005))
    demand = x[:9].reshape(3, 3)
    # When the linear approximation cannot meet the inner envelope, refine
    # against a shorter arc before dispatching an aggressive first impulse.
    if diagnostics is not None:
        diagnostics["dispatch_horizon_s"] = len(future) * 60
        diagnostics["inner_slack_m"] = float(sol.x[-1])
    if (sol.x[-1] > 0.05 or abs(demand).max() > 0.38) and len(future) > 60:
        refined, _, _ = optimize(
            r,
            v,
            future[:60],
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
        return refined, peak, gap
    minimum = VALVE.min_pulse_s * limit
    demand[abs(demand) < minimum[:, None]] = 0
    candidate = demand if layout is None else sparse_dispatch(demand, minimum, layout)
    dv[1:] = np.einsum("sij,sj->si", rotations, candidate) / mass[:, None]
    reduced = not np.array_equal(candidate, demand)
    if layout and diagnostics is not None:
        diagnostics.update(
            requested_starts=np.count_nonzero(demand, axis=1).tolist(),
            limited_starts=np.count_nonzero(candidate, axis=1).tolist(),
            guard_override=False,
        )
    if dv.any() or reduced:
        look = min(len(future), INTERVAL // 60)
        near, _ = coast(r, v + dv, look)
        forecast = np.linalg.norm(near[:, LEFT] - near[:, RIGHT], axis=2)
        if reduced and (
            abs(forecast / target - 1).max() > tol or forecast.min() < CLEARANCE + 1
        ):
            # Safety takes precedence over wear. Recheck the unsparsified,
            # fuel-constrained command before the existing short-arc fallback.
            dv[1:] = np.einsum("sij,sj->si", rotations, demand) / mass[:, None]
            near, _ = coast(r, v + dv, look)
            forecast = np.linalg.norm(near[:, LEFT] - near[:, RIGHT], axis=2)
            if diagnostics is not None:
                diagnostics["guard_override"] = True
        if abs(forecast / target - 1).max() > tol or forecast.min() < CLEARANCE + 1:
            if len(future) > 60:
                refined, _, _ = optimize(
                    r,
                    v,
                    future[:60],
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
                return refined, peak, gap
            if forecast.min() <= CLEARANCE and dist[:look].min() <= CLEARANCE:
                raise SafetyStop("短弧复核未找到满足安全距离的机动")
            if forecast.min() <= CLEARANCE or (
                abs(dist[:look] / target - 1).max() < tol
                and dist[:look].min() > CLEARANCE + 1
            ):
                dv.fill(0)
    return dv, peak, gap
