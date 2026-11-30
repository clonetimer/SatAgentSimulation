"""Drive actual native payload sampling, data rate and EPS load."""
import math
from dataclasses import replace

from Basilisk.architecture import messaging, sysModel

from components.payload.timing import ObservationTiming
from components.payload_sensor.acquisition import ExposureClock, sensor_acquisition


class NativeObservationTiming(sysModel.SysModel):
    MODES = ("inherit", "off", "standby")
    INHERIT, ACQUIRING, COMPLETED, CANCELLED, AT_OBSERVATION_LIMIT = range(5)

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
        self.exposures = None
        self.control_mode = "inherit"
        self.sequence_status = self.INHERIT
        self.sequence_target_frames = self.sequence_acquired_frames = 0
        self.sequence_stopped_s = -1.0
        self.instrument_powered = False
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
        self.sequence_status = self.INHERIT
        self.sequence_target_frames = self.sequence_acquired_frames = 0
        self.sequence_stopped_s = -1.0
        self.instrument_powered = False
        self.previous_ns = now
        self.duty = self.phase = self.average_power_w = self.cumulative_bits = 0.
        self._write_outputs(now)

    def set_control_mode(self, mode):
        if mode not in self.MODES:
            raise ValueError("载荷仪器控制模式无效")
        self.control_mode = mode

    def set_sequence(self, action, frames, now_s):
        if self.exposures is None:
            raise ValueError("当前会话未装载按帧采集的载荷传感器")
        if action == "start":
            if type(frames) is not int or not 1 <= frames <= 1_000_000:
                raise ValueError("采集帧数须为 1 至 1000000 的整数")
            if self.control_mode == "off" or self.sequence_status == self.ACQUIRING:
                raise ValueError("载荷已关机或已有采集序列在执行")
            self.sequence_target_frames = frames
            self.sequence_acquired_frames = 0
            self.sequence_stopped_s = -1.0
            self.sequence_status = self.ACQUIRING
            self.timing.observation_s = 0.0
            self.exposures = ExposureClock(self.sensor)
        elif action == "cancel":
            if self.sequence_status != self.ACQUIRING:
                raise ValueError("当前没有正在执行的采集序列")
            self.cancel_sequence(now_s)
        elif action == "inherit":
            if self.sequence_status == self.ACQUIRING:
                raise ValueError("请先取消正在执行的采集序列")
            self.sequence_status = self.INHERIT
            self.sequence_target_frames = self.sequence_acquired_frames = 0
            self.sequence_stopped_s = -1.0
        else:
            raise ValueError("载荷采集序列操作无效")

    def cancel_sequence(self, now_s):
        if self.sequence_status == self.ACQUIRING:
            self.sequence_status = self.CANCELLED
            self.sequence_stopped_s = now_s

    def sequence_request(self):
        return None if self.sequence_status == self.INHERIT else self.sequence_status == self.ACQUIRING

    def set_exposure(self, frame_rate_hz, integration_time_s):
        if self.exposures is None:
            raise ValueError("当前会话未装载按帧采集的载荷传感器")
        limits = sensor_acquisition({
            "frame_rate_hz": frame_rate_hz, "integration_time_s": integration_time_s,
            "bits_per_frame": self.sensor.bits_per_frame,
        })
        if (self.sensor.frame_rate_hz, self.sensor.integration_time_s) != (limits.frame_rate_hz, limits.integration_time_s):
            self.sensor = replace(self.sensor, frame_rate_hz=limits.frame_rate_hz,
                                  integration_time_s=limits.integration_time_s)
            self.exposures = ExposureClock(self.sensor)

    @property
    def control_mode_code(self):
        return self.MODES.index(self.control_mode)

    @property
    def frame_rate_hz(self):
        return self.sensor.frame_rate_hz if self.exposures is not None else 0.

    @property
    def integration_time_s(self):
        return self.sensor.integration_time_s if self.exposures is not None else 0.

    def UpdateState(self, now):  # noqa: N802
        start = self.previous_ns * 1e-9
        dt = (now - self.previous_ns) * 1e-9
        self.previous_ns = now
        requested = self.requested.isWritten() and bool(self.requested().deviceCmd)
        powered = self.powered.isWritten() and bool(self.powered().deviceStatus)
        acquiring = self.sequence_status == self.ACQUIRING
        requested = requested and (acquiring or self.control_mode == "inherit")
        powered = powered and self.control_mode != "off"
        self.instrument_powered = powered
        permitted = self.permitted.isWritten() and bool(self.permitted().deviceStatus)
        if self.sensor is not None:
            pointing = 0.
            if self.guidance.isWritten():
                pointing = math.degrees(4. * math.atan(math.hypot(*self.guidance().sigma_BR)))
            self.sensor_angle_deg = self.sensor.off_axis_deg(pointing)
            self.sensor_in_view = self.sensor.in_view(pointing)
            permitted = permitted and self.sensor_in_view
        mode = self.mode().deviceStatus if self.mode.isWritten() else 0
        if mode == 3 and acquiring:
            self.cancel_sequence(now * 1e-9)
            acquiring = requested = False
        frames_remaining = self.sequence_target_frames - self.sequence_acquired_frames
        maximum_active_s = self.exposures.seconds_until_frames(frames_remaining) if acquiring else math.inf
        active, self.phase = self.timing.integrate(
            start, start + dt, mode, requested, powered, permitted, edge_at=start + dt,
            prewarm=self.control_mode == "standby", maximum_active_s=maximum_active_s,
        )
        self.duty = active / dt if dt else 0.
        bits = active * self.rate_bps
        if self.exposures is not None and dt:
            frames = self.exposures.advance(active)
            self.frames += frames
            bits = frames * self.sensor.bits_per_frame
            if acquiring:
                self.sequence_acquired_frames += frames
                if self.sequence_acquired_frames >= self.sequence_target_frames:
                    self.sequence_status = self.COMPLETED
                    self.sequence_stopped_s = now * 1e-9
                elif self.phase == 3:
                    self.sequence_status = self.AT_OBSERVATION_LIMIT
                    self.sequence_stopped_s = now * 1e-9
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
                            "sensor_angle_deg", "sensor_in_view", "frames", "control_mode_code",
                            "frame_rate_hz", "integration_time_s", "instrument_powered",
                            "sequence_status", "sequence_target_frames", "sequence_acquired_frames",
                            "sequence_stopped_s"), period)
