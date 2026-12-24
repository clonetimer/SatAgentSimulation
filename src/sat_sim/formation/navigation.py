"""Delayed dual orbit fixes with an independent scalar range update."""

from collections import deque
import numpy as np


class Navigation:
    def __init__(self, config, mu):
        self.cfg = config.hold
        self.dt = config.step_s
        self.mu = mu
        self.rng = np.random.default_rng(self.cfg.nav_seed)
        self.queue = deque()
        self.solution = None
        self.epoch = -1

    def propagate(self, state, dv):
        # Two-body RK4 and an equivalent midpoint impulse from actuator telemetry.
        h = self.dt

        def deriv(s):
            r = s[:, :3]
            return np.hstack(
                (s[:, 3:], -self.mu * r / np.linalg.norm(r, axis=1)[:, None] ** 3)
            )

        s = state.copy()
        s[1, 3:] += dv / 2
        k1 = deriv(s)
        k2 = deriv(s + h * k1 / 2)
        k3 = deriv(s + h * k2 / 2)
        k4 = deriv(s + h * k3)
        s += h * (k1 + 2 * k2 + 2 * k3 + k4) / 6
        s[1, 3:] += dv / 2
        return s

    def sample(self, frame, axis):
        c = self.cfg
        i = frame["seq"]
        truth = np.array(
            [
                list(frame[k]["r_n_m"]) + list(frame[k]["v_n_m_s"])
                for k in ("chief", "deputy")
            ]
        )
        raw = truth + self.rng.normal(size=(2, 6)) * (
            [c.position_sigma_m] * 3 + [c.velocity_sigma_m_s] * 3
        )
        distance = np.linalg.norm(truth[1, :3] - truth[0, :3])
        measured = max(0.0, float(distance + self.rng.normal() * c.range_sigma_m))
        delta = raw[1, :3] - raw[0, :3]
        length = np.linalg.norm(delta)
        fix = raw.copy()
        variance = 2 * c.position_sigma_m**2
        gain = variance / (variance + c.range_sigma_m**2) if variance else 0.0
        if length:
            correction = delta * (measured - length) * gain / (2 * length)
            fix[0, :3] -= correction
            fix[1, :3] += correction
        dv = (
            (axis + getattr(self, "axis", axis))
            * 0.5
            * frame["relative"]["thrust_n"]
            * self.dt
            / frame["deputy"]["mass_kg"]
        )
        self.axis = axis
        self.queue.append((i, fix, dv, measured, raw))
        while len(self.queue) > 1 + c.nav_delay_s // self.dt:
            self.queue.popleft()
        epoch, obs, move, rng, packet = self.queue[0]
        if self.solution is None:
            self.solution = obs
        elif epoch != self.epoch:
            pred = self.propagate(self.solution, move)
            weights = np.array(
                [0.12 if c.position_sigma_m else 1.0] * 3
                + [0.18 if c.velocity_sigma_m_s else 1.0] * 3
            )
            self.solution = pred + weights * (obs - pred)
        self.epoch = epoch
        current = self.solution
        for _, _, move, _, _ in list(self.queue)[1:]:
            current = self.propagate(current, move)
        return dict(
            source_seq=epoch,
            range_m=rng,
            orbit_fixes=packet.tolist(),
            estimate=current.tolist(),
        )
