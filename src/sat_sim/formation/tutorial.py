"""Headless BskSim 2.11.0 tutorials. Both controllers share the tutorial plant."""

import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.utilities import orbitalMotion as om, RigidBodyKinematics as rbk
from .bsk211 import BSK_FormationDynamics as dyn, BSK_FormationFsw as fsw
from .bsk211.BSK_masters import BSKSim
from .dynamics import ROLES, relative, limited, attitude_command, Hold, braking_slew


class TorqueLimit(sysModel.SysModel):
    def __init__(self, command):
        super().__init__()
        self.command = command.read
        self.out = messaging.CmdTorqueBodyMsg()
        self.limit = Hold().torque_nm

    def UpdateState(self, t):
        self.publish(np.array(self.command().torqueRequestBody), t)

    def publish(self, cmd, t):
        self.raw = cmd.tolist()
        payload = messaging.CmdTorqueBodyMsgPayload()
        payload.torqueRequestBody = limited(cmd, self.limit).tolist()
        self.out.write(payload, t, self.moduleID)


class RateLoop(TorqueLimit):
    """Adapt V4's rate-limited steering to a moving BskSim reference."""

    def __init__(self, guide, nav):
        sysModel.SysModel.__init__(self)
        self.guide = guide.read
        self.nav = nav.addSubscriber()
        self.out = messaging.CmdTorqueBodyMsg()
        self.limit = Hold().torque_nm

    def UpdateState(self, t):
        g = self.guide()
        rate = np.asarray(self.nav().omega_BN_B)
        ref = rate - np.asarray(g.omega_BR_B)
        sigma = np.array(g.sigma_BR)
        rot = rbk.MRP2PRV(sigma) if np.linalg.norm(sigma) > 1e-14 else np.zeros(3)
        target = limited(ref - 0.14 * rot, 0.075)
        cmd = attitude_command(np.array([900.0, 800.0, 600.0]), 0.14, target, rate)
        self.publish(cmd, t)


class BrakeLoop(RateLoop):
    """Rate profile constrained by braking distance and angular momentum."""

    def __init__(self, guide, nav, wheels):
        super().__init__(guide, nav)
        self.wheels = wheels
        self.axes = np.array([np.ravel(w.gsHat_B) * w.Js for w in wheels]).T
        self.inertia = np.array([900.0, 800.0, 600.0])

    def UpdateState(self, t):
        g = self.guide()
        rate = np.asarray(self.nav().omega_BN_B)
        ref = np.array(g.omega_RN_B)
        sigma = np.array(g.sigma_BR)
        rot = rbk.MRP2PRV(sigma) if np.linalg.norm(sigma) > 1e-14 else np.zeros(3)
        total = self.inertia * rate + self.axes @ [w.Omega for w in self.wheels]
        slew = braking_slew(rot, total, self.inertia, self.limit)
        cmd = (
            self.inertia * 0.09 * (ref + slew - rate)
            + np.cross(rate, total)
            + self.inertia * (np.array(g.domega_RN_B) - np.cross(rate, ref))
        )
        self.publish(cmd, t)


class TutorialEnv:
    def __init__(self, config):
        self.config = config
        self.point = config.scenario == "pointing"
        self.loops = []
        self.nodes = []

    def reset(self):
        self.sim = s = BSKSim()
        s.SetProgressBar(False)
        s.set_DynModel(dyn)
        s.set_FswModel(fsw)
        d = s.DynModels
        f = s.FSWModels
        earth = d.gravFactory.gravBodies["earth"]
        self.mu, self.radius = earth.mu, earth.radEquator
        s.modeRequest = "spacecraftPointing" if self.point else "inertial3D"
        for i, role in enumerate(ROLES):
            suffix = "2" if i else ""
            sc = getattr(d, "scObject" + suffix)
            oe = om.ClassicElements()
            oe.a, oe.e, anomaly = (
                (8e6, 0.1, -10 * i)
                if self.point
                else ((12e6, 0.1, 85.3) if i else (10e6, 0.01, 85.3))
            )
            oe.i, oe.Omega, oe.omega, oe.f = np.deg2rad([33.3, 48.2, 347.8, anomaly])
            sc.hub.r_CN_NInit, sc.hub.v_CN_NInit = om.elem2rv(self.mu, oe)
            sc.hub.sigma_BNInit = [-0.3, 0, 0.5] if i else [0.1, 0.2, -0.3]
            sc.hub.omega_BN_BInit = [0.003, -0.02, 0.01] if i else [0.001, -0.01, 0.03]
            guide = getattr(f, "trackingError" + suffix).attGuidOutMsg
            wheels = list(getattr(d, "rwFactory" + suffix).rwList.values())
            command = None
            if not self.point or i:
                ctrl = (
                    f.mrpFeedbackControl
                    if self.point
                    else getattr(f, "mrpFeedbackRWs" + suffix)
                )
                command = ctrl.cmdTorqueOutMsg
                v4 = self.config.controller != "official"
                if v4 or self.config.matched:
                    nav = getattr(d, "simpleNavObject" + suffix).attOutMsg
                    if self.config.controller == "braking":
                        loop = BrakeLoop(guide, nav, wheels)
                    elif v4:
                        loop = RateLoop(guide, nav)
                    else:
                        loop = TorqueLimit(command)
                    self.loops.append(loop)
                    loop.ModelTag = "v4" + role
                    s.AddModelToTask(
                        "mrpFeedbackTask"
                        if self.point
                        else "mrpFeedbackRWsTask" + suffix,
                        loop,
                        11 if v4 else 9,
                    )
                    command = loop.out
                    port = (
                        d.extForceTorqueObject2.cmdTorqueInMsg
                        if self.point
                        else getattr(f, "rwMotorTorque" + suffix).vehControlInMsg
                    )
                    port.subscribeTo(command)
            self.nodes.append(
                (
                    sc.scStateOutMsg.addSubscriber(),
                    guide.read,
                    command.read if command else None,
                    wheels,
                )
            )
        self.index = 0
        s.InitializeSimulation()
        return self._frame()

    def step(self):
        self.index += 1
        return self._frame()

    def _frame(self):
        t = self.index * 100000000
        s = self.sim
        s.ConfigureStopTime(t)
        s.ExecuteSimulation()
        states = {}
        for role, (reader, guide, cmd, wheels) in zip(ROLES, self.nodes):
            if not reader.isWritten() or reader.timeWritten() != t:
                raise RuntimeError("教程遥测时间不一致")
            sc = reader()
            torque = list(cmd().torqueRequestBody) if cmd else [0.0] * 3
            applied = (
                list(s.DynModels.extForceTorqueObject2.torqueExternalPntB_B)
                if self.point and cmd
                else -sum(np.ravel(w.gsHat_B) * w.u_current for w in wheels)
            )
            sigma = list(sc.sigma_BN)
            error = (
                np.degrees(4 * np.arctan(np.linalg.norm(guide().sigma_BR)))
                if cmd
                else None
            )
            states[role] = dict(
                time_ns=t,
                r_n_m=list(sc.r_BN_N),
                v_n_m_s=list(sc.v_BN_N),
                sigma_bn=sigma,
                omega_bn_b_rad_s=list(sc.omega_BN_B),
                force_n=[0.0] * 3,
                tracking_deg=error,
                raw_command_nm=self.loops[-1 if role == "deputy" else 0].raw
                if self.loops and cmd
                else torque,
                command_nm=torque,
                applied_nm=np.ravel(applied).tolist(),
            )
        rel = relative(**states)
        for role, state in states.items():
            if self.point and role == "deputy":
                axis = rbk.MRP2C(np.array(state["sigma_bn"])).T @ np.array(
                    [1.0, 2.0, 3.0]
                )
                state["pointing_deg"] = np.degrees(
                    np.arccos(
                        np.clip(
                            -axis @ rel["dr_n_m"] / (np.sqrt(14) * rel["range_m"]),
                            -1,
                            1,
                        )
                    )
                )
            else:
                state["pointing_deg"] = state["tracking_deg"]
            if state["pointing_deg"] is not None:
                rate = np.array(state["omega_bn_b_rad_s"])
                if self.point:
                    # Only the two axes normal to the sight line constrain pointing.
                    ray = -np.asarray(rel["dr_n_m"]) / rel["range_m"]
                    los = np.cross(ray, -np.asarray(rel["dv_n_m_s"])) / rel["range_m"]
                    rate_n = rbk.MRP2C(np.array(state["sigma_bn"])).T @ rate
                    rate = np.cross(rate_n - los, ray)
                state["rate_error_deg_s"] = float(np.degrees(np.linalg.norm(rate)))
        return dict(seq=self.index, time_ns=t, relative=rel, **states)

    def close(self):
        self.nodes.clear()
        self.loops.clear()
        self.sim = None
