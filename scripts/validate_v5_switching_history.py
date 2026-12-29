# 用途为对照三策略实验与历史执行机构选择轨迹。
# 参数包括复评归档、历史清单和对照目录。
# 输出为跨实验匹配与逐帧一致性结果。
"""Check the three-arm RL-A study against earlier frozen traces.

The original CSV identifies the exact previous ZIP per sample. In particular,
a new ten-case batch may span two older batches. Read all data from disk,
without using the service or the training implementation.
"""

import argparse
import csv
import hashlib
import json
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from statistics import fmean
from zipfile import ZipFile

if __package__:
    from .validate_v5_momentum import check, near, write_rows
    from .validate_v5_switching import paired
else:
    from validate_v5_momentum import check, near, write_rows
    from validate_v5_switching import paired


@lru_cache(maxsize=128)
def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def compare_trace(run, prior):
    """Only a cost term and the scores it changes may differ."""
    check(run["seed"] == prior["seed"], "wrong reference case")
    check(run["frames"] == prior["frames"], "reference raw frames changed")
    cumulative = 0.0
    for action, original in zip(run["actions"], prior["actions"], strict=True):
        fixed = action.copy()
        fixed["terms"] = action["terms"].copy()
        increment = fixed["terms"].pop("handover")
        cumulative += increment
        near("rescored reward", fixed.pop("reward"), original["reward"] + increment)
        near(
            "rescored total",
            fixed.pop("cumulative"),
            original["cumulative"] + cumulative,
            1e-7,
        )
        check(
            fixed
            == {k: v for k, v in original.items() if k not in ("reward", "cumulative")},
            "reference action changed",
        )


def validate_prior(meta, previous_dir, controls_dir, d, runs):
    """Match the saved old actor flight and the previous same-rate threshold run."""
    name = meta["archive"]
    check(re.fullmatch("[a-f0-9]{32}", name), "invalid prior ID")
    baseline = previous_dir / (name + ".zip")
    check(digest(baseline) == meta["sha256"], "wrong prior archive SHA-256")
    owner = d["reference"]["id"]
    check(meta["training_archive"] == owner, "wrong prior model")
    check(
        digest(previous_dir / (owner + ".zip")) == meta["training_sha256"],
        "wrong prior training SHA-256",
    )
    seed = meta["seed"]
    with ZipFile(baseline) as z:
        previous = json.loads(z.read("summary.json"))
        check(
            previous["id"] == name
            and previous["policy_source"] == owner
            and previous["policy"] == d["reference"]["policy"],
            "prior policy",
        )
        check(
            previous["mission"]
            == {k: v for k, v in d["mission"].items() if k != "handover_cost"}
            and previous["cmg"] == d["cmg"]
            and previous["packages"] == d["packages"]
            and previous["wheel_profile"] == d["wheel_profile"],
            "prior mission",
        )
        compare_trace(runs["cmg_rla"], json.loads(z.read(f"{seed}/cmg_rla.json")))
    if controls_dir is not None:
        choices = sorted(controls_dir.rglob(name + "-controls.zip"))
        check(choices, "missing sampled threshold ZIP " + name)
        with ZipFile(choices[0]) as z:
            source = json.loads(z.read("source.json"))
            check(
                source["archive"] == name
                and source["sha256"] == meta["sha256"]
                and source["mission"] == previous["mission"],
                "threshold provenance",
            )
            compare_trace(
                runs["cmg_cadence"], json.loads(z.read(f"{seed}/rule_4s.json"))
            )
    previous_metrics = (("cmg_cadence", "rule_4s"), ("cmg_rla", "rla"))
    for k, label in previous_metrics:
        for metric in ("passed", "switch_count", "settle_mean_s", "total_wh", "score"):
            key = label + "_" + metric
            now = runs[k]
            value = (
                now["actions"][-1]["cumulative"]
                - sum(a["terms"]["handover"] for a in now["actions"])
                if metric == "score"
                else next(c for c in d["cases"] if c["seed"] == int(seed))[k][metric]
            )
            near(
                "previous " + key, value, float(meta[key]) if meta[key] else None, 1e-7
            )


def key(profile, training_seed, seed, duration_s, leg_count):
    return profile, int(training_seed), int(seed), float(duration_s), int(leg_count)


def previous_study(manifest):
    prior = {}
    with manifest.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            k = key(
                r["profile"], r["training_seed"], r["seed"], r["period_s"], r["legs"]
            )
            check(k not in prior, "duplicate previous sample")
            prior[k] = r
    return prior


def records(archives, previous_dir, controls_dir, prior):
    seen = set()
    for path in archives:
        with ZipFile(path) as z:
            d = json.loads(z.read("summary.json"))
            m = d["mission"]
            check(
                d.get("policy_source") and m.get("handover_cost"),
                "expected a frozen cost study",
            )
            for case in d["cases"]:
                seed = case["seed"]
                k = key(
                    d["wheel_profile"],
                    d["training_seed"],
                    seed,
                    m["duration_s"],
                    case["cmg_cost"]["leg_count"],
                )
                check(k not in seen and k in prior, "unmatched experiment " + str(k))
                seen.add(k)
                meta = prior[k]
                names = {
                    "rule": "cmg_cadence",
                    "original": "cmg_rla",
                    "cost": "cmg_cost",
                }
                runs = {
                    b: json.loads(z.read(f"{seed}/{b}.json")) for b in names.values()
                }
                validate_prior(meta, previous_dir, controls_dir, d, runs)
                for arm in ("cmg_rla", "cmg_cadence"):
                    here, other = runs["cmg_cost"], runs[arm]
                    prefix = next(
                        (
                            j * 8 + 1
                            for j, (a, b) in enumerate(
                                zip(here["actions"], other["actions"])
                            )
                            if a["request_cmg"] != b["request_cmg"]
                        ),
                        min(len(here["frames"]), len(other["frames"])),
                    )
                    check(
                        here["frames"][:prefix] == other["frames"][:prefix],
                        "state mismatch before first request difference",
                    )
                ref = d["policy_source"]
                record = dict(
                    test=meta["test"],
                    profile=k[0],
                    training_seed=k[1],
                    seed=seed,
                    duration_s=m["duration_s"],
                    legs=k[-1],
                    handover_cost=m["handover_cost"]["points"],
                    training_archive=ref,
                    training_sha256=digest(previous_dir / (ref + ".zip")),
                    archive=d["id"],
                    sha256=digest(path),
                    previous=meta["archive"],
                    previous_rule_frames_checked=controls_dir is not None,
                    previous_actor_frames_checked=True,
                )
                common = [
                    j
                    for j, leg in enumerate(m["timeline"])
                    if leg["kind"] == "slew"
                    and all(
                        j < len(case[b]["legs"])
                        and case[b]["legs"][j]["settled_s"] is not None
                        for b in names.values()
                    )
                ]
                record["common_legs"] = len(common)
                for label, b in names.items():
                    summary = case[b]
                    events = [f for f in runs[b]["frames"] if f["cmg_switch"]]
                    record[label + "_frames"] = len(runs[b]["frames"])
                    record[label + "_matched_s"] = (
                        fmean(summary["legs"][j]["settled_s"] for j in common)
                        if common
                        else None
                    )
                    record[label + "_switches"] = " | ".join(
                        ("CMG" if f["cmg_active"] else "RW") + f"@{f['seconds']:g}"
                        for f in events
                    )
                    for field in (
                        "passed",
                        "switch_count",
                        "total_wh",
                        "score_before_cost",
                        "switch_penalty",
                        "score",
                    ):
                        record[label + "_" + field] = summary[field]
                yield record


def compare(archives, previous_dir, controls_dir, manifest):
    prior = previous_study(manifest)
    groups = defaultdict(list)
    owners = {}
    protocol = None
    holdouts = set()
    for path in archives:
        with ZipFile(path) as z:
            d = json.loads(z.read("summary.json"))
        # Only evaluation targets, wheel profiles and windows may differ
        # across groups. In particular, do not pool different fee settings.
        recipe = (
            d["settings"],
            d["policy"]["mission"],
            d["policy"]["hyperparameters"],
            d["cmg"],
            d["packages"],
        )
        if protocol is None:
            protocol = recipe
        check(protocol == recipe, "training recipe changed across evaluation groups")
        groups[json.dumps(d["mission"], sort_keys=True)].append(path)
        first = d["training_seed"]
        end = first + d["policy"]["episodes"]
        identity = (d["policy_source"], d["policy"]["mission"], d["settings"])
        check(
            first not in owners or owners[first] == (end, identity),
            "training seed changed model",
        )
        owners[first] = (end, identity)
        holdouts.update(c["seed"] for c in d["cases"])
    taken = set(holdouts)
    for first, (end, _) in owners.items():
        population = set(range(first, end + 1))
        check(not population.intersection(taken), "training overlap or leakage")
        taken.update(population)
    # Independent replay validates both PPO heads, raw measurements, motor
    # work, protection, dwell qualification and every individual score term.
    for spec, paths in groups.items():
        mission = json.loads(spec)
        stats, *_ = paired(paths, previous_dir)
        for row in stats:
            row.update(
                duration_s=mission["duration_s"],
                leg_s=mission["leg_steps"] * mission["period_s"],
                targets_deg=mission["targets_deg"],
                points_per_switch=mission["handover_cost"]["points"],
            )
            print(json.dumps(row, allow_nan=False), flush=True)
    return list(records(archives, previous_dir, controls_dir, prior))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument(
        "--previous-dir",
        type=Path,
        required=True,
        help="Both versions' training ZIPs and original reevaluation ZIPs",
    )
    parser.add_argument(
        "--controls-dir",
        type=Path,
        help="Optional earlier *-controls.zip files for full 4 s trace comparison",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "docs"
        / "engineering"
        / "learning-v5-switching.csv",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--require-all",
        action="store_true",
        help="Require every sample from the previous study",
    )
    args = parser.parse_args()
    rows = compare(args.archives, args.previous_dir, args.controls_dir, args.manifest)
    if args.require_all:
        check(
            len(rows) == len(previous_study(args.manifest)),
            "incomplete historical study",
        )
    write_rows(args.output, rows)
    print("Verified", len(rows), "matched cases", flush=True)


if __name__ == "__main__":
    main()
