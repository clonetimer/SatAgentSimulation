# 用途为对照相同姿态机动中的执行机构表现。
# 参数包括两组归档、训练目录和策略名称。
# 输出为逐次机动对比表。
"""Pair V5 maneuvers after independent raw-frame validation.

No simulator, PPO package or web server is needed. Pass --against to compare
two steering laws with one frozen policy, or omit it to compare two actuator
sets within the same export. A source ZIP is mandatory for holdouts.
"""

import argparse
import hashlib
import json
import zipfile
from pathlib import Path
from statistics import mean

if __package__:
    from .validate_v5_momentum import audit, check, write_rows
else:
    from validate_v5_momentum import audit, check, write_rows


# Diagnostic only. This is 10% of one nominal 10 N m s rotor, not a
# hardware alarm, a singularity test, or a new fine pointing criterion.
WEAK_NMS = 1.0
METRICS = (
    "passed",
    "success",
    "elapsed_s",
    "stopped",
    "stop_reason",
    "total_wh",
    "min_soc",
    "peak_rpm",
    "guard_s",
    "leg_tail_rms_deg",
    "torque_peak_nm",
    "combined_peak_nm",
    "cmg_peak_nm",
    "switch_count",
    "cmg_s",
    "cmg_wh",
    "gimbal_peak_rad_s",
    "gimbal_over_s",
    "gimbal_limit_s",
    "first_gimbal_limit_s",
    "cruise_s",
    "peak_extra_nm",
    "peak_cruise_rad_s",
    "cruise_gimbal_limit_s",
    "active_min_steering",
    "t_min_steering_s",
    "opposition_nms",
    "score",
    "samples",
    "step_residual",
)


def exposure(frames):
    """Hold the steering status sampled at the left edge of each interval."""
    first = None
    total = 0.0
    for a, b in zip(frames, frames[1:]):
        if a["cmg_active"] and a["cmg_steering_margin"] < WEAK_NMS:
            if first is None:
                first = a["seconds"]
            total += b["seconds"] - a["seconds"]
    return total, first


def share_recovery(frames):
    """Seconds of intervention and the first peak in percentage points."""
    if "cmg_share_relief" not in frames[0]:
        return {}
    peak = 0.0
    when = None
    total = 0.0
    for i, frame in enumerate(frames):
        extra = frame["cmg_share_relief"]
        if extra > peak:
            peak = extra
            when = frame["seconds"]
        if extra > 0 and i + 1 < len(frames):
            total += frames[i + 1]["seconds"] - frame["seconds"]
    return dict(share_recovery_s=total, share_peak_pp=100 * peak, share_peak_s=when)


def common(a, b):
    check(len(a) == len(b) and len(a) > 0, "mismatched timeline")
    pairs = []
    for x, y in zip(a, b, strict=True):
        for key in ("stage", "start_s", "end_s", "kind"):
            check(x[key] == y[key], "different maneuver interval")
        if x["settled_s"] is not None and y["settled_s"] is not None:
            pairs.append((float(x["settled_s"]), float(y["settled_s"])))
    if not pairs:
        return 0, None, None
    return len(pairs), mean(x for x, _ in pairs), mean(y for _, y in pairs)


def identity(a, b):
    check(
        a.get("policy_source", a["id"]) == b.get("policy_source", b["id"]),
        "different checkpoints",
    )
    for field in ("policy", "settings", "wheel_profile", "mission", "training_seed"):
        check(a[field] == b[field], f"unpaired {field}")
    left = {c["seed"]: c["case"] for c in a["cases"]}
    right = {c["seed"]: c["case"] for c in b["cases"]}
    check(
        left == right and len(left) == len(a["cases"]) == len(b["cases"]),
        "unpaired seeds or initial states",
    )
    if a.get("cmg") and b.get("cmg"):

        def hardware(doc):
            return {
                k: v
                for k, v in doc["cmg"].items()
                if k
                not in {
                    "steering",
                    "cruise",
                    "rate_law",
                    "max_slew_rate_rad_s",
                    "gyro_fraction",
                    "damping_sq",
                }
            }

        check(hardware(a) == hardware(b), "different CMG hardware")


def archive(path, training_dir):
    runs, stages = audit(path, training_dir, strict=True)
    return paths_and_data(path, runs, stages)


def paths_and_data(path, runs, stages):
    with zipfile.ZipFile(path) as z:
        summary = json.loads(z.read("summary.json"))
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return summary, path, digest.hexdigest(), runs, stages


def maneuvers(mission, run, rows):
    """Count every scheduled maneuver; do not score idle time as a slew."""
    recorded = {r["stage"]: r for r in rows}
    check(len(recorded) == len(rows), "duplicate stage")
    sections = []
    for i, leg in enumerate(mission["timeline"]):
        start = leg["start"] * mission["period_s"]
        end = leg["end"] * mission["period_s"]
        source = recorded.pop(i, None)
        if start < run["elapsed_s"]:
            check(
                source is not None
                and source["kind"] == leg["kind"]
                and source["start_s"] == start
                and source["end_s"] == min(end, run["elapsed_s"]),
                "missing or misaligned executed interval",
            )
        else:
            check(run["stopped"] and source is None, "unexplained missing stage")
        if leg["kind"] == "slew":
            sections.append(
                dict(
                    stage=i,
                    kind="slew",
                    start_s=start,
                    end_s=end,
                    settled_s=source["settled_s"]
                    if source and source["complete"]
                    else None,
                )
            )
    check(not recorded and len(sections) == run["leg_count"], "unplanned stage")
    check(
        sum(row["settled_s"] is not None for row in sections) == run["passed"],
        "stage totals",
    )
    return sections


def arm(bundle, key):
    d, path, digest, runs, stages = bundle
    result = {}
    with zipfile.ZipFile(path) as z:
        for r in runs:
            if r["branch"] != key:
                continue
            seed = r["seed"]
            check(
                r["archive"] == d["id"] and seed not in result,
                "duplicate or wrong trace",
            )
            legs = [t for t in stages if t["branch"] == key and t["seed"] == seed]
            legs = maneuvers(d["mission"], r, legs)
            cmg = d.get("cmg") if key.startswith("cmg_") else None
            out = dict(
                archive=d["id"],
                sha256=digest,
                branch=key,
                steering=(
                    cmg.get("cruise", {}).get("mode")
                    or cmg.get("steering", {}).get("mode")
                    or cmg.get("rate_law", "fixed")
                )
                if cmg
                else "wheels",
            )
            out.update({f: r.get(f) for f in METRICS})
            if cmg:
                frames = json.loads(z.read(f"{seed}/{key}.json"))["frames"]
                out["weak_s"], out["weak_first_s"] = exposure(frames)
                out.update(share_recovery(frames))
            result[seed] = (legs, out)
    check(set(result) == {c["seed"] for c in d["cases"]}, f"missing {key}")
    return result


def compare(left, right, a="learned", b="cmg_learned"):
    d = left[0]
    identity(d, right[0])
    lhs, rhs = arm(left, a), arm(right, b)
    for seed in sorted(lhs):
        lturns, x = lhs[seed]
        rturns, y = rhs[seed]
        n, t1, t2 = common(lturns, rturns)
        equal_time = x["elapsed_s"] == y["elapsed_s"]
        yield dict(
            training_seed=d["training_seed"],
            seed=seed,
            root=d.get("policy_source", d["id"]),
            profile=d["wheel_profile"],
            targets=json.dumps(d["mission"]["targets_deg"], separators=(",", ":")),
            window_s=d["mission"]["leg_steps"] * d["mission"]["period_s"],
            segments=len(lturns),
            paired=n,
            left_paired_s=t1,
            right_paired_s=t2,
            equal_duration=int(equal_time),
            **{"left_" + k: v for k, v in x.items()},
            **{"right_" + k: v for k, v in y.items()},
        )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("archive", type=Path)
    ap.add_argument("--against", type=Path)
    ap.add_argument("--training-dir", type=Path)
    ap.add_argument("--left", default="learned")
    ap.add_argument("--right", default="cmg_learned")
    ap.add_argument("--output", required=True, type=Path)
    args = ap.parse_args()
    left = archive(args.archive, args.training_dir)
    right = archive(args.against, args.training_dir) if args.against else left
    records = list(compare(left, right, args.left, args.right))
    write_rows(args.output, records)
    n = sum(r["paired"] for r in records)
    m = sum(r["segments"] for r in records)
    print(f"{len(records)} seeds, {n} common settled intervals out of {m}")
    for side in ("left", "right"):
        total = sum(r[side + "_passed"] for r in records)
        paired = sum((r[side + "_paired_s"] or 0) * r["paired"] for r in records)
        seconds = f"{paired / n:.3f} s" if n else "n/a"
        energy = mean(r[side + "_total_wh"] for r in records)
        print(
            f"{side}: {total}/{m} settled, paired mean {seconds}, actual mean {energy:.5f} Wh"
        )
    if any(not r["equal_duration"] for r in records):
        print("Unequal durations. Do not infer energy savings from truncated runs.")


if __name__ == "__main__":
    main()
