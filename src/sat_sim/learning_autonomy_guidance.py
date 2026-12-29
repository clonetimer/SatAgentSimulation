"""Flight-independent constraints, Kepler telemetry, reference law and rewards for V5 E/F."""

from __future__ import annotations
import math
import numpy as np

PERIOD = 40
DURATION = 7200
ISP = 220.0
G = 9.80665
THRUST = 0.45
PROPELLANT = 2.0
BURN_W = 4.0
TOLERANCE = 100.0
DWELL = 120
EARTH_RATE = 7.292115e-5
T_OBS = (1280, 3160, 5440)
T_DOWN = (4200, 6720)
IMAGE_MB = 24.0
CAPTURE_MB_S = 1.0
DOWN_MB_S = 0.30
STORAGE_MB = 72.0
PAYLOAD_W = 12.0
TX_W = 20.0
RESERVE = 0.25
WINDOW = 36.0
PASS = 210.0
BURNS = dict(
    coast=(0, 0),
    prograde_short=(1, 10),
    prograde=(1, 40),
    retrograde_short=(-1, 10),
    retrograde=(-1, 40),
)
AIM_LIMIT = 3.0
RATE_LIMIT = 0.5


def elements(r, v, mu):
    """a−r = a e cos(E) and (r·v) / sqrt(mu/a) = a e sin(E). Works at e=0."""
    radius = np.linalg.norm(r, axis=-1)
    axis = 1.0 / (2.0 / radius - np.sum(v * v, axis=-1) / mu)
    u = axis - radius
    w = np.sum(r * v, axis=-1) * np.sqrt(axis / mu)
    return axis, u, w, np.hypot(u, w)


def mission_windows(profile):
    """Consecutive two-hour schedules on one spacecraft, with no resets."""
    repeat = profile.get("blocks", 1)
    targets = T_OBS
    if "spacing_s" in profile:
        targets = tuple(
            profile["first_s"] + i * profile["spacing_s"] for i in range(len(T_OBS))
        )

    def sequence(events):
        return tuple(t + block * DURATION for block in range(repeat) for t in events)

    return sequence(targets), sequence(T_DOWN)


def reference(obs):
    """Fixed rule available to every seed, independent of the warmed actor."""
    if obs[9] < RESERVE:
        return 7 if len(obs) > 13 else 0
    service = 0
    if len(obs) > 13:
        if obs[15] > 0 and obs[19] < 0.65:
            service = 6
        elif obs[18] < 0.65:
            service = 5
        # The gimballed engine can fire whilst holding the last attitude.
        # Keep one pointing interval for acquisition before each window.
        if service and obs[19 if service == 6 else 18] < 0.067:
            return service
    # Two tangential impulses have nearly opposite effects on eccentricity
    # half an orbit apart. Recompute the feasible correction every 40 seconds.
    need = obs[3] * 100
    if abs(need) > 18 and (abs(obs[2]) < 0.58 or obs[7] < 0.065):
        return (1 if need > 0 else 3) + int(abs(need) >= 65)
    return service or (7 if len(obs) > 13 else 0)


def orbit_obs(gap, u, w, remaining, fuel, soc, sun, angle, duration=DURATION):
    # Keep small residuals resolvable. Positive gap requests an orbit raise.
    return [
        gap / 1000,
        u / 1000,
        max(-2, min(2, w / 100)),
        max(-3, min(3, (gap - u) / 200)),
        (gap + u) / 1000,
        min(3.0, abs(w) / 100),
        math.hypot(u, w) / 1000,
        remaining / duration,
        fuel / PROPELLANT,
        soc,
        sun,
        math.sin(angle),
        math.cos(angle),
    ]


def orbit_deltas(seed, nominal_km, episodes):
    """Keep each third episode on task and sample both directions in every block."""
    rng = np.random.default_rng([seed, 0xEFA1])
    count = (episodes + 2) // 3
    grid = (np.arange(count) + rng.random(count)) / count
    up = 0.5 + 1.5 * rng.permutation(grid)
    down = -0.5 - 1.5 * rng.permutation((np.arange(count) + rng.random(count)) / count)
    return [float(a) for pair in zip(up, down) for a in (nominal_km, *pair)][:episodes]


def orbit_examples(rng, stage, n):
    """Cover injection from circular orbits, subsequent coasts and small clean-up burns."""
    u = rng.uniform
    size = rng.choice([60.0, 260.0, 1100.0], n)
    sin = u(-1.0, 1.0, n) * rng.choice([30.0, 80.0, 450.0], n)
    cos = u(-1.0, 1.0, n) * size
    gap = cos + u(-1.0, 1.0, n) * size
    until = u(0.0, 1.0, n)
    # The former gap=cos+noise construction omitted the large near-circular
    # orbit changes and rarely sampled the highly correlated first coast.
    q = n // 8
    gap[:q] = rng.choice([-1, 1], q) * u(500, 2000, q)
    cos[:q] = u(-25, 25, q)
    sin[:q] = u(-25, 25, q)
    until[:q] = u(0.9, 1.0, q)
    theta = u(0, np.pi * 1.12, q)
    amp = rng.choice([-1, 1], q) * u(240, 1050, q)
    gap[q : 2 * q] = amp + u(-35, 35, q)
    cos[q : 2 * q] = amp * np.cos(theta)
    sin[q : 2 * q] = amp * np.sin(theta)
    until[q : 2 * q] = 1 - theta / (2 * np.pi) * 0.8
    # Smoothly cover the boundary between coasting and a short correction.
    gap[2 * q : 3 * q] = u(-30, 30, q)
    sin[2 * q : 3 * q] = u(-35, 35, q)
    cos[2 * q : 3 * q] = u(-30, 30, q)
    if stage == "F":
        # Burns near the opposite apsis can overlap a short imaging window.
        # Include conflicts in both directions without using test trajectories.
        before = slice(3 * q, 4 * q)
        signed = rng.choice([-1, 1], q) * u(100, 1020, q)
        gap[before] = signed + u(-35, 35, q)
        cos[before] = -signed
        sin[before] = u(-65, 65, q)
        until[before] = u(0.4, 0.7, q)
    x = np.array(
        [
            orbit_obs(g, a, b, t * DURATION, p, s, h, v)
            for g, a, b, t, p, s, h, v in zip(
                gap,
                cos,
                sin,
                until,
                u(1.4, 2.0, n),
                u(0.29, 1.0, n),
                rng.integers(0, 2, n),
                u(-math.pi, math.pi, n),
            )
        ]
    )
    if stage == "F":
        obs_in = np.clip(u(-0.2, 2.0, n), 0.0, 1.0)
        pass_in = np.clip(u(-0.3, 2.0, n), 0.0, 1.0)
        obs_in[pass_in < 0.7] = 1.0
        # Partial delivery leaves a positive queue smaller than one image.
        ready = rng.integers(0, len(T_OBS) + 1, n) / len(T_OBS)
        data = ready * rng.choice([0.0, 1.0, 1.0, 0.5], n)
        data[: 2 * q] = u(0, 1, 2 * q) * ready[: 2 * q]
        # Some windows open partway through the next 40 s decision,
        # with no current contact flag. Rehearse the approach as well.
        obs_in[before] = u(0, 0.26, q)
        pass_in[before] = 1.0
        early = slice(0, q // 2)
        obs_in[early] = pass_in[early] = 1.0
        data[early] = ready[early] = 0.0
        x = np.column_stack(
            (
                x,
                obs_in == 0,
                pass_in == 0,
                data,
                ready,
                ready - data,
                obs_in,
                pass_in,
                *(u(0.0, 1.0, n) for _ in range(6)),
            )
        )
    return x, np.asarray([[reference(obs)] for obs in x])


def score_terms(
    mode,
    before,
    gap,
    amp,
    prop_g,
    inside_fraction,
    finish,
    captured,
    new_mb,
    down_mb,
    delivered,
    low,
    slew_fraction,
    service_j,
    blocked,
):
    """Use potentials and full delivery. Hovering at a threshold cannot farm bonuses."""
    loss = math.hypot(gap, amp)
    terms = dict(
        progress=(before - loss) * 0.007,
        accuracy=-0.025 * min(3.0, loss / 200.0),
        fuel=-0.09 * prop_g,
        capture=0.06 * inside_fraction,
        terminal=(8.0 if captured else -8.0 - min(8.0, loss / 100)) if finish else 0.0,
        reserve=-max(0.0, 0.45 - low),
        idle=-0.2 if blocked else 0.0,
    )
    if mode == "F":
        terms.update(
            imaging=0.025 * new_mb,
            data=0.03 * down_mb,
            delivery=6.0 * delivered,
            slew=-0.02 * slew_fraction,
            power=-0.0001 * service_j,
        )
    return terms


def summarize(contract, frames, actions, reason):
    last = frames[-1]
    first_inside = len(frames)
    for k in range(len(frames) - 1, -1, -1):
        if not frames[k]["inside"]:
            break
        first_inside = k
    captured = (
        first_inside < len(frames)
        and last["seconds"] - frames[first_inside]["seconds"] >= DWELL
    )
    acquired = (
        last["full_deliveries"] == len(contract.get("target_epochs_s", T_OBS))
        if contract["stage"] == "F"
        else True
    )
    result = dict(
        stopped=bool(reason),
        end_reason=reason,
        success=bool(captured and acquired and not reason),
        orbit_success=bool(captured and not reason),
        captured_s=frames[first_inside]["seconds"] if captured and not reason else None,
        score=actions[-1]["cumulative"],
        elapsed_s=last["seconds"],
        min_soc=min(f["soc"] for f in frames),
        final_soc=last["soc"],
        firings=sum(
            f["thrust_n"] != 0 and f["thrust_n"] != prev["thrust_n"]
            for prev, f in zip(frames, frames[1:])
        ),
        burn_s=sum(f["thrust_n"] != 0 for f in frames),
        net_wh=(last["soc"] - frames[0]["soc"]) * contract["capacity_wh"],
        solar_wh=sum(f["solar_w"] for f in frames[1:]) / 3600,
        slew_s=sum(
            f["error_deg"] > AIM_LIMIT or f["rate_dps"] > RATE_LIMIT for f in frames[1:]
        ),
    )
    for k in (
        "axis_error_m",
        "radial_error_m",
        "ecc_amplitude_m",
        "fuel_used_g",
        "fuel_left_g",
        "dv_mps",
        "generated_mb",
        "delivered_mb",
        "backlog_mb",
        "full_deliveries",
    ):
        result[k] = abs(last[k])
    return result
