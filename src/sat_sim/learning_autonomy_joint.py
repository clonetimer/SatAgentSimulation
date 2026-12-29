"""RL-F joint residual policy over the six frozen A–F specialists.

The two PPO heads share a trunk and a return. The flight implementation only
needs NumPy. It sees completed telemetry and expert proposals, never a paired
baseline trajectory, a case identifier or an outcome.
"""

from __future__ import annotations

import math
import numpy as np

if __package__:
    from . import learning_autonomy as task
    from . import learning_autonomy_hierarchy as h
else:
    import learning_autonomy as task
    import learning_autonomy_hierarchy as h

VERSION = "joint-pointing-v1"
FEATURES = (
    "charge_margin",
    "illumination",
    "sun_alignment",
    "target_alignment",
    "station_alignment",
    "body_rate",
    "pending",
    "delivered",
    "target_in",
    "station_in",
    "remaining",
    "burn",
    "nadir",
    "optional_charge",
    "new_option",
    "prior_tracking",
    "previous_wheel_load",
)
OPTIONS = (("follow", "track"), ("expert", "expedite", "economy"))
SCHEMA = dict(features=list(FEATURES), actions=[list(o) for o in OPTIONS])
# This guard only limits the learned right to defer an elective Sun slew.
# The independent native reserve, wheel and service protections are unchanged.
HEADROOM = 0.58
COSTS = dict(slew_s=0.006, attitude_wh=6.0, low_margin=0.12, final_deficit=8.0)


def actor(policy):
    task.require(
        policy["version"] == VERSION and policy["schema"] == SCHEMA,
        "Incompatible joint policy",
    )
    return task.dense_actor(policy, len(FEATURES), list(map(len, OPTIONS)))


def drive(scale, votes, error, omega, pace):
    """Shape positive proportional drive only. Keep damping and braking intact."""
    if pace == 1 and votes["B"][1] == 1:
        accelerate = dict(votes, B=[votes["B"][0], 0])
        # Recompute A's rate and C's power limits *before* interpolation.
        ceiling = h.wheel_reference(accelerate, error, omega)
        return scale + 0.75 * max(0.0, ceiling - scale)
    if pace == 2:
        k, p = h.ac.FIXED
        norm = max(1e-12, float(np.linalg.norm(error)))
        matched = -float(error @ omega) / norm
        return min(scale, max(matched, math.radians(1.4)) * p / (k * norm))
    return scale


class JointCoordinator(h.Coordinator):
    """Lock the Sun/nadir decision over a contiguous elective charging slot."""

    def __init__(self, mission, experts, policy=None):
        super().__init__(mission, experts)
        self.predict = actor(policy) if policy is not None else None
        self.tracking = None
        self.wheel_load = 0.0

    def preview(self, obs):
        # Call exactly once per 40 s flight interval, in training and replay.
        base = super().choose(obs)[0]
        self.optional = bool(
            base == 7
            and self.current["reason"] == "idle"
            and obs[9] >= HEADROOM
            and obs[17] < 1.0
        )
        self.base = base
        self.features = np.asarray(
            [
                (obs[9] - 0.75) * 4,
                obs[10],
                obs[22],
                obs[20],
                obs[21],
                obs[23],
                obs[15],
                obs[17],
                obs[18],
                obs[19],
                obs[7],
                1 <= base <= 4,
                base in (5, 6),
                self.optional,
                self.optional and self.tracking is None,
                bool(self.tracking),
                self.wheel_load,
            ],
            dtype=np.float32,
        )
        return self.features

    def project(self, obs, heads):
        option, self.pace = map(int, heads)
        choice = self.base
        new = self.optional and self.tracking is None
        if not self.optional:
            self.tracking = None
        elif new:
            self.tracking = bool(option)
        if self.tracking:
            # Both requests use the existing nadir law. Actual acquisition and
            # downlink remain gated per second by the native payload and radio.
            choice = 5 if obs[15] <= 0 or obs[18] < obs[19] else 6
            self.prepared = choice == 5
        self.current["joint"] = dict(
            base=self.base,
            observation=self.features.tolist(),
            heads=[option, self.pace],
            new_option=new,
            tracking=self.tracking,
        )
        return [choice]

    def choose(self, obs):
        return self.project(obs, self.predict(self.preview(obs)))

    def steer(self, error, omega, speeds, t, watts, soc, solar):
        scale = super().steer(error, omega, speeds, t, watts, soc, solar)
        inner = self.current["attitude"][-1]
        self.wheel_load = inner["observation"][8]
        gain = drive(scale, inner["votes"], error, omega, self.pace)
        inner.update(expert_gain=scale, gain_scale=gain)
        return gain
