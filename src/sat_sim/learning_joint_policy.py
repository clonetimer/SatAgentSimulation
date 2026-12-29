"""Centralized joint-action PPO over feasible pairs of native commands."""

import numpy as np
import torch

if __package__:
    from .learning_team import joint_choices
    from .learning_delivery import shared_choices
    from .learning_adaptive import (
        FEEDBACK_PRIOR,
        service_features,
        state_features,
        time_advantages,
    )
else:
    from learning_team import joint_choices
    from learning_delivery import shared_choices
    from learning_adaptive import (
        FEEDBACK_PRIOR,
        service_features,
        state_features,
        time_advantages,
    )


# The linear policy starts with a preference for high value, energy margin and
# completing an ongoing slew. Every coefficient is optimized on team returns.
PRIOR = dict(
    value=2.2,
    urgency=1.35,
    capture=1.4,
    continue_slew=4.2,
    alignment=0.6,
    margin=1.8,
    transmit=2.0,
    drain=0.9,
    charge=0.7,
    local_advice=0.6,
    local_probability=0.35,
    concurrent=0.45,
    balance=0.4,
)

# Initial preferences for scarce service. These are trainable logits, never
# additional rewards. Preserve the original feature layout for legacy policies.
SERVICE_PRIOR = dict(priority=2.5, finish=1.6, deadline=0.9)


def candidates(view, forecast, probabilities, advice, indices, shared=None):
    f = view.run.frames[-1]
    budget = {c["index"]: c for c in forecast["candidates"]}
    options = {}
    for i in indices:
        features = dict.fromkeys(PRIOR, 0.0)
        features.update(
            local_advice=float(i == advice), local_probability=float(probabilities[i])
        )
        if i == 0:
            features["charge"] = max(0.0, (0.5 - f["soc"]) / 0.15)
        elif i == 1:
            features.update(transmit=1, drain=min(f["storage_mbit"] / 640, 1))
        else:
            item, cost = f["opportunities"][i - 2], budget[i]
            target = item["id"]
            features.update(
                value=item["value"] / 6.0,
                urgency=1 - min(item["closes_in_s"] / 360, 1),
                capture=1,
                continue_slew=float(f["target"] == target),
                alignment=1 - item["angle_rad"] / np.pi,
                margin=min(
                    1.0,
                    (forecast["available_wh"] - cost["reserve_wh"] - cost["observe_wh"])
                    / 4,
                ),
            )
        if shared is not None:
            features.update(dict.fromkeys(SERVICE_PRIOR, 0.0))
            if i >= 2 and shared["limited"]:
                features.update(
                    priority=(item["value"] - 3) / 3,
                    finish=float(item["value"] == 6 and item["id"] == f["target"]),
                    deadline=min(1, cost["duration_s"] / max(1, item["closes_in_s"])),
                )
            if "outlook" in shared:
                features.update(service_features(f, forecast, shared, i, budget.get(i)))
        options[i] = np.array(list(features.values()), dtype=np.float32)
    return options


def pair_features(fleet, pairs, trace, proposals, service):
    """Recreate joint scores from the original pre-action trace, even offline."""
    names = list(fleet.locals)
    feedback = service is not None and "outlook" in service
    local, features = {}, []
    for k, name in enumerate(names):
        local[name] = candidates(
            fleet.locals[name],
            trace[name]["forecast"],
            proposals[k],
            trace[name]["advice"],
            {p[k] for p in pairs},
            service,
        )
    states = [fleet.locals[n].run.frames[-1] for n in names]
    if feedback:
        spare = (
            service["remaining_mbit"]
            - service["queued_mbit"]
            - service["high_reserve_mbit"]
        ) / service["image_mbit"]
    for pair in pairs:
        vector = local[names[0]][pair[0]] + local[names[1]][pair[1]]
        for n, i in zip(names[2:], pair[2:], strict=True):
            vector += local[n][i]
        # For two satellites these are exactly the original P5.1 features.
        vector[len(PRIOR) - 2] = max(0, sum(i > 0 for i in pair) - 1)
        loads = [
            len(f["captured"]) + int(i > 1) for f, i in zip(states, pair, strict=True)
        ]
        vector[len(PRIOR) - 1] = -(max(loads) - min(loads)) / len(fleet.case["targets"])
        if feedback:
            lower = sum(
                k >= 2 and f["opportunities"][k - 2]["value"] < 6
                for f, k in zip(states, pair, strict=True)
            )
            vector[-1] = max(0, lower - max(0, spare))
        features.append(vector)
    return features


def local_proposals(actor, states, masks):
    """Score every opportunity with the frozen P4 head, without dropping later jobs."""
    width = actor.action_space.n - 2
    count = masks.shape[1] - 2
    if count == width:
        return actor.get_distribution(
            actor.obs_to_tensor(states)[0], action_masks=masks
        ).distribution.probs.numpy()

    # The trained input is [spacecraft state, 7 values per target]. Page in
    # closing-time order. Each page has its own log normalizer, so compare
    # each target to that page's always-valid charge action. Count charge
    # and downlink only once, taking their advice from the earliest page.
    shared = states.shape[1] - 7 * count
    pages, valid = [], []
    for offset in range(0, count, width):
        n = min(width, count - offset)
        page = np.zeros((len(states), shared + 7 * width), dtype=states.dtype)
        page[:, :shared] = states[:, :shared]
        page[:, shared : shared + 7 * n] = states[
            :, shared + 7 * offset : shared + 7 * (offset + n)
        ]
        pages.append(page)
        mask = np.zeros((len(states), width + 2), dtype=bool)
        mask[:, :2] = masks[:, :2]
        mask[:, 2 : 2 + n] = masks[:, 2 + offset : 2 + offset + n]
        valid.append(mask)
    dist = actor.get_distribution(
        actor.obs_to_tensor(np.concatenate(pages))[0],
        action_masks=np.concatenate(valid),
    ).distribution
    logits = dist.logits.reshape(len(pages), len(states), width + 2)
    relative = logits - logits[:, :, :1]
    jobs = relative[:, :, 2:].transpose(0, 1).reshape(len(states), -1)[:, :count]
    scores = torch.cat([relative[0, :, :2], jobs], dim=1)
    return (
        scores.masked_fill(~torch.from_numpy(masks), -torch.inf).softmax(dim=1).numpy()
    )


class JointPolicy:
    """P4 actors provide local features. Only the joint scoring head is trained."""

    def __init__(self, actor, seed, frozen, *, shared=False, feedback=False):
        self.actor = actor
        self.actor.set_training_mode(False)
        self.rng = np.random.default_rng(seed)
        self.feedback = feedback
        self.shared = shared or feedback
        self.features = PRIOR | SERVICE_PRIOR if self.shared else PRIOR
        if feedback:
            self.features = self.features | FEEDBACK_PRIOR
        weights = frozen if frozen is not None else self.features
        if set(weights) != set(self.features):
            raise ValueError("P5 feature mismatch")
        self.weights = torch.nn.Parameter(
            torch.tensor([weights[k] for k in self.features], dtype=torch.float32)
        )
        self.optimizer = torch.optim.Adam([self.weights], lr=0.025)
        self.batch = []

    def snapshot(self):
        return dict(zip(self.features, self.weights.detach().tolist(), strict=True))

    @torch.no_grad()
    def choose(self, fleet, training):
        names = list(fleet.locals)
        masks = {name: v.action_masks() for name, v in fleet.locals.items()}
        x = np.stack([fleet.states[n] for n in names])
        proposals = local_proposals(self.actor, x, np.stack(list(masks.values())))
        pairs, trace, must = joint_choices(
            fleet, masks, dict(zip(names, proposals)), shared=self.shared
        )
        service = None
        if self.shared:
            pairs, must, service = shared_choices(
                fleet,
                pairs,
                trace,
                must,
                tracker=fleet.tracker if self.feedback else None,
            )
        features = pair_features(fleet, pairs, trace, proposals, service)
        if self.feedback:
            states = [fleet.locals[n].run.frames[-1] for n in names]
            state = state_features(states, service, fleet.steps * 60)
        matrix = torch.from_numpy(np.stack(features))
        if self.feedback and training:
            # Sample a less peaked policy during training. The scaled features
            # are retained for the exact same likelihood in every PPO update.
            matrix = matrix / 1.4
        logits = matrix @ self.weights
        logp = logits.log_softmax(0)
        probabilities = logp.exp().double().numpy()
        index = int(
            self.rng.choice(len(pairs), p=probabilities / probabilities.sum())
            if training
            else logits.argmax()
        )
        selected = dict(zip(names, pairs[index], strict=True))
        if self.feedback:
            service["borrowed_images"] = float(features[index][-1])
            service["choice_count"] = sum(1 for v in features if v[-1] > 0)
        for n in names:
            trace[n]["index"] = selected[n]
            if service and selected[n] == 1:
                trace[n]["partition"] = service["next_partition"][n]
                service["sender"] = n
                service["target"] = trace[n]["partition"]
        return (
            selected,
            trace,
            dict(
                pair=list(pairs[index]),
                alternatives=len(pairs),
                probability=float(probabilities[index]),
                protected_link=must,
                **(dict(service=service) if service else {}),
            ),
            (matrix, index, logp[index], state)
            if self.feedback
            else (matrix, index, logp[index]),
        )

    def train_episode(self, trajectory, last):
        if self.feedback:
            self.batch.append(trajectory)
            if last:
                examples = list(time_advantages(self.batch))
                if examples:
                    matrices, indices, old, advantages = zip(*examples)
                    values = torch.tensor(advantages, dtype=torch.float32)
                    self.optimize(matrices, indices, old, values - values.mean())
                self.batch.clear()
            return
        # Monte Carlo return until mission end. Subtract a time-conditioned
        # baseline across rollouts. Only decisions with alternatives contribute.
        future = 0.0
        for (matrix, index, old), reward, duration, fraction in reversed(trajectory):
            future = reward + 0.99 ** (duration / 60) * future
            if len(matrix) > 1:
                self.batch.append((matrix, index, old, future, int(5 * fraction)))
        if not last or not self.batch:
            return
        matrices, indices, old, returns, phases = zip(*self.batch)
        advantages = torch.tensor(returns, dtype=torch.float32)
        for phase in set(phases):
            mask = torch.tensor([p == phase for p in phases])
            advantages[mask] -= advantages[mask].mean()
        self.optimize(matrices, indices, old, advantages)
        self.batch.clear()

    def optimize(self, matrices, indices, old, advantages):
        advantages /= advantages.std(unbiased=False).clamp(min=1e-6)
        old = torch.stack(old)
        for _ in range(4):
            logp = torch.stack(
                [
                    (m @ self.weights).log_softmax(0)[i]
                    for m, i in zip(matrices, indices)
                ]
            )
            ratio = (logp - old).exp()
            loss = -torch.minimum(
                ratio * advantages, ratio.clamp(0.8, 1.2) * advantages
            ).mean()
            self.optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_([self.weights], 0.5)
            self.optimizer.step()
