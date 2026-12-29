# 用途为复核冻结姿控策略的积分步长和固定反馈敏感性。
# 参数包括策略归档与结果路径。
# 输出为多组步长及反馈对比。
"""Supplementary step-size and fixed-feedback checks for frozen V5 policies.

Run in the same isolated BSK-RL environment as the original evaluation. Takes
exported *independent* batches that share a mission and a set of case seeds.
The first twelve training cases of the lowest training seed are the sole tuning
set. No independent case is used for picking the controller.
"""

import argparse
import json
import sys
from pathlib import Path
from statistics import mean

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "sat_sim"))
from learning_attitude import SlewEnv, core, frozen_actor  # noqa: E402


METRICS = (
    "score",
    "settled_s",
    "mean_error_deg",
    "tail_rms_deg",
    "torque_rms_nm",
    "torque_peak_nm",
    "energy_wh",
)


def compact(run):
    return {k: run[k] for k in METRICS}


def summary(rows):
    n = sum(r["settled_s"] is not None for r in rows)
    metrics = {
        key: mean(r[key] for r in rows if r[key] is not None)
        for key in METRICS
        if n or key != "settled_s"
    }
    return dict(total=len(rows), settled=n, **metrics)


def load(paths):
    scenarios = {}
    policies = {}
    for path in paths:
        item = json.loads(path.read_text(encoding="utf-8-sig"))
        if not item.get("policy_source") or item["task"] != "attitude":
            raise ValueError("Expected only independent attitude archives")
        policy = item["policy"]
        origin = item["training_seed"]
        if (
            policies.setdefault(origin, policy) != policy
            or policy["mission"] != item["mission"]
        ):
            raise ValueError("Different policy or mission for one training seed")
        cases = scenarios.setdefault(origin, {})
        for sample in [item, *item["holdouts"]]:
            i = sample["seed"]
            if i in cases:
                raise ValueError("Repeated case")
            cases[i] = sample
    first = min(policies)
    seeds = sorted(scenarios[first])
    m = policies[first]["mission"]
    for origin, p in policies.items():
        if p["mission"] != m or sorted(scenarios[origin]) != seeds:
            raise ValueError(
                "Training runs must have the same target, duration and case set"
            )
        if p["episodes"] < 12 or any(
            origin <= s <= origin + p["episodes"] or origin + 1001 <= s <= origin + 1009
            for s in seeds
        ):
            raise ValueError(
                "At least 12 training cases and a separate holdout are required"
            )
    return m, seeds, policies, scenarios


def benchmark(paths):
    mission, seeds, policies, cases = load(paths)
    target, steps = mission["target_deg"], mission["steps"]
    first = min(policies)
    rows = []

    def tuned_pair(a, b):
        return lambda _state: (a, b)

    env = SlewEnv(target, steps, first)
    try:
        grid = []
        for a in (-0.5, 0, 0.25, 0.5, 0.75, 1):
            for b in (-1, -0.5, 0, 0.5):
                controller = tuned_pair(a, b)
                # Deterministic rewards, no validation-based stopping or selection.
                score = mean(
                    env.rollout(s, controller)["score"]
                    for s in range(first + 1, first + 13)
                )
                grid.append((score, a, b))
        _, a, b = max(grid, key=lambda r: r[0])
        runs = [compact(env.rollout(s, tuned_pair(a, b))) for s in seeds]
        rows.append(
            dict(
                controller="retuned",
                dt=0.5,
                K=core.gains([a, b])[0],
                P=core.gains([a, b])[1],
                **summary(runs),
            )
        )
    finally:
        env.close()
    for dt in (0.5, 0.25, 0.125):
        env = SlewEnv(target, steps, first, dt=dt)
        try:
            actors = {k: frozen_actor(policies[k]) for k in sorted(policies)}
            for label, actor in (("stock", None), *actors.items()):
                sample = []
                for s in seeds:
                    run = env.rollout(s, actor)
                    if dt == 0.5:
                        archived = (
                            [cases[k][s]["baseline"] for k in cases]
                            if actor is None
                            else [cases[label][s]["learned"]]
                        )
                        if any(old != run for old in archived):
                            raise ValueError(
                                f"Native reproduction mismatch: {label}, seed {s}"
                            )
                    sample.append(compact(run))
                rows.append(dict(controller=label, dt=dt, **summary(sample)))
        finally:
            env.close()
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(benchmark(args.archives), indent=2, allow_nan=False)
    if args.output:
        args.output.write_text(report + "\n", encoding="utf8")
    print(report)
