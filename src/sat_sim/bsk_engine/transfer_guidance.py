"""Authorize paired propulsion at a fixed orbital epoch after measured settling."""

import math
import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.utilities import RigidBodyKinematics as rbk


class TransferGuidance(sysModel.SysModel):
    """Command an inertial attitude, then check the last completed state before each pulse."""

    def __init__(self, spacecraft, reference, controller, step):
        super().__init__()
        self.ModelTag = "project_transfer_guidance"
        self.state = messaging.SCStatesMsgReader()
        self.state.subscribeTo(spacecraft.scStateOutMsg)
        self.reference = reference
        self.controller = controller
        self.step = step
        self.status = messaging.DeviceStatusMsg()
        self.plan = None
        self.phase = 0
        self.request = None

    @property
    def controlling(self):
        return self.phase in (1, 2, 3, 4, 9)

    def command(self, params, now, build):
        action = params["action"]
        if action == "cancel":
            if not self.controlling and self.phase != 8:
                raise ValueError("没有待取消的变轨")
            if self.controlling:
                self.controller.cancel_burn()
                self.reference.sigma_R0N=list(self.state().sigma_BN)
            self.phase = 7
            self.request = None
        elif action == "pause":
            if self.phase not in (1, 3):
                raise ValueError("只能暂停点火前的调姿阶段，点火中请使用取消变轨")
            self.phase = 9
            self.settled = 0
            # Hold the measured attitude instead of slewing toward the next burn.
            self.reference.sigma_R0N=list(self.state().sigma_BN)
        elif action == "resume":
            if self.phase != 9:
                raise ValueError("当前变轨未暂停")
            if (
                now + self.plan["settle_s"] + self.step
                > self.plan["burns"][self.index]["time_s"]
            ):
                raise ValueError("剩余时间不足以重新确认姿态，请取消变轨")
            self.phase = 1 if self.index == 0 else 3
        elif action == "plan":
            if self.controlling:
                raise ValueError("请先取消当前变轨")
            plan = build(params)
            self.request = dict(params)
            self.plan = plan
            self.phase = 8
        elif action == "execute":
            if self.phase != 8 or not self.request:
                raise ValueError("请先规划变轨")
            # The orbit keeps advancing between preview and execution.
            self.arm(build(self.request))
        else:
            raise ValueError("未知变轨操作")

    def arm(self, plan):
        self.plan = plan
        self.samples = []
        self.index = 0
        self.settled = 0
        self.phase = 1
        self.controller.burn_start_s = math.inf
        self.controller.schedule = ()
        self.controller._issued = True
        self.controller._manual_override = False

    def UpdateState(self, nanos):
        now = nanos * 1e-9
        if self.phase == 9:
            if now >= self.plan["burns"][self.index]["time_s"] - 1e-9:
                self.phase = 6
        elif self.controlling:
            if (self.plan.get("midcourse") and self.phase == 3
                    and "navigation" not in self.plan and "navigation_warning" not in self.plan):
                self.observe_orbit()
            self.advance(now)
        msg = messaging.DeviceStatusMsgPayload()
        msg.deviceStatus = self.phase
        self.status.write(msg, nanos, self.moduleID)

    def observe_orbit(self):
        from sat_sim.orbit.navigation import retarget
        t = self.state.timeWritten()*1e-9
        expected = self.plan["estimate_s"]-20+5*len(self.samples)
        if t > expected + 1e-7:
            self.plan["navigation_warning"] = "错过定轨采样窗口"
            self.plan["navigation_warning_s"] = t
            return
        if abs(t-expected)>1e-7:
            return
        self.samples.append((t,list(self.state().r_BN_N)))
        if len(self.samples)==5:
            try:
                retarget(self.plan,self.samples,float(self.tank_message.read().fuelMass))
                self.settled=0
            except (ValueError, RuntimeError, ArithmeticError) as exc:
                self.plan["navigation_warning"] = str(exc)
                self.plan["navigation_warning_s"] = t

    def advance(self, now):
        c = self.controller
        burn = self.plan["burns"][self.index]

        def aligned(target):
            if not self.state.isWritten():
                return False
            state = self.state()
            delta = rbk.subMRP(np.asarray(state.sigma_BN), np.asarray(target))
            angle = math.degrees(4 * math.atan(math.hypot(*delta)))
            rate = math.degrees(math.hypot(*state.omega_BN_B))
            return (
                angle <= self.plan["tolerance_deg"] and rate <= self.plan["rate_deg_s"]
            )

        if self.phase in (2, 4):
            if (
                not c._issued
                or c._issued_at_s is None
                or abs(c._issued_at_s - burn["time_s"]) > 1e-7
            ):
                self.phase = 6
                c.cancel_burn()
                return
            if now < burn["end_s"] - 1e-9:
                if not aligned(burn["reference_mrp"]):
                    self.phase = 10
                    c.cancel_burn()
                elif (
                    not all(c.thruster_authorized)
                    or not c.feed_open
                    or c.mission_inhibit
                    or c.safeModeInMsg().deviceStatus
                    or not c.permissionStatusOutMsg.read().deviceStatus
                ):
                    self.phase = 6
                    c.cancel_burn()
                return
            if self.index == len(self.plan["burns"])-1:
                self.phase = 5
                return
            self.index += 1
            self.phase = 3
            self.settled = 0
            burn = self.plan["burns"][self.index]
        ref = burn["reference_mrp"]
        self.reference.sigma_R0N = ref
        self.settled = self.settled + 1 if aligned(ref) else 0
        if now + 1e-9 < burn["time_s"]:
            return
        if (
            now - burn["time_s"] > 1e-7
            or self.settled * self.step < self.plan["settle_s"]
            or not all(c.thruster_authorized)
            or not c.feed_open
            or c.mission_inhibit
        ):
            self.phase = 6
            return
        c.burn_start_s = now
        c.on_time_s = (burn["duration_s"],) * len(c.on_time_s)
        c._issued = False
        c._issued_at_s = None
        self.phase = 2 if self.index==0 else 4
