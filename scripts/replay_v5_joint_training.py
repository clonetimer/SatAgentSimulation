# 用途为复现整星协同训练的 PPO 更新。
# 参数包括训练归档路径。
# 输出为模型更新一致性检查结果。
"""Replay archived V5 RL-F PPO updates in the original isolated RL interpreter.

Run after validate_v5_joint_batch.py has independently verified the rewards.
No fitting to holdouts. Each sampled action and every final actor coefficient
must be identical. Reads JSON numbers only, never a serialized torch program.
"""

from pathlib import Path
from zipfile import ZipFile
import argparse
import json
import sys

import gymnasium as gym
import numpy as np
import torch
from stable_baselines3 import PPO

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "sat_sim"))
import learning_autonomy as task
import learning_autonomy_joint as joint
from learning_autonomy_hierarchy import fingerprint
from learning_autonomy_worker import make_env


class ArchivedDecisions(gym.Env):
    """Replay a stochastic sequence. Fail immediately if the learner diverges."""

    def __init__(self, archive, history, native):
        self.archive = archive
        self.history = history
        self.native = native
        self.episode = 0
        self.action_space = gym.spaces.MultiDiscrete([2, 3])
        self.observation_space = gym.spaces.Box(
            -np.inf, np.inf, shape=(17,), dtype=np.float32
        )

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        if self.episode == len(self.history):
            return np.zeros(17, np.float32), {}
        case_seed = self.history[self.episode]["seed"]
        # The BSK-RL reset seeds the NumPy stream also used by SB3 to permute
        # minibatches. VecEnv resets before each update except at the end of
        # this finite curriculum. No dynamics integration is necessary here.
        self.native.reset(options={"record": True, "case_seed": case_seed})
        self.episode += 1
        self.step_id = 0
        sample = json.loads(self.archive.read(f"training/{case_seed}/joint.json"))
        self.actions = sample["actions"]
        task.require(
            len(self.actions) == 180 and sample["seed"] == case_seed, "missing sample"
        )
        return self.observe(), {}

    def observe(self):
        features = self.actions[self.step_id]["arbitration"]["joint"]["observation"]
        return np.array(features, dtype=np.float32)

    def step(self, action):
        rec = self.actions[self.step_id]
        task.require(
            action.tolist() == rec["arbitration"]["joint"]["heads"],
            f"Different draw at episode {self.episode} step {self.step_id}",
        )
        self.step_id += 1
        done = self.step_id == 180
        obs = np.zeros(17, np.float32) if done else self.observe()
        return obs, sum(rec["joint_terms"].values()), done, False, {}


def verify(path):
    with ZipFile(path) as archive:
        data = json.loads(archive.read("summary.json"))
        model = data["joint"]
        args = dict(
            n_steps=360,
            batch_size=90,
            n_epochs=8,
            gamma=0.986,
            gae_lambda=0.94,
            learning_rate=0.0015,
            target_kl=0.025,
            ent_coef=0.002,
            policy_kwargs=dict(net_arch=[48, 48]),
        )
        task.require(
            model["args"] == args
            and model["algorithm"] == "PPO"
            and model["source"] is None
            and data["stage"] == "F"
            and model["episodes"] in (4, 12, 30)
            and model["episodes"] == len(model["history"])
            and model["steps"] == model["episodes"] * 180,
            "expected an original joint training ZIP",
        )
        native = make_env(
            data["settings"], data["training_seed"], data["policy"].get("curriculum")
        )
        try:
            replay = ArchivedDecisions(archive, model["history"], native)
            learner = PPO(
                "MlpPolicy", replay, seed=model["training_seed"], device="cpu", **args
            )
            learner.learn(total_timesteps=model["steps"])
            layers = [
                layer
                for layer in learner.policy.mlp_extractor.policy_net
                if isinstance(layer, torch.nn.Linear)
            ]
            layers.append(learner.policy.action_net)
            parameters = [
                dict(
                    weight=layer.weight.detach().tolist(),
                    bias=layer.bias.detach().tolist(),
                )
                for layer in layers
            ]
            actor = dict(version=joint.VERSION, schema=joint.SCHEMA, layers=parameters)
            task.require(
                actor == model["actor"]
                and fingerprint(actor) == model["sha256"]
                and replay.episode == model["episodes"],
                "PPO weights changed",
            )
            print(data["id"], learner.num_timesteps, model["sha256"], flush=True)
        finally:
            native.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archives", type=Path, nargs="+")
    torch.set_num_threads(1)
    for archive in p.parse_args().archives:
        verify(archive)
