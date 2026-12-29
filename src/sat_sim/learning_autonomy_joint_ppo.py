"""On-policy RL-F training in the native orbit environment, never on evaluation data."""

import os
from pathlib import Path

import gymnasium as gym
import numpy as np
import torch
from stable_baselines3 import PPO

if __package__:
    from . import learning_autonomy as task
    from . import learning_autonomy_guidance as g
    from . import learning_autonomy_joint as joint
    from . import learning_autonomy_hierarchy as h
else:
    import learning_autonomy as task
    import learning_autonomy_guidance as g
    import learning_autonomy_joint as joint
    import learning_autonomy_hierarchy as h


def costs(frames, last):
    """Charge actual wheel work and lost pointing time once per 1 s sample."""
    return dict(
        slew_s=sum(
            f["error_deg"] > g.AIM_LIMIT or f["rate_dps"] > g.RATE_LIMIT for f in frames
        ),
        attitude_wh=sum(sum(f["wheel_w"]) for f in frames) / 3600,
        low_margin=max(0.0, 0.65 - min(f["soc"] for f in frames)),
        final_deficit=max(0.0, 0.75 - frames[-1]["soc"]) if last else 0.0,
    )


class PairedFlight(gym.Env):
    """A control variate removes reward from common orbit pulses and deliveries.

    A frozen reference makes one full flight per training seed. Only the
    corresponding scalar reward and costs enter the training objective.
    The predictor and critic never receive a reference frame.
    """

    def __init__(self, native, seed, deltas, policy, experts, reference, save):
        self.native = native
        self.seed_base = seed
        self.deltas = deltas
        self.policy = policy
        self.experts = experts
        self.reference = reference
        self.save = save
        self.history = []
        self.observation_space = gym.spaces.Box(
            -np.inf, np.inf, shape=(len(joint.FEATURES),), dtype=np.float32
        )
        self.action_space = gym.spaces.MultiDiscrete(list(map(len, joint.OPTIONS)))

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        i = len(self.history)
        # VecEnv resets immediately after the last transition, too.
        if i == len(self.deltas):
            return np.zeros(self.observation_space.shape, np.float32), {}
        self.key = self.seed_base + i + 1
        env = self.native
        env.contract["target_axis_m"] = (
            env.contract["initial_axis_m"] + 1000 * self.deltas[i]
        )
        self.base, trace = self.reference(self.key)
        self.save(trace)
        self.baseline = []
        for rec in trace["actions"]:
            start = rec["seconds"] + 1
            frames = trace["frames"][start : start + g.PERIOD]
            self.baseline.append(
                (rec["reward"], costs(frames, frames[-1]["seconds"] == g.DURATION))
            )
        env.pilot = joint.JointCoordinator(self.policy["ppo"], self.experts)
        self.x, _ = env.reset(options={"case_seed": self.key, "record": True})
        self.total = 0.0
        return env.pilot.preview(self.x), {}

    def step(self, heads):
        env = self.native
        command = env.pilot.project(self.x, heads)
        reward0, base_cost = self.baseline[env.step_id]
        x, reward, done, truncated, info = env.step(command)
        cost = costs(env.frames[-g.PERIOD :], done)
        terms = {k: w * (base_cost[k] - cost[k]) for k, w in joint.COSTS.items()}
        terms["mission"] = reward - reward0
        shaped = sum(terms.values())
        self.total += shaped
        env.actions[-1].update(
            observation=self.x.tolist(),
            choice=command,
            commands=task.decision("F", command),
            joint_terms=terms,
            joint_return=self.total,
        )
        self.x = x
        if not done:
            return env.pilot.preview(x), shaped, False, truncated, info
        stats = env.metrics()
        stats["attitude_wh"] = sum(sum(f["wheel_w"]) for f in env.frames[1:]) / 3600
        self.history.append(
            dict(
                seed=self.key,
                delta_km=(env.target - env.contract["initial_axis_m"]) / 1000,
                objective=self.total,
                hierarchy=self.base,
                joint=stats,
            )
        )
        self.save(
            dict(
                seed=self.key,
                strategy="joint",
                stage="F",
                frames=env.frames,
                actions=env.actions,
            )
        )
        if path := os.getenv("SAT_SIM_PPO_PROGRESS"):
            Path(path).write_text(str(len(self.history)), encoding="ascii")
        return (
            np.zeros(self.observation_space.shape, np.float32),
            shaped,
            True,
            truncated,
            info,
        )


def train(env, request, policy, experts, reference, save):
    seed, episodes = request["training_seed"], request["episodes"]
    torch.set_num_threads(1)
    horizon = env.n_steps
    args = dict(
        n_steps=horizon * 2,
        batch_size=90,
        n_epochs=8,
        gamma=0.986,
        gae_lambda=0.94,
        learning_rate=0.0015,
        target_kl=0.025,
        ent_coef=0.002,
        policy_kwargs=dict(net_arch=[48, 48]),
    )
    nominal = (env.contract["target_axis_m"] - env.contract["initial_axis_m"]) / 1000
    deltas = g.orbit_deltas(seed, nominal, episodes)
    flight = PairedFlight(env, seed, deltas, policy, experts, reference, save)
    model = PPO("MlpPolicy", flight, seed=seed, device="cpu", **args)
    layers = [
        m
        for m in model.policy.mlp_extractor.policy_net
        if isinstance(m, torch.nn.Linear)
    ]
    layers.append(model.policy.action_net)
    params = [p for layer in layers for p in layer.parameters()]
    before = [p.detach().clone() for p in params]
    original = env.contract
    try:
        env.contract = dict(original)
        model.learn(total_timesteps=horizon * episodes)
    finally:
        env.contract = original
        env.target = original["target_axis_m"]
        env.pilot = None
    distance = (
        sum(
            float((p.detach() - q).square().sum())
            for p, q in zip(params, before, strict=True)
        )
        ** 0.5
    )
    task.require(
        distance > 0
        and len(flight.history) == episodes
        and model.num_timesteps == horizon * episodes
        and np.allclose(
            [x["delta_km"] for x in flight.history], deltas, rtol=0, atol=1e-10
        ),
        "Incomplete joint training",
    )
    policy = dict(
        version=joint.VERSION,
        schema=joint.SCHEMA,
        layers=[
            dict(weight=m.weight.detach().tolist(), bias=m.bias.detach().tolist())
            for m in layers
        ],
    )
    return dict(
        **request,
        source=None,
        algorithm="PPO",
        args=args,
        costs=joint.COSTS,
        steps=model.num_timesteps,
        actor_change=distance,
        actor=policy,
        sha256=h.fingerprint(policy),
        history=flight.history,
    )
