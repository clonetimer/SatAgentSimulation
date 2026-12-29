# 用途为诊断整星策略训练后的动作与收益稳定性。
# 参数包括策略归档和抽样或均值复评选项。
# 输出为逐例稳定性检查结果。
"""Offline RL-F diagnostics. Never substitute the resulting actors in V5.

--sample replays one evaluation exactly, then changes one decision at a time
to the pre-PPO actor's choice on that observation. The policy is closed-loop.
--mean-cases reads a CSV of train,seed,delta rows, reproduces each archived
training and compares the last actor with the arithmetic mean of all post-
update actors. Run both from the V5 BSK-RL Python, with the original versions.
"""

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np

if __package__:
    from .replay_v5_autonomy_controls import audit, simulate, verify
else:
    from replay_v5_autonomy_controls import audit, simulate, verify

from learning_autonomy_worker import make_env, rollout, serialize


def record(d, trial, metrics):
    encoded = serialize(trial).encode()
    trace = json.loads(encoded)
    outcome = json.loads(serialize(metrics))
    return trace, dict(
        archive=d["id"],
        train=d["training_seed"],
        seed=trace["seed"],
        delta=d["settings"]["delta_km"],
        frames=len(trace["frames"]),
        decisions=len(trace["actions"]),
        raw_sha256=sha256(encoded).hexdigest(),
        **outcome,
        **verify(d, trace, outcome),
    )


def switches(path, seed):
    d = audit.read_summary(path)
    audit.check(d["stage"] == "F" and d["policy_source"], "requires an RL-F evaluation")
    case = next((r for r in d["cases"] if r["seed"] == seed), None)
    audit.check(case is not None, "unknown sample")
    with ZipFile(path) as z:
        raw = z.read(f"{seed}/ppo.json")
    archived = json.loads(raw)
    policy = d["policy"]
    ppo, prior = (audit.task.actor(policy[arm], "F") for arm in ("ppo", "prior"))
    candidates = [
        a for a in archived["actions"] if a["choice"] != prior(a["observation"])
    ]
    env = make_env(d["settings"], d["training_seed"], policy.get("curriculum"))
    try:
        for selected in [None, *candidates]:
            epoch = selected["seconds"] if selected is not None else None

            def decide(obs, seconds=epoch):
                return (prior if env.seconds == seconds else ppo)(obs)

            stats, trial = simulate(env, archived, False, decide)
            trace, row = record(d, trial, stats)
            if selected is None:
                audit.check(
                    trace == archived
                    and json.loads(serialize(stats)) == case["ppo"]
                    and row["raw_sha256"] == sha256(raw).hexdigest(),
                    "original replay differs",
                )
            else:
                step = epoch // audit.guidance.PERIOD
                audit.check(
                    trace["frames"][: epoch + 1] == archived["frames"][: epoch + 1]
                    and trace["actions"][:step] == archived["actions"][:step]
                    and trace["actions"][step]["observation"]
                    == selected["observation"],
                    "pre-intervention state changed",
                )
            for a in trace["actions"]:
                predictor = prior if a["seconds"] == epoch else ppo
                audit.check(
                    a["choice"] == predictor(a["observation"]),
                    "unexpected policy substitution",
                )
            yield dict(
                replace_s=epoch,
                before=selected["commands"][0] if selected else None,
                after=trace["actions"][step]["commands"][0] if selected else None,
                **row,
            )
    finally:
        env.close()


def post_update_mean(d):
    import learning_autonomy_ppo as trainer

    seed = d["training_seed"]
    snapshots = []

    class Capture(trainer.PPO):
        def train(self):
            super().train()
            modules = [*self.policy.mlp_extractor.policy_net, self.policy.action_net]
            snapshots.append(
                [
                    {
                        k: getattr(layer, k).detach().cpu().numpy().copy()
                        for k in ("weight", "bias")
                    }
                    for layer in modules
                    if isinstance(layer, trainer.torch.nn.Linear)
                ]
            )

    curriculum = d["policy"]["curriculum"]
    env = make_env(d["training_settings"], seed, curriculum)
    try:
        with patch.object(trainer, "PPO", Capture):
            p = trainer.train(env, seed, len(d["training"]))
        p["curriculum"] = curriculum
        audit.check(
            json.loads(serialize([p, env.training])) == [d["policy"], d["training"]],
            "training weights or episode history differ",
        )
    finally:
        env.close()
    audit.check(
        len(snapshots) == p["steps"] // p["settings"]["n_steps"], "missing update"
    )
    layers = [
        {
            k: np.mean([layer[k] for layer in group], axis=0, dtype=np.float64)
            .astype(np.float32)
            .tolist()
            for k in ("weight", "bias")
        }
        for group in zip(*snapshots, strict=True)
    ]
    return dict(p["ppo"], layers=layers), len(snapshots)


def compare_means(paths, table):
    with table.open(encoding="utf-8-sig", newline="") as stream:
        cases = [
            (int(c["train"]), int(c["seed"]), float(c["delta"]))
            for c in csv.DictReader(stream)
        ]
    reports = [audit.read_summary(p) for p in paths]
    seeds = {r["training_seed"] for r in reports}
    audit.check(
        len(seeds) == len(reports)
        and seeds == {c[0] for c in cases}
        and len(set(cases)) == len(cases),
        "unmatched training or duplicate cases",
    )
    for d in reports:
        audit.check(
            d["stage"] == "F"
            and not d["policy_source"]
            and d["policy"].get("curriculum") == audit.task.ORBIT_CURRICULUM,
            "requires RL-F multi-altitude training",
        )
        mean, count = post_update_mean(d)
        for training, seed, delta in cases:
            if training != d["training_seed"]:
                continue
            audit.check(0.5 <= abs(delta) <= 2.0, "outside training interface")
            settings = dict(d["settings"], delta_km=delta)
            env = make_env(settings, training, d["policy"]["curriculum"])
            try:
                for label, actor in (("last", d["policy"]["ppo"]), ("mean", mean)):
                    metrics, trial = rollout(env, seed, "ppo", {"ppo": actor})
                    trace, row = record(
                        dict(d, settings=settings, mission=env.contract), trial, metrics
                    )
                    audit.check_policy("F", "ppo", trace["actions"], {"ppo": actor})
                    if label == "last":
                        original = trace
                    audit.check(
                        original["frames"][0] == trace["frames"][0],
                        "initial state differs",
                    )
                    changes = sum(
                        a["choice"] != b["choice"]
                        for a, b in zip(
                            original["actions"], trace["actions"], strict=True
                        )
                    )
                    yield dict(arm=label, updates=count, changed=changes, **row)
            finally:
                env.close()


def main():
    cmd = argparse.ArgumentParser(description=__doc__)
    cmd.add_argument("archives", nargs="+", type=Path)
    cmd.add_argument("--csv", type=Path, required=True)
    mode = cmd.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", type=int)
    mode.add_argument("--mean-cases", type=Path)
    args = cmd.parse_args()
    if args.sample is not None:
        if len(args.archives) != 1:
            cmd.error("--sample requires one evaluation")
        trials = switches(args.archives[0], args.sample)
    else:
        trials = compare_means(args.archives, args.mean_cases)
    rows = []
    for r in trials:
        print(
            r["train"],
            r["seed"],
            r.get("arm", r.get("replace_s")),
            r["success"],
            r["score"],
            flush=True,
        )
        rows.append(r)
    audit.write_table(args.csv, rows)


if __name__ == "__main__":
    main()
