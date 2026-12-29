# 用途为把飞轮功耗实验与早期四策略实验配对。
# 参数包括归档根目录和历史实验清单。
# 输出为同工况控制结果对比表。
"""Pair the wheel-work RL-A study to the preceding four-arm RL-A experiment.

Run validate_v5_autonomy.py first. This complementary check requires the
archived ZIPs in learning-v5-switching-benefit.csv. A control frame must
be identical in every historically recorded field. Re-price the previous
policy on the current reward before comparing it to the new PPO.
"""

import argparse
import json
import math
from pathlib import Path
from zipfile import ZipFile

if __package__:
    from .validate_v5_momentum import check, near, write_rows
    from .validate_v5_switching_benefit import checked_path, read_manifest, digest, key
else:
    from validate_v5_momentum import check, near, write_rows
    from validate_v5_switching_benefit import checked_path, read_manifest, digest, key

PREVIOUS = (
    Path(__file__).resolve().parents[1]
    / "docs/engineering/learning-v5-switching-benefit.csv"
)


def same_control(old, new):
    check(old["seed"] == new["seed"], "seed changed")
    for original, frame in zip(old["frames"], new["frames"], strict=True):
        check(
            all(k in frame and frame[k] == v for k, v in original.items()),
            "fixed threshold frame differs at " + str(frame["seconds"]),
        )
    delta = 0.0
    for action, revised in zip(old["actions"], new["actions"], strict=True):
        for k, v in action.items():
            if k not in {"terms", "reward", "cumulative"}:
                check(k in revised and revised[k] == v, "changed control " + k)
        terms = revised["terms"].copy()
        amount = terms.pop("wheel_work")
        check(terms == action["terms"], "base reward changed")
        delta += amount
        near("step repricing", action["reward"] + amount, revised["reward"])
        near(
            "cumulative repricing",
            action["cumulative"] + delta,
            revised["cumulative"],
            1e-7,
        )


def extract(trace, metrics, old):
    frames = trace["frames"]
    work = [sum(f["wheel_w"]) for f in frames[1:]]
    energy = (
        sum(sum(f["wheel_w"]) + f["coil_w"] + f["cmg_w"] for f in frames[1:]) / 7200
    )
    near("integrated load", energy, metrics["total_wh"])
    events = [f["seconds"] for f in frames if f["cmg_switch"]]
    check(len(events) == metrics["switch_count"], "handover count")
    cost = score = 0.0
    for j, action in enumerate(trace["actions"]):
        active = max(0.0, sum(work[j * 8 : j * 8 + 8]) * 0.5 - 4.8)
        price = -0.45 * max(0.0, 0.012 * active + action["terms"]["energy"])
        if not old:
            near("wheel cost", price, action["terms"]["wheel_work"])
        cost += price
        score += action["reward"]
    near("native score", score, metrics["score"], 1e-7)
    return dict(
        wh=energy,
        high_wh=sum(w for w in work if w > 40) / 7200,
        switches=len(events),
        events=" ".join(map(str, events)),
        passed=metrics["passed"],
        low_returns=metrics["low_return_count"],
        wheel_cost=cost,
        work_score=score + cost if old else score,
    )


def compare(path, root, prior):
    with ZipFile(path) as z:
        report = json.loads(z.read("summary.json"))
        check(report["stage"] == "A" and report["policy_source"], "RL-A holdouts only")
        s = report["settings"]
        for trial in report["cases"]:
            n = trial["seed"]
            size = len(s["targets_deg"])
            case = key(
                s["profile"], report["training_seed"], n, s["window_s"] * size, size
            )
            check(case in prior, "missing or duplicate " + str(case))
            entry = prior.pop(case)
            previous = checked_path(root, entry["archive"], entry["sha256"])
            with ZipFile(previous) as original:
                baseline = json.loads(original.read("summary.json"))
                check(
                    baseline["id"] == entry["archive"]
                    and baseline["mission"]["targets_deg"] == s["targets_deg"]
                    and baseline["training_seed"] == report["training_seed"],
                    "different experiment",
                )
                row = next(c for c in baseline["cases"] if c["seed"] == n)
                ref = json.loads(original.read(f"{n}/cmg_cadence.json"))
                ctrl = json.loads(z.read(f"{n}/rule.json"))
                same_control(ref, ctrl)
                out = dict(
                    test=entry["test"],
                    profile=case[0],
                    duration_s=case[3],
                    training_archive=report["policy_source"],
                    training_seed=case[1],
                    seed=n,
                    legs=size,
                    previous=baseline["id"],
                    archive=report["id"],
                    sha256=digest(path),
                    control_frames=len(ctrl["frames"]),
                    control_decisions=len(ctrl["actions"]),
                )
                matched = []
                arms = {}
                for arm in (
                    "cmg_cadence",
                    "cmg_rla",
                    "cmg_cost",
                    "cmg_dynamic",
                    "prior",
                    "ppo",
                ):
                    old = arm.startswith("cmg_")
                    qual = arm.removeprefix("cmg_")
                    source = original if old else z
                    t = json.loads(source.read(f"{n}/{arm}.json"))
                    stats = (row if old else trial)[arm]
                    first = t["frames"][0]
                    for name in [
                        "sigma_bn",
                        "omega_rad_s",
                        "wheel_rad_s",
                        "position_m",
                        "soc",
                    ]:
                        check(
                            first[name] == ref["frames"][0][name],
                            "unequal initial conditions",
                        )
                    values = extract(t, stats, old)
                    out.update({qual + "_" + k: v for k, v in values.items()})
                    arms[qual] = stats["legs"]
                for i in range(size):
                    if all(v[i]["settled_s"] is not None for v in arms.values()):
                        matched.append(i)
                out["matched"] = len(matched)
                for name, legs in arms.items():
                    out[name + "_matched_s"] = (
                        math.fsum(legs[j]["settled_s"] for j in matched) / len(matched)
                        if matched
                        else None
                    )
                yield out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=PREVIOUS)
    parser.add_argument("--require-all", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prior = read_manifest(args.manifest)
    rows = []
    for archive in args.archives:
        rows.extend(compare(archive, args.root, prior))
        print(archive.stem, len(rows), "paired", flush=True)
    check(not args.require_all or not prior, "unpaired rows")
    print(sum(r["control_frames"] for r in rows), "identical reference frames")
    write_rows(args.output, rows)


if __name__ == "__main__":
    main()
