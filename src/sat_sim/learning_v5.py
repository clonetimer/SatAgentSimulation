"""Isolated BSK-RL charge vs. Hill-pointing experiment. Run as a script."""

import json
import sys
from importlib.metadata import version

import numpy as np
from bsk_rl import SatelliteTasking, act, obs, sats
from bsk_rl.sim import dyn, fsw


class EnergySatellite(sats.Satellite):
    dyn_type = dyn.BasicDynamicsModel
    fsw_type = fsw.BasicFSWModel
    observation_spec = [obs.Time()]
    action_spec = [act.Charge(duration=60), act.NadirPoint(duration=60)]


def measure(env):
    d = env.satellite.dynamics
    r = np.asarray(d.r_BN_N)
    cosine = np.dot(d.BN[0], r) / np.linalg.norm(r)
    return dict(
        soc=float(d.battery_charge_fraction),
        angle=float(np.degrees(np.arccos(np.clip(cosine, -1, 1)))),
        position=r.tolist(),
    )


def state(frame):
    return int(frame["soc"] * 10), frame["angle"] <= 5


def experiment(seed, episodes, steps):
    # The isolated worker runs with -I, outside the server package.
    if __package__:
        from .tabular_q import TabularQ
    else:
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from tabular_q import TabularQ
    learner = TabularQ(seed, 2)
    q = learner.table
    env = SatelliteTasking(
        satellite=EnergySatellite("Learner"),
        time_limit=steps * 60,
        max_step_duration=60,
    )

    def episode(number, policy):
        env.reset(seed=number)
        current = measure(env)
        frames = [dict(current, seconds=0, action=None, reward=0)]
        elapsed = 0
        for _ in range(steps):
            fallback = int(current["soc"] >= 0.4)
            action = (
                fallback
                if policy == "baseline"
                else learner.choose(state(current), fallback, policy == "train")
            )
            _, _, terminated, truncated, info = env.step(action)
            elapsed += info["d_ts"]
            after = measure(env)
            reward = float(action == 1 and after["angle"] <= 5)
            reward -= 10 * max(0, 0.35 - after["soc"])
            if terminated:
                reward -= 10
            if policy == "train":
                learner.update(
                    state(current),
                    action,
                    reward,
                    state(after),
                    terminated or truncated,
                )
            frames.append(
                dict(after, seconds=round(elapsed, 6), action=action, reward=reward)
            )
            current = after
            if terminated or truncated:
                break
        return dict(
            frames=frames,
            score=sum(f["reward"] for f in frames),
            terminated=bool(terminated),
            truncated=bool(truncated),
        )

    try:
        scores = [episode(seed + i + 1, "train")["score"] for i in range(episodes)]
        # Reserve the same holdout seeds for every training length (max 30).
        # Keep the original evaluation as the first pair for archive compatibility.
        pairs = []
        for number in [seed, *range(seed + 31, seed + 40)]:
            baseline = episode(number, "baseline")
            learned = episode(number, "learned")
            if baseline["frames"][0] != learned["frames"][0]:
                raise RuntimeError("Evaluation state mismatch")
            pairs.append(dict(seed=number, baseline=baseline, learned=learned))
        gains = np.array(
            [p["learned"]["score"] - p["baseline"]["score"] for p in pairs]
        )
        return dict(
            holdouts=pairs[1:],
            evaluation=dict(
                count=len(pairs),
                mean_gain=float(gains.mean()),
                wins=int((gains > 1e-9).sum()),
                losses=int((gains < -1e-9).sum()),
                ties=int((abs(gains) <= 1e-9).sum()),
            ),
            version=version("bsk-rl"),
            seed=seed,
            training=scores,
            steps=steps,
            baseline=pairs[0]["baseline"],
            learned=pairs[0]["learned"],
            policy={f"{s[0]}:{int(s[1])}": v.tolist() for s, v in q.items()},
        )
    finally:
        env.close()


if __name__ == "__main__":
    print(json.dumps(experiment(*map(int, sys.argv[1:])), allow_nan=False))
