# 用途为检验过站剩余容量反馈对冻结策略的作用。
# 参数包括样本表和归档目录。
# 输出为反馈开关复算与配对统计。
"""Measure the effect of online contact residuals, keeping all weights frozen.

Run with V5 Python. Recreate high-pressure cases from the local feedback
archives, and do not modify the workbench history. This intervention tests
inference, not what would happen if the policies were trained differently.
"""

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src" / "sat_sim"), str(ROOT / "scripts")]

from learning_constellation import Fleet  # noqa: E402
from learning_joint_policy import JointPolicy  # noqa: E402
from learning_opportunities import OpportunityEnv  # noqa: E402
from learning_ppo import PPOController  # noqa: E402
from learning_pressure import constraints  # noqa: E402
from validate_v5_pressure import read, verify_actions, verify_feedback  # noqa: E402


class ZeroResidual(JointPolicy):
    """Preserve the radio estimate and settlement. Do not use past errors."""

    def choose(self, fleet, training):
        assert not training
        fleet.tracker.bias = 0.0
        return super().choose(fleet, training)


def evaluate(data, raw_dir=None):
    policy = data["policy"]
    assert policy["format"] == "v5-cooperative-3"
    assert data["pressure"] == "heavy"
    horizon = data["steps"]
    env = OpportunityEnv(horizon)
    try:
        actor = PPOController(env, data["training_seed"], policy["p4"]["ppo"])
        ctrl = ZeroResidual(
            actor.model.policy, data["training_seed"], policy["weights"], feedback=True
        )
        for pair in [data, *data["holdouts"]]:
            flips = []
            verify_actions(pair, policy, flips=flips)
            sim = Fleet(
                horizon, pair["seed"], 3, pressure=constraints("heavy", 60 * horizon)
            )
            try:
                assert dict(sim.case, targets=sim.locals["A"].targets) == pair["case"]
                branch = sim.rollout(ctrl)
            finally:
                sim.close()
            verify_feedback(
                dict(case=pair["case"], sim=branch), "sim", apply_correction=False
            )
            actual = pair["learned"]
            first = flips[0][0] if flips else len(actual["frames"])
            for name, member in branch["members"].items():
                original = actual["members"][name]
                assert all(
                    member[k] == original[k]
                    for k in ("orbit", "targets", "pass_budget")
                )
                assert member["frames"][:first] == original["frames"][:first]
                if not flips:
                    assert member["frames"] == original["frames"]
            if flips:
                assert branch["frames"][first]["decision"]["pair"] == flips[0][1]
            else:
                assert branch["score"] == actual["score"]
            result = dict(
                archive=data["id"],
                training_seed=data["training_seed"],
                case_seed=pair["seed"],
                fixed_state_flips=len(flips),
                first_change_s=actual["frames"][first - 1]["seconds"] if flips else "",
            )
            for prefix, run in (("feedback", actual), ("zero", branch)):
                final = run["frames"][-1]
                high = {v["id"] for v in pair["case"]["targets"] if v["value"] == 6}
                result.update(
                    {
                        prefix + "_" + k: v
                        for k, v in dict(
                            done=len(final["completed"]),
                            high=len(high.intersection(final["completed"])),
                            tx_mbit=final["total_downlinked_mbit"],
                            backlog_mbit=final["storage_mbit"],
                            A_soc=run["members"]["A"]["frames"][-1]["soc"],
                            B_soc=run["members"]["B"]["frames"][-1]["soc"],
                            score=run["score"],
                        ).items()
                    }
                )
            if raw_dir:
                path = raw_dir / f"{data['id']}-{pair['seed']}.json"
                with path.open("x", encoding="utf8") as file:
                    json.dump(
                        dict(row=result, case=pair["case"], without_residual=branch),
                        file,
                        allow_nan=False,
                    )
            yield result
    finally:
        env.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--csv",
        type=Path,
        default=ROOT / "docs/engineering/learning-v5-p51-feedback.csv",
    )
    parser.add_argument("--archive-dir", type=Path, required=True)
    parser.add_argument("--raw-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Use a non-optimized interpreter for verification")
    with args.csv.open(encoding="utf-8-sig", newline="") as f:
        expected = Counter(
            (r["archive"], int(r["case_seed"]))
            for r in csv.DictReader(f)
            if r["level"] == "heavy"
        )
    if not expected or any(n != 1 for n in expected.values()):
        raise ValueError("Need unique heavy-load cases")
    if args.raw_dir:
        args.raw_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for key in sorted({k for k, _ in expected}):
        rows.extend(evaluate(read(args.archive_dir, key), args.raw_dir))
        print(key, len(rows), flush=True)
    assert Counter((r["archive"], r["case_seed"]) for r in rows) == expected
    with args.output.open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(
        "Score changes",
        sum(abs(r["feedback_score"] - r["zero_score"]) > 1e-9 for r in rows),
    )


if __name__ == "__main__":
    main()
