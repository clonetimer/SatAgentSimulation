"""Timed commands reuse the selected model's offline form and physical event."""
from __future__ import annotations

from functools import lru_cache
import math

from jsonschema import Draft202012Validator

from .sampled_component_runtime import SAMPLED_ADAPTERS, _fault_field_schema, sampled_fault_target


@lru_cache(maxsize=None)
def _catalog(capability_id):
    from sat_sim.form_schema import capability_form_schema
    return capability_form_schema(capability_id)["event_catalog"]


def event_support(capability_id):
    catalog = _catalog(capability_id)
    return {
        "preset_degradations_supported": bool(catalog["degradations"]),
        "preset_constraints_supported": bool(catalog["constraints"]),
        **{"temporary_" + group: [t["effect"] for t in catalog[group] if not t.get("persistent")]
           for group in ("faults", "degradations")},
    }


def _finite(value):
    if isinstance(value, list):
        return all(_finite(item) for item in value)
    return isinstance(value, str) or (type(value) in (float, int) and math.isfinite(value))


def compile_event(capability_id, command, start_s, step_s, deadline):
    request = command.parameters
    kind = request["kind"]
    if kind not in ("fault", "degradation"):
        raise ValueError("请选择故障或退化")
    template = next((t for t in _catalog(capability_id)[kind + "s"]
                     if t["effect"] == request["effect"] and not t.get("persistent")), None)
    if template is None:
        raise ValueError("当前模型不支持此临时事件")
    duration = request["duration_s"]
    if type(duration) not in (float, int) or not math.isfinite(duration) or not step_s <= duration <= 86400:
        raise ValueError("持续时间须至少覆盖一个积分步，且不超过 86400 秒")
    end = round(start_s + duration, 9)
    if deadline is not None and end > deadline + 1e-9:
        raise ValueError("事件结束时刻超过限时会话时长")
    default = template["default_event"]
    params = {**default["parameters"], **request.get("parameters", {})}
    fields = template["parameter_fields"]
    properties = {f["name"]: _fault_field_schema(f) for f in fields}
    if params.keys() - properties.keys():
        raise ValueError("所选事件包含不适用的参数")
    for f in fields:
        name = f["name"]
        value = params.get(name)
        if (not _finite(value) or (f["type"] == "integer" and type(value) is not int)
                or not Draft202012Validator(properties[name]).is_valid(value)):
            raise ValueError(f"请检查{f['label']}的取值范围")
    event = {**default, "id": "interactive:" + command.command_id,
             "parameters": params, "start_s": start_s, "end_s": end}
    if "magnitude" in request:
        magnitude = request["magnitude"]
        if not template["magnitude_applicable"]:
            raise ValueError("所选事件无需填写幅值")
        if type(magnitude) not in (int, float) or not 0 <= magnitude <= 1:
            raise ValueError("幅值须为 0 至 1 之间的数值")
        event["magnitude"] = magnitude
    return event


def apply_runtime_event(runtime, command):
    """Dispatch to the running model without restarting or replaying past samples."""
    cap = runtime.capability_id
    config = getattr(runtime, "config", None)
    deadline = None if getattr(runtime, "continuous", False) else (
        config.duration_s if config is not None else runtime.duration)
    step_s = config.step_s if config is not None else runtime.period
    event = compile_event(cap, command, runtime.current_time_s, step_s, deadline)
    kind = command.parameters["kind"]
    if kind == "degradation" or event["effect"] == "propulsion_thruster_valve_stuck_closed":
        return runtime.inject_event(event, kind)
    # Existing fault drivers have their own latch, collision and hardware checks.
    params = {"effect": event["effect"], "duration_s": command.parameters["duration_s"]}
    if "magnitude" in event:
        params["magnitude"] = event["magnitude"]
    if cap in SAMPLED_ADAPTERS:
        operation = sampled_fault_target(cap) + ".temporary.fault.inject"
        params["fault_parameters"] = event["parameters"]
    else:
        operation = ("wheel.fault.inject" if cap == "component.reaction_wheel.v1"
                     else cap.split(".")[1] + ".temporary.fault.inject")
        params.update(event["parameters"])
    return runtime.apply_command(command.model_copy(update={"operation": operation, "parameters": params}))
