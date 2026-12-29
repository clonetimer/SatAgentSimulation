"""Expert initialisation and on-policy updates. Imported only in a training worker."""

import os
from pathlib import Path
import numpy as np
import torch
from torch.nn import functional as F
from stable_baselines3 import PPO

if __package__:
    from . import learning_autonomy as task
else:
    import learning_autonomy as task


def attitude_examples(rng, stage, n):
    """Teaching samples cover the handover region, not archived test flights."""
    u = rng.uniform
    theta = np.exp(u(np.log(0.02), np.log(180), n))
    theta[: n // 2] = u(1.0, 38.0, n // 2)
    enabled = rng.random(n) < 0.5
    omega = u(0.0, 3.1, n)
    align = u(-0.1, 1.0, n)
    align[rng.random(n) < 0.55] = 1.0
    if stage in ("B", "C"):
        # Terminal and braking samples would be rare under a uniform rate prior.
        q = n // 4
        theta[:q] = np.exp(u(np.log(0.002), np.log(0.5), q))
        omega[:q] = np.exp(u(np.log(0.001), np.log(0.12), q))
        align[:q] = u(-1, 1, q)
        omega[q : 2 * q] = np.exp(u(np.log(0.015), np.log(3), q))
        align[q : 2 * q] = u(0.5, 1, q)
        closing = omega * align
        theta[q : 2 * q] = closing[q : 2 * q] * u(1, 14, q)
    else:
        closing = omega * align
    limit = u(0.0, 1.0, n)
    load = rng.beta(0.7, 2.5, n) * 1.9
    load[rng.random(n) < 0.4] = 0.012
    charge = u(-0.8, 1.0, n)
    sunlight = u(0, 1.2, n)
    failed = (rng.random(n) < 0.35) if stage == "D" else np.zeros(n, dtype=bool)
    gimbal = u(0.05, 1.25, n)
    hold = u(0.0, 1.0, n)
    hold[rng.random(n) < 0.8] = 0.0
    x = np.column_stack(
        (
            4 * (np.log1p(theta / 0.1) / 7 - 0.65),
            enabled * 2.0 - 1,
            np.deg2rad(omega) / 0.06,
            np.deg2rad(closing) / 0.06,
            limit,
            gimbal,
            u(0.0, 1.0, n),
            hold,
            load,
            charge,
            sunlight,
            align,
            failed,
            failed * rng.integers(1, 4, n) / 3.0,
            failed * u(-1.0, 1.0, n),
        )
    )
    # A high recent wheel load can make a hand-back worthwhile even with a
    # few degrees to go. This prior is measured separately from the PPO actor.
    release = 5 + np.clip((load - 0.3) * 3, 0.0, 4.0) * np.clip(
        closing / 0.35, 0.0, 1.0
    )
    cmg_request = np.where(enabled, theta > release, theta >= 25.0)
    labels = [(cmg_request | failed).astype(int)]
    if stage in ("B", "C"):
        phase = np.zeros(n, dtype=int)
        # Synthetic examples only. Use time-to-go before slowing down.
        # These labels do not gate inference or change the acceptance test.
        phase[(theta > 10 * closing) & (closing > 1.9)] = 1
        phase[(theta <= 3 * closing) & (closing > 0.02)] = 2
        phase[(theta < 0.16) & (omega < 0.026)] = 3
        labels.append(phase)
    if stage == "C":
        pressure = load + 0.25 - 0.4 * charge - 0.15 * sunlight
        labels.append(
            np.where(
                gimbal > 0.9,
                0,
                np.where(pressure > 0.65, 2, np.where(pressure > 0.15, 1, 0)),
            )
        )
    if stage == "D":
        labels.append(np.where(failed, 2, 0))
    return x, np.column_stack(labels)


def initialize(policy, stage, seed, params, onboard=False):
    gen = torch.Generator().manual_seed(seed + 1)
    rng = np.random.default_rng([seed, 0xA0F])
    n = 8192
    if stage in task.ATTITUDE:
        x, y = attitude_examples(rng, stage, n)
    else:
        if __package__:
            from .learning_autonomy_guidance import orbit_examples
        else:
            from learning_autonomy_guidance import orbit_examples
        x, y = orbit_examples(rng, stage, n)
        if onboard:
            x = task.mission_features(x)
    x = torch.as_tensor(x, dtype=torch.float32)
    y = torch.as_tensor(y, dtype=torch.long)
    optimizer = torch.optim.Adam(params, lr=0.009)
    for _ in range(300):
        idx = torch.randint(n, (384,), generator=gen)
        logits = policy.get_distribution(x[idx]).distribution
        loss = sum(
            F.cross_entropy(part.logits, y[idx, j], label_smoothing=0.008)
            for j, part in enumerate(logits)
        )
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
    with torch.no_grad():
        agreement = (policy.get_distribution(x).mode() == y).float().mean(dim=0)
    return dict(samples=n, agreement=agreement.tolist())


def train(env, seed, episodes):
    torch.set_num_threads(1)
    rollout = 2 if episodes == 4 else (4 if episodes == 12 else 6)
    assert episodes % rollout == 0
    args = dict(
        n_steps=env.n_steps * rollout,
        batch_size=env.n_steps,
        n_epochs=7,
        gamma=0.99,
        gae_lambda=0.96,
        learning_rate=0.001,
        policy_kwargs=dict(net_arch=[48, 48]),
    )
    stage = env.mode
    diverse = stage in task.ORBIT and env.curriculum == task.ORBIT_CURRICULUM
    if diverse:
        if __package__:
            from .learning_autonomy_guidance import orbit_deltas
        else:
            from learning_autonomy_guidance import orbit_deltas
        env.training_deltas = orbit_deltas(
            seed, (env.target - env.contract["initial_axis_m"]) / 1000, episodes
        )
        # Limit destructive updates on rare long coasts and injection states.
        # Only learning is constrained. The actor still chooses every command.
        args.update(learning_rate=0.00025, target_kl=0.012)
    onboard = stage == "F" and diverse
    if onboard:
        import gymnasium as gym

        class MissionInput(gym.ObservationWrapper):
            def __init__(self, base):
                super().__init__(base)
                self.observation_space = gym.spaces.Box(
                    -np.inf,
                    np.inf,
                    shape=(base.observation_space.shape[0] + 3,),
                    dtype=np.float32,
                )

            def observation(self, obs):
                return task.mission_features(obs)

        train_env = MissionInput(env)
    else:
        train_env = env
    model = PPO("MlpPolicy", train_env, seed=seed, device="cpu", **args)
    layers = [
        layer
        for layer in model.policy.mlp_extractor.policy_net
        if isinstance(layer, torch.nn.Linear)
    ]
    layers.append(model.policy.action_net)
    params = [p for layer in layers for p in layer.parameters()]

    def snapshot():
        return dict(
            format=task.FORMAT,
            stage=stage,
            schema=task.schema(stage),
            **({"feature_map": task.MISSION_MAP} if onboard else {}),
            layers=[
                dict(
                    weight=layer.weight.detach().tolist(),
                    bias=layer.bias.detach().tolist(),
                )
                for layer in layers
            ],
        )

    warm = initialize(model.policy, stage, seed, params, onboard)
    before = snapshot()
    tensors = [p.detach().clone() for p in params]
    from stable_baselines3.common.callbacks import BaseCallback

    class Monitor(BaseCallback):
        def _on_step(self):
            completed = len(env.training)
            if self.locals["dones"][0] and (path := os.getenv("SAT_SIM_PPO_PROGRESS")):
                Path(path).write_text(str(completed), encoding="ascii")
            return True

    model.learn(total_timesteps=episodes * env.n_steps, callback=Monitor())
    distance = (
        sum(
            float((p.detach() - b).square().sum())
            for p, b in zip(params, tensors, strict=True)
        )
        ** 0.5
    )
    task.require(
        len(env.training) == episodes
        and model.num_timesteps == episodes * env.n_steps
        and distance > 0,
        "PPO did not complete the requested training",
    )
    if diverse:
        task.require(
            np.allclose(env.completed_deltas, env.training_deltas, rtol=0, atol=1e-10),
            "Training altitude schedule did not reach the dynamics",
        )
    return dict(
        **({"training_deltas_km": env.completed_deltas} if diverse else {}),
        prior=before,
        ppo=snapshot(),
        algorithm="PPO",
        warm=warm,
        settings=args,
        seed=seed,
        steps=model.num_timesteps,
        actor_change=distance,
    )
