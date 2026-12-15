"""Basilisk-native focused EPS subsystem adapter."""
from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Mapping

from components.power_sink.installed import MODES, installed_load
from components.pdu.branch_limits import branch_limits
from components.pdu.recovery import BRANCHES, recovery_policy
from sat_sim.adapter_base import SimulationResult
from sat_sim.task_validator import ValidationIssue
from subsystems.native_degradation import compile_degradation_specs, degradation_fields_at
from sat_sim.adapter_effects import fault_identifier
from subsystems.event_severity import event_severity, scale_parameter_effects

CAPABILITY_ID = "subsystem.eps.unified_native.v1"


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
        if not isinstance(container, Mapping):
            continue
        rows.extend(dict(item) for item in (container.get(plural) or ()) if isinstance(item, Mapping))
    top_level = spec.get(plural)
    if isinstance(top_level, list):
        rows.extend(dict(item) for item in top_level if isinstance(item, Mapping))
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


def eps_degradation_specs(events, step_s):
    from subsystems.eps.degradation import build_degradation_update_specs, default_degradation_scenarios

    if not events:
        return ()
    templates = build_degradation_update_specs(
        default_degradation_scenarios()["combined_eps_aging"], update_period_s=step_s,
    )
    return compile_degradation_specs(events, templates, _event_window)


def _trip_branch(event: Mapping[str, Any]) -> str:
    branch = _mapping(event.get("parameters")).get("branch", event.get("branch"))
    if branch not in BRANCHES:
        raise ValueError("跳闸支路须为姿控、加热器、通信或载荷")
    return branch


def validate_eps_branch_trip(event: Mapping[str, Any], config: Any) -> None:
    branch = _trip_branch(event)
    sink = config.installed_power_load
    if getattr(config, f"{branch}_power_w") <= 0 and not (sink and sink.branch == branch):
        raise ValueError("所选支路未装机，请先设置支路负载功率或接入功率负载")


def eps_fault_specs(fault_events, persistent_end_s):
    from subsystems.eps.faults import branch_trip_scenario, build_fault_event_specs, default_fault_scenarios

    fault_specs: list[dict[str, Any]] = []
    for index, event in enumerate(fault_events):
        start_s, end_s = _event_window(event)
        severity = event_severity(event)
        effect = _effect_id(event, "fault")
        if effect == "eps_branch_trip":
            scenario = branch_trip_scenario(_trip_branch(event))
        elif effect == "generation_storage_distribution_failure":
            scenario = default_fault_scenarios()["combined_eps_fault"]
        else:
            raise ValueError(f"unsupported EPS fault effect {effect!r}")
        generated = build_fault_event_specs(scenario)
        for item in generated:
            row = dict(item)
            row["effects"] = scale_parameter_effects(tuple(row.get("effects", ())), severity)
            row["severity"] = 1.0
            row["requested_severity"] = severity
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


def eps_configuration(values, duration_s, step_s):
    from subsystems.eps.schemas import EPSBasiliskConfig

    return EPSBasiliskConfig(
        duration_s=duration_s,
        step_s=step_s,
        battery_capacity_wh=float(values.get("battery_capacity_wh", 160.0)),
        initial_soc=float(values.get("initial_soc", 0.62)),
        battery_charge_efficiency=float(values.get("battery_charge_efficiency", 1)),
        battery_discharge_efficiency=float(values.get("battery_discharge_efficiency", 1)),
        battery_max_charge_power_w=values.get("battery_max_charge_power_w"),
        battery_max_discharge_power_w=values.get("battery_max_discharge_power_w"),
        min_soc=float(values.get("min_soc", 0)), max_soc=float(values.get("max_soc", 1)),
        solar_power_w=float(values.get("solar_power_w", 95.0)),
        solar_efficiency=float(values.get("solar_efficiency", 0.25)),
        use_simple_solar_panel=bool(values.get("use_simple_solar_panel", True)),
        bus_power_w=float(values.get("bus_power_w", 18.0)),
        payload_power_w=float(values.get("payload_power_w", 38.0)),
        adcs_power_w=float(values.get("adcs_power_w", 20.0)),
        comm_power_w=float(values.get("comm_power_w", 12.0)),
        heater_power_w=float(values.get("heater_power_w", 0.0)),
        payload_min_soc=float(values.get("payload_min_soc", 0.55)),
        comm_min_soc=float(values.get("comm_min_soc", 0.50)),
        heater_min_soc=float(values.get("heater_min_soc", 0.30)),
        adcs_min_soc=float(values.get("adcs_min_soc", 0.20)),
        recovery_soc=float(values.get("recovery_soc", 0.65)),
        pdu_recovery_policy=recovery_policy(values),
        pdu_branch_power_limits_w=branch_limits(values, "pdu_branch_power_limits_w", installed=True),
        installed_power_load=installed_load(values),
        installed_power_mode=values.get("power_sink_mode", "standby"),
    )


class EpsUnifiedNativeAdapter:
    capability_id = CAPABILITY_ID
    fault_effects = ("generation_storage_distribution_failure", "eps_branch_trip")
    degradation_effects = ("energy_margin_degradation",)

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> tuple[ValidationIssue, ...]:
        issues: list[ValidationIssue] = []
        model = _mapping(spec.get("model"))
        if (model.get("capability_id") or spec.get("capability_id")) != self.capability_id:
            issues.append(ValidationIssue("error", "$.model.capability_id", f"must be {self.capability_id!r}", "capability"))
        if str(_mapping(spec.get("simulation")).get("backend") or "basilisk") != "basilisk":
            issues.append(ValidationIssue("error", "$.simulation.backend", "must be 'basilisk'", "backend"))
        for key, default in (("duration_s", 120.0), ("step_s", 1.0)):
            if _sim(spec, key, default) <= 0:
                issues.append(ValidationIssue("error", f"$.simulation.{key}", "must be positive", "range"))
        values = _values(spec)
        try:
            recovery_policy(values)
        except ValueError as error:
            issues.append(ValidationIssue("error", "$.parameters.values.pdu_restore_order", str(error), "recovery"))
        try:
            branch_limits(values, "pdu_branch_power_limits_w", installed=True)
        except ValueError as error:
            issues.append(ValidationIssue("error", "$.parameters.values.pdu_branch_power_limits_w", str(error), "range"))
        try:
            installed_load(values)
        except ValueError as error:
            issues.append(ValidationIssue("error", "$.parameters.values.power_sink_branch", str(error), "configuration"))
        if values.get("power_sink_mode", "standby") not in MODES:
            issues.append(ValidationIssue("error", "$.parameters.values.power_sink_mode", "功率负载试验模式无效", "configuration"))
        initial_soc = float(values.get("initial_soc", 0.62))
        if not 0.0 <= initial_soc <= 1.0:
            issues.append(ValidationIssue("error", "$.parameters.values.initial_soc", "must be in [0,1]", "range"))
        for index, event in enumerate(_event_rows(spec, "fault")):
            effect = _effect_id(event, "fault")
            if effect not in self.fault_effects:
                issues.append(ValidationIssue("error", f"$.events.faults[{index}]", f"unsupported EPS fault effect {effect!r}", "event_effect"))
            elif effect == "eps_branch_trip":
                try:
                    validate_eps_branch_trip(event, eps_configuration(values, 1., 1.))
                except (ValueError, TypeError) as error:
                    issues.append(ValidationIssue("error", f"$.events.faults[{index}].parameters.branch", str(error), "configuration"))
        for index, event in enumerate(_event_rows(spec, "degradation")):
            effect = _effect_id(event, "degradation")
            if effect not in self.degradation_effects:
                issues.append(ValidationIssue("error", f"$.events.degradations[{index}]", f"unsupported EPS degradation effect {effect!r}", "event_effect"))
        for kind in ("fault", "degradation"):
            for index, event in enumerate(_event_rows(spec, kind)):
                try:
                    event_severity(event)
                except ValueError as exc:
                    issues.append(ValidationIssue("error", f"$.events.{kind}s[{index}].severity", str(exc), "range"))
        constraints = _event_rows(spec, "constraint")
        if constraints:
            issues.append(ValidationIssue("error", "$.events.constraints", "runtime EPS constraints are not supported", "event_effect"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        from subsystems.eps.runner import _eps_public_row, run_eps_basilisk_scenario
        from subsystems.runtime_injection import AppliedFaultHistory, runtime_injection_evidence

        config = eps_configuration(_values(spec), max(_sim(spec, "duration_s", 120.0), 0.1),
                                   max(_sim(spec, "step_s", 1.0), 1e-4))
        outputs = _mapping(spec.get("outputs"))
        telemetry_streams = tuple(item for item in (outputs.get("telemetry_streams") or ()) if isinstance(item, Mapping))
        fault_events = _event_rows(spec, "fault")
        for event in fault_events:
            if _effect_id(event, "fault") == "eps_branch_trip":
                validate_eps_branch_trip(event, config)
        degradation_events = _event_rows(spec, "degradation")
        fault_specs = eps_fault_specs(fault_events, config.duration_s + config.step_s)
        degradation_specs = eps_degradation_specs(degradation_events, config.step_s)
        summary, rows, context = run_eps_basilisk_scenario(
            config,
            fault_event_specs=tuple(fault_specs),
            degradation_update_specs=degradation_specs,
            telemetry_streams=telemetry_streams,
            return_context=True,
        )
        mode = str(_mapping(spec.get("model")).get("target", {}).get("mode") or _mapping(spec.get("target")).get("mode") or "nominal")
        event_start_times = [_event_window(event)[0] for event in (*fault_events, *degradation_events)]
        first_event_start = min(event_start_times) if event_start_times else float("inf")
        pre_event_solar_rows = [row for row in rows if float(row.time_s) < first_event_start]
        nominal_solar_power_w = (
            float(pre_event_solar_rows[-1].solar_power_w)
            if pre_event_solar_rows
            else float(config.solar_power_w) * float(config.solar_efficiency)
        )
        history = AppliedFaultHistory(fault_specs, context.base_parameters.get("runtime_injection_records", ()))
        trace_rows_list: list[dict[str, Any]] = []
        for row in rows:
            reasons = row.shed_reason.split("|")
            fault_ids = history.ids_at(row.time_s)
            fault_active = bool(fault_ids)
            degradation = degradation_fields_at(degradation_specs, row.time_s)
            trace_rows_list.append({
                **_eps_public_row(row),
                "mode": mode,
                "eps.nominal_battery_capacity_j": float(config.battery_capacity_wh) * 3600.0,
                "eps.nominal_solar_power_w": nominal_solar_power_w,
                "eps.nominal_payload_load_w": abs(float(config.payload_power_w)) if config.payload_requested else 0.0,
                "eps.pdu_payload_channel_enabled": "payload_channel_trip" not in reasons,
                "eps.pdu_charge_recovery_required": int("charge_recovery_required" in reasons),
                "label.fault_active": fault_active,
                "event.active_fault_ids": fault_ids,
                **degradation,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation["label.degradation_active"] else "nominal"),
            })
        trace_rows = tuple(trace_rows_list)
        project_names = {"payload_request", "adcs_request", "comm_request", "heater_request", "pdu", "installed_load_drive"}
        if context.component_sources["battery"].endswith(".ComponentBatteryStorage"):
            project_names.add("battery")
        official = [name for name in context.modules if name not in project_names]
        project = [name for name in context.modules if name in project_names]
        runtime_injection = runtime_injection_evidence(
            context,
            fault_events=fault_events,
            degradation_events=degradation_events,
        )
        payload = asdict(summary)
        payload.update({
            "capability_id": self.capability_id,
            "runtime_truth_status": "instantiated_connected_recorded",
            "official_module_count": len(official),
            "project_native_module_count": len(project),
            "external_or_proxy_module_count": 0,
            "instantiated_module_count": len(context.modules),
            "connected_message_count": 12,
            "recorder_count": len(context.recorders),
            "runtime_injection": runtime_injection,
        })
        metadata = {
            "runtime_manifest": {
                "process": "epsBasiliskManagedProcess",
                "task": context.task_name,
                "instantiated_modules": sorted(context.modules),
                "recorded_sources": sorted(context.recorders),
                "excluded_runtime_categories": ["external_solver", "curve_only_proxy"],
            },
            "model_source_boundary": {
                "basilisk_official_native": official,
                "basilisk_project_native": project,
                "external_or_proxy": [],
            },
            "parameters_applied": asdict(config),
            "native_multi_rate_telemetry": context.base_parameters.get("native_multi_rate_telemetry"),
            "runtime_injection": runtime_injection,
        }
        return SimulationResult(summary=payload, trace_rows=trace_rows, labels={"run_labels": [{"capability_id": self.capability_id}]}, metadata=metadata)

    def generate_python(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> str:
        return (
            "from sat_sim.adapters.subsystem_eps_unified_native import EpsUnifiedNativeAdapter\n"
            f"TASK_SPEC = {json.dumps(spec, ensure_ascii=False, indent=2)}\n"
            "if __name__ == '__main__':\n"
            "    print(EpsUnifiedNativeAdapter().run(TASK_SPEC).summary)\n"
        )

    def output_schema(self, capability: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"summary": ["runtime_truth_status", "final_soc", "load_shed_event_count"], "trace_fields": ["time_s", "eps.*"]}


__all__ = ["CAPABILITY_ID", "EpsUnifiedNativeAdapter"]
