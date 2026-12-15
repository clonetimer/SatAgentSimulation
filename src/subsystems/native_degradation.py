"""TaskSpec windows shared by offline and persistent native subsystem runs."""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Mapping, Sequence

from .event_severity import event_severity


def compile_degradation_specs(
    events: Sequence[Mapping[str, Any]],
    templates: Sequence[Mapping[str, Any]],
    event_window: Callable[[Mapping[str, Any]], tuple[float, float | None]],
) -> tuple[dict[str, Any], ...]:
    specs = []
    for index, event in enumerate(events):
        start_s, end_s = event_window(event)
        severity = event_severity(event)
        event_id = str(event.get("id") or event.get("modifier_id") or event.get("degradation_id")
                       or f"degradation_{index + 1}")
        for template in templates:
            mechanism = template["degradation"]
            name = template["event_name"]
            specs.append({
                **template,
                "event_name": f"{name}.{index}" if index else name,
                "degradation_event_id": event_id,
                "start_s": start_s,
                "end_s": end_s,
                "degradation": replace(mechanism, start_s=start_s, severity=mechanism.severity * severity),
            })
    return tuple(specs)


def degradation_fields_at(specs: Sequence[Mapping[str, Any]], time_s: float) -> dict[str, Any]:
    """Summarize each scenario once, including both boundary samples."""
    now_ns = round(time_s * 1e9)
    active = list(dict.fromkeys(
        spec["degradation_event_id"] for spec in specs
        if round(spec["start_s"] * 1e9) <= now_ns
        and (spec["end_s"] is None or now_ns <= round(spec["end_s"] * 1e9))
    ))
    return {"label.degradation_active": bool(active), "event.active_degradation_ids": active}
