"""Causal power tracking for the V3 virtual test article only."""
from collections import deque
import math

from .twin_fit import ENERGY, SOC, SUN

CAP = "eps.effective_battery_capacity_wh"
EFF = "eps.panel_efficiency"
KEYS = ("battery_capacity_wh", "solar_efficiency")


class PowerProfile:
    """Linear physical ramp or a held simulation setpoint, read at native integration ticks."""

    def __init__(self, domain, ramp=None):
        self.values = (domain.battery_capacity_wh, domain.solar_efficiency)
        self.ramp = ramp
        self.samples = {}

    def at(self, t):
        if self.ramp is None:
            return self.values
        w = min(1., max(0., (t-self.ramp.start_s)/(self.ramp.end_s-self.ramp.start_s)))
        return tuple(a + w*(b-a) for a, b in zip(self.values, (self.ramp.capacity_wh, self.ramp.efficiency)))

    def record(self, nanos, efficiency):
        if nanos % 500_000_000 == 0:
            self.samples[nanos] = efficiency

    def recorded(self, t):
        return self.samples.pop(round(t*1e9))


def predict(points, target):
    """Least-squares line on the last four valid observations, extrapolated by one sample."""
    center = sum(t for t, _ in points)/len(points)
    variance = sum((t-center)**2 for t, _ in points)
    slope = sum((t-center)*v for t, v in points)/variance if variance else 0
    return sum(v for _, v in points)/len(points) + slope*(target-center)


class TrackingFit:
    """Run a separate native candidate, validate forward predictions and roll back to the live baseline."""

    group = "power"
    keys = KEYS
    profile_type = PowerProfile
    channels = (CAP, EFF)

    def initial_domain(self):
        return type(self.domain)(**{**self.domain.model_dump(), **self.proposal})

    def errors(self, sim, obs):
        return dict(error_wh=sim[CAP]-obs[CAP], error_pp=100*(sim[EFF]-obs[EFF]))

    def set_next(self, t):
        self.profile.values = tuple(self.proposal[k] for k in self.keys)

    def __init__(self, config, factory):
        self.domain = config.simulation
        self.mode = getattr(config, self.group+"_tracking")
        self.factory = factory
        self.continuous_handoff = getattr(config, "continuous_handoff", False)
        self.profile = self.trial = None
        self.windows = [deque(maxlen=4), deque(maxlen=4)]
        self.proposal = {}
        self.phase = "off" if self.mode == "off" else "sampling"
        self.scores = deque(maxlen=3)
        self.bad = self.updates = 0
        self.confirmed = self.rollback = self.confidence = None

    def close(self):
        if self.trial is not None:
            self.trial.abort()
            self.trial = None

    def _handoff(self, t):
        """Keep the validator's coefficients, never its counterfactual history."""
        from .twin import project
        profile = self.profile_type(self.domain)
        runtime = self.factory(self.domain, profile)
        try:
            # Once per run, reconstruct the published prefix at nominal settings.
            for _ in runtime.advance_to(t - 0.5):
                pass
            profile.values = self.profile.values
            row, = runtime.advance_to(t)
            if abs(row["time_s"] - t) > 1e-8:
                raise ValueError("handoff clock mismatch")
            result = project(row)
        except BaseException:
            runtime.abort()
            raise
        self.close()
        self.profile, self.trial = profile, runtime
        return result

    def received(self, pair, trial):
        return pair["physical"], pair["baseline"], trial

    def update(self, pair, rollback=False):
        from .twin import project
        t, base, obs = pair["t"], pair["baseline"], pair["physical"]
        trial = None
        if rollback and self.trial:
            self.phase, self.rollback = "manual", t
            self.close()
        if self.trial:
            rows = list(self.trial.advance_to(t))
            if len(rows) != 1 or abs(rows[0]["time_s"]-t) > 1e-8:
                raise ValueError("candidate clock mismatch")
            trial = project(rows[0])
        observation, reference, candidate = self.received(pair, trial)
        if candidate is not None and trial is not None:
            before, after = self.loss(reference, observation), self.loss(candidate, observation)
            self.scores.append((before, after))
            b, a = map(sum, zip(*self.scores))
            self.confidence = max(0., 1-math.sqrt(a/b)) if b > 1e-12 else None
            if self.phase == "validating":
                if len(self.scores) == 3:
                    if self.confidence is None and a <= 1e-12:
                        self.phase = "watching"
                    elif (self.confidence or 0) >= .5:
                        self.phase = "accepted"
                    else:
                        self.phase = "rejected"
                        self.close()
            else:
                self.bad = self.bad+1 if after > before*1.21+1e-12 else 0
                if self.bad >= 3:
                    self.phase, self.rollback = "automatic", t
                    self.close()
                elif self.phase != "watching" or (self.confidence or 0) >= .5:
                    self.phase = "active"
                    if self.confirmed is None:
                        if self.continuous_handoff:
                            trial = self._handoff(t)
                        self.confirmed = t
                    pair["simulation"] = trial

        elif self.phase == "active" and trial is not None:
            # A missing packet does not revoke an already validated model.
            pair["simulation"] = trial

        # Only after scoring this frame may its observations affect a later step.
        if self.phase == "sampling" or (self.mode == "continuous" and self.trial):
            if observation is not None:
                self.observe(t, observation, reference)
            if self.phase == "sampling" and t >= 2 and len(self.proposal) == len(self.keys):
                initial = self.initial_domain()
                self.profile = self.profile_type(initial)
                self.trial = self.factory(initial, self.profile)
                list(self.trial.advance_to(t))
                self.phase = "validating"
            if self.trial and observation is not None:
                self.set_next(t)
                self.updates += 1
        sim = pair["simulation"]
        pair["calibration"] = dict(
            group=self.group, mode=self.mode, phase=self.phase, confidence=self.confidence,
            confirmed_s=self.confirmed, rollback_s=self.rollback, validation_frames=len(self.scores),
            estimate=self.proposal.copy(), applied=dict(zip(self.keys, (sim[k] for k in self.channels))),
            updates=self.updates, trial_loss=self.scores[-1][1] if trial and candidate is not None else None,
            baseline_loss=self.loss(reference, observation) if observation is not None else None, bad_frames=self.bad,
            **self.errors(sim, obs))


class PowerFit(TrackingFit):
    def observe(self, t, obs, base):
        # No access to physical setpoints, capacity, efficiency or degradation schedule.
        capacity = obs[ENERGY]/obs[SOC] if obs[SOC] > .001 else None
        efficiency = self.domain.solar_efficiency*obs[SUN]/base[SUN] if base[SUN] > 1 and obs[SUN] > 1 else None
        for key, window, value, bound in zip(KEYS, self.windows, (capacity, efficiency), (100000., 1.)):
            if value is None or not 0 < value <= bound+1e-9:
                window.clear()
                continue
            window.append((t, value))
            if len(window) >= 3:
                forecast = predict(window, t+.5)
                if 0 < forecast <= bound+1e-9:
                    self.proposal[key] = min(bound, forecast)

    @staticmethod
    def loss(row, obs):
        return ((row[SOC]-obs[SOC])/.01)**2 + ((row[SUN]-obs[SUN])/100)**2
