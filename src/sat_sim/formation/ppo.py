"""Small CPU PPO actor/critic for the V4 RTN feedback residual."""

import numpy as np

VERSION = "ppo-rtn-v1"
STD = 0.32


def features(obs):
    e = np.array(obs["error_rtn_m"])
    v = np.array(obs["rate_rtn_m_s"])
    return np.r_[
        1.0,
        np.tanh(e / 0.1),
        np.tanh(v / 0.005),
        np.tanh(np.linalg.norm(e)),
        np.tanh(e @ v / 0.001),
        min(1.0, obs["fuel_kg"] / 2),
        min(1.0, obs["nearest_m"] / 200),
    ]


class PPO:
    """Gaussian latent actions, fixed variance. Tanh Jacobian cancels in ratio."""

    def __init__(self, seed, saved=None):
        self.rng = np.random.default_rng(seed)
        self.actor = np.zeros((11, 3))
        self.critic = np.zeros(11)
        if saved is not None:
            for name in ("actor", "critic"):
                weights = np.asarray(saved[name], dtype=float)
                if (
                    weights.shape != getattr(self, name).shape
                    or not np.isfinite(weights).all()
                ):
                    raise ValueError("模型参数无效")
                setattr(self, name, weights)
        self.paths = {}

    def export(self):
        return dict(actor=self.actor.tolist(), critic=self.critic.tolist())

    def act(self, key, obs, training):
        x = features(obs)
        mean = x @ self.actor
        if not training:
            return 0.4 * np.tanh(mean)
        latent = self.rng.normal(mean, STD)
        self.paths.setdefault(key, []).append([x, mean, latent])
        return 0.4 * np.tanh(latent)

    def update(self):
        batch = []
        for path in self.paths.values():
            advantage = future = 0.0
            for x, mean, z, reward in reversed(path):
                value = x @ self.critic
                advantage = reward + 0.99 * future - value + 0.99 * 0.95 * advantage
                batch.append((x, mean, z, advantage, advantage + value))
                future = value
        self.paths.clear()
        x, old, z, adv, returns = map(np.array, zip(*batch))
        adv = (adv - adv.mean()) / (adv.std() + 1e-8)
        # Full-batch clipped surrogate, frozen rollout likelihoods and GAE.
        for _ in range(8):
            mu = x @ self.actor
            log_ratio = (((z - old) ** 2 - (z - mu) ** 2).sum(axis=1)) / (2 * STD**2)
            ratio = np.exp(np.clip(log_ratio, -30, 30))
            active = np.where(adv >= 0, ratio < 1.2, ratio > 0.8)
            grad = (
                x.T @ ((adv * ratio * active)[:, None] * (z - mu)) / (len(x) * STD**2)
            )
            self.actor += 0.02 * grad / max(1.0, np.linalg.norm(grad))
        self.critic = np.linalg.solve(x.T @ x + 0.1 * np.eye(x.shape[1]), x.T @ returns)


def task_reward(task, obs, previous, dt):
    """Precision follow vs economy follow. Normalize to a 5 s reference interval."""
    distance = obs["error_m"]
    speed = float(np.linalg.norm(obs["rate_rtn_m_s"]))
    fuel_g = 1000 * (previous["fuel_kg"] - obs["fuel_kg"])
    if task == "legacy":
        return dict(tracking=1 / (1 + distance), velocity=-speed, fuel=-0.1 * fuel_g)
    # Reward capture and residence, preserve a gradient during acquisition.
    tol, rate, cost = (0.03, 0.001, 0.1) if task == "precision" else (0.3, 0.01, 0.5)
    settled = distance <= tol and speed <= rate
    return dict(
        tracking=dt / 5 * (0.5 / (1 + distance / tol) + 0.5 * settled),
        velocity=-0.2 * dt / 5 * speed / (rate + speed),
        fuel=-cost * fuel_g,
    )
