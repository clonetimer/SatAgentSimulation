"""Fail-closed construction of approved persistent interactive runtimes."""
from __future__ import annotations

from collections.abc import Mapping
import os
from typing import Any

from sat_sim.bsk_engine.event_manager import parse_bsk_events
from sat_sim.bsk_engine.unified_native import (
    ADCS_UNIFIED_CAPABILITY_ID,
    WHOLE_UNIFIED_CAPABILITY_ID,
    UnifiedRuntimeConfig,
)

from .sampled_component_runtime import SAMPLED_ADAPTERS, SampledComponentRuntime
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
    supervised = os.environ.get("SAT_SIM_SUPERVISED_NATIVE_RUNTIME") == "1"
    return {
        "schema_version": "interactive-runtime-capabilities.v1",
        "mode": "SUPERVISED_NATIVE_CHILD" if supervised else "IN_PROCESS_NATIVE",
        "creation": [{
            "capability_id": capability_id, "continuous": continuous,
            "supported": runtime_support_reason(capability_id, continuous, supervised=supervised) is None,
            "reason_code": runtime_support_reason(capability_id, continuous, supervised=supervised),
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

    if _has_preplanned_events(task_spec):
        raise ValueError("SUBSYSTEM_PREPLANNED_EVENTS_NOT_SUPPORTED_INTERACTIVELY")

    end_time = None if spec.continuous else duration_s
    if spec.capability_id == PropulsionPersistentRuntime.capability_id:
        task = {**task_spec, "capability_id": spec.capability_id,
                "simulation": {**_mapping(task_spec.get("simulation")), "duration_s": duration_s, "step_s": step_s}}
        return PropulsionPersistentRuntime(task, spec.continuous), end_time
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
        from subsystems.eps.schemas import EPSBasiliskConfig

        config = EPSBasiliskConfig(
            duration_s=duration_s,
            step_s=step_s,
            battery_capacity_wh=float(values.get("battery_capacity_wh", 160.0)),
            initial_soc=float(values.get("initial_soc", 0.62)),
            solar_power_w=float(values.get("solar_power_w", 95.0)),
            solar_efficiency=float(values.get("solar_efficiency", 0.25)),
            use_simple_solar_panel=bool(values.get("use_simple_solar_panel", True)),
            bus_power_w=float(values.get("bus_power_w", 18.0)),
            payload_power_w=float(values.get("payload_power_w", 38.0)),
            adcs_power_w=float(values.get("adcs_power_w", 20.0)),
            comm_power_w=float(values.get("comm_power_w", 12.0)),
            adcs_min_soc=float(values.get("adcs_min_soc", 0.2)),
            heater_min_soc=float(values.get("heater_min_soc", 0.3)),
            recovery_soc=float(values.get("recovery_soc", 0.65)),
            comm_min_soc=float(values.get("comm_min_soc", 0.5)),
            payload_min_soc=float(values.get("payload_min_soc", 0.55)),
            heater_power_w=float(values.get("heater_power_w", 0.0)),
        )
        return EpsPersistentRuntime(config, continuous=spec.continuous), end_time

    from sat_sim.adapters.subsystem_comm_data_unified_native import comm_data_configuration

    config = comm_data_configuration(values, duration_s, step_s)
    return CommDataPersistentRuntime(config, continuous=spec.continuous), end_time


__all__ = [
    "APPROVED_CAPABILITY_IDS",
    "COMM_DATA_CAPABILITY_ID",
    "EPS_CAPABILITY_ID",
    "build_persistent_runtime",
]
