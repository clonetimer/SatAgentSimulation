"""Rate- and travel-limited pointing for an optional steerable downlink antenna."""
import math

import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.utilities import RigidBodyKinematics

from sat_sim.bsk_engine.solar_tracking import slew_towards_normal


def _angle_deg(a, b):
    return math.degrees(math.atan2(np.linalg.norm(np.cross(a, b)), float(np.dot(a, b))))


class AntennaPointingMount(sysModel.SysModel):
    """Track the selected receiver or return to the installed boresight."""

    def __init__(self, orientation_b, max_rate_deg_s, max_travel_deg):
        super().__init__()
        self.ModelTag = "project_antenna_pointing_mount"
        if not (0.1 <= max_rate_deg_s <= 360.0 and 1.0 <= max_travel_deg <= 90.0):
            raise ValueError("天线转台的最大转速或转角超出允许范围")
        self.mount_boresight = RigidBodyKinematics.MRP2C(orientation_b)[2]
        self.max_rate_deg_s = max_rate_deg_s
        self.max_travel_deg = max_travel_deg
        self.spacecraftInMsg = messaging.SCStatesMsgReader()
        self.groundInMsg = messaging.GroundStateMsgReader()
        self.accessInMsg = messaging.AccessMsgReader()
        self.tracking = False
        self.Reset(0)

    def Reset(self, nanos):  # noqa: N802
        self.previous_ns = nanos
        self.boresight_b = self.mount_boresight.copy()
        self.off_boresight_deg = math.nan
        self.slew_rate_deg_s = self.travel_deg = 0.0

    def UpdateState(self, nanos):  # noqa: N802
        dt = max(0.0, (nanos - self.previous_ns) * 1e-9)
        self.previous_ns = nanos
        target_b = None
        if self.accessInMsg.isWritten() and self.accessInMsg().hasAccess:
            sc = self.spacecraftInMsg()
            offset = np.asarray(self.groundInMsg().r_LN_N) - np.asarray(sc.r_BN_N)
            distance = np.linalg.norm(offset)
            if math.isfinite(distance) and distance > 1e-9:
                target_b = RigidBodyKinematics.MRP2C(sc.sigma_BN) @ (offset / distance)
        demand = self.mount_boresight
        if self.tracking:
            demand = (self.boresight_b if target_b is None else
                      slew_towards_normal(self.mount_boresight, target_b, math.radians(self.max_travel_deg)))
        previous = self.boresight_b
        if dt > 0:
            self.boresight_b = slew_towards_normal(previous, demand, math.radians(self.max_rate_deg_s * dt))
        self.slew_rate_deg_s = _angle_deg(previous, self.boresight_b) / dt if dt > 0 else 0.0
        self.travel_deg = _angle_deg(self.mount_boresight, self.boresight_b)
        self.off_boresight_deg = _angle_deg(self.boresight_b, target_b) if target_b is not None else math.nan

    def recorder(self, period):
        return self.logger(("tracking", "off_boresight_deg", "slew_rate_deg_s", "travel_deg"), period)
