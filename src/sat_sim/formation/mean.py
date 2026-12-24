"""V4 paired orbit experiment. Both controllers use identical J2 dynamics."""

import numpy as np
from Basilisk.architecture import messaging, astroConstants as ac
from Basilisk.fswAlgorithms import meanOEFeedback
from Basilisk.utilities import orbitalMotion as om

MU = ac.MU_EARTH * 1e9
REQ = ac.REQ_EARTH * 1e3
TARGET = [0.0, 0.0, 0.0, 0.0, 0.0, np.deg2rad(-0.1)]


def elements(state):
    osc = om.rv2elem(MU, np.array(state["r_n_m"]), np.array(state["v_n_m_s"]))
    mean = om.ClassicElements()
    om.clMeanOscMap(REQ, ac.J2_EARTH, osc, mean, -1)
    eq = om.EquinoctialElements()
    om.clElem2eqElem(mean, eq)
    return np.array([mean.a, eq.P1, eq.P2, eq.Q1, eq.Q2, eq.l])


class Feedback:
    def __init__(self, official):
        self.request = [0.0] * 3
        self.official = official
        self.stamp = None
        if official:
            m = self.module = meanOEFeedback.meanOEFeedback()
            m.ModelTag = "meanOEFeedback"
            m.mu, m.req, m.J2 = MU, REQ, ac.J2_EARTH
            m.K = (np.eye(6) * 1e7).flatten().tolist()
            m.oeType = 1
            m.targetDiffOeMean = TARGET
            self.inputs = [messaging.NavTransMsg() for _ in range(2)]
            m.chiefTransInMsg.subscribeTo(self.inputs[0])
            m.deputyTransInMsg.subscribeTo(self.inputs[1])
            m.SelfInit()
            m.Reset(0)

    def error(self, states, stamp):
        if self.stamp != stamp:
            c, d = map(elements, (states["chief"], states["deputy"]))
            diff = d - c - TARGET
            diff[5] = np.degrees(np.arctan2(np.sin(diff[5]), np.cos(diff[5])))
            self.values = diff.tolist()
            self.stamp = stamp
        return self.values

    def force(self, frame):
        t = frame["time_ns"]
        for channel, role in zip(self.inputs, ("chief", "deputy")):
            msg = messaging.NavTransMsgPayload()
            msg.r_BN_N = frame[role]["r_n_m"]
            msg.v_BN_N = frame[role]["v_n_m_s"]
            channel.write(msg, t)
        self.module.UpdateState(t)
        return np.array(self.module.forceOutMsg.read().forceRequestInertial)
