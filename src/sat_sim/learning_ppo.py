"""P3 finite-horizon decision adapter. Loaded only by the isolated V5 worker."""

import multiprocessing as mp
import os
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

import numpy as np
import torch
from sb3_contrib import MaskablePPO
from sb3_contrib.common.maskable.buffers import MaskableRolloutBuffer
from stable_baselines3.common.logger import Logger

if __package__:
    from .learning_mission import collect_missions
else:
    from learning_mission import collect_missions


class PPOController:
    def __init__(self, env, seed, frozen):
        self.env = env
        torch.set_num_threads(1)
        self.model = MaskablePPO(
            "MlpPolicy",
            env,
            device="cpu",
            seed=seed,
            n_steps=env.steps,
            batch_size=env.steps,
            n_epochs=6,
            learning_rate=0.002,
            ent_coef=0.01,
            gamma=0.99,
            gae_lambda=0.95,
            policy_kwargs=dict(net_arch=[64, 64]),
        )
        if frozen is not None:
            if frozen["actions"] != env.actions or frozen["format"] != "v5-ppo-1":
                raise ValueError("PPO action catalog mismatch")
            self.model.policy.load_state_dict(
                {
                    k: torch.tensor(v, dtype=torch.float32)
                    for k, v in frozen["weights"].items()
                },
                strict=True,
            )

    def train(self, seed, episodes):
        self.env.training_seeds = list(range(seed + 1, seed + episodes + 1))
        self.model.learn(total_timesteps=self.env.steps * episodes)
        self.env.training_seeds = []
        if len(self.env.scores) != episodes:
            raise RuntimeError("Unexpected number of PPO training episodes")
        return self.env.scores

    def snapshot(self):
        return dict(
            format="v5-ppo-1",
            actions=self.env.actions,
            weights={k: t.tolist() for k, t in self.model.policy.state_dict().items()},
        )

    @torch.no_grad()
    def evaluate(self, seed, *, supervisor=None):
        x, _ = self.env.reset(seed=seed)
        planner = supervisor(self.env) if supervisor else None
        policy = self.model.policy
        policy.set_training_mode(False)
        while True:
            mask = self.env.action_masks()
            dist = policy.get_distribution(
                policy.obs_to_tensor(x)[0], action_masks=mask
            )
            selected = int(dist.mode().item())
            if planner:
                selected, forecast = planner.decide(
                    self.env.run.frames, self.env.targets, mask, selected
                )
            x, _, done, _, _ = self.env.step(selected)
            self.env.run.frames[-1]["decision"] = dict(
                index=selected,
                valid=mask.tolist(),
                probabilities=dist.distribution.probs[0].tolist(),
            )
            if planner:
                self.env.run.frames[-1]["decision"]["forecast"] = forecast
            if done:
                result = self.env.run.result()
                if planner:
                    result["pass_budget"] = asdict(planner)
                return result

    def train_extended(self, seed, episodes, expert):
        # Roll out complete missions before GAE so the storage ledger, including
        # partial passes and final penalties, is settled before assigning credit.
        self.model.set_logger(Logger(None, []))
        self.model.lr_schedule = lambda _: 0.0003
        self.model.batch_size = self.env.steps * 2
        self.model.n_epochs = 4
        scores = []
        checkpoint = None
        with simulators(self.env.steps) as pipes:
            examples = []
            for i in range(0, 30, len(pipes)):
                for j, pipe in enumerate(pipes):
                    pipe.send((seed + i + j + 1, expert))
                for pipe in pipes:
                    examples.extend(pipe.recv())
            self.imitate(examples)
            progress(0)
            for first in range(0, episodes, 10):
                batch = []
                for start in range(first, first + 10, len(pipes)):
                    batch.extend(self.rollout(pipes, seed + start + 1))
                self.learn_batch(batch)
                scores.extend(score for _, score in batch)
                progress(len(scores))
                if len(scores) == 300 and episodes > 300:
                    checkpoint = self.snapshot()
        return scores, checkpoint, len(examples)

    def train_dynamic(self, seed, episodes, expert):
        if __package__:
            from .learning_opportunities import curriculum
        else:
            from learning_opportunities import curriculum

        self.model.set_logger(Logger(None, []))
        self.model.lr_schedule = lambda _: 0.0003
        self.model.batch_size = self.env.steps * 2
        self.model.n_epochs = 4
        scores, examples = [], []
        stages = [curriculum(i, episodes) for i in range(episodes)]
        with simulators(self.env.steps, dynamic=True) as pipes:
            # Demonstrations use only training seeds, stratified over the curriculum.
            demo = np.linspace(0, episodes - 1, min(30, episodes), dtype=int)
            for start in range(0, len(demo), len(pipes)):
                indices = demo[start : start + len(pipes)]
                for pipe, i in zip(pipes, indices):
                    pipe.send((seed + int(i) + 1, expert, stages[i]))
                for pipe in pipes[: len(indices)]:
                    examples.extend(pipe.recv())
            if examples:
                self.imitate(examples)
            progress(0)
            for first in range(0, episodes, 10):
                batch = []
                end = min(first + 10, episodes)
                for start in range(first, end, len(pipes)):
                    levels = stages[start : min(start + len(pipes), end)]
                    batch.extend(
                        self.rollout(pipes[: len(levels)], seed + start + 1, levels)
                    )
                self.learn_batch(batch)
                scores.extend(score for _, score in batch)
                progress(len(scores))
        return scores, len(examples), stages

    def imitate(self, examples):
        features, masks, labels = zip(*examples, strict=True)
        x = torch.as_tensor(np.stack(features))
        valid = np.stack(masks)
        chosen = torch.tensor(labels)
        policy = self.model.policy
        optimizer = torch.optim.Adam(policy.parameters(), lr=0.003)
        for _ in range(80):
            dist = policy.get_distribution(x, action_masks=valid)
            loss = -dist.log_prob(chosen).mean()
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()

    @torch.no_grad()
    def rollout(self, pipes, first, stages=None):
        policy = self.model.policy
        policy.set_training_mode(False)
        trajectories = [[] for _ in pipes]
        scores = [None] * len(pipes)
        for i, pipe in enumerate(pipes):
            pipe.send(
                (first + i, None) if stages is None else (first + i, None, stages[i])
            )
        active = list(range(len(pipes)))
        while active:
            batch = []
            for i in active:
                x, info = pipes[i].recv()
                if x is None:
                    credits, scores[i], durations = info
                    for item, credit, duration in zip(
                        trajectories[i], credits, durations, strict=True
                    ):
                        item["reward"] = np.array([credit])
                        if stages is not None:
                            item["duration_s"] = duration
                else:
                    batch.append((i, x, info))
            active = [i for i, _, _ in batch]
            if not active:
                break
            obs = np.stack([x for _, x, _ in batch])
            masks = np.stack([mask for _, _, mask in batch])
            actions, values, logp = policy(torch.as_tensor(obs), action_masks=masks)
            for j, i in enumerate(active):
                action = int(actions[j].item())
                pipes[i].send(action)
                trajectories[i].append(
                    dict(
                        obs=obs[j],
                        action=np.array([action]),
                        episode_start=np.array([not trajectories[i]]),
                        value=values[j],
                        log_prob=logp[j : j + 1],
                        action_masks=masks[j],
                    )
                )
        return list(zip(trajectories, scores, strict=True))

    def learn_batch(self, batch):
        size = sum(len(path) for path, _ in batch)
        buffer = MaskableRolloutBuffer(
            size,
            self.env.observation_space,
            self.env.action_space,
            gamma=self.model.gamma,
            gae_lambda=self.model.gae_lambda,
            device="cpu",
        )
        durations = []
        for path, _ in batch:
            for sample in path:
                if "duration_s" in sample:
                    durations.append(sample.pop("duration_s"))
                buffer.add(**sample)
        if durations:
            timed_advantages(buffer, durations)
            # Avoid SB3 normalizing an isolated last observation in a short batch.
            if size % self.model.batch_size == 1:
                self.model.batch_size += 1
        else:
            buffer.compute_returns_and_advantage(torch.zeros(1), np.ones(1))
        self.model.rollout_buffer = buffer
        self.model.num_timesteps += size
        self.model.train()


def timed_advantages(buffer, durations):
    """End-of-action rewards and continuation discounted per simulated minute."""
    if len(durations) != buffer.buffer_size:
        raise ValueError("Each PPO step needs its physical duration")
    gae = 0.0
    for i in reversed(range(len(durations))):
        terminal = i + 1 == len(durations) or buffer.episode_starts[i + 1, 0]
        discount = buffer.gamma ** (durations[i] / 60.0)
        next_value = 0.0 if terminal else buffer.values[i + 1, 0]
        delta = discount * (buffer.rewards[i, 0] + next_value) - buffer.values[i, 0]
        gae = delta + (0.0 if terminal else discount * buffer.gae_lambda * gae)
        buffer.advantages[i, 0] = gae
    buffer.returns = buffer.advantages + buffer.values


def progress(completed):
    if path := os.getenv("SAT_SIM_PPO_PROGRESS"):
        Path(path).write_text(str(completed), encoding="ascii")


@contextmanager
def simulators(steps, dynamic=False):
    ctx = mp.get_context("spawn")
    pipes = []
    workers = []
    # Divisors of 10 keep the policy update schedule independent of CPU count.
    cpu = os.cpu_count() or 1
    count = 10 if cpu >= 16 else 5 if cpu >= 8 else 2 if cpu >= 4 else 1
    try:
        for _ in range(count):
            parent, child = ctx.Pipe()
            worker = ctx.Process(
                target=collect_missions, args=(child, steps, dynamic), daemon=True
            )
            worker.start()
            child.close()
            workers.append(worker)
            pipes.append(parent)
        yield pipes
    finally:
        for pipe in pipes:
            try:
                pipe.send(None)
            except (EOFError, BrokenPipeError, OSError):
                pass
            pipe.close()
        for worker in workers:
            worker.join(5)
            if worker.is_alive():
                worker.terminate()
                worker.join()
