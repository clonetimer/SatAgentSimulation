# 用途为根据全频遥测重建整星协同训练。
# 参数包括批量核验传入的训练归档和策略记录。
# 输出为耗电、任务表现与训练一致性结果。
"""Reconstruct RL-F hierarchy training from the paired full-rate ZIP entries."""

from functools import lru_cache
import hashlib
import json
import math

import numpy as np

if __package__:
    from . import validate_v5_momentum as audit
    from . import validate_v5_hierarchy as hierarchy
else:
    import validate_v5_momentum as audit
    import validate_v5_hierarchy as hierarchy

check, near = audit.check, audit.near


def sources(record, parent, seen):
    """All six original actors and the seventh learned policy must stay paired."""
    model = record["joint"]
    policy = model["actor"]
    seed, n = model["training_seed"], model["episodes"]
    check(
        record["stage"] == "F"
        and record["hierarchy"]["version"] == "rw-mission-v2"
        and policy["version"] == "joint-pointing-v1"
        and policy["schema"]["features"]
        == (
            "charge_margin illumination sun_alignment target_alignment station_alignment "
            "body_rate pending delivered target_in station_in remaining burn nadir "
            "optional_charge new_option prior_tracking previous_wheel_load"
        ).split()
        and policy["schema"]["actions"]
        == [["follow", "track"], ["expert", "expedite", "economy"]]
        and hierarchy.digest(policy) == model["sha256"]
        and model["algorithm"] == "PPO"
        and 0 < model["actor_change"] < math.inf
        and n in (4, 12, 30)
        and model["steps"] == 180 * n
        and model["costs"]
        == dict(slew_s=0.006, attitude_wh=6.0, low_margin=0.12, final_deficit=8.0)
        and [a["seed"] for a in model["history"]]
        == list(range(seed + 1, seed + n + 1)),
        "joint actor contract",
    )
    for e in record["hierarchy"]["experts"].values():
        seen.update(range(e["training_seed"], e["training_seed"] + e["episodes"] + 1))
        seen.update(c["seed"] for c in parent(e["id"])["cases"])
    check(seen.isdisjoint(range(seed, seed + n + 1)), "joint training overlaps parent")
    seen.update(range(seed, seed + n + 1))
    original = record
    if model["source"]:
        original = parent(model["source"])
        check(
            original["id"] == model["source"]
            and original["joint"]["source"] is None
            and model == dict(original["joint"], source=original["id"])
            and original["policy_source"] == record["policy_source"]
            and original["hierarchy"] == record["hierarchy"],
            "joint source, weights or frozen team changed",
        )
        seen.update(row["seed"] for row in original["cases"])
    # Rebuild the shuffled curriculum rather than accepting archived heights.
    rng = np.random.default_rng([seed, 0xEFA1])
    bins = (n + 2) // 3
    up, down = [
        rng.permutation((np.arange(bins) + rng.random(bins)) / bins) for _ in range(2)
    ]
    target = original["settings"]["delta_km"]
    plan = [
        v
        for i in range(bins)
        for v in (target, 0.5 + 1.5 * up[i], -0.5 - 1.5 * down[i])
    ][:n]
    near("training targets", [r["delta_km"] for r in model["history"]], plan, 1e-10)


def costs(trace):
    frames = trace["frames"][1:]

    def seconds(k):
        return np.array([f[k] for f in frames]).reshape(180, 40)

    time = np.count_nonzero(
        (seconds("error_deg") > 3) | (seconds("rate_dps") > 0.5), axis=1
    )
    watts = np.asarray([f["wheel_w"] for f in frames]).reshape(180, 40, 3)
    soc = seconds("soc")
    return dict(
        mission=np.asarray([a["reward"] for a in trace["actions"]]),
        slew_s=-0.006 * time,
        attitude_wh=-6.0 * watts.sum(axis=(1, 2)) / 3600,
        low_margin=-0.12 * np.maximum(0, 0.65 - soc.min(axis=1)),
        final_deficit=np.r_[np.zeros(179), -8 * max(0.0, 0.75 - soc[-1, -1])],
    )


def activity(trace, field):
    """Explain the maneuver time and energy trade independently of the learner."""
    # Propulsive and coast intervals hold the preceding attitude reference.
    # Count only actual switches between the two pointing laws, not updates
    # of the nadir direction or the first acquisition from the initial state.
    laws = [
        a["commands"][0] == "charge"
        for a in trace["actions"]
        if a["commands"][0] in ("charge", "observe", "downlink")
    ]
    soc = field("soc")
    flow = field("net_w")[1:] / 3600
    # A depleted battery can supply only part of the final second of demand.
    clipped = np.maximum(flow - (1 - soc[:-1]) * 80, 0).sum()
    shortfall = np.maximum(-flow - soc[:-1] * 80, 0).sum()
    near(
        "energy balance",
        flow.sum() - clipped + shortfall,
        (soc[-1] - soc[0]) * 80,
        1e-7,
    )
    rate = np.degrees(np.linalg.norm(field("omega_rad_s"), axis=1))
    sun = field("executed")[1:] == "charge"
    eclipsed = field("sunlight")[1:] == 0
    downlink = np.diff(field("delivered_mb")) > 0
    check(
        np.count_nonzero(downlink) == np.count_nonzero(field("service_w")[1:] == 20),
        "transmitter time",
    )
    return dict(
        reference_switches=sum(a != b for a, b in zip(laws, laws[1:])),
        attitude_travel_deg=float(0.5 * (rate[1:] + rate[:-1]).sum()),
        sun_requested_s=int(sun.sum()),
        eclipse_charge_s=int((sun & eclipsed).sum()),
        solar_clipped_wh=float(clipped),
        service_wh=float(field("service_w")[1:].sum() / 3600),
        full_soc_s=int((soc[1:] == 1).sum()),
        thrust_sha256=hashlib.sha256(
            field("thrust_n")[1:].astype("<f8").tobytes()
        ).hexdigest(),
        imaging_s=int(np.count_nonzero(field("service_w")[1:] == 12)),
        downlink_s=int(np.count_nonzero(downlink)),
        last_delivery_s=int(np.flatnonzero(downlink)[-1] + 1)
        if downlink.any()
        else None,
    )


def training(z, data, check_policy, orbit):
    """Sampled training actions are not greedy actions of the final checkpoint."""
    for trial in data["joint"]["history"]:
        key, delta = trial["seed"], trial["delta_km"]
        d = dict(
            data,
            settings=dict(stage="F", delta_km=delta),
            mission=dict(data["mission"], target_axis_m=6928136.6 + 1000 * delta),
        )
        first, reference = None, None
        for arm in ("hierarchy", "joint"):
            raw = z.read(f"training/{key}/{arm}.json")
            trace = json.loads(raw)
            check(
                (trace["strategy"], trace["seed"], trace["stage"]) == (arm, key, "F"),
                "training branch",
            )
            if first is None:
                first = trace["frames"][0]
            check(first == trace["frames"][0], "unmatched training initial state")
            check_policy("F", arm, trace["actions"], data["policy"])

            @lru_cache(None)
            def field(k):
                return np.asarray([f[k] for f in trace["frames"]])

            diagnostics = orbit(d, trial, arm, trace, field, sampled=True)
            field.cache_clear()
            terms = costs(trace)
            if arm == "hierarchy":
                reference = terms
            else:
                diffs = {k: v - reference[k] for k, v in terms.items()}
                steps = trace["actions"]
                check(
                    all(set(a["joint_terms"]) == set(diffs) for a in steps),
                    "joint reward components",
                )
                for k, expected in diffs.items():
                    near(k, [a["joint_terms"][k] for a in steps], expected, 1e-8)
                returns = np.cumsum(sum(diffs.values()))
                near(
                    "training reward clock",
                    [a["joint_return"] for a in steps],
                    returns,
                    1e-7,
                )
                near("training objective", trial["objective"], returns[-1], 1e-7)
            yield dict(
                id=data["id"],
                training_seed=data["training_seed"],
                joint_seed=data["joint"]["training_seed"],
                seed=key,
                arm=arm,
                delta_km=delta,
                frames=len(trace["frames"]),
                decisions=len(trace["actions"]),
                raw_sha256=hashlib.sha256(raw).hexdigest(),
                objective=trial["objective"] if arm == "joint" else None,
                **trial[arm],
                **diagnostics,
            )
