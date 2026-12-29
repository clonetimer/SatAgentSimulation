# 用途为将动态切换代价复评与固定代价实验逐帧配对。
# 参数包括归档根目录和历史样本索引。
# 输出为控制结果对比和切换事件明细。
"""Match four-arm RL-A holdouts to the exact fixed-price study, including native frames."""

import argparse
import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import fmean
from zipfile import ZipFile

if __package__:
    from .validate_v5_momentum import check, near, write_rows
    from .validate_v5_switching import DYNAMIC_BRANCHES, paired
    from .validate_v5_switching_history import digest, key
else:
    from validate_v5_momentum import check, near, write_rows
    from validate_v5_switching import DYNAMIC_BRANCHES, paired
    from validate_v5_switching_history import digest, key


def compare_trace(run, prior):
    """No numerical tolerance for the three reference trajectories or decisions."""
    check(
        run["seed"] == prior["seed"] and run["strategy"] == prior["strategy"],
        "reference identity",
    )
    check(run["frames"] == prior["frames"], "reference raw frames changed")
    difference = 0.0
    for a, b in zip(run["actions"], prior["actions"], strict=True):
        change = a["terms"]["handover"] - b["terms"]["handover"]
        difference += change
        near("re-priced step", a["reward"], b["reward"] + change)
        near("re-priced return", a["cumulative"], b["cumulative"] + difference, 1e-7)
        # Exclude only new attribution, pricing and the derived scores.
        restored = {k: v for k, v in a.items() if k != "handover"}
        restored.update(
            terms=dict(a["terms"], handover=b["terms"]["handover"]),
            reward=b["reward"],
            cumulative=b["cumulative"],
        )
        check(restored == b, "reference decisions or base reward changed")


def read_manifest(path):
    table = {}
    with path.open(encoding="utf-8-sig", newline="") as src:
        for row in csv.DictReader(src):
            k = key(
                row["profile"],
                row["training_seed"],
                row["seed"],
                row["duration_s"],
                row["legs"],
            )
            check(k not in table, "duplicate row in prior study")
            table[k] = row
    return table


def index_study(paths):
    groups = defaultdict(list)
    training = {}
    seeds = set()
    recipe = None
    for p in paths:
        with ZipFile(p) as z:
            d = json.loads(z.read("summary.json"))
        check(
            d.get("policy_source") and d["settings"].get("dynamic_cost"),
            "holdouts required",
        )
        settings = (
            d["policy"]["mission"],
            d["settings"],
            d["policy"]["hyperparameters"],
            d["cmg"],
            d["packages"],
        )
        if recipe is None:
            recipe = settings
        check(settings == recipe, "same training settings required")
        m = d["mission"]
        groups[json.dumps(m, sort_keys=True)].append(p)
        seeds.update(c["seed"] for c in d["cases"])
        start = d["training_seed"]
        record = (d["policy_source"], d["settings"]["episodes"])
        check(
            start not in training or training[start] == record,
            "one checkpoint per training seed",
        )
        training[start] = record
    for start, (_, n) in training.items():
        block = range(start, start + n + 1)
        check(seeds.isdisjoint(block), "training population overlaps another seed set")
        seeds.update(block)
    return groups


def checked_path(root, ident, sha):
    check(re.fullmatch("[0-9a-f]{32}", ident), "invalid archive id")
    path = root / (ident + ".zip")
    check(digest(path) == sha, "prior archive hash changed")
    return path


def comparison(p, root, prior):
    with ZipFile(p) as z:
        d = json.loads(z.read("summary.json"))
        owner = d["policy_source"]
        check(re.fullmatch("[0-9a-f]{32}", owner), "bad training id")
        m = d["mission"]
        for case in d["cases"]:
            seed = case["seed"]
            k = key(
                d["wheel_profile"],
                d["training_seed"],
                seed,
                m["duration_s"],
                case["cmg_dynamic"]["leg_count"],
            )
            check(k in prior, "missing or repeated holdout " + str(k))
            record = prior.pop(k)
            old = checked_path(root, record["archive"], record["sha256"])
            checked_path(root, record["training_archive"], record["training_sha256"])
            with ZipFile(old) as other:
                earlier = json.loads(other.read("summary.json"))
                fixed = d["fixed_reference"]
                check(
                    earlier["id"] == record["archive"]
                    and earlier["policy_source"]
                    == fixed["id"]
                    == record["training_archive"]
                    and all(
                        earlier[a] == fixed[a]
                        for a in ("policy", "training", "training_handovers")
                    )
                    and earlier["reference"] == d["reference"]
                    and earlier["settings"]
                    == {n: v for n, v in d["settings"].items() if n != "dynamic_cost"}
                    and all(
                        earlier[n] == d[n]
                        for n in ("cmg", "packages", "wheel_profile", "training_seed")
                    )
                    and earlier["mission"]
                    == dict(m, handover_cost=earlier["mission"]["handover_cost"])
                    and earlier["mission"]["handover_cost"]["points"]
                    == m["handover_cost"]["points"],
                    "different physical case or frozen model",
                )
                out = dict(
                    test=record["test"],
                    profile=k[0],
                    training_seed=k[1],
                    seed=seed,
                    duration_s=m["duration_s"],
                    legs=k[-1],
                    training_archive=owner,
                    training_sha256=digest(root / (owner + ".zip")),
                    archive=d["id"],
                    sha256=digest(p),
                    previous=earlier["id"],
                    previous_sha256=record["sha256"],
                )
                common = set.intersection(
                    *(
                        {
                            leg["stage"]
                            for leg in case[b]["legs"]
                            if leg["kind"] == "slew" and leg["settled_s"] is not None
                        }
                        for b in DYNAMIC_BRANCHES
                    )
                )
                out.update(common_legs=len(common))
                for b in DYNAMIC_BRANCHES:
                    name = f"{seed}/{b}.json"
                    run = json.loads(z.read(name))
                    if b != "cmg_dynamic":
                        compare_trace(run, json.loads(other.read(name)))
                    summary = case[b]
                    prefix = b[4:] + "_"
                    out[prefix + "frames"] = len(run["frames"])
                    out[prefix + "matched_s"] = (
                        fmean(
                            leg["settled_s"]
                            for leg in summary["legs"]
                            if leg["stage"] in common
                        )
                        if common
                        else None
                    )
                    out[prefix + "switches"] = " | ".join(
                        f"{'CMG' if f['cmg_active'] else 'RW'}@{f['seconds']:g}"
                        for f in run["frames"]
                        if f["cmg_switch"]
                    )
                    # Count the idle consumption on both sides of a handover.
                    near(
                        "total actuator energy",
                        summary["total_wh"],
                        sum(summary[f] for f in ("energy_wh", "cmg_wh", "coil_wh")),
                    )
                    out[prefix + "wheel_wh"] = summary["energy_wh"]
                    for field in (
                        "passed",
                        "switch_count",
                        "return_count",
                        "necessary_count",
                        "partial_count",
                        "low_return_count",
                        "cmg_wh",
                        "coil_wh",
                        "total_wh",
                        "score_before_cost",
                        "switch_penalty",
                        "score",
                    ):
                        out[prefix + field] = summary[field]
                yield out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument(
        "--root",
        type=Path,
        required=True,
        help="directory containing this study and the previous ZIPs",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "docs/engineering/learning-v5-switching-cost.csv",
    )
    parser.add_argument("--require-all", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--events", type=Path)
    args = parser.parse_args()
    prior = read_manifest(args.manifest)
    rows = []
    grants = []
    for desc, group in index_study(args.archives).items():
        summary, _, _, events = paired(group, args.root)
        for p in group:
            rows.extend(comparison(p, args.root, prior))
        grants.extend(events)
        m = json.loads(desc)
        for r in summary:
            print(
                json.dumps(
                    dict(**r, duration_s=m["duration_s"], targets=m["targets_deg"]),
                    allow_nan=False,
                ),
                flush=True,
            )
    check(not args.require_all or not prior, "incomplete case matrix")
    write_rows(args.output, rows)
    if args.events:
        write_rows(args.events, grants)


if __name__ == "__main__":
    main()
