"""Rotation-invariant four-spacecraft control. All distances and times in SI."""

import numpy as np
from .natural import MU, R, J2, N

LEFT, RIGHT = np.triu_indices(4, 1)
INCIDENCE = (np.eye(4)[LEFT] - np.eye(4)[RIGHT])[:, 1:]
CLEARANCE = 100.0
TICK = 120
HORIZON = 2400


def lengths(kind, scale):
    if kind == "triangle":
        return scale * np.array([0.5, 1, 1, 0.5, np.sqrt(0.75), 1])
    return scale * np.array([np.sqrt(2), 2, np.sqrt(2), np.sqrt(2), 2, np.sqrt(2)])


def gravity(r):
    q = (r * r).sum(axis=1, keepdims=True)
    return (
        -MU
        * r
        / q**1.5
        * (
            1
            + 1.5 * J2 * R**2 / q * (np.array([1.0, 1.0, 3.0]) - 5 * r[:, 2:] ** 2 / q)
        )
    )


def coast(r, v, steps):
    # Shared RK4 integration of all four states. No formation forces.
    future = []
    for _ in range(steps):
        a = gravity(r)
        b = gravity(r + 30 * v)
        c = gravity(r + 30 * v + 900 * a)
        d = gravity(r + 60 * v + 1800 * b)
        r = r + 60 * v + 600 * (a + b + c)
        v = v + 10 * (a + 2 * b + 2 * c + d)
        future.append(r)
    return np.array(future), v


def response(t):
    # Hill impulse response in the local frame.
    u = N * t
    s, c = np.sin(u), np.cos(u)
    z = np.zeros_like(t)
    return (
        np.stack(
            (s, 2 * (1 - c), z, 2 * (c - 1), 4 * s - 3 * u, z, z, z, s), axis=-1
        ).reshape(*t.shape, 3, 3)
        / N
    )


def predict(r, v, target, tol, steps=HORIZON // 60):
    future, _ = coast(r, v, steps)
    edges = future[:, LEFT] - future[:, RIGHT]
    dist = np.linalg.norm(edges, axis=2)
    peak = float(np.max(abs(dist / target - 1)))
    gap = float(dist.min())
    dv = np.zeros((4, 3))
    if peak < tol and gap > CLEARANCE + 1:
        return dv, peak, gap
    normal = np.cross(r[0], v[0])
    normal /= np.linalg.norm(normal)
    radial = future[:, 0] / np.linalg.norm(future[:, 0], axis=1)[:, None]
    basis = np.stack(
        (radial, np.cross(normal, radial), np.broadcast_to(normal, radial.shape)),
        axis=1,
    )
    direction = np.einsum("tij,tkj->tki", basis, edges / dist[:, :, None])
    # Solve for future corrections jointly; only the first is applied.
    times = np.arange(1, steps + 1) * 60
    lag = np.maximum(0, times[:, None] - np.arange(0, times[-1], 360))
    sens = np.einsum("tki,tbij->tkbj", direction, response(lag))
    A = (sens[:, :, :, None, :] * INCIDENCE[None, :, None, :, None]).reshape(
        steps * 6, -1
    )
    lo = (np.maximum(target * (1 - 0.82 * tol), CLEARANCE + 1) - dist).ravel()
    hi = (target * (1 + 0.82 * tol) - dist).ravel()
    norm = np.sum(A * A, axis=1) + 1e-12
    x = np.zeros(A.shape[1])
    for _ in range(40):
        y = A @ x
        violation = np.clip(y, lo, hi) - y
        k = np.argmax(violation**2 / norm)
        if abs(violation[k]) < 0.001:
            break
        x += A[k] * (violation[k] / norm[k])
    radial = r[0] / np.linalg.norm(r[0])
    dv[1:] = x[:9].reshape(3, 3) @ np.stack([radial, np.cross(normal, radial), normal])
    return dv, peak, gap


class SafetyStop(ValueError):
    """A safety interlock terminated propagation before publishing a frame."""


class Geometry:
    def __init__(self, cfg):
        self.cfg = cfg
        self.target = lengths(cfg.layout.kind, 1000 * cfg.layout.scale_km)
        self.tol = cfg.geometry_pct / 100
        self.previous = None
        self.dv = np.zeros((4, 3))
        self.good = 0
        self.shots = 0
        self.guard = {}
        # A focus run is the exact prefix of the 90-day experiment. Do not
        # truncate the planner's lookahead near the end of the focus window.
        from .fleet import FOCUS_END_S, QUARTER_S

        self.planning_end = (
            QUARTER_S if cfg.duration_s == FOCUS_END_S else cfg.duration_s
        )
        self.timing = None
        self.recovery = None
        if cfg.safety_first and cfg.duration_s <= 604800 and not cfg.auto_recapture:
            from .timing import Timing

            if cfg.cooperative:
                from .cooperative import Cooperative

                self.timing = Cooperative(cfg)
            else:
                self.timing = Timing(cfg)
        if cfg.weekly_budget:
            from .minfuel import RollingFuel

            self.ledger = RollingFuel()
            if cfg.auto_recapture:
                from .recapture import Recapture

                self.recovery = Recapture(self.ledger)

    def sample(self, states, index):
        r = np.array([s["r_n_m"] for s in states.values()])
        edges = r[LEFT] - r[RIGHT]
        dist = np.linalg.norm(edges, axis=1)
        worst = float(np.max(abs(dist / self.target - 1)))
        self.good += int(worst <= self.tol)
        self.shots += sum(len(s.get("pulses", ())) for s in states.values())
        gap = float(dist.min())
        if self.previous is not None:
            delta = edges - self.previous
            a = np.clip(
                -np.sum(self.previous * delta, axis=1)
                / np.maximum(1e-24, np.sum(delta * delta, axis=1)),
                0,
                1,
            )
            gap = float(
                np.min(np.linalg.norm(self.previous + a[:, None] * delta, axis=1))
            )
        self.previous = edges
        t = index * self.cfg.step_s
        if self.cfg.geometry_hold and gap < CLEARANCE:
            raise SafetyStop(f"{t} s 前的星间距离低于安全门限（{gap:.6f} m）")
        self.dv.fill(0.0)
        peak = minimum = None
        remaining = self.cfg.duration_s - t
        budget_info = {}
        recovering = self.recovery and (self.recovery.engaged or worst > self.tol)
        timing = (
            self.timing.sample(states, worst, self.shots, self.tol, remaining == 0)
            if self.timing
            else None
        )
        if self.cfg.geometry_fuel:
            from .minfuel import (
                INTERVAL,
                STEPS,
                optimize,
                BOTTLENECK_WEIGHT,
                INNER_RATIO,
            )
            from .dynamics import body_matrix

            if t % INTERVAL == 0 and remaining >= 60:
                v = np.array([s["v_n_m_s"] for s in states.values()])
                steps = STEPS
                if recovering:
                    from .recapture import HORIZON as RECOVERY_STEPS

                    steps = RECOVERY_STEPS
                future, _ = coast(r, v, min(steps, (self.planning_end - t) // 60))
                sats = self.cfg.satellites[1:]
                deputies = list(states.values())[1:]
                mass = np.array([s["mass_kg"] for s in deputies])
                remaining_fuel = np.array([s["propellant_kg"] for s in deputies])
                spent = np.array([s.propellant_kg for s in sats]) - remaining_fuel
                isp = np.array([s.isp_s for s in sats])
                limit = np.array([s.thrust_limit_n for s in sats])
                rotations = np.array([body_matrix(s["sigma_bn"]) for s in deputies])
                window = None
                if self.cfg.weekly_budget:
                    from .minfuel import (
                        WEEK_G,
                        balance_weight,
                        DISPATCH_BITS,
                        MAX_STARTS,
                    )

                    layout = self.cfg.layout.kind if self.cfg.adaptive_burns else None
                    if layout:
                        budget_info.update(
                            start_limit=MAX_STARTS, dispatch_bits=DISPATCH_BITS[layout]
                        )
                    window = self.ledger.usage(t, 1000 * spent)
                    budget_info.update(
                        weekly_used_g=window.tolist(), weekly_limit_g=WEEK_G
                    )
                planner = optimize
                if self.cfg.safety_first:
                    from .safe_hold import supervise

                    budget_info["released"] = self.guard.get("released", False)
                    if self.timing:
                        budget_info["screen_coast"] = True
                    planner = supervise
                    if recovering:
                        planner = self.recovery.plan
                autonomous = self.cfg.agent_link and self.cfg.agent_link.autonomous
                if autonomous:
                    if self.cfg.agent_link.direct:
                        from .intent import command
                    else:
                        from .distributed import command

                    requested = command(
                        self.timing,
                        timing,
                        t,
                        r,
                        v,
                        mass,
                        rotations,
                        isp,
                        limit,
                        remaining_fuel,
                        window,
                        len(future),
                    )
                    if requested is not None and not budget_info["released"]:
                        budget_info["_local_command"] = requested
                    else:
                        timing["fallback"] = (
                            "stale" if requested is None else "protection"
                        )
                self.dv, peak, minimum = planner(
                    r,
                    v,
                    future,
                    self.target,
                    self.tol,
                    mass,
                    spent,
                    isp,
                    limit,
                    rotations,
                    remaining_fuel,
                    window,
                    budget_info if window is not None else None,
                    layout if window is not None else None,
                )
                if self.cfg.safety_first:
                    if self.timing:
                        budget_info.pop("screen_coast", None)
                        if autonomous:
                            actual = np.einsum(
                                "sji,sj->si", rotations, self.dv[1:] * mass[:, None]
                            )
                            if requested is not None and (
                                np.max(abs(requested - self.dv)) > 1e-12
                                or budget_info.get("guard_override")
                            ):
                                timing["fallback"] = "protection"
                            timing.update(
                                version=6,
                                assigned_ns=np.abs(actual).sum(1).tolist(),
                                actual_body_ns=actual.tolist(),
                                accepted="fallback" not in timing,
                                burn=bool(self.dv.any()),
                            )
                            if self.cfg.agent_link.direct:
                                from .intent import settle

                                settle(self.timing, timing, actual, t)
                        elif self.cfg.cooperative:

                            def replan(trial):
                                return planner(
                                    r,
                                    v,
                                    future,
                                    self.target,
                                    self.tol,
                                    mass,
                                    spent,
                                    isp,
                                    limit,
                                    rotations,
                                    remaining_fuel,
                                    window,
                                    trial,
                                    layout,
                                )

                            self.timing.coordinate(
                                timing,
                                budget_info,
                                self.dv,
                                peak,
                                self.tol,
                                mass,
                                rotations,
                                isp,
                                replan,
                            )
                        else:
                            self.timing.dispatch(
                                timing, budget_info, self.dv, peak, self.tol
                            )
                    self.guard = {
                        "guard_mode": budget_info.pop("guard_mode"),
                        "released": budget_info.pop("released"),
                    }
                    if "recovery_reason" in budget_info:
                        self.guard["recovery_reason"] = budget_info.pop(
                            "recovery_reason"
                        )
        elif self.cfg.geometry_hold and t % TICK == 0 and remaining >= 60:
            v = np.array([s["v_n_m_s"] for s in states.values()])
            self.dv, peak, minimum = predict(
                r, v, self.target, self.tol, min(HORIZON, remaining) // 60
            )
        policy = {}
        if self.cfg.geometry_fuel and peak is not None:
            policy = dict(
                planning_s=len(future) * 60,
                balance_weight=balance_weight(layout)
                if self.cfg.weekly_budget
                else BOTTLENECK_WEIGHT,
                **budget_info,
                inner_pct=self.cfg.geometry_pct * INNER_RATIO,
            )
            if recovering:
                from .recapture import INNER

                policy.pop("balance_weight")
                policy.pop("dispatch_bits")
                policy["inner_pct"] = self.cfg.geometry_pct * INNER
        if self.recovery:
            # Count only published samples, never a rejected safety-stop step.
            h = self.recovery.history
            event = h.sample(t, worst <= self.tol)
            h.closest = min(gap, h.closest)
            if recovering:
                policy["capture_state"] = (
                    "locked"
                    if h.locked
                    else "lost"
                    if h.loss is not None
                    else "confirming"
                )
                if event:
                    policy["capture_event"] = event
        return dict(
            **({"timing": timing} if timing is not None else {}),
            **policy,
            **self.guard,
            error_pct=100 * worst,
            pass_pct=100 * self.good / (index + 1),
            swept_min_m=gap,
            shots=self.shots,
            forecast_pct=None if peak is None else 100 * peak,
            forecast_min_m=minimum,
            correction=bool(self.dv.any()),
        )
