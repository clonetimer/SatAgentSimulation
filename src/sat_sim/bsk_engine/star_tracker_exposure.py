"""Exposure timing and Sun exclusion for one installed star tracker."""
from collections import deque
import math

import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.utilities import RigidBodyKinematics


class StarTrackerExposure(sysModel.SysModel):
    def __init__(self, settings, source, spacecraft, sun, boresight_b, obstructed):
        super().__init__()
        self.period, self.exposure, self.delay, self.sun_limit = settings
        self.source = messaging.STSensorMsgReader()
        self.source.subscribeTo(source)
        self.spacecraft = messaging.SCStatesMsgReader()
        self.spacecraft.subscribeTo(spacecraft)
        self.sun = messaging.SpicePlanetStateMsgReader()
        self.sun.subscribeTo(sun)
        self.boresight_b = boresight_b
        self.obstructed = obstructed
        self.output = messaging.STSensorMsg()
        self.reset_count = 0
        self.alignment_deg = np.zeros(3)
        self.alignment_dcm = np.eye(3)
        self.Reset(0)

    def set_alignment(self, correction_deg):
        correction = np.asarray(correction_deg, dtype=float)
        if correction.shape != (3,) or not np.isfinite(correction).all() or np.linalg.norm(correction) > 180.0:
            raise ValueError("星敏感器安装偏差须为有限旋转向量，合成转角不得超过 180°")
        self.alignment_deg = correction
        self.alignment_dcm = RigidBodyKinematics.PRV2C(np.radians(correction))

    def set_output_period(self, period_s, now):
        if period_s < self.exposure:
            raise ValueError("星敏感器输出周期不能短于曝光时间")
        self.period = period_s
        self.next_start = min(self.next_start, now * 1e-9)

    def reset_readout(self, now):
        self.Reset(now)
        self.reset_count += 1

    def Reset(self, now):
        self.pending = deque()
        self.last_output_s = -1.0
        self.next_start = now / 1e9
        self.end = None
        self.frame_blocked = False
        self.applied_alignment_deg = np.zeros(3)
        self.valid = self.sun_excluded = False
        self.sample_time_s = self.sample_age_s = self.sun_separation_deg = -1.
        self.output.write(messaging.STSensorMsgPayload(), now, self.moduleID)

    def _begin_exposure(self, t, blocked):
        if t + 1e-10 >= self.next_start:
            skipped = max(0, math.floor((t - self.next_start) / self.period))
            start = self.next_start + skipped * self.period
            self.next_start = start + self.period
            self.end, self.frame_blocked = start + self.exposure, blocked
            self.exposure_alignment_deg = self.alignment_deg
            self.exposure_alignment_dcm = self.alignment_dcm

    def _capture(self):
        payload = messaging.STSensorMsgPayload()
        if self.frame_blocked or not self.source.isWritten():
            return payload, False
        source = self.source()
        quaternion = source.qInrtl2Case
        if not any(quaternion):
            return payload, False
        if self.exposure_alignment_deg.any():
            # Compose N→case with the reported-case→corrected-case rotation in tracker axes.
            quaternion = RigidBodyKinematics.C2EP(
                self.exposure_alignment_dcm @ RigidBodyKinematics.EP2C(quaternion)).tolist()
        payload.qInrtl2Case = quaternion
        payload.timeTag = source.timeTag
        return payload, True

    def UpdateState(self, now):
        t = now / 1e9
        self.sun_excluded = False
        if self.sun_limit is not None and self.spacecraft.isWritten() and self.sun.isWritten():
            state = self.spacecraft()
            direction = np.asarray(self.sun().PositionVector) - np.asarray(state.r_BN_N)
            length = np.linalg.norm(direction)
            self.sun_separation_deg = -1.
            if length > 0 and math.isfinite(length):
                body = RigidBodyKinematics.MRP2C(state.sigma_BN) @ (direction / length)
                self.sun_separation_deg = math.degrees(math.acos(float(np.clip(body @ self.boresight_b, -1, 1))))
            self.sun_excluded = self.sun_separation_deg < 0 or self.sun_separation_deg <= self.sun_limit
        elif self.sun_limit is not None:
            self.sun_excluded = True
        blocked = self.sun_excluded or self.obstructed(now)
        if self.end is None:
            self._begin_exposure(t, blocked)
        if self.end is not None:
            self.frame_blocked |= blocked
            if t + 1e-10 >= self.end:
                payload, usable = self._capture()
                self.pending.append((t, payload, usable, self.exposure_alignment_deg))
                self.end = None
                if self.exposure:
                    self._begin_exposure(t, blocked)
        while self.pending and self.pending[0][0] + self.delay <= t + 1e-10:
            self.sample_time_s, payload, self.valid, alignment_deg = self.pending.popleft()
            self.applied_alignment_deg = alignment_deg if self.valid else np.zeros(3)
            self.output.write(payload, now, self.moduleID)
            self.last_output_s = t
        if self.sample_time_s >= 0:
            self.sample_age_s = max(0., t - self.sample_time_s)

    def recorder(self, period):
        return self.logger(("sample_time_s", "sample_age_s", "valid", "sun_excluded", "sun_separation_deg",
                            "last_output_s", "period", "reset_count", "applied_alignment_deg"), period)
