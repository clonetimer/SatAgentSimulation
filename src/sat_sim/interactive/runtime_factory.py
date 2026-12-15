"""Fail-closed construction of approved persistent interactive runtimes."""
from __future__ import annotations

from collections.abc import Mapping
import os
from typing import Any

from sat_sim.adapters.subsystem_comm_data_unified_native import (
    CommDataUnifiedNativeAdapter, comm_data_configuration, comm_data_fault_specs, comm_data_degradation_specs,
)
from sat_sim.adapters.subsystem_eps_unified_native import (
    EpsUnifiedNativeAdapter, eps_configuration, eps_fault_specs, eps_degradation_specs,
)
from sat_sim.adapters.subsystem_propulsion_unified_native import (
    PropulsionUnifiedNativeAdapter, propulsion_fault_specs, propulsion_degradation_specs,
)
from sat_sim.bsk_engine.event_manager import parse_bsk_events
from sat_sim.bsk_engine.unified_native import (
    ADCS_UNIFIED_CAPABILITY_ID,
    WHOLE_UNIFIED_CAPABILITY_ID,
    UnifiedRuntimeConfig,
)
from sat_sim.task_models import is_canonical_task_spec, to_runtime_task_spec

from .sampled_component_runtime import SAMPLED_ADAPTERS, SampledComponentRuntime, sampled_fault_templates
from .models import InteractiveSessionSpec
from .subsystem_runtimes import CommDataPersistentRuntime, EpsPersistentRuntime, PropulsionPersistentRuntime
from .unified_runtime import UnifiedPersistentRuntime

EPS_CAPABILITY_ID = "subsystem.eps.unified_native.v1"
COMM_DATA_CAPABILITY_ID = "subsystem.comm_data.unified_native.v1"
APPROVED_CAPABILITY_IDS = frozenset({
    WHOLE_UNIFIED_CAPABILITY_ID,
    ADCS_UNIFIED_CAPABILITY_ID,
    EPS_CAPABILITY_ID,
    COMM_DATA_CAPABILITY_ID,
    "component.reaction_wheel.v1",
    *SAMPLED_ADAPTERS,
    PropulsionPersistentRuntime.capability_id,
})
SAMPLED_PRESET_FAULT_CAPABILITIES = frozenset({*SAMPLED_ADAPTERS, "component.reaction_wheel.v1"})
NATIVE_SUBSYSTEM_FAULTS = {
    EPS_CAPABILITY_ID: (EpsUnifiedNativeAdapter, eps_fault_specs),
    COMM_DATA_CAPABILITY_ID: (CommDataUnifiedNativeAdapter, comm_data_fault_specs),
    PropulsionPersistentRuntime.capability_id: (PropulsionUnifiedNativeAdapter, propulsion_fault_specs),
}
NATIVE_SUBSYSTEM_DEGRADATIONS = {
    EPS_CAPABILITY_ID: eps_degradation_specs,
    COMM_DATA_CAPABILITY_ID: comm_data_degradation_specs,
    PropulsionPersistentRuntime.capability_id: propulsion_degradation_specs,
}
PRESET_FAULT_CAPABILITIES = SAMPLED_PRESET_FAULT_CAPABILITIES | NATIVE_SUBSYSTEM_FAULTS.keys() | {
    WHOLE_UNIFIED_CAPABILITY_ID, ADCS_UNIFIED_CAPABILITY_ID,
}


def runtime_support_reason(capability_id: str, continuous: bool, *, supervised: bool | None = None) -> str | None:
    """Pure deployment policy shared by creation and read-only discovery."""
    if supervised is None:
        supervised = os.environ.get("SAT_SIM_SUPERVISED_NATIVE_RUNTIME") == "1"
    if supervised and (capability_id != WHOLE_UNIFIED_CAPABILITY_ID or not continuous):
        return "SUPERVISED_NATIVE_ONLY_WHOLE_CONTINUOUS"
    if capability_id not in APPROVED_CAPABILITY_IDS:
        return "INTERACTIVE_CAPABILITY_NOT_APPROVED"
    return None


def runtime_capability_catalog() -> dict[str, Any]:
    from .event_commands import event_support

    supervised = os.environ.get("SAT_SIM_SUPERVISED_NATIVE_RUNTIME") == "1"
    return {
        "schema_version": "interactive-runtime-capabilities.v1",
        "mode": "SUPERVISED_NATIVE_CHILD" if supervised else "IN_PROCESS_NATIVE",
        "creation": [{
            "capability_id": capability_id, "continuous": continuous,
            "supported": runtime_support_reason(capability_id, continuous, supervised=supervised) is None,
            "reason_code": runtime_support_reason(capability_id, continuous, supervised=supervised),
            "preset_faults_supported": capability_id in PRESET_FAULT_CAPABILITIES,
            **event_support(capability_id),
            "sampled_temporary_faults": list(sampled_fault_templates(capability_id)) if capability_id in SAMPLED_ADAPTERS else [],
        } for capability_id in sorted(APPROVED_CAPABILITY_IDS) for continuous in (False, True)],
    }


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _simulation_number(task_spec: Mapping[str, Any], key: str, default: float) -> float:
    simulation = _mapping(task_spec.get("simulation"))
    solver = _mapping(simulation.get("solver"))
    raw = solver.get(key, default) if key == "step_s" else simulation.get(key, default)
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid simulation.{key}") from exc


def _values(task_spec: Mapping[str, Any]) -> dict[str, Any]:
    parameters = _mapping(task_spec.get("parameters"))
    nested = _mapping(parameters.get("values"))
    return nested if nested else parameters


def _has_preplanned_events(task_spec: Mapping[str, Any]) -> bool:
    for section_name in ("events", "modifiers"):
        section = _mapping(task_spec.get(section_name))
        if any(section.get(name) for name in ("faults", "degradations", "constraints")):
            return True
    return False


def build_persistent_runtime(
    spec: InteractiveSessionSpec, *, supervised: bool | None = None,
):
    """Build approved runtime; fresh OS process is opt-in, no auto-resume.

    Setting SAT_SIM_SUPERVISED_NATIVE_RUNTIME=1 is a deployment-side explicit
    opt-in, not a client task-spec flag. Child always forces supervised=False.
    """
    if supervised is None:
        supervised = os.environ.get("SAT_SIM_SUPERVISED_NATIVE_RUNTIME") == "1"
    reason = runtime_support_reason(spec.capability_id, spec.continuous, supervised=supervised)
    if reason:
        raise ValueError(reason)
    if supervised:
        from .supervised_native_runtime import SupervisedContinuousNativeRuntime
        return SupervisedContinuousNativeRuntime(spec), None
    task_spec = spec.task_spec
    duration_s = min(
        max(_simulation_number(task_spec, "duration_s", spec.max_sim_time_s), spec.quantum_s),
        spec.max_sim_time_s,
    )
    default_step_s = 0.1 if spec.quantum_s == 0.5 else min(spec.quantum_s, 0.2)
    step_s = _simulation_number(task_spec, "step_s", default_step_s)
    if step_s > spec.quantum_s:
        raise ValueError("simulation step_s must not exceed interactive quantum_s")
    values = _values(task_spec)

    if spec.capability_id in {WHOLE_UNIFIED_CAPABILITY_ID, ADCS_UNIFIED_CAPABILITY_ID}:
        config = UnifiedRuntimeConfig(
            capability_id=spec.capability_id,
            duration_s=duration_s,
            step_s=step_s,
            sample_s=max(_simulation_number(task_spec, "sample_s", spec.quantum_s), step_s),
            adcs_only=spec.capability_id == ADCS_UNIFIED_CAPABILITY_ID,
            values=values,
            events=parse_bsk_events(task_spec),
            required_couplings=tuple(
                str(item) for item in (_mapping(task_spec.get("mission")).get("required_couplings") or ())
            ),
            telemetry_streams=tuple(
                dict(item) for item in (_mapping(task_spec.get("outputs")).get("telemetry_streams") or ())
                if isinstance(item, Mapping)
            ),
            interactive_unbounded=spec.continuous,
        )
        return UnifiedPersistentRuntime(config, continuous=spec.continuous), None if spec.continuous else duration_s

    fault_specs = ()
    degradation_specs = ()
    if _has_preplanned_events(task_spec):
        native_faults = NATIVE_SUBSYSTEM_FAULTS.get(spec.capability_id)
        if not native_faults and spec.capability_id not in SAMPLED_PRESET_FAULT_CAPABILITIES:
            raise ValueError("SUBSYSTEM_PREPLANNED_EVENTS_NOT_SUPPORTED_INTERACTIVELY")
        if not is_canonical_task_spec(task_spec):
            raise ValueError("PREPLANNED_EVENTS_REQUIRE_CANONICAL_TASKSPEC")
        if _mapping(task_spec.get("model")).get("capability_id") != spec.capability_id:
            raise ValueError("PREPLANNED_EVENTS_CAPABILITY_MISMATCH")
        if native_faults:
            events = _mapping(task_spec.get("events"))
            if events.get("constraints") or task_spec.get("modifiers"):
                raise ValueError("当前分系统实时预设支持故障与退化事件")
            adapter, compile_faults = native_faults
            errors = [issue.message for issue in adapter().validate(task_spec) if issue.severity == "error"]
            if errors:
                raise ValueError(", ".join(errors))
            degradation_specs = NATIVE_SUBSYSTEM_DEGRADATIONS[spec.capability_id](
                events.get("degradations", ()), step_s,
            )
            # Per-thruster overlays operate independently of the common valve.
            faults = sorted((event for event in events.get("faults", ())
                             if event["effect"] != "propulsion_thruster_valve_stuck_closed"),
                            key=lambda event: event["start_s"])
            for previous, following in zip(faults, faults[1:]):
                if previous.get("end_s") is None or following["start_s"] <= previous["end_s"]:
                    raise ValueError("同一分系统的预设故障须留出恢复间隔")
            fault_specs = compile_faults(faults, None if spec.continuous else duration_s + step_s)
            if spec.capability_id == PropulsionPersistentRuntime.capability_id:
                # The offline model also declares a tank outlet proxy, which
                # has no writable native target. Use the same applied valve effect.
                fault_specs = tuple(row for row in fault_specs if row["component"] == "thruster")
        else:
            task_spec = to_runtime_task_spec(task_spec)

    end_time = None if spec.continuous else duration_s
    if spec.capability_id == PropulsionPersistentRuntime.capability_id:
        task = {**task_spec, "capability_id": spec.capability_id,
                "simulation": {**_mapping(task_spec.get("simulation")), "duration_s": duration_s, "step_s": step_s}}
        return PropulsionPersistentRuntime(task, spec.continuous, fault_specs, degradation_specs), end_time
    if spec.capability_id in SAMPLED_ADAPTERS:
        period = _simulation_number(task_spec, "sample_s", spec.quantum_s)
        if period < step_s:
            raise ValueError("record period must not be shorter than the integration step")
        return SampledComponentRuntime(spec.capability_id, task_spec, values, duration_s, period, spec.continuous), end_time
    if spec.capability_id == "component.reaction_wheel.v1":
        from .wheel_runtime import WheelPersistentRuntime

        sample_s = _simulation_number(task_spec, "sample_s", spec.quantum_s)
        return WheelPersistentRuntime(task_spec, values, duration_s, sample_s, spec.continuous), end_time

    if spec.capability_id == EPS_CAPABILITY_ID:
        config = eps_configuration(values, duration_s, step_s)
        return EpsPersistentRuntime(config, continuous=spec.continuous, fault_specs=fault_specs,
                                    degradation_specs=degradation_specs), end_time

    config = comm_data_configuration(values, duration_s, step_s)
    return CommDataPersistentRuntime(config, continuous=spec.continuous, fault_specs=fault_specs,
                                     degradation_specs=degradation_specs), end_time


__all__ = [
    "APPROVED_CAPABILITY_IDS",
    "COMM_DATA_CAPABILITY_ID",
    "EPS_CAPABILITY_ID",
    "build_persistent_runtime",
]
