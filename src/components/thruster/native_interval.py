"""Keep the tank and dynamic effector on the same completed integration interval."""

from Basilisk.architecture import sysModel

from .model import ThrusterTransient


class NativePulseInterval(sysModel.SysModel):
    """Prepare [previous, now) before the spacecraft executes its RK stages.

    The native effector reads each command after spacecraft dynamics at its
    timestamp. The controller must not overwrite it before this model runs.
    Integrate partial openings as mean thrust, with no extra RK endpoint.
    """

    def __init__(self, effector, timing):
        super().__init__()
        self.ModelTag = "project_propulsion_interval"
        self.effector = effector
        self.timing = timing

    def Reset(self, nanos):
        self.previous = nanos
        self.last_command = None
        self.ends = [0.0] * len(self.timing)
        self.ramps = [
            ThrusterTransient(0.0, 0.0, up, down, time_s=nanos * 1e-9)
            for _, _, up, down in self.timing
        ]
        self.ratings = []
        self.fractions = [0.0] * len(self.timing)

    def UpdateState(self, nanos):
        if nanos <= self.previous:
            return
        t0, t1 = self.previous * 1e-9, nanos * 1e-9
        dt = (nanos - self.previous) * 1e-9
        self.previous = nanos
        e = self.effector
        cmd = e.cmdsInMsg
        widths = None
        if cmd.isWritten() and cmd.timeWritten() != self.last_command:
            self.last_command = cmd.timeWritten()
            widths = cmd().OnTimeRequest
        if (
            widths is None
            and not any(self.fractions)
            and not any(r.requested for r in self.ramps)
        ):
            return
        commands = e.NewThrustCmds
        for i, unit in enumerate(e.thrusterData):
            ramp = self.ramps[i]
            if widths is not None:
                # Idle intervals are skipped above. Advance the closed valve
                # before accepting a new leading edge, including sub-step pulses.
                ramp.advance(t0)
                width = widths[i]
                accepted = width > 0 and (
                    width >= unit.MinOnTime or self.ends[i] > t0 + 1e-10
                )
                self.ends[i] = t0 + width if accepted else t0
                ramp.command(accepted)
            area = 0.0
            if ramp.requested and self.ends[i] <= t1 + 1e-10:
                area = ramp.advance(min(t1, max(t0, self.ends[i])))
                ramp.command(False)
            area += ramp.advance(t1)
            duty = min(1.0, max(0.0, area / dt))
            duty = 0.0 if duty < 1e-10 else 1.0 if duty > 1.0 - 1e-10 else duty
            self.fractions[i] = duty
            if 0.0 < duty < 1.0:
                self.ratings.append((unit, unit.MaxThrust))
                unit.MaxThrust *= duty
            # Hardware minimum applies to the original command, not to its last slice.
            commands[i] = max(unit.MinOnTime, 2 * dt) if duty else 0.0
        e.ConfigureThrustRequests(t0)
        # FuelTank asks for mDot before the first force evaluation in a stage.
        e.computeForceTorque(t0, dt)


class RestorePulseRatings(sysModel.SysModel):
    def __init__(self, interval):
        super().__init__()
        self.ModelTag = "project_propulsion_interval_restore"
        self.interval = interval

    def UpdateState(self, nanos):
        for unit, rating in self.interval.ratings:
            unit.MaxThrust = rating
        self.interval.ratings.clear()
