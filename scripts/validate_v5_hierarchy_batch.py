# 用途为配对核验整星分层试验及独立样本。
# 参数包括归档目录、基准清单和复评索引。
# 输出为试验样本与分组统计。
"""Reproduce the matched RL-F pilot and 60 cases using local V5 archives.

Validate the complete two data sets by digest, re-integrate all three new
arms, and compare both reference traces byte-for-byte to the former study.
No server, RL runtime, simulator or training run is required.
"""

import argparse
import csv
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from statistics import fmean
from zipfile import ZipFile

if __package__:
    from . import validate_v5_autonomy as audit
else:
    import validate_v5_autonomy as audit

DOCS = Path(__file__).resolve().parents[1] / "docs" / "engineering"
PILOT = (6105, -2, 562032)
ARMS = ("rule", "ppo", "hierarchy")
check = audit.check


def table(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def paired(rows, arms=ARMS):
    """The unit of analysis includes training seed and delta, not seed alone."""

    def key(r):
        return r["training_seed"], r["delta_km"], r["seed"]

    wanted = {key(r) for r in rows}
    check(
        len(rows) == len(wanted) * len(arms)
        and all({key(r) for r in rows if r["arm"] == arm} == wanted for arm in arms),
        "incomplete paired comparison",
    )
    return wanted


def groups(rows, arms=ARMS):
    keys = paired(rows, arms)
    common = keys - {
        (r["training_seed"], r["delta_km"], r["seed"]) for r in rows if not r["success"]
    }
    for label, column in (
        ("all", None),
        ("common_success", None),
        ("training", "training_seed"),
        ("delta", "delta_km"),
    ):
        for value in sorted({r[column] for r in rows}) if column else [""]:
            for arm in arms:
                subset = [
                    r
                    for r in rows
                    if r["arm"] == arm
                    and (not column or r[column] == value)
                    and (
                        label != "common_success"
                        or (r["training_seed"], r["delta_km"], r["seed"]) in common
                    )
                ]
                if not subset:
                    continue
                metrics = (
                    "axis_error_m",
                    "ecc_amplitude_m",
                    "fuel_used_g",
                    "burn_s",
                    "slew_s",
                    "attitude_wh",
                    "score",
                )
                if "joint" in arms:
                    metrics += ("solar_wh", "net_wh", "final_soc")
                yield dict(
                    group=label,
                    value=value,
                    arm=arm,
                    n=len(subset),
                    success=sum(r["success"] for r in subset),
                    delivered=sum(r["full_deliveries"] for r in subset),
                    requested=len(subset) * 3,
                    **{k: fmean(r[k] for r in subset) for k in metrics},
                    worst_axis_m=max(r["axis_error_m"] for r in subset),
                    worst_ae_m=max(r["ecc_amplitude_m"] for r in subset),
                    min_soc=min(r["min_soc"] for r in subset),
                )


def check_pilot(path, team):
    """Check the historical 280 s state as well as the new, earlier divergence."""
    with ZipFile(path) as z:
        ppo, hier = (json.loads(z.read(f"{PILOT[2]}/{arm}.json")) for arm in ARMS[1:])
    e = audit.task.actor(team["E"]["actor"], "E")
    old = ppo["actions"][7]
    check(
        old["seconds"] == 280
        and old["choice"] == [4]
        and e(old["observation"][:13]) == [0],
        "old-state E vs F",
    )
    for i in range(200, 320, 40):
        v = hier["actions"][i // 40]["arbitration"]
        check(
            (v["mission"], v["orbit"], v["reason"]) == (4, 0, "coast"),
            "failed to reject continuation",
        )
    for i in range(1, 321):
        check(
            ppo["frames"][i]["thrust_n"] == -0.45
            and hier["frames"][i]["thrust_n"] == (-0.45 if i <= 200 else 0),
            "thrust at handover",
        )


def validate(root, baseline, index):
    ref = {r["archive"]: r for r in table(baseline)}
    batches = {
        i
        for i, r in ref.items()
        if r["policy_source"]
        and r["stage"] == "F"
        and r["curriculum"] == "orbit-diversity-v2"
    }
    source = {
        (r["stage"], int(r["training_seed"])): i
        for i, r in ref.items()
        if not r["policy_source"]
        and r["curriculum"] == (audit.task.curriculum_for(r["stage"]) or "")
    }
    entries = table(index)
    check(
        len(entries) == 25
        and entries[0]["scope"] == "pilot"
        and len({r["archive"] for r in entries}) == 25,
        "pilot plus 24 unique repeats",
    )
    check(
        all(r["scope"] == "batch" for r in entries[1:])
        and {r["previous"] for r in entries[1:]} == batches
        and len(batches) == 24,
        "original holdouts incomplete",
    )

    @lru_cache(None)
    def checked(key):
        path = audit.parent_path(key, root)
        with path.open("rb") as f:
            check(
                hashlib.file_digest(f, "sha256").hexdigest() == ref[key]["sha256"],
                "source hash " + key,
            )
        return path

    rows = []
    for entry in entries:
        former = entry["previous"]
        check(former in batches, "not in F study")
        old_path = checked(former)
        path = audit.parent_path(entry["archive"], root)
        old, d = map(audit.read_summary, (old_path, path))
        check(d["id"] == entry["archive"] and old["id"] == former, "archive id")
        check(
            d["hierarchy"]["version"] == entry["version"] == entries[0]["version"],
            "inconsistent controller versions",
        )
        for field in (
            "mission",
            "training",
            "training_settings",
            "policy",
            "packages",
            "training_seed",
            "policy_source",
            "steps",
            "settings",
            "stage",
            "task",
            "format",
        ):
            check(d[field] == old[field], "reference changed: " + field)
        train = int(entry["training_seed"])
        delta = float(entry["delta_km"])
        seeds = list(map(int, entry["samples"].split()))
        check(
            d["training_seed"] == train
            and d["settings"]["delta_km"] == delta
            and [c["seed"] for c in d["cases"]] == seeds,
            "changed conditions",
        )
        prior = [c["seed"] for c in old["cases"]]
        team = d["hierarchy"]["experts"]
        for stage in "ABCDEF":
            key = team[stage]["id"] if stage != "F" else d["policy_source"]
            check(
                key == source[stage, train] == entry["source_" + stage],
                "wrong trained policy " + stage,
            )
            checked(key)
        if entry["scope"] == "pilot":
            check(
                (train, delta, *seeds) == PILOT and seeds[0] in prior, "pilot scenario"
            )
            check_pilot(path, team)
        else:
            check(seeds == prior, "prior sample list changed")
        subset = audit.verify(path)
        check(
            audit.inventory(path, d, subset)["sha256"] == entry["sha256"],
            "browser download hash",
        )
        with ZipFile(old_path) as z:
            for row in subset:
                arm = row["arm"]
                if arm != "hierarchy":
                    old_raw = z.read(f"{row['seed']}/{arm}.json")
                    check(
                        hashlib.sha256(old_raw).hexdigest() == row["raw_sha256"],
                        "original raw reference changed",
                    )
                rows.append(
                    dict(scope=entry["scope"], previous=former, delta_km=delta, **row)
                )
        print(d["id"], len(seeds), "paired cases", flush=True)
    pilot, full = rows[:3], rows[3:]
    check(paired(pilot) == {PILOT} and len(paired(full)) == 60, "paired trial count")
    for r in pilot:
        match = next(
            t
            for t in full
            if t["previous"] == r["previous"]
            and t["seed"] == r["seed"]
            and t["arm"] == r["arm"]
        )
        check(match["raw_sha256"] == r["raw_sha256"], "single/batch replay mismatch")
    return rows, list(groups(full))


def compare_versions(root, initial, final):
    """Only a released burn during a pass may be the first changed action."""

    def label(r):
        return r["scope"], r["previous"], r["seed"], r["arm"]

    def raw(r):
        with ZipFile(audit.parent_path(r["id"], root)) as z:
            return json.loads(z.read(f"{r['seed']}/hierarchy.json"))

    prior = {label(r): r for r in initial}
    check(
        len(prior) == len(final) and set(prior) == {label(r) for r in final},
        "different repeat sets",
    )
    for row in final:
        old = prior[label(row)]
        if old["raw_sha256"] == row["raw_sha256"]:
            continue
        check(
            row["arm"] == "hierarchy" and row["scope"] == "batch",
            "changed control or pilot",
        )
        a, b = raw(old), raw(row)
        i = next(
            j for j, (m, n) in enumerate(zip(a["actions"], b["actions"])) if m != n
        )
        t = i * 40
        m, n = a["actions"][i], b["actions"][i]
        check(
            m["observation"] == n["observation"]
            and a["frames"][: t + 1] == b["frames"][: t + 1],
            "pre-intervention drift",
        )
        check(
            m["arbitration"]["reason"] == "coast"
            and n["arbitration"]["reason"] == "resume"
            and m["choice"] == [0]
            and n["choice"] == [6]
            and n["observation"][14]
            and n["observation"][15] > 0,
            "unrelated policy change",
        )
        stop = t + 40
        used = [
            f["seconds"] for f in b["frames"][t + 1 : stop + 1] if f["service_w"] > 0
        ]
        print("Resumed", row["seed"], "at", t, "s, service frames", used)
        row["resume_s"] = t
        row["resumed_mb"] = (
            b["frames"][stop]["delivered_mb"] - b["frames"][t]["delivered_mb"]
        )
        row["initial_id"] = old["id"]
        row["initial_deliveries"] = old["full_deliveries"]
        row["initial_score"] = old["score"]
        row["initial_attitude_wh"] = old["attitude_wh"]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive_dir", type=Path)
    cli.add_argument(
        "--baseline", type=Path, default=DOCS / "learning-v5-autonomy-index.csv"
    )
    cli.add_argument(
        "--index", type=Path, default=DOCS / "learning-v5-hierarchy-index.csv"
    )
    cli.add_argument("--csv", type=Path)
    cli.add_argument("--groups", type=Path)
    cli.add_argument(
        "--first-index",
        type=Path,
        help="also verify the earlier hierarchy and isolate the first changed action",
    )
    args = cli.parse_args()
    rows, report = validate(args.archive_dir, args.baseline, args.index)
    if args.first_index:
        initial, _ = validate(args.archive_dir, args.baseline, args.first_index)
        compare_versions(args.archive_dir, initial, rows)
    audit.write_table(args.csv, rows)
    audit.write_table(args.groups, report)
    print("Verified", sum(r["frames"] for r in rows), "frames including pilot.")
    for r in report[:3]:
        print(r)


if __name__ == "__main__":
    main()
