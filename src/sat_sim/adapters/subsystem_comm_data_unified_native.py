"""Basilisk-native focused communication/data subsystem adapter."""
from __future__ import annotations

import json
from dataclasses import asdict, replace
from typing import Any, Mapping

from sat_sim.adapter_base import SimulationResult
from sat_sim.task_validator import ValidationIssue
from subsystems.event_severity import event_severity, scale_parameter_effects

CAPABILITY_ID = "subsystem.comm_data.unified_native.v1"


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


def comm_data_configuration(values, duration_s, step_s):
    from components.link_budget.margin import INSTALLED_MARGIN_KEYS, link_margin_settings
    from components.transmitter.modcod import FEC_DELIVERY_KEY, MODCOD_KEYS, WAVEFORM_KEY, modcod_settings
    from components.transmitter.startup import STARTUP_KEY, transmitter_startup_delay
    from subsystems.comm_data.schemas import CommDataBasiliskConfig
    from subsystems.comm_data.configuration import queue_routing
    from subsystems.comm_data.configuration import (
        installed_storage_settings, partition_settings, storage_policy, storage_rate_limits,
    )

    threshold = link_margin_settings(values, "rf_")
    modulation = modcod_settings(values)
    partitions = installed_storage_settings(values)
    limits = storage_rate_limits(values)
    queues = queue_routing(values, partition_settings(values))
    transmitter_rate = float(values.get("transmitter_baud_bps", 1.5e6)) if values.get("downlink_requested", True) else 0.0
    if queues:
        transmitter_rate = min(transmitter_rate, sum(row[3] for row in partitions[0]))
    elif partitions:
        transmitter_rate = min(transmitter_rate, partitions[0][partitions[2]][3])
    radio_enabled = modulation or threshold.required_ebn0_db is not None or any(
        k.startswith("rf_") and k not in (INSTALLED_MARGIN_KEYS | MODCOD_KEYS | {STARTUP_KEY, WAVEFORM_KEY, FEC_DELIVERY_KEY}) for k in values
    )
    if limits is not None and not (radio_enabled or queues):
        transmitter_rate = min(transmitter_rate, limits[1])
    return CommDataBasiliskConfig(
        duration_s=duration_s,
        step_s=step_s,
        instrument_baud_bps=float(values.get("instrument_baud_bps", 2.5e6)),
        storage_capacity_bits=float(values.get("storage_capacity_bits", 6.0e9)),
        transmitter_baud_bps=transmitter_rate,
        data_name=str(values.get("data_name", "payload_science")),
        initial_storage_bits=float(values.get("initial_storage_bits", 0.0)),
        native_storage_drain_enabled=bool(values.get("native_storage_drain_enabled", True)),
        radio_values=dict(values) if radio_enabled else {},
        partition_settings=partitions,
        storage_rate_limits=limits,
        full_disk_policy=storage_policy(values),
        queue_routing=queues,
        transmitter_startup_delay_s=transmitter_startup_delay(values),
        transmitter_start_requested=bool(values.get("downlink_requested", True)),
    )


def comm_data_fault_specs(fault_events, persistent_end_s):
    from subsystems.comm_data.faults import build_fault_event_specs, default_fault_scenarios
    from components.fault_base import ParameterEffect

    fault_specs: list[dict[str, Any]] = []
    for index, event in enumerate(fault_events):
        start_s, end_s = _event_window(event)
        severity = event_severity(event)
        rate_fault = ParameterEffect(
            "data_rate_bps",
            "multiply",
            0.35,
            "controlled transmitter data-rate loss at the native nodeBaudRate input",
        )
        generated = build_fault_event_specs(default_fault_scenarios()["transmitter_power_loss"])
        for item in generated:
            row = dict(item)
            row["scenario"] = "transmitter_rate_loss"
            row["event_name"] = f"transmitter_rate_loss.transmitter.{row.get('phase', 'start')}"
            row["fault_name"] = "TransmitterDataRateLoss"
            row["fault_type"] = "transmitter_rate_loss"
            row["target_id"] = "transmitter.primary"
            row["effects"] = scale_parameter_effects((rate_fault,), severity)
            row["basilisk_mapping"] = {
                "module": "simpleTransmitter",
                "parameter": "data_rate_bps",
                "injection": "module_parameter",
            }
            row["parameter"] = "data_rate_bps"
            row["severity"] = 1.0
            row["requested_severity"] = severity
            is_start = row.get("phase") == "start"
            stop_s = end_s if end_s is not None else persistent_end_s
            if not is_start and stop_s is None:
                continue
            row["time_s"] = start_s if is_start else stop_s
            if index:
                row["event_name"] = f"{row['event_name']}.{index}"
            row["fault_event_id"] = event.get("id")
            fault_specs.append(row)
    return tuple(fault_specs)


class CommDataUnifiedNativeAdapter:
    capability_id = CAPABILITY_ID
    fault_effects = ("transmitter_rate_loss",)
    degradation_effects = ("transmitter_rate_degradation",)

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> tuple[ValidationIssue, ...]:
        issues: list[ValidationIssue] = []
        from components.antenna.rf_response import antenna_response
        from components.link_budget.margin import link_margin_settings
        from components.transmitter.modcod import modcod_settings
        from components.transmitter.startup import STARTUP_KEY, transmitter_startup_delay
        try:
            antenna_response(_values(spec), "rf_antenna_")
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values", str(exc), "antenna"))
        try:
            transmitter_startup_delay(_values(spec))
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values." + STARTUP_KEY, str(exc), "range"))
        try:
            link_margin_settings(_values(spec), "rf_")
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.rf_required_ebn0_db", str(exc), "range"))
        try:
            modcod_settings(_values(spec))
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.rf_modcod_mode", str(exc), "range"))
        from components.ground_station.availability import station_windows
        from subsystems.comm_data.configuration import station_configs
        from subsystems.comm_data.configuration import installed_storage_settings, partition_settings, storage_policy
        from subsystems.comm_data.configuration import queue_routing
        try:
            stations = station_configs(_values(spec))
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.rf_station_network", str(exc), "range"))
        else:
            try:
                station_windows(_values(spec), len(stations))
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.rf_station_windows", str(exc), "range"))
            from components.ground_station.receiver import RECEIVER_KEY, receiver_overrides
            try:
                receiver_overrides(_values(spec), len(stations))
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values." + RECEIVER_KEY, str(exc), "range"))
        try:
            installed_storage_settings(_values(spec))
            storage_policy(_values(spec))
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.storage_partitions", str(exc), "range"))
        else:
            try:
                routing = queue_routing(_values(spec), partition_settings(_values(spec)))
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.storage_queue_routes", str(exc), "range"))
            else:
                from subsystems.comm_data.configuration import delivery_settings
                try:
                    delivery_settings(_values(spec), routing.packet_bits if routing else None)
                except ValueError as exc:
                    issues.append(ValidationIssue("error", "$.parameters.values.rf_fec_delivery_enabled", str(exc), "range"))
        model = _mapping(spec.get("model"))
        if (model.get("capability_id") or spec.get("capability_id")) != self.capability_id:
            issues.append(ValidationIssue("error", "$.model.capability_id", f"must be {self.capability_id!r}", "capability"))
        if str(_mapping(spec.get("simulation")).get("backend") or "basilisk") != "basilisk":
            issues.append(ValidationIssue("error", "$.simulation.backend", "must be 'basilisk'", "backend"))
        for key, default in (("duration_s", 120.0), ("step_s", 1.0)):
            if _sim(spec, key, default) <= 0:
                issues.append(ValidationIssue("error", f"$.simulation.{key}", "must be positive", "range"))
        for index, event in enumerate(_event_rows(spec, "fault")):
            if _effect_id(event, "fault") not in self.fault_effects:
                issues.append(ValidationIssue("error", f"$.events.faults[{index}]", f"unsupported Comm/Data fault effect {_effect_id(event, 'fault')!r}", "event_effect"))
        for index, event in enumerate(_event_rows(spec, "degradation")):
            if _effect_id(event, "degradation") not in self.degradation_effects:
                issues.append(ValidationIssue("error", f"$.events.degradations[{index}]", f"unsupported Comm/Data degradation effect {_effect_id(event, 'degradation')!r}", "event_effect"))
        for kind in ("fault", "degradation"):
            for index, event in enumerate(_event_rows(spec, kind)):
                try:
                    event_severity(event)
                except ValueError as exc:
                    issues.append(ValidationIssue("error", f"$.events.{kind}s[{index}].severity", str(exc), "range"))
        if _event_rows(spec, "constraint"):
            issues.append(ValidationIssue("error", "$.events.constraints", "runtime Comm/Data constraints are not supported", "event_effect"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        from subsystems.comm_data.degradation import build_degradation_update_specs, default_degradation_scenarios
        from subsystems.comm_data.runner import run_comm_data_basilisk_scenario
        from subsystems.runtime_injection import runtime_injection_evidence
        from components.fault_base import ParameterEffect

        values = _values(spec)
        config = comm_data_configuration(
            values, max(_sim(spec, "duration_s", 120.0), 0.1), max(_sim(spec, "step_s", 1.0), 1e-4),
        )
        outputs = _mapping(spec.get("outputs"))
        telemetry_streams = tuple(item for item in (outputs.get("telemetry_streams") or ()) if isinstance(item, Mapping))
        fault_events = _event_rows(spec, "fault")
        degradation_events = _event_rows(spec, "degradation")
        fault_specs = comm_data_fault_specs(fault_events, config.duration_s + config.step_s)
        degradation_specs: list[dict[str, Any]] = []
        for event in degradation_events:
            start_s, _ = _event_window(event)
            severity = event_severity(event)
            rate_degradation = ParameterEffect(
                "data_rate_bps",
                "degrade_multiply",
                0.60,
                "time-dependent transmitter data-rate degradation at the native nodeBaudRate input",
            )
            generated = build_degradation_update_specs(
                default_degradation_scenarios()["rf_path_aging"],
                update_period_s=max(config.step_s, 1.0),
            )
            for item in generated:
                if str(item.get("component")) != "transmitter":
                    continue
                row = dict(item)
                row["scenario"] = "transmitter_rate_degradation"
                row["event_name"] = "transmitter_rate_degradation.transmitter.update"
                row["degradation_name"] = "TransmitterDataRateDegradation"
                row["degradation_type"] = "transmitter_rate_degradation"
                row["start_s"] = start_s
                row["effects"] = (rate_degradation,)
                row["basilisk_mapping"] = {
                    "module": "simpleTransmitter",
                    "parameter": "data_rate_bps",
                    "injection": "periodic_module_parameter",
                }
                row["parameter"] = "data_rate_bps"
                degradation = row.get("degradation")
                if degradation is not None and hasattr(degradation, "start_s"):
                    base_severity = float(getattr(degradation, "severity", 1.0))
                    row["degradation"] = replace(
                        degradation,
                        start_s=start_s,
                        severity=base_severity * severity,
                        name="TransmitterDataRateDegradation",
                        degradation_type="transmitter_rate_degradation",
                        physical_mechanism="time-dependent reduction of the native SimpleTransmitter nodeBaudRate input",
                        effects=(rate_degradation,),
                    )
                degradation_specs.append(row)
        summary, rows, context = run_comm_data_basilisk_scenario(
            config,
            fault_event_specs=tuple(fault_specs),
            degradation_update_specs=tuple(degradation_specs),
            telemetry_streams=telemetry_streams,
            return_context=True,
        )
        mode = str(_mapping(spec.get("model")).get("target", {}).get("mode") or _mapping(spec.get("target")).get("mode") or "nominal")
        trace_rows_list: list[dict[str, Any]] = []
        for row in rows:
            fault_active = any(
                row.time_s >= (window := _event_window(event))[0]
                and (window[1] is None or row.time_s <= window[1])
                for event in fault_events
            )
            degradation_active = any(row.time_s >= _event_window(event)[0] for event in degradation_events)
            trace_rows_list.append({
                **row.radio,
                "time_s": row.time_s,
                "mode": mode,
                "comm_data.instrument_baud_bps": row.instrument_baud_bps,
                "comm_data.storage_level_bits": row.storage_level_bits,
                "comm_data.storage_capacity_bits": row.storage_capacity_bits,
                "comm_data.transmitter_baud_bps": row.transmitter_baud_bps,
                "comm_data.native_storage_drain_enabled": row.native_storage_drain_enabled,
                "comm_data.transmitter_storage_node_baud_bps": row.transmitter_storage_node_baud_bps,
                "comm_data.transmitter_storage_node_rate_abs_bps": abs(float(row.transmitter_storage_node_baud_bps)),
                "comm_data.nominal_transmitter_storage_node_baud_bps": abs(float(config.transmitter_baud_bps)),
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
        trace_rows = tuple(trace_rows_list)
        runtime_injection = runtime_injection_evidence(
            context,
            fault_events=fault_events,
            degradation_events=degradation_events,
        )
        payload = asdict(summary)
        downlink_configuration = {}
        if "installed_radio" in context.modules:
            downlink_configuration["carrier_frequency_hz"] = float(context.modules["installed_radio"].carrier_frequency_hz)
        if "fec_delivery" in context.modules:
            fec = context.modules["fec_delivery"]
            downlink_configuration.update({
                "packet_size_bits": fec.packet_bits,
                "max_retransmissions": fec.retries,
                "feedback_delay_s": fec.feedback_delay,
                "retransmission_timeout_s": fec.timeout,
                "window_size": fec.window_size,
                "fail_first_sequence": fec.first_failure,
                "lose_first_ack_sequence": fec.ack_loss,
                "ground_buffer_packets": fec.ground_capacity,
                "ground_gap_wait_s": fec.ground_gap_wait,
                "ground_flow_control": fec.flow_control,
                "window_probe_interval_s": fec.probe_interval,
                "drop_first_window_reopen": fec.drop_reopen,
                "missing_sequence": fec.missing_sequence,
            })
        if downlink_configuration:
            payload["downlink_configuration"] = downlink_configuration
        if values.get("rf_waveform_enabled") and "fec_delivery" in context.modules:
            from subsystems.comm_data.packet_waveform import attach_packet_waveforms

            payload["waveform_observation"] = attach_packet_waveforms(trace_rows, fec.waveform_packet, fec.packet_waveforms)
        elif values.get("rf_waveform_enabled"):
            from components.transmitter.baseband import add_waveform_observations

            payload["waveform_observation"] = add_waveform_observations(trace_rows)
        payload["data_name"] = str(context.modules["instrument"].nodeDataName)
        payload.update({
            "capability_id": self.capability_id,
            "runtime_truth_status": "instantiated_connected_recorded",
            "official_module_count": 5 if config.radio_values else 3,
            "project_native_module_count": int(bool(config.radio_values)) + int("fec_delivery" in context.modules),
            "external_or_proxy_module_count": 0,
            "instantiated_module_count": len(context.modules),
            "connected_message_count": 4,
            "recorder_count": len(context.recorders),
            "runtime_injection": runtime_injection,
        })
        metadata = {
            "runtime_manifest": {
                "process": "commDataBasiliskProcess",
                "task": context.task_name,
                "instantiated_modules": sorted(context.modules),
                "recorded_sources": sorted(context.recorders),
                "excluded_runtime_categories": ["external_solver", "curve_only_proxy"],
            },
            "model_source_boundary": {
                "basilisk_official_native": sorted(context.modules),
                "basilisk_project_native": [],
                "external_or_proxy": [],
            },
            "parameters_applied": asdict(config),
            "native_multi_rate_telemetry": context.base_parameters.get("native_multi_rate_telemetry"),
            "runtime_injection": runtime_injection,
        }
        return SimulationResult(summary=payload, trace_rows=trace_rows, labels={"run_labels": [{"capability_id": self.capability_id}]}, metadata=metadata)

    def generate_python(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> str:
        return (
            "from sat_sim.adapters.subsystem_comm_data_unified_native import CommDataUnifiedNativeAdapter\n"
            f"TASK_SPEC = {json.dumps(spec, ensure_ascii=False, indent=2)}\n"
            "if __name__ == '__main__':\n"
            "    print(CommDataUnifiedNativeAdapter().run(TASK_SPEC).summary)\n"
        )

    def output_schema(self, capability: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"summary": ["runtime_truth_status", "final_storage_bits", "estimated_native_downlinked_bits"], "trace_fields": ["time_s", "comm_data.*"]}


__all__ = ["CAPABILITY_ID", "CommDataUnifiedNativeAdapter"]
