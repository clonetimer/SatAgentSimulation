"""Sample and delay calibrated Basilisk IMU messages before sensor fusion."""
from collections import deque
from fractions import Fraction
import math

import numpy as np
from Basilisk.architecture import messaging, sysModel


_IMU_INCREMENTS = {"AngVelPlatform": "DRFramePlatform", "AccelPlatform": "DVFramePlatform"}


class ImuMeasurementSchedule:
    """Queue acquired frames and deliver the latest frame due at a given instant."""

    def __init__(self, period_s, delay_s):
        if period_s is not None and (not math.isfinite(period_s) or period_s <= 0):
            raise ValueError("IMU 测量周期须为正有限数")
        if not math.isfinite(delay_s) or delay_s < 0:
            raise ValueError("IMU 测量输出延迟须为非负有限数")
        self.period_ns = max(1, round(Fraction(period_s) * 1_000_000_000)) if period_s is not None else None
        self.delay_ns = round(Fraction(delay_s) * 1_000_000_000)
        self.reset()

    def reset(self):
        self.pending = deque()
        self.next_capture_ns = None

    def acquire(self, stamp, read):
        if self.next_capture_ns is None or stamp >= self.next_capture_ns:
            self.pending.append((stamp, read()))
            if self.period_ns is not None:
                origin = self.next_capture_ns if self.next_capture_ns is not None else stamp
                self.next_capture_ns = origin + ((stamp - origin) // self.period_ns + 1) * self.period_ns

    def deliver(self, now):
        latest = None
        while self.pending and self.pending[0][0] + self.delay_ns <= now:
            latest = self.pending.popleft()
        return latest


class MeasurementOutputTiming(sysModel.SysModel):
    """Publish an installed sensor's sampled output without changing its measurement model."""

    def __init__(self, source, period_s, delay_s, message_factory, payload_factory, *,
                 calibration_fields, skip_first=False):
        super().__init__()
        self.source = source.addSubscriber()
        self.payload_factory = payload_factory
        self.skip_first = skip_first
        self.calibration = {name: np.zeros(3) for name in calibration_fields}
        self.schedule = ImuMeasurementSchedule(period_s, delay_s)
        self.reset_count = 0
        self.last_output_s = -1.0
        self.output = message_factory()
        self.Reset(0)

    @property
    def period_s(self):
        return self.schedule.period_ns * 1e-9 if self.schedule.period_ns is not None else 0.0

    def set_output_period(self, period_s, _now):
        replacement = ImuMeasurementSchedule(period_s, self.schedule.delay_ns * 1e-9)
        replacement.pending = self.schedule.pending
        self.schedule = replacement

    def set_calibration(self, field, correction):
        correction = np.asarray(correction, dtype=float)
        if field not in self.calibration or correction.shape != (3,) or not np.isfinite(correction).all():
            raise ValueError("标定修正须为有限数，且与装机通道匹配")
        self.calibration[field] = correction

    def _capture(self, dt_s):
        source = self.source()
        sample = self.payload_factory()
        for field, correction in self.calibration.items():
            raw = getattr(source, field)
            if field == "OutputData":
                sample.OutputData = max(0.0, raw + correction[0]) if raw > 0.0 and correction[0] else raw
                continue
            setattr(sample, field, (np.asarray(raw) + correction).tolist() if correction.any() else raw)
            increment = _IMU_INCREMENTS.get(field)
            if increment:
                raw_increment = getattr(source, increment)
                setattr(sample, increment, (np.asarray(raw_increment) + correction * dt_s).tolist()
                        if correction.any() else raw_increment)
        return sample, self.calibration.copy()

    def reset_readout(self, now):
        self.Reset(now)
        if self.source.isWritten():
            self.first_source_ns = self.last_source_ns = self.source.timeWritten()
        if not self.skip_first:
            self.schedule.next_capture_ns = now + (self.schedule.period_ns or 0)
            self.output.write(self.payload_factory(), now, self.moduleID)
        self.reset_count += 1

    def Reset(self, now):
        self.schedule.reset()
        self.last_output_s = -1.0
        self.first_source_ns = self.last_source_ns = None
        self.measured_ns = None
        self.sample_time_s = -1.
        self.sample_age_s = -1.
        self.valid = False
        self.applied_calibration = np.zeros(3 * len(self.calibration))

    def UpdateState(self, now):
        if self.source.isWritten():
            stamp = self.source.timeWritten()
            if self.first_source_ns is None:
                self.first_source_ns = stamp
            if (not self.skip_first or stamp > self.first_source_ns) and stamp != self.last_source_ns:
                dt_s = (stamp - self.last_source_ns) * 1e-9 if self.last_source_ns is not None else 0.0
                self.schedule.acquire(stamp, lambda: self._capture(dt_s))
            self.last_source_ns = stamp
        latest = self.schedule.deliver(now)
        if latest is not None:
            self.measured_ns, (sample, calibration) = latest
            self.applied_calibration = np.concatenate(tuple(calibration.values()))
            self.output.write(sample, now, self.moduleID)
            self.valid = True
            self.last_output_s = now * 1e-9
            self.sample_time_s = self.measured_ns * 1e-9
        if self.measured_ns is not None:
            self.sample_age_s = (now - self.measured_ns) * 1e-9

    def recorder(self, period):
        return self.logger(("sample_time_s", "sample_age_s", "last_output_s", "period_s",
                            "reset_count", "valid", "applied_calibration"), period)


class ImuMeasurementTiming(MeasurementOutputTiming):
    def __init__(self, source, period_s, delay_s):
        super().__init__(source, period_s, delay_s, messaging.IMUSensorMsg,
                         messaging.IMUSensorMsgPayload, skip_first=True,
                         calibration_fields=_IMU_INCREMENTS)
