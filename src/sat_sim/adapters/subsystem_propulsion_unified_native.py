"""Basilisk-native focused propulsion subsystem adapter."""
from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Mapping

from sat_sim.adapter_base import SimulationResult
from sat_sim.bsk_engine.installed_thrusters import (
    THRUSTER_EFFECTS, THRUST_LOSS, VALVE_CLOSED, parse_thruster_event, thruster_event_fields,
    validate_thruster_event,
)
from sat_sim.task_validator import ValidationIssue
from subsystems.native_degradation import compile_degradation_specs, degradation_fields_at
from sat_sim.adapter_effects import fault_identifier
from subsystems.event_severity import event_severity

CAPABILITY_ID = "subsystem.propulsion.unified_native.v1"


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _values(spec: Mapping[str, Any]) -> dict[str, Any]:
    params = _mapping(spec.get("parameters"))
    nested = _mapping(params.get("values"))
    return nested or params


def _sim(spec: Mapping[str, Any], key: str, default: float) -> float:
    simulation = _mapping(spec.get("simulation"))
    raw = simulation.get(key, _mapping(simulation.get("solver")).get(key, default))
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _event_rows(spec: Mapping[str, Any], kind: str) -> tuple[dict[str, Any], ...]:
    plural = f"{kind}s"
    rows: list[dict[str, Any]] = []
    for container_key in ("events", "modifiers"):
        container = spec.get(container_key)
        if isinstance(container, Mapping):
            rows.extend(dict(item) for item in (container.get(plural) or ()) if isinstance(item, Mapping))
    if isinstance(spec.get(plural), list):
        rows.extend(dict(item) for item in spec[plural] if isinstance(item, Mapping))
    return tuple(rows)


def _effect_id(event: Mapping[str, Any], kind: str) -> str:
    return str(event.get(f"{kind}_type") or event.get("modifier_type") or event.get("effect") or event.get("type") or "")


def _event_window(event: Mapping[str, Any]) -> tuple[float, float | None]:
    start = float(event.get("start_s", event.get("onset_time_s", 0.0)) or 0.0)
    if event.get("end_s") is not None:
        return start, float(event["end_s"])
    if event.get("duration_s") is not None and float(event["duration_s"]) >= 0.0:
        return start, start + float(event["duration_s"])
    return start, None


def propulsion_config(spec):
    from components.fuel_tank.model import installed_tank_config
    from subsystems.propulsion.schemas import PropulsionBasiliskConfig
    from subsystems.propulsion.builder import installed_thruster_geometry

    from sat_sim.nominal_schedule import schedule_rows
    values = _values(spec)
    tank_capacity = float(values.get("tank_capacity_kg", 2.0))
    pulses = schedule_rows(values, "pulse_schedule", _sim(spec, "duration_s", 3.), _sim(spec, "step_s", .1))
    on_time = float(values.get("burn_on_time_s", 0.5))
    if not (values.get("burn_requested", True) and values.get("ignition_permitted", True)):
        on_time = 0.0
        pulses = ()
    return PropulsionBasiliskConfig(
        duration_s=max(_sim(spec, "duration_s", 3.0), 0.1),
        step_s=max(_sim(spec, "step_s", 0.1), 1.0e-4),
        spacecraft_mass_kg=float(values.get("spacecraft_mass_kg", 10.0)),
        initial_propellant_kg=float(values.get("initial_propellant_kg", 1.0)),
        tank_capacity_kg=tank_capacity,
        unusable_residual_kg=installed_tank_config(values, tank_capacity).unusable_residual_kg,
        pulse_schedule=pulses,
        min_pulse_s=float(values.get("propulsion_min_pulse_s", 0.05)),
        installed_geometry=installed_thruster_geometry(values),
        thruster_count=values.get("propulsion_thruster_count", 2),
        on_time_s=(on_time,) * values.get("propulsion_thruster_count", 2),
        burn_start_s=float(values.get("burn_start_s", 0.0)),
    )


def propulsion_unit_events(spec):
    events = []
    for kind in ("fault", "degradation"):
        for i, event in enumerate(_event_rows(spec, kind)):
            if _effect_id(event, kind) not in THRUSTER_EFFECTS:
                continue
            if not any(event.get(key) for key in ("id", "event_id", "modifier_id", f"{kind}_id")):
                event = {**event, "id": f"{kind}_{i + 1}"}
            unit_event = parse_thruster_event(event, kind)
            validate_thruster_event(unit_event, _values(spec), whole=False)
            events.append(unit_event)
    return tuple(events)


def propulsion_degradation_specs(events, step_s):
    from subsystems.propulsion.degradation import build_degradation_update_specs, default_degradation_scenarios

    events = tuple(e for e in events if _effect_id(e, "degradation") != THRUST_LOSS)
    if not events:
        return ()
    templates = build_degradation_update_specs(
        default_degradation_scenarios()["combined_propulsion_aging"], update_period_s=step_s,
    )
    # Native mass flow follows MaxThrust / (steadyIsp * g0). Writing a
    # mass-flow proxy as an on-time command would start a new burn every tick.
    native = tuple({
        **template,
        "effects": tuple(effect for effect in template["effects"] if effect.parameter != "mass_flow_factor"),
    } for template in templates)
    return compile_degradation_specs(events, native, _event_window)


def propulsion_fault_specs(fault_events, persistent_end_s):
    from subsystems.propulsion.faults import build_fault_event_specs, default_fault_scenarios

    fault_specs: list[dict[str, Any]] = []
    for index, event in enumerate(fault_events):
        if _effect_id(event, "fault") == VALVE_CLOSED:
            continue
        start_s, end_s = _event_window(event)
        for item in build_fault_event_specs(default_fault_scenarios()["feed_system_restriction"]):
            row = dict(item)
            is_start = row.get("phase") == "start"
            stop_s = end_s if end_s is not None else persistent_end_s
            if not is_start and stop_s is None:
                continue
            row["time_s"] = start_s if is_start else stop_s
            if index:
                row["event_name"] = f"{row['event_name']}.{index}"
            row["fault_event_id"] = fault_identifier(event)
            fault_specs.append(row)
    return tuple(fault_specs)


class PropulsionUnifiedNativeAdapter:
    capability_id = CAPABILITY_ID
    fault_effects = ("thrust_or_feed_failure", VALVE_CLOSED)
    degradation_effects = ("performance_degradation", THRUST_LOSS)

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> tuple[ValidationIssue, ...]:
        issues: list[ValidationIssue] = []
        model = _mapping(spec.get("model"))
        if (model.get("capability_id") or spec.get("capability_id")) != self.capability_id:
            issues.append(ValidationIssue("error", "$.model.capability_id", f"must be {self.capability_id!r}", "capability"))
        simulation = _mapping(spec.get("simulation"))
        if str(simulation.get("backend") or "basilisk") != "basilisk":
            issues.append(ValidationIssue("error", "$.simulation.backend", "must be 'basilisk'", "backend"))
        for key, default in (("duration_s", 3.0), ("step_s", 0.1)):
            if _sim(spec, key, default) <= 0.0:
                issues.append(ValidationIssue("error", f"$.simulation.{key}", "must be positive", "range"))
        values = _values(spec)
        from subsystems.propulsion.builder import installed_thruster_geometry
        try:
            installed_thruster_geometry(values)
        except (ValueError, TypeError, OverflowError) as exc:
            issues.append(ValidationIssue("error", "$.parameters.values", f"推力器装机参数无效：{exc}", "geometry"))
        try:
            from sat_sim.nominal_schedule import schedule_rows
            schedule_rows(values, "pulse_schedule", _sim(spec,"duration_s",3.), _sim(spec,"step_s",.1))
        except (ValueError, TypeError) as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.pulse_schedule", str(exc), "schedule"))
        initial = float(values.get("initial_propellant_kg", 1.0))
        capacity = float(values.get("tank_capacity_kg", 2.0))
        if initial < 0.0 or capacity <= 0.0 or initial > capacity:
            issues.append(ValidationIssue("error", "$.parameters", "initial_propellant_kg must be within [0, tank_capacity_kg]", "range"))
        from components.fuel_tank.model import installed_tank_config

        try:
            installed_tank_config(values, capacity)
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.tank_unusable_residual_kg", str(exc), "range"))
        burn_start = float(values.get("burn_start_s", 0.0))
        if not values.get("pulse_schedule") and not 0 <= burn_start <= _sim(spec, "duration_s", 3.0):
            issues.append(ValidationIssue("error", "$.parameters.burn_start_s", "must be within simulation duration", "time"))
        for index, event in enumerate(_event_rows(spec, "fault")):
            if _effect_id(event, "fault") not in self.fault_effects:
                issues.append(ValidationIssue("error", f"$.events.faults[{index}]", f"unsupported propulsion fault effect {_effect_id(event, 'fault')!r}", "event_effect"))
        for index, event in enumerate(_event_rows(spec, "degradation")):
            if _effect_id(event, "degradation") not in self.degradation_effects:
                issues.append(ValidationIssue("error", f"$.events.degradations[{index}]", f"unsupported propulsion degradation effect {_effect_id(event, 'degradation')!r}", "event_effect"))
            try:
                event_severity(event)
            except ValueError as exc:
                issues.append(ValidationIssue("error", f"$.events.degradations[{index}].severity", str(exc), "range"))
        if _event_rows(spec, "constraint"):
            issues.append(ValidationIssue("error", "$.events.constraints", "runtime propulsion constraints are not supported", "event_effect"))
        try:
            propulsion_unit_events(spec)
        except (ValueError, TypeError) as exc:
            issues.append(ValidationIssue("error", "$.events", str(exc), "installed_thruster"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        from subsystems.propulsion.runner import run_propulsion_basilisk_scenario
        from subsystems.runtime_injection import AppliedFaultHistory, runtime_injection_evidence
        config = propulsion_config(spec)
        fault_events = _event_rows(spec, "fault")
        degradation_events = _event_rows(spec, "degradation")
        unit_events = propulsion_unit_events(spec)
        fault_specs = propulsion_fault_specs(fault_events, config.duration_s + config.step_s)
        degradation_specs = propulsion_degradation_specs(degradation_events, config.step_s)
        summary, rows, context = run_propulsion_basilisk_scenario(
            native_config=config,
            thruster_events=unit_events,
            fault_event_specs=tuple(fault_specs),
            degradation_update_specs=degradation_specs,
            return_context=True,
        )
        mode = str(_mapping(spec.get("model")).get("target", {}).get("mode") or _mapping(spec.get("target")).get("mode") or "nominal")
        trace_rows_list: list[dict[str, Any]] = []
        thruster_recorders = [context.recorders[f"thruster_{i}"] for i in range(config.thruster_count)]
        thrust_by_unit = [rec.thrustForce for rec in thruster_recorders]
        ratings_by_unit = [rec.maxThrust for rec in thruster_recorders]
        nominal_ratings = config.installed_geometry.thrust_n
        from components.fuel_tank.model import installed_tank_config, pressure_from_mass
        pressure_config = installed_tank_config(_values(spec), config.tank_capacity_kg)
        history = AppliedFaultHistory(fault_specs, context.base_parameters.get("runtime_injection_records", ()))
        for sample_index, row in enumerate(rows):
            fault_ids = history.ids_at(row.time_s)
            degradation = degradation_fields_at(degradation_specs, row.time_s)
            thrust_factor = row.thrust_factor
            if config.unusable_residual_kg:
                thrust_factor = max(
                    (float(force[sample_index] / rating[sample_index])
                     for force, rating in zip(thrust_by_unit, ratings_by_unit, strict=True)
                     if rating[sample_index] > 0.),
                    default=0.,
                )
            trace_rows_list.append({
                "time_s": row.time_s,
                "mode": mode,
                "propulsion.position_x_m": row.position_x_m,
                "propulsion.velocity_x_m_s": row.velocity_x_m_s,
                "propulsion.position_y_m": row.position_y_m,
                "propulsion.position_z_m": row.position_z_m,
                "propulsion.velocity_y_m_s": row.velocity_y_m_s,
                "propulsion.velocity_z_m_s": row.velocity_z_m_s,
                "propulsion.fuel_mass_kg": row.fuel_mass_kg,
                "propulsion.fuel_tank.usable_mass_kg": max(0., row.fuel_mass_kg - config.unusable_residual_kg),
                "propulsion.fuel_tank.pressure_pa": pressure_from_mass(row.fuel_mass_kg, pressure_config),
                "propulsion.fuel_mass_dot_kg_s": row.fuel_mass_dot_kg_s,
                "propulsion.thrust_force_n": row.thrust_force_n,
                "propulsion.thrust_force_b_x_n": row.thrust_force_b_x_n,
                "propulsion.thrust_factor": thrust_factor,
                **{f"propulsion.thrust_force_n_{i}": float(series[sample_index]) for i, series in enumerate(thrust_by_unit)},
                **{f"propulsion.thruster_available_ratio_{i}": float(series[sample_index]) / nominal_ratings[i]
                   if nominal_ratings[i] else 0.0 for i, series in enumerate(ratings_by_unit)},
                **{f"propulsion.{key}": value for key, value in vars(row).items() if key.startswith("net_")},
                **thruster_event_fields(unit_events, row.time_s, {
                    **degradation, "label.fault_active": bool(fault_ids), "event.active_fault_ids": fault_ids,
                }),
            })
        trace_rows = tuple(trace_rows_list)
        module_tags = [str(getattr(item, "ModelTag", key)) for key, item in context.modules.items() if key not in {"thruster_bundle", "fuel_tank_bundle"}]
        project_modules = [name for name in ("delayed_burn_controller", "thruster_valve_delays", "tank_feed_limit", "tank_feed_restore",
                                             "thruster_effects", "thruster_effects_restore")
                           if name in context.modules]
        command_connections = (["THRArrayOnTimeCmdMsg->thruster_valve_delays",
                                "thruster_valve_delays->thrusterDynamicEffector"]
                               if "thruster_valve_delays" in project_modules
                               else ["THRArrayOnTimeCmdMsg->thrusterDynamicEffector"])
        if "tank_feed_limit" in project_modules:
            command_connections += ["fuelTank.massState->tank_feed_limit", "tank_feed_limit->thrusterDynamicEffector"]
        if "thruster_effects" in project_modules:
            command_connections += ["thruster_effects->thrusterDynamicEffector", "thrusterDynamicEffector->thruster_effects_restore"]
        project_count = len(project_modules)
        runtime_injection = runtime_injection_evidence(
            context,
            fault_events=fault_events,
            degradation_events=degradation_events,
        )
        payload = asdict(summary)
        if (
            fault_events
            and rows
            and runtime_injection.get("actual_basilisk_application_count", 0) > 0
            and runtime_injection.get("failed_direct_application_count", 0) == 0
        ):
            payload["nominal_burn_status"] = payload.get("status")
            payload["status"] = "PASS"
        payload.update({
            "capability_id": self.capability_id,
            "runtime_truth_status": "instantiated_connected_recorded",
            "official_module_count": 3,
            "project_native_module_count": project_count,
            "external_or_proxy_module_count": 0,
            "instantiated_module_count": 3 + project_count,
            "connected_message_count": 3 + len(command_connections),
            "recorder_count": len(context.recorders),
            "runtime_injection": runtime_injection,
        })
        metadata = {
            "runtime_manifest": {
                "process": "propulsionBasiliskProcess",
                "task": context.task_name,
                "instantiated_modules": module_tags,
                "connections": [
                    *command_connections,
                    "thrusterDynamicEffector->spacecraft",
                    "fuelTank->spacecraft",
                    "thrusterDynamicEffector->fuelTank",
                ],
                "recorded_sources": sorted(context.recorders),
                "excluded_runtime_categories": ["external_solver", "curve_only_proxy"],
            },
            "model_source_boundary": {
                "basilisk_official_native": ["spacecraft.Spacecraft", "thrusterDynamicEffector.ThrusterDynamicEffector", "fuelTank.FuelTank"],
                "basilisk_project_native": project_modules,
                "external_or_proxy": [],
            },
            "parameters_applied": asdict(config),
            "runtime_injection": runtime_injection,
        }
        return SimulationResult(summary=payload, trace_rows=trace_rows, labels={"run_labels": [{"capability_id": self.capability_id}]}, metadata=metadata)

    def generate_python(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> str:
        return (
            "from sat_sim.adapters.subsystem_propulsion_unified_native import PropulsionUnifiedNativeAdapter\n"
            f"TASK_SPEC = {json.dumps(spec, ensure_ascii=False, indent=2)}\n"
            "if __name__ == '__main__':\n"
            "    print(PropulsionUnifiedNativeAdapter().run(TASK_SPEC).summary)\n"
        )

    def output_schema(self, capability: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {
            "summary": ["runtime_truth_status", "propellant_used_kg", "final_velocity_x_m_s", "official_module_count", "project_native_module_count"],
            "trace_fields": ["time_s", "propulsion.*"],
            "metadata": ["runtime_manifest", "model_source_boundary", "parameters_applied"],
        }


__all__ = ["CAPABILITY_ID", "PropulsionUnifiedNativeAdapter"]
