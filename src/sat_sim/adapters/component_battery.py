"""Explicit adapter for ``component.battery.v1``.

This adapter maps TaskSpec parameters directly to the battery model classes in
``components.battery``. It intentionally does not call ``components.battery.runner``.
"""
from __future__ import annotations

import json
import math
from dataclasses import replace
from typing import Any, Mapping, Sequence

from sat_sim.adapter_base import SimulationResult
from sat_sim.adapter_effects import DegradationSchedule, effect_parameter, fault_identifier, runtime_effects, sampled_fault_view
from sat_sim.task_validator import ValidationIssue


class BatteryAdapter:
    """Production adapter for the battery component capability."""

    target_name = "battery"
    capability_id = "component.battery.v1"

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        issues: list[ValidationIssue] = []
        if spec.get("capability_id") != self.capability_id:
            issues.append(ValidationIssue("error", "$.capability_id", f"must be {self.capability_id!r}", "capability"))
        if spec.get("task_type") != "component":
            issues.append(ValidationIssue("error", "$.task_type", "battery capability requires task_type='component'", "capability"))
        target = spec.get("target") if isinstance(spec.get("target"), Mapping) else {}
        if target.get("level") != "component" or target.get("name") != "battery":
            issues.append(ValidationIssue("error", "$.target", "battery capability requires target.level='component' and target.name='battery'", "capability"))
        mode = target.get("mode", "nominal")
        if mode not in {"nominal", "fault", "degradation"}:
            issues.append(ValidationIssue("error", "$.target.mode", "battery capability supports nominal/fault/degradation", "capability"))

        params = spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else {}
        for key in ("capacity_wh", "initial_soc"):
            if key not in params:
                issues.append(ValidationIssue("error", f"$.parameters.{key}", "is required by component.battery.v1", "capability_required"))
        cap = params.get("capacity_wh")
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap <= 0:
            issues.append(ValidationIssue("error", "$.parameters.capacity_wh", "must be a positive number", "range"))
        soc = params.get("initial_soc")
        if isinstance(soc, bool) or not isinstance(soc, (int, float)) or not 0.0 <= float(soc) <= 1.0:
            issues.append(ValidationIssue("error", "$.parameters.initial_soc", "must be within [0, 1]", "range"))
        for key in ("charge_efficiency", "discharge_efficiency", "min_soc", "max_soc"):
            if key in params:
                value = params.get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= float(value) <= 1.0:
                    issues.append(ValidationIssue("error", f"$.parameters.{key}", "must be within [0, 1]", "range"))
                elif params.get("physics_backend") == "basilisk_native" and abs(value - (0.0 if key == "min_soc" else 1.0)) > 1e-12:
                    issues.append(ValidationIssue("error", f"$.parameters.{key}", "原生蓄电池使用单位效率和完整荷电范围", "native_scope"))
        for key in ("max_charge_power_w", "max_discharge_power_w"):
            if key in params:
                value = params[key]
                if type(value) not in (float, int) or not math.isfinite(value) or value < 0.:
                    issues.append(ValidationIssue("error", f"$.parameters.{key}", "功率上限须为有限非负数", "range"))
        if "power_profile_w" in params:
            profile = params.get("power_profile_w")
            if not isinstance(profile, list) or not profile:
                issues.append(ValidationIssue("error", "$.parameters.power_profile_w", "must be a non-empty numeric list", "type"))
            elif any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in profile):
                issues.append(ValidationIssue("error", "$.parameters.power_profile_w", "all values must be numeric", "type"))
            elif params.get("physics_backend") == "basilisk_native" and max(profile) - min(profile) > 1e-12:
                issues.append(ValidationIssue("error", "$.parameters.power_profile_w", "原生蓄电池要求全程恒定功率", "native_scope"))
        elif "net_power_w" in params:
            value = params.get("net_power_w")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                issues.append(ValidationIssue("error", "$.parameters.net_power_w", "must be numeric", "type"))
        else:
            issues.append(ValidationIssue("warning", "$.parameters.net_power_w", "not provided; default -20 W discharge profile will be used", "default"))

        faults = self._runtime_fault_payloads(spec)
        if mode == "fault":
            supported = {"open_circuit", "sudden_capacity_loss"}
            for i, fault in enumerate(faults):
                if not isinstance(fault, Mapping):
                    continue
                ftype = fault.get("fault_type")
                if ftype not in supported:
                    issues.append(ValidationIssue("error", f"$.faults[{i}].fault_type", f"unsupported for {self.capability_id}: {ftype!r}", "capability_fault"))
                target_type = fault.get("target_type")
                if target_type not in {None, "battery"}:
                    issues.append(ValidationIssue("error", f"$.faults[{i}].target_type", "must be 'battery'", "capability_fault"))
        if mode == "degradation":
            battery_deg = self._battery_degradation_payload(spec)
            if not battery_deg:
                issues.append(ValidationIssue("error", "$.degradations.eps.battery", "battery degradation payload is required", "capability_degradation"))
            else:
                supported = {"capacity_loss_pct", "internal_resistance_increase_pct"}
                unknown = sorted(set(battery_deg) - supported - {"self_discharge_rate_increase_pct"})
                for key in unknown:
                    issues.append(ValidationIssue("error", f"$.degradations.eps.battery.{key}", "unsupported battery degradation field", "capability_degradation"))
                if float(battery_deg.get("self_discharge_rate_increase_pct", 0.0) or 0.0) != 0.0:
                    issues.append(ValidationIssue(
                        "error",
                        "$.degradations.eps.battery.self_discharge_rate_increase_pct",
                        "self-discharge dynamics are out of scope for component.battery.v1; model extension is required",
                        "MODEL_EXTENSION_REQUIRED",
                    ))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:

        target = spec.get("target") if isinstance(spec.get("target"), Mapping) else {}
        mode = str(target.get("mode") or "nominal")
        sim = spec.get("simulation") if isinstance(spec.get("simulation"), Mapping) else {}
        params = spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else {}
        duration_s = float(sim.get("duration_s", 300.0))
        sample_s = float(sim.get("sample_s", 10.0))
        task_id = str(spec.get("task_id", "battery_task"))
        case_id = str((spec.get("metadata") or {}).get("case_id", "case_000")) if isinstance(spec.get("metadata"), Mapping) else "case_000"

        backend = str(params.get("physics_backend") or "project_reference")
        if backend not in {"project_reference", "basilisk_native"}:
            raise ValueError("BATTERY_PHYSICS_BACKEND_UNSUPPORTED")
        if backend == "basilisk_native":
            if (mode != "nominal" or self._runtime_fault_payloads(spec) or self._battery_degradation_payload(spec)
                    or any(runtime_effects(spec, kind) for kind in ("fault", "degradation", "constraint"))):
                raise ValueError("NATIVE_BATTERY_ONLY_SUPPORTS_NOMINAL_NO_MODIFIERS")
            charge_efficiency = float(params.get("charge_efficiency", 0.98))
            discharge_efficiency = float(params.get("discharge_efficiency", 0.97))
            min_soc = float(params.get("min_soc", 0.0))
            max_soc = float(params.get("max_soc", 1.0))
            if any(not math.isfinite(value) or abs(value - 1.0) > 1.0e-12 for value in (charge_efficiency, discharge_efficiency)):
                raise ValueError("NATIVE_BATTERY_REQUIRES_UNITY_EFFICIENCY")
            if not math.isfinite(min_soc) or not math.isfinite(max_soc) or abs(min_soc) > 1.0e-12 or abs(max_soc - 1.0) > 1.0e-12:
                raise ValueError("NATIVE_BATTERY_SOC_LIMITS_NOT_SUPPORTED")
            raw_profile = params.get("power_profile_w")
            if isinstance(raw_profile, list) and raw_profile:
                profile_values = [float(value) for value in raw_profile]
                if not all(math.isfinite(value) for value in profile_values) or max(profile_values) - min(profile_values) > 1.0e-12:
                    raise ValueError("NATIVE_BATTERY_REQUIRES_CONSTANT_NET_POWER")
                net_power_w = profile_values[0]
            else:
                net_power_w = float(params.get("net_power_w", -20.0))
            limits_w = []
            for key in ("max_charge_power_w", "max_discharge_power_w"):
                limit = params.get(key, math.inf)
                if key in params and (type(limit) not in (float, int) or not math.isfinite(limit) or limit < 0):
                    raise ValueError(f"NATIVE_BATTERY_INVALID_POWER_LIMIT: {key}")
                limits_w.append(limit)
            if not math.isfinite(net_power_w):
                raise ValueError("NATIVE_BATTERY_PARAMETERS_MUST_BE_FINITE")
            from components.battery.builder import run_battery_native_case
            from components.battery.model import limit_battery_power_w
            from components.battery.schemas import BatteryNativeConfig
            applied_power_w = limit_battery_power_w(net_power_w, *limits_w)
            native_summary, native_trace = run_battery_native_case(BatteryNativeConfig(
                duration_s=duration_s,
                step_s=sample_s,
                capacity_wh=float(params.get("capacity_wh", 160.0)),
                initial_soc=float(params.get("initial_soc", 0.62)),
                power_nodes_w=(applied_power_w,),
                charge_efficiency=1.0,
                discharge_efficiency=1.0,
                fault_capacity_ratio=None,
            ))
            if native_summary.status != "PASS" or not native_trace:
                raise RuntimeError("NATIVE_BATTERY_PHYSICAL_TRACE_VALIDATION_FAILED")
            rows = []
            energy_throughput_wh = 0.0
            clipped_charge_wh = 0.0
            for index, item in enumerate(native_trace):
                storage_wh = float(item.storage_j) / 3600.0
                capacity_wh = float(item.capacity_j) / 3600.0
                terminal_w = rejected_w = unserved_w = 0.0
                if index:
                    previous = native_trace[index - 1]
                    interval_s = float(item.time_s) - float(previous.time_s)
                    node_energy_j = float(item.net_power_w) * interval_s
                    energy_throughput_wh += abs(node_energy_j) / 3600.0
                    terminal_w = (float(item.storage_j) - float(previous.storage_j)) / interval_s
                    rejected_w = max(0.0, net_power_w - terminal_w) if net_power_w > 0 else 0.0
                    unserved_w = max(0.0, terminal_w - net_power_w) if net_power_w < 0 else 0.0
                    clipped_charge_wh += rejected_w * interval_s / 3600.0
                rows.append({
                    "task_id": task_id,
                    "case_id": case_id,
                    "time_s": round(float(item.time_s), 12),
                    "sample_index": index,
                    "target_level": "component",
                    "target_name": "battery",
                    "mode": "nominal",
                    "eps.battery.soc": float(item.soc),
                    "eps.battery.storage_wh": storage_wh,
                    "eps.battery.capacity_wh": float(params.get("capacity_wh", 160.0)),
                    "eps.battery.effective_capacity_wh": capacity_wh,
                    "eps.battery.net_power_w": net_power_w,
                    "eps.battery.applied_power_w": float(item.net_power_w),
                    "eps.battery.terminal_power_w": terminal_w,
                    "eps.battery.rejected_charge_w": rejected_w,
                    "eps.battery.unserved_demand_w": unserved_w,
                    "eps.battery.shunt_dissipated_wh": clipped_charge_wh,
                    "eps.battery.nominal_charge_efficiency": 1.0,
                    "eps.battery.effective_charge_efficiency": 1.0,
                    "eps.battery.nominal_discharge_efficiency": 1.0,
                    "eps.battery.effective_discharge_efficiency": 1.0,
                    "label.health_state": "nominal",
                    "label.fault_active": False,
                })
            soc_values = [float(item["eps.battery.soc"]) for item in rows]
            summary = {
                "task_id": task_id,
                "case_id": case_id,
                "status": "complete",
                "duration_s": duration_s,
                "sample_s": sample_s,
                "target_level": "component",
                "target_name": "battery",
                "capability_id": self.capability_id,
                "mode": "nominal",
                "qoi": {
                    "eps.battery.initial_soc": soc_values[0],
                    "eps.battery.final_soc": soc_values[-1],
                    "eps.battery.min_soc": min(soc_values),
                    "eps.battery.max_soc": max(soc_values),
                    "eps.battery.final_storage_wh": rows[-1]["eps.battery.storage_wh"],
                    "eps.battery.energy_throughput_wh": energy_throughput_wh,
                    "eps.battery.effective_capacity_wh": rows[-1]["eps.battery.effective_capacity_wh"],
                    "eps.battery.nominal_charge_efficiency": 1.0,
                    "eps.battery.effective_charge_efficiency": 1.0,
                    "eps.battery.nominal_discharge_efficiency": 1.0,
                    "eps.battery.effective_discharge_efficiency": 1.0,
                },
                "events": {"fault_count": 0, "degradation_count": 0},
                "trace_rows": len(rows),
            }
            summary["physics_backend"] = "basilisk_native"
            return SimulationResult(
                summary=summary,
                trace_rows=tuple(rows),
                labels={"fault_labels": [], "run_labels": [{"task_id": task_id, "mode": "nominal", "capability_id": self.capability_id, "physics_backend": "basilisk_native"}]},
                metadata={
                    "capability_id": self.capability_id,
                    "physics_backend": "basilisk_native",
                    "basilisk_official_native": ["Basilisk.simulation.simpleBattery.SimpleBattery", "Basilisk.simulation.simplePowerSink.SimplePowerSink"],
                    "native_provenance": "components.battery.builder.run_battery_native_case",
                    "native_claim_scope": "official SimpleBattery energy storage under constant, optionally limited node power, unity charge/discharge efficiency and nominal operation",
                    "native_model_status": native_summary.status,
                    "output_field_sources": {
                        "eps.battery.net_power_w": "constant configured battery power request before limits",
                        "eps.battery.applied_power_w": "PowerStorageStatusMsg.currentNetPower after the configured power limit, before capacity clipping",
                        "eps.battery.terminal_power_w": "interval change of recorded stored energy divided by interval duration (unity efficiency)",
                        "eps.battery.rejected_charge_w": "positive charge request minus accepted terminal power",
                        "eps.battery.unserved_demand_w": "discharge request magnitude minus delivered terminal power magnitude",
                        "eps.battery.energy_throughput_wh": "integral of absolute recorded node power over recorded intervals",
                        "eps.battery.shunt_dissipated_wh": "integral of positive charge power rejected by the power limit or capacity clipping; not a modeled shunt circuit or heat measurement",
                    },
                    "limits": ["nominal only", "no faults/degradation/constraints", "constant net power", "unity efficiency", "full SOC interval [0,1]", "duration must contain complete sample intervals", "no shunt circuit or thermal model"],
                },
            )

        n_steps = max(1, math.ceil(duration_s / sample_s))
        times = (min(i * sample_s, duration_s) for i in range(n_steps + 1))
        rows = list(self.iter_samples(spec, n_steps, times))
        faults = self._runtime_fault_payloads(spec)
        degradation = self._battery_degradation_payload(spec)
        energy_throughput_wh = sum(abs(b["eps.battery.applied_power_w"]) * (b["time_s"] - a["time_s"]) / 3600 for a, b in zip(rows, rows[1:]))
        soc_values = [float(r["eps.battery.soc"]) for r in rows]
        fault_count = len(faults)
        summary = {
            "task_id": task_id,
            "case_id": case_id,
            "status": "complete",
            "duration_s": duration_s,
            "sample_s": sample_s,
            "target_level": "component",
            "target_name": "battery",
            "capability_id": self.capability_id,
            "mode": mode,
            "qoi": {
                "eps.battery.initial_soc": soc_values[0],
                "eps.battery.final_soc": soc_values[-1],
                "eps.battery.min_soc": min(soc_values),
                "eps.battery.max_soc": max(soc_values),
                "eps.battery.final_storage_wh": rows[-1]["eps.battery.storage_wh"],
                "eps.battery.energy_throughput_wh": energy_throughput_wh,
                "eps.battery.effective_capacity_wh": rows[-1]["eps.battery.effective_capacity_wh"],
                "eps.battery.nominal_charge_efficiency": rows[-1]["eps.battery.nominal_charge_efficiency"],
                "eps.battery.effective_charge_efficiency": rows[-1]["eps.battery.effective_charge_efficiency"],
                "eps.battery.nominal_discharge_efficiency": rows[-1]["eps.battery.nominal_discharge_efficiency"],
                "eps.battery.effective_discharge_efficiency": rows[-1]["eps.battery.effective_discharge_efficiency"],
            },
            "events": {
                "fault_count": fault_count,
                "degradation_count": 1 if degradation else 0,
            },
            "trace_rows": len(rows),
        }
        labels = {"fault_labels": self._fault_label_rows(task_id, case_id, faults), "run_labels": [{"task_id": task_id, "mode": mode, "capability_id": self.capability_id}]}
        return SimulationResult(summary=summary, trace_rows=tuple(rows), labels=labels, metadata={
            "capability_id": self.capability_id, "modifiers_applied_by_adapter": True,
        })

    def iter_samples(self, spec, n_steps, times):
        from components.battery.model import build_nominal_battery_config, initialize_battery, step_battery
        from components.battery.degradation import BatteryDegradation

        target = spec.get("target") if isinstance(spec.get("target"), Mapping) else {}
        mode = str(target.get("mode") or "nominal")
        sim = spec.get("simulation") if isinstance(spec.get("simulation"), Mapping) else {}
        params = spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else {}
        sample_s = float(sim.get("sample_s", 10.0))
        task_id = str(spec.get("task_id", "battery_task"))
        case_id = str((spec.get("metadata") or {}).get("case_id", "case_000")) if isinstance(spec.get("metadata"), Mapping) else "case_000"

        times = iter(times)
        next(times)  # Initial state is emitted at zero.
        from components.battery.degradation import apply_battery_degradation

        schedule = self._degradation_schedule(spec)
        nominal = build_nominal_battery_config(
            capacity_wh=float(params.get("capacity_wh", 160.0)),
            initial_soc=float(params.get("initial_soc", 0.62)),
            charge_efficiency=float(params.get("charge_efficiency", 0.98)),
            discharge_efficiency=float(params.get("discharge_efficiency", 0.97)),
            min_soc=float(params.get("min_soc", 0.0)),
            max_soc=float(params.get("max_soc", 1.0)),
        )
        nominal = replace(nominal,
                         max_charge_power_w=float(params.get("max_charge_power_w", math.inf)),
                         max_discharge_power_w=float(params.get("max_discharge_power_w", math.inf)))
        def config_at(time_s):
            values = schedule.values(time_s)
            return apply_battery_degradation(nominal, BatteryDegradation(**values)) if values else nominal

        config = config_at(0.)
        state = initialize_battery(config)
        nominal_capacity_wh = float(params.get("capacity_wh", 160.0))
        faults = sampled_fault_view(spec, self._runtime_fault_payloads(spec))
        profile = self._power_profile(params, n_steps * sample_s, sample_s)

        applied_capacity_losses: set[int] = set()
        remaining_fraction = 1.0
        lost_wh = 0.0

        def update_capacity():
            nonlocal state, lost_wh
            capacity = config.capacity_wh * remaining_fraction
            if state.capacity_wh != capacity:
                storage = min(state.storage_wh, capacity * config.max_soc)
                lost_wh += state.storage_wh - storage
                state = replace(state, capacity_wh=capacity, storage_wh=storage,
                                soc=storage / capacity if capacity else 0.0)

        from components.battery.model import battery_terminal_power_w

        def row(time_s: float, sample_index: int, net_power_w: float, applied_power_w: float,
                fault_active: bool, terminal_power_w: float = 0.) -> dict[str, Any]:
            return {
                "task_id": task_id,
                "case_id": case_id,
                "time_s": round(float(time_s), 12),
                "sample_index": sample_index,
                "target_level": "component",
                "target_name": "battery",
                "mode": mode,
                "eps.battery.soc": state.soc,
                "eps.battery.storage_wh": state.storage_wh,
                "eps.battery.capacity_wh": nominal_capacity_wh,
                "eps.battery.effective_capacity_wh": state.capacity_wh,
                "eps.battery.capacity_loss_energy_wh": lost_wh,
                "eps.battery.net_power_w": net_power_w,
                "eps.battery.applied_power_w": applied_power_w,
                "eps.battery.terminal_power_w": terminal_power_w,
                "eps.battery.rejected_charge_w": max(0., net_power_w - terminal_power_w) if net_power_w > 0 and sample_index else 0.,
                "eps.battery.unserved_demand_w": max(0., terminal_power_w - net_power_w) if net_power_w < 0 and sample_index else 0.,
                "eps.battery.shunt_dissipated_wh": state.shunt_dissipated_wh,
                "eps.battery.nominal_charge_efficiency": float(params.get("charge_efficiency", 0.98)),
                "eps.battery.effective_charge_efficiency": config.charge_efficiency,
                "eps.battery.nominal_discharge_efficiency": float(params.get("discharge_efficiency", 0.97)),
                "eps.battery.effective_discharge_efficiency": config.discharge_efficiency,
                "label.health_state": "fault_active" if fault_active else ("degraded" if schedule.values(time_s) else "nominal"),
                "label.degradation_active": bool(schedule.values(time_s)),
                "event.active_degradation_ids": schedule.ids(time_s),
                "label.fault_active": bool(fault_active),
                "event.active_fault_ids": [fault_identifier(f) for f in self._active_faults(faults, time_s)],
            }

        def apply_fault_state(time_s: float, net_power_w: float) -> float:
            nonlocal remaining_fraction
            applied_power_w = net_power_w
            for index, fault in enumerate(faults):
                if not self._fault_active(fault, time_s):
                    continue
                ftype = str(fault.get("fault_type", ""))
                if ftype == "open_circuit":
                    applied_power_w = 0.0
                elif ftype == "sudden_capacity_loss" and index not in applied_capacity_losses:
                    options = fault.get("parameters") or {}
                    ratio = float(options.get("remaining_capacity_ratio", 1.0 - float(fault.get("magnitude", 0.0))))
                    remaining_fraction *= min(1.0, max(0.0, ratio))
                    applied_capacity_losses.add(index)
            update_capacity()
            return applied_power_w

        start = 0.0
        net_power_w = profile[0] if profile else 0.0
        yield row(start, 0, net_power_w, apply_fault_state(start, net_power_w), self._faults_active(faults, start))
        for sample_index, next_time in enumerate(times, 1):
            net_power_w = profile[min(sample_index - 1, len(profile) - 1)] if profile else 0.0
            elapsed = next_time - start
            applied_integral = terminal_integral = 0.0
            boundaries = (time_s for fault in faults for time_s in self._fault_boundaries(fault))
            for stop in schedule.stops(start, next_time, boundaries):
                config = config_at((start + stop) / 2)
                applied_power_w = apply_fault_state(start, net_power_w)
                dt = stop - start
                before_wh = state.storage_wh
                state = step_battery(state, config, applied_power_w, dt)
                applied_integral += applied_power_w * dt
                terminal_integral += battery_terminal_power_w(config, before_wh, state.storage_wh, dt) * dt
                start = stop
            config = config_at(next_time)
            apply_fault_state(next_time, net_power_w)
            yield row(next_time, sample_index, net_power_w, applied_integral / elapsed,
                      self._faults_active(faults, next_time), terminal_integral / elapsed)

    def generate_python(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> str:
        payload = json.dumps(dict(spec), indent=2, ensure_ascii=False, sort_keys=False)
        return f'''#!/usr/bin/env python3
"""Generated component.battery.v1 capability script.

This script is generated from a validated TaskSpec. It executes the explicit
BatteryAdapter, which calls components.battery model classes and does not use
legacy demo runner functions.
"""

import json
from pathlib import Path

from sat_sim.adapters.component_battery import BatteryAdapter
from sat_sim.dataset_writer import write_task_dataset
from sat_sim.task_compiler import compile_task_spec

TASK_SPEC = json.loads({payload!r})


def main() -> int:
    adapter = BatteryAdapter()
    issues = adapter.validate(TASK_SPEC)
    errors = [i for i in issues if i.severity == "error"]
    if errors:
        raise SystemExit("; ".join(f"{{i.path}}: {{i.message}}" for i in errors))
    result = adapter.run(TASK_SPEC)
    compiled = compile_task_spec(TASK_SPEC, validate=True)
    output_root = Path(TASK_SPEC.get("outputs", {{}}).get("output_root", TASK_SPEC.get("task_id", "battery_capability_output")))
    dataset = write_task_dataset(
        output_root=output_root,
        compiled=compiled,
        task_spec=TASK_SPEC,
        summary=result.summary,
        trace_rows=result.trace_rows,
        status="complete",
    )
    print(json.dumps({{"ok": True, "summary": result.summary, "dataset": dataset.to_dict()}}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

    def output_schema(self, capability: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if capability and isinstance(capability.get("outputs"), Mapping):
            return dict(capability["outputs"])
        from sat_sim.outputs.standard_fields import BATTERY_TRACE_SCHEMA
        return {"trace": BATTERY_TRACE_SCHEMA}

    @staticmethod
    def _battery_degradation_payload(spec: Mapping[str, Any]) -> dict[str, Any]:
        return BatteryAdapter._degradation_schedule(spec).values()

    @staticmethod
    def _degradation_schedule(spec):
        return DegradationSchedule(spec, "eps", "battery", {
            "capacity_loss_pct": lambda e: effect_parameter(e, "value_pct", "capacity_loss_pct", default=30.0),
            "internal_resistance_increase_pct": lambda e: effect_parameter(e, "value_pct", "internal_resistance_increase_pct", default=30.0),
        })

    @staticmethod
    def _runtime_fault_payloads(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
        effects = runtime_effects(spec, "fault")
        if effects:
            out: list[dict[str, Any]] = []
            for effect in effects:
                magnitude = effect.magnitude if effect.magnitude is not None else (1.0 - effect.scale if effect.scale is not None else 1.0)
                out.append({
                    "fault_id": effect.event_id or effect.effect_id,
                    "target": effect.target,
                    "target_type": "battery",
                    "fault_type": effect.effect_id,
                    "onset_time_s": effect.onset_time_s,
                    "duration_s": effect.duration_s,
                    "magnitude": max(0.0, min(1.0, float(magnitude))),
                    "parameters": dict(effect.parameters),
                })
            return out
        return [dict(f) for f in spec.get("faults", []) or [] if isinstance(f, Mapping)]

    @staticmethod
    def _power_profile(params: Mapping[str, Any], duration_s: float, sample_s: float) -> list[float]:
        n_steps = max(1, int(math.ceil(duration_s / sample_s)))
        if isinstance(params.get("power_profile_w"), list) and params["power_profile_w"]:
            raw = [float(x) for x in params["power_profile_w"]]
        else:
            raw = [float(params.get("net_power_w", -20.0))]
        if len(raw) >= n_steps:
            return raw[:n_steps]
        return raw + [raw[-1]] * (n_steps - len(raw))

    @staticmethod
    def _fault_boundaries(fault: Mapping[str, Any]) -> tuple[float, ...]:
        onset = float(fault.get("onset_time_s", 0.0))
        duration = float(fault.get("duration_s", -1.0))
        return (onset,) if duration < 0 else (onset, onset + duration)

    @staticmethod
    def _fault_active(fault: Mapping[str, Any], time_s: float) -> bool:
        bounds = BatteryAdapter._fault_boundaries(fault)
        return time_s >= bounds[0] and (len(bounds) == 1 or time_s < bounds[1])

    @classmethod
    def _active_faults(cls, faults: Sequence[Mapping[str, Any]], time_s: float) -> list[Mapping[str, Any]]:
        return [fault for fault in faults if cls._fault_active(fault, time_s)]

    @classmethod
    def _faults_active(cls, faults: Sequence[Mapping[str, Any]], time_s: float) -> bool:
        return any(cls._fault_active(fault, time_s) for fault in faults)

    @staticmethod
    def _fault_label_rows(task_id: str, case_id: str, faults: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for fault in faults:
            onset = float(fault.get("onset_time_s", 0.0))
            duration = float(fault.get("duration_s", -1.0))
            rows.append({
                "event_id": fault.get("fault_id") or f"fault_{len(rows)}",
                "task_id": task_id,
                "case_id": case_id,
                "target": fault.get("target", "battery"),
                "target_type": fault.get("target_type", "battery"),
                "event_type": "fault",
                "fault_type": fault.get("fault_type"),
                "degradation_type": None,
                "onset_time_s": onset,
                "end_time_s": None if duration == -1.0 else onset + duration,
                "magnitude": fault.get("magnitude"),
                "label": fault.get("label") or f"eps.battery.{fault.get('fault_type')}",
            })
        return rows


__all__ = ["BatteryAdapter"]
