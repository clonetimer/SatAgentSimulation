# 用途为对照延迟奖励归因对下传策略的影响。
# 参数包括训练归档、复评目录与结果路径。
# 输出为独立对照轨迹和配对结果。
"""Paired V5 control for delayed reward attribution, outside workbench history.

First run with --training-archive and an empty --output-dir. Then give the
same paths plus --csv to evaluate that frozen control on heavy-load cases.
Keep the P4, features, forecast feedback, actions and optimizer identical.
Only change the reward sequence passed to the PPO advantage calculation.
"""

import argparse
import csv
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src" / "sat_sim"), str(ROOT / "scripts")]

from learning_constellation import Fleet, pressure_rules  # noqa: E402
from learning_joint_policy import JointPolicy  # noqa: E402
from learning_opportunities import OpportunityEnv, curriculum  # noqa: E402
from learning_ppo import PPOController  # noqa: E402
from validate_v5_pressure import read, verify_actions, verify_feedback  # noqa: E402


class AtDelivery(JointPolicy):
    """Wait for the full team ledger, then learn from its unshifted rewards."""

    def train_episode(self, trajectory, last):
        self.pending = trajectory, last

    def settle(self, record):
        trajectory, last = self.pending
        raw = []
        for step, frame in zip(trajectory, record["frames"][1:], strict=True):
            decision, credit, duration, fraction = step
            assert duration == frame["duration_s"]
            assert credit == frame["training_credit"]
            raw.append((decision, frame["reward"], duration, fraction))
        assert math.isclose(math.fsum(x[1] for x in raw), record["score"], abs_tol=1e-9)
        self.pending = None
        super().train_episode(raw, last)


def save(path, obj):
    with path.open("x", encoding="utf8") as file:
        json.dump(obj, file, allow_nan=False)


def train(source, actor, destination):
    seed = source["training_seed"]
    policy = source["policy"]
    steps = source["steps"]
    ctrl = AtDelivery(actor, seed, None, feedback=True)
    assert ctrl.snapshot() == policy["initial_weights"]
    history = policy["curriculum"]
    assert len(history) == 300
    scores = []
    for i, episode in enumerate(history, 1):
        load = pressure_rules.course(i - 1, len(history))
        stage = curriculum(i - 1, len(history))
        assert (episode["seed"], episode["profile"], episode["level"]) == (
            seed + i,
            load,
            stage,
        )
        limits = (
            pressure_rules.constraints(load, steps * 60) if load != "normal" else None
        )
        sim = Fleet(steps, seed + i, stage, pressure=limits)
        try:
            record = sim.rollout(ctrl, training=True, update=i % 6 == 0)
            assert len(sim.case["targets"]) == episode["targets"]
            if i <= 6:  # identical trajectories up to the first gradient step
                assert record["score"] == episode["score"]
                assert record["credit"] == episode["credit"]
                assert len(record["frames"]) - 1 == episode["decisions"]
            ctrl.settle(record)
            scores.append(record["score"])
        finally:
            sim.close()
        if i % 30 == 0:
            print(seed, i, load, flush=True)
    assert not ctrl.batch and ctrl.snapshot() != policy["weights"]
    save(destination, dict(source=source["id"], weights=ctrl.snapshot(), scores=scores))


def evaluate(source, actor, checkpoint, args):
    control = json.loads(checkpoint.read_text(encoding="utf8"))
    assert control["source"] == source["id"] and len(control["scores"]) == 300
    seed = source["training_seed"]
    steps = source["steps"]
    policy = dict(source["policy"], weights=control["weights"])
    ctrl = JointPolicy(actor, seed, policy["weights"], feedback=True)
    with args.csv.open(encoding="utf-8-sig", newline="") as file:
        cases = [
            (r["archive"], int(r["case_seed"]))
            for r in csv.DictReader(file)
            if r["level"] == "heavy" and r["training_archive"] == source["id"]
        ]
    assert cases and len(cases) == len(set(cases))
    for key in sorted({item[0] for item in cases}):
        archive = read(args.archive_dir, key)
        assert archive["policy"] == source["policy"] and archive["pressure"] == "heavy"
        for pair in (archive, *archive["holdouts"]):
            number = pair["seed"]
            cases.remove((key, number))
            sim = Fleet(
                steps,
                number,
                3,
                pressure=pressure_rules.constraints("heavy", 60 * steps),
            )
            try:
                assert dict(sim.case, targets=sim.locals["A"].targets) == pair["case"]
                result = sim.rollout(ctrl)
            finally:
                sim.close()
            for name, member in result["members"].items():
                original = pair["learned"]["members"][name]
                assert member["frames"][0] == original["frames"][0]
                assert all(
                    member[k] == original[k]
                    for k in ("orbit", "targets", "pass_budget")
                )
            branch = dict(case=pair["case"], learned=result)
            verify_feedback(branch, "learned")
            verify_actions(branch, policy)
            save(
                args.output_dir / f"{key}-{number}.json",
                dict(archive=key, seed=number, training_seed=seed, **branch),
            )
        print("Checked", key, flush=True)
    assert not cases and ctrl.snapshot() == policy["weights"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", type=Path, required=True)
    parser.add_argument("--training-archive", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Use a non-optimized interpreter for verification")
    source = read(args.archive_dir, args.training_archive)
    assert source["policy"]["format"] == "v5-cooperative-3"
    args.output_dir.mkdir(exist_ok=True, parents=True)
    target = args.output_dir / (source["id"] + ".json")
    if not args.csv and target.exists():
        raise FileExistsError(target)
    env = OpportunityEnv(source["steps"])
    try:
        p4 = source["policy"]["p4"]["ppo"]
        actor = PPOController(env, source["training_seed"], p4).model.policy
        if args.csv:
            evaluate(source, actor, target, args)
        else:
            train(source, actor, target)
    finally:
        env.close()


if __name__ == "__main__":
    main()
