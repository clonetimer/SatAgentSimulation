"""Explicit adapter for ``component.reaction_wheel.v1``.

The adapter maps TaskSpec parameters directly to the reaction wheel reference
model classes in ``components.reaction_wheel``. It does not call
``components.reaction_wheel.runner`` demo functions.
"""
from __future__ import annotations

import json
import math
from dataclasses import replace
from typing import Any, Mapping, Sequence

from sat_sim.adapter_base import SimulationResult
from sat_sim.adapter_effects import DegradationSchedule, effect_parameter
from sat_sim.task_validator import ValidationIssue


def _run_basilisk_nominal(spec: Mapping[str, Any]) -> SimulationResult:
    """Opt-in Basilisk 1RW / orthogonal 3RW / pyramid 4RW nominal dynamics."""
    from sat_sim.bsk_engine.native_rw_component import run_native_rw_probe

    params = spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else {}
    target = spec.get("target") if isinstance(spec.get("target"), Mapping) else {}
    sim = spec.get("simulation") if isinstance(spec.get("simulation"), Mapping) else {}
    # Fail closed even if a caller bypasses validate()/TaskSpec compilation.
    unsupported = []
    if str(target.get("mode") or "nominal") != "nominal":
        unsupported.append("mode")
    count = params.get("num_wheels", 1)
    if type(count) is not int or count not in (1, 3, 4):
        unsupported.append("num_wheels")
    if "torque_profile_nm" in params:
        unsupported.append("torque_profile_nm")

    if (ReactionWheelAdapter._normalized_faults(spec)
            or ReactionWheelAdapter._normalized_constraints(spec)
            or ReactionWheelAdapter._rw_degradation_payload(spec)
            or spec.get("events")):
        unsupported.append("events_or_modifiers")
    allowed = {"num_wheels", "wheel_inertia_kg_m2", "max_motor_torque_nm",
               "max_speed_rad_s", "initial_wheel_speeds_rad_s", "command_torque_nm",
               "physics_backend", "damping_nms", "rw_coulomb_friction_nm", "rw_command_deadband_nm",
               "rw_motor_response_time_constant_s", "rw_motor_current_limit_a", "rw_motor_torque_constant_nm_per_a"}
    unsupported += sorted(set(params) - allowed)
    if unsupported:
        raise ValueError("NATIVE_RW_UNSUPPORTED:" + ",".join(unsupported))
    duration = sim.get("duration_s", 3.)
    sample = sim.get("sample_s", 0.1)
    if type(sample) not in (int, float) or not 0.001 <= float(sample) <= 1.0:
        raise ValueError("NATIVE_RW_SAMPLE_INTERVAL_UNSUPPORTED")
    if type(duration) not in (int, float) or not 0.01 <= float(duration) <= 120.:
        raise ValueError("NATIVE_RW_DURATION_UNSUPPORTED")
    if count in (3, 4):
        from sat_sim.adapters.native_reaction_wheel_cluster import run_native_cluster_component
        return run_native_cluster_component(spec)
    native = run_native_rw_probe(
        duration_s=duration, step_s=sample,
        inertia_kg_m2=params.get("wheel_inertia_kg_m2", .1),
        max_motor_torque_nm=params.get("max_motor_torque_nm", .02),
        max_speed_rad_s=params.get("max_speed_rad_s", 1000.),
        initial_speed_rad_s=params.get("initial_wheel_speeds_rad_s", 100.),
        command_torque_nm=params.get("command_torque_nm", .01),
        damping_nms=params.get("damping_nms", 1e-5),
        drive=params,
    )
    task_id = str(spec.get("task_id") or (spec.get("task") or {}).get("id") or "native_rw_task")
    metadata = spec.get("metadata") if isinstance(spec.get("metadata"), Mapping) else {}
    case_id = str(metadata.get("case_id") or "case_000")
    rows: list[dict[str, Any]] = []
    for i, (time_s, speed, applied) in enumerate(zip(
            native.times_s, native.wheel_speed_rad_s, native.applied_motor_torque_nm)):
        rows.append({
            "task_id": task_id, "case_id": case_id,
            "time_s": time_s, "sample_index": i,
            "target_level": "component", "target_name": "reaction_wheel",
            "mode": "nominal",
            "adcs.reaction_wheel.num_wheels": 1,
            "adcs.reaction_wheel.speed_rad_s_0": speed,
            "adcs.reaction_wheel.command_torque_nm_0": float(params.get("command_torque_nm", .01)),
            "adcs.reaction_wheel.applied_torque_nm_0": applied,
            "adcs.reaction_wheel.momentum_norm_nms": abs(native.factory_js_kg_m2 * speed),
            "adcs.reaction_wheel.rotational_energy_j": .5 * native.factory_js_kg_m2 * speed**2,
            "adcs.reaction_wheel.nominal_max_speed_rad_s_0": native.factory_omega_max_rad_s,
            "adcs.reaction_wheel.effective_max_speed_rad_s_0": native.factory_omega_max_rad_s,
            "adcs.reaction_wheel.nominal_max_torque_nm_0": native.factory_u_max_nm,
            "adcs.reaction_wheel.effective_max_torque_nm_0": native.factory_u_max_nm,
            "adcs.reaction_wheel.nominal_damping_nms_0": native.viscous_damping_nms,
            "adcs.reaction_wheel.damping_nms_0": native.viscous_damping_nms,
            "adcs.reaction_wheel.friction_torque_nm_0": native.measured_friction_torque_nm[i],
            "label.health_state": "nominal", "label.fault_active": False,
            "label.degradation_active": False, "label.constraint_active": False,
        })
    speeds = [x["adcs.reaction_wheel.speed_rad_s_0"] for x in rows]
    summary = {
        "task_id": task_id, "case_id": case_id, "status": "complete",
        "duration_s": float(duration), "sample_s": float(sample),
        "target_level": "component", "target_name": "reaction_wheel",
        "capability_id": ReactionWheelAdapter.capability_id,
        "mode": "nominal", "trace_rows": len(rows),
        "physics_backend": "basilisk_native",
        "runtime_truth_status": "real_native_rw_spacecraft_recorded",
        "qoi": {
            "adcs.reaction_wheel.initial_speed_rad_s_0": speeds[0],
            "adcs.reaction_wheel.final_speed_rad_s_0": speeds[-1],
            "adcs.reaction_wheel.max_abs_speed_rad_s": max(abs(x) for x in speeds),
            "adcs.reaction_wheel.final_momentum_norm_nms": rows[-1]["adcs.reaction_wheel.momentum_norm_nms"],
            "adcs.reaction_wheel.final_rotational_energy_j": rows[-1]["adcs.reaction_wheel.rotational_energy_j"],
            "adcs.reaction_wheel.nominal_max_speed_rad_s_0": native.factory_omega_max_rad_s,
            "adcs.reaction_wheel.effective_max_speed_rad_s_0": native.factory_omega_max_rad_s,
            "adcs.reaction_wheel.nominal_max_torque_nm_0": native.factory_u_max_nm,
            "adcs.reaction_wheel.effective_max_torque_nm_0": native.factory_u_max_nm,
            "adcs.reaction_wheel.nominal_damping_nms_0": native.viscous_damping_nms,
            "adcs.reaction_wheel.effective_damping_nms_0": native.viscous_damping_nms,
            "adcs.reaction_wheel.min_speed_rad_s_0": min(speeds),
            "adcs.reaction_wheel.max_speed_rad_s_0": max(speeds),
        },
    }
    return SimulationResult(
        summary=summary, trace_rows=tuple(rows),
        labels={"run_labels": [{"task_id": task_id, "capability_id": ReactionWheelAdapter.capability_id,
                                "mode": "nominal", "physics_backend": "basilisk_native"}]},
        metadata={"capability_id": ReactionWheelAdapter.capability_id,
                  "modifiers_applied_by_adapter": True,
                  "physics_backend": "basilisk_native",
                  "basilisk_official_native": ["spacecraft", "reactionWheelStateEffector"],
                  "native_provenance": native.model_source,
                  "limits": ["single wheel", "nominal only", "no fault/degradation",
                             "no time-varying torque", "no EPS or ADCS closed loop"]},
    )


class ReactionWheelAdapter:
    """Production adapter for the reaction wheel component capability."""

    capability_id = "component.reaction_wheel.v1"

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        issues: list[ValidationIssue] = []
        if spec.get("capability_id") != self.capability_id:
            issues.append(ValidationIssue("error", "$.capability_id", f"must be {self.capability_id!r}", "capability"))
        if spec.get("task_type") != "component":
            issues.append(ValidationIssue("error", "$.task_type", "reaction wheel capability requires task_type='component'", "capability"))
        target = spec.get("target") if isinstance(spec.get("target"), Mapping) else {}
        if target.get("level") != "component" or target.get("name") != "reaction_wheel":
            issues.append(ValidationIssue("error", "$.target", "reaction wheel capability requires target.level='component' and target.name='reaction_wheel'", "capability"))
        mode = str(target.get("mode") or "nominal")
        if mode not in {"nominal", "fault", "degradation", "constraint"}:
            issues.append(ValidationIssue("error", "$.target.mode", "reaction wheel capability supports nominal/fault/degradation/constraint", "capability"))

        sim = spec.get("simulation") if isinstance(spec.get("simulation"), Mapping) else {}
        for key in ("duration_s", "sample_s"):
            value = sim.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
                issues.append(ValidationIssue("error", f"$.simulation.{key}", "must be a positive number", "range"))

        params = spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else {}
        num_wheels = params.get("num_wheels", 1)
        if isinstance(num_wheels, bool) or not isinstance(num_wheels, int) or not 1 <= int(num_wheels) <= 8:
            issues.append(ValidationIssue("error", "$.parameters.num_wheels", "must be an integer in [1, 8]", "range"))
            num_wheels = 1
        for key in ("wheel_inertia_kg_m2", "max_motor_torque_nm", "max_speed_rad_s"):
            if key in params and not self._numeric_or_numeric_sequence(params[key], positive=True):
                issues.append(ValidationIssue("error", f"$.parameters.{key}", "must be a positive number or numeric list", "type"))
        if "damping_nms" in params and not self._numeric_or_numeric_sequence(params["damping_nms"], nonnegative=True):
            issues.append(ValidationIssue("error", "$.parameters.damping_nms", "must be a non-negative number or numeric list", "type"))
        if "initial_wheel_speeds_rad_s" in params and not self._numeric_or_numeric_sequence(params["initial_wheel_speeds_rad_s"]):
            issues.append(ValidationIssue("error", "$.parameters.initial_wheel_speeds_rad_s", "must be numeric or numeric list", "type"))
        if "command_torque_nm" in params and not self._numeric_or_numeric_sequence(params["command_torque_nm"]):
            issues.append(ValidationIssue("error", "$.parameters.command_torque_nm", "must be numeric or numeric list", "type"))
        if "torque_profile_nm" in params:
            profile = params["torque_profile_nm"]
            if not isinstance(profile, list) or not profile:
                issues.append(ValidationIssue("error", "$.parameters.torque_profile_nm", "must be a non-empty list", "type"))
            elif any(not self._numeric_or_numeric_sequence(item) for item in profile):
                issues.append(ValidationIssue("error", "$.parameters.torque_profile_nm", "items must be numeric or numeric lists", "type"))

        backend = params.get("physics_backend", "project_reference")
        if type(backend) is not str or backend not in {"project_reference", "basilisk_native"}:
            issues.append(ValidationIssue("error", "$.parameters.physics_backend", "unknown RW physics backend", "capability"))
        elif backend == "basilisk_native":
            native_unsupported = (
                mode != "nominal" or num_wheels not in (1, 3, 4) or "torque_profile_nm" in params
                or bool(self._normalized_faults(spec)) or bool(self._normalized_constraints(spec))
                or bool(self._rw_degradation_payload(spec)) or bool(spec.get("events"))
            )
            if native_unsupported:
                issues.append(ValidationIssue("error", "$.parameters.physics_backend",
                                              "native RW supports 1, orthogonal 3 or pyramid 4 wheels, nominal only, no modifiers or torque profile",
                                              "native_scope"))
            for key in ("wheel_inertia_kg_m2", "max_motor_torque_nm", "max_speed_rad_s",
                        "initial_wheel_speeds_rad_s", "command_torque_nm", "damping_nms"):
                value = params.get(key)
                if isinstance(value, (list, tuple)) and len(value) != num_wheels:
                    issues.append(ValidationIssue("error", "$.parameters." + key,
                                                  "native parameter array must contain exactly num_wheels values",
                                                  "native_scope"))
                if num_wheels == 1 and isinstance(value, (list, tuple)):
                    issues.append(ValidationIssue("error", "$.parameters." + key,
                                                  "single-wheel native parameter must be a scalar", "native_scope"))
            if isinstance(sim.get("sample_s"), (int, float)) and float(sim["sample_s"]) > 1.0:
                issues.append(ValidationIssue("error", "$.simulation.sample_s", "native RW sample_s <= 1 required", "native_scope"))
            if isinstance(sim.get("duration_s"), (int, float)) and float(sim["duration_s"]) > 120.0:
                issues.append(ValidationIssue("error", "$.simulation.duration_s", "native RW duration_s <= 120 required", "native_scope"))
        faults = self._normalized_faults(spec)
        if mode == "fault":
            supported = {"rw_jamming", "rw_motor_failure"}
            if not faults:
                issues.append(ValidationIssue("error", "$.faults", "fault mode requires at least one reaction wheel fault", "capability_fault"))
            for i, fault in enumerate(faults):
                if not isinstance(fault, Mapping):
                    continue
                ftype = fault.get("fault_type")
                if ftype not in supported:
                    issues.append(ValidationIssue("error", f"$.faults[{i}].fault_type", f"unsupported for {self.capability_id}: {ftype!r}", "capability_fault"))
                target_type = fault.get("target_type")
                if target_type not in {None, "reaction_wheel"}:
                    issues.append(ValidationIssue("error", f"$.faults[{i}].target_type", "must be 'reaction_wheel'", "capability_fault"))
        constraints = self._normalized_constraints(spec)
        for i, constraint in enumerate(constraints):
            fields = constraint.get("parameters") or {}
            index = fields.get("wheel_index", 0)
            if type(index) is not int or not 0 <= index < num_wheels:
                issues.append(ValidationIssue("error", f"$.modifiers.constraints[{i}].parameters.wheel_index",
                                              "目标反作用轮未装机", "range"))
            ctype = str(constraint.get("constraint_type") or "")
            if ctype not in {"reaction_wheel_speed_limit", "rw_speed_saturation", "reaction_wheel_saturation"}:
                issues.append(ValidationIssue("error", f"$.modifiers.constraints[{i}].constraint_type", f"unsupported for {self.capability_id}: {ctype!r}", "capability_constraint"))
        if mode == "degradation" and not self._rw_degradation_payload(spec):
            issues.append(ValidationIssue("error", "$.degradations.adcs.reaction_wheel", "reaction wheel degradation payload is required", "capability_degradation"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        params = spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else {}
        backend = params.get("physics_backend", "project_reference")
        if backend == "basilisk_native":
            return _run_basilisk_nominal(spec)
        if backend != "project_reference":
            raise ValueError("RW_PHYSICS_BACKEND_INVALID")

        target = spec.get("target") if isinstance(spec.get("target"), Mapping) else {}
        mode = str(target.get("mode") or "nominal")
        sim = spec.get("simulation") if isinstance(spec.get("simulation"), Mapping) else {}
        duration_s = float(sim.get("duration_s", 60.0))
        sample_s = float(sim.get("sample_s", 1.0))
        task_id = str(spec.get("task_id", "reaction_wheel_task"))
        case_id = str((spec.get("metadata") or {}).get("case_id", "case_000")) if isinstance(spec.get("metadata"), Mapping) else "case_000"
        faults = self._normalized_faults(spec)
        constraints = self._normalized_constraints(spec)
        degradation = self._rw_degradation_payload(spec)
        rows = []
        speed_limit_hit_count = 0
        for row, hit_speed_limit in self.reference_samples(spec):
            rows.append(row)
            speed_limit_hit_count += int(hit_speed_limit)

        speed0 = [float(row.get("adcs.reaction_wheel.speed_rad_s_0", 0.0)) for row in rows]
        constraint_active_sample_count = sum(1 for row in rows if row.get("label.constraint_active") is True)
        summary = {
            "task_id": task_id,
            "case_id": case_id,
            "status": "complete",
            "duration_s": duration_s,
            "sample_s": sample_s,
            "target_level": "component",
            "target_name": "reaction_wheel",
            "capability_id": self.capability_id,
            "mode": mode,
            "qoi": {
                "adcs.reaction_wheel.initial_speed_rad_s_0": speed0[0],
                "adcs.reaction_wheel.final_speed_rad_s_0": speed0[-1],
                "adcs.reaction_wheel.min_speed_rad_s_0": min(speed0),
                "adcs.reaction_wheel.max_speed_rad_s_0": max(speed0),
                "adcs.reaction_wheel.max_abs_speed_rad_s": max(float(r["adcs.reaction_wheel.max_abs_speed_rad_s"]) for r in rows),
                "adcs.reaction_wheel.final_momentum_norm_nms": rows[-1]["adcs.reaction_wheel.momentum_norm_nms"],
                "adcs.reaction_wheel.final_rotational_energy_j": rows[-1]["adcs.reaction_wheel.rotational_energy_j"],
                "adcs.reaction_wheel.nominal_max_torque_nm_0": rows[-1]["adcs.reaction_wheel.nominal_max_torque_nm_0"],
                "adcs.reaction_wheel.effective_max_torque_nm_0": rows[-1]["adcs.reaction_wheel.effective_max_torque_nm_0"],
                "adcs.reaction_wheel.nominal_max_speed_rad_s_0": rows[-1]["adcs.reaction_wheel.nominal_max_speed_rad_s_0"],
                "adcs.reaction_wheel.effective_max_speed_rad_s_0": rows[-1]["adcs.reaction_wheel.effective_max_speed_rad_s_0"],
                "adcs.reaction_wheel.nominal_damping_nms_0": rows[-1]["adcs.reaction_wheel.nominal_damping_nms_0"],
                "adcs.reaction_wheel.effective_damping_nms_0": rows[-1]["adcs.reaction_wheel.damping_nms_0"],
            },
            "events": {
                "fault_count": len(faults),
                "degradation_count": 1 if degradation else 0,
                "constraint_count": len(constraints),
                "constraint_active_sample_count": constraint_active_sample_count,
                "speed_limit_hit_sample_count": speed_limit_hit_count,
            },
            "trace_rows": len(rows),
        }
        labels = {
            "fault_labels": self._fault_label_rows(task_id, case_id, faults),
            "constraint_labels": self._constraint_label_rows(task_id, case_id, constraints),
            "run_labels": [{"task_id": task_id, "mode": mode, "capability_id": self.capability_id}],
        }
        summary["physics_backend"] = "project_reference"
        summary["model_source"] = "components.reaction_wheel.model"
        return SimulationResult(
            summary=summary, trace_rows=tuple(rows), labels=labels,
            metadata={"capability_id": self.capability_id,
                      "modifiers_applied_by_adapter": True,
                      "physics_backend": "project_reference",
                      "model_source_boundary": {
                          "project_python_reference": ["components.reaction_wheel.model"],
                          "basilisk_physics_executed": False,
                      }},
        )

    def reference_samples(self, spec: Mapping[str, Any], *, continuous: bool = False, command_override=None,
                          injected_faults=()):
        """Advance the reference model one record at a time, preserving wheel state."""
        from components.reaction_wheel.degradation import ReactionWheelDegradation
        from components.reaction_wheel.degradation import apply_reaction_wheel_degradation
        from components.reaction_wheel.model import clamp_motor_torque, momentum_norm_nms, rotational_energy_j, step_wheel_speed
        from components.reaction_wheel.schemas import ReactionWheelDynamicsConfig, ReactionWheelState

        target = spec.get("target") if isinstance(spec.get("target"), Mapping) else {}
        mode = str(target.get("mode") or "nominal")
        sim = spec.get("simulation") if isinstance(spec.get("simulation"), Mapping) else {}
        params = spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else {}
        duration_s = float(sim.get("duration_s", 60.0))
        sample_s = float(sim.get("sample_s", 1.0))
        task_id = str(spec.get("task_id", "reaction_wheel_task"))
        case_id = str((spec.get("metadata") or {}).get("case_id", "case_000")) if isinstance(spec.get("metadata"), Mapping) else "case_000"
        num_wheels = int(params.get("num_wheels", 1))

        base_config = ReactionWheelDynamicsConfig(
            num_wheels=num_wheels,
            wheel_inertia_kg_m2=self._expand_tuple(params.get("wheel_inertia_kg_m2", 0.1), num_wheels, 0.1),
            max_motor_torque_nm=self._expand_tuple(params.get("max_motor_torque_nm", 0.02), num_wheels, 0.02),
            max_speed_rad_s=self._expand_tuple(params.get("max_speed_rad_s", 1000.0), num_wheels, 1000.0),
            damping_nms=self._expand_tuple(params.get("damping_nms", 1.0e-5), num_wheels, 1.0e-5),
            wheel_axes_B=self._default_axes(num_wheels),
        )
        schedule = self._degradation_schedule(spec)
        state = ReactionWheelState(self._expand_tuple(params.get("initial_wheel_speeds_rad_s", 100.0), num_wheels, 100.0))
        faults = self._normalized_faults(spec)
        constraints = self._normalized_constraints(spec)
        torque_profile = self._torque_profile(params, duration_s, sample_s, num_wheels, continuous=continuous)

        def active_faults_at(time_s):
            return self._active_faults(faults, time_s) + self._active_faults(injected_faults, time_s)

        lagged = [0.0] * num_wheels
        last_drive_time = 0.0
        tau = float(params.get("rw_motor_response_time_constant_s", 0))
        deadband = float(params.get("rw_command_deadband_nm", 0))
        electrical_limit = (float(params.get("rw_motor_current_limit_a", 10)) *
                            float(params.get("rw_motor_torque_constant_nm_per_a", .02))
                            if any(k in params for k in ("rw_motor_current_limit_a", "rw_motor_torque_constant_nm_per_a"))
                            else float("inf"))

        def effective_config_and_torque(time_s: float, command: tuple[float, ...], *, interior=None) -> tuple[Any, tuple[float, ...], bool, bool]:
            losses = schedule.values(time_s if interior is None else interior)
            eff = (apply_reaction_wheel_degradation(base_config, ReactionWheelDegradation(**losses))
                   if losses else base_config)
            torque = list(command)
            nonlocal last_drive_time
            for i, request in enumerate(command):
                limit = min(electrical_limit, eff.max_motor_torque_nm[i])
                target = max(-limit, min(limit, request))
                if abs(target) <= deadband:
                    target = 0.0
                alpha = -math.expm1(-(time_s - last_drive_time) / tau) if tau else 1.0
                lagged[i] += alpha * (target - lagged[i])
                torque[i] = lagged[i]
            last_drive_time = time_s
            active_faults = active_faults_at(time_s)
            active_constraints = self._active_faults(constraints, time_s)
            for fault in active_faults:
                idx = self._fault_wheel_index(fault, num_wheels)
                mag = max(0.0, min(1.0, float(fault.get("magnitude", 1.0))))
                ftype = str(fault.get("fault_type", ""))
                if ftype == "rw_jamming":
                    torque[idx] = 0.0
                elif ftype == "rw_motor_failure":
                    options = fault.get("parameters")
                    options = options if isinstance(options, Mapping) else {}
                    ratio = float(options.get("remaining_torque_ratio", 1.0 - mag))
                    torques = list(eff.max_motor_torque_nm)
                    torques[idx] *= max(0.0, min(1.0, ratio))
                    eff = replace(eff, max_motor_torque_nm=tuple(torques))
            for constraint in active_constraints:
                idx = self._fault_wheel_index(constraint, num_wheels)
                mag = max(0.0, min(1.0, float(constraint.get("magnitude", constraint.get("severity", 1.0)) or 0.0)))
                ctype = str(constraint.get("constraint_type") or constraint.get("modifier_type") or "")
                if ctype in {"reaction_wheel_speed_limit", "rw_speed_saturation", "reaction_wheel_saturation"}:
                    params = constraint.get("parameters") if isinstance(constraint.get("parameters"), Mapping) else {}
                    explicit = params.get("max_speed_rad_s")
                    speeds = list(eff.max_speed_rad_s)
                    speeds[idx] = max(0.0, float(explicit)) if explicit is not None else max(0.0, speeds[idx] * (1.0 - 0.5 * mag))
                    eff = replace(eff, max_speed_rad_s=tuple(speeds))
            applied = clamp_motor_torque(tuple(torque), eff)
            return eff, tuple(applied), bool(active_faults), bool(active_constraints)

        def make_row(time_s: float, sample_index: int, command: tuple[float, ...], applied: tuple[float, ...], eff: Any, fault_active: bool, constraint_active: bool) -> dict[str, Any]:
            max_abs_speed = max(abs(float(x)) for x in state.wheel_speeds_rad_s) if state.wheel_speeds_rad_s else 0.0
            row = {
                "task_id": task_id,
                "case_id": case_id,
                "time_s": round(float(time_s), 12),
                "sample_index": sample_index,
                "target_level": "component",
                "target_name": "reaction_wheel",
                "mode": mode,
                "adcs.reaction_wheel.num_wheels": num_wheels,
                "adcs.reaction_wheel.max_abs_speed_rad_s": max_abs_speed,
                "adcs.reaction_wheel.momentum_norm_nms": momentum_norm_nms(state, eff),
                "adcs.reaction_wheel.rotational_energy_j": rotational_energy_j(state, eff),
                "adcs.reaction_wheel.nominal_max_speed_rad_s_0": base_config.max_speed_rad_s[0],
                "adcs.reaction_wheel.effective_max_speed_rad_s_0": eff.max_speed_rad_s[0],
                "adcs.reaction_wheel.nominal_max_torque_nm_0": base_config.max_motor_torque_nm[0],
                "adcs.reaction_wheel.effective_max_torque_nm_0": eff.max_motor_torque_nm[0],
                "adcs.reaction_wheel.nominal_damping_nms_0": base_config.damping_nms[0],
                "adcs.reaction_wheel.damping_nms_0": eff.damping_nms[0],
                "label.health_state": "fault_active" if fault_active else ("degraded" if schedule.values(time_s) else "nominal"),
                "label.degradation_active": bool(schedule.values(time_s)),
                "event.active_degradation_ids": schedule.ids(time_s),
                "label.fault_active": bool(fault_active),
                "event.active_fault_ids": [str(fault["fault_id"]) for fault in active_faults_at(time_s)
                                           if fault.get("fault_id")],
                "label.constraint_active": bool(constraint_active),
                "event.active_constraint_ids": [
                    str(item.get("constraint_id") or item.get("id") or item["constraint_type"])
                    for item in self._active_faults(constraints, time_s)
                ],
            }
            for i in range(min(num_wheels, 4)):
                row[f"adcs.reaction_wheel.speed_rad_s_{i}"] = state.wheel_speeds_rad_s[i]
                row[f"adcs.reaction_wheel.command_torque_nm_{i}"] = command[i]
                row[f"adcs.reaction_wheel.applied_torque_nm_{i}"] = applied[i]
            return row

        def clamp_jammed_wheels(time_s: float) -> None:
            nonlocal state
            jammed = {
                self._fault_wheel_index(fault, num_wheels)
                for fault in active_faults_at(time_s)
                if fault.get("fault_type") == "rw_jamming"
            }
            if jammed:
                state = ReactionWheelState(tuple(
                    0.0 if index in jammed else speed
                    for index, speed in enumerate(state.wheel_speeds_rad_s)
                ))

        initial_command = torque_profile[0] if torque_profile else tuple(0.0 for _ in range(num_wheels))
        if command_override is not None:
            initial_command = command_override(initial_command)
        initial_eff, initial_applied, initial_fault_active, initial_constraint_active = effective_config_and_torque(0.0, initial_command)
        clamp_jammed_wheels(0.0)
        yield make_row(0.0, 0, initial_command, initial_applied, initial_eff, initial_fault_active, initial_constraint_active), False

        t = 0.0
        sample_index = 0
        while continuous or t < duration_s - 1e-12:
            dt = sample_s if continuous else min(sample_s, duration_s - t)
            command = torque_profile[min(sample_index, len(torque_profile) - 1)] if torque_profile else tuple(0.0 for _ in range(num_wheels))
            if command_override is not None:
                command = command_override(command)
            hit_speed_limit = False
            for stop in schedule.stops(t, t + dt):
                eff, applied, _, _ = effective_config_and_torque(t, command, interior=(t + stop) / 2)
                state = step_wheel_speed(state, applied, eff, stop - t, coulomb_nm=params.get("rw_coulomb_friction_nm", 0))
                # Enforce the configured physical speed limit.  Reaching the limit is
                # an operational constraint activation, not a hardware fault.
                state = ReactionWheelState(tuple(
                    max(-eff.max_speed_rad_s[i], min(eff.max_speed_rad_s[i], state.wheel_speeds_rad_s[i]))
                    for i in range(num_wheels)
                ))
                hit_speed_limit |= any(abs(state.wheel_speeds_rad_s[i]) >= 0.999 * max(eff.max_speed_rad_s[i], 1e-15) for i in range(num_wheels))
                t = stop
            sample_index += 1
            next_command = torque_profile[min(sample_index, len(torque_profile) - 1)] if torque_profile else command
            if command_override is not None:
                next_command = command_override(next_command)
            next_eff, next_applied, next_fault_active, next_constraint_active = effective_config_and_torque(t, next_command)
            clamp_jammed_wheels(t)
            yield make_row(t, sample_index, next_command, next_applied, next_eff, next_fault_active, next_constraint_active), hit_speed_limit

    def generate_python(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> str:
        payload = json.dumps(dict(spec), indent=2, ensure_ascii=False, sort_keys=False)
        return f'''#!/usr/bin/env python3
"""Generated component.reaction_wheel.v1 capability script.

This deterministic script executes the explicit ReactionWheelAdapter and does
not call legacy demo runner functions.
"""

import json
from pathlib import Path

from sat_sim.adapters.component_reaction_wheel import ReactionWheelAdapter
from sat_sim.dataset_writer import write_task_dataset
from sat_sim.task_compiler import compile_task_spec

TASK_SPEC = json.loads({payload!r})


def main() -> int:
    adapter = ReactionWheelAdapter()
    issues = adapter.validate(TASK_SPEC)
    errors = [i for i in issues if i.severity == "error"]
    if errors:
        raise SystemExit("; ".join(f"{{i.path}}: {{i.message}}" for i in errors))
    result = adapter.run(TASK_SPEC)
    compiled = compile_task_spec(TASK_SPEC, validate=True)
    output_root = Path(TASK_SPEC.get("outputs", {{}}).get("output_root", TASK_SPEC.get("task_id", "reaction_wheel_capability_output")))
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
        from sat_sim.outputs.standard_fields import REACTION_WHEEL_TRACE_SCHEMA
        return {"trace": REACTION_WHEEL_TRACE_SCHEMA}

    @staticmethod
    def _normalized_faults(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Accept legacy top-level faults and canonical modifier-delivered faults.

        The workbench stores canonical events under ``modifiers.faults``.  The
        component adapter owns the physical response, so it normalizes those
        events before validation and propagation instead of leaving them to the
        generic post-processing modifier layer.
        """
        out = [dict(item) for item in (spec.get("faults") or []) if isinstance(item, Mapping)]
        modifiers = spec.get("modifiers") if isinstance(spec.get("modifiers"), Mapping) else {}
        for item in modifiers.get("faults", []) or []:
            if not isinstance(item, Mapping):
                continue
            payload = dict(item)
            payload.setdefault("fault_id", payload.get("modifier_id"))
            payload.setdefault("fault_type", payload.get("type") or payload.get("effect"))
            payload.setdefault("magnitude", payload.get("severity", 1.0))
            payload.setdefault("target_type", "reaction_wheel")
            out.append(payload)
        return out

    @staticmethod
    def _normalized_constraints(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
        modifiers = spec.get("modifiers") if isinstance(spec.get("modifiers"), Mapping) else {}
        out: list[dict[str, Any]] = []
        for item in modifiers.get("constraints", []) or []:
            if not isinstance(item, Mapping):
                continue
            payload = dict(item)
            payload.setdefault("constraint_id", payload.get("modifier_id"))
            payload.setdefault("constraint_type", payload.get("type") or payload.get("effect"))
            payload.setdefault("magnitude", payload.get("severity", 1.0))
            payload.setdefault("target_type", "reaction_wheel")
            out.append(payload)
        return out

    @staticmethod
    def _rw_degradation_payload(spec: Mapping[str, Any]) -> dict[str, Any]:
        return ReactionWheelAdapter._degradation_schedule(spec).values()

    @staticmethod
    def _degradation_schedule(spec):
        def friction_pct(event):
            # Named percentage fields use 0..100, generic severity uses 0..1.
            if "value_pct" in event.parameters or "friction_increase_pct" in event.parameters:
                return min(100., max(0., effect_parameter(event, "value_pct", "friction_increase_pct", default=0.)))
            return 100. * min(1., max(0., effect_parameter(event, default=1.)))

        return DegradationSchedule(spec, "adcs", "reaction_wheel", {
            "friction_increase_pct": friction_pct,
            "bearing_wear_factor": lambda e: min(1.0, max(0.0, effect_parameter(e, "factor", "bearing_wear_factor", default=1.0))),
        })

    @staticmethod
    def _numeric_or_numeric_sequence(value: Any, *, positive: bool = False, nonnegative: bool = False) -> bool:
        values: list[Any]
        if isinstance(value, list):
            values = value
        else:
            values = [value]
        if not values:
            return False
        for item in values:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                return False
            if positive and float(item) <= 0:
                return False
            if nonnegative and float(item) < 0:
                return False
        return True

    @staticmethod
    def _expand_tuple(value: Any, count: int, default: float) -> tuple[float, ...]:
        if isinstance(value, list):
            raw = [float(x) for x in value]
        elif isinstance(value, tuple):
            raw = [float(x) for x in value]
        else:
            raw = [float(value)] if value is not None else [float(default)]
        if not raw:
            raw = [float(default)]
        if len(raw) >= count:
            return tuple(raw[:count])
        return tuple(raw + [raw[-1]] * (count - len(raw)))

    @staticmethod
    def _default_axes(count: int) -> tuple[tuple[float, float, float], ...]:
        base = [(1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (0.577350269, 0.577350269, 0.577350269)]
        while len(base) < count:
            base.append((1.0, 0.0, 0.0))
        return tuple(base[:count])

    @classmethod
    def _vector(cls, value: Any, count: int, default: float) -> tuple[float, ...]:
        return cls._expand_tuple(value, count, default)

    @classmethod
    def _torque_profile(cls, params: Mapping[str, Any], duration_s: float, sample_s: float, count: int, *, continuous: bool = False) -> list[tuple[float, ...]]:
        n_steps = max(1, int(math.ceil(duration_s / sample_s)))
        raw_profile = params.get("torque_profile_nm")
        if isinstance(raw_profile, list) and raw_profile:
            profile = [cls._vector(item, count, 0.0) for item in raw_profile]
        else:
            profile = [cls._vector(params.get("command_torque_nm", 0.01), count, 0.01)]
        if continuous:
            return profile
        return profile[:n_steps]

    @staticmethod
    def _fault_active(fault: Mapping[str, Any], time_s: float) -> bool:
        onset = float(fault.get("onset_time_s", 0.0))
        duration = float(fault.get("duration_s", -1.0))
        if time_s < onset:
            return False
        if duration == -1.0:
            return True
        return time_s < onset + duration

    @classmethod
    def _active_faults(cls, faults: Sequence[Mapping[str, Any]], time_s: float) -> list[Mapping[str, Any]]:
        return [fault for fault in faults if cls._fault_active(fault, time_s)]

    @staticmethod
    def _fault_wheel_index(fault: Mapping[str, Any], count: int) -> int:
        parameters = fault.get("parameters")
        if isinstance(parameters, Mapping) and parameters.get("wheel_index") is not None:
            return max(0, min(count - 1, int(parameters["wheel_index"])))
        text = str(fault.get("target") or fault.get("target_id") or "rw_0")
        idx = 0
        for token in reversed(text.replace("-", "_").split("_")):
            if token.isdigit():
                idx = int(token)
                break
        return max(0, min(count - 1, idx))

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
                "target": fault.get("target", "rw_0"),
                "target_type": fault.get("target_type", "reaction_wheel"),
                "event_type": "fault",
                "fault_type": fault.get("fault_type"),
                "degradation_type": None,
                "onset_time_s": onset,
                "end_time_s": None if duration == -1.0 else onset + duration,
                "magnitude": fault.get("magnitude"),
                "label": fault.get("label") or f"adcs.reaction_wheel.{fault.get('fault_type')}",
            })
        return rows

    @staticmethod
    def _constraint_label_rows(task_id: str, case_id: str, constraints: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in constraints:
            onset = float(item.get("onset_time_s", 0.0))
            duration = float(item.get("duration_s", -1.0))
            rows.append({
                "event_id": item.get("constraint_id") or f"constraint_{len(rows)}",
                "task_id": task_id,
                "case_id": case_id,
                "target": item.get("target", "rw_0"),
                "target_type": item.get("target_type", "reaction_wheel"),
                "event_type": "constraint",
                "fault_type": None,
                "degradation_type": None,
                "constraint_type": item.get("constraint_type"),
                "onset_time_s": onset,
                "end_time_s": None if duration == -1.0 else onset + duration,
                "magnitude": item.get("magnitude"),
                "label": item.get("label") or "反作用轮达到速度限制",
            })
        return rows


__all__ = ["ReactionWheelAdapter"]
