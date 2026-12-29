# 用途为复算整星能源调度和日照几何。
# 参数包括批量核验脚本传入的归档字段与运行配置。
# 输出为能源、轨道事件和训练一致性校验结果。
"""Independent checks of V5's energy layer, sunlight geometry and paired training.

Only archive fields, task constants and numerical primitives are used here.
Do not call the flight coordinator or the trainer to decide the expected result.
"""

from functools import lru_cache
import hashlib
import json
import math

import numpy as np

if __package__:
    from . import validate_v5_momentum as audit
else:
    import validate_v5_momentum as audit

check, near = audit.check, audit.near
MU = 398600436000000.0
EARTH = 6378136.6
RADIUS = EARTH + 550000
RATE = math.sqrt(MU / RADIUS**3)
HALF = math.asin(EARTH / RADIUS)
ARMS = ("rule", "fixed", "joint", "energy")
FEATURES = (
    "bias charge low_soc time_to_shadow forecast_shortfall access_lead "
    "charge_alignment altitude_request ready_data"
).split()
COSTS = dict(
    slew_s=0.002,
    attitude_wh=5.0,
    low_margin=6.0,
    terminal_deficit=4.0,
    protection=5.0,
    failure=16.0,
)


def blocks(cfg):
    count = (cfg or {}).get("blocks", 1)
    check((cfg or {}).get("sun_start") in (None, "step", "early"), "Sun start method")
    check(type(count) is int and count in (1, 2), "continuous task duration")
    budget = (cfg or {}).get("turn_budget")
    check(
        budget is None
        or (budget in ("measured", "recovery", "current") and count == 2),
        "return budget",
    )
    return count


def stations(cfg):
    return [4200, 6720] + ([11400, 13920] if blocks(cfg) == 2 else [])


def epochs(cfg):
    first = window_centres(cfg)
    return first + ([v + 7200 for v in first] if blocks(cfg) == 2 else [])


def window_centres(cfg):
    check(
        0.30 <= cfg["initial_soc"] <= 0.95
        and 0 <= cfg.get("eclipse_lead_s", 0) <= 4800,
        "charge or phase outside flight envelope",
    )
    if "first_s" not in cfg:
        check("spacing_s" not in cfg, "missing centre")
        return [1280, 3160, 5440]
    first, spacing = cfg["first_s"], cfg["spacing_s"]
    check(
        640 <= first <= 3600 and 120 <= spacing <= 480 and first + spacing * 2 <= 3954,
        "dense window constraints",
    )
    return [first, first + spacing, first + 2 * spacing]


def sun_start(
    trace,
    field,
    inner,
    obs,
    error,
    w,
    gains,
    pace,
    experts,
    network,
    enabled,
    *,
    prepoint=False,
):
    """Reconstruct the small-angle C proposal from the true Sun error and body rate."""
    logged = np.asarray([k for k, vote in enumerate(inner) if "sun_step" in vote], int)
    if not enabled:
        check(logged.size == 0, "unexpected Sun subdivision")
        return gains
    t = np.arange(len(inner)) * 4
    command = trace["actions"]
    sun = np.asarray(
        [
            x["choice"] == [7]
            and (x["observation"][10] > 0 or (prepoint and x["observation"][22] < 0.5))
            for x in command
        ]
    )[t // 40]
    length = np.linalg.norm(error, axis=1)
    speed = np.linalg.norm(w, axis=1)
    target = math.tan(math.radians(8) / 4)
    intended = np.asarray(
        [v["votes"]["B"][1] == 0 and v["votes"]["C"][2] == 2 for v in inner]
    )
    ids = np.flatnonzero(
        sun
        & (t % 40 >= 4)
        & (field("solar_w")[t] < 22)
        & (field("soc")[t] >= 0.25)
        & (speed < math.radians(0.5))
        & (length > target)
        & intended
    )
    check(np.array_equal(ids, logged), "Sun subdivision eligibility")
    if not len(ids):
        return gains

    ratio = target / length[ids]
    projected = error[ids] * ratio[:, None]
    along = -np.einsum("ij,ij->i", projected, w[ids])
    direction = along / np.maximum(target * speed[ids], 1e-9)
    expected = obs[ids].copy()
    expected[:, 0] = 4 * (math.log1p(8 / 0.1) / 7 - 0.65)
    expected[:, 3] = expected[:, 2] * direction
    expected[:, 11] = direction
    logs = [inner[k]["sun_step"] for k in ids]
    measured = [v["observation"] for v in logs]
    near("local C observation", measured, expected, 2e-6)
    near("same-axis segment", [v["ratio"] for v in logs], ratio, 2e-7)
    near("unmodified direct gain", [v["direct_gain"] for v in logs], gains[ids], 2e-7)
    votes = [v["vote"] for v in logs]
    network("C", experts["C"]["actor"], measured, votes)
    # For an 8 degree segment the unchanged 2 deg/s rate ceiling is
    # above the native gain. Only C's permitted share and pace can reduce it.
    matched = np.maximum(0, 5 * along / target**2)
    granted = 1 - np.asarray(votes)[:, 2] / 2 * np.maximum(0.0, 1.0 - matched)
    cap = np.maximum(matched, math.radians(1.4) * 5 / target)
    candidate = np.where(pace[ids] == 2, np.minimum(granted, cap), granted) * ratio
    chosen = candidate > gains[ids] + 1e-12
    check([v["applied"] for v in logs] == chosen.tolist(), "Sun segment application")
    updated = gains.copy()
    updated[ids[chosen]] = candidate[chosen]
    return updated


def initial(seed, cfg, frame):
    rng = np.random.default_rng(seed)
    axis = rng.standard_normal(3)
    angle = math.radians(12 * rng.random())
    phase = 2 * math.pi * rng.random()
    if "eclipse_lead_s" in cfg:
        phase = math.pi - HALF - RATE * cfg["eclipse_lead_s"]
    tilt = math.radians(51.6)
    plane = np.array([[1.0, 0.0, 0.0], [0.0, math.cos(tilt), math.sin(tilt)]])
    x, y = math.cos(phase), math.sin(phase)
    near(
        "energy initial orbit",
        frame["position_m"],
        RADIUS * (np.array([x, y]) @ plane),
        1e-6,
    )
    near(
        "energy initial velocity",
        frame["velocity_mps"],
        RATE * RADIUS * (np.array([-y, x]) @ plane),
        1e-7,
    )
    near(
        "initial MRP",
        frame["sigma_bn"],
        math.tan(angle / 4) * axis / np.linalg.norm(axis),
    )
    near(
        "initial body rates",
        frame["omega_rad_s"],
        np.radians(rng.uniform(-0.12, 0.12, 3)),
    )
    near(
        "initial RPM",
        np.array(frame["wheel_rad_s"]) * 30 / math.pi,
        rng.uniform(-120.0, 120.0, 3),
    )
    near("initial SOC", frame["soc"], cfg["initial_soc"])


def intervals(mask):
    # Timestamps of first frame inside and first frame outside each interval.
    idx = np.flatnonzero(np.diff(np.r_[False, mask, False].astype(int)))
    return list(zip(idx[::2], idx[1::2], strict=True))


def sunlight(field, aim):
    """Rebuild BSK's two apparent discs, including penumbra, then panel output.

    The world model updates Sun position before reading the previous spacecraft
    message. The power node uses the newly integrated attitude and position.
    """
    r, sun, distance = field("position_m"), field("sun_n"), field("sun_distance_m")
    check(np.all((distance > 1.45e11) & (distance < 1.53e11)), "Sun range")
    prev = np.vstack((r[0], r[:-1]))
    vector = r + sun * distance[:, None] - prev
    radius = np.linalg.norm(prev, axis=1)
    rho = np.linalg.norm(vector, axis=1)
    a = np.arcsin(695000000.0 / rho)
    b = np.arcsin(EARTH / radius)
    c = np.arccos(
        np.clip(-np.einsum("ij,ij->i", vector, prev) / (rho * radius), -1.0, 1.0)
    )
    fraction = (c >= a + b).astype(float)
    partial = np.abs(c - b) < a
    # Circular segment areas on either side of the common chord.
    u, v, d = a[partial], b[partial], c[partial]
    h = (d * d + u * u - v * v) / (2 * d)
    chord = np.sqrt(np.maximum(0, u * u - h * h))
    overlap = u * u * np.arccos(h / u) + v * v * np.arccos((d - h) / v) - d * chord
    fraction[partial] = 1 - overlap / (math.pi * u * u)
    light = field("sunlight")
    near("BSK solar disc", light, fraction, 1.0e-7)
    power = (
        1361.0
        * 0.2
        * np.maximum(0, -np.einsum("ij,ij->i", aim, sun))
        * (149597870693.0 / distance) ** 2
    )
    near("solar incidence and irradiance", field("solar_w"), power * fraction, 5.0e-5)

    def spans(flags):
        return " ".join(
            f"{i}-{j if j < len(flags) else 'end'}" for i, j in intervals(flags)
        )

    shade = intervals(light == 0)
    soc = field("soc")
    return dict(
        eclipse=spans(light < 1),
        umbra=spans(light == 0),
        umbra_s=int((light[1:] == 0).sum()),
        longest_dark_s=max((int(j - max(1, i)) for i, j in shade), default=0),
        low_soc=spans(soc < 0.25),
        low_s=int((soc[1:] < 0.25).sum()),
        min_soc_s=int(np.argmin(soc)),
        peak_light_residual=float(np.max(np.abs(fraction - light))),
        peak_solar_residual_w=float(
            np.max(np.abs(power * fraction - field("solar_w")))
        ),
    )


def projection(x, launch, seconds):
    phase = math.atan2(x[11], x[12])
    entry = ((math.pi - HALF - phase) % (2 * math.pi)) / RATE
    if x[10] < 1 and entry > math.pi / RATE:
        entry = 0.0
    dt = min(entry + 2 * HALF / RATE, x[7] * seconds)
    burn = abs(x[0]) * 1000 * RATE * 330 / 1.8 if launch else 0.0
    lead = min(x[18:20]) * 600
    turn = math.degrees(math.acos(np.clip(2 * x[22] - 1, -1.0, 1.0))) / 2 + 20
    good = max(0, min(entry, lead, x[7] * seconds) - burn - turn) if launch else 0.0
    floor = min(80.0, 80 * x[9] + good / 15) - (23.2 * dt + 4 * min(dt, burn)) / 3600
    soc = floor / 80
    features = [
        1.0,
        4 * (x[9] - 0.6),
        max(0, 3 - 6 * x[9]),
        min(2, entry / 900) - 1,
        float(np.clip(2.25 - 5 * soc, 0, 1.5)),
        lead / 600,
        x[22],
        abs(x[0]) * 0.5,
        x[15],
    ]
    return entry, soc, features


class Decisions:
    def __init__(self, record):
        self.weights = record["energy"]["actor"]["weights"]
        self.seconds = record["mission"]["duration_s"]
        self.path = record.get("_training_path")
        method = record["settings"]["energy"].get("turn_budget")
        self.measure = method in ("measured", "recovery", "current")
        self.recovery = method in ("recovery", "current")
        self.current = method == "current"
        self.restricted = None
        self.cover = None
        self.from_sun = None
        self.carried = None
        self.used = False
        self.hold = False

    def turn_time(self, x, eligible, log):
        """Recover the estimate from consecutive pre-action pointings."""
        if x[10] > 0:
            self.carried = None
            self.cover = None
            self.restricted = None
        old = self.from_sun
        self.from_sun = None
        required = None
        if eligible and self.measure:
            theta = math.acos(np.clip(2 * x[22] - 1, -1, 1))
            self.from_sun = theta
            required = self.carried
            if old is not None and theta > old:
                speed = (theta - old) / 40
                wait = x[18] * 600 + 24
                eta = math.acos(np.clip(2 * x[20] - 1, -1, 1))
                travel = min(
                    (math.pi - theta) / speed, wait, (eta + RATE * wait) / speed
                )
                time = min(40 + theta / speed + travel, 2 * HALF / RATE)
                if required is None or time > required[1]:
                    required = speed, max(time, 160.0), False
        check(
            ("turn_estimate" in log) == (required is not None), "turn estimate presence"
        )
        if required is None:
            return None
        speed, budget, held = required
        data = log["turn_estimate"]
        near("departure rate", data["rate_rad_s"], speed, 1e-9)
        near("budget for return", data["budget_s"], budget, 1e-6)
        check(data["carried"] is held, "stale slew estimate")
        return required

    def check_recovery(self, x, prior, measured, until_lit, info):
        """Independently test whether another slot would lose charging."""
        expected = False
        if self.recovery and measured:
            carried = self.cover is not None
            if (
                not carried
                and not measured[2]
                and len(prior) == 10
                and prior[-1]["votes"]["C"][2] == 2
                and (self.current or all(v["votes"]["C"][2] == 2 for v in prior))
                and 288000 * (x[9] - 0.25) < 23.2 * until_lit
            ):
                new_angle = math.acos(np.clip(2 * x[22] - 1, -1, 1)) + 40 * measured[0]
                power = 272.2 * max(0, math.cos(min(new_angle, math.pi)))
                if power < 23.2:
                    self.cover = min(180, math.degrees(new_angle)), power
                    if self.current:
                        self.restricted = [v["votes"]["C"][2] for v in prior].count(2)
            if self.cover is not None:
                expected = True
                recovery = info.get("recovery", {})
                check(recovery.get("carried") is carried, "recovery memory")
                check(
                    recovery.get("restricted_steps") == self.restricted,
                    "restricted control interval count",
                )
                near(
                    "recovery angle",
                    recovery.get("projected_angle_deg"),
                    self.cover[0],
                    1e-6,
                )
                near(
                    "recovery power",
                    recovery.get("projected_sun_w"),
                    self.cover[1],
                    1e-6,
                )
        check(("recovery" in info) == expected, "unauthorized recovery")
        return expected

    def check_step(self, x, proposed, opened, tracking, log, prior=()):
        check(log["proposed"] == proposed, "inherited PPO proposal")
        if tracking is None:
            self.hold = False
        lead = np.float32(min(x[18:20])) * np.float32(600)
        viable = x[10] > 0 and lead > 160
        launch = bool(x[7] == 1 and 1 <= proposed <= 4 and viable)
        second = bool(
            viable and opened and tracking and not self.used and x[9] < np.float32(0.95)
        )
        stage = "launch" if launch else "daylight" if second else None
        check(stage == log["stage"], "energy option availability")
        choose = False
        if stage:
            entry, exit_soc, features = projection(x, launch, self.seconds)
            near("eclipse lead", log["entry_s"], entry, 1e-7)
            near("conservative exit", log["projected_soc"], exit_soc, 1e-8)
            near("reserve features", log["features"], features, 1e-8)
            if self.path is None:
                value = math.fsum(
                    w * v for w, v in zip(self.weights[stage], features, strict=True)
                )
                near("Q advantage", log["value"], value, 1e-8)
                choose = value > 0
            else:
                check(log["value"] is None, "training used final weights")
                choose = self.path[int(second)] == "1"
            if second:
                self.used = True
                self.hold = choose
        else:
            check(
                set(log) - {"return_reserve", "turn_estimate"}
                == {"proposed", "stage", "bank"},
                "spurious energy option",
            )
        apply = bool((launch and choose) or self.hold)
        defer = False
        eligible = (
            not apply
            and proposed == 5
            and x[7] * self.seconds > 7200
            and x[10] == 0
            and x[22] >= 0.5
            and not (x[13] and 2 * x[20] - 1 >= math.cos(math.radians(25)))
        )
        measured = self.turn_time(x, eligible, log)
        if eligible:
            sunset = math.pi + HALF
            until_lit = (sunset - math.atan2(x[11], x[12])) % (2 * math.pi) / RATE
            wait = x[18] * 600.0
            horizon = min(until_lit, wait + 24 + (measured[1] if measured else 160))
            reserve = (
                x[9]
                - (23.2 * horizon + 12 * np.clip(horizon - wait, 0.0, 24.0)) / 288000
            )
            if self.check_recovery(
                x, prior, measured, until_lit, log.get("return_reserve", {})
            ):
                horizon = until_lit
                reserve = x[9] - 23.2 * until_lit / 288000
                defer = True
            else:
                defer = bool(reserve < 0.25)
            if defer:
                self.from_sun = None
                if measured:
                    self.carried = measured[0], measured[1], True
                info = log["return_reserve"]
                near("shadow exit", info["until_sun_s"], until_lit, 1e-6)
                near("return horizon", info["horizon_s"], horizon, 1e-4)
                near("post-turn reserve", info["projected_soc"], reserve, 1e-7)
        check(("return_reserve" in log) == defer, "unexpected charge hold")
        apply = apply or defer
        check(log["bank"] is apply, "energy override")
        return 7 if apply else proposed


def expected_profiles(plan, seed, n):
    heights = np.random.default_rng([seed, 0xEFA1])
    m = (n + 2) // 3
    bins = [
        heights.permutation((np.arange(m) + heights.random(m)) / m) for _ in range(2)
    ]
    generator = np.random.default_rng([seed, 0x5E1F])
    for i in range(n):
        j = i % 6
        cfg = plan["energy"]
        if j:
            lo, hi, start, end = [
                (0.33, 0.44, 270, 530),
                (0.46, 0.62, 250, 690),
                (0.61, 0.85, 600, 1450),
                (0.33, 0.52, 610, 1550),
                (0.54, 0.84, 350, 1900),
            ][j - 1]
            cfg = dict(
                initial_soc=round(float(generator.uniform(lo, hi)), 4),
                eclipse_lead_s=int(generator.integers(start, end)),
            )
            if i % 4 != 3:
                cfg.update(
                    first_s=40 * int(generator.integers(21, 68)),
                    spacing_s=20 * int(generator.integers(6, 16)),
                )
        for flag in ("blocks", "sun_start", "turn_budget"):
            if flag in plan["energy"]:
                cfg = dict(cfg, **{flag: plan["energy"][flag]})
        height = [
            plan["delta_km"],
            0.5 + 1.5 * bins[0][i // 3],
            -0.5 - 1.5 * bins[1][i // 3],
        ][i % 3]
        yield height, cfg


def utility(r):
    return (
        r["score"]
        - r["slew_s"] / 500
        - 5 * r["attitude_wh"]
        - 6 * max(0.45 - r["min_soc"], 0)
        - 4 * max(0.8 - r["final_soc"], 0)
        - 5 * int(r["min_soc"] < 0.25)
        - 16 * int(not r["success"])
    )


def refit(history):
    # Solve by augmented least squares, independently of the native normal equations.
    def fit(pairs):
        k = len(FEATURES)
        if not pairs:
            return np.zeros(k)
        rows, y = map(np.asarray, zip(*pairs))
        w = np.maximum(1.0, abs(y) * 0.5) ** (-0.5)
        return np.linalg.lstsq(
            np.vstack((rows * w[:, None], math.sqrt(0.65) * np.eye(k))),
            np.r_[w * y, np.zeros(k)],
            rcond=None,
        )[0]

    def second(excluded=None):
        rows = []
        for i, r in enumerate(history):
            if excluded == i:
                continue
            for a in ("0", "1"):
                obs = r["decisions"].get(a + "0", {}).get("daylight")
                if obs is not None:
                    rows.append(
                        (obs, r["utilities"][a + "1"] - r["utilities"][a + "0"])
                    )
        return fit(rows)

    rows = []
    for i, r in enumerate(history):
        obs = r["decisions"]["00"].get("launch")
        if obs is None:
            continue
        w = second(i)
        targets = []
        for a in ("0", "1"):
            later = r["decisions"][a + "0"].get("daylight")
            b = "1" if later is not None and w @ later > 0 else "0"
            targets.append(r["utilities"][a + b])
        rows.append((obs, targets[1] - targets[0]))
    return dict(launch=fit(rows), daylight=second())


def sources(record, parent, seen):
    model = record["energy"]
    seed, n = model["training_seed"], model["episodes"]
    actor = model["actor"]
    check(
        record["stage"] == "F"
        and record["joint"]["source"]
        and n in (4, 12, 30)
        and len(model["history"]) == n
        and model["algorithm"] == "paired-fitted-q"
        and model["costs"] == COSTS
        and actor["version"] == "reserve-fqi-v1"
        and actor["features"] == FEATURES
        and actor["ridge"] == 0.65
        and set(actor["weights"]) == {"launch", "daylight"}
        and hashlib.sha256(
            json.dumps(actor, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        == model["sha256"],
        "energy actor metadata",
    )
    check(seen.isdisjoint(range(seed, seed + n + 1)), "parent training leakage")
    seen.update(range(seed, seed + n + 1))
    original = record
    if model["source"]:
        original = parent(model["source"])
        check(
            original["id"] == model["source"]
            and original["energy"]["source"] is None
            and dict(original["energy"], source=original["id"]) == model
            and all(
                original[k] == record[k]
                for k in ("joint", "hierarchy", "policy", "policy_source")
            ),
            "energy checkpoint changed",
        )
        seen.update(c["seed"] for c in original["cases"])
    plan = expected_profiles(original["settings"], seed, n)
    for i, (trial, (height, cfg)) in enumerate(
        zip(model["history"], plan, strict=True)
    ):
        check(
            trial["seed"] == seed + i + 1 and trial["energy"] == cfg,
            "energy curriculum",
        )
        near("training orbit", trial["delta_km"], height, 1e-10)
        paths = {"00"}
        decisions = trial["decisions"]
        if "launch" in decisions["00"]:
            paths.add("10")
        paths.update(p[0] + "1" for p in tuple(paths) if "daylight" in decisions[p])
        check(
            set(decisions) == set(trial["utilities"]) == set(trial["results"]) == paths,
            "paired paths",
        )
        for key in paths:
            near(
                "training utility",
                trial["utilities"][key],
                utility(trial["results"][key]),
                1e-8,
            )
    for name, weights in refit(model["history"]).items():
        near("fitted Q " + name, actor["weights"][name], weights, 1e-8)


def diagnostics(trace, field, aim):
    stats = sunlight(field, aim)
    actions = trace["actions"]
    estimates = {
        e["stage"]: (a["seconds"], e)
        for a in actions
        if (e := a.get("arbitration", {}).get("energy")) and e["stage"]
    }
    holds = [
        a["seconds"]
        for a in actions
        if "return_reserve" in a.get("arbitration", {}).get("energy", {})
    ]
    segments = [
        v
        for a in actions
        for v in a.get("arbitration", {}).get("attitude", ())
        if "sun_step" in v
    ]
    applied = [v["seconds"] for v in segments if v["sun_step"]["applied"]]
    soc = field("soc")
    spans = intervals(field("sunlight") == 0)
    for n, (i, j) in enumerate(spans, 1):
        # Each full shadow is [i, j). Charge at i-1 is before the first dark second.
        start = max(i - 1, 0)
        stats.update(
            {
                f"umbra_{n}_entry_s": int(i),
                f"umbra_{n}_exit_s": int(j) if j < len(soc) else None,
                f"umbra_{n}_wh": float((soc[start] - soc[j - 1]) * 80),
                f"umbra_{n}_min_soc": float(soc[i:j].min()),
            }
        )
    stats.update(
        inhibited_steps=sum(a["inhibited"] for a in actions),
        sun_attempts=len(segments),
        sun_applied=len(applied),
        first_sun_step_s=applied[0] if applied else None,
        return_hold_steps=len(holds),
        return_hold_start_s=holds[0] if holds else None,
        full_shadows=int(sum(i > 0 and j < len(soc) for i, j in spans)),
        soc_7200=float(soc[7200]) if len(soc) > 7200 else None,
        min_second_block_soc=float(soc[7200:].min()) if len(soc) > 7201 else None,
        second_block_deliveries=int(
            field("full_deliveries")[-1] - field("full_deliveries")[7200]
        )
        if len(soc) > 7201
        else None,
        peak_soc_residual=float(
            np.abs(
                np.clip(soc[:-1] + field("net_w")[1:] / 288000, 0, 1) - soc[1:]
            ).max()
        ),
        first_thrust_s=next(
            (f["seconds"] for f in trace["frames"] if f["thrust_n"]), None
        ),
    )
    for stage in ("launch", "daylight"):
        t, e = estimates.get(stage, (None, {}))
        stats.update(
            {
                stage + "_s": t,
                stage + "_bank": e.get("bank"),
                stage + "_value": e.get("value"),
                stage + "_projected_soc": e.get("projected_soc"),
            }
        )
    return stats


def training(z, record, check_policy, orbit):
    for trial in record["energy"]["history"]:
        key, cfg, delta = trial["seed"], trial["energy"], trial["delta_km"]
        first = None
        m = record["mission"]
        mission = dict(
            m,
            energy=cfg,
            spacecraft=dict(
                m["spacecraft"], storedCharge_Init=cfg["initial_soc"] * 288000
            ),
            target_axis_m=RADIUS + 1000 * delta,
            target_epochs_s=epochs(cfg),
        )
        prefixes = {}
        for path in sorted(trial["results"]):
            d = dict(
                record,
                settings=dict(stage="F", delta_km=delta, energy=cfg),
                mission=mission,
                _training_path=path,
            )
            raw = z.read(f"training/{key}/energy{path}.json")
            trace = json.loads(raw)
            frames, actions = trace["frames"], trace["actions"]
            check(
                (trace["seed"], trace["strategy"], trace["stage"])
                == (key, "energy", "F"),
                "energy branch",
            )
            if first is None:
                first = frames[0]
            check(first == frames[0], "training initial state changed")
            x = {
                a["arbitration"]["energy"]["stage"]: a
                for a in actions
                if a["arbitration"]["energy"]["stage"] is not None
            }
            check(
                {s: a["arbitration"]["energy"]["features"] for s, a in x.items()}
                == trial["decisions"][path],
                "training observations",
            )
            if "daylight" in x:
                t = x["daylight"]["seconds"]
                prefix = hashlib.sha256(
                    json.dumps(frames[: t + 1], separators=(",", ":")).encode()
                ).digest()
                check(
                    prefixes.setdefault(path[0], (t, prefix)) == (t, prefix),
                    "unpaired branch prefix",
                )
            check_policy("F", "energy", actions, d["policy"])

            @lru_cache(None)
            def field(k):
                return np.asarray([f[k] for f in frames])

            stats = trial["results"][path]
            detail = orbit(d, dict(seed=key, energy=stats), "energy", trace, field)
            field.cache_clear()
            yield dict(
                id=record["id"],
                training_seed=record["training_seed"],
                energy_seed=record["energy"]["training_seed"],
                seed=key,
                arm="energy" + path,
                delta_km=delta,
                **cfg,
                frames=len(frames),
                decisions=len(actions),
                raw_sha256=hashlib.sha256(raw).hexdigest(),
                objective=trial["utilities"][path],
                **stats,
                **detail,
            )
