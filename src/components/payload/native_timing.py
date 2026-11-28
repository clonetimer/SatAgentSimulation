"""Drive actual native payload sampling, data rate and EPS load."""
import math

from Basilisk.architecture import messaging, sysModel

from components.payload.timing import ObservationTiming
from components.payload_sensor.acquisition import ExposureClock


class NativeObservationTiming(sysModel.SysModel):
    def __init__(self, settings, instrument, requested, permitted, powered, mission_mode, power_w, standby_w,
                 *, sensor=None, guidance=None):
        super().__init__()
        self.ModelTag = "project_payload_observation_timing"
        self.settings = settings
        self.instrument = instrument
        self.rate_bps = instrument.nodeBaudRate
        self.power_w = power_w
        self.standby_w = standby_w
        self.power_sink = None
        self.duty = self.phase = self.average_power_w = self.cumulative_bits = 0.
        self.sensor = sensor
        self.frames = 0
        self.sensor_angle_deg = 0.
        self.sensor_in_view = False
        self.guidance = messaging.AttGuidMsgReader()
        if guidance is not None:
            self.guidance.subscribeTo(guidance)
        self.requested = messaging.DeviceCmdMsgReader()
        self.permitted = messaging.DeviceStatusMsgReader()
        self.powered = messaging.DeviceStatusMsgReader()
        self.mode = messaging.DeviceStatusMsgReader()
        for reader, source in ((self.requested, requested), (self.permitted, permitted),
                               (self.powered, powered), (self.mode, mission_mode)):
            reader.subscribeTo(source)
        self.command = messaging.DeviceCmdMsg()
        self.status = messaging.DeviceStatusMsg()

    def Reset(self, now):  # noqa: N802
        self.timing = ObservationTiming(*self.settings)
        self.exposures = ExposureClock(self.sensor) if self.sensor and self.sensor.frame_rate_hz is not None else None
        self.frames = 0
        self.previous_ns = now
        self.duty = self.phase = self.average_power_w = self.cumulative_bits = 0.
        self._write_outputs(now)

    def UpdateState(self, now):  # noqa: N802
        start = self.previous_ns * 1e-9
        dt = (now - self.previous_ns) * 1e-9
        self.previous_ns = now
        requested = self.requested.isWritten() and bool(self.requested().deviceCmd)
        powered = self.powered.isWritten() and bool(self.powered().deviceStatus)
        permitted = self.permitted.isWritten() and bool(self.permitted().deviceStatus)
        if self.sensor is not None:
            pointing = 0.
            if self.guidance.isWritten():
                pointing = math.degrees(4. * math.atan(math.hypot(*self.guidance().sigma_BR)))
            self.sensor_angle_deg = self.sensor.off_axis_deg(pointing)
            self.sensor_in_view = self.sensor.in_view(pointing)
            permitted = permitted and self.sensor_in_view
        mode = self.mode().deviceStatus if self.mode.isWritten() else 0
        active, self.phase = self.timing.integrate(
            start, start + dt, mode, requested, powered, permitted, edge_at=start + dt,
        )
        self.duty = active / dt if dt else 0.
        bits = active * self.rate_bps
        if self.exposures is not None and dt:
            frames = self.exposures.advance(active)
            self.frames += frames
            bits = frames * self.sensor.bits_per_frame
        self.cumulative_bits += bits
        self.average_power_w = (self.standby_w + self.duty * (self.power_w - self.standby_w)) if powered else 0.
        self.instrument.nodeBaudRate = bits / dt if dt else 0.
        if self.power_sink is not None:
            self.power_sink.nodePowerOut = -self.average_power_w
        self._write_outputs(now)

    def _write_outputs(self, now):
        command = messaging.DeviceCmdMsgPayload()
        status = messaging.DeviceStatusMsgPayload()
        command.deviceCmd = status.deviceStatus = int(self.duty > 0.)
        self.command.write(command, now, self.moduleID)
        self.status.write(status, now, self.moduleID)

    def recorder(self, period):
        return self.logger(("phase", "duty", "average_power_w", "cumulative_bits",
                            "sensor_angle_deg", "sensor_in_view", "frames"), period)
