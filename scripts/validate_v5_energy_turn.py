# 用途为核验对日回转预留、提前起转和飞轮限幅实验。
# 参数包括归档根目录和各版实验索引。
# 输出为回转阶段、观测窗口与耗电对照表。
"""Recheck the measured-slew reserve experiment against paired raw archives.

The fixed-time 9+36 runs already belong to the segmented panel. Never count
them twice. Each additional block sweeps three offsets over 30
distinct initial states. Reserve the last block for independent evaluation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from zipfile import ZipFile

if __package__:
    from . import validate_v5_energy_batch as b
else:
    import validate_v5_energy_batch as b

check = b.check
DOCS = b.DOCS / "learning-v5-energy"
INDEX = b.PREFIX + "index.csv"


def design():
    """Original 9 diagnostic and 36 continuous cases, then unseen paired seeds.

    Only the new guard needs to rerun the 45 existing cases. The other
    cases run with both assumptions, on identical frozen 4 h weights.
    """
    for scope in ("low_reserve", "continuous"):
        for name, group, team, km, cfg, samples in b.design(True):
            if group == scope:
                yield (
                    "M-" + name,
                    scope,
                    team,
                    km,
                    dict(cfg, turn_budget="measured"),
                    samples,
                )
    yield from early_shadow("N", "unseen", 935101, (50, 120, 200), ("F", "M"))


MODES = {"F": "fixed", "M": "measured", "R": "recovery", "S": "early", "T": "current"}


def recovery_design():
    """Re-run all 135 previous cases and a further 30 unseen initial states."""
    plans = [p for p in design() if p[0].startswith("M-")]
    # Check the diagnosed loss of charging first, then the independent cases.
    plans.sort(key=lambda p: not p[0].startswith("M-N120-7205-"))
    for name, scope, team, km, cfg, samples in plans:
        yield (
            "R-" + name[2:],
            scope,
            team,
            km,
            dict(cfg, turn_budget="recovery"),
            samples,
        )
    yield from early_shadow("G", "holdout", 945101, (75, 120, 180), ("M", "R"))


def prepoint_design():
    """Only change the Sun start condition. Keep the same flight weights."""
    plans = [p for p in recovery_design() if p[0].startswith("R-")]
    plans.sort(key=lambda p: not p[0].startswith("R-N200-7205-"))
    for name, scope, team, km, cfg, samples in plans:
        yield (
            "S-" + name[2:],
            scope,
            team,
            km,
            dict(cfg, sun_start="early"),
            samples,
        )


def current_design():
    """Preserve both Sun modes on disk. Only the C authority window changes."""
    plans = list(prepoint_design())
    plans.sort(key=lambda p: not p[0].startswith("S-G75-6105-"))
    for name, scope, team, km, cfg, samples in plans:
        yield (
            "T-" + name[2:],
            scope,
            team,
            km,
            dict(cfg, turn_budget="current"),
            samples,
        )
    for name, scope, team, km, cfg, samples in early_shadow(
        "V", "independent", 955101, (75, 120, 180), ("R", "T")
    ):
        yield (
            name if name.startswith("T-") else "S-" + name[2:],
            scope,
            team,
            km,
            dict(cfg, sun_start="early"),
            samples,
        )


def early_shadow(tag, scope, offset, leads, methods):
    for lead in leads:
        for i, team in enumerate(b.TEAMS):
            for sign, km in enumerate((1.0, -1.0)):
                start = offset + 10 * i + sign * 5
                samples = list(range(start, start + 5))
                base = dict(
                    initial_soc=0.35,
                    blocks=2,
                    sun_start="step",
                    eclipse_lead_s=lead,
                    first_s=1150,
                    spacing_s=130,
                )
                for method in methods:
                    cfg = (
                        base if method == "F" else dict(base, turn_budget=MODES[method])
                    )
                    yield (
                        f"{method}-{tag}{lead}-{team}-{sign}",
                        f"{scope}_{lead}",
                        team,
                        km,
                        cfg,
                        samples,
                    )


def first_shadow(trace):
    """An optimistic SOC ceiling on the observed orbital path.

    Point the panel directly at the Sun in every light/penumbra frame.
    Ignore all loads except the unchanged 22 W bus. Integrate only the
    first passage from the reset state through the final dark second.
    """
    frames = trace["frames"]
    entry = next((i for i, f in enumerate(frames) if f["sunlight"] == 0), None)
    if entry is None:
        return {}
    end = next(
        (i for i in range(entry, len(frames)) if frames[i]["sunlight"] > 0), None
    )
    if end is None:
        return {}
    generation = math.fsum(
        f["sunlight"] * 1361 * 0.20 * (149597870693 / f["sun_distance_m"]) ** 2
        for f in frames[1:end]
    )
    upper = min(1.0, frames[0]["soc"] + (generation - 22 * (end - 1)) / 288000)
    check(frames[end - 1]["soc"] <= upper + 1e-7, "ideal solar budget")
    below = next((i for i in range(1, end) if frames[i]["soc"] < 0.25), None)
    recovered = (
        next((i for i in range(end, len(frames)) if frames[i]["soc"] >= 0.25), None)
        if below is not None
        else None
    )
    vetoes = [
        (a["seconds"], e["turn_estimate"])
        for a in trace["actions"]
        if (e := a["arbitration"]["energy"]).get("return_reserve")
        and "turn_estimate" in e
        and not e["turn_estimate"]["carried"]
    ]
    return dict(
        ideal_solar_to_exit_wh=generation / 3600,
        bus_to_exit_wh=22 * (end - 1) / 3600,
        last_dark_s=end - 1,
        last_dark_soc=frames[end - 1]["soc"],
        last_dark_soc_ceiling=upper,
        first_low_before_exit_s=below,
        recovered_at_s=recovered,
        measured_hold_s=vetoes[0][0] if vetoes else None,
        measured_rate_deg_s=math.degrees(vetoes[0][1]["rate_rad_s"])
        if vetoes
        else None,
        measured_budget_s=vetoes[0][1]["budget_s"] if vetoes else None,
    )


def flight_evidence(trace, *, steering=False):
    """Compare flight outputs separately from the optional estimate log."""

    def fingerprint(values):
        raw = json.dumps(values, sort_keys=True, allow_nan=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf8")).hexdigest()

    decisions = trace["actions"]
    commands = [
        (a["seconds"], a["choice"], a["target_mrp"], a["commands"], a["inhibited"])
        for a in decisions
    ]
    guards = [
        (a["seconds"], r)
        for a in decisions
        if (r := a["arbitration"]["energy"].get("return_reserve", {}).get("recovery"))
    ]
    evidence = {}
    if steering:
        gains = []
        early = []
        for a in decisions:
            for vote in a["arbitration"]["attitude"]:
                gains.append((vote["seconds"], vote["gain_scale"]))
                if a["observation"][10] <= 0 and vote.get("sun_step", {}).get(
                    "applied"
                ):
                    early.append(vote["seconds"])
        evidence.update(
            first_shadow_start_s=early[0] if early else None,
            shadow_start_steps=len(early),
            steering_sha256=fingerprint(gains),
        )
    return dict(
        **evidence,
        recovery_hold_s=guards[0][0] if guards else None,
        recovery_hold_steps=len(guards),
        predicted_angle_deg=guards[0][1]["projected_angle_deg"] if guards else None,
        predicted_sun_w=guards[0][1]["projected_sun_w"] if guards else None,
        command_sha256=fingerprint(commands),
        telemetry_sha256=fingerprint(trace["frames"]),
        estimate_steps=sum(
            "turn_estimate" in a["arbitration"]["energy"] for a in decisions
        ),
    )


def audit_case(source):
    source, steering = source
    rows, _ = b.check_archive(source)
    with ZipFile(source[-2]) as z:
        for r in rows:
            if r["arm"] == "energy":
                trace = json.loads(z.read(f"{r['seed']}/energy.json"))
                r.update(flight_evidence(trace, steering=steering))
                r.update(first_shadow(trace))
                del trace
    return rows


def verify(
    root,
    index,
    base_index,
    jobs,
    recovery_index=None,
    early_index=None,
    current_index=None,
):
    baseline = {r["name"]: r for r in b.table(base_index)}
    cases = b.table(index)
    new = {r["name"]: r for r in cases}
    plan = list(design())
    check(len(new) == len(cases) == len(plan) == 75, "turn design")
    old = [p for p in b.design(True) if p[1] in ("low_reserve", "continuous")]
    known = {
        seed
        for variant in (False, True)
        for *_, seeds in b.design(variant)
        for seed in seeds
    }
    extra = {
        seed
        for _, group, *_, seeds in plan
        if group.startswith("unseen")
        for seed in seeds
    }
    check(len(extra) == 30 and known.isdisjoint(extra), "new seeds")
    if recovery_index:
        more = b.table(recovery_index)
        old = [p for p in plan if p[0].startswith("M-")]
        plan = list(recovery_design())
        block = {r["name"]: r for r in more}
        check(len(block) == len(more) == len(plan) == 93, "recovery design")
        fresh = {
            seed
            for _, group, *_, seeds in plan
            if group.startswith("holdout")
            for seed in seeds
        }
        check(len(fresh) == 30 and fresh.isdisjoint(known | extra), "holdout seeds")
        cases += more
        new.update(block)
    if early_index:
        check(recovery_index is not None, "prepoint requires recovery index")
        more = b.table(early_index)
        old = [p for p in plan if p[0].startswith("R-")]
        plan = list(prepoint_design())
        block = {r["name"]: r for r in more}
        check(len(block) == len(more) == len(plan) == 75, "prepoint design")
        cases += more
        new.update(block)
    if current_index:
        check(early_index is not None, "current drive requires prepoint index")
        more = b.table(current_index)
        old = plan
        plan = list(current_design())
        block = {r["name"]: r for r in more}
        check(len(block) == len(more) == len(plan) == 111, "current drive design")
        final = {
            seed
            for _, group, *_, seeds in plan
            if group.startswith("independent")
            for seed in seeds
        }
        previous = {seed for *_, seeds in old for seed in seeds}
        check(
            len(final) == 30 and final.isdisjoint(previous | known), "independent seeds"
        )
        cases += more
        new.update(block)
    check(
        len({r["archive"] for r in cases + list(baseline.values())})
        == len(new) + len(baseline),
        "duplicate run",
    )
    for team in b.TEAMS:
        src = baseline[f"longtrain-{team}"]
        check(
            b.digest(b.audit.parent_path(src["archive"], root)) == src["sha256"],
            "training source ZIP",
        )
    sources = []
    for name, scope, team, km, cfg, seeds in old + plan:
        item = (new if name in new else baseline)[name]
        path = b.audit.parent_path(item["archive"], root)
        check(b.digest(path) == item["sha256"], "modified ZIP: " + name)
        parent = baseline[f"longtrain-{team}"]
        d = b.audit.read_summary(path)
        check(
            item["scope"] == scope
            and item["archive"] == d["id"]
            and item["width"] == ("390" if team == 7205 else "1440")
            and d["settings"] == dict(stage="F", delta_km=km, energy=cfg)
            and float(item["delta_km"]) == km
            and float(item["initial_soc"]) == cfg["initial_soc"]
            and all(
                item[k] == str(cfg[k])
                for k in (
                    "first_s",
                    "spacing_s",
                    "eclipse_lead_s",
                    "sun_start",
                    "blocks",
                )
            )
            and item.get("turn_budget", "fixed") == cfg.get("turn_budget", "fixed")
            and item["samples"] == " ".join(map(str, seeds))
            and [c["seed"] for c in d["cases"]] == seeds
            and int(item["training_seed"]) == d["training_seed"] == team
            and int(item["energy_seed"])
            == d["energy"]["training_seed"]
            == b.TEAMS[team][0]
            and item["energy_source"] == d["energy"]["source"] == parent["archive"]
            and item["actor_sha256"] == d["energy"]["sha256"] == parent["actor_sha256"]
            and item["joint_source"] == d["joint"]["source"] == parent["joint_source"],
            "scenario or actor changed: " + name,
        )
        source = (name, scope, km, cfg, seeds, item, path, root)
        sources.append((source, early_index is not None))
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        return [row for checked in pool.map(audit_case, sources) for row in checked]


def comparison_tags(recovery, early, latest):
    if latest:
        return "T", "S"
    if early:
        return "S", "R"
    return ("R", "M") if recovery else ("M", "F")


def compare(rows, recovery=False, early=False, latest=False):
    target, reference = comparison_tags(recovery, early, latest)
    before, after = MODES[reference], MODES[target]
    groups = {
        (group["rule"]["name"], group["rule"]["seed"]): group for group in b.arms(rows)
    }
    for (name, seed), test in groups.items():
        if not name.startswith(target + "-"):
            continue
        src = reference + "-" if early or recovery or name.startswith("M-N") else ""
        control = groups[src + name[2:], seed]
        for arm in ("rule", "joint", "fixed"):
            check(
                test[arm]["raw_sha256"] == control[arm]["raw_sha256"],
                f"unrelated change: {name} {seed} {arm}",
            )
        current, previous = test["energy"], control["energy"]
        same_commands = current["command_sha256"] == previous["command_sha256"]
        same_telemetry = current["telemetry_sha256"] == previous["telemetry_sha256"]
        evidence = {}
        if early:
            same_gains = current["steering_sha256"] == previous["steering_sha256"]
            if not latest:
                check(previous["shadow_start_steps"] == 0, "baseline shadow start")
            evidence = dict(
                same_gains=same_gains,
                first_shadow_start_s=current["first_shadow_start_s"],
                shadow_start_steps=current["shadow_start_steps"],
            )
            if not latest and current["shadow_start_steps"] == 0:
                check(same_gains and same_commands, f"unrelated command: {name} {seed}")
            same_commands = same_commands and same_gains
        check(not same_commands or same_telemetry, f"state mismatch: {name} {seed}")
        if (latest or (recovery and not early)) and current["recovery_hold_s"] is None:
            check(
                same_commands and same_telemetry, f"unrelated decision: {name} {seed}"
            )
        yield dict(
            name=name,
            **evidence,
            same_commands=same_commands,
            same_telemetry=same_telemetry,
            estimate_steps=current["estimate_steps"],
            scope=current["scope"],
            seed=seed,
            delta_km=current["delta_km"],
            training_seed=current["training_seed"],
            first_hold_s=current["return_hold_start_s"],
            recovery_hold_s=current["recovery_hold_s"],
            **{
                f"{label}_{key}": record[field]
                for label, record in ((before, previous), (after, current))
                for key, field in (
                    ("archive", "id"),
                    ("depleted", "stopped"),
                    ("deliveries", "full_deliveries"),
                )
            },
            **{f"delta_{k}": current[k] - previous[k] for k in b.METRICS},
            **b.outcome(current, previous),
        )


def observation_batches(root, runs):
    """Separate image shortfalls from downlink shortfalls in the final holdout.

    Attribute images to their scheduled batch even if downlink occurs later.
    Early termination leaves the remaining windows in the denominator.
    """
    for r in runs:
        with ZipFile(b.audit.parent_path(r["id"], root)) as z:
            raw = z.read(f"{r['seed']}/{r['arm']}.json")
        check(hashlib.sha256(raw).hexdigest() == r["raw_sha256"], "window trace")
        frames = json.loads(raw)["frames"]
        last = frames[-1]
        entry = next(i for i, f in enumerate(frames) if f["sunlight"] == 0)
        images, received = last["image_mb"], last["received_mb"]
        check(len(images) == len(received) == 6, "two observation batches")
        result = {
            k: r[k]
            for k in (
                "scope",
                "id",
                "seed",
                "arm",
                "training_seed",
                "energy_seed",
                "eclipse_lead_s",
                "delta_km",
                "raw_sha256",
            )
        }
        result.update(
            end_s=last["seconds"],
            first_umbra_s=entry,
            entry_soc=frames[entry]["soc"],
            generation_to_entry_wh=sum(f["solar_w"] for f in frames[1 : entry + 1])
            / 3600,
            backlog_7200_mb=frames[7200]["backlog_mb"] if len(frames) > 7200 else None,
        )
        for i, (image, sent) in enumerate(zip(images, received), 1):
            result[f"image_{i}_mb"] = image
            result[f"received_{i}_mb"] = sent
        for j in range(2):
            name = f"batch_{j + 1}_"
            ix = range(3 * j, 3 * j + 3)
            period = frames[7200 * j + 1 : 7200 * (j + 1) + 1]
            result[name + "samples"] = len(period)
            result[name + "delivered"] = sum(received[i] == 24 for i in ix)
            result[name + "unsent"] = sum(
                images[i] == 24 and received[i] < 24 for i in ix
            )
            result[name + "partial"] = sum(0 < images[i] < 24 for i in ix)
            result[name + "missed"] = sum(images[i] == 0 for i in ix)
            result[name + "slew_s"] = sum(
                f["error_deg"] > 3 or f["rate_dps"] > 0.5 for f in period
            )
        check(
            result["batch_1_delivered"] + result["batch_2_delivered"]
            == int(r["full_deliveries"]),
            "deliveries by batch",
        )
        check(
            result["batch_1_slew_s"] + result["batch_2_slew_s"] == float(r["slew_s"]),
            "slew by batch",
        )
        yield result
        del frames, period, raw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--base-index", type=Path, default=DOCS / "segmented" / INDEX)
    parser.add_argument("--index", type=Path, default=DOCS / "return" / INDEX)
    parser.add_argument(
        "--recovery-index",
        type=Path,
        help="Compare the extra Sun recovery check with the measured-time policy.",
    )
    parser.add_argument(
        "--early-index",
        type=Path,
        help="Compare shadow starts to the same recovery controller in sunlight.",
    )
    parser.add_argument(
        "--current-index",
        type=Path,
        help="Compare current to full-interval acceleration authority.",
    )
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows = verify(
        args.root,
        args.index,
        args.base_index,
        args.jobs,
        args.recovery_index,
        args.early_index,
        args.current_index,
    )
    recovery = bool(args.recovery_index)
    early = bool(args.early_index)
    latest = bool(args.current_index)
    pairs = list(compare(rows, recovery, early, latest))
    expected = 315 if latest else 225 if recovery else 135
    check(len(pairs) == expected and len(rows) == 8 * expected, "missing pairs")
    groups = []
    target, reference = comparison_tags(recovery, early, latest)
    for tag in (target, reference):
        method = MODES[tag]
        subset = [
            r
            for r in rows
            if (r["name"][0] if r["name"][:2] in ("M-", "R-", "S-", "T-") else "F")
            == tag
        ]
        profile = {"turn_budget": method}
        if latest:
            profile = dict(
                sun_start="early", turn_budget="current" if tag == "T" else "recovery"
            )
        elif early:
            profile = dict(
                sun_start="early" if tag == "S" else "step", turn_budget="recovery"
            )
        groups.extend(
            dict(**profile, **g)
            for g in b.summarize(subset)
            if g["group"] == "all"
            or (
                g["scope"].startswith(("holdout_", "independent_"))
                and g["group"].startswith("team-")
            )
        )
    args.out.mkdir(exist_ok=True, parents=True)
    for key, content in (("runs", rows), ("pairs", pairs), ("groups", groups)):
        b.audit.write_table(args.out / (b.PREFIX + key + ".csv"), content)
    if recovery:
        # Repeated offsets for one initial state share one bootstrap draw.
        cohort = "independent" if latest else "holdout"
        chosen = [
            r
            for r in rows
            if r["name"].startswith(target + "-")
            and r["scope"].startswith(cohort + "_")
        ]
        controls = list(b.paired(chosen))
        check(len(controls) == 90 * 3, "holdout controls")
        together = [dict(r, scope=cohort) for r in controls]
        intervals = list(
            b.uncertainty(
                controls + together,
                scopes=(
                    (cohort, 3),
                    (cohort + "_75", 1),
                    (cohort + "_120", 1),
                    (cohort + "_180", 1),
                ),
            )
        )
        check(len(intervals) == 4 * 3 * len(b.METRICS), "holdout intervals")
        b.audit.write_table(args.out / (b.PREFIX + "intervals.csv"), intervals)
        if latest:
            windows = list(observation_batches(args.root, chosen))
            check(len(windows) == 90 * 4, "window sample count")
            b.audit.write_table(args.out / (b.PREFIX + "windows.csv"), windows)
    print(
        "Verified",
        len(pairs),
        "paired reserve decisions,",
        sum(r["frames"] for r in rows),
        "frames incl. reused controls.",
    )


if __name__ == "__main__":
    main()
