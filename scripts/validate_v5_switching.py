# 用途为配对比较执行机构切换策略。
# 参数包括复评归档、训练目录与结果路径。
# 输出为交接、调姿与用电差异统计。
"""Strict paired RL-A benchmark from V5 reevaluation ZIPs.

Audit the native trajectories before pooling. Keep different maneuver windows
and wheel profiles in separate tables. Matched timing excludes missed stages,
but the hit rate counts every scheduled slew, including early termination.
"""

import argparse
import hashlib
import json
from collections import defaultdict
from math import atan, degrees, hypot
from pathlib import Path
from statistics import fmean
from zipfile import ZipFile

if __package__:
    from .validate_v5_momentum import audit, check, write_rows
else:
    from validate_v5_momentum import audit, check, write_rows


BRANCHES = ("cmg_projected", "cmg_rla")
COST_BRANCHES = ("cmg_cadence", "cmg_rla", "cmg_cost")
DYNAMIC_BRANCHES = (*COST_BRANCHES, "cmg_dynamic")


def summarize(traces, stages, branches=BRANCHES):
    """Pair by model, case and maneuver, never by the order of successes."""
    index = defaultdict(dict)
    for r in traces:
        key = r["origin"], r["seed"]
        check(r["branch"] not in index[key], "duplicate assessment")
        index[key][r["branch"]] = r
    check(
        index and all(set(x) == set(branches) for x in index.values()),
        "incomplete pair",
    )
    times = defaultdict(dict)
    for leg in stages:
        if leg["kind"] == "slew" and leg["settled_s"] is not None:
            key = leg["origin"], leg["seed"], leg["stage"]
            check(leg["branch"] not in times[key], "duplicate maneuver")
            times[key][leg["branch"]] = leg["settled_s"]
    common = [pair for pair in times.values() if set(pair) == set(branches)]
    full = [p for p in index.values() if not any(r["stopped"] for r in p.values())]
    for branch in branches:
        rows = [p[branch] for p in index.values()]
        count = sum(r["leg_count"] for r in rows)
        passed = sum(r["passed"] for r in rows)
        cost_items = {}
        if branches == DYNAMIC_BRANCHES:
            cost_items.update(
                {
                    k: sum(r[k] for r in rows)
                    for k in (
                        "necessary_count",
                        "partial_count",
                        "low_return_count",
                        "return_count",
                    )
                }
            )
        if branches in (COST_BRANCHES, DYNAMIC_BRANCHES):
            cost_items.update(
                reward_before_cost=fmean(r["score_before_cost"] for r in rows),
                penalty=fmean(r["switch_penalty"] for r in rows),
                switches_per_sequence=fmean(r["switch_count"] for r in rows),
            )
        yield dict(
            branch=branch,
            **cost_items,
            models=len({x[0] for x in index}),
            unique_seeds=len({x[1] for x in index}),
            pairs=len(rows),
            success=sum(r["success"] for r in rows),
            passed=passed,
            scheduled=count,
            percent=100 * passed / count,
            matched_legs=len(common),
            matched_settle_s=fmean(p[branch] for p in common) if common else None,
            stopped=sum(r["stopped"] for r in rows),
            switch_count=sum(r["switch_count"] for r in rows),
            full_pairs=len(full),
            matched_wh=fmean(p[branch]["total_wh"] for p in full) if full else None,
            energy_wh=fmean(r["total_wh"] for r in rows),
            reward=fmean(r["score"] for r in rows),
            max_rpm=max(r["peak_rpm"] for r in rows),
            max_gimbal_rad_s=max(r["gimbal_peak_rad_s"] for r in rows),
            wheel_saturation_s=sum(r["speed_saturated_s"] for r in rows),
            gimbal_overspeed_s=sum(r["gimbal_over_s"] for r in rows),
            raw_frames=sum(r["samples"] for r in rows),
        )


def decision_angle(action):
    # The first action of a new leg sees its new target at the shared
    # boundary. The telemetry at that instant still describes the old one.
    return degrees(4 * atan(hypot(*action["input"][:3]) / 2))


def disagreement_count(run):
    """Apply the fixed rule to the actor's own inputs, before the interlock.

    This is a decision diagnostic, not the outcome of a third simulated run.
    """
    different = 0
    for action in run["actions"]:
        current = run["frames"][round(action["seconds"] / 0.5)]["cmg_active"]
        error = decision_angle(action)
        different += action["request_cmg"] != (error > 5 if current else error >= 25)
    return different


def paired(archives, training_dir=None):
    training = {}
    holdouts = set()
    comparisons = defaultdict(list)
    phases = defaultdict(list)
    events = []
    protocol = None
    for path in archives:
        rows, legs = audit(path, training_dir, strict=True)
        with ZipFile(path) as z:
            d = json.loads(z.read("summary.json"))
            check(
                d.get("policy_source") and d["settings"].get("autonomous_switching"),
                "requires frozen RL-A evaluations only",
            )
            owner = d["policy_source"]
            cost = d["mission"].get("handover_cost")
            branches = (
                DYNAMIC_BRANCHES
                if d["settings"].get("dynamic_cost")
                else COST_BRANCHES
                if cost
                else BRANCHES
            )
            trial = (
                d["settings"],
                d["policy"]["mission"],
                d["policy"]["hyperparameters"],
                d["cmg"],
                d["mission"],
                d["packages"],
            )
            if protocol is None:
                protocol = trial
            check(
                protocol == trial,
                "use the same hardware, windows, targets and training recipe",
            )
            origin = d["training_seed"]
            training[owner] = set(range(origin, origin + 1 + d["policy"]["episodes"]))
            holdouts.update(c["seed"] for c in d["cases"])
            profile = d["wheel_profile"]
            comparisons[profile].extend(rows)
            phases[profile].extend(legs)
            with open(path, "rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
            for row in rows:
                row["sha256"] = digest
                run = json.loads(z.read(f"{row['seed']}/{row['branch']}.json"))
                sampled = row["branch"] != "cmg_projected"
                if cost:
                    row["reference"] = d["reference"]["id"]
                    if cost.get("mode"):
                        row.update(
                            base_points=cost["points"],
                            fixed_reference=d["fixed_reference"]["id"],
                        )
                    else:
                        row["cost_per_switch"] = cost["points"]
                if sampled:
                    row["selector_decisions"] = len(run["actions"])
                    row["same_state_disagreements"] = disagreement_count(run)
                requests = 0
                blocked = 0
                for i, frame in enumerate(run["frames"]):
                    if (
                        i
                        and frame["cmg_requested"]
                        != run["frames"][i - 1]["cmg_requested"]
                    ):
                        requests += 1
                    if frame["cmg_active"] != frame["cmg_requested"]:
                        blocked += 1
                    if not frame["cmg_switch"]:
                        continue
                    action = run["actions"][frame["decision"]]
                    events.append(
                        dict(
                            archive=d["id"],
                            profile=profile,
                            training_seed=origin,
                            seed=row["seed"],
                            branch=row["branch"],
                            stage=frame["stage"],
                            frame=i,
                            choice="CMG" if frame["cmg_active"] else "RW",
                            latest_decision_s=action["seconds"]
                            if sampled
                            else frame["seconds"],
                            decision_error_deg=decision_angle(action)
                            if sampled
                            else frame["measured_error_deg"],
                            effective_s=frame["seconds"],
                            measured_error_deg=frame["measured_error_deg"],
                            true_error_deg=frame["error_deg"],
                            cmg_probability=action.get("cmg_probability"),
                            **(
                                dict(
                                    **{
                                        k: v
                                        for k, v in action.get("handover", {}).items()
                                        if k not in ("stage", "measured_error_deg")
                                    },
                                    handover=action["terms"]["handover"],
                                    cumulative_at_step_end=action["cumulative"],
                                )
                                if cost
                                else {}
                            ),
                        )
                    )
                row.update(request_changes=requests, interlocked_frames=blocked)
    used = set()
    for population in training.values():
        check(
            population.isdisjoint(holdouts),
            "holdout appeared in another model's training",
        )
        check(population.isdisjoint(used), "overlapping training populations")
        used.update(population)
    summary = [
        dict(profile=p, **r)
        for p, rows in comparisons.items()
        for r in summarize(rows, phases[p], branches)
    ]
    return (
        summary,
        [r for group in comparisons.values() for r in group],
        [r for group in phases.values() for r in group],
        events,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument("--training-dir", type=Path)
    parser.add_argument(
        "--output", type=Path, help="Output folder for summary, runs, stages, switches"
    )
    args = parser.parse_args()
    tables = paired(args.archives, args.training_dir)
    if args.output:
        args.output.mkdir(exist_ok=True, parents=True)
        for stem, table in zip(
            ("summary", "runs", "stages", "switches"), tables, strict=True
        ):
            path = args.output / (stem + ".csv")
            if table:
                write_rows(path, table)
            else:
                # An all-wheel assessment has no transitions.
                path.write_text("", encoding="utf-8")
    print(json.dumps(tables[0], indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
