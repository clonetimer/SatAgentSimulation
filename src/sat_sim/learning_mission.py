"""BSK-RL mission adapter, shared by serial and parallel V5 workers."""

import gymnasium as gym
import numpy as np

if __package__:
    from .learning_target import assign_credit, contacts, surface
else:
    from learning_target import assign_credit, contacts, surface


class MissionEnv(gym.Env):
    """One action per BSK-RL step. The mission ledger owns rewards and timing."""

    def __init__(self, start_run, targets, steps, stations, capacity, image_size):
        super().__init__()
        self.start_run = start_run
        self.targets = targets
        self.stations = stations
        self.steps = steps
        self.capacity = capacity
        self.image_size = image_size
        self.actions = ["charge", "downlink", *[t["id"] for t in targets]]
        self.action_space = gym.spaces.Discrete(len(self.actions))
        self.sites = np.stack([surface(t["lat"], t["lon"]) for t in targets])
        # State, contact forecast and fixed per-target opportunity slots.
        self.observation_space = gym.spaces.Box(
            -1.0, 1.0, shape=(20 + len(stations) + 7 * len(targets),), dtype=np.float32
        )
        self.training_seeds = []
        self.scores = []

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        if self.training_seeds:
            # VecEnv automatically resets once after the last finished episode.
            seed = self.training_seeds[len(self.scores) % len(self.training_seeds)]
        self.run = self.start_run(seed)
        return self.features(), {}

    def common_features(self):
        f = self.run.frames[-1]
        state = self.run.observation["state"]
        now = f["seconds"]
        remaining = self.steps * 60 - now
        slots = contacts(state, self.stations, remaining)
        vector = [
            f["soc"],
            f["storage_mbit"] / self.capacity,
            remaining / (self.steps * 60),
            slots[0] / 1200 if len(slots) else 1,
            len(slots) / 40,
            *state["access"],
            *state["r_BN_P"] / 7e6,
            *state["v_BN_P"] / 8000,
            *state["c_hat_H"],
            *state["omega_BH_H_normd"],
            *state["axis_P"],
        ]
        return vector

    def features(self):
        vector = self.common_features()
        state = self.run.observation["state"]
        f = self.run.frames[-1]
        now = f["seconds"]
        rays = self.sites - state["r_BN_P"]
        cosines = rays @ state["axis_P"] / np.linalg.norm(rays, axis=1)
        for job, angle in zip(self.targets, cosines, strict=True):
            key = job["id"]
            vector.extend(
                (
                    job["value"] / 6,
                    (job["start_s"] - now) / 300,
                    (job["end_s"] - now) / 300,
                    angle,
                    key == f["target"],
                    key in f["captured"],
                    f["buffers"][key] / self.image_size,
                )
            )
        return np.clip(np.asarray(vector, dtype=np.float32), -1, 1)

    def action_masks(self):
        f = self.run.frames[-1]
        mask = np.zeros(self.action_space.n, dtype=bool)
        mask[0] = True
        if f["soc"] >= 0.35:
            mask[1] = bool(f["visible"]) and f["storage_mbit"] > 0
            if f["storage_mbit"] + self.image_size <= self.capacity:
                ready = self.run.ready
                mask[2:] = [job in ready for job in self.targets]
        return mask

    def step(self, action):
        i = int(action)
        if not self.action_space.contains(i) or not self.action_masks()[i]:
            raise ValueError("Unavailable mission action")
        self.run.advance(
            (0, 2)[i] if i < 2 else 1, self.targets[i - 2] if i >= 2 else None
        )
        f = self.run.frames[-1]
        done = self.run.terminated or self.run.truncated
        if done and self.training_seeds:
            self.scores.append(self.run.result()["score"])
        # The terminal ledger includes the pending-delivery penalty. There is
        # no continuation value beyond this mission, even at its time limit.
        return self.features(), f["reward"], done, False, {}


def collect_missions(pipe, steps, dynamic=False):
    """Keep native simulation in the worker. The optimizer runs in the parent."""
    if __package__:
        from . import learning_v5 as sim
        from .learning_target import TargetPolicy
    else:
        import learning_v5 as sim
        from learning_target import TargetPolicy

    if dynamic:
        if __package__:
            from .learning_opportunities import OpportunityEnv
        else:
            from learning_opportunities import OpportunityEnv
        env = session = OpportunityEnv(steps)
    else:
        targets = sim.target_list(steps)
        env = sim.survey_environment(steps, targets)

        def start(seed):
            state, _ = env.reset(seed=seed)
            return sim.MissionRun(env, state, targets, steps, False)

        session = MissionEnv(
            start, targets, steps, sim.STATIONS, sim.STORAGE_MBIT, sim.IMAGE_MBIT
        )
    try:
        while (request := pipe.recv()) is not None:
            seed, expert, *stage = request
            if dynamic:
                session.set_task(stage[0])
            x, _ = session.reset(seed=seed)
            if expert is not None:
                p2 = TargetPolicy(seed, expert)
                examples = []
            while True:
                mask = session.action_masks()
                if expert is None:
                    pipe.send((x, mask))
                    idx = pipe.recv()
                else:
                    frame = session.run.frames[-1]
                    act, job, _ = p2.decide(
                        session.run.observation["state"],
                        session.run.ready,
                        frame,
                        steps * 60 - frame["seconds"],
                        session.stations,
                        False,
                    )
                    jobs = session.slots() if dynamic else session.targets
                    idx = jobs.index(job) + 2 if job else int(act == 2)
                    if not mask[idx]:
                        raise RuntimeError("Invalid expert action")
                    if mask.sum() > 1:
                        examples.append((x, mask, idx))
                x, _, done, _, _ = session.step(idx)
                if done:
                    break
            if expert is not None:
                pipe.send(examples)
            else:
                frames = session.run.frames
                pipe.send(
                    (
                        None,
                        (
                            assign_credit(frames, session.targets),
                            session.run.result()["score"],
                            [
                                f["seconds"] - prev["seconds"]
                                for prev, f in zip(frames, frames[1:])
                            ],
                        ),
                    )
                )
    except (EOFError, BrokenPipeError):
        pass
    finally:
        env.close()
        pipe.close()
