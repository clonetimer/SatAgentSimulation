# 用途为核对不同机动角度的单轴配对实验。
# 参数包括角度扫描归档、训练目录和基准样本。
# 输出为交接及制动差异表。
"""Audit a paired single-axis V5 slew sweep using only exported ZIPs.

Each angle must have the same frozen policy, hardware, environment, seeds
and initial states. Positive time / energy deltas favor the hybrid platform.
Only time pairs that met the dwell criterion, and energy pairs that actually
ran the full window, are scored. With a joint-policy checkpoint the CSV
also includes its rule and PPO allocation arms (eco_ and joint_). Supply
--original with the corresponding conventional wheel runs for a three-way
comparison. Each unchanged hybrid telemetry member must be byte-identical.
"""

import argparse
import json
import zipfile
from pathlib import Path
from statistics import mean

if __package__:
    from .compare_v5_cmg import archive, check, compare, write_rows
else:
    from compare_v5_cmg import archive, check, compare, write_rows


def experiment(doc):
    """Separate the one changing input from conditions shared across the sweep."""
    mission = doc["mission"]
    legs = mission["timeline"]
    check(
        len(legs) == 1
        and legs[0]["kind"] == "slew"
        and mission["targets_deg"] == [legs[0]["target_deg"]]
        and mission["rest_s"] == 0
        and mission["cycles"] == 1,
        "one slew per archive required",
    )
    coordinates = [
        (k, a)
        for k, a in zip(("roll", "pitch", "yaw"), legs[0]["target_deg"], strict=True)
        if a
    ]
    check(len(coordinates) == 1, "one non-zero absolute target angle required")
    check(doc.get("cmg") and doc.get("policy_source"), "expected frozen CMG evaluation")
    same = {
        k: doc[k]
        for k in (
            "task",
            "version",
            "packages",
            "settings",
            "policy",
            "policy_source",
            "training",
            "training_seed",
            "cmg",
            "wheel_profile",
        )
    }
    same["mission"] = {
        k: v
        for k, v in mission.items()
        if k
        not in {"target_deg", "target_mrp", "targets_deg", "targets_mrp", "timeline"}
    }
    same["cases"] = {c["seed"]: c["case"] for c in doc["cases"]}
    return coordinates[0], same


def matched(reference, candidate):
    for key in reference:
        check(reference[key] == candidate[key], "unpaired sweep " + key)


def handover(frames, hold_s):
    eligible = next((f for f in frames if f["seconds"] >= hold_s), None)

    def first(event):
        return next((f["seconds"] for f in frames if f["cmg_switch"] == event), None)

    return dict(
        initial_error_deg=frames[0]["error_deg"],
        eligible_s=eligible["seconds"] if eligible else None,
        measured_at_eligible_deg=eligible["measured_error_deg"] if eligible else None,
        takeover_s=first("slew"),
        handback_s=first("fine"),
    )


def deltas(p):
    valid_time = p["paired"] == 1
    full = (
        not p["left_stopped"]
        and not p["right_stopped"]
        and p["left_elapsed_s"] == p["right_elapsed_s"] == p["window_s"]
    )
    return dict(
        earlier_s=p["left_paired_s"] - p["right_paired_s"] if valid_time else None,
        saved_wh=p["left_total_wh"] - p["right_total_wh"] if full else None,
    )


def index_originals(paths):
    originals = {}
    for path in paths:
        with zipfile.ZipFile(path) as z:
            point, _ = experiment(json.loads(z.read("summary.json")))
        check(point not in originals, f"duplicate original target {point}")
        originals[point] = path
    return originals


def check_brake_pair(original, current):
    """Only the wheel-only braking law may change between the two jobs."""
    before, source = original[:2]
    after, candidate = current[:2]
    mission = dict(after["mission"])
    brake = mission.pop("wheel_brake", {})
    check(brake.get("mode") == "stopping-distance-v1", "expected early braking")
    check(mission == before["mission"], "different original mission")
    # Reuse the same comparison guards, including versions and random states.
    _, reference = experiment(before)
    _, conditions = experiment(dict(after, mission=mission))
    matched(reference, conditions)

    def hybrid_members(z):
        return sorted(n for n in z.namelist() if "/cmg_" in n and n.endswith(".json"))

    with zipfile.ZipFile(source) as old, zipfile.ZipFile(candidate) as new:
        names = hybrid_members(old)
        check(names and names == hybrid_members(new), "different hybrid branches")
        for name in names:
            check(old.read(name) == new.read(name), f"hybrid data changed in {name}")


def sweep(paths, training_dir=None, originals=None):
    prior = index_originals(originals) if originals is not None else None
    reference = None
    seen = set()
    for path in paths:
        bundle = archive(path, training_dir)
        doc, _, _, runs, _ = bundle
        point, conditions = experiment(doc)
        check(point not in seen, f"duplicate target {point}")
        seen.add(point)
        if prior is not None:
            check(point in prior, f"missing original target {point}")
            old = archive(prior.pop(point), training_dir)
            check_brake_pair(old, bundle)
            previous = {r["seed"]: r for r in old[3] if r["branch"] == "learned"}
        check(all(r["source"] == "matched" for r in runs), "unmatched checkpoint")
        pairs = list(compare(bundle, bundle))
        # The noise streams and dynamics were checked by audit(). Also pin the
        # measured initial state and CMG rotor states across all target changes.
        initial = conditions["initial"] = {}
        records = []
        with zipfile.ZipFile(path) as z:
            for p in pairs:
                seed = p["seed"]
                frames = json.loads(z.read(f"{seed}/cmg_learned.json"))["frames"]
                initial[seed] = {
                    k: frames[0][k]
                    for k in (
                        "sigma_bn",
                        "omega_rad_s",
                        "wheel_rad_s",
                        "soc",
                        "position_m",
                        "measured_sigma_bn",
                        "measured_omega_rad_s",
                        "disturbance_nm",
                        "cmg_angle_rad",
                        "cmg_rate_rad_s",
                        "cmg_spin_rad_s",
                    )
                }
                row = dict(
                    axis=point[0],
                    target_deg=point[1],
                    integrator=doc["mission"].get("integrator", "bsk-rk4"),
                    wheel_brake=doc["mission"].get("wheel_brake", {}).get("mode", ""),
                    motor_work=doc["mission"].get("motor_work", "legacy"),
                    training_integrator=doc["policy"]["mission"].get(
                        "integrator", "bsk-rk4"
                    ),
                    seed=seed,
                    **handover(frames, doc["cmg"]["hold_s"]),
                    **deltas(p),
                )
                checked = [r for r in runs if r["seed"] == seed]
                actual = {r["branch"]: r for r in checked}
                arms = {"wheel": p["left_branch"], "hybrid": p["right_branch"]}
                if doc["settings"].get("joint_allocation"):
                    arms.update(eco="cmg_eco", joint="cmg_joint")
                if prior is not None:
                    check(seed in previous, "missing original wheel-only branch")
                    row.update(original_archive=old[0]["id"], original_sha256=old[2])
                    actual["previous"] = previous[seed]
                    arms["original"] = "previous"
                for name, key in arms.items():
                    run = actual[key]
                    row[f"{name}_settled_s"] = run["settle_mean_s"]
                    for field in (
                        "success",
                        "stopped",
                        "elapsed_s",
                        "terminal_error_deg",
                        "peak_rpm",
                        "active_s",
                        "coil_wh",
                        "total_wh",
                        "score",
                        "leg_tail_rms_deg",
                        "combined_peak_nm",
                        "samples",
                    ):
                        row[f"{name}_{field}"] = run[field]
                row.update(
                    cmg_s=p["right_cmg_s"],
                    cmg_wh=p["right_cmg_wh"],
                    switch_count=p["right_switch_count"],
                    cmg_peak_nm=p["right_cmg_peak_nm"],
                    audited_runs=len(checked),
                    audited_frames=sum(r["samples"] for r in checked),
                    max_step_residual=max(r["step_residual"] for r in checked),
                    wheel_profile=p["profile"],
                    steering=p["right_steering"],
                    training_seed=p["training_seed"],
                    checkpoint=p["root"],
                    archive=p["left_archive"],
                    sha256=p["left_sha256"],
                )
                records.append(row)
        if reference is None:
            reference = conditions
        else:
            matched(reference, conditions)
        yield records
    check(not prior, "extra original targets")


def report(rows):
    def metric(field, digits):
        values = [r[field] for r in rows if r[field] is not None]
        if not values:
            return "n/a"
        return f"{mean(values):+.{digits}f} ({len(values)} paired)"

    n = len(rows)
    taken = sum(r["cmg_s"] > 0 for r in rows)
    both = sum((r["earlier_s"] or 0) > 0 and (r["saved_wh"] or 0) > 0 for r in rows)
    return (
        f"{rows[0]['axis']} {rows[0]['target_deg']:g} deg | CMG {taken}/{n} | "
        f"earlier s {metric('earlier_s', 2)} | saved Wh {metric('saved_wh', 5)} | "
        f"earlier and lower energy {both}/{n}"
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "archives",
        type=Path,
        nargs="+",
        help="frozen reassessment ZIPs, one per target",
    )
    ap.add_argument(
        "--training-dir", type=Path, help="folder with the original training export"
    )
    ap.add_argument(
        "--output",
        type=Path,
        required=True,
        help="paired CSV (one row per target and seed)",
    )
    ap.add_argument(
        "--original",
        type=Path,
        nargs="+",
        help="same targets and platform before wheel-only braking, in any order",
    )
    args = ap.parse_args()
    check(args.output.suffix.lower() == ".csv", "output must be a CSV")
    result = []
    for rows in sweep(args.archives, args.training_dir, args.original):
        print(report(rows), flush=True)
        result.extend(rows)
    write_rows(args.output, result)
    print(
        f"{len(result)} pairs, {sum(r['audited_frames'] for r in result)} audited frames"
    )


if __name__ == "__main__":
    main()
