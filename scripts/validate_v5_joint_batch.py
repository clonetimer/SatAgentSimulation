# 用途为核对整星协同训练及四策略复评。
# 参数包括归档根目录和复评索引。
# 输出为训练核验和逐例配对差异表。
"""Audit the 3 independent RL-F joint fits and 24 matched four-arm ZIPs.

Only NumPy and the local V5 archives are needed. No running server, torch or
Basilisk is involved in the state, action or reward reconstruction.
"""

import argparse
from collections import defaultdict
from functools import lru_cache
import hashlib
from pathlib import Path
from statistics import fmean
from zipfile import ZipFile

if __package__:
    from .validate_v5_hierarchy_batch import DOCS, audit, check, groups, paired, table
else:
    from validate_v5_hierarchy_batch import DOCS, audit, check, groups, paired, table

ARMS = ("rule", "ppo", "hierarchy", "joint")
PREFIX = "learning-v5-joint-"


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def compare(previous, d, rows):
    """A changed reference must fail, even when its rounded metrics coincide."""
    old = audit.read_summary(previous)
    for k in (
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
        "hierarchy",
    ):
        check(d[k] == old[k], "changed baseline " + k)
    check(
        [c["seed"] for c in old["cases"]] == [c["seed"] for c in d["cases"]],
        "case order",
    )
    for new, former in zip(d["cases"], old["cases"], strict=True):
        check(
            {k: v for k, v in new.items() if k != "joint"} == former,
            "reference metrics changed",
        )
    with ZipFile(previous) as z:
        for row in rows:
            if row["arm"] == "joint":
                continue
            raw = z.read(f"{row['seed']}/{row['arm']}.json")
            check(
                hashlib.sha256(raw).hexdigest() == row["raw_sha256"],
                "reference frame or action drift",
            )


def validate(root, index):
    fixed = {
        r["archive"]: r
        for r in table(DOCS / "learning-v5-hierarchy-index.csv")
        if r["scope"] == "batch"
    }
    hashes = {
        r["archive"]: r["sha256"]
        for r in table(DOCS / "learning-v5-autonomy-index.csv")
    }
    hashes.update({i: r["sha256"] for i, r in fixed.items()})
    manifest = table(index)
    fits = {r["archive"]: r for r in manifest if r["scope"] == "training"}
    batches = [r for r in manifest if r["scope"] == "batch"]
    check(
        len(manifest) == len({r["archive"] for r in manifest}) == 27
        and len(fits) == 3
        and len(batches) == 24
        and {r["previous"] for r in batches} == set(fixed)
        and len(fixed) == 24,
        "expected three training archives and the exact 24 RL-F groups",
    )
    check(not set(hashes).intersection(r["archive"] for r in manifest), "archive reuse")
    hashes.update({r["archive"]: r["sha256"] for r in manifest})

    @lru_cache(None)
    def path(key):
        p = audit.parent_path(key, root)
        check(digest(p) == hashes[key], "digest mismatch " + key)
        return p

    reserved = {int(n) for row in fixed.values() for n in row["samples"].split()}
    rows, history, initial = [], [], []
    for item in [*fits.values(), *batches]:
        key = item["archive"]
        p = path(key)
        d = audit.read_summary(p)
        model = d["joint"]
        t = model["training_seed"]
        check(
            d["id"] == key
            and d["training_seed"] == int(item["training_seed"])
            and model["episodes"] == int(item["episodes"]) == 30
            and t == int(item["joint_seed"])
            and model["sha256"] == item["actor_sha256"]
            and d["settings"]["delta_km"] == float(item["delta_km"])
            and [c["seed"] for c in d["cases"]]
            == list(map(int, item["samples"].split())),
            "run identity",
        )
        for s in "ABCDEF":
            actor = (
                d["policy_source"] if s == "F" else d["hierarchy"]["experts"][s]["id"]
            )
            check(actor == item["source_" + s], "team identity " + s)
            path(actor)
        print("Checking", key, flush=True)
        verified = audit.verify(p, training_rows=history)
        for rec in verified:
            rec.update(joint_seed=t, delta_km=d["settings"]["delta_km"])
        if key in fits:
            check(
                model["source"] is None
                and not item["joint_source"]
                and len(d["cases"]) == 1,
                "training archive",
            )
            ids = set(range(t, t + 31))
            ids.add(d["seed"])
            check(
                len(ids) == 32 and ids.isdisjoint(reserved),
                "training or first evaluation leak",
            )
            reserved.update(ids)
            initial.extend(verified)
        else:
            check(
                model["source"] == item["joint_source"] and model["source"] in fits,
                "unrecognised joint model",
            )
            former = fixed[item["previous"]]
            check(
                all(
                    item[k] == former[k]
                    for k in ["training_seed", "samples", "delta_km"]
                ),
                "mismatched holdout",
            )
            compare(path(item["previous"]), d, verified)
            rows.extend(verified)
    check(
        len(paired(rows, ARMS)) == 60 and len(initial) == 12 and len(history) == 180,
        "incomplete validation",
    )
    check(
        len({row["joint_seed"] for row in rows}) == 3
        and len({m["actor_sha256"] for m in fits.values()}) == 3,
        "missing independent model",
    )
    return rows, history, initial


def paired_differences(rows):
    """Paired differences on the historical cohorts, not independent-sample p-values."""
    order = defaultdict(dict)
    for r in rows:
        order[(r["training_seed"], r["delta_km"], r["seed"])][r["arm"]] = r
    for (seed, delta, key), arms in order.items():
        current = arms["joint"]
        for baseline in ARMS[:-1]:
            against = arms[baseline]
            yield dict(
                training_seed=seed,
                delta_km=delta,
                seed=key,
                baseline=baseline,
                archive=current["id"],
                joint_seed=current["joint_seed"],
                same_thrust=current["thrust_sha256"] == against["thrust_sha256"],
                joint_pass=current["success"],
                baseline_pass=against["success"],
                **{
                    k: current[k] - against[k]
                    for k in (
                        "slew_s",
                        "attitude_wh",
                        "axis_error_m",
                        "ecc_amplitude_m",
                        "fuel_used_g",
                        "full_deliveries",
                        "burn_s",
                        "reference_switches",
                        "attitude_travel_deg",
                        "eclipse_charge_s",
                        "solar_clipped_wh",
                        "net_wh",
                        "final_soc",
                        "min_soc",
                        "solar_wh",
                        "score",
                    )
                },
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--index", type=Path, default=DOCS / (PREFIX + "index.csv"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    rows, history, initial = validate(args.root, args.index)
    summary = list(groups(rows, ARMS))
    diffs = list(paired_differences(rows))
    for g in summary:
        if g["group"] == "all":
            print(g)
    for name in ARMS[:-1]:
        pairs = [row for row in diffs if row["baseline"] == name]
        print(
            name,
            "mean slew change",
            fmean(r["slew_s"] for r in pairs),
            "faster and lower Wh",
            sum(r["slew_s"] < 0 and r["attitude_wh"] < 0 for r in pairs),
        )
    print("Verified frames", sum(r["frames"] for r in rows + history + initial))
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        for name, runs in (
            ("cases", rows),
            ("groups", summary),
            ("pairs", diffs),
            ("training", history),
            ("initial", initial),
        ):
            audit.write_table(args.out / (PREFIX + name + ".csv"), runs)


if __name__ == "__main__":
    main()
