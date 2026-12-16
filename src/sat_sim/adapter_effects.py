"""Small adapter-side helpers for consuming audited TaskSpec effects.

The Capability form and canonical TaskSpec are converted to runtime
``modifiers`` before adapter execution.  Adapters that still support historical
flat fields can use these helpers without re-interpreting the original request.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import chain
from typing import Any, Mapping, Sequence


class SampledEvents:
    """A live view of normalized events read by a persistent sample iterator."""

    def __init__(self, preset, injected):
        self.preset = preset
        self.injected = injected

    def __iter__(self):
        return chain(self.preset, self.injected)

    def __len__(self):
        return len(self.preset) + len(self.injected)


def sampled_fault_view(spec, preset, *, parsed=False):
    source = spec.get("_sampled_live_faults")
    return preset if source is None else SampledEvents(preset, source["parsed" if parsed else "raw"])


def sampled_degradation_view(spec, preset, *, parsed=False):
    source = spec.get("_sampled_live_degradations")
    return preset if source is None else SampledEvents(preset, source["parsed" if parsed else "raw"])


@dataclass(frozen=True)
class RuntimeEffect:
    kind: str
    effect_id: str
    target: str
    onset_time_s: float
    duration_s: float
    magnitude: float | None
    scale: float | None
    parameters: dict[str, Any]
    event_id: str | None = None

    @property
    def end_time_s(self) -> float | None:
        return None if self.duration_s < 0.0 else self.onset_time_s + self.duration_s

    def active_at(self, time_s: float) -> bool:
        if float(time_s) < self.onset_time_s:
            return False
        end = self.end_time_s
        return end is None or float(time_s) < end + 1e-12


def _number(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _items_for_kind(spec: Mapping[str, Any], kind: str) -> Sequence[Any]:
    plural = {"fault": "faults", "degradation": "degradations", "constraint": "constraints"}[kind]
    modifiers = spec.get("modifiers") if isinstance(spec.get("modifiers"), Mapping) else {}
    items = modifiers.get(plural)
    if isinstance(items, list) and items:
        return items
    events = spec.get("events") if isinstance(spec.get("events"), Mapping) else {}
    items = events.get(plural)
    if isinstance(items, list) and items:
        return items
    legacy = spec.get(plural)
    return legacy if isinstance(legacy, list) else []


def runtime_effects(spec: Mapping[str, Any], kind: str) -> tuple[RuntimeEffect, ...]:
    """Return runtime effects while preserving registered effect identifiers."""

    if kind not in {"fault", "degradation", "constraint"}:
        raise ValueError(f"unsupported effect kind {kind!r}")
    type_key = {"fault": "fault_type", "degradation": "degradation_type", "constraint": "constraint_type"}[kind]
    out: list[RuntimeEffect] = []
    for raw in _items_for_kind(spec, kind):
        if not isinstance(raw, Mapping):
            continue
        onset = _number(raw.get("onset_time_s", raw.get("start_s", raw.get("start_time_s", 0.0))), 0.0)
        if raw.get("duration_s") is not None:
            duration = _number(raw.get("duration_s"), -1.0)
        elif raw.get("end_s") is not None:
            duration = max(0.0, _number(raw.get("end_s"), onset) - onset)
        else:
            duration = -1.0
        magnitude_raw = raw.get("magnitude", raw.get("severity"))
        scale_raw = raw.get("scale")
        effect_id = str(raw.get(type_key) or raw.get("effect") or raw.get("modifier_type") or raw.get("type") or "").strip()
        out.append(RuntimeEffect(
            kind=kind,
            effect_id=effect_id,
            target=str(raw.get("target") or raw.get("target_path") or raw.get("target_type") or "").strip(),
            onset_time_s=max(0.0, onset),
            duration_s=-1.0 if duration < 0.0 else max(0.0, duration),
            magnitude=None if magnitude_raw is None else _number(magnitude_raw, 0.0),
            scale=None if scale_raw is None else _number(scale_raw, 1.0),
            parameters=dict(raw.get("parameters") or {}) if isinstance(raw.get("parameters"), Mapping) else {},
            event_id=(raw.get("modifier_id") or raw.get("fault_id") or raw.get("degradation_id")
                      or raw.get("constraint_id") or raw.get("event_id") or raw.get("id")),
        ))
    return tuple(out)


def effect_parameter(effect: RuntimeEffect, *names: str, default: float) -> float:
    for name in names:
        if name in effect.parameters:
            return _number(effect.parameters.get(name), default)
    if effect.scale is not None:
        return float(effect.scale)
    if effect.magnitude is not None:
        return float(effect.magnitude)
    return float(default)


def fault_identifier(event):
    """Keep the event's identity through canonical, runtime and legacy inputs."""
    return str(event.get("modifier_id") or event.get("fault_id") or event.get("event_id")
               or event.get("id") or event.get("effect") or event.get("fault_type") or "fault")


def applied_fault_ids(events, time_s, active):
    """Use the adapter's actual instantaneous fault predicate, including its end boundary."""
    return [fault_identifier(e) for e in events if active(e, time_s, include_end=False)]


def applied_degradation_ids(events, time_s, level):
    """Bind physical loss to its measurement time, including delayed sensors."""
    return [
        str(e.get("degradation_id") or e.get("modifier_id") or e.get("event_id")
            or e.get("id") or e.get("effect") or e.get("degradation_type"))
        for e in events if level(e, time_s)
    ]


class DegradationSchedule:
    """Resolve temporary and legacy fixed losses from the nominal configuration.

    Samples include both endpoints. Split integration at the endpoints and use
    the interior of each piece, so the last observation adds no extra time.
    Independent terms combine. Overlapping requests for the same loss use the
    strongest active request, never a repeatedly compounded multiplier.
    """

    def __init__(self, spec, subsystem, component, fields):
        legacy = spec.get("degradations")
        group = legacy.get(subsystem) if isinstance(legacy, Mapping) else None
        self.fixed = dict(group.get(component) or {}) if isinstance(group, Mapping) else {}
        self._fields = fields
        self._preset = tuple((e, fields[e.effect_id](e)) for e in runtime_effects(spec, "degradation")
                             if e.effect_id in fields)
        self._injected = spec.get("_sampled_live_degradations", {}).get("parsed", ())

    @property
    def events(self):
        if not self._injected:
            return self._preset
        return chain(self._preset, ((e, self._fields[e.effect_id](e)) for e in self._injected))

    def values(self, time_s=None):
        """All configured losses for validation, or just those active at time_s."""
        out = self.fixed.copy()
        for event, value in self.events:
            if time_s is None or event.active_at(time_s):
                out[event.effect_id] = max(float(out.get(event.effect_id, 0.0)), value)
        return out

    def ids(self, time_s):
        return [e.event_id or e.effect_id for e, _ in self.events if e.active_at(time_s)]

    def stops(self, start, end, extra=()):
        boundaries = {t for e, _ in self.events for t in (e.onset_time_s, e.end_time_s) if t is not None}
        for t in sorted(boundaries.union(extra)):
            if start + 1e-12 < t < end - 1e-12:
                yield t
        yield end


__all__ = ["DegradationSchedule", "RuntimeEffect", "effect_parameter", "runtime_effects"]
