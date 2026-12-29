# 用途为检验省去同一目标下单次往返切换的效果。
# 参数包括动态切换归档、复算目录与检查时段。
# 输出为切换前后轨迹核对结果和差异表。
"""Re-run a single omitted same-target round trip at a time.

Only primary-actuator requests during one excursion are replaced. All gain,
momentum, power and safety loops still run in Basilisk. Compare the current
target only. No branch, reward or label here is fed to PPO.
"""

import argparse
import hashlib
import json
import sys
from functools import lru_cache
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np

if __package__:
    from .validate_v5_momentum import (
        check,
        near,
        dyn,
        dynamic_charges,
        power,
        quat,
        relative,
        target_quat,
        write_rows,
    )
    from .validate_v5_switching import DYNAMIC_BRANCHES
    from .validate_v5_switching_history import digest
else:
    from validate_v5_momentum import (
        check,
        near,
        dyn,
        dynamic_charges,
        power,
        quat,
        relative,
        target_quat,
        write_rows,
    )
    from validate_v5_switching import DYNAMIC_BRANCHES
    from validate_v5_switching_history import digest


def classify(actual, alternate):
    """A faster but more expensive slew is a tradeoff, not wasted effort."""
    t0, t1 = actual["settled_s"], alternate["settled_s"]
    if t0 is None and t1 is None:
        return "unresolved"
    if t1 is None:
        return "required"
    if t0 is None:
        return "missed"
    energy = alternate["wh"] - actual["wh"]
    if t1 <= t0 and energy <= 1e-9:
        return "no_advantage"
    if t1 >= t0 and energy >= -1e-9:
        return "beneficial"
    return "tradeoff"


def measure(frames, leg, stopped):
    first, end = 8 * leg["start"], 8 * leg["end"]
    part = frames[first + 1 : end + 1]
    check(part, "omission stopped before the maneuver")
    theta, _ = relative(
        quat(np.asarray([f["sigma_bn"] for f in part])), target_quat(leg["target_deg"])
    )
    rates = np.degrees(np.linalg.norm([f["omega_rad_s"] for f in part], axis=1))
    near("pointing", theta, [f["error_deg"] for f in part])
    near("rate", rates, [f["rate_dps"] for f in part])
    bad = np.flatnonzero((theta > 0.1) | (rates > 0.01))
    i = int(bad[-1]) + 1 if bad.size else 0
    settled = (
        None
        if stopped or len(part) != end - first or len(part) - 1 - i < 40
        else 0.5 * (i + 1)
    )
    wh = sum(sum(f["wheel_w"]) + f["cmg_w"] + f["coil_w"] for f in part) / 7200
    near(
        "stage energy",
        wh,
        sum(part[-1][k] - frames[first][k] for k in ("energy_wh", "cmg_wh", "coil_wh")),
    )
    return dict(
        settled_s=settled, wh=wh, terminal_deg=float(theta[-1]), stopped=stopped
    )


def requests(run):
    return [a["request_cmg"] for a in run["actions"]]


def reversals(run):
    """Reconstruct all same-stage reversals from active flags, not reward tags."""
    prior = None
    frames = run["frames"]
    for i, f in enumerate(frames[1:], start=1):
        if f["cmg_active"] == frames[i - 1]["cmg_active"]:
            continue
        price = run["actions"][(i - 1) // 8]["handover"]
        if prior and frames[prior]["stage"] == f["stage"]:
            check(price["previous_s"] == frames[prior]["seconds"], "missing return")
            yield prior, i, price
        else:
            check(
                price["previous_s"] is None,
                "experiment expects distinct adjacent targets",
            )
        prior = i


def omit(run, begin, back, stop):
    schedule = requests(run)[:stop]
    check(len(schedule) == stop, "truncated request schedule")
    previous = run["frames"][begin - 1]["cmg_active"]
    check(
        schedule[(begin - 1) // 8] != previous
        and schedule[(back - 1) // 8] == previous,
        "handover inconsistent with its decision interval",
    )
    for t in range((begin - 1) // 8, (back - 1) // 8):
        schedule[t] = previous
    return schedule


def simulate(spec):
    # Keep the full episode length for noise streams even if only a prefix
    # is needed. Truncating the reset changes the gyro and torque sequences.
    from learning_momentum_native import MomentumEnv
    from learning_cmg_native import specification

    m = spec["mission"]
    seed = spec["sample"]
    hw = spec["hardware"]
    env = MomentumEnv(
        m["targets_deg"],
        m["leg_steps"],
        m["cycles"],
        seed,
        m["uncertainty"],
        spec["wheel_profile"],
        rest_s=m["rest_s"],
        switching=True,
    )
    try:
        env.governed = m["governed"]
        env.adaptive_slew = hw.get("rate_law") == "adaptive-v1"
        env.steering_reserve = bool(hw.get("steering"))
        check(
            specification(env.adaptive_slew, env.steering_reserve) == hw,
            "different CMG installation",
        )
        env.dynamic_contract = m["handover_cost"]
        env.handover_cost = env.dynamic_contract["points"]
        env.reset(options=dict(record=True, case_seed=seed))
        for cmg in spec["requests"]:
            _, _, done, _, _ = env.step(int(cmg))
            if done:
                break
        return dict(frames=env.frames, actions=env.actions, stop=env.end_reason)
    finally:
        env.close()


def validate(spec, run):
    f = run["frames"]

    @lru_cache(maxsize=None)
    def field(k):
        return np.array([s[k] for s in f])

    req = spec["requests"]
    check(
        requests(run) == req[: len(run["actions"])]
        and (run["stop"] or len(f) == 1 + 8 * len(req)),
        "changed request or duration",
    )
    near("sample clock", field("seconds"), np.arange(len(f)) * 0.5)
    h = dyn.cluster(field, True, selector=True, requests=req[: len(run["actions"])])
    check(
        all((v["cmg_active"], v["cmg_switch"]) == e for v, e in zip(f, h, strict=True)),
        "interlock",
    )
    charges, _, _ = dynamic_charges(field, run["actions"], spec["mission"])
    near("replay price", [-a["terms"]["handover"] for a in run["actions"]], charges)
    power(field, True, True)
    error = dyn.integrate(field, True, spec["mission"]["integrator"])
    return error


def controlled_replay(directory, spec, verify_only):
    encoded = json.dumps(spec, sort_keys=True, allow_nan=False).encode()
    path = directory / (hashlib.sha256(encoded).hexdigest() + ".zip")
    if not path.exists():
        if verify_only:
            raise FileNotFoundError(path)
        run = simulate(spec)
        raw = json.dumps(run, allow_nan=False, separators=(",", ":"))
        tmp = path.with_suffix(".part")
        with ZipFile(tmp, "w", compression=ZIP_DEFLATED, compresslevel=2) as z:
            z.writestr("spec.json", encoded)
            z.writestr("trace.json", raw)
        tmp.replace(path)
    with ZipFile(path) as z:
        check(json.loads(z.read("spec.json")) == spec, "mismatched omission case")
        data = json.loads(z.read("trace.json"))
    return data, path, validate(spec, data)


def check_prefix(a, b, begin, back):
    check(len(b) > begin, "alternative lost the prefix")
    for i in range(begin):
        if a[i] != b[i]:
            check(
                i >= (begin - 1) // 8 * 8 + 1
                and dict(a[i], cmg_requested=b[i]["cmg_requested"]) == b[i],
                "history changed before handover",
            )
    for k in (
        "sigma_bn",
        "omega_rad_s",
        "wheel_rad_s",
        "soc",
        "cmg_angle_rad",
        "cmg_rate_rad_s",
        "cmg_spin_rad_s",
        "measured_sigma_bn",
        "measured_omega_rad_s",
    ):
        check(a[begin][k] == b[begin][k], "grant state mismatch")
    check(
        all(f["cmg_active"] == a[begin - 1]["cmg_active"] for f in b[begin : back + 1]),
        "excursion not suppressed",
    )
    for old, new in zip(a, b):
        check(
            old["disturbance_nm"] == new["disturbance_nm"],
            "disturbance sequence changed",
        )


def study(path, directory, verify_only):
    with ZipFile(path) as z:
        d = json.loads(z.read("summary.json"))
        m = d["mission"]
        check(
            d.get("policy_source")
            and d["settings"].get("dynamic_cost")
            and m["governed"]
            and m["motor_work"] == "interval-positive-v1"
            and not m["rest_s"],
            "requires a complete dynamic-cost evaluation without rest legs",
        )
        for case in d["cases"]:
            seed = case["seed"]
            cache = {}
            for branch in DYNAMIC_BRANCHES:
                key = f"{seed}/{branch}.json"
                run = json.loads(z.read(key))
                check(not case[branch]["stopped"], "incomplete factual path")
                count = 0
                for first, back, price in reversals(run):
                    count += 1
                    j = price["stage"]
                    leg = m["timeline"][j]
                    commands = omit(run, first, back, leg["end"])
                    index = bytes(commands)
                    if index not in cache:
                        spec = dict(
                            mission=m,
                            hardware=d["cmg"],
                            packages=d["packages"],
                            sample=seed,
                            wheel_profile=d["wheel_profile"],
                            requests=commands,
                        )
                        cache[index] = controlled_replay(directory, spec, verify_only)
                    alt, alt_path, residual = cache[index]
                    check_prefix(run["frames"], alt["frames"], first, back)
                    actual = measure(run["frames"], leg, False)
                    check(
                        actual["settled_s"] == case[branch]["legs"][j]["settled_s"],
                        "wrong observed settling",
                    )
                    alternate = measure(alt["frames"], leg, bool(alt["stop"]))
                    yield dict(
                        archive=d["id"],
                        seed=seed,
                        training_seed=d["training_seed"],
                        profile=d["wheel_profile"],
                        duration_s=m["duration_s"],
                        branch=branch,
                        stage=j,
                        first_s=first / 2,
                        back_s=back / 2,
                        temporary="CMG" if run["frames"][first]["cmg_active"] else "RW",
                        observed_kind=price["kind"],
                        gain_deg=price["gain_deg"],
                        actual_settled_s=actual["settled_s"],
                        omitted_settled_s=alternate["settled_s"],
                        actual_wh=actual["wh"],
                        omitted_wh=alternate["wh"],
                        actual_error_deg=actual["terminal_deg"],
                        omitted_error_deg=alternate["terminal_deg"],
                        stopped=alt["stop"],
                        effect=classify(actual, alternate),
                        alternative=alt_path.stem,
                        sha256=digest(alt_path),
                        frames=len(alt["frames"]),
                        residual=residual,
                    )
                check(count == case[branch]["return_count"], "missing round trip")
            print(path.name, seed, "unique interventions", len(cache), flush=True)


def probe(path, directory, verify_only, start):
    """Specificity check, separate from all on-policy performance statistics.

    Add exactly one 12 s CMG excursion after lock, on the same physical seed.
    This makes the low-return detector testable even when no policy chatters.
    """
    check(start >= 12 and start % 4 == 0, "probe start must be a decision time")
    with ZipFile(path) as z:
        d = json.loads(z.read("summary.json"))
        m = d["mission"]
        leg = m["timeline"][0]
        stage_end = leg["end"]
        index = start // 4
        first, back = 8 * index + 1, 8 * (index + 3) + 1
        check(
            d.get("policy_source")
            and d["settings"].get("dynamic_cost")
            and index + 3 < stage_end,
            "not an eligible probe",
        )
        for case in d["cases"]:
            seed = case["seed"]
            reference = json.loads(z.read(f"{seed}/cmg_dynamic.json"))
            facts = reference["frames"]
            base = measure(facts, leg, False)
            check(
                base["settled_s"] is not None
                and base["settled_s"] + 20 <= start
                and not any(
                    f["cmg_active"] or f["cmg_requested"]
                    for f in facts[first - 21 : 8 * stage_end + 1]
                ),
                "probe requires qualified, uninterrupted wheel trim",
            )
            commands = requests(reference)[:stage_end]
            commands[index : index + 3] = [True] * 3
            spec = dict(
                mission=m,
                hardware=d["cmg"],
                packages=d["packages"],
                sample=seed,
                wheel_profile=d["wheel_profile"],
                requests=commands,
            )
            trial, alt_path, residual = controlled_replay(directory, spec, verify_only)
            check_prefix(trial["frames"], facts, first, back)
            check(
                trial["frames"][first]["cmg_switch"] == "slew"
                and trial["frames"][back]["cmg_switch"] == "fine",
                "probe transfers were not executed",
            )
            event = trial["actions"][index + 3]["handover"]
            check(event["previous_s"] == first * 0.5, "unpaired probe")
            actual = measure(trial["frames"], leg, bool(trial["stop"]))
            yield dict(
                archive=d["id"],
                seed=seed,
                training_seed=d["training_seed"],
                added_s=first / 2,
                returned_s=back / 2,
                observed_kind=event["kind"],
                gain_deg=event["gain_deg"],
                extra_penalty=sum(
                    a["handover"]["penalty"]
                    for a in trial["actions"][index : index + 4]
                    if "handover" in a
                ),
                settled_s=base["settled_s"],
                with_extra_s=actual["settled_s"],
                wh=base["wh"],
                with_extra_wh=actual["wh"],
                delta_mwh=(actual["wh"] - base["wh"]) * 1000,
                effect=classify(actual, base),
                alternative=alt_path.stem,
                sha256=digest(alt_path),
                residual=residual,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument(
        "--probe-s",
        type=int,
        help="separate control trial: insert one 12 s switch after lock at this time",
    )
    args = parser.parse_args()
    if not args.verify_only:
        src = Path(__file__).resolve().parents[1] / "src"
        sys.path[:0] = [str(src / "sat_sim"), str(src)]
        args.directory.mkdir(exist_ok=True, parents=True)
    if args.probe_s is not None:
        rows = [
            r
            for p in args.archives
            for r in probe(p, args.directory, args.verify_only, args.probe_s)
        ]
    else:
        rows = [
            r for p in args.archives for r in study(p, args.directory, args.verify_only)
        ]
    write_rows(args.output, rows)
    print(
        "checked round trips",
        len(rows),
        "distinct alternatives",
        len({r["alternative"] for r in rows}),
    )


if __name__ == "__main__":
    main()
