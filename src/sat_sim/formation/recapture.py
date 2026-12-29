"""V4 constrained re-acquisition after an observed D/E geometry loss.

The chief remains passive. Work in signed body-axis impulse (N s), then
screen each dispatch with the actual valve model and independent separation
guard. A predicted return is never counted as a measured acquisition.
"""

import numpy as np
from scipy.optimize import linprog
from scipy.sparse import csr_matrix

from .geometry import CLEARANCE, INCIDENCE, LEFT, RIGHT, coast, gravity
from .minfuel import INTERVAL, MAX_STARTS, VALVE, WEEK_G
from .natural import J2, MU, R
from .safe_hold import supervise, swept, verify_slot

# Same one-orbit window as the natural-case preset, slightly longer than
# the 500 km reference period. Count elapsed time, not number of samples.
CONFIRM_S = 5680
KNOT_S = 60
SLOTS = 24
HORIZON = SLOTS * INTERVAL // KNOT_S
HALF_ORBIT_SLOTS = 6
REPLAN_SLOTS = 3
INNER = 0.96
SEPARATION_ALERT_M = 350.0


class CaptureHistory:
    """Observe actual six-baseline samples, including those between dispatches."""

    def __init__(self):
        self.first_loss = self.first_return = self.loss = self.candidate = None
        self.first_lock = self.last_lock = None
        self.longest = self.losses = self.captures = 0
        self.locked = True
        self.closest = float("inf")

    def sample(self, time, inside):
        if not inside:
            if self.first_loss is None:
                self.first_loss = time
            if self.loss is None:
                self.loss = time
                self.losses += 1
            self.candidate = None
            self.locked = False
            self.longest = max(self.longest, time - self.loss)
        elif self.loss is not None:
            self.longest = max(self.longest, time - self.loss)
            self.loss = None
            self.candidate = time
            if self.first_return is None:
                self.first_return = time
            return "return"
        elif not self.locked and time - self.candidate >= CONFIRM_S:
            self.locked = True
            self.last_lock = time
            if self.first_lock is None:
                self.first_lock = time
            self.captures += 1
            return "confirmed"
        else:
            return None
        return "loss" if time == self.loss else None

    def summary(self):
        return dict(
            confirm_window_s=CONFIRM_S,
            first_loss_s=self.first_loss,
            first_return_s=self.first_return,
            first_confirmed_s=self.first_lock,
            last_confirmed_s=self.last_lock,
            loss_count=self.losses,
            capture_count=self.captures,
            longest_loss_s=self.longest,
            open_loss_s=self.loss,
            locked=self.locked,
        )


def gravity_gradient(r):
    """Derivative of the central + J₂ model used by geometry.coast."""
    q = (r * r).sum(-1)[..., None, None]
    z = r[..., 2, None, None]
    x = r[..., None]
    xx = x @ x.swapaxes(-1, -2) / q
    pole = np.array([[0.0], [0.0], [1.0]])
    u = z * z / q
    j = 1.5 * J2 * R**2 / q
    return (
        MU
        / q**1.5
        * (
            3 * xx
            - np.eye(3)
            + j
            * (
                (5 - 35 * u) * xx
                + 10 * z / q * (x @ pole.T + pole @ x.swapaxes(-1, -2))
                - (1 - 5 * u) * np.eye(3)
                - 2 * pole @ pole.T
            )
        )
    )


def transitions(positions):
    """Cumulative deputy state transitions at each 60 s knot."""
    h = KNOT_S
    middle = (positions[:-1] + positions[1:]) / 2
    middle -= h**2 / 8 * gravity(middle.reshape(-1, 3)).reshape(middle.shape)
    end = gravity_gradient(positions)
    mid = gravity_gradient(middle)
    # RK4 variational equations: dx/dt = v, dv/dt = grad(g) x.
    x, v = np.eye(6)[:3], np.eye(6)[3:]
    a = end[:-1] @ x
    b = mid @ (x + h / 2 * v)
    c = mid @ (x + h / 2 * v + h**2 / 4 * a)
    d = end[1:] @ (x + h * v + h**2 / 2 * b)
    phi = np.concatenate(
        (x + h * v + h**2 / 6 * (a + b + c), v + h / 6 * (a + 2 * b + 2 * c + d)),
        axis=-2,
    )
    full = np.empty((len(positions), 3, 6, 6))
    full[0] = np.eye(6)
    for i, step in enumerate(phi):
        full[i + 1] = step @ full[i]
    return full


def influence(r, future, mass, rotations, unit):
    """Map all future slot impulses to first-order changes in all six lengths."""
    stride = INTERVAL // KNOT_S
    phi = transitions(np.concatenate([r[None, 1:], future[:, 1:]]))
    inv = np.linalg.inv(phi[:-1:stride])
    # Center of a five-second dispatch. Use the current inertial hold axes for
    # planning only. Each actual dispatch uses the measured body orientation.
    initial = (inv[..., 3:] - 2.5 * inv[..., :3]) @ rotations
    projected = (unit[:, None] @ phi[1:, :, :3]).transpose(0, 2, 1, 3)
    projected *= INCIDENCE[None, :, :, None] / mass[None, None, :, None]
    change = np.einsum("tkia,biaj->tkbij", projected, initial)
    live = np.arange(len(future))[:, None] >= stride * np.arange(len(inv))
    change *= live[:, None, :, None, None]
    return change.reshape(len(future) * 6, -1)


def solve_plan(r, future, target, tol, mass, rotations, limit, allowance, price):
    """Return signed impulses, or None if the independent hard bounds fail.

    Penalize the peak excess *per edge, per half-orbit*. A single unreachable
    edge early in the prediction must not mask improvements elsewhere.
    Coasting (including waiting for a budget expiry) has zero impulse cost.
    """
    edges = future[:, LEFT] - future[:, RIGHT]
    dist = np.linalg.norm(edges, axis=2)
    sensitivity = influence(r, future, mass, rotations, edges / dist[..., None])
    slots = len(allowance)
    dim = 9 * slots
    # Positive / negative body components share the same valve time and
    # per-deputy budget. Only the last bound of a constant plateau is needed.
    slot = np.repeat(np.eye(3 * slots), 3, axis=1)
    cumulative = slot.reshape(slots, 3, dim).cumsum(0).reshape(-1, dim)
    cap = np.tile(4.4 * limit, (slots, 1))
    available = np.minimum(allowance, cap.cumsum(0))
    keep = np.r_[(np.diff(available, axis=0) > 0).ravel(), [True] * 3]
    fuel = np.vstack((slot, cumulative[keep]))
    bounds = np.r_[cap.ravel(), available.ravel()[keep]]

    group = np.arange(len(dist)) // (HALF_ORBIT_SLOTS * INTERVAL // KNOT_S)
    blocks = np.kron(np.eye(group[-1] + 1)[group], np.diag(target * 0.001))
    # Slack is in parts per thousand of nominal length, fuel cost is per N s.
    cost = np.r_[
        0.9 * np.tile(np.repeat(price, 3), 2 * slots), np.ones(blocks.shape[1])
    ]
    hard = np.c_[fuel, fuel, np.zeros((len(fuel), blocks.shape[1]))]
    upper = (target * (1 + INNER * tol) - dist).ravel()
    lower = (dist - target * (1 - INNER * tol)).ravel()
    margin = dist.ravel() - (CLEARANCE + 2)
    # Start with sparse knots; add any violated rows over the full grid.
    pick = np.arange(dist.size).reshape(-1, 6)[1::4].ravel()
    for _ in range(10):
        a = sensitivity[pick]
        b = -blocks[pick]
        rows = np.vstack(
            (hard, np.c_[a, -a, b], np.c_[-a, a, b], np.c_[-a, a, np.zeros_like(b)])
        )
        rhs = np.r_[bounds, upper[pick], lower[pick], margin[pick]]
        sol = linprog(cost, A_ub=csr_matrix(rows), b_ub=rhs, method="highs")
        if not sol.success:
            return None
        impulse = sol.x[:dim] - sol.x[dim : 2 * dim]
        delta = sensitivity @ impulse
        excess = np.maximum(delta - upper, -delta - lower) - blocks @ sol.x[2 * dim :]
        gap = margin + delta
        if excess.max() <= 0.03 and gap.min() >= -1e-7:
            return impulse.reshape(slots, 3, 3)
        pick = np.union1d(pick, np.flatnonzero((excess > 0.012) | (gap < 0)))
    return None


def quantize(demand, limit, cap):
    bit = VALVE.min_pulse_s * limit[:, None]
    q = np.where(
        abs(demand) > 0.85 * bit,
        np.sign(demand) * np.maximum(abs(demand), bit * 1.00001),
        0.0,
    )
    # Round the normalization inward when several nozzles share the cap.
    q *= np.minimum(1.0, cap / (abs(q).sum(1) + 1e-13))[:, None]
    q[abs(q) < bit] = 0
    return q


class Recapture:
    """Retain closed-loop guidance after loss, including across safety drift."""

    def __init__(self, ledger):
        self.ledger = ledger
        self.history = CaptureHistory()
        self.pending = []

    @property
    def engaged(self):
        return self.history.first_loss is not None

    def plan(
        self,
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
        info,
        layout,
    ):
        rel = r[LEFT] - r[RIGHT]
        path = future[:, LEFT] - future[:, RIGHT]
        dist = np.linalg.norm(path, axis=2)
        peak = float(abs(dist / target - 1).max())
        minimum = float(dist.min())
        passive = float(swept(path, rel))
        info.update(passive_min_m=passive, released=False)
        n = min(96, len(future) * 12)

        def guard():
            self.pending.clear()
            info.update(released=True, recovery_reason="separation")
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
                info,
                layout,
            )

        if passive < SEPARATION_ALERT_M:
            return guard()
        if peak < INNER * tol:
            self.pending.clear()
            info.update(guard_mode="coast", recovery_reason="natural")
            return np.zeros_like(r), peak, minimum

        exhaust = isp * 9.80665
        slots = (len(future) * KNOT_S + INTERVAL - 1) // INTERVAL
        allowance = np.minimum(fuel, self.ledger.allowances(slots) / 1000) * exhaust
        # Nanosecond rounding of the opening/closing events must not overspend.
        cap = np.minimum(limit * 4.4, np.maximum(allowance[0] - 1e-8, 0.0))
        if not self.pending:
            price = 220.0 / isp * (1 + 1.4 * (window / WEEK_G) ** 6)
            plan = solve_plan(
                r, future, target, tol, mass, rotations, limit, allowance, price
            )
            if plan is None:
                info.update(
                    guard_mode="drift", released=True, recovery_reason="infeasible"
                )
                return np.zeros_like(r), peak, minimum
            self.pending = list(plan[:REPLAN_SLOTS])
        demand = self.pending.pop(0)
        q = quantize(demand, limit, cap)
        info.update(recovery_cap_ns=cap.tolist(), plan_slots_left=len(self.pending))
        if not q.any():
            if np.any(cap < limit * VALVE.min_pulse_s):
                reason = "budget"
            elif demand.any():
                reason = "minimum_pulse"
            else:
                reason = "phase"
            info.update(guard_mode="coast", recovery_reason=reason)
            return np.zeros_like(r), peak, minimum

        # Revalidate the actual pulse train every 480 seconds, regardless of
        # the original plan. A near pass always goes to the separation guard.
        exact = verify_slot(r, v, q, mass, rotations, limit, n)
        clearance = float(swept(exact, rel))
        dv = np.zeros_like(r)
        dv[1:] = (rotations @ q[..., None])[..., 0] / mass[:, None]
        coast_after, _ = coast(r, v + dv, len(future))
        clearance = min(
            clearance, float(swept(coast_after[:, LEFT] - coast_after[:, RIGHT], rel))
        )
        if clearance < SEPARATION_ALERT_M:
            self.pending.clear()
            info.update(guard_mode="drift", released=True, recovery_reason="unsafe_arc")
            return np.zeros_like(r), peak, minimum
        worst = float(abs(np.linalg.norm(exact, axis=2) / target - 1).max())
        info.update(
            guard_mode="track"
            if self.history.locked
            and abs(np.linalg.norm(rel, axis=1) / target - 1).max() <= tol
            else "approach",
            guard_clearance_m=clearance,
            after_pct=100 * worst,
            guard_override=bool((np.count_nonzero(q, axis=1) > MAX_STARTS).any()),
        )
        return dv, peak, minimum
