"""Fixed-step integration with independent telemetry and physical event clocks."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from heapq import merge
import math
from typing import NamedTuple


def output_times(duration_s: float, sample_s: float) -> list[float]:
    """Always include the precise stop time, including a final fractional interval."""
    n = int(math.floor(duration_s / sample_s))
    times = [round(i * sample_s, 12) for i in range(n + 1)]
    if times[-1] < duration_s - 1e-12:
        times.append(duration_s)
    else:
        times[-1] = duration_s
    return times


def integration_step(simulation: Mapping) -> float:
    solver = simulation.get("solver")
    solver = solver if isinstance(solver, Mapping) else {}
    step_s = solver.get("step_s", simulation.get("step_s", 1.0))
    if type(step_s) not in (int, float) or not math.isfinite(step_s) or step_s <= 0:
        raise ValueError("积分步长须为正的有限数值")
    return float(step_s)


class Tick(NamedTuple):
    index: int
    start: float
    time: float
    sample: bool
    commit: bool


def ticks(times: Iterable[float], step_s: float,
          boundaries: Callable[[float, float], Iterable[float]],
          input_changes: Callable[[int], bool] | None = None) -> Iterator[Tick]:
    """Split at solver ticks, input changes and event edges, never at reads alone.

    A read inside a step projects from the last committed state. The following
    step must still integrate from that state. Read live events lazily on each
    request so a command received while paused affects the correct interval.
    """
    start = previous = 0.
    k = 1
    for index, time in enumerate(times):
        stop = math.floor((time + 1e-12) / step_s)
        regular = (round(j * step_s, 12) for j in range(k, stop + 1))
        # A live command can start at the preceding projected sample, before
        # the next solver tick. Include any uncommitted edge at that instant.
        cuts = sorted({round(t, 12) for t in boundaries(previous, time) if start < t <= time + 1e-12})
        commit = index == 0 or bool(input_changes and input_changes(index))
        for edge in merge(regular, cuts):
            if edge <= start:
                continue
            if edge >= time - 1e-12:
                commit = True
                break
            yield Tick(index, start, edge, False, True)
            start = edge
        yield Tick(index, start, time, True, commit)
        if commit:
            start = time
        previous = time
        k = stop + 1
