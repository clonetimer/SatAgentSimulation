"""RL2 online timing decisions for safety-screened natural formation maneuvers."""

from ..tabular_q import TabularQ
from .minfuel import INTERVAL, WEEK_G


class Timing:
    def __init__(self, cfg):
        self.policy = TabularQ(cfg.timing_seed or 0, 2)
        self.enabled = cfg.timing_seed is not None
        self.score = self.start = 0.0
        self.pending = None
        self.previous = None
        self.starts = 0
        self.cooldown = 0
        self.dt = cfg.step_s

    def sample(self, states, error, shots, tol, terminal):
        fuel = sum(s["propellant_kg"] for s in states.values())
        grams = 0 if self.previous is None else 1000 * (self.previous - fuel)
        count = shots - self.starts
        # A full in-band dispatch earns one point regardless of rotation or phase.
        shape = (
            0
            if self.previous is None
            else self.dt
            / INTERVAL
            * (1 if error <= tol else -10 - 20 * (error / tol - 1))
        )
        self.previous, self.starts = fuel, shots
        reward = shape - 2 * grams - 0.01 * count
        self.score += reward
        info = dict(reward=reward, score=self.score)
        if terminal:
            self.settle(None, info)
        return info

    def settle(self, state, info):
        if self.pending is not None:
            key, action = self.pending
            gain = self.score - self.start
            self.policy.update(key, action, gain, state, state is None)
            info["update"] = dict(
                state=key, action=action, gain=gain, q=self.policy.table[key].tolist()
            )
            self.pending = None
        self.start = self.score

    def dispatch(self, info, diag, dv, peak, tol):
        proposed = bool(dv.any())
        eligible = (
            proposed
            and self.cooldown == 0
            and peak < 0.99 * tol
            and diag.get("coast_ok", False)
            and not diag.get("guard_override", False)
            and diag["guard_mode"] == "hold"
            and not diag["released"]
        )
        info.update(version=2, cooldown=self.cooldown)
        self.cooldown = max(0, self.cooldown - 1)
        state = None
        if eligible and self.enabled:
            state = f"{int(diag['coast_pct'] >= 80 * tol)}:{int(peak >= 0.95 * tol)}:{int(max(diag['weekly_used_g']) >= WEEK_G * 0.7)}"
        self.settle(state, info)
        info.update(proposed=proposed, eligible=eligible, state=state)
        if state is not None:
            choice = self.policy.choose(state, 1, training=True)
            self.pending = (state, choice)
            if not choice:
                # Keep the next orbit available for the protected recovery plan.
                self.cooldown = 12
                dv.fill(0.0)
                diag["after_pct"] = diag["coast_pct"]
        info["burn"] = bool(dv.any())
