"""Shared contract for V5 attitude trials with sensor and actuator constraints."""

from math import pi
from statistics import mean

import numpy as np

if __package__:
    from . import learning_attitude_core as core
else:
    import learning_attitude_core as core

TASK = "robust_attitude"
FORMAT = "v5-robust-attitude-1"
RETUNED = (0.5, -0.5)
DEFAULTS = dict(attitude_sigma_deg=0.012, gyro_sigma_dps=0.002, disturbance_mnm=1.0)
PROFILES = ("normal", "preloaded")
BRANCHES = ("baseline", "nominal", "compensated", "learned")
RPM = 30 / pi
GUARD_RPM = 0.5


def environment(seed, count, dt, config):
    """Three independent streams, precomputed so actions cannot alter future noise."""
    a, w, load = [
        np.random.default_rng(stream)
        for stream in np.random.SeedSequence([seed, 0xA775]).spawn(3)
    ]
    rotation = a.standard_normal((count, 3)) * np.deg2rad(config["attitude_sigma_deg"])
    gyro = w.standard_normal((count, 3)) * np.deg2rad(config["gyro_sigma_dps"])
    # Body-fixed bias plus slow periodic components. Bound the vector norm, not each axis.
    bias = load.normal(size=3)
    bias /= np.linalg.norm(bias)
    phase = load.uniform(0, 2 * pi, 3)
    t = np.arange(count)[:, None] * dt
    harmonic = np.sin(2 * pi * t / [37, 59, 83] + phase) / np.sqrt(3)
    torque = (0.65 * bias + 0.35 * harmonic) * (config["disturbance_mnm"] / 1000)
    return rotation, gyro, torque


def protect(requested, speeds, inertia, dt, limit):
    """Bound outgoing torque using the remaining wheel momentum for one native step.

    Reserve a small margin for the body angular acceleration coupling. Never
    clamp measured speeds, and always let a wheel brake when near its limit.
    """
    motor = np.clip(requested, -core.MOTOR_LIMIT, core.MOTOR_LIMIT)
    ceiling = limit - GUARD_RPM / RPM
    low = np.maximum(-core.MOTOR_LIMIT, (-ceiling - speeds) * inertia / dt)
    high = np.minimum(core.MOTOR_LIMIT, (ceiling - speeds) * inertia / dt)
    limited = np.clip(motor, low, high)
    return limited, abs(limited - motor) > 1e-10


def gain_command(state, residual):
    """Constrain the learned correction using measured error and wheel momentum.

    The reference schedule is also evaluated with zero correction, allowing the
    effect of the trained actor to be measured without changing compensation.
    """
    error = np.rad2deg(4 * np.arctan(np.linalg.norm(state[:3]) / 2))
    rpm = np.max(np.abs(state[6:9])) * 80 * RPM
    loaded = np.clip((rpm - 3600) / 1500, 0, 1)
    far = np.clip((error - 4) / 4, 0, 1)
    # High stored momentum limits useful transverse rate. Avoid driving the
    # cross-coupling beyond the authority of the transverse wheels in the slew.
    center = (1 - far) * np.array([0.84, -0.27]) + far * (
        loaded * np.array([-0.95, -0.46]) + (1 - loaded) * np.array([0.43, -0.46])
    )
    span = (1 - far) * np.array([0.24, 0.25]) + far * (
        loaded * np.array([0.09, 0.23]) + (1 - loaded) * np.array([0.75, 0.47])
    )
    return np.clip(center + span * residual, -1, 1)


def wheel_metrics(frames, limit, dt):
    speeds = np.abs([f["wheel_rad_s"] for f in frames])
    limiting = np.asarray([f["speed_limited"] for f in frames[1:]])
    return dict(
        guard_s=float(limiting.any(axis=1).sum() * dt),
        guard_axis_s=(limiting.sum(axis=0) * dt).tolist(),
        speed_saturated_s=float((speeds[1:].max(axis=1) >= limit).sum() * dt),
        peak_rpm=float(speeds.max() * RPM),
        peak_axis_rpm=(speeds.max(axis=0) * RPM).tolist(),
        speed_margin_rpm=float((limit - speeds.max()) * RPM),
    )


def aggregate(pairs):
    common = [
        p
        for p in pairs
        if all(
            p[b]["settled_s"] is not None for b in ("baseline", "nominal", "learned")
        )
    ]
    result = dict(count=len(pairs), all_settled=len(common))
    for b in BRANCHES:
        values = [p[b] for p in pairs]
        settled = [r["settled_s"] for r in values if r["settled_s"] is not None]
        result[b] = dict(
            **{
                k: mean(r[k] for r in values)
                for k in values[0]
                if isinstance(values[0][k], (int, float))
                and k not in ("settled_s", "first_entry_s")
            },
            settled_count=len(settled),
            settled_s=mean(settled) if settled else None,
            paired_settled_s=mean(p[b]["settled_s"] for p in common)
            if common and all(p[b]["settled_s"] is not None for p in common)
            else None,
            guard_count=sum(r["guard_s"] > 0 for r in values),
            overspeed_count=sum(r["speed_saturated_s"] > 0 for r in values),
        )
    return result
