"""Acquisition and transport helpers for the reference sensor adapters."""
from collections import deque
from itertools import count, tee


def deliveries(times, period, delay, measure, exposure=0.):
    """Capture only through the current instant, then deliver buffered frames.

    A realtime command must not change a measurement already in transit or
    miss the next acquisition due to a prefetched reading.
    """
    clock, acquisitions = tee(round(exposure + i * period, 12) for i in count())
    measurements = measure(acquisitions)
    next_time = next(clock)
    pending = deque()
    delivered = None
    for index, t in enumerate(times):
        while next_time <= t + 1e-12:
            pending.append(next(measurements))
            next_time = next(clock)
        while pending and pending[0]["time_s"] + delay <= t + 1e-12:
            delivered = pending.popleft()
        yield index, t, delivered


def seed(spec):
    sim = spec.get("simulation") or {}
    return int(sim.get("seed", sim.get("random_seed", 0)) or 0)


def fault_id(event):
    return str(event.get("fault_id") or event.get("modifier_id") or event.get("event_id")
               or event.get("id") or event.get("effect") or event.get("fault_type"))
