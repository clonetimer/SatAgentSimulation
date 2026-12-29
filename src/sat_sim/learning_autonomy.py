"""V5 RL-A...F. Portable control contract shared by worker, service and replay.

A policy contains only finite numbers and a feature/action schema. Never
deserialize a torch or SB3 object supplied by a client or an archive.
"""

from __future__ import annotations

from math import isfinite
from statistics import fmean
import numpy as np

FORMAT = "v5-autonomy-1"
PHASE_CURRICULUM = "terminal-states-v2"
ORBIT_CURRICULUM = "orbit-diversity-v2"
MISSION_MAP = "decision-40s-v1"
ARMS = ("rule", "prior", "ppo")
COMBINED = ("rule", "ppo", "hierarchy")
COOPERATIVE = (*COMBINED, "joint")
ENERGY = ("rule", "fixed", "joint", "energy")
ATTITUDE = ("A", "B", "C", "D")
ORBIT = ("E", "F")
STAGES = ATTITUDE + ORBIT
DEFAULT_TARGETS = [[0.0, 0.0, 150.0], [0.0, 0.0, 135.0], [60.0, 10.0, -15.0]]
NOISE = dict(attitude_sigma_deg=0.012, gyro_sigma_dps=0.002, disturbance_mnm=1.0)
# The first vector describes the last received measurement at decision time.
ATT_OBS = (
    "log_error",
    "cmg_active",
    "speed",
    "closing",
    "wheel_peak",
    "cluster_h",
    "leg_remaining",
    "hold_remaining",
    "wheel_load",
    "charge_margin",
    "solar",
    "closing_fraction",
    "failed_motor",
    "affected_axis",
    "axis_load",
)
PHASES = ("accelerate", "coast", "brake", "fine")
BURNS = ("coast", "prograde_short", "prograde", "retrograde_short", "retrograde")
ORBIT_OBS = (
    "a_gap",
    "ecc_cos",
    "ecc_sin",
    "tangential_need",
    "radial_gap",
    "radius_error",
    "ecc_amplitude",
    "time_left",
    "fuel",
    "soc",
    "sunlight",
    "sin_phase",
    "cos_phase",
)
MISSION_OBS = (
    "observing",
    "contact",
    "pending",
    "acquired",
    "delivered",
    "target_in",
    "station_in",
    "target_alignment",
    "station_alignment",
    "sun_alignment",
    "body_rate",
    "window_remaining",
    "pass_remaining",
)
HEADS = {
    "A": (("rw", "cmg"),),
    "B": (("rw", "cmg"), PHASES),
    "C": (("rw", "cmg"), PHASES, ("full", "half", "economy")),
    "D": (("rw", "cmg"), ("nominal", "partial", "reallocate")),
    "E": (BURNS,),
    "F": (BURNS + ("observe", "downlink", "charge"),),
}


def curriculum_for(stage):
    if stage in ("B", "C"):
        return PHASE_CURRICULUM
    if stage in ORBIT:
        return ORBIT_CURRICULUM
    return None


def schema(stage):
    fields = (
        ATT_OBS
        if stage in ATTITUDE
        else ORBIT_OBS + (MISSION_OBS if stage == "F" else ())
    )
    return dict(features=list(fields), actions=[list(g) for g in HEADS[stage]])


def require(value, reason):
    if not value:
        raise ValueError(reason)


def mission_features(obs):
    """Resolve small backlogs and short opportunities on a 40 s decision clock."""
    x = np.asarray(obs, dtype=np.float32)
    timing = x[..., 18:20] * (600.0 / 40.0)
    backlog = x[..., 15:16] * (72.0 / (0.3 * 40.0))
    return np.concatenate(
        (x, np.clip(1 - timing, 0, 1), np.clip(backlog, 0, 1)), axis=-1
    )


def actor(policy, stage):
    """Reproduce deterministic MultiCategorical decisions, including ties."""
    layout = schema(stage)
    require(
        policy.get("format") == FORMAT
        and policy["stage"] == stage
        and policy["schema"] == layout,
        "Policy contract mismatch",
    )
    sizes = [len(g) for g in HEADS[stage]]
    clock = policy.get("feature_map")
    require(
        clock is None or (stage == "F" and clock == MISSION_MAP),
        "Unknown actor feature map",
    )
    width = len(layout["features"])
    return dense_actor(policy, width, sizes, clock)


def dense_actor(policy, width, sizes, clock=None):
    """Portable implementation of the two-layer tanh policies used by V5."""
    dims = [width + (3 if clock else 0), 48, 48, sum(sizes)]
    parts = []
    for layer, d0, d1 in zip(policy["layers"], dims[:-1], dims[1:], strict=True):
        w, b = (np.asarray(layer[k], dtype=np.float32) for k in ("weight", "bias"))
        require(
            w.shape == (d1, d0)
            and b.shape == (d1,)
            and np.isfinite(w).all()
            and np.isfinite(b).all(),
            "Invalid actor coefficients",
        )
        parts.append((w, b))

    def predict(obs):
        x = np.asarray(obs, dtype=np.float32)
        require(
            x.shape == (width,) and np.isfinite(x).all(), "Invalid policy observation"
        )
        if clock:
            x = mission_features(x)
        for i, (w, b) in enumerate(parts):
            x = w @ x + b
            if i != len(parts) - 1:
                x = np.tanh(x)
        groups = np.split(x, np.cumsum(sizes)[:-1])
        return [int(np.argmax(item)) for item in groups]

    return predict


def decision(stage, action):
    require(
        len(action) == len(HEADS[stage])
        and all(
            isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(group)
            for i, group in zip(action, HEADS[stage])
        ),
        "Invalid decision",
    )
    return [group[j] for group, j in zip(HEADS[stage], action, strict=True)]


def stage_reward(
    stage, base_terms, wheel_wh, soc, fault_fraction, *, previous_soc=None
):
    """Charge uncompressed wheel work and avoid a preference for early termination.

    The legacy robust score deliberately saturates the wheel cost. Recover
    some of that tail in high-power intervals. Charge the *interval* once,
    whether or not a handover occurred. No credit for cycling actuators.
    """
    terms = dict(base_terms)
    if stage in ("A", "C", "D"):
        active_j = max(0.0, wheel_wh * 3600 - 3 * 0.4 * 4)
        extra = max(0.0, 0.012 * active_j + terms["energy"])
        terms["wheel_work"] = -0.45 * extra
    if stage == "B":
        # Holding early is worth more than a transient crossing.
        terms["agility"] = 0.55 * terms["holding"] + 0.6 * terms["damping"]
    if stage == "C" and previous_soc is not None:
        # Value the actual change in stored joules, including generation,
        # all loads and battery clipping. Price scarcity before the decision.
        scarcity = 1 + min(2.0, max(0.0, (0.65 - previous_soc) / 0.15))
        terms["balance"] = 0.00125 * scarcity * (soc - previous_soc) * 80 * 3600
    elif stage == "C":
        # Preserve the original reward when replaying a frozen v1 policy.
        scarcity = 1 + min(2.0, max(0.0, (0.65 - soc) / 0.15))
        active = 0.012 * max(0.0, wheel_wh * 3600 - 4.8) - terms["cmg"] - terms["rods"]
        terms["reserve"] = -0.35 * scarcity * active
    if stage == "D":
        terms["continuity"] = fault_fraction * (terms["holding"] + terms["tracking"])
    return terms


def aggregate(stage, cases):
    fields = ["score", "min_soc", "final_soc", "elapsed_s"]
    if stage in ATTITUDE:
        fields += [
            "total_wh",
            "energy_wh",
            "cmg_wh",
            "coil_wh",
            "peak_rpm",
            "switch_count",
            "low_return_count",
            "peak_wheel_w",
            "leg_tail_rms_deg",
            "mean_error_deg",
            "high_work_wh",
            "failed_rms_deg",
            "reassigned_nms",
            "recovery_s",
            "post_fault_s",
        ]
    else:
        fields += [
            "fuel_used_g",
            "fuel_left_g",
            "dv_mps",
            "axis_error_m",
            "radial_error_m",
            "ecc_amplitude_m",
            "firings",
            "burn_s",
            "captured_s",
            "generated_mb",
            "delivered_mb",
            "backlog_mb",
            "net_wh",
            "slew_s",
            "solar_wh",
            "full_deliveries",
        ]
    results = {}
    energy = stage == "F" and "energy" in cases[0]
    combined = stage == "F" and ("hierarchy" in cases[0] or energy)
    if combined:
        fields.append("attitude_wh")
    arms = COMBINED if combined else ARMS
    if combined and "joint" in cases[0]:
        arms = ENERGY if energy else COOPERATIVE
    for arm in arms:
        rows = [c[arm] for c in cases]
        d = dict(
            count=len(rows),
            success=sum(r["success"] for r in rows),
            stopped=sum(r["stopped"] for r in rows),
        )
        for key in fields:
            vals = [r[key] for r in rows if r.get(key) is not None]
            require(all(isfinite(x) for x in vals), "Non-finite metric")
            d[key] = fmean(vals) if vals else None
        if stage in ATTITUDE:
            d["passed"] = sum(r["passed"] for r in rows)
            d["leg_count"] = sum(r["leg_count"] for r in rows)
            common = []
            for sample in cases:
                for group in zip(*(sample[a]["legs"] for a in ARMS)):
                    if all(leg["settled_s"] is not None for leg in group):
                        common.append(group[ARMS.index(arm)]["settled_s"])
            d["common_legs"] = len(common)
            d["matched_s"] = fmean(common) if common else None
        else:
            d["captures"] = sum(r["captured_s"] is not None for r in rows)
            d["orbit_success"] = sum(r["orbit_success"] for r in rows)
        results[arm] = d
    return results
