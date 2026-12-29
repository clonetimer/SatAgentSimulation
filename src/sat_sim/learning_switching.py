"""V5 RL-A: discrete CMG/RW handover in the native BSK-RL attitude task."""

from math import exp, log1p

if __package__:
    from . import learning_attitude as base, learning_momentum_core as cfg
else:
    import learning_attitude as base
    import learning_momentum_core as cfg


def actor(policy):
    """Apply the categorical head, never the clipping of the continuous actor."""
    if policy["mission"].get("switching") != cfg.SWITCHING:
        raise ValueError("Incompatible actuator selector")
    cost = policy["mission"].get("handover_cost")
    dynamic = cost and cost.get("mode")
    if cost is not None and cost != (
        cfg.dynamic_contract(cost["points"], policy["mission"]["uncertainty"])
        if dynamic
        else cfg.cost_contract(cost["points"])
    ):
        raise ValueError("Incompatible handover reward")
    logits = base.frozen_actor(
        policy,
        features=cfg.SWITCH_FEATURES,
        schema=cfg.DYNAMIC_FORMAT
        if dynamic
        else cfg.COST_FORMAT
        if cost
        else cfg.SWITCH_FORMAT,
        logits=True,
    )

    def probability(state):
        rw, cmg = logits(state)
        delta = float(cmg) - float(rw)
        if delta >= 0:
            return 1 / (1 + exp(-delta))
        return exp(delta) / (1 + exp(delta))

    return probability


def _initialize(policy, actor_layers, seed):
    """Imitate hysteresis on synthetic training observations, never test flights.

    Keep a smooth transition region for subsequent on-policy exploration.
    Only the PPO actor weights survive. There is no threshold fallback in
    the deployed selector; the physical interlock lives in the allocator.
    """
    import torch
    from torch.nn.functional import binary_cross_entropy_with_logits

    generator = torch.Generator().manual_seed(seed)
    size = 4096
    x = torch.rand((size, len(cfg.SWITCH_FEATURES)), generator=generator)
    x[:, 0] = x[:, 0] * (4 * log1p(180 / cfg.ac.ANGLE_DEG) / 7) - 2.6
    x[:, 1] = 2 * (x[:, 1] > 0.5).float() - 1
    x[:, 3] = (2 * x[:, 3] - 1) * x[:, 2]
    threshold = torch.where(x[:, 1] > 0, cfg.CMG_LEAVE, cfg.CMG_ENTER)
    center = 4 * (torch.log1p(threshold / cfg.ac.ANGLE_DEG) / 7 - 0.65)
    label = torch.sigmoid((x[:, 0] - center) / 0.09)
    opt = torch.optim.Adam([p for m in actor_layers for p in m.parameters()], lr=0.009)
    for _ in range(140):
        opt.zero_grad()
        logits = policy.get_distribution(x).distribution.logits
        loss = binary_cross_entropy_with_logits(logits[:, 1] - logits[:, 0], label)
        loss.backward()
        opt.step()
    with torch.no_grad():
        agreement = (policy.get_distribution(x).mode() == (label > 0.5)).float()
    return dict(
        method="synthetic-hysteresis-v1",
        samples=size,
        agreement=float(agreement.mean()),
    )


def train(env, seed, episodes, mission):
    import torch
    from stable_baselines3 import PPO

    torch.set_num_threads(1)
    rollout = 2 if episodes == 4 else 6
    if episodes % rollout or not env.switching:
        raise ValueError("RL-A requires complete hybrid trajectory batches")
    args = dict(
        n_steps=env.n_steps * rollout,
        batch_size=env.n_steps * 2,
        n_epochs=8,
        learning_rate=0.0015,
        gamma=0.99,
        gae_lambda=0.96,
        policy_kwargs=dict(net_arch=[32, 32]),
    )
    model = PPO("MlpPolicy", env, seed=seed, device="cpu", **args)
    layers = [
        m
        for m in model.policy.mlp_extractor.policy_net
        if isinstance(m, torch.nn.Linear)
    ]
    layers.append(model.policy.action_net)
    warm = _initialize(model.policy, layers, seed)
    params = [p for m in layers for p in m.parameters()]
    before = [p.detach().clone() for p in params]
    model.learn(total_timesteps=episodes * env.n_steps)
    if len(env.training) != episodes or model.num_timesteps != episodes * env.n_steps:
        raise RuntimeError("Unexpected RL-A training duration")
    change = (
        sum(
            float((p.detach() - v).square().sum())
            for p, v in zip(params, before, strict=True)
        )
        ** 0.5
    )
    if not change > 0:
        raise RuntimeError("The PPO actor did not learn")
    if env.handover_cost and len(env.training_handovers) != episodes:
        raise RuntimeError("Incomplete switching ledger")
    policy = dict(
        format=cfg.DYNAMIC_FORMAT
        if env.dynamic_contract
        else cfg.COST_FORMAT
        if env.handover_cost
        else cfg.SWITCH_FORMAT,
        mission=mission,
        features=list(cfg.SWITCH_FEATURES),
        training_seed=seed,
        episodes=episodes,
        algorithm="PPO",
        hyperparameters=args,
        activation="tanh",
        distribution="categorical",
        warm_start=warm,
        ppo_actor_change_l2=change,
        ppo_steps=int(model.num_timesteps),
        layers=[
            dict(weights=m.weight.detach().tolist(), bias=m.bias.detach().tolist())
            for m in layers
        ],
    )
    choose = actor(policy)
    batch = torch.as_tensor(model.rollout_buffer.observations).reshape(
        -1, len(env.features)
    )
    with torch.no_grad():
        dist = model.policy.get_distribution(batch)
        prob = dist.distribution.probs[:, 1]
        restored = torch.tensor([choose(sample.numpy()) for sample in batch])
        if not torch.allclose(prob, restored, atol=2e-6, rtol=2e-6) or not torch.equal(
            dist.mode().bool(), restored > 0.5
        ):
            raise RuntimeError("Saved RL-A selector differs from PPO")
    return policy
