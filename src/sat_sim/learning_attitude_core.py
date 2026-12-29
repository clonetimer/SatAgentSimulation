"""Mission contract for V5 inertial slew and fine pointing. SI except angles and time labels."""

from math import exp, log1p
from statistics import mean

import numpy as np

TASK = "attitude"
FORMAT = "v5-attitude-1"
PERIOD = 4
SAMPLE = 0.5
LOCK_SECONDS = 20
ANGLE_DEG = 0.1
RATE_DPS = 0.01
MOTOR_LIMIT = 0.2
BASE_W = 0.4
EFFICIENCY = 0.5
FIXED = (7.0, 35.0)
GOAL = (60.0, 10.0, -15.0)
FEATURES = (
    "sigma_BR_1",
    "sigma_BR_2",
    "sigma_BR_3",
    "omega_x",
    "omega_y",
    "omega_z",
    "rw_x",
    "rw_y",
    "rw_z",
    "log_error",
    "log_rate",
    "closing",
    "time_left",
)
TERMS = ("tracking", "holding", "damping", "effort", "energy", "terminal")


def attitude_sample(seed):
    """Draw the original V5 initial state without importing the native runtime."""
    rng = np.random.default_rng(seed)
    axis = rng.normal(size=3)
    sigma = axis / np.linalg.norm(axis) * np.tan(np.deg2rad(rng.uniform(0, 12)) / 4)
    phase = rng.uniform(0, 2 * np.pi)
    return phase, dict(
        sigma_init=sigma.tolist(),
        omega_init=np.deg2rad(rng.uniform(-0.12, 0.12, 3)).tolist(),
        wheelSpeeds=rng.uniform(-120, 120, 3).tolist(),
    )


def preload_rpm(rng):
    return -rng.uniform(5700, 5960)


def gains(action):
    """Positive bounded gains. A zero action is the stock BSK-RL controller."""
    stiffness, damping = action
    if not (-1 <= stiffness <= 1 and -1 <= damping <= 1):
        raise ValueError("Invalid normalized feedback action")
    return FIXED[0] * exp(0.65 * stiffness), FIXED[1] * exp(0.4 * damping)


def features(error_mrp, omega, speeds, remaining):
    """All inputs are local current telemetry, the target and the task clock."""
    e = np.linalg.norm(error_mrp)
    w = np.linalg.norm(omega)
    closing = -np.dot(error_mrp, omega) / max(e * w, 1e-9)
    return np.asarray(
        [
            *(2 * np.asarray(error_mrp)),
            *(np.asarray(omega) / 0.06),
            *(np.asarray(speeds) / 80),
            log1p(np.degrees(4 * np.arctan(e)) / ANGLE_DEG) / 7,
            log1p(np.degrees(w) / RATE_DPS) / 6,
            closing,
            remaining,
        ],
        dtype=np.float32,
    )


def quaternion(mrp):
    s = np.asarray(mrp, dtype=float)
    n = np.sum(s * s, axis=-1, keepdims=True)
    return np.concatenate([1 - n, 2 * s], axis=-1) / (1 + n)


def errors(attitudes, rates, target):
    """Principal relative rotation, invariant to the MRP shadow set."""
    q = quaternion(attitudes)
    goal = quaternion(target)
    dot = q @ goal
    transverse = np.linalg.norm(q - dot[..., None] * goal, axis=-1)
    return np.degrees(2 * np.arctan2(transverse, np.abs(dot))), np.degrees(
        np.linalg.norm(rates, axis=-1)
    )


def reward_terms(theta, rate, motor, power, dt, terminal=False, locked=False):
    """Integrate the native samples since the last decision, omitting the left endpoint."""
    inside = (theta <= ANGLE_DEG) & (rate <= RATE_DPS)
    # Smooth approach and a separate rate gate discourage crossing the goal at speed.
    tracking = -0.30 * np.log1p(theta / ANGLE_DEG) / np.log1p(90 / ANGLE_DEG)
    holding = np.where(inside, 0.85, -0.75)
    damping = -0.25 * np.minimum(rate / RATE_DPS, 4) / (1 + theta / ANGLE_DEG)
    effort = -0.12 * np.sum((motor / MOTOR_LIMIT) ** 2, axis=1)
    # No incentive to shorten a run to avoid the unavoidable idle cost.
    energy = -0.012 * np.maximum(0.0, np.sum(power, axis=1) - 3 * BASE_W) * PERIOD
    costs = (tracking, holding, damping, effort, energy)
    terms = [float(c.sum() * dt / PERIOD) for c in costs]
    terms.append((4.0 if locked else -4.0) if terminal else 0.0)
    return dict(zip(TERMS, terms, strict=True)), inside


def summarize(frames, *, held_motors=False):
    """Convergence needs a final uninterrupted hold, not the first good reading."""
    if len(frames) < 2 or frames[0]["seconds"] != 0:
        raise ValueError("Missing native initial state")
    end = frames[-1]["seconds"]
    last_bad = max((i for i, f in enumerate(frames) if not f["inside"]), default=-1)
    start = frames[last_bad + 1]["seconds"] if last_bad + 1 < len(frames) else None
    settled = start if start is not None and end - start >= LOCK_SECONDS else None
    controls = frames[:-1] if held_motors else frames[1:]
    effort = np.array([f["motor_nm"] for f in controls])
    dt = frames[1]["seconds"]
    theta = np.array([f["error_deg"] for f in frames])
    tail = theta[-1 - round(LOCK_SECONDS / dt) :]
    rate = np.array([f["rate_dps"] for f in frames])
    return dict(
        settled_s=settled,
        first_entry_s=next((f["seconds"] for f in frames if f["inside"]), None),
        terminal_error_deg=float(theta[-1]),
        tail_rms_deg=float(np.mean(tail**2) ** 0.5),
        tail_peak_deg=float(tail.max()),
        tail_peak_rate_dps=float(rate[-len(tail) :].max()),
        mean_error_deg=float(theta[1:].mean()),
        torque_rms_nm=float(np.mean(np.sum(effort**2, axis=1)) ** 0.5),
        torque_peak_nm=float(np.linalg.norm(effort, axis=1).max()),
        motor_peak_nm=float(np.abs(effort).max()),
        saturated_s=float(
            (np.abs(effort).max(axis=1) >= MOTOR_LIMIT - 1e-10).sum() * dt
        ),
        energy_wh=frames[-1]["energy_wh"],
        terminal_soc=frames[-1]["soc"],
        peak_speed_rad_s=max(max(map(abs, f["wheel_rad_s"])) for f in frames),
    )


def aggregate(pairs):
    """Do not count a timeout as convergence, or mix different paired denominators."""
    summary = dict(count=len(pairs))
    matched = [
        p
        for p in pairs
        if all(p[key]["settled_s"] is not None for key in ("baseline", "learned"))
    ]
    summary["both_settled"] = len(matched)
    for key in ("baseline", "learned"):
        sample = [p[key] for p in pairs]
        values = {
            name: mean(r[name] for r in sample)
            for name in (
                "score",
                "mean_error_deg",
                "terminal_error_deg",
                "tail_rms_deg",
                "tail_peak_deg",
                "tail_peak_rate_dps",
                "torque_rms_nm",
                "torque_peak_nm",
                "motor_peak_nm",
                "saturated_s",
                "energy_wh",
                "terminal_soc",
                "peak_speed_rad_s",
            )
        }
        success = [r["settled_s"] for r in sample if r["settled_s"] is not None]
        summary[key] = dict(
            **values,
            settled_count=len(success),
            settled_s=mean(success) if success else None,
            paired_settled_s=mean(p[key]["settled_s"] for p in matched)
            if matched
            else None,
        )
    return summary
