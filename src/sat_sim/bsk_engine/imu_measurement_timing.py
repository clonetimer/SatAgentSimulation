"""Sample and delay calibrated Basilisk IMU messages before sensor fusion."""
from collections import deque
from fractions import Fraction
import math

from Basilisk.architecture import messaging, sysModel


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


class ImuMeasurementTiming(sysModel.SysModel):
    def __init__(self, source, period_s, delay_s):
        super().__init__()
        self.source = messaging.IMUSensorMsgReader()
        self.source.subscribeTo(source)
        self.schedule = ImuMeasurementSchedule(period_s, delay_s)
        self.output = messaging.IMUSensorMsg()
        self.Reset(0)

    def Reset(self, now):
        self.schedule.reset()
        self.first_source_ns = self.last_source_ns = None
        self.measured_ns = None
        self.sample_time_s = -1.
        self.sample_age_s = -1.
        self.valid = False

    def UpdateState(self, now):
        if self.source.isWritten():
            stamp = self.source.timeWritten()
            if self.first_source_ns is None:
                self.first_source_ns = stamp
            if stamp > self.first_source_ns and stamp != self.last_source_ns:
                self.schedule.acquire(stamp, self.source)
            self.last_source_ns = stamp
        latest = self.schedule.deliver(now)
        if latest is not None:
            self.measured_ns, sample = latest
            self.output.write(sample, now, self.moduleID)
            self.valid = True
            self.sample_time_s = self.measured_ns * 1e-9
        if self.measured_ns is not None:
            self.sample_age_s = (now - self.measured_ns) * 1e-9

    def recorder(self, period):
        return self.logger(("sample_time_s", "sample_age_s"), period)
