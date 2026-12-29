"""Frozen RL-F task planner with RL-E orbit and RL-A…D attitude specialists.

Pure policy logic only. Neither experts nor arbiter have access to a seed,
future states or achieved rewards. The flight plant is the original F plant.
"""

from __future__ import annotations

import hashlib
import json
import math

import numpy as np

if __package__:
    from . import (
        learning_autonomy as task,
        learning_autonomy_guidance as g,
        learning_attitude_core as ac,
    )
else:
    import learning_autonomy as task
    import learning_autonomy_guidance as g
    import learning_attitude_core as ac

VERSION = "rw-mission-v2"
EXPERTS = (*task.ATTITUDE, "E")


def fingerprint(actor):
    raw = json.dumps(actor, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def combine(obs, mission, orbit, prepared=False):
    """Reserve the open (or opening) opportunity, use E for the burn vector.

    A charge request is interruptible except at the power reserve. During
    approach, acquire nadir before yielding an idle slot to the COM engine.
    A burn keeps the previous attitude reference. Native per-second fuel,
    visibility, rate and power constraints still apply downstream.
    """
    if obs[9] < g.RESERVE:
        return 7, "reserve"
    # A held burn cannot initiate a new slew. Reserve one available
    # acquisition slot with four decision intervals of slew lead plus
    # four more intervals of slack when the engine is idle. Re-arm after
    # pointing elsewhere. Hold the reference through coasts and COM pulses.
    lead = float(obs[18]) * 600
    if (
        not prepared
        and mission not in (5, 6)
        and lead <= (4 if orbit else 8) * g.PERIOD
    ):
        return 5, "prepoint"
    if mission in (5, 6):
        j = mission - 5
        if obs[18 + j] * 600 <= g.PERIOD + 1e-4:
            return mission, "window"
        if not orbit or obs[20 + j] < 0.5:
            return mission, "acquire"
        return orbit, "transit"
    if orbit:
        return orbit, "agree" if orbit == mission else "orbit"
    if mission in (0, 7):
        return mission, "idle"
    # A cancelled burn frees the slot. Keep servicing an open pass while
    # there is a complete product left to send. Native geometry, power,
    # slew and data guards admit each second independently.
    if obs[14] and obs[15] > 0:
        return 6, "resume"
    # Else hold the reference of an imminent observation or pass.
    return 0, "coast"


def attitude_observation(mrp_error, omega, wheels, seconds, power, soc, generation):
    """Use the original 15-feature layout with the actual F installation.

    There is no CMG active, stored CMG momentum, dwell, or disconnected
    motor on the F bus. A leg is one 40-second held pointing reference.
    """
    state = ac.features(mrp_error, omega, wheels, 1 - (seconds % g.PERIOD) / g.PERIOD)
    speed = float(np.linalg.norm(state[3:6]))
    return np.asarray(
        [
            4 * (state[9] - 0.65),
            -1.0,
            speed,
            speed * state[11],
            np.max(np.abs(state[6:9])) * 80 / (200 * math.pi),
            0.0,
            state[-1],
            0.0,
            min(2.0, power / 100.0),
            (soc - 0.6) * 4,
            generation / 100.0,
            state[11],
            0.0,
            0.0,
            0.0,
        ],
        np.float32,
    )


def wheel_reference(votes, error, omega):
    """Project expert requests onto the installed three-wheel controller.

    Only scale proportional drive. Retain native angular-rate damping,
    torque and speed protections. Do not transfer
    any healthy wheel's torque, even if D requests a reallocation.
    """
    k, p = ac.FIXED
    phase = task.PHASES[votes["B"][1]]
    norm = float(np.linalg.norm(error))
    closing = -float(error @ omega) / max(norm, 1e-12)
    # A's high-authority mode has no gimbal hardware here. Limit the
    # equivalent commanded body rate to 2 deg/s in this fallback.
    rate_limit = math.radians(2.0) if votes["A"][0] else math.inf
    gain = min(1.0, rate_limit * p / (k * max(norm, 1e-12)))
    if phase == "coast":
        gain = min(gain, max(0.0, closing * p / (k * max(norm, 1e-12))))
    elif phase == "brake":
        gain = 0.0
    elif phase == "fine":
        gain = min(gain, 0.88)
    # C's power head reduces positive drive only. Never reduce braking
    # torque or blank an axis on a bus with no other torque source.
    matched = max(0.0, closing * p / (k * max(norm, 1e-12)))
    share = 1.0 - votes["C"][2] * 0.5
    gain -= max(0.0, gain - matched) * (1.0 - share)
    return gain


class Coordinator:
    def __init__(self, mission, experts):
        self.prepared = False
        self.select = {"F": task.actor(mission, "F")}
        for s in EXPERTS:
            self.select[s] = task.actor(experts[s]["actor"], s)

    def choose(self, obs):
        f = self.select["F"](obs)[0]
        e = self.select["E"](obs[: len(task.ORBIT_OBS)])[0]
        choice, reason = combine(obs, f, e, self.prepared)
        if choice in (5, 6, 7):
            self.prepared = choice == 5
        self.current = dict(mission=f, orbit=e, reason=reason, attitude=[])
        return [choice]

    def steer(self, error, omega, speeds, t, watts, soc, solar):
        x = attitude_observation(error, omega, speeds, t, watts, soc, solar)
        votes = {s: self.select[s](x) for s in task.ATTITUDE}
        # D can only reallocate the missing component of a confirmed outage.
        # The F installation has neither a failed motor nor a spare CMG.
        # Reject false positives rather than cutting a healthy motor.
        transfer = votes["D"][1]
        recovery = "nominal" if not transfer else "no_failed_wheel"
        gain = wheel_reference(votes, error, omega)
        self.current["attitude"].append(
            dict(
                seconds=t,
                observation=x.tolist(),
                votes=votes,
                gain_scale=gain,
                actuator="rw",
                recovery=recovery,
            )
        )
        return gain
