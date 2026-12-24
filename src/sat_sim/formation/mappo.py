"""RL4: shared local Gaussian actor and centralized training-only value function."""

from collections import deque
import numpy as np
from .geometry import LEFT, RIGHT, lengths
from .lifetime import Frozen
from .minfuel import WEEK_G

SIGMA = 0.35
BATCH = 24


def local_inputs(r, v, spent, target):
    edges = r[LEFT] - r[RIGHT]
    d = np.linalg.norm(edges, axis=1)
    rate = np.sum(edges * (v[LEFT] - v[RIGHT]), axis=1) / d
    error = (d / target - 1) / 0.05
    return np.array(
        [
            np.r_[1.0, spent[i - 1] / WEEK_G, error[mask], np.tanh(rate[mask] / 0.1)]
            for i in range(1, 4)
            for mask in [(LEFT == i) | (RIGHT == i)]
        ]
    )


def update(actor, critic, path, bootstrap):
    # Generalized advantages with elapsed time measured in 480 s slots.
    advantage = 0.0
    batch = []
    for x, state, z, old, delta, slots in reversed(path):
        value = state @ critic
        advantage = (
            delta + 0.99**slots * bootstrap - value + (0.99 * 0.95) ** slots * advantage
        )
        batch.append((x, state, z, old, advantage, value + advantage))
        bootstrap = value
    x, state, z, old, adv, returns = map(np.array, zip(*batch))
    critic[:] = np.linalg.solve(
        state.T @ state + 0.1 * np.eye(len(critic)), state.T @ returns
    )
    if len(path) > 1:
        adv = (adv - adv.mean()) / (adv.std() + 1e-8)
    adv = np.repeat(adv, 3)
    if x.ndim == 4:
        x = x.reshape(-1, 3, len(actor))
        old, z = old.reshape(-1, 3), z.reshape(-1, 3)
        for _ in range(6):
            mu = x @ actor
            ratio = np.exp(
                np.clip(
                    np.sum((z - old) ** 2 - (z - mu) ** 2, axis=1) / (2 * SIGMA**2),
                    -30,
                    30,
                )
            )
            active = np.where(adv >= 0, ratio < 1.2, ratio > 0.8)
            grad = np.einsum("nai,na,n->i", x, z - mu, active * adv * ratio) / (
                SIGMA**2 * len(x)
            )
            actor += 0.015 * grad / max(1.0, np.linalg.norm(grad))
        return
    x = x.reshape(-1, 8)
    old = old.reshape(-1)
    z = z.reshape(-1)
    for _ in range(6):
        mu = x @ actor
        ratio = np.exp(
            np.clip(((z - old) ** 2 - (z - mu) ** 2) / (2 * SIGMA**2), -30, 30)
        )
        active = np.where(adv >= 0, ratio < 1.2, ratio > 0.8)
        grad = x.T @ (active * adv * ratio * (z - mu)) / (SIGMA**2 * len(x))
        actor += 0.015 * grad / max(1.0, np.linalg.norm(grad))


class Links:
    """One timestamped range/range-rate packet per undirected edge every 5 s."""

    def __init__(self, cfg):
        self.cfg = cfg.agent_link
        self.queue = deque()
        self.rng = np.random.default_rng([cfg.timing_seed, 404])
        self.last = np.full(6, -1)
        self.dr = np.zeros((6, 3))
        self.dv = np.zeros((6, 3))
        self.d = np.zeros(6)
        self.rate = np.zeros(6)
        self.lost = 0
        self.off = False
        self.recovering = False

    def step(self, states, t, info):
        cfg = self.cfg
        off = 43200 <= t % 86400 < 43200 + cfg.outage_s
        if off != self.off:
            self.recovering = True
            self.off = off
            if off:
                self.queue.clear()
        mask = self.rng.random(6) >= cfg.loss_pct / 100
        self.lost += 0 if off else int(6 - mask.sum())
        if not off:
            r, v = (
                np.array([s[k] for s in states.values()]) for k in ("r_n_m", "v_n_m_s")
            )
            dr = r[LEFT] - r[RIGHT]
            d = np.linalg.norm(dr, axis=1)
            rate = np.sum(dr * (v[LEFT] - v[RIGHT]), axis=1) / d
            self.queue.append((t, mask, d, rate, dr, v[LEFT] - v[RIGHT]))
            if len(self.queue) > cfg.delay_steps:
                stamp, valid, d, rate, pos, vel = self.queue.popleft()
                self.dr[valid] = pos[valid]
                self.dv[valid] = vel[valid]
                self.last[valid] = stamp
                self.d[valid] = d[valid]
                self.rate[valid] = rate[valid]
                if (
                    self.recovering
                    and stamp >= t - t % 86400 + 43200 + cfg.outage_s
                    and valid.any()
                ):
                    self.recovering = False
        age = t - self.last
        self.stale = bool(
            off
            or self.recovering
            or np.any(self.last < 0)
            or age.max() > cfg.delay_steps * 5 + 30
        )
        info.update(
            link_off=off, stale=self.stale, lost=self.lost, rx_s=self.last.tolist()
        )

    def observe(self, t, target, spent):
        d = self.d + self.rate * (t - self.last)
        err = (d / target - 1) / 0.05
        return np.stack(
            [
                np.r_[1.0, spent[i - 1] / WEEK_G, err[m], np.tanh(self.rate[m] / 0.1)]
                for i in range(1, 4)
                for m in [(LEFT == i) | (RIGHT == i)]
            ]
        )


class MultiAgent(Frozen):
    def __init__(self, cfg, saved=None):
        super().__init__(cfg)
        self.training = cfg.mappo != "eval"
        self.links = Links(cfg) if cfg.agent_link else None
        self.limit = np.array([s.thrust_limit_n for s in cfg.satellites[1:]])
        self.seeds = list((saved or {}).get("training_seeds", []))
        if self.training:
            self.seeds.append(cfg.timing_seed)
        self.target = lengths(cfg.layout.kind, 1000 * cfg.layout.scale_km)
        self.actor = np.zeros(8)
        self.critic = np.zeros(25)
        self.algorithm = "mappo-v1"
        self.extra = 0.0
        if cfg.agent_link and cfg.agent_link.direct:
            self.algorithm = "mappo-axis-v1"
            self.actor = np.array([1.0, 0.45, -0.25, -0.1, -0.15])
            self.critic = np.zeros(46)
            self.last_body = np.zeros((3, 3))
            self.tx = (-1, self.last_body.copy())
        self.path = []
        self.previous_action = None
        self.updates = self.decisions = 0
        self.streams = [
            np.random.default_rng(s)
            for s in np.random.SeedSequence(cfg.timing_seed).spawn(3)
        ]
        if cfg.mappo != "train":
            if (
                not saved
                or saved.get("algorithm") != self.algorithm
                or not saved.get("updates")
            ):
                raise ValueError("缺少已训练的 MAPPO 模型")
            weights = np.asarray(saved.get("actor"), dtype=float)
            if weights.shape != self.actor.shape or not np.isfinite(weights).all():
                raise ValueError("MAPPO 策略权重无效")
            self.actor[:] = weights
            if self.training:
                value = np.asarray(saved.get("critic"), dtype=float)
                if value.shape != self.critic.shape or not np.isfinite(value).all():
                    raise ValueError("训练归档缺少有效价值函数")
                self.critic[:] = value
            else:
                self.actor.flags.writeable = False

    def export(self):
        return dict(
            algorithm=self.algorithm,
            training_seeds=self.seeds,
            actor=self.actor.tolist(),
            updates=self.updates,
            decisions=self.decisions,
            critic=self.critic.tolist() if self.training else None,
        )

    def sample(self, states, error, shots, tol, terminal):
        log = super().sample(states, error, shots, tol, terminal)
        self.states = states
        self.slot = next(iter(states.values()))["time_ns"] / 480e9
        if self.links:
            self.links.step(states, round(self.slot * 480), log)
        if terminal and self.training:
            self.settle_batch(log, None)
        if self.algorithm == "mappo-axis-v1":
            log["net_score"] = self.score - self.extra
        return log

    def settle_batch(self, log, state):
        if self.previous_action is not None:
            x, s, z, mu, start, slot = self.previous_action
            gain = self.score - self.extra - start
            self.path.append((x, s, z, mu, gain, self.slot - slot))
            log["team_return"] = gain
            self.previous_action = None
        if len(self.path) >= BATCH or (state is None and self.path):
            update(
                self.actor,
                self.critic,
                self.path,
                0.0 if state is None else state @ self.critic,
            )
            self.updates += 1
            log["mappo_update"] = dict(
                batch=len(self.path),
                actor=self.actor.tolist(),
                critic=self.critic.tolist(),
            )
            self.path.clear()

    def decide(self, info, base, wait):
        r, v = (
            np.array([s[k] for s in self.states.values()]) for k in ("r_n_m", "v_n_m_s")
        )
        x = (
            self.links.observe(round(self.slot * 480), self.target, self.used)
            if self.links
            else local_inputs(r, v, self.used, self.target)
        )
        if self.training:
            state = np.r_[1.0, x.ravel()]
            self.settle_batch(info, state)
        # Each actor sees only its incident edges and own expenditure.
        mu = np.array([row @ self.actor for row in x])
        z = np.array([rng.normal(m, SIGMA) for rng, m in zip(self.streams, mu)])
        action = np.tanh(z)
        if self.training:
            self.previous_action = (x, state, z, mu, self.score, self.slot)
        self.decisions += 1
        # Larger actions request a larger share. Coasting requires unanimous deferral and clearance.
        coast = bool(wait and np.all(action < -0.2))
        weights = np.exp(1.5 * action)
        request = base.sum() * weights / weights.sum()
        if self.links and self.links.cfg.local:
            scale = 1.0 - 0.04 * (1.0 - action)
            info["local_scale"] = scale.tolist()
            request = base * scale
        info.update(
            version=5,
            state=x.tolist(),
            action=int(not coast),
            local_action=action.tolist(),
            local_mean=mu.tolist(),
            request_ns=request.tolist(),
        )
        return coast, request, weights / weights.sum()
