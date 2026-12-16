"""Limit native propulsion feed from the shared tank's integrated mass."""
from Basilisk.architecture import messaging, sysModel

from components.thruster.model import G0


class TankFeedLimit(sysModel.SysModel):
    """Limit the next dynamics step's withdrawal to the usable propellant."""

    def __init__(self, spacecraft, tank, effector, residual_kg, *, interval=None):
        super().__init__()
        self.ModelTag = "project_propulsion_tank_feed"
        self.spacecraft = spacecraft
        self.tank = tank
        self.effector = effector
        self.residual_kg = residual_kg
        self.interval = interval
        self.feed_open = True
        self.outputs = []
        for output in effector.thrusterOutMsgs:
            reader = messaging.THROutputMsgReader()
            reader.subscribeTo(output)
            self.outputs.append(reader)

    def pulse_in_progress(self, now_s):
        return (any(output.isWritten() and output().thrustFactor > 1e-10 for output in self.outputs)
                or self._command_still_active(now_s))

    def _command_still_active(self, now_s):
        command = self.effector.cmdsInMsg
        if not command.isWritten():
            return False
        start_s = command.timeWritten() * 1e-9
        return any(width > 0 and start_s + width > now_s + 1e-10 for width in command().OnTimeRequest)

    def Reset(self, now):  # noqa: N802
        self.previous_ns = now
        self.ratings = ()

    def UpdateState(self, now):  # noqa: N802
        dt = (now - self.previous_ns) * 1e-9
        t_start = self.previous_ns * 1e-9
        self.previous_ns = now
        mass_state = self.spacecraft.dynManager.getStateObject(self.tank.getNameOfMassState())
        usable_kg = max(0., float(mass_state.getState()[0][0]) - self.residual_kg)
        thrusters = self.effector.thrusterData
        command = self.effector.cmdsInMsg
        widths = command().OnTimeRequest if command.isWritten() else ()
        start = command.timeWritten() * 1e-9 if widths else 0.
        potential_rate = 0.
        for index, thruster in enumerate(thrusters):
            output = self.outputs[index]
            active = output.isWritten() and output().thrustFactor > 0.
            pending = index < len(widths) and widths[index] > 0. and start + widths[index] >= t_start
            flowing = active or pending
            if self.interval is not None:
                flowing = self.interval.fractions[index] > 0
            if flowing and thruster.steadyIsp > 0.:
                potential_rate += thruster.MaxThrust / (G0 * thruster.steadyIsp)
        requested_kg = dt * potential_rate
        fraction = 1.
        if not self.feed_open or usable_kg <= 1e-12:
            fraction = 0.
        elif requested_kg > usable_kg:
            fraction = usable_kg / requested_kg
        if fraction < 1.:
            # Limit the same native quantity used for both force and mass
            # flow at every integrator stage, including the initial stage.
            self.ratings = tuple((thruster, thruster.MaxThrust) for thruster in thrusters)
            for thruster, rating in self.ratings:
                thruster.MaxThrust = rating * fraction


class TankFeedRestore(sysModel.SysModel):
    """Restore rated thrust after integration and before telemetry is written."""

    def __init__(self, feed):
        super().__init__()
        self.ModelTag = "project_propulsion_tank_feed_restore"
        self.feed = feed

    def UpdateState(self, now):  # noqa: N802
        for thruster, rating in self.feed.ratings:
            thruster.MaxThrust = rating
        self.feed.ratings = ()
