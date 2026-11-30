"""Observation timing independent of the telemetry sampling cadence."""
from dataclasses import dataclass
import math


def observation_timing(values, prefix=""):
    warmup = values.get(prefix + "warmup_s", 0.)
    transition = values.get(prefix + "mode_transition_s", 0.)
    limit = values.get(prefix + "observation_limit_s", None)
    durations = (warmup, transition, *((limit,) if limit is not None else ()))
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in durations):
        raise ValueError("载荷准备时间和观测时长须为有限非负数")
    if warmup or transition or limit is not None:
        return warmup, transition, math.inf if limit is None else limit
    return None


@dataclass
class ObservationTiming:
    warmup_s: float
    transition_s: float
    limit_s: float
    mode: object = None
    ready_at_s: float = 0.
    powered_since_s: float | None = None
    observation_s: float = 0.

    def integrate(self, start, end, mode, requested, powered, permitted, *, edge_at=None, prewarm=False,
                  maximum_active_s=math.inf):
        edge_at = start if edge_at is None else edge_at
        if self.mode is not None and mode != self.mode:
            self.ready_at_s = edge_at + self.transition_s
        self.mode = mode
        if not requested:
            self.observation_s = 0.
        if not powered or (not requested and not prewarm):
            self.powered_since_s = None
            return 0., 0 if not requested else 4
        if self.powered_since_s is None:
            self.powered_since_s = edge_at
        if not requested:
            return 0., 1 if end < self.powered_since_s + self.warmup_s else 0
        if self.observation_s >= self.limit_s - 1e-12:
            return 0., 3
        if not permitted:
            return 0., 4
        ready = max(start, self.ready_at_s, self.powered_since_s + self.warmup_s)
        active = max(0., min(end - ready, self.limit_s - self.observation_s, maximum_active_s))
        self.observation_s += active
        return active, 2 if active > 0. else 1
