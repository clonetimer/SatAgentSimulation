"""RL0: shared per-deputy policy on V4's native synchronous dynamics."""

from itertools import combinations
import numpy as np

from ..tabular_q import TabularQ
from .fleet import FleetEnv
from .ppo import PPO, VERSION, task_reward

SCALES = (0.0, 0.5, 1.0)
CLEARANCE = 100.0


class LearningFleet(FleetEnv):
    def reset(self):
        self.score = 0.0
        if not hasattr(self, "policy"):
            settings = self.config.learning
            if settings.model_id:
                raise ValueError("请先加载训练模型")
            self.policy = (
                PPO(settings.seed)
                if settings.method == "ppo"
                else TabularQ(settings.seed, len(SCALES))
            )
        return self._record(super().reset())

    def _record(self, frame):
        nearest = dict.fromkeys(self.specs, float("inf"))
        for a, b in combinations(self.specs, 2):
            r = np.subtract(frame[a]["r_n_m"], frame[b]["r_n_m"])
            distance = float(np.linalg.norm(r))
            nearest[a] = min(nearest[a], distance)
            nearest[b] = min(nearest[b], distance)
        if min(nearest.values()) < CLEARANCE:
            raise ValueError("强化学习跟飞低于 100 m 安全距离，已停止")
        obs = {}
        for key, (error, rate) in self.feedback.items():
            length = float(np.linalg.norm(error))
            speed = float(np.linalg.norm(rate))
            bins = (
                np.searchsorted([0.01, 0.05, 0.2, 1, 5, 20], length),
                np.searchsorted([0.0001, 0.001, 0.01, 0.1], speed),
                int(error @ rate < 0),
                int(nearest[key] < 200),
                int(self.fuel[key] < 0.1),
            )
            obs[key] = dict(
                state=":".join(map(str, bins)),
                rate_rtn_m_s=rate.tolist(),
                nearest_m=nearest[key],
                fuel_kg=self.fuel[key],
                **frame["relative"]["edges"]["chief-" + key],
            )
        frame["relative"]["learning"] = dict(
            observation=obs, actions={}, reward=0.0, score=0.0
        )
        self.current = frame
        return frame

    def _guard(self):
        # Bound closing travel over the whole step, including both thrust limits
        # and a conservative differential gravity bound in near-Earth orbit.
        dt = self.config.step_s
        for a, b in combinations(self.specs, 2):
            x, y = self.current[a], self.current[b]
            d = np.linalg.norm(np.subtract(x["r_n_m"], y["r_n_m"]))
            v = np.linalg.norm(np.subtract(x["v_n_m_s"], y["v_n_m_s"]))
            acc = sum(
                self.specs[k].thrust_limit_n
                / (self.specs[k].mass_kg - self.specs[k].propellant_kg)
                for k in (a, b)
                if k != "chief"
            )
            if d - v * dt - 0.5 * (acc + 1e-5 * d) * dt**2 < CLEARANCE:
                raise ValueError("下一步存在低于 100 m 安全距离的风险，已阻止执行")

    def step(self, actions=None, *, training=False):
        cfg = self.config
        if self.index * cfg.step_s >= cfg.duration_s:
            raise RuntimeError("本轮已结束，请重置")
        before = self.current["relative"]["learning"]["observation"]
        ppo = cfg.learning.method == "ppo"
        self._guard()
        if actions is None:
            actions = {
                k: self.policy.act(k, o, training)
                if ppo
                else self.policy.choose(o["state"], 2, training)
                for k, o in before.items()
            }
        elif training and ppo:
            raise ValueError("PPO 训练须使用当前策略采样")
        if set(actions) != set(before):
            raise ValueError("每颗从星须指定一个有效动作")
        if ppo:
            actions = {k: np.asarray(v, dtype=float) for k, v in actions.items()}
            if any(
                v.shape != (3,) or not np.isfinite(v).all() or np.max(abs(v)) > 0.4
                for v in actions.values()
            ):
                raise ValueError("三轴残差须在 ±40% 内")
        elif any(
            type(i) is not int or not 0 <= i < len(SCALES) for i in actions.values()
        ):
            raise ValueError("每颗从星须指定一个有效动作")
        scales = {k: 1 + i if ppo else SCALES[i] for k, i in actions.items()}
        frame = self._record(super().step(scales))
        log = frame["relative"]["learning"]
        done = self.index * cfg.step_s >= cfg.duration_s
        for k, i in actions.items():
            o = log["observation"][k]
            terms = task_reward(cfg.learning.task, o, before[k], cfg.step_s)
            reward = sum(terms.values())
            log["actions"][k] = dict(
                **(
                    dict(residual_rtn=i.tolist())
                    if ppo
                    else dict(index=i, scale=SCALES[i])
                ),
                terms=terms,
                reward=reward,
                source_state=before[k]["state"],
                force_n=frame[k]["force_n"],
            )
            if training and ppo:
                self.policy.paths[k][-1].append(reward)
            elif training:
                self.policy.update(before[k]["state"], i, reward, o["state"], done)
        log["reward"] = sum(a["reward"] for a in log["actions"].values()) / len(actions)
        self.score += log["reward"]
        log.update(score=self.score, done=done, source_seq=self.index - 1)
        return frame

    def train(self, saved=None):
        settings = self.config.learning
        ppo = settings.method == "ppo"
        version = VERSION if ppo else "tabular-q-v1"
        if bool(settings.model_id) != bool(saved) or (
            saved and saved["algorithm"] != version
        ):
            raise ValueError("模型与控制算法不匹配")
        if ppo:
            self.policy = PPO(settings.seed, saved["policy"] if saved else None)
        else:
            self.policy = TabularQ(settings.seed, len(SCALES))
            if saved:
                self.policy.table = {k: np.array(v) for k, v in saved["policy"].items()}
        scores = []
        for _ in range(settings.episodes):
            self.reset()
            for _ in range(self.config.duration_s // self.config.step_s):
                self.step(training=True)
            if ppo:
                self.policy.update()
            scores.append(self.score)
        return dict(
            algorithm=version,
            task=settings.task,
            source=settings.model_id,
            scores=scores,
            clearance_m=CLEARANCE,
            scales=None if ppo else SCALES,
            policy=self.policy.export()
            if ppo
            else {k: v.tolist() for k, v in self.policy.table.items()},
        )
