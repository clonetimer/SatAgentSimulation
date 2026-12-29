# 用途为冻结执行机构选择模型进行独立对照。
# 参数包括已核验的切换归档和结果目录。
# 输出为控制轨迹压缩包和对照表。
"""Offline controls for verified RL-A ZIPs, run with the isolated BSK-RL Python.

Keep the archived 0.5 s rule and 4 s PPO intact. Fly the *same* initial
conditions a second time using (a) a 4 s sample-and-hold rule and (b) the
4 s pretrained network before the first PPO update. Save separate raw
trajectories, never write to or register them in the V5 archive store.
"""

import argparse
import csv
import hashlib
import json
import math
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import torch
from stable_baselines3 import PPO

if __package__:
    from sat_sim.learning_cmg_native import specification
    from sat_sim.learning_momentum_worker import MomentumEnv, cfg, serialize, slew
    from sat_sim.learning_switching import _initialize
else:
    root = Path(__file__).resolve().parents[1] / "src"
    sys.path[:0] = [str(root / "sat_sim"), str(root)]
    from learning_cmg_native import specification
    from learning_momentum_worker import MomentumEnv, cfg, serialize, slew
    from learning_switching import _initialize


def warm_actor(env, p):
    # Regenerate the identical initialization. Never train on the holdout.
    seed = p["training_seed"]
    model = PPO(
        "MlpPolicy", env, seed=seed, device="cpu", policy_kwargs=dict(net_arch=[32, 32])
    )
    layers = [
        m
        for m in model.policy.mlp_extractor.policy_net
        if isinstance(m, torch.nn.Linear)
    ] + [model.policy.action_net]
    warm = _initialize(model.policy, layers, seed)
    delta = sum(
        float((v.detach() - torch.tensor(w)).square().sum())
        for m, record in zip(layers, p["layers"], strict=True)
        for v, w in zip(
            m.parameters(), (record["weights"], record["bias"]), strict=True
        )
    )
    if (
        warm != p["warm_start"]
        or abs(math.sqrt(delta) - p["ppo_actor_change_l2"]) > 1e-7
    ):
        raise ValueError("Pretraining cannot be reproduced in this environment")

    @torch.no_grad()
    def choose(features):
        return (
            model.policy.get_distribution(torch.as_tensor(features).float())
            .mode()
            .bool()
        )

    return choose


def fixed(state, current):
    # Use the current reference even on the boundary between two slews.
    angle = math.degrees(4 * math.atan(math.hypot(*current[:3]) / 2))
    return angle > cfg.CMG_LEAVE if state[1] > 0 else angle >= cfg.CMG_ENTER


def control(env, mission, case, name, warm, archived):
    state, _ = env.reset(options=dict(record=True, case_seed=case["seed"]))
    if env.initial != case["case"] or env.frames[0] != archived["frames"][0]:
        raise ValueError("Different initial condition")
    prefix = 1
    stride = round(cfg.ac.PERIOD / cfg.ac.SAMPLE)
    for i in range(env.n_steps):
        request = (
            fixed(state, env.current)
            if name == "rule_4s"
            else bool(warm(state[None, :])[0])
        )
        state, _, done, _, _ = env.step(int(request))
        if (
            prefix == i * stride + 1
            and request == archived["actions"][i]["request_cmg"]
        ):
            end = len(env.frames)
            if env.frames[prefix:end] != archived["frames"][prefix:end]:
                raise ValueError("Divergence before the first different decision")
            prefix = end
        if done:
            break
    frames, actions = env.frames, env.actions
    last, active = 0, False
    for frame in frames[1:]:
        t = frame["seconds"]
        want = actions[frame["decision"]]["request_cmg"]
        if active != want and t - last >= cfg.CMG_HOLD:
            active, last = want, t
        if want != frame["cmg_requested"] or active != frame["cmg_active"]:
            raise ValueError("Interlock mismatch")
    stats = cfg.summarize(frames, actions, mission, env.end_reason)
    return dict(
        seed=case["seed"],
        strategy=name,
        frames=frames,
        actions=actions,
        shared_prefix_frames=prefix,
        summary=stats,
    )


def compare(source, output):
    with ZipFile(source) as z:
        d = json.loads(z.read("summary.json"))
        m, s, p = d["mission"], d["settings"], d["policy"]
        if not (
            d.get("policy_source")
            and m.get("switching") == cfg.SWITCHING
            and m["governed"]
            and p["format"] == cfg.SWITCH_FORMAT
            and all(slew.base.version(k) == v for k, v in d["packages"].items())
            and d["cmg"] == specification(s["adaptive_slew"], s["steering_reserve"])
        ):
            raise ValueError(
                "Require an RL-A evaluation with matching hardware and software"
            )
        with source.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        env = MomentumEnv(
            m["targets_deg"],
            m["leg_steps"],
            m["cycles"],
            d["training_seed"],
            m["uncertainty"],
            d["wheel_profile"],
            rest_s=m["rest_s"],
            switching=True,
        )
        env.adaptive_slew = s["adaptive_slew"]
        env.steering_reserve = s["steering_reserve"]
        try:
            warm = warm_actor(env, p)
            with ZipFile(
                output / (source.stem + "-controls.zip"),
                "x",
                ZIP_DEFLATED,
                compresslevel=2,
            ) as result:
                result.writestr(
                    "source.json",
                    serialize(dict(archive=d["id"], sha256=digest, mission=m)),
                )
                for case in d["cases"]:
                    seed = case["seed"]
                    ref = json.loads(z.read(f"{seed}/cmg_rla.json"))
                    labels = warm([a["selector_input"] for a in ref["actions"]])
                    diff = sum(
                        bool(v) != a["request_cmg"]
                        for v, a in zip(labels, ref["actions"], strict=True)
                    )
                    for name in ("rule_4s", "warm_4s"):
                        raw = control(env, m, case, name, warm, ref)
                        result.writestr(f"{seed}/{name}.json", serialize(raw))
                        summary = raw["summary"]
                        yield dict(
                            archive=d["id"],
                            training_seed=d["training_seed"],
                            seed=seed,
                            profile=d["wheel_profile"],
                            control=name,
                            frames=len(raw["frames"]),
                            prefix=raw["shared_prefix_frames"],
                            warm_vs_ppo_requests=diff,
                            actor_change_l2=p["ppo_actor_change_l2"],
                            **{
                                k: summary[k]
                                for k in (
                                    "leg_count",
                                    "passed",
                                    "stopped",
                                    "switch_count",
                                    "settle_mean_s",
                                    "total_wh",
                                    "score",
                                    "speed_saturated_s",
                                    "gimbal_over_s",
                                )
                            },
                        )
        finally:
            env.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("archives", type=Path, nargs="+")
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    torch.set_num_threads(1)
    args.output.mkdir(exist_ok=True, parents=True)
    with (args.output / "controls.csv").open("x", newline="", encoding="utf-8") as f:
        writer = None
        for arc in args.archives:
            for row in compare(arc, args.output):
                if writer is None:
                    writer = csv.DictWriter(f, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
                f.flush()
                print(
                    arc.stem,
                    row["seed"],
                    row["control"],
                    row["passed"],
                    row["prefix"],
                    flush=True,
                )


if __name__ == "__main__":
    main()
