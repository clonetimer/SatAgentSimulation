"""Energy decisions above the frozen RL-F coordinated PPO.

Two opportunities matter for the short flight. Before a burn, a single
40 s Sun command can put the array in a productive attitude for the whole
pulse train. The first discretionary daylight slot can then be spent charging
instead of initiating the early nadir slew. Never command a pulse here.
"""

from __future__ import annotations

from math import acos, asin, atan2, cos, pi, radians, sqrt

import numpy as np

if __package__:
    from . import learning_autonomy as task
    from . import learning_autonomy_guidance as g
    from . import learning_autonomy_joint as joint
    from .learning_autonomy_hierarchy import fingerprint
else:
    import learning_autonomy as task
    import learning_autonomy_guidance as g
    import learning_autonomy_joint as joint
    from learning_autonomy_hierarchy import fingerprint

VERSION = "reserve-fqi-v1"
STAGES = ("launch", "daylight")
FEATURES = (
    "bias",
    "charge",
    "low_soc",
    "time_to_shadow",
    "forecast_shortfall",
    "access_lead",
    "charge_alignment",
    "altitude_request",
    "ready_data",
)
COSTS = dict(
    slew_s=0.002,
    attitude_wh=5.0,
    low_margin=6.0,
    terminal_deficit=4.0,
    protection=5.0,
    failure=16.0,
)
RIDGE = 0.65
# Approximation used only to forecast. Physical eclipse, power, steering,
# service, orbit acquisition and the common reward are unchanged.
R = 6928136.6
RATE = sqrt(398600436000000.0 / R**3)
HALF_SHADOW = asin(6378136.6 / R)
CAPACITY_J = 80.0 * 3600
STANDBY_W = 22.0 + 3 * 0.4
NORMAL_W = 1361 * 0.20  # normal incidence at 1 AU, for forecasting only


def forecast(x, launch, duration=g.DURATION):
    """Equinox cylindrical shadow. Extrapolate from observed phase, not a seed.

    Estimate reserve at the next exit without a Sun turn now. At launch, an
    initial burn holds the old attitude until the first free slot. At a
    daylight option a nadir slew would replace solar tracking. Use a
    conservative zero harvest for that slew and the following night.
    """
    soc, alignment = float(x[9]), float(x[22])
    phase = atan2(float(x[11]), float(x[12]))
    entry = ((pi - HALF_SHADOW - phase) % (2 * pi)) / RATE
    if x[10] < 1 and entry > pi / RATE:
        entry = 0.0
    remaining = duration * float(x[7])
    horizon = min(remaining, entry + 2 * HALF_SHADOW / RATE)
    # For a near-circular transfer, the first tangential pulse train
    # supplies about half of the requested change in semi-major axis.
    burn = abs(float(x[0])) * 1000 * RATE * 330 / (4 * g.THRUST) if launch else 0.0
    sun_slew = acos(np.clip(2 * alignment - 1, -1, 1)) / radians(2) + 20
    access = 600 * min(float(x[18]), float(x[19]))
    available = (
        max(0.0, min(remaining, entry, access) - burn - sun_slew) if launch else 0.0
    )
    floor = (
        min(1.0, soc + 240 * available / CAPACITY_J)
        - (STANDBY_W * horizon + 4 * min(horizon, burn)) / CAPACITY_J
    )
    obs = [
        1.0,
        (soc - 0.60) * 4.0,
        max(0.0, (0.5 - soc) * 6.0),
        min(entry, 1800.0) / 900.0 - 1.0,
        min(1.5, max(0.0, (0.45 - floor) * 5)),
        access / 600.0,
        alignment,
        abs(float(x[0])) / 2,
        float(x[15]),
    ]
    return dict(entry_s=entry, projected_soc=floor, features=obs)


class ReturnTracker:
    """Estimate an affordable return using only the previous 40 s of flight.

    Sample the array's angular departure from the Sun during an actual
    observation slew. After a veto remember that estimate until light returns,
    so the reverse slew itself cannot be mistaken for a faster outbound slew.
    """

    def __init__(self, recovery=False, *, current=False):
        self.current = current
        self.recovery = recovery or current
        self.previous = None
        self.held = None
        self.exposure = None

    def estimate(self, x, proposed, duration):
        previous = self.previous
        self.previous = None
        if x[10] > 0:
            self.held = None
            self.exposure = None
        if not _can_defer(x, proposed, duration):
            return None
        angle = acos(max(-1, min(1, 2 * float(x[22]) - 1)))
        self.previous = angle
        if previous is not None and angle > previous:
            speed = (angle - previous) / g.PERIOD
            imaging = g.IMAGE_MB / g.CAPTURE_MB_S
            wait = 600 * float(x[18]) + imaging
            target = acos(max(-1, min(1, 2 * float(x[20]) - 1)))
            # Approximate the motion of the viewing direction by orbital phase.
            # Do not extrapolate a continued outbound turn beyond that goal.
            peak = min(pi, angle + speed * wait, angle + target + RATE * wait)
            # Keep one decision slot for braking and the original minimum.
            budget = min(2 * HALF_SHADOW / RATE, g.PERIOD + peak / speed)
            if self.held is None or budget > self.held["budget_s"]:
                return dict(
                    rate_rad_s=speed,
                    budget_s=max(4 * g.PERIOD, budget),
                    carried=False,
                )
        return self.held

    def keep_sun(self, x, estimate, prior):
        """Don't coast past the array's useful hemisphere without drive.

        Only the last 4 s acceleration permission is current. A grant near
        the start of a 40 s interval may already have expired. Retain the
        whole-interval vote for comparison with archived recovery runs.
        Preserve the existing safety decisions and all throttle commands.
        """
        if not (self.recovery and estimate):
            return None
        until = _to_sunlight(x)
        exit_soc = float(x[9]) - STANDBY_W * until / CAPACITY_J
        carried = self.exposure is not None
        if not carried:
            if (
                estimate["carried"]
                or exit_soc >= g.RESERVE
                or len(prior) * joint.h.ac.PERIOD != g.PERIOD
                or not all(
                    v["votes"]["C"][2] == 2
                    for v in (prior[-1:] if self.current else prior)
                )
            ):
                return None
            angle = min(pi, self.previous + g.PERIOD * estimate["rate_rad_s"])
            watts = NORMAL_W * max(0.0, cos(angle))
            if watts >= STANDBY_W:
                return None
            self.exposure = dict(
                projected_angle_deg=angle * 180 / pi, projected_sun_w=watts
            )
            if self.current:
                self.exposure["restricted_steps"] = sum(
                    int(v["votes"]["C"][2] == 2) for v in prior
                )
        return dict(
            until_sun_s=until,
            horizon_s=until,
            projected_soc=exit_soc,
            recovery=dict(self.exposure, carried=carried),
        )

    def defer(self, estimate):
        self.previous = None
        if estimate:
            self.held = dict(estimate, carried=True)


def _can_defer(x, proposed, duration):
    return (
        duration * float(x[7]) > g.DURATION
        and proposed == 5
        and x[10] == 0
        and x[22] >= 0.5
        and not (x[13] and x[20] >= (1 + np.cos(radians(25))) / 2)
    )


def _to_sunlight(x):
    phase = atan2(float(x[11]), float(x[12]))
    return ((pi + HALF_SHADOW - phase) % (2 * pi)) / RATE


def return_reserve(x, proposed, duration, estimate=None):
    """Before committing to a capture, budget one product and the return turn.

    No charge credited in shadow. Never inhibit a burn, an ongoing capture
    or a downlink. The fixed forecast remains the minimum and the default
    for old archives.
    """
    if not _can_defer(x, proposed, duration):
        return None
    until_sun = _to_sunlight(x)
    delay = 600 * float(x[18])
    imaging = g.IMAGE_MB / g.CAPTURE_MB_S
    turn_s = estimate["budget_s"] if estimate else 4 * g.PERIOD
    horizon = min(until_sun, delay + imaging + turn_s)
    work = min(imaging, max(0.0, horizon - delay))
    margin = float(x[9]) - (STANDBY_W * horizon + g.PAYLOAD_W * work) / CAPACITY_J
    if margin < g.RESERVE:
        return dict(until_sun_s=until_sun, horizon_s=horizon, projected_soc=margin)
    return None


class FixedCoordinator(joint.JointCoordinator):
    """58% permission => always prepoint. Unmodified A–D wheel advice."""

    def choose(self, obs):
        self.preview(obs)
        return self.project(obs, [1, 0])


class ReserveCoordinator(joint.JointCoordinator):
    """Read only online telemetry. Forced actions exist only in training rollouts."""

    def __init__(
        self,
        mission,
        experts,
        parent,
        actor,
        explore=None,
        *,
        duration=g.DURATION,
        segmented=False,
        prepoint=False,
        measured=False,
        recovery=False,
        current_permission=False,
    ):
        super().__init__(mission, experts, parent)
        self.actor = actor
        self.explore = explore
        self.duration = duration
        self.segmented = segmented or prepoint
        self.prepoint = prepoint
        self.tracker = (
            ReturnTracker(recovery, current=current_permission)
            if measured or recovery or current_permission
            else None
        )
        self.seen_slot = False
        self.bank = False

    def choose(self, obs):
        prior = getattr(self, "current", {}).get("attitude", ())
        proposed = super().choose(obs)[0]
        raw = self.current["joint"]
        if not self.optional:
            self.bank = False
        opening = (
            raw["new_option"]
            and self.tracking
            and not self.seen_slot
            and obs[10] > 0
            and obs[9] < 0.95
            and min(obs[18], obs[19]) * 600 > 160
        )
        launch = (
            obs[7] == 1
            and 1 <= proposed <= 4
            and obs[10] > 0
            and min(obs[18], obs[19]) * 600 > 160
        )
        charge = False
        output = dict(proposed=proposed, stage=None)
        if launch or opening:
            stage = STAGES[0 if launch else 1]
            forecast_now = forecast(obs, launch, self.duration)
            if self.explore is None:
                value = float(
                    np.dot(self.actor["weights"][stage], forecast_now["features"])
                )
                charge = value > 0
            else:
                value = None
                charge = self.explore[0 if launch else 1] == "1"
            output.update(stage=stage, value=value, **forecast_now)
            if opening:
                self.bank = charge
                self.seen_slot = True
        # An elective extension ends as soon as the underlying slot closes.
        # Keep throttle, ground contacts and low-charge protection independent.
        intervene = bool((launch and charge) or self.bank)
        estimate = None
        if self.tracker is not None:
            estimate = self.tracker.estimate(
                obs, 7 if intervene else proposed, self.duration
            )
            if estimate:
                output["turn_estimate"] = estimate
        if not intervene:
            protected = (
                self.tracker.keep_sun(obs, estimate, prior) if estimate else None
            )
            budget = protected or return_reserve(obs, proposed, self.duration, estimate)
            if budget is not None:
                if self.tracker is not None:
                    self.tracker.defer(estimate)
                output["return_reserve"] = budget
                intervene = True
        output["bank"] = intervene
        self.current["energy"] = output
        if intervene:
            self.prepared = False
            return [7]
        return [proposed]

    def steer(self, error, omega, speeds, t, watts, soc, solar):
        """Evaluate a smaller Sun slew when the acceleration request stalls.

        Keep the full goal for navigation, the slew clock and service geometry.
        A proportional command to an intermediate rotation along the same axis
        is exactly K * scale * ratio * full_MRP. Do not change rate damping,
        brake/hold decisions, the installed rate limit or any native gate.
        """
        direct = super().steer(error, omega, speeds, t, watts, soc, solar)
        if not self.segmented:
            return direct
        decision = self.current["energy"]
        record = self.current["attitude"][-1]
        votes = record["votes"]
        # The 40 s decision stores (1 + cos(incidence)) / 2 even in
        # eclipse. Only allow a blocked Sun turn to start in shadow if
        # the array faces away. Never request Sun instead of a service.
        shadow_start = self.prepoint and self.features[2] < 0.5
        if (
            not (decision["bank"] or decision["proposed"] == 7)
            or t % g.PERIOD < joint.h.ac.PERIOD
            or (self.features[1] <= 0 and not shadow_start)
            or solar >= 22.0  # the array already covers the platform draw
            or soc < g.RESERVE
            or np.linalg.norm(omega) >= radians(g.RATE_LIMIT)
            or votes["B"][1] != 0
            or votes["C"][2] != 2
        ):
            return direct
        # One 4 s guidance interval at the 2 deg/s fallback reference rate.
        bound = np.tan(radians(2.0 * joint.h.ac.PERIOD) / 4)
        size = np.linalg.norm(error)
        if size <= bound:
            return direct
        ratio = float(bound / size)
        step = error * ratio
        obs = joint.h.attitude_observation(step, omega, speeds, t, watts, soc, solar)
        # Keep A, B and D on the true goal. Ask the same frozen C policy how
        # much drive it grants for this smaller physical reference.
        advice = self.select["C"](obs)
        limited = dict(votes, C=advice)
        scale = joint.h.wheel_reference(limited, step, omega)
        candidate = joint.drive(scale, limited, step, omega, self.pace) * ratio
        execute = bool(candidate > direct + 1e-12)
        record["sun_step"] = dict(
            observation=obs.tolist(),
            vote=advice,
            ratio=ratio,
            direct_gain=direct,
            applied=execute,
        )
        if execute:
            record["gain_scale"] = candidate
            return candidate
        return direct


def training_utility(summary):
    """Extra costs are for learning only. All four evaluation arms retain F scores."""
    charges = dict(
        slew_s=summary["slew_s"],
        attitude_wh=summary["attitude_wh"],
        low_margin=max(0, 0.45 - summary["min_soc"]),
        terminal_deficit=max(0, 0.8 - summary["final_soc"]),
        protection=float(summary["min_soc"] < g.RESERVE),
        failure=float(not summary["success"]),
    )
    return float(summary["score"] - sum(COSTS[k] * v for k, v in charges.items()))


def curriculum(seed, count, settings):
    """A mix of selected conditions and independent, stratified power stress."""
    rng = np.random.default_rng([seed, 0x5E1F])
    heights = g.orbit_deltas(seed, settings["delta_km"], count)
    for i, height in enumerate(heights):
        if i % 6 == 0:
            profile = settings["energy"]
        else:
            j = i % 6 - 1
            soc = rng.uniform(
                *[(0.33, 0.44), (0.46, 0.62), (0.61, 0.85), (0.33, 0.52), (0.54, 0.84)][
                    j
                ]
            )
            lead = rng.integers(
                *[(270, 530), (250, 690), (600, 1450), (610, 1550), (350, 1900)][j]
            )
            profile = dict(initial_soc=round(float(soc), 4), eclipse_lead_s=int(lead))
            if i % 4 != 3:
                profile.update(
                    first_s=int(rng.integers(21, 68)) * 40,
                    spacing_s=int(rng.integers(6, 16)) * 20,
                )
        for flag in ("blocks", "sun_start", "turn_budget"):
            if flag in settings["energy"]:
                profile = dict(profile, **{flag: settings["energy"][flag]})
        yield dict(seed=seed + i + 1, delta_km=height, energy=profile)


def _fit(rows):
    """Ridge regression on a paired action-value gap with bounded influence."""
    if not rows:
        return np.zeros(len(FEATURES))
    x = np.asarray([r[0] for r in rows], dtype=float)
    y = np.asarray([r[1] for r in rows], dtype=float)
    confidence = 1 / np.maximum(1.0, np.abs(y) / 2)
    return np.linalg.solve(
        x.T @ (x * confidence[:, None]) + RIDGE * np.eye(x.shape[1]),
        x.T @ (confidence * y),
    )


def fit(history):
    """Finite-horizon fitted Q differences, backwards from actual terminal rewards.

    Both actions are integrated under each seed. Episode-common rewards cancel.
    Bootstrap launch returns with the daylight choice fitted *without* either
    trajectory from this seed. Negative Q differences keep the inherited PPO.
    """

    def daylight(exclude):
        return _fit(
            [
                (
                    trial["decisions"][path]["daylight"],
                    trial["utilities"][path[0] + "1"] - trial["utilities"][path],
                )
                for trial in history
                if trial is not exclude
                for path in ("00", "10")
                if path in trial["decisions"] and "daylight" in trial["decisions"][path]
            ]
        )

    launch = []
    for trial in history:
        decisions = trial["decisions"]
        if "launch" not in decisions["00"]:
            continue
        later = daylight(trial)
        returns = []
        for path in ("00", "10"):
            x = decisions[path].get("daylight")
            use = x is not None and np.dot(x, later) > 0
            returns.append(trial["utilities"][path[0] + "1" if use else path])
        launch.append((decisions["00"]["launch"], returns[1] - returns[0]))
    return dict(
        version=VERSION,
        features=list(FEATURES),
        ridge=RIDGE,
        weights=dict(launch=_fit(launch).tolist(), daylight=daylight(None).tolist()),
    )


def train(env, request, settings, run, save):
    """Only visit reachable branches. Do not multiply identical training rows."""
    history = []
    original = env.contract
    try:
        for sample in curriculum(
            request["training_seed"], request["episodes"], settings
        ):
            env.set_energy(sample["energy"])
            env.contract["target_axis_m"] = (
                original["initial_axis_m"] + sample["delta_km"] * 1000
            )
            decisions, utilities, results = {}, {}, {}
            for path in ("00", "01", "10", "11"):
                if path[0] == "1" and "launch" not in decisions["00"]:
                    continue
                if path[1] == "1" and "daylight" not in decisions[path[0] + "0"]:
                    continue
                stats, trace = run(sample["seed"], path)
                decisions[path] = {
                    action["stage"]: action["features"]
                    for r in trace["actions"]
                    if (action := r["arbitration"]["energy"])["stage"]
                }
                utilities[path] = training_utility(stats)
                results[path] = {
                    k: v.item() if isinstance(v, np.generic) else v
                    for k, v in stats.items()
                }
                save(path, trace, len(history))
            history.append(
                dict(
                    **sample, decisions=decisions, utilities=utilities, results=results
                )
            )
    finally:
        env.set_energy(settings["energy"])
        env.contract = original
        env.target = original["target_axis_m"]
        env.pilot = None
    actor = fit(history)
    task.require(
        len(history) == request["episodes"]
        and any(any(v) for v in actor["weights"].values()),
        "Incomplete energy training",
    )
    return dict(
        **request,
        source=None,
        algorithm="paired-fitted-q",
        costs=COSTS,
        history=history,
        actor=actor,
        sha256=fingerprint(actor),
    )


def files(model):
    return [
        f"training/{r['seed']}/energy{path}.json"
        for r in model["history"]
        for path in r["results"]
    ]
