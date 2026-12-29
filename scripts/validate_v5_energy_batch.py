# 用途为按种子配对核验整星能源协同实验。
# 参数包括归档根目录、样本索引及并行度。
# 输出为训练和独立复评对照表。
"""Rebuild the 8025 energy comparison, including paired training and independent seeds.

Examples:
    python scripts/validate_v5_energy_batch.py .tmp/v5-mission/state/learning_v5 --out .tmp/energy
    python scripts/validate_v5_energy_batch.py .tmp/v5-mission/state/learning_v5 --segmented --out .tmp/energy-step

The 12 crossed conditions resample the *same* 30 launch seeds. Resample
whole seeds within each training-team / transfer-direction stratum.
"""

from __future__ import annotations

import argparse
import csv
import json
from zipfile import ZipFile
from collections import defaultdict
from functools import lru_cache
from hashlib import file_digest
from pathlib import Path
from statistics import fmean

import numpy as np

if __package__:
    from . import validate_v5_autonomy as audit
else:
    import validate_v5_autonomy as audit

check = audit.check
ARMS = audit.energy.ARMS
PREFIX = "learning-v5-energy-"
DOCS = Path(__file__).resolve().parents[1] / "docs" / "engineering"
TEAMS = {6105: (631105, 640101), 7205: (632105, 640102), 8305: (633105, 640103)}
BASE = dict(initial_soc=0.40, eclipse_lead_s=340, first_s=1200, spacing_s=200)


HOLDOUTS = ("matrix", "challenge", "continuous", "transfer", "low_reserve")


def design(segmented=False):
    """Two frozen panels. Replicate diagnostics, replace all holdout seeds."""
    for name, scope, team, km, cfg, samples in direct_design():
        if segmented:
            cfg = dict(cfg, sun_start="step")
            if scope in HOLDOUTS:
                samples = [v + 140000 for v in samples]
            elif scope in ("training", "longtraining"):
                samples = [v + 20000 for v in samples]
        yield name, scope, team, km, cfg, samples
    if segmented:
        # Old 60 conventional cases, reported separately from all fresh seeds.
        for name, row in historical().items():
            yield (
                name,
                "historical",
                int(row["training_seed"]),
                float(row["delta_km"]),
                dict(initial_soc=58 / 80, sun_start="step"),
                list(map(int, row["samples"].split())),
            )


def historical():
    return {
        "R-" + item["archive"]: item
        for item in table(DOCS / "learning-v5-joint-index.csv")
        if item["scope"] == "batch"
    }


def direct_design():
    for team, (_, initial) in TEAMS.items():
        yield f"train-{team}", "training", team, 1.0, BASE, [initial]
    for soc in (45, 35, 72):
        for lead in (320, 900):
            for window in ("D", "N"):
                cfg = dict(initial_soc=soc / 100, eclipse_lead_s=lead)
                if window == "D":
                    cfg.update(first_s=1200, spacing_s=160)
                for i, team in enumerate(TEAMS):
                    for j, height in enumerate((1.0, -1.0)):
                        case = f"S{soc}-{lead}-{window}-{team}-{j}"
                        start = 740101 + i * 10 + j * 5
                        yield (
                            case,
                            "matrix",
                            team,
                            height,
                            cfg,
                            list(range(start, start + 5)),
                        )
    for soc, lead, first, gap in [(38, 360, 1120, 120), (55, 900, 2640, 200)]:
        cfg = dict(
            initial_soc=soc / 100, eclipse_lead_s=lead, first_s=first, spacing_s=gap
        )
        for i, team in enumerate(TEAMS):
            for j, height in enumerate((1.37, -2.0)):
                start = 751101 + i * 10 + j * 5
                yield (
                    f"X{soc}-{team}-{j}",
                    "challenge",
                    team,
                    height,
                    cfg,
                    list(range(start, start + 5)),
                )
    yield (
        "B-stall",
        "diagnostic",
        7205,
        1.372332820364,
        dict(initial_soc=0.4062, eclipse_lead_s=296, first_s=1080, spacing_s=220),
        [818603],
    )
    yield (
        "B-low",
        "diagnostic",
        6105,
        1.0,
        dict(initial_soc=0.33, eclipse_lead_s=50, first_s=1200, spacing_s=160),
        [766110, 766111, 766112],
    )
    yield (
        "B-random",
        "diagnostic",
        8305,
        -1.0,
        dict(initial_soc=0.5),
        [767100, 767101, 767102],
    )

    for team, (_, initial) in TEAMS.items():
        yield (
            f"longtrain-{team}",
            "longtraining",
            team,
            1.0,
            dict(BASE, blocks=2),
            [initial],
        )
    for prefix, scope in (("H", "continuous"), ("T", "transfer")):
        cursor = 780101
        for soc in (35, 45, 72):
            for lead in (320, 900):
                cfg = dict(
                    blocks=2,
                    initial_soc=soc / 100,
                    eclipse_lead_s=lead,
                    first_s=1200,
                    spacing_s=160,
                )
                for team in TEAMS:
                    for sign, delta in enumerate((1.0, -1.0)):
                        yield (
                            f"{prefix}{soc}-{lead}-{team}-{sign}",
                            scope,
                            team,
                            delta,
                            cfg,
                            [cursor],
                        )
                        cursor += 1
    for i, team in enumerate(TEAMS):
        cfg = dict(
            blocks=2, initial_soc=0.35, eclipse_lead_s=50, first_s=1150, spacing_s=130
        )
        yield (
            f"L-low-{team}",
            "low_reserve",
            team,
            1.0,
            cfg,
            list(range(785101 + 3 * i, 785104 + 3 * i)),
        )
    yield "L-retrace", "retrace", 6105, 1.0, cfg, [856011]


def table(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def expected_training(scope, team):
    if scope in {"training", "longtraining"}:
        return None
    prefix = "longtrain" if scope in {"continuous", "low_reserve"} else "train"
    return f"{prefix}-{team}"


def check_archive(args):
    name, scope, km, cfg, seeds, item, p, root = args
    training = []
    print("Checking", name, item["archive"], flush=True)
    checked = audit.verify(p, root, training_rows=training)
    if scope == "historical":
        match_historical(root, p, historical()[name], seeds)
    check(
        len(checked) == len(seeds) * 4
        and sum(x["frames"] for x in checked) == int(item["frames"])
        and sum(r["frames"] for r in training) == int(item["training_frames"]),
        "frame count " + name,
    )
    for row in training:
        row.update(name=name, scope=scope)
    return list(annotate(checked, name, scope, km, cfg)), training


def match_historical(root, candidate, entry, seeds):
    """The new solar-distance field is the only additional physical channel."""
    previous = audit.parent_path(entry["archive"], root)
    check(digest(previous) == entry["sha256"], "prior RL-F ZIP")
    with ZipFile(previous) as old, ZipFile(candidate) as new:
        for seed in seeds:
            for arm in ("rule", "joint"):
                k = f"{seed}/{arm}.json"
                a, b = json.loads(old.read(k)), json.loads(new.read(k))
                for frame in b["frames"]:
                    frame.pop("sun_distance_m")
                check(
                    a["frames"] == b["frames"] and a["actions"] == b["actions"],
                    "historical controller or physical channels changed " + k,
                )
                del a, b


def validate(root, index, jobs=1, segmented=False):
    parents = {
        int(r["training_seed"]): r
        for r in table(DOCS / "learning-v5-joint-index.csv")
        if r["scope"] == "training"
    }
    hashes = {
        r["archive"]: r["sha256"]
        for r in table(DOCS / "learning-v5-autonomy-index.csv")
    }
    hashes.update({p["archive"]: p["sha256"] for p in parents.values()})
    entries = table(index)
    items = {r["name"]: r for r in entries}
    plan = list(design(segmented))
    check(
        len(entries)
        == len(items)
        == len(plan)
        == len(set(r["archive"] for r in entries))
        and set(items) == {p[0] for p in plan},
        "incomplete evaluation design",
    )
    check(set(hashes).isdisjoint(r["archive"] for r in entries), "archive reuse")
    # The two-, four-hour and out-of-distribution panels are disjoint.
    # Only transfer and continuous intentionally reuse a panel.
    cohorts = defaultdict(set)
    for _, scope, _, _, _, seeds in plan:
        cohorts[scope].update(seeds)
    check(
        cohorts["continuous"] == cohorts["transfer"]
        and len(cohorts["continuous"]) == 36,
        "long pairing",
    )
    check(
        len(cohorts["matrix"]) == 30 and len(cohorts["challenge"]) == 30, "seed census"
    )
    held_out = ("matrix", "challenge", "continuous", "low_reserve")
    excluded = set().union(
        *(set(range(seed, seed + 31)) | {sample} for seed, sample in TEAMS.values())
    )
    excluded.update(cohorts["training"] | cohorts["longtraining"])
    excluded.update(cohorts["diagnostic"] | cohorts["retrace"])
    if segmented:
        check(
            len(historical()) == 24
            and sum(len(v[-1]) for v in plan if v[1] == "historical") == 60,
            "historical panel",
        )
        excluded.update(cohorts["historical"])
        excluded.update(seed for *_, seeds in direct_design() for seed in seeds)
    for scope in held_out:
        check(excluded.isdisjoint(cohorts[scope]), "overlap in independent evaluation")
        excluded.update(cohorts[scope])
    hashes.update({i["archive"]: i["sha256"] for i in entries})

    @lru_cache(None)
    def path(key):
        p = audit.parent_path(key, root)
        check(digest(p) == hashes[key], "ZIP digest " + key)
        return p

    sources = []
    rows, training = [], []
    for name, scope, team, km, cfg, seeds in plan:
        item = items[name]
        key = item["archive"]
        parent = parents[team]
        p = path(key)
        d = audit.read_summary(p)
        actor = d["energy"]
        source = expected_training(scope, team)
        expected = items[source]["archive"] if source else None
        check(
            item["scope"] == scope
            and d["id"] == key
            and float(item["delta_km"]) == km
            and int(item["blocks"]) == cfg.get("blocks", 1)
            and item.get("sun_start", "direct") == cfg.get("sun_start", "direct")
            and float(item["initial_soc"]) == cfg["initial_soc"]
            and all(
                item[f] == str(cfg.get(f, ""))
                for f in ("first_s", "spacing_s", "eclipse_lead_s")
            )
            and d["settings"] == dict(stage="F", delta_km=km, energy=cfg)
            and item["samples"] == " ".join(map(str, seeds))
            and [c["seed"] for c in d["cases"]] == seeds
            and d["training_seed"] == team == int(item["training_seed"])
            and item["width"] == ("390" if team == 7205 else "1440")
            and d["joint"]["source"] == parent["archive"] == item["joint_source"]
            and d["joint"]["sha256"] == parent["actor_sha256"]
            and actor["source"] == expected
            and (expected or "") == item["energy_source"]
            and actor["episodes"] == 30
            and actor["training_seed"] == TEAMS[team][0] == int(item["energy_seed"])
            and actor["sha256"] == item["actor_sha256"],
            "training team or scenario " + name,
        )
        path(parent["archive"])
        for s in "ABCDEF":
            ref = d["policy_source"] if s == "F" else d["hierarchy"]["experts"][s]["id"]
            check(ref == parent["source_" + s], "inconsistent selected expert " + s)
            path(ref)
        sources.append((name, scope, km, cfg, seeds, item, p, root))

    def collect(results):
        for evaluated, fitted in results:
            rows.extend(evaluated)
            training.extend(fitted)

    if jobs == 1:
        collect(map(check_archive, sources))
    else:
        from concurrent.futures import ProcessPoolExecutor

        with ProcessPoolExecutor(max_workers=jobs) as pool:
            collect(pool.map(check_archive, sources))
    keyed = {
        (r["scope"], r["seed"], r["arm"]): r for r in rows if r["scope"] == "continuous"
    }
    for x in rows:
        if x["scope"] == "transfer":
            r = keyed["continuous", x["seed"], x["arm"]]
            if x["arm"] != "energy":
                check(
                    r["raw_sha256"] == x["raw_sha256"],
                    "different controls for transfer test",
                )
    short = {
        (r["training_seed"], r["seed"]): r for r in training if r["scope"] == "training"
    }
    for t in training:
        if t["scope"] == "longtraining":
            original = short[t["training_seed"], t["seed"]]
            check(
                all(
                    t.get(k) == original.get(k)
                    for k in (
                        "delta_km",
                        "initial_soc",
                        "eclipse_lead_s",
                        "first_s",
                        "spacing_s",
                    )
                ),
                "different training curriculum",
            )
    return rows, training


def compare_sun_start(root, source_rows, index):
    """Repeat the affected sub-panel with the *same* frozen weights.

    This is a diagnostic, never a source of extra independent holdouts. The
    other three arms must be identical down to the last raw trajectory byte.
    """
    expected = {f"S35-{lead}-{win}-7205-1" for lead in (320, 900) for win in "DN"}
    expected.update(
        name for name, scope, *_ in direct_design() if scope == "continuous"
    )
    manifest = table(index)
    check(
        len(manifest) == len(expected) and {x["name"] for x in manifest} == expected,
        "incomplete Sun recheck panel",
    )
    fields = (
        "id",
        "frames",
        "raw_sha256",
        "success",
        "full_deliveries",
        "min_soc",
        "attitude_wh",
        "slew_s",
        "score",
        "sun_attempts",
        "sun_applied",
        "first_sun_step_s",
    )
    result = []
    for item in manifest:
        name, key = item["name"], item["archive"]
        old = {(r["seed"], r["arm"]): r for r in source_rows if r["name"] == name}
        check(
            len(old) == (4 if name.startswith("H") else 20),
            "missing reference trajectories",
        )
        ref = next(iter(old.values()))["id"]
        p = audit.parent_path(key, root)
        check(digest(p) == item["sha256"], "Sun recheck archive " + key)
        original = audit.read_summary(audit.parent_path(ref, root))
        fresh = audit.read_summary(p)
        cfg = dict(original["settings"])
        cfg["energy"] = dict(cfg["energy"], sun_start="step")
        check(
            fresh["id"] == key
            and item["original"] == ref
            and fresh["settings"] == cfg
            and fresh["energy"] == original["energy"]
            and fresh["joint"] == original["joint"]
            and [c["seed"] for c in fresh["cases"]]
            == [c["seed"] for c in original["cases"]],
            "recheck changed the scenario or training artifacts",
        )
        for r in audit.verify(p, root):
            a = old.pop((r["seed"], r["arm"]))
            if r["arm"] != "energy":
                check(a["raw_sha256"] == r["raw_sha256"], "Sun recheck comparison arm")
                continue
            result.append(
                dict(
                    name=name,
                    seed=r["seed"],
                    actor_sha256=fresh["energy"]["sha256"],
                    **{
                        f"{version}_{k}": row[k]
                        for version, row in (("direct", a), ("step", r))
                        for k in fields
                    },
                )
            )
        check(not old, "Sun recheck missing arm")
    return result


def transfer_comparison(rows):
    """Training horizon ablation at identical initial state and true 4 h duration."""
    frozen = {
        r["seed"]: r for r in rows if r["scope"] == "transfer" and r["arm"] == "energy"
    }
    for r in rows:
        if r["scope"] != "continuous" or r["arm"] != "energy":
            continue
        b = frozen[r["seed"]]
        yield dict(
            seed=r["seed"],
            training_seed=r["training_seed"],
            delta_km=r["delta_km"],
            initial_soc=r["initial_soc"],
            eclipse_lead_s=r["eclipse_lead_s"],
            continuous=r["id"],
            transfer=b["id"],
            same_launch=r["launch_bank"] == b["launch_bank"],
            same_daylight=r["daylight_bank"] == b["daylight_bank"],
            **{k: float(r[k]) - float(b[k]) for k in METRICS},
        )


def annotate(rows, name, scope, km, cfg):
    """Keep failed missions. Divide by all planned images, including missed windows."""
    tasks = 3 * cfg.get("blocks", 1)
    for r in rows:
        yield dict(
            scope=scope,
            name=name,
            delta_km=km,
            initial_soc=cfg["initial_soc"],
            eclipse_lead_s=cfg.get("eclipse_lead_s"),
            first_s=cfg.get("first_s"),
            spacing_s=cfg.get("spacing_s"),
            energy_seed=TEAMS[r["training_seed"]][0],
            tasks=tasks,
            completion=r["full_deliveries"] / tasks,
            all_delivered=r["full_deliveries"] == tasks,
            low=r["low_s"] > 0,
            **r,
        )


METRICS = (
    "completion",
    "all_delivered",
    "success",
    "orbit_success",
    "slew_s",
    "attitude_wh",
    "min_soc",
    "final_soc",
    "score",
    "low",
    "stopped",
    "full_deliveries",
    "delivered_mb",
    "fuel_used_g",
    "solar_wh",
    "low_s",
    "reference_switches",
    "attitude_travel_deg",
)


def arms(rows):
    out = defaultdict(dict)
    for r in rows:
        group = out[r["name"], r["seed"]]
        check(r["arm"] not in group, "duplicate arm")
        group[r["arm"]] = r
    for group in out.values():
        check(set(group) == set(ARMS), "unpaired arms")
        yield group


def outcome(current, baseline):
    """Keep terminated runs in denominators, never count early exit as a saving."""
    breakdown = {
        k: current[k] - baseline[k] for k in current if k.startswith("reward_")
    }
    check(
        len(breakdown) == 12
        and abs(sum(breakdown.values()) - (current["score"] - baseline["score"]))
        < 1e-7,
        "cumulative reward decomposition",
    )
    both = current["success"] and baseline["success"]
    matched = not (current["stopped"] or baseline["stopped"])
    save = matched and current["attitude_wh"] < baseline["attitude_wh"] - 1e-8
    win = current["success"] and save and current["score"] > baseline["score"] + 1e-8
    return dict(
        both_pass=both,
        full_duration=matched,
        rescued=current["success"] and not baseline["success"],
        regressed=baseline["success"] and not current["success"],
        more_delivered=current["full_deliveries"] > baseline["full_deliveries"],
        fewer_delivered=current["full_deliveries"] < baseline["full_deliveries"],
        less_energy_full_duration=save,
        success_lower_energy_higher_score=win,
        also_shorter_slew=win and current["slew_s"] < baseline["slew_s"],
        **breakdown,
    )


def paired(rows):
    for group in arms(rows):
        r = group["energy"]
        for arm in ARMS[:-1]:
            b = group[arm]
            yield dict(
                scope=r["scope"],
                name=r["name"],
                archive=r["id"],
                seed=r["seed"],
                training_seed=r["training_seed"],
                delta_km=r["delta_km"],
                baseline=arm,
                **outcome(r, b),
                same_thrust=b["thrust_sha256"] == r["thrust_sha256"],
                launch=r["launch_bank"],
                daylight=r["daylight_bank"],
                **{k: float(r[k]) - float(b[k]) for k in METRICS},
            )


def summarize(rows):
    subsets = defaultdict(list)
    for group in arms(rows):
        r = group["energy"]
        scope = r["scope"]
        labels = ["all"]
        if scope in {"challenge", "matrix", "continuous", "transfer", "low_reserve"}:
            if scope != "low_reserve":
                labels.append(r["name"].rsplit("-", 2)[0])
            labels.extend(
                [
                    "team-" + str(r["training_seed"]),
                    "up" if r["delta_km"] > 0 else "down",
                ]
            )
            if all(a["success"] for a in group.values()):
                labels.append("all-pass")
            if not any(a["stopped"] for a in group.values()):
                labels.append("all-full-duration")
            if scope in ("matrix", "continuous", "transfer"):
                labels.extend(
                    [
                        f"soc-{r['initial_soc']:.0%}",
                        f"lead-{r['eclipse_lead_s']}",
                        "dense" if r["spacing_s"] else "standard",
                    ]
                )
        elif scope.startswith(("holdout_", "independent_")):
            labels.append(f"team-{r['training_seed']}")
        elif scope == "diagnostic":
            labels.append(r["name"])
        for label in labels:
            for a in ARMS:
                subsets[scope, label, a].append(group[a])
    for (scope, label, a), block in subsets.items():
        yield dict(
            scope=scope,
            group=label,
            arm=a,
            cases=len(block),
            passes=sum(r["success"] for r in block),
            tasks=sum(r["tasks"] for r in block),
            deliveries=sum(r["full_deliveries"] for r in block),
            protected=sum(r["low"] for r in block),
            depleted=sum(r["stopped"] for r in block),
            worst_soc=min(r["min_soc"] for r in block),
            **{
                k: fmean(r[k] for r in block)
                for k in block[0]
                if k.startswith("reward_")
            },
            **{k: fmean(float(r[k]) for r in block) for k in METRICS},
        )


def uncertainty(pairs, draws=10000, *, scopes=(("matrix", 12), ("challenge", 2))):
    """Paired cluster bootstrap, conditional on fitted policies and the fixed factors."""
    for scope, n in scopes:
        for a in ARMS[:-1]:
            subset = [r for r in pairs if r["scope"] == scope and r["baseline"] == a]
            if not subset:
                continue
            cells = defaultdict(lambda: defaultdict(list))
            for r in subset:
                cells[r["training_seed"], r["delta_km"]][r["seed"]].append(
                    [r[k] for k in METRICS]
                )
            check(
                len(cells) == 6
                and all(
                    len(g) == 5 and all(len(v) == n for v in g.values())
                    for g in cells.values()
                ),
                "incomplete paired clusters",
            )
            rng = np.random.default_rng(92301)
            mean = np.zeros((draws, len(METRICS)))
            for cell in cells.values():
                arr = np.mean(np.array(list(cell.values())), axis=1)
                mean += arr[rng.integers(0, 5, size=(draws, 5))].mean(axis=1) / len(
                    cells
                )
            bounds = np.quantile(mean, [0.025, 0.975], axis=0)
            for i, k in enumerate(METRICS):
                yield dict(
                    scope=scope,
                    baseline=a,
                    metric=k,
                    cases=len(subset),
                    seeds=30,
                    delta=fmean(r[k] for r in subset),
                    lower=bounds[0, i],
                    upper=bounds[1, i],
                    up=sum(r[k] > 1e-8 for r in subset),
                    down=sum(r[k] < -1e-8 for r in subset),
                )


def export(rows, training, dest):
    grouped = list(summarize(rows))
    if dest:
        dest.mkdir(exist_ok=True, parents=True)
        pairs = list(paired(rows))
        for k, data in (
            ("runs", rows),
            ("training", training),
            ("groups", grouped),
            ("pairs", pairs),
            ("intervals", list(uncertainty(pairs))),
            ("transfer", list(transfer_comparison(rows))),
        ):
            audit.write_table(dest / (PREFIX + k + ".csv"), data)
    for r in grouped:
        if r["group"] == "all":
            print(
                r["scope"],
                r["arm"],
                r["cases"],
                *(
                    f"{r[k]:.5f}"
                    for k in (
                        "completion",
                        "success",
                        "slew_s",
                        "attitude_wh",
                        "min_soc",
                        "score",
                    )
                ),
            )
    print(
        "Raw traces",
        len(rows),
        len(training),
        "frames",
        sum(r["frames"] for r in rows + training),
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("--index", type=Path)
    cli.add_argument(
        "--segmented",
        action="store_true",
        help="evaluate the fresh holdout panel with bounded Sun steps",
    )
    cli.add_argument(
        "--sun-recheck",
        type=Path,
        help="same-weight diagnostic index (direct panel only)",
    )
    cli.add_argument("--out", type=Path)
    cli.add_argument("--jobs", type=int, choices=range(1, 9), default=1)
    args = cli.parse_args()
    if args.sun_recheck and args.segmented:
        cli.error("--sun-recheck compares against the original direct panel")
    panel = "segmented" if args.segmented else "direct"
    index = args.index or DOCS / "learning-v5-energy" / panel / (PREFIX + "index.csv")
    rows, training = validate(args.root, index, args.jobs, args.segmented)
    export(rows, training, args.out)
    if args.sun_recheck:
        probes = compare_sun_start(args.root, rows, args.sun_recheck)
        print("Sun recheck", len(probes), "paired cases")
        if args.out:
            audit.write_table(args.out / (PREFIX + "recheck.csv"), probes)


if __name__ == "__main__":
    main()
