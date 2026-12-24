"""Centralized online Q decisions over protected D/E pulse allocations."""

import numpy as np
from .timing import Timing
from .geometry import SafetyStop
from .minfuel import WEEK_G


def burden(g):
    return float(6 * max(g) + max(g) - min(g))


class Cooperative(Timing):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.initial = np.array([s.propellant_kg for s in cfg.satellites[1:]])
        self.used = np.zeros(3)
        self.q = {}
        self.last = None

    def sample(self, states, error, shots, tol, terminal):
        # Timing.pending is unused. RL3 settles its own masked actions.
        info = super().sample(states, error, shots, tol, terminal)
        spent = 1000 * (
            self.initial - [s["propellant_kg"] for s in list(states.values())[1:]]
        )
        extra = burden(spent) - burden(self.used)
        self.used = spent
        self.score -= extra
        info.update(reward=info["reward"] - extra, score=self.score, balance_cost=extra)
        if terminal:
            self.learn(info, 0.0)
        return info

    def learn(self, info, future):
        if self.last:
            key, action, start = self.last
            gain = self.score - start
            values = self.q[key]
            values[action] += 0.3 * (gain - 1 + 0.95 * future - values[action])
            info["update"] = dict(
                state=key, action=action, gain=gain, q=values.tolist()
            )
            self.last = None

    def coordinate(self, info, diag, dv, peak, tol, mass, rotations, isp, replan):
        def impulse(move):
            return np.abs(
                np.einsum("sji,sj->si", rotations, move[1:] * mass[:, None])
            ).sum(1)

        base = impulse(dv)
        proposed = bool(dv.any())
        free = (
            proposed
            and diag["guard_mode"] == "hold"
            and not diag["released"]
            and not diag.get("guard_override")
            and diag.get("passive_min_m", 0) >= 350
        )
        wait = bool(
            free and not self.cooldown and peak < 0.99 * tol and diag.get("coast_ok")
        )
        info.update(
            version=3,
            proposed=proposed,
            eligible=wait,
            cooldown=self.cooldown,
            nominal_ns=base.tolist(),
            action=None,
            state=None,
            accepted=False,
        )
        self.cooldown = max(0, self.cooldown - 1)
        if not free:
            self.learn(info, 0.0)
        else:
            # 0 coast, 1 protected default, 2..7 priority deputy x allocation strength.
            order = np.argsort(self.used, kind="stable")
            key = f"{int(wait)}:{order[-1]}:{int(max(self.used) > 0.5 * WEEK_G)}:{int(peak > 1.2 * tol)}"
            allowed = list(range(0 if wait else 1, 8))
            values = self.q.setdefault(key, np.zeros(8))
            self.learn(info, float(max(values[allowed])))
            rng = self.policy.rng
            best = max(values[allowed])
            preferred = 2 + 2 * int(order[0])
            action = (
                int(rng.choice(allowed))
                if rng.random() < 0.25
                else (
                    preferred
                    if values[preferred] == best
                    else next(i for i in allowed if values[i] == best)
                )
            )
            self.last = (key, action, self.score)
            info.update(state=key, action=action)
            if action == 0:
                dv.fill(0.0)
                self.cooldown = 12
                diag["after_pct"] = diag["coast_pct"]
                info["accepted"] = True
            elif action >= 2:
                deputy = (action - 2) // 2
                priority = (0.15, 0.35)[action % 2]
                trial = dict(
                    weekly_used_g=diag["weekly_used_g"],
                    weekly_limit_g=WEEK_G,
                    released=False,
                    screen_coast=True,
                    allocation_preference=[deputy, priority],
                )
                try:
                    candidate, _, _ = replan(trial)
                except SafetyStop:
                    candidate = None
                if candidate is not None:
                    cost = impulse(candidate)
                    factor = 1000 / (isp * 9.80665)

                    def price(x):
                        return burden(self.used + x * factor) + 2 * float(x @ factor)

                    info["candidate_ns"] = cost.tolist()
                    if (
                        trial["guard_mode"] == "hold"
                        and not trial.get("guard_override")
                        and not trial["released"]
                        and cost[deputy] > 0
                        and np.max(abs(candidate - dv)) > 1e-10
                        and price(cost) <= price(base) + 1e-9
                        and np.all(
                            cost * factor + diag["weekly_used_g"] <= WEEK_G + 1e-9
                        )
                    ):
                        dv[:] = candidate
                        diag.update(trial)
                        info["accepted"] = True
        info.update(burn=bool(dv.any()), assigned_ns=impulse(dv).tolist())
