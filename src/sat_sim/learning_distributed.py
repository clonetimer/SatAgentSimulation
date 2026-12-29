"""Parameter-sharing, local PPO actors with a training-only fleet value baseline.

One native spacecraft is one agent. Its action function has no Fleet handle.
A fixed-length status broadcast is followed by one intent per agent in the
replicated reservation order. The BSK-RL step itself remains simultaneous.
"""

import math
from types import SimpleNamespace

import numpy as np
import torch

if __package__:
    from .learning_adaptive import state_features, time_advantages
    from .learning_feedback import ServiceTracker
    from .learning_joint_policy import PRIOR, JointPolicy, candidates, local_proposals
    from .learning_priority import (
        PriorityRound,
        announce,
        constrained,
        partition,
        priority_scores,
        tracked,
    )
    from .learning_protocol import (
        PAYLOAD,
        Report,
        Round,
        Schedule,
        intent,
        report,
        target_id,
    )
else:
    from learning_adaptive import state_features, time_advantages
    from learning_feedback import ServiceTracker
    from learning_joint_policy import PRIOR, JointPolicy, candidates, local_proposals
    from learning_priority import (
        PriorityRound,
        announce,
        constrained,
        partition,
        priority_scores,
        tracked,
    )
    from learning_protocol import (
        PAYLOAD,
        Report,
        Round,
        Schedule,
        intent,
        report,
        target_id,
    )


def local_matrix(
    name, frame, trace, plans, values, tick, messages, intents, *, round_type=Round
):
    """Reproducible from one local frame, pre-flight data and bounded packets."""
    exchange = round_type(frame["seconds"], tick, plans, values, messages)
    indices, excluded, service = exchange.allowed(
        name, intents, trace["forecast"], trace["valid"][1]
    )
    service["outlook"] = trace["local_outlook"]
    view = SimpleNamespace(run=SimpleNamespace(frames=[frame]))
    features = candidates(
        view,
        trace["forecast"],
        trace["probabilities"],
        trace["advice"],
        indices,
        service,
    )
    spare = (
        service["remaining_mbit"]
        - service["queued_mbit"]
        - service["high_reserve_mbit"]
    ) / service["image_mbit"]
    acquired = [r.captured.bit_count() for r in exchange.reports.values()]
    own = len(frame["captured"])
    for action, vector in features.items():
        # Other agents' full observations and probability distributions are
        # not needed for load balancing or for continuing an observation.
        vector[len(PRIOR) - 2] = float(action != 0 and len(intents) > 0)
        vector[len(PRIOR) - 1] = -abs(
            own + int(action >= 2) - sum(acquired) / len(acquired)
        ) / len(values)
        if action >= 2 and frame["opportunities"][action - 2]["value"] < 6:
            vector[-1] = max(0, 1 - max(0, spare))
    return indices, np.stack(list(features.values())), excluded


class Agent:
    """Local sensor history, local contact estimates and an independent RNG."""

    def __init__(self, name, plans, values, budget, rng, *, delivery=False):
        self.delivery = delivery
        self.name, self.plans, self.values = name, plans, values
        self.budget = budget
        self.tracker = ServiceTracker({name: budget})
        self.rng = rng

    def announce(self, view, state, actor):
        frame = view.run.frames[-1]
        mask = view.action_masks()
        probabilities = local_proposals(actor, state[None, :], mask[None, :])[0]
        proposal = int(probabilities.argmax())
        advice, forecast = self.budget.decide(
            view.run.frames, view.targets, mask, proposal
        )
        head = (
            partition(frame, self.budget, self.values, forecast["pass_s"])
            if self.delivery
            else None
        )
        packet = report(frame, forecast, self.budget, mask[1], self.values, head=head)
        trace = dict(
            valid=mask.tolist(),
            forecast=forecast,
            proposal=proposal,
            advice=advice,
            probabilities=probabilities.tolist(),
            local_outlook=self.tracker.before({self.name: frame}),
            status_hex=packet.hex(),
        )
        if self.delivery:
            trace["tracked_s"] = tracked(view.run.frames)
            packet = announce(packet, frame, trace, self.plans[self.name])
            trace["status_hex"] = packet.hex()
        return packet, trace

    def decide(self, frame, trace, tick, messages, earlier, weights, training):
        indices, raw, excluded = local_matrix(
            self.name,
            frame,
            trace,
            self.plans,
            self.values,
            tick,
            messages,
            earlier,
            round_type=PriorityRound if self.delivery else Round,
        )
        matrix = torch.from_numpy(raw)
        if training:
            matrix = matrix / 1.4
        logits = matrix @ weights
        if self.delivery:
            exchange = PriorityRound(
                frame["seconds"], tick, self.plans, self.values, messages
            )
            logits = logits.new_tensor(
                priority_scores(
                    self.name, frame, trace, exchange, earlier, indices, logits.tolist()
                )
            )
        logp = logits.log_softmax(0)
        p = logp.exp().double().numpy()
        pos = (
            int(self.rng.choice(len(indices), p=p / p.sum()))
            if training
            else int(logits.argmax())
        )
        action = indices[pos]
        packet = intent(action, trace["forecast"])
        trace.update(
            index=action,
            options=indices,
            excluded=excluded,
            slot=len(earlier),
            intent_hex=packet.hex(),
            probability=float(p[pos]),
            borrowed=float(raw[pos, -1]),
            offers=int((raw[:, -1] > 0).sum()),
        )
        if action == 1:
            # Transmit only the owner's advertised partition.
            trace["partition"] = target_id(Report.decode(messages[self.name]).head)
        return packet, (matrix, pos, logp[pos])


class DistributedPolicy(JointPolicy):
    """Centralized training, decentralized execution with shared actor weights."""

    distributed = True

    def __init__(self, actor, seed, frozen=None, *, delivery=False):
        super().__init__(actor, seed, frozen, feedback=True)
        self.delivery = delivery
        self.streams = [
            np.random.default_rng(s) for s in np.random.SeedSequence(seed).spawn(4)
        ]

    def reset(self, budgets, jobs):
        self.tick = 0
        self.plans = {n: Schedule.upload(b) for n, b in budgets.items()}
        self.values = {t["id"]: t["value"] for t in jobs}
        self.active = self.delivery and constrained(self.plans, self.values)
        self.agents = {
            n: Agent(
                n,
                self.plans,
                self.values,
                budgets[n],
                self.streams[k],
                delivery=self.active,
            )
            for k, n in enumerate(sorted(budgets))
        }

    def record(self, start, local):
        for name, agent in self.agents.items():
            agent.tracker.after(start, {name: local[name]})

    @torch.no_grad()
    def choose(self, fleet, training):
        if self.delivery and training:
            raise ValueError(
                "Delivery supervision is for frozen policy evaluation only"
            )
        messages, trace = {}, {}
        for n, agent in self.agents.items():
            messages[n], trace[n] = agent.announce(
                fleet.locals[n], fleet.states[n], self.actor
            )
        now = trace["A"]["forecast"]["at_s"]
        # The host only sequences the public slots. Each agent checks the
        # order locally. No joint distribution or tuple of candidates is built.
        round_ = (PriorityRound if self.active else Round)(
            now, self.tick, self.plans, self.values, messages
        )
        intents, samples = {}, {}
        for n in round_.order:
            packet, sample = self.agents[n].decide(
                fleet.locals[n].run.frames[-1],
                trace[n],
                self.tick,
                messages,
                intents.copy(),
                self.weights,
                training,
            )
            intents[n], samples[n] = packet, sample
        self.tick += 1
        choices = {n: d["index"] for n, d in trace.items()}
        # Aggregate instrumentation and the training baseline are strictly
        # downstream of execution. They cannot change an agent's command.
        local = {n: v.run.frames[-1] for n, v in fleet.locals.items()}
        service = dict(
            at_s=now,
            remaining_mbit=round_.remaining,
            queued_mbit=round_.queued,
            image_mbit=round_.image,
            after_pass_mbit=round_.future,
            high_reserve_mbit=round_.reserve,
            demand_mbit=round_.demand,
            limited=round_.limited,
            outlook=fleet.tracker.before(local),
            borrowed_images=sum(d["borrowed"] for d in trace.values()),
            choice_count=sum(d["offers"] for d in trace.values()),
            next_partition={n: target_id(r.head) for n, r in round_.reports.items()},
        )
        for n, i in choices.items():
            if i == 1:
                service.update(sender=n, target=trace[n]["partition"])
        decision = dict(
            pair=list(choices.values()),
            protected_link=round_.must,
            service=service,
            order=round_.order,
            radio=round_.radio,
            payload_bytes=PAYLOAD * len(messages),
            # Count non-forced local decisions separately from joint alternatives.
            free_agents=sum(len(d["options"]) > 1 for d in trace.values()),
            probability=math.prod(d["probability"] for d in trace.values()),
        )
        transition = None
        if training:
            state = state_features(list(local.values()), service, fleet.steps * 60)
            matrices, positions, logp = zip(*samples.values(), strict=True)
            transition = matrices, positions, logp, state
        return choices, trace, decision, transition

    def train_episode(self, trajectory, last):
        self.batch.append(trajectory)
        if not last:
            return
        examples = [
            (m, i, old, advantage)
            for matrices, positions, oldp, advantage in time_advantages(self.batch)
            for m, i, old in zip(matrices, positions, oldp, strict=True)
            if len(m) > 1
        ]
        if examples:
            matrices, positions, oldp, advantages = zip(*examples, strict=True)
            values = torch.tensor(advantages, dtype=torch.float32)
            self.optimize(matrices, positions, oldp, values - values.mean())
        self.batch.clear()
