"""Unified Basilisk runtime for ADCS and whole-spacecraft coupling.

The runtime mixes official Basilisk modules with project-owned ``SysModel``
modules in one Process/Task.  It intentionally excludes external co-simulation
solvers and curve-only proxies.
"""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from operator import attrgetter
from dataclasses import dataclass, replace
from typing import Any, Mapping

import numpy as np

from sat_sim.adapter_base import SimulationResult
from sat_sim.interactive.runtime import CommandExecutionRejected
from sat_sim.orbit.osculating import osculating_orbit_fields
from sat_sim.task_validator import ValidationIssue
from sat_sim.fault_environment import BSKRLStyleFaultAdapter
from integration.resource_feedback import (
    DownlinkAntennaStatusAdapter,
    PayloadActivityStatusAdapter,
    InputReadStatus,
    ThrusterActivityStatusAdapter,
)

from .event_manager import parse_bsk_events
from .installed_thrusters import THRUSTER_EFFECTS, make_thruster_effects, validate_thruster_event
from .installed_drives import BAR_EFFECTS, CMG_EFFECTS, DRIVE_EFFECTS, validate_drive_event
from .types import BSKEventSpec

ADCS_UNIFIED_CAPABILITY_ID = "subsystem.adcs_unified_native.v1"
WHOLE_UNIFIED_CAPABILITY_ID = "whole_spacecraft.unified_native.v1"

SENSOR_UNIT_EFFECTS = {
    "adcs_imu_unit_loss": ("installed_imus", "惯性测量单元"),
    "adcs_star_unit_dropout": ("installed_star_trackers", "星敏感器"),
}


def validate_sensor_event(event: BSKEventSpec, values: Mapping[str, Any]) -> None:
    if event.effect not in SENSOR_UNIT_EFFECTS:
        return
    key, name = SENSOR_UNIT_EFFECTS[event.effect]
    count = values.get(key, 1)
    unit = event.parameters.get("unit")
    if event.category != "fault":
        raise ValueError(f"{name}信号中断须作为故障注入")
    if type(count) is not int or count not in (1, 2):
        raise ValueError(f"{name}装机数量无效或未装机")
    if type(unit) is not int or not 1 <= unit <= count:
        raise ValueError(f"{name}编号须为 1 至 {count} 的整数，超出装机范围")


ADCS_NATIVE_EVENT_EFFECTS = {
    *SENSOR_UNIT_EFFECTS,
    *DRIVE_EFFECTS,
    "rw_jamming", "adcs_rw_jamming", "rw_motor_failure", "adcs_rw_motor_failure",
    "gyro_bias_step", "gyro_noise_increase", "rw_friction_degradation", "adcs_rw_torque_authority_loss",
    "reaction_wheel_speed_limit", "adcs_reaction_wheel_speed_limit",
    "adcs_star_tracker_signal_loss", "adcs_star_tracker_bias_drift", "adcs_star_tracker_accuracy_loss",
    "adcs_star_tracker_fov_obstruction", "adcs_star_tracker_stuck_at_last", "adcs_star_tracker_blinding",
    "adcs_star_tracker_dropout", "adcs_star_tracker_misalignment",
    "adcs_sun_sensor_signal_loss", "adcs_sun_sensor_bias_drift", "adcs_sun_sensor_noise_increase",
    "adcs_sun_sensor_saturation", "adcs_sun_sensor_eclipse_blindness", "adcs_sun_sensor_false_eclipse",
    "adcs_sun_sensor_cell_failure", "adcs_sun_sensor_contamination",
    "adcs_imu_signal_loss", "adcs_imu_gyro_bias_drift", "adcs_imu_accel_bias_drift",
    "adcs_imu_gyro_noise_increase", "adcs_imu_accel_noise_increase", "adcs_imu_stuck_at_zero",
    "adcs_imu_axis_dropout", "adcs_imu_noise_burst", "adcs_rw_speed_sensor_fault",
    "adcs_sensor_failure", "adcs_control_loop_failure", "adcs_actuator_failure",
}
WHOLE_NATIVE_EVENT_EFFECTS = ADCS_NATIVE_EVENT_EFFECTS | {
    *THRUSTER_EFFECTS,
    "payload_instrument_off", "comm_data_downlink_link_loss",
    "eps_battery_capacity_loss", "eps_branch_trip", "thermal_radiator_rejection_loss",
    "solar_panel_efficiency_loss", "power_safe_mode_threshold",
    "propulsion_thruster_ignition_failure", "propulsion_burn_impulse_loss",
}

# Keep validation and script export independent from an installed Basilisk
# runtime.  The implementation classes are imported lazily inside
# ``UnifiedNativeRuntime.run`` after the runtime gate has been crossed.
RW_COMMAND_EVENT_EFFECTS = {
    "rw_jamming", "adcs_rw_jamming", "rw_motor_failure", "adcs_rw_motor_failure",
    "rw_friction_degradation", "adcs_rw_torque_authority_loss", "reaction_wheel_speed_limit",
    "adcs_reaction_wheel_speed_limit",
    "adcs_actuator_failure", "adcs_control_loop_failure",
}


def validate_branch_trip(event: BSKEventSpec) -> None:
    if event.effect != "eps_branch_trip":
        return
    from components.pdu.recovery import BRANCHES

    # The unified graph always installs the wheel drives, instrument,
    # transmitter and heater loops. An idle device still has a trip-able feed.
    if event.parameters.get("branch") not in BRANCHES:
        raise ValueError("跳闸支路须为姿控、加热器、通信或载荷")


def _validate_wheel_target(event: BSKEventSpec, wheel_count: int) -> None:
    value = event.parameters.get("wheel_index", 0)
    message = f"wheel_index must be an integer between 0 and {wheel_count - 1}"
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(message)
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(message)
    try:
        index = int(value)
    except ValueError as exc:
        raise ValueError(message) from exc
    if not 0 <= index < wheel_count:
        raise ValueError(message)


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _parameter_values(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Return user parameters from canonical/direct or flattened runtime form."""
    parameters = _mapping(spec.get("parameters"))
    nested = _mapping(parameters.get("values"))
    return nested if nested else parameters


def _value(spec: Mapping[str, Any], key: str, default: Any) -> Any:
    return _parameter_values(spec).get(key, default)


def _sim_number(spec: Mapping[str, Any], key: str, default: float) -> float:
    simulation = _mapping(spec.get("simulation"))
    if key == "step_s":
        raw = simulation.get(key, _mapping(simulation.get("solver")).get(key, default))
    else:
        raw = simulation.get(key, default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _pointing_error_deg(sigma: Any) -> float:
    norm = math.sqrt(sum(float(x) ** 2 for x in list(sigma)[:3]))
    return 4.0 * math.degrees(math.atan(norm))


def _norm3(values: Any) -> float:
    return math.sqrt(sum(float(x) ** 2 for x in list(values)[:3]))


def _reaction_wheel_axes(configuration: str) -> tuple[tuple[float, float, float], ...]:
    """Return the selected, non-duplicated actuator architecture."""
    from .rw_geometry import standard_rw_axes
    return standard_rw_axes(configuration)



def _bridge_health_payload(bridge: Any) -> dict[str, Any]:
    """Summarise message health and directional activity-to-power evidence.

    A bridge is not considered evidenced merely because it produced finite,
    non-negative values.  The summary distinguishes successful message reads,
    initialization-only NOT_READY samples, runtime read errors, actual stimulus
    and whether the output direction is physically consistent with the input.
    """
    trace = list(getattr(bridge, "trace", ()))
    errors = [row for row in trace if getattr(row, "input_status", None) == InputReadStatus.ERROR]
    not_ready = [row for row in trace if getattr(row, "input_status", None) == InputReadStatus.NOT_READY]
    valid = [row for row in trace if getattr(row, "input_status", None) == InputReadStatus.VALID]
    powers = [float(getattr(row, "electrical_power_w", 0.0)) for row in valid]
    activities = [float(getattr(row, "activity", 0.0)) for row in valid]
    enabled_values = [bool(getattr(row, "enabled", False)) for row in valid]
    power_span = (max(powers) - min(powers)) if powers else 0.0
    activity_span = (max(activities) - min(activities)) if activities else 0.0
    tolerance_w = 1.0e-9
    directional_violations: list[dict[str, Any]] = []
    for row in valid:
        enabled = bool(getattr(row, "enabled", False))
        activity = max(0.0, float(getattr(row, "activity", 0.0)))
        power = max(0.0, float(getattr(row, "electrical_power_w", 0.0)))
        # Disabled equipment must never create an electrical load.  Enabled
        # activity above numerical noise must create a positive load.
        if not enabled and power > tolerance_w:
            directional_violations.append({"time_ns": int(getattr(row, "time_ns", 0)), "reason": "disabled_with_positive_power", "power_w": power})
        elif enabled and activity > 1.0e-9 and power <= tolerance_w:
            directional_violations.append({"time_ns": int(getattr(row, "time_ns", 0)), "reason": "active_with_zero_power", "activity": activity})
    positive_activity_count = sum(1 for value in activities if value > 1.0e-9)
    positive_power_count = sum(1 for value in powers if value > tolerance_w)
    stimulus_observed = bool(
        positive_activity_count
        or power_span > tolerance_w
        or activity_span > 1.0e-9
        or len(set(enabled_values)) > 1
    )
    return {
        "status": "FAIL" if errors or directional_violations else ("PASS" if valid else "NOT_READY"),
        "sample_count": len(trace),
        "valid_sample_count": len(valid),
        "not_ready_sample_count": len(not_ready),
        "error_count": len(errors),
        "errors": [str(getattr(row, "error", "message read error")) for row in errors[:10]],
        "power_min_w": min(powers) if powers else 0.0,
        "power_max_w": max(powers) if powers else 0.0,
        "power_span_w": power_span,
        "activity_min": min(activities) if activities else 0.0,
        "activity_max": max(activities) if activities else 0.0,
        "activity_span": activity_span,
        "positive_activity_sample_count": positive_activity_count,
        "positive_power_sample_count": positive_power_count,
        "enabled_transition_observed": len(set(enabled_values)) > 1,
        "stimulus_observed": stimulus_observed,
        "directional_response_pass": not directional_violations,
        "directional_violation_count": len(directional_violations),
        "directional_violations": directional_violations[:10],
    }


def _native_payload_power_health(
    rows: list[dict[str, Any]],
    *,
    active_power_w: float,
    adapter_trace: list[Any] | tuple[Any, ...] = (),
) -> dict[str, Any]:
    """Verify native Payload SimplePowerSink follows actual instrument activity and PDU permission."""
    tolerance_w = 1.0e-6
    errors: list[str] = []
    violations: list[dict[str, Any]] = []
    for sample in adapter_trace:
        sample_time_s = float(getattr(sample, "time_ns", 0)) * 1.0e-9
        status = getattr(sample, "input_status", None)
        if sample_time_s > 0.0 and status in {InputReadStatus.ERROR, InputReadStatus.NOT_READY}:
            errors.append(f"PAYLOAD_ACTIVITY_ADAPTER_INPUT_INVALID:t={sample_time_s:.9g}:{getattr(sample, 'error', None) or status}")
    powers: list[float] = []
    rates: list[float] = []
    pdu_states: list[bool] = []
    for row in rows:
        power = max(0.0, float(row.get("eps.loads.payload_power_w", 0.0)))
        rate = max(0.0, float(row.get("payload.generated_bps", 0.0)))
        pdu_enabled = bool(int(row.get("eps.pdu.payload_enabled", 0)))
        active = bool(pdu_enabled and rate > 0.0)
        powers.append(power)
        rates.append(rate)
        pdu_states.append(pdu_enabled)
        expected = float(row.get("payload.observation_expected_power_w", active_power_w if active else 0.))
        if abs(power - expected) > tolerance_w:
            violations.append({"time_s": float(row.get("time_s", 0.0)), "reason": "payload_power_does_not_match_instrument_and_pdu_state", "expected_power_w": expected, "actual_power_w": power, "pdu_enabled": pdu_enabled, "generated_rate_bps": rate})
    positive_activity_count = sum(1 for value in rates if value > 1.0e-9)
    positive_power_count = sum(1 for value in powers if value > tolerance_w)
    power_span = max(powers, default=0.0) - min(powers, default=0.0)
    stimulus_observed = bool(positive_activity_count or power_span > tolerance_w)
    return {
        "status": "FAIL" if errors or violations else ("PASS" if rows else "NOT_READY"),
        "sample_count": len(rows),
        "valid_sample_count": len(rows),
        "not_ready_sample_count": sum(1 for sample in adapter_trace if getattr(sample, "input_status", None) == InputReadStatus.NOT_READY),
        "error_count": len(errors),
        "errors": errors[:10],
        "power_min_w": min(powers, default=0.0),
        "power_max_w": max(powers, default=0.0),
        "power_span_w": power_span,
        "activity_min": min(rates, default=0.0),
        "activity_max": max(rates, default=0.0),
        "activity_span": max(rates, default=0.0) - min(rates, default=0.0),
        "positive_activity_sample_count": positive_activity_count,
        "positive_power_sample_count": positive_power_count,
        "enabled_transition_observed": len(set(pdu_states)) > 1,
        "stimulus_observed": stimulus_observed,
        "directional_response_pass": not violations,
        "directional_violation_count": len(violations),
        "directional_violations": violations[:10],
        "source": "Basilisk.simulation.simplePowerSink.SimplePowerSink",
        "input_source": "simpleInstrument.nodeDataOutMsg + project_eps_pdu.payloadStatusOutMsg",
    }

def _native_propulsion_power_health(
    rows: list[dict[str, Any]],
    *,
    active_power_per_thruster_w: float,
    adapters: tuple[Any, ...],
) -> dict[str, Any]:
    """Audit actual per-thruster activity against official electrical recorders."""
    tolerance_w = 1.0e-6
    errors: list[str] = []
    not_ready_count = 0
    error_count = 0
    for index, adapter in enumerate(adapters):
        not_ready_count += adapter.not_ready_sample_count
        error_count += adapter.input_error_count
        errors.extend(f"THRUSTER_ACTIVITY_INPUT_INVALID:thruster={index}:{error}" for error in adapter.input_errors)
    powers: list[float] = []
    counts: list[int] = []
    violations: list[dict[str, Any]] = []
    for row in rows:
        active_count = 0
        component_sum = 0.0
        for index in range(len(adapters)):
            factor = float(row[f"propulsion.thrust_factor_{index}"])
            actual = float(row[f"propulsion.electrical_power_w_{index}"])
            valid = math.isfinite(factor) and 0.0 <= factor <= 1.0
            active = bool(valid and factor > 0.0)
            expected = active_power_per_thruster_w if active else 0.0
            active_count += int(active)
            component_sum += actual
            if not valid or not math.isfinite(actual) or abs(actual - expected) > tolerance_w:
                violations.append({"time_s": row["time_s"], "thruster_index": index,
                                   "reason": "propulsion_power_does_not_match_actual_activity",
                                   "expected_power_w": expected, "actual_power_w": actual})
        total = float(row["propulsion.electrical_power_w"])
        if not math.isfinite(total) or abs(total - component_sum) > tolerance_w:
            violations.append({"time_s": row["time_s"], "reason": "propulsion_power_sum_mismatch"})
        powers.append(total)
        counts.append(active_count)
    return {
        "status": "FAIL" if error_count or violations else ("PASS" if rows else "NOT_READY"),
        "sample_count": len(rows), "valid_sample_count": len(rows),
        "not_ready_sample_count": not_ready_count,
        "error_count": error_count, "errors": errors[:10],
        "power_min_w": min(powers, default=0.0), "power_max_w": max(powers, default=0.0),
        "power_span_w": max(powers, default=0.0) - min(powers, default=0.0),
        "activity_min": min(counts, default=0), "activity_max": max(counts, default=0),
        "activity_span": max(counts, default=0) - min(counts, default=0),
        "positive_activity_sample_count": sum(count > 0 for count in counts),
        "positive_power_sample_count": sum(power > tolerance_w for power in powers),
        "enabled_transition_observed": len(set(counts)) > 1,
        "stimulus_observed": any(count > 0 for count in counts) and any(power > tolerance_w for power in powers),
        "directional_response_pass": not violations,
        "directional_violation_count": len(violations), "directional_violations": violations[:10],
        "source": "Basilisk.simulation.simplePowerSink.SimplePowerSink",
        "input_source": "thrusterDynamicEffector.thrusterOutMsgs[].thrustFactor",
        "evidence_sampling": "native_dynamics_tick_independent_of_export_cadence",
    }


def _propulsion_health_rows(recorder_map: Mapping[str, Any], thruster_count: int, require_positive_thrust=False) -> list[dict[str, Any]]:
    """Read per-tick official evidence, including short burns between export samples."""
    if not thruster_count:
        return []
    times = np.asarray(recorder_map["propulsion_health_power_0"].times())
    factors: list[np.ndarray] = []
    powers: list[np.ndarray] = []
    for index in range(thruster_count):
        power_rec = recorder_map[f"propulsion_health_power_{index}"]
        state_rec = recorder_map[f"propulsion_health_state_{index}"]
        if not np.array_equal(times, power_rec.times()) or not np.array_equal(times, state_rec.times()):
            raise RuntimeError("NATIVE_PROPULSION_HEALTH_RECORDERS_MISALIGNED")
        factor = np.asarray(state_rec.thrustFactor)
        if require_positive_thrust:
            factor = np.where(np.asarray(state_rec.thrustForce) > 0., factor, 0.)
        factors.append(factor)
        powers.append(-np.asarray(power_rec.netPower))
    rows = []
    for sample_index, time_ns in enumerate(times):
        row = {"time_s": float(time_ns) * 1.0e-9}
        for index in range(thruster_count):
            row[f"propulsion.thrust_factor_{index}"] = float(factors[index][sample_index])
            row[f"propulsion.electrical_power_w_{index}"] = float(powers[index][sample_index])
        row["propulsion.electrical_power_w"] = sum(float(power[sample_index]) for power in powers)
        rows.append(row)
    return rows


def _merge_propulsion_power_health(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """Fold completed native segments into constant-size lifetime evidence."""
    if previous is None:
        return current
    result = dict(current)
    for key in ("sample_count", "valid_sample_count", "positive_activity_sample_count",
                "positive_power_sample_count", "directional_violation_count"):
        result[key] += previous[key]
    for prefix in ("power", "activity"):
        suffix = "_w" if prefix == "power" else ""
        low, high = f"{prefix}_min{suffix}", f"{prefix}_max{suffix}"
        result[low] = min(previous[low], current[low]) if current["sample_count"] else previous[low]
        result[high] = max(previous[high], current[high]) if current["sample_count"] else previous[high]
        result[f"{prefix}_span{suffix}"] = result[high] - result[low]
    result["directional_violations"] = (previous["directional_violations"] + current["directional_violations"])[:10]
    result["directional_response_pass"] = not result["directional_violation_count"]
    result["enabled_transition_observed"] = result["activity_span"] > 0
    result["stimulus_observed"] = previous["stimulus_observed"] or current["stimulus_observed"]
    # Adapter diagnostics are already cumulative and bounded; do not count
    # the same earlier error again on each subsequent native segment.
    result["status"] = (
        "FAIL" if result["error_count"] or result["directional_violation_count"]
        else "PASS" if result["sample_count"] else "NOT_READY"
    )
    return result


def _native_heater_power_health(
    rows: list[dict[str, Any]],
    *,
    heater_names: tuple[str, ...],
    pdu_status_recorder: Any | None = None,
) -> dict[str, Any]:
    """Audit PDU permission against actual ThermalHeater electrical output recorders."""
    tolerance_w = 1.0e-6
    powers: list[float] = []
    pdu_states: list[bool] = []
    violations: list[dict[str, Any]] = []
    for row in rows:
        pdu_enabled = bool(int(row.get("eps.pdu.heater_enabled", 0)))
        actual = max(0.0, float(row.get("eps.loads.heater_power_w", 0.0)))
        component_sum = sum(
            max(0.0, float(row.get(f"eps.loads.{name}_thermostat_power_w", 0.0)))
            for name in heater_names
        )
        powers.append(actual)
        pdu_states.append(pdu_enabled)
        if abs(actual - component_sum) > tolerance_w:
            violations.append({
                "time_s": float(row.get("time_s", 0.0)),
                "reason": "heater_total_does_not_match_native_thermal_heater_outputs",
                "reported_power_w": actual,
                "component_power_sum_w": component_sum,
            })
        if not pdu_enabled and actual > tolerance_w:
            violations.append({
                "time_s": float(row.get("time_s", 0.0)),
                "reason": "pdu_disabled_with_positive_native_heater_power",
                "actual_power_w": actual,
            })
    positive_power_count = sum(1 for value in powers if value > tolerance_w)
    power_span = max(powers, default=0.0) - min(powers, default=0.0)
    if pdu_status_recorder is not None:
        pdu_states = [bool(int(value)) for value in pdu_status_recorder.deviceStatus]
    pdu_transition_observed = len(set(pdu_states)) > 1
    # A PDU bit changing while the thermostats are already off is not an
    # observed electrical feedback response. Require real heater draw and
    # a changing load before claiming the PDU-to-power edge was exercised.
    power_response_transition = bool(
        pdu_transition_observed and positive_power_count > 0 and power_span > tolerance_w
    )
    status = "NOT_READY" if not rows or not heater_names else ("FAIL" if violations else "PASS")
    return {
        "status": status,
        "sample_count": len(rows),
        "valid_sample_count": len(rows),
        "not_ready_sample_count": 0,
        "error_count": 0,
        "errors": [],
        "power_min_w": min(powers, default=0.0),
        "power_max_w": max(powers, default=0.0),
        "power_span_w": power_span,
        "activity_min": min(powers, default=0.0),
        "activity_max": max(powers, default=0.0),
        "activity_span": power_span,
        "positive_activity_sample_count": positive_power_count,
        "positive_power_sample_count": positive_power_count,
        "enabled_transition_observed": power_response_transition,
        "pdu_state_transition_observed": pdu_transition_observed,
        "stimulus_observed": bool(positive_power_count),
        "directional_response_pass": not violations,
        "directional_violation_count": len(violations),
        "directional_violations": violations[:10],
        "source": "ThermalHeater.electricalPowerOutMsg",

        "input_source": "project_eps_pdu.heaterStatusOutMsg -> ThermalHeater.enableInMsg",

        "heater_names": list(heater_names),
    }

def _native_comm_antenna_power_health(
    rows: list[dict[str, Any]], *,
    base_power_w: float,
    tx_power_w: float,
    adapter_trace: list[Any] | tuple[Any, ...] = (),
) -> dict[str, Any]:
    """Verify native Comm power follows PDU, RF attempt and physical antenna state."""
    tolerance_w = 1.0e-6
    expected_nominal_tx_power_w = float(base_power_w) + float(tx_power_w)
    powers: list[float] = []
    antenna_tx_powers: list[float] = []
    tx_count = 0
    idle_count = 0
    runtime_pdu_states: list[bool] = []
    runtime_tx_states: list[bool] = []
    errors: list[str] = []
    violations: list[dict[str, Any]] = []

    def _adapter_sample_at(time_s: float):
        if not adapter_trace:
            return None
        return min(
            adapter_trace,
            key=lambda sample: abs(float(getattr(sample, "time_ns", 0)) * 1.0e-9 - time_s),
        )

    for sample in adapter_trace:
        sample_time_s = float(getattr(sample, "time_ns", 0)) * 1.0e-9
        sample_status = getattr(sample, "input_status", None)
        if sample_time_s > 0.0 and sample_status in {
            InputReadStatus.ERROR, InputReadStatus.NOT_READY,
        }:
            errors.append(
                f"COMM_ANTENNA_ADAPTER_INPUT_INVALID:t={sample_time_s:.9g}:"
                f"{getattr(sample, 'error', None) or sample_status}"
            )

    for row in rows:
        try:
            time_s = float(row.get("time_s", 0.0))
            actual = float(row["eps.loads.comm_power_w"])
            pdu_enabled = bool(int(row["eps.pdu.comm_enabled"]))
            link_active = bool(int(row["comm.active"]))
            attempted = float(row["comm.attempted_rate_bps"])
            tx_enabled = bool(int(row["comm.tx_enabled"]))
            idle_enabled = bool(int(row["comm.idle_enabled"]))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            errors.append(f"COMM_ANTENNA_POWER_TELEMETRY_INVALID:{type(exc).__name__}:{exc}")
            continue
        if (
            not math.isfinite(time_s)
            or not math.isfinite(actual)
            or not math.isfinite(attempted)
            or actual < -tolerance_w
            or attempted < 0.0
        ):
            errors.append("COMM_ANTENNA_POWER_TELEMETRY_NON_FINITE_OR_NEGATIVE")
            continue

        # t=0 is a reset/scheduler barrier, not a physical power sample.
        if time_s <= 0.0:
            continue

        adapter_sample = _adapter_sample_at(time_s)
        if adapter_sample is None:
            errors.append(f"COMM_ANTENNA_ADAPTER_SAMPLE_MISSING:t={time_s:.9g}")
            continue
        adapter_status = getattr(adapter_sample, "input_status", None)
        antenna_state = int(getattr(adapter_sample, "antenna_state", 0))
        antenna_tx_power = float(getattr(adapter_sample, "antenna_tx_power_w", 0.0))
        if adapter_status is not InputReadStatus.VALID:
            errors.append(
                f"COMM_ANTENNA_ADAPTER_SAMPLE_INVALID:t={time_s:.9g}:"
                f"{getattr(adapter_sample, 'error', None) or adapter_status}"
            )
            continue
        if not math.isfinite(antenna_tx_power) or antenna_tx_power < 0.0:
            errors.append("COMM_ANTENNA_RF_POWER_NON_FINITE_OR_NEGATIVE")
            continue

        expected_tx = bool(
            pdu_enabled and link_active and attempted > 0.0
            and antenna_state in (2, 3) and antenna_tx_power > 0.0
        )
        expected_idle = bool(pdu_enabled and not expected_tx)
        expected_power = (
            float(base_power_w) + antenna_tx_power
            if expected_tx else 0.0
        )
        powers.append(actual)
        antenna_tx_powers.append(antenna_tx_power)
        tx_count += int(tx_enabled)
        idle_count += int(idle_enabled)
        runtime_pdu_states.append(pdu_enabled)
        runtime_tx_states.append(tx_enabled)

        if tx_enabled is not expected_tx:
            violations.append({
                "time_s": time_s,
                "reason": "tx_status_mismatch",
                "expected": expected_tx,
                "actual": tx_enabled,
                "antenna_state": antenna_state,
                "antenna_tx_power_w": antenna_tx_power,
            })
        if idle_enabled is not expected_idle:
            violations.append({
                "time_s": time_s,
                "reason": "idle_status_mismatch",
                "expected": expected_idle,
                "actual": idle_enabled,
            })
        if abs(actual - expected_power) > tolerance_w:
            violations.append({
                "time_s": time_s,
                "reason": "native_antenna_power_mismatch",
                "expected_power_w": expected_power,
                "actual_power_w": actual,
            })

    directional_pass = bool(powers) and not errors and not violations
    return {
        "status": "FAIL" if errors or violations else ("PASS" if powers else "NOT_READY"),
        "sample_count": len(rows),
        "valid_sample_count": len(powers),
        "error_count": len(errors),
        "errors": errors[:10],
        "violation_count": len(violations),
        "violations": violations[:10],
        "directional_violation_count": len(violations),
        "directional_violations": violations[:10],
        "directional_response_pass": directional_pass,
        "enabled_transition_observed": len(set(runtime_pdu_states)) > 1,
        "stimulus_observed": any(runtime_tx_states),
        "pdu_enabled_sample_count": sum(runtime_pdu_states),
        "pdu_disabled_sample_count": len(runtime_pdu_states) - sum(runtime_pdu_states),
        "tx_enabled_sample_count": tx_count,
        "idle_enabled_sample_count": idle_count,
        "power_min_w": min(powers) if powers else 0.0,
        "power_max_w": max(powers) if powers else 0.0,
        "antenna_tx_power_min_w": min(antenna_tx_powers) if antenna_tx_powers else 0.0,
        "antenna_tx_power_max_w": max(antenna_tx_powers) if antenna_tx_powers else 0.0,
        "expected_tx_power_w": expected_nominal_tx_power_w,
        "base_power_w": float(base_power_w),
        "antenna_tx_power_w": float(tx_power_w),
        "tx_enable_condition": "pdu_comm_enabled && linkActive && attemptedDataRate > 0 && physical_antenna_state in {TX,RXTX} && P_Tx > 0",
        "source": "Basilisk.simulation.antennaPower.AntennaPower",
        "antenna_input": "DownlinkAntennaStatusAdapter.antennaPowerOutMsg",
        "antenna_source": "SimpleAntenna.antennaOutMsg",
        "base_power_node": "Basilisk.simulation.simplePowerSink.SimplePowerSink",
        "status_adapter": "DownlinkAntennaStatusAdapter",
    }

def _native_adcs_power_health(rows: list[dict[str, Any]], cfg: "UnifiedRuntimeConfig") -> dict[str, Any]:
    """Audit official ReactionWheelPower outputs against actual RW state telemetry."""
    wheel_count = len(_reaction_wheel_axes(str(cfg.values.get("rw_configuration", "orthogonal_3"))))
    base_power_w = float(cfg.values.get("adcs_power_w", 12.0))
    max_power_w = float(cfg.values.get("adcs_max_power_w", 120.0))
    tolerance_w = 1.0e-6
    powers: list[float] = []
    activities: list[float] = []
    enabled_values: list[bool] = []
    errors: list[str] = []
    violations: list[dict[str, Any]] = []
    for row in rows:
        try:
            power = float(row["eps.loads.adcs_power_w"])
            activity = sum(
                abs(float(row[f"adcs.rw.actual_mechanical_power_w_{index}"]))
                for index in range(wheel_count)
            )
            enabled = bool(int(row.get("eps.pdu.adcs_enabled", 0)))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            errors.append(f"ADCS_NATIVE_POWER_TELEMETRY_INVALID:{type(exc).__name__}:{exc}")
            continue
        if not math.isfinite(power) or not math.isfinite(activity):
            errors.append("ADCS_NATIVE_POWER_TELEMETRY_NON_FINITE")
            continue
        powers.append(power)
        activities.append(activity)
        enabled_values.append(enabled)
        time_s = float(row.get("time_s", 0.0))
        if not enabled and power > tolerance_w:
            violations.append({"time_s": time_s, "reason": "disabled_with_positive_power", "power_w": power})
        elif enabled and power < base_power_w - tolerance_w:
            violations.append({"time_s": time_s, "reason": "enabled_below_base_power", "power_w": power, "base_power_w": base_power_w})
        elif enabled and power > max_power_w + tolerance_w:
            violations.append({"time_s": time_s, "reason": "power_above_configured_cap", "power_w": power, "max_power_w": max_power_w})
        elif enabled and activity > tolerance_w and power <= base_power_w + tolerance_w:
            violations.append({"time_s": time_s, "reason": "mechanical_work_without_dynamic_power", "activity_w": activity, "power_w": power})
    power_span = max(powers) - min(powers) if powers else 0.0
    activity_span = max(activities) - min(activities) if activities else 0.0
    positive_activity_count = sum(value > tolerance_w for value in activities)
    positive_power_count = sum(value > tolerance_w for value in powers)
    enabled_transition = len(set(enabled_values)) > 1
    stimulus_observed = bool(positive_activity_count or power_span > tolerance_w or activity_span > tolerance_w or enabled_transition)
    return {
        "status": "FAIL" if errors or violations else ("PASS" if powers else "NOT_READY"),
        "sample_count": len(rows),
        "valid_sample_count": len(powers),
        "not_ready_sample_count": len(rows) - len(powers),
        "error_count": len(errors),
        "errors": errors[:10],
        "power_min_w": min(powers) if powers else 0.0,
        "power_max_w": max(powers) if powers else 0.0,
        "power_span_w": power_span,
        "activity_min": min(activities) if activities else 0.0,
        "activity_max": max(activities) if activities else 0.0,
        "activity_span": activity_span,
        "positive_activity_sample_count": positive_activity_count,
        "positive_power_sample_count": positive_power_count,
        "enabled_transition_observed": enabled_transition,
        "stimulus_observed": stimulus_observed,
        "directional_response_pass": not violations,
        "directional_violation_count": len(violations),
        "directional_violations": violations[:10],
        "source": "Basilisk.simulation.ReactionWheelPower",
        "input_source": "reactionWheelStateEffector.rwOutMsgs",
    }


def _required_coupling_evidence(required: tuple[str, ...], bridge_health: Mapping[str, Mapping[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not required:
        return {
            "status": "NOT_REQUIRED",
            "requirements": [],
            "claim_scope": "no_explicit_causal_requirement_declared_for_this_run",
            "paired_run_required_for_causal_pass": True,
        }
    mapping = {
        "eps_pdu_to_payload_activity": "payload",
        "eps_pdu_to_comm_activity": "comm",
        "eps_pdu_to_thermal_heaters": "heater",
        "payload_activity_to_eps_thermal": "payload",
        "adcs_control_effort_to_eps_thermal": "adcs",
        "propulsion_activity_to_eps_thermal": "propulsion",
    }
    def samples(*fields: str):
        for row in rows:
            values = tuple(row.get(field) for field in fields)
            if all(isinstance(value, (float, int, np.floating, np.integer)) and math.isfinite(value) for value in values):
                yield values

    items: list[dict[str, Any]] = []
    for coupling_id in required:
        bridge_name = mapping.get(coupling_id)
        if bridge_name is None:
            # A measured zero can evidence an inactive gate; a missing field cannot.
            if coupling_id == "adcs_pointing_to_payload_gate":
                observed = any(active == 0 and error > 0 for active, error in
                               samples("payload.active", "adcs.pointing_error_deg"))
            elif coupling_id == "adcs_pointing_to_comm_gate":
                observed = any(active == 0 and permitted == 0 for active, permitted in
                               samples("comm.active", "comm.command_permitted"))
            elif coupling_id == "orbit_sun_attitude_eclipse_to_eps_solar_power":
                powers = [power for power, in samples("eps.solar_array_power_w")]
                observed = bool(powers) and max(powers) - min(powers) > 1.0e-6
            elif coupling_id == "propulsion_effector_to_spacecraft":
                observed = any(thrust > 0 for thrust, in samples("propulsion.total_thrust_n"))
            elif coupling_id == "ground_access_to_comm_downlink":
                observed = any(access == 0 and active == 0 for access, active in
                               samples("comm.geometric_access", "comm.active")) or any(
                    access == 1 and rate > 0 for access, rate in samples("comm.geometric_access", "comm.downlink_bps"))
            elif coupling_id == "native_rf_quality_to_comm_downlink":
                observed = any((cnr > 0 and rate > 0) or (cnr <= 0 and rate == 0)
                               for cnr, rate in samples("comm.gated_cnr", "comm.downlink_bps"))
            elif coupling_id == "thermal_safety_to_payload_comm_gate":
                observed = any(safe == 0 and payload == 0 and comm == 0 for safe, payload, comm in
                               samples("thermal.safe", "payload.active", "comm.active"))
            else:
                observed = False
            items.append({"coupling_id": coupling_id, "status": "OBSERVED_SINGLE_RUN" if observed else "NOT_EXERCISED", "evidence_source": "telemetry"})
            continue
        health = dict(bridge_health.get(bridge_name, {}))
        if health.get("status") == "FAIL" or not health.get("directional_response_pass", True):
            status = "FAIL"
        elif coupling_id in {"eps_pdu_to_payload_activity", "eps_pdu_to_comm_activity", "eps_pdu_to_thermal_heaters"}:
            status = "OBSERVED_SINGLE_RUN" if health.get("enabled_transition_observed") else "NOT_EXERCISED"
        else:
            status = "OBSERVED_SINGLE_RUN" if health.get("stimulus_observed") else "NOT_EXERCISED"
        items.append({"coupling_id": coupling_id, "status": status, "evidence_source": f"bridge:{bridge_name}", "bridge_health": health})
    overall = (
        "FAIL"
        if any(item["status"] == "FAIL" for item in items)
        else ("SINGLE_RUN_OBSERVED" if items and all(item["status"] == "OBSERVED_SINGLE_RUN" for item in items) else "INCONCLUSIVE")
    )
    return {
        "status": overall,
        "requirements": items,
        "claim_scope": "single_run_observation_not_paired_causal_proof",
        "paired_run_required_for_causal_pass": True,
    }



def _overlay_pdu_decisions(rows, pdu):
    decisions = pdu.trace
    for row in rows:
        t = row["time_s"]
        index = bisect_right(decisions, t + 0.5e-9, key=attrgetter("time_s")) - 1
        if index >= 0 and abs(decisions[index].time_s - t) <= 0.5e-9:
            item = decisions[index]
            row["eps.pdu_shed_reason"] = item.shed_reason
            row["eps.pdu_charge_recovery_required"] = int("charge_recovery_required" in item.shed_reason.split("|"))


def _overlay_exact_thermal_trace(rows: list[dict[str, Any]], thermal_network: Any, *, tolerance_s: float) -> None:
    """Replace integer DeviceStatus temperature recordings with exact node trace values."""
    trace = list(getattr(thermal_network, "trace", ()))
    if not rows or not trace:
        return
    by_node: dict[str, list[Any]] = {}
    for item in trace:
        by_node.setdefault(str(getattr(item, "node_name", "")), []).append(item)
    for items in by_node.values():
        items.sort(key=lambda item: float(getattr(item, "time_s", 0.0)))
    node_times = {name: [float(getattr(item, 'time_s', 0.)) for item in items] for name, items in by_node.items()}
    for row in rows:
        time_s = float(row.get("time_s", 0.0))
        for node_name, items in by_node.items():
            times = node_times[node_name]
            insertion = bisect_left(times, time_s)
            candidates = (max(0, insertion-1), min(insertion, len(times)-1))
            nearest_time = min((times[index] for index in candidates), key=lambda value: abs(value-time_s))
            # min() previously selected the first stable occurrence on ties,
            # including repeated recorder timestamps. Preserve that behavior.
            nearest = items[bisect_left(times, nearest_time)]
            if abs(float(getattr(nearest, "time_s", 0.0)) - time_s) > tolerance_s:
                continue
            temp_k = float(getattr(nearest, "temp_k", 0.0))
            row[f"thermal.{node_name}_temp_k"] = temp_k
            row[f"thermal.{node_name}_temp_c"] = temp_k - 273.15
            row[f"thermal.{node_name}_safe"] = int(bool(getattr(nearest, "thermal_safe", False)))
            row[f"thermal.{node_name}_heat_input_w"] = float(getattr(nearest, "heat_input_w", 0.0))
            row[f"thermal.{node_name}_radiator_rejected_w"] = float(
                getattr(nearest, "radiator_rejected_w", 0.0)
            )
            row[f"thermal.{node_name}_radiator_on"] = int(
                bool(getattr(nearest, "radiator_on", False))
            )
            radiator_surface = getattr(nearest, "radiator_surface", None)
            if node_name == "payload" and radiator_surface is not None:
                from components.radiator.surface import radiator_surface_row

                row.update(radiator_surface_row(*radiator_surface))
            for heat_field in ('direct_solar_heat_w', 'albedo_heat_w', 'earth_ir_heat_w', 'electrical_extracted_w'):
                row[f"thermal.{node_name}_{heat_field}"] = float(getattr(nearest, heat_field, 0.))
        if "thermal.payload_temp_k" in row:
            row["thermal.payload_temp_k"] = float(row.get("thermal.payload_temp_k", row["thermal.payload_temp_k"]))
            row["thermal.payload_temp_c"] = float(row["thermal.payload_temp_k"]) - 273.15


def _active_event_ratio(
    events: tuple[BSKEventSpec, ...],
    time_s: float,
    *,
    effect: str,
    parameter_names: tuple[str, ...],
    default: float = 1.0,
    active_default: float | None = None,
) -> float:
    """Return the most restrictive active event ratio without inventing values."""
    ratio = float(default)
    for event in events:
        if event.effect != effect or not event.active_at(time_s):
            continue
        value = None
        for name in parameter_names:
            if name in event.parameters:
                value = event.parameters.get(name)
                break
        if value is None and "loss_fraction" in event.parameters:
            value = 1.0 - float(event.parameters.get("loss_fraction", 0.0))
        if value is None and "loss_pct" in event.parameters:
            value = 1.0 - float(event.parameters.get("loss_pct", 0.0)) / 100.0
        if value is None and active_default is not None:
            value = active_default
        try:
            ratio = min(ratio, max(0.0, min(float(value), 1.0)))
        except (TypeError, ValueError):
            continue
    return ratio


def _attitude_truth_from_mrp(sigma: Any) -> dict[str, float]:
    """Return spacecraft body-to-inertial attitude from Basilisk sigma_BN.

    Basilisk defines sigma_BN as the MRP attitude of body frame B with respect
    to inertial frame N. Euler parameters are emitted scalar-first and retain
    the same B/N mapping; this is not a star-tracker measurement.
    """
    values = list(sigma) if sigma is not None else []
    if len(values) != 3:
        raise ValueError("NATIVE_ATTITUDE_TRUTH_MRP_SHAPE_INVALID")
    vector = [float(value) for value in values]
    if not all(math.isfinite(value) for value in vector):
        raise ValueError("NATIVE_ATTITUDE_TRUTH_MRP_NONFINITE")
    magnitude_squared = sum(value * value for value in vector)
    denominator = 1.0 + magnitude_squared
    if not math.isfinite(denominator) or denominator <= 0.0:
        raise ValueError("NATIVE_ATTITUDE_TRUTH_MRP_INVALID")
    quaternion = [(1.0 - magnitude_squared) / denominator]
    quaternion.extend(2.0 * value / denominator for value in vector)
    norm = math.sqrt(sum(value * value for value in quaternion))
    if not math.isfinite(norm) or abs(norm - 1.0) > 1.0e-10:
        raise ValueError("NATIVE_ATTITUDE_TRUTH_QUATERNION_INVALID")
    return {
        "attitude.truth.mrp_BN_x": vector[0],
        "attitude.truth.mrp_BN_y": vector[1],
        "attitude.truth.mrp_BN_z": vector[2],
        "attitude.truth.quaternion_BN_q0": quaternion[0],
        "attitude.truth.quaternion_BN_q1": quaternion[1],
        "attitude.truth.quaternion_BN_q2": quaternion[2],
        "attitude.truth.quaternion_BN_q3": quaternion[3],
        "attitude.truth.valid": 1,
    }


class _RecorderSnapshot:
    """One read-only view per extraction; SWIG field arrays are copied once."""
    def __init__(self, recorder):
        self._recorder = recorder
        self._fields = {}

    def __getattr__(self, name):
        if name not in self._fields:
            self._fields[name] = getattr(self._recorder, name)
        return self._fields[name]


def _downlink_carrier_hz(values: Mapping[str, Any]) -> float:
    return float(values.get("rf_freq_hz", values.get("downlink_frequency_hz", 2.2e9)))

def _attitude_actuator_setup(values: Mapping[str, Any]) -> tuple[str, bool]:
    primary = str(values.get("active_attitude_actuator", "wheels"))
    installation = values.get("adcs_actuator_installation", "auto")
    if primary not in ("wheels", "magnetic_bars", "cmg_pyramid"):
        raise ValueError("主用执行机构无效")
    if installation not in ("auto", "wheels_only", "wheels_and_cmg"):
        raise ValueError("姿控执行机构装机组合无效")
    if installation == "wheels_only" and primary == "cmg_pyramid":
        raise ValueError("请先装机 CMG，再选择 CMG 主用")
    if installation != "auto" and primary == "magnetic_bars":
        raise ValueError("磁力矩器主用需选择「随初始主用装机」")
    return primary, installation == "wheels_and_cmg" or primary == "cmg_pyramid"


def _automatic_actuator_thresholds(values: Mapping[str, Any], cmg_installed: bool) -> tuple[float, float, int] | None:
    if not values.get("adcs_auto_handover", False):
        return None
    if not cmg_installed:
        raise ValueError("自动切换需要同时装机反作用轮与 CMG")
    enter = float(values.get("adcs_cmg_enter_error_deg", 25.0))
    leave = float(values.get("adcs_wheels_return_error_deg", 5.0))
    hold = float(values.get("adcs_actuator_min_hold_s", 10.0))
    if not 0.0 <= leave < enter <= 180.0:
        raise ValueError("反作用轮回切门限须低于 CMG 接管门限")
    if not math.isfinite(hold) or not 0.1 <= hold <= 86400.0:
        raise ValueError("最短保持时间须为 0.1 至 86400 秒")
    return enter, leave, round(hold * 1e9)


def _build_unified_rows(
    recorder_map: Mapping[str, Any],
    cfg: "UnifiedRuntimeConfig",
    sample_interval_s: float,
    *,
    start_index: int = 0,
    installed_rf_power_w: float | None = None,
    altitude_reference_radius_m: float | None = None,
    orbit_earth_reference: tuple[float, float] | None = None,
    propulsion_initial_mass_kg: float | None = None,
) -> list[dict[str, Any]]:
    from Basilisk.utilities import RigidBodyKinematics, macros  # type: ignore
    recorder_map = {name: _RecorderSnapshot(recorder) for name, recorder in recorder_map.items()}
    from components.fuel_tank.model import installed_tank_config, pressure_from_mass
    from components.link_budget.builder import free_space_path_loss_db
    from components.pdu.native_branch_limits import branch_power_trace
    if "propulsion_fuel" in recorder_map:
        if propulsion_initial_mass_kg is None:
            raise RuntimeError("NATIVE_PROPULSION_INITIAL_FUEL_MASS_UNAVAILABLE")
        pressure_config = installed_tank_config(cfg.values, float(cfg.values.get("propulsion_tank_capacity_kg", 2.0)))
        from subsystems.propulsion.builder import installed_thruster_geometry
        nominal_ratings = installed_thruster_geometry(cfg.values).thrust_n
    rows: list[dict[str, Any]] = []
    times = recorder_map["state"].times()
    eclipse_input = recorder_map.get("eclipse_spacecraft_input")
    if eclipse_input is not None:
        if not np.array_equal(eclipse_input.times(), times):
            raise RuntimeError("NATIVE_ECLIPSE_INPUT_SAMPLE_GRID_MISMATCH")
        eclipse_source_times = eclipse_input.timesWritten()
    drag_input = recorder_map.get("drag_density_input")
    if drag_input is not None:
        if not np.array_equal(drag_input.times(), times):
            raise RuntimeError("NATIVE_DRAG_INPUT_SAMPLE_GRID_MISMATCH")
        drag_source_times = drag_input.timesWritten()
    if start_index < 0 or start_index > len(times):
        raise ValueError("start_index must be within the recorder range")
    mag_mount_321 = [
        math.radians(float(cfg.values.get(f"magnetometer_mount_{axis}_deg", 0.0)))
        for axis in ("yaw", "pitch", "roll")
    ]
    mag_dcm_sb = np.asarray(RigidBodyKinematics.euler3212C(mag_mount_321), dtype=float).reshape(3, 3)
    rw_power_wheel_count = len(_reaction_wheel_axes(str(cfg.values.get("rw_configuration", "orthogonal_3"))))
    from .rw_geometry import resolve_rw_geometry
    rw_axes, _ = resolve_rw_geometry(cfg.values, _reaction_wheel_axes(str(cfg.values.get("rw_configuration", "orthogonal_3"))))
    initial_primary, cmg_installed = _attitude_actuator_setup(cfg.values)
    initial_primary_code = {"wheels": 1, "cmg_pyramid": 2, "magnetic_bars": 3}[initial_primary]
    switch_reason = recorder_map.get("actuator_switch_reason")
    switch_times = switch_reason.timesWritten() if switch_reason is not None else ()
    for index in range(start_index, len(times)):
        nanos = times[index]
        state = recorder_map["state"]
        guide = recorder_map["guid"]
        rw_rec = recorder_map["rw"]
        position = state.r_BN_N[index]
        velocity = state.v_BN_N[index]
        attitude_truth = _attitude_truth_from_mrp(state.sigma_BN[index])
        row: dict[str, Any] = {
            "time_s": float(nanos) / 1.0e9,
            "orbit.radius_m": _norm3(position),
            "orbit.phase_rad": math.atan2(float(position[1]), float(position[0])),
            "orbit.eclipse_factor": float(recorder_map["eclipse"].shadowFactor[index]),
            "adcs.pointing_error_deg": _pointing_error_deg(guide.sigma_BR[index]),
            "adcs.control.strategy_code": int(str(cfg.values.get("adcs_control_mode", "inertial_pointing")) == "coast"),
            "adcs.control.loop_enabled": int(bool(cfg.values.get("adcs_control_loop_enabled", True))),
            "adcs.control.active": int(
                bool(cfg.values.get("adcs_control_loop_enabled", True))
                and str(cfg.values.get("adcs_control_mode", "inertial_pointing")) == "inertial_pointing"
            ),
            # This is the actual Basilisk spacecraft attitude relative to the
            # inertial reference, independent of the sensor-fused estimate.
            "attitude.truth.pointing_error_deg": _pointing_error_deg(RigidBodyKinematics.subMRP(
                state.sigma_BN[index], recorder_map["reference"].sigma_RN[index]
            )),
            # Body rates come from the estimator NavAttMsg (frame B), not the
            # raw IMU platform-frame recorder (frame P).
            "adcs.body_rate_rad_s_x": float(recorder_map["fusion_attitude"].omega_BN_B[index][0]),
            "adcs.body_rate_rad_s_y": float(recorder_map["fusion_attitude"].omega_BN_B[index][1]),
            "adcs.body_rate_rad_s_z": float(recorder_map["fusion_attitude"].omega_BN_B[index][2]),
            "adcs.sensor.raw_gyro_rad_s_x": float(recorder_map["imu_raw"].AngVelPlatform[index][0]),
            "adcs.sensor.raw_gyro_rad_s_y": float(recorder_map["imu_raw"].AngVelPlatform[index][1]),
            "adcs.sensor.raw_gyro_rad_s_z": float(recorder_map["imu_raw"].AngVelPlatform[index][2]),
            "adcs.sensor.raw_accel_m_s2_x": float(recorder_map["imu_raw"].AccelPlatform[index][0]),
            "adcs.sensor.raw_accel_m_s2_y": float(recorder_map["imu_raw"].AccelPlatform[index][1]),
            "adcs.sensor.raw_accel_m_s2_z": float(recorder_map["imu_raw"].AccelPlatform[index][2]),
            "adcs.sensor.gyro_measured_rad_s_x": float(recorder_map["imu"].AngVelPlatform[index][0]),
            "adcs.sensor.gyro_measured_rad_s_y": float(recorder_map["imu"].AngVelPlatform[index][1]),
            "adcs.sensor.gyro_measured_rad_s_z": float(recorder_map["imu"].AngVelPlatform[index][2]),
            "adcs.sensor.gyro_measured_platform_rad_s_x": float(recorder_map["imu"].AngVelPlatform[index][0]),
            "adcs.sensor.gyro_measured_platform_rad_s_y": float(recorder_map["imu"].AngVelPlatform[index][1]),
            "adcs.sensor.gyro_measured_platform_rad_s_z": float(recorder_map["imu"].AngVelPlatform[index][2]),
            "adcs.sensor.imu_sample_valid": int(recorder_map["imu_valid"].deviceStatus[index]),
            "adcs.sensor.gyro_measured_body_rad_s_x": float(recorder_map["fusion_attitude"].omega_BN_B[index][0]),
            "adcs.sensor.gyro_measured_body_rad_s_y": float(recorder_map["fusion_attitude"].omega_BN_B[index][1]),
            "adcs.sensor.gyro_measured_body_rad_s_z": float(recorder_map["fusion_attitude"].omega_BN_B[index][2]),
            "adcs.sensor.gyro_bias_rad_s_x": float(recorder_map["imu_bias"].AngVelPlatform[index][0]),
            "adcs.sensor.gyro_bias_rad_s_y": float(recorder_map["imu_bias"].AngVelPlatform[index][1]),
            "adcs.sensor.gyro_bias_rad_s_z": float(recorder_map["imu_bias"].AngVelPlatform[index][2]),
            "adcs.sensor.gyro_noise_rad_s_x": float(recorder_map["imu_noise"].AngVelPlatform[index][0]),
            "adcs.sensor.gyro_noise_rad_s_y": float(recorder_map["imu_noise"].AngVelPlatform[index][1]),
            "adcs.sensor.gyro_noise_rad_s_z": float(recorder_map["imu_noise"].AngVelPlatform[index][2]),
            "adcs.sensor.accel_measured_m_s2_x": float(recorder_map["imu"].AccelPlatform[index][0]),
            "adcs.sensor.accel_measured_m_s2_y": float(recorder_map["imu"].AccelPlatform[index][1]),
            "adcs.sensor.accel_measured_m_s2_z": float(recorder_map["imu"].AccelPlatform[index][2]),
            "adcs.sensor.accel_bias_m_s2_x": float(recorder_map["imu_bias"].AccelPlatform[index][0]),
            "adcs.sensor.accel_bias_m_s2_y": float(recorder_map["imu_bias"].AccelPlatform[index][1]),
            "adcs.sensor.accel_bias_m_s2_z": float(recorder_map["imu_bias"].AccelPlatform[index][2]),
            "adcs.sensor.accel_noise_m_s2_x": float(recorder_map["imu_noise"].AccelPlatform[index][0]),
            "adcs.sensor.accel_noise_m_s2_y": float(recorder_map["imu_noise"].AccelPlatform[index][1]),
            "adcs.sensor.accel_noise_m_s2_z": float(recorder_map["imu_noise"].AccelPlatform[index][2]),
            "adcs.sensor.gyro_bias_norm_rad_s": _norm3(recorder_map["imu_bias"].AngVelPlatform[index]),
            "adcs.sensor.gyro_noise_norm_rad_s": _norm3(recorder_map["imu_noise"].AngVelPlatform[index]),
            "adcs.rw.speed_rad_s_0": float(rw_rec.wheelSpeeds[index][0]),
            "adcs.rw.speed_rad_s_1": float(rw_rec.wheelSpeeds[index][1]),
            "adcs.rw.speed_rad_s_2": float(rw_rec.wheelSpeeds[index][2]),
            "adcs.rw.measured_speed_rad_s_0": float(recorder_map["rw_measured"].wheelSpeeds[index][0]),
            "adcs.rw.measured_speed_rad_s_1": float(recorder_map["rw_measured"].wheelSpeeds[index][1]),
            "adcs.rw.measured_speed_rad_s_2": float(recorder_map["rw_measured"].wheelSpeeds[index][2]),
            "adcs.rw.command_torque_nm_0": float(recorder_map["rw_command_raw"].motorTorque[index][0]),
            "adcs.rw.command_torque_nm_1": float(recorder_map["rw_command_raw"].motorTorque[index][1]),
            "adcs.rw.command_torque_nm_2": float(recorder_map["rw_command_raw"].motorTorque[index][2]),
            "adcs.rw.motor_current_a_0": float(recorder_map["rw_command_applied"].motorTorque[index][0]) / float(cfg.values.get("rw_motor_torque_constant_nm_per_a_0", cfg.values.get("rw_motor_torque_constant_nm_per_a", 0.02))),
            "adcs.rw.motor_current_a_1": float(recorder_map["rw_command_applied"].motorTorque[index][1]) / float(cfg.values.get("rw_motor_torque_constant_nm_per_a_1", cfg.values.get("rw_motor_torque_constant_nm_per_a", 0.02))),
            "adcs.rw.motor_current_a_2": float(recorder_map["rw_command_applied"].motorTorque[index][2]) / float(cfg.values.get("rw_motor_torque_constant_nm_per_a_2", cfg.values.get("rw_motor_torque_constant_nm_per_a", 0.02))),
            "adcs.control.applied_torque_nm_0": float(recorder_map["rw_command_applied"].motorTorque[index][0]),
            "adcs.control.applied_torque_nm_1": float(recorder_map["rw_command_applied"].motorTorque[index][1]),
            "adcs.control.applied_torque_nm_2": float(recorder_map["rw_command_applied"].motorTorque[index][2]),
            "adcs.rw.effective_drag_nms_0": float(recorder_map["rw_effective_drag"].motorTorque[index][0]),
            "adcs.rw.effective_drag_nms_1": float(recorder_map["rw_effective_drag"].motorTorque[index][1]),
            "adcs.rw.effective_drag_nms_2": float(recorder_map["rw_effective_drag"].motorTorque[index][2]),
            "adcs.rw.effective_max_torque_nm_0": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][0]),
            "adcs.rw.effective_max_torque_nm_1": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][1]),
            "adcs.rw.effective_max_torque_nm_2": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][2]),
            "adcs.rw.effective_torque_ratio_0": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][0]) / max(abs(float(cfg.values.get("rw_max_torque_nm_0", cfg.values.get("rw_max_torque_nm", 0.2)))), 1.0e-12),
            "adcs.rw.effective_torque_ratio_1": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][1]) / max(abs(float(cfg.values.get("rw_max_torque_nm_1", cfg.values.get("rw_max_torque_nm", 0.2)))), 1.0e-12),
            "adcs.rw.effective_torque_ratio_2": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][2]) / max(abs(float(cfg.values.get("rw_max_torque_nm_2", cfg.values.get("rw_max_torque_nm", 0.2)))), 1.0e-12),
            "adcs.rw.effective_max_speed_rad_s_0": float(recorder_map["rw_effective_speed_limit"].wheelSpeeds[index][0]),
            "adcs.rw.effective_max_speed_rad_s_1": float(recorder_map["rw_effective_speed_limit"].wheelSpeeds[index][1]),
            "adcs.rw.effective_max_speed_rad_s_2": float(recorder_map["rw_effective_speed_limit"].wheelSpeeds[index][2]),
            "adcs.star_tracker.q0": float(recorder_map["star"].qInrtl2Case[index][0]),
            "adcs.star_tracker.q1": float(recorder_map["star"].qInrtl2Case[index][1]),
            "adcs.star_tracker.q2": float(recorder_map["star"].qInrtl2Case[index][2]),
            "adcs.star_tracker.q3": float(recorder_map["star"].qInrtl2Case[index][3]),
            "adcs.star_tracker.raw_q0": float(recorder_map["star_raw"].qInrtl2Case[index][0]),
            "adcs.star_tracker.raw_q1": float(recorder_map["star_raw"].qInrtl2Case[index][1]),
            "adcs.star_tracker.raw_q2": float(recorder_map["star_raw"].qInrtl2Case[index][2]),
            "adcs.star_tracker.raw_q3": float(recorder_map["star_raw"].qInrtl2Case[index][3]),
            "adcs.star_tracker.valid": int(recorder_map["star_valid"].deviceStatus[index]),
            "adcs.magnetometer.tesla_x": float(recorder_map["mag"].tam_S[index][0]),
            "adcs.magnetometer.tesla_y": float(recorder_map["mag"].tam_S[index][1]),
            "adcs.magnetometer.tesla_z": float(recorder_map["mag"].tam_S[index][2]),
            "adcs.magnetometer.reference_n_tesla_x": float(recorder_map["mag_reference"].magField_N[index][0]),
            "adcs.magnetometer.reference_n_tesla_y": float(recorder_map["mag_reference"].magField_N[index][1]),
            "adcs.magnetometer.reference_n_tesla_z": float(recorder_map["mag_reference"].magField_N[index][2]),
            "adcs.magnetometer.measured_body_tesla_x": float((mag_dcm_sb.T @ np.asarray(recorder_map["mag"].tam_S[index], dtype=float))[0]),
            "adcs.magnetometer.measured_body_tesla_y": float((mag_dcm_sb.T @ np.asarray(recorder_map["mag"].tam_S[index], dtype=float))[1]),
            "adcs.magnetometer.measured_body_tesla_z": float((mag_dcm_sb.T @ np.asarray(recorder_map["mag"].tam_S[index], dtype=float))[2]),
            "adcs.sun_sensor.cosine_output": float(recorder_map["sun_sensor"].OutputData[index]),
            "adcs.sun_sensor.direction_b_x": float(recorder_map["sun_vector"].tam_S[index][0]),
            "adcs.sun_sensor.direction_b_y": float(recorder_map["sun_vector"].tam_S[index][1]),
            "adcs.sun_sensor.direction_b_z": float(recorder_map["sun_vector"].tam_S[index][2]),
            "adcs.sun_sensor.raw_direction_b_x": float(recorder_map["sun_vector_raw"].tam_S[index][0]),
            "adcs.sun_sensor.raw_direction_b_y": float(recorder_map["sun_vector_raw"].tam_S[index][1]),
            "adcs.sun_sensor.raw_direction_b_z": float(recorder_map["sun_vector_raw"].tam_S[index][2]),
            "adcs.sun_sensor.valid": int(recorder_map["sun_valid"].deviceStatus[index]),
            "adcs.earth_sensor.direction_b_x": float(recorder_map["earth_sensor"].tam_S[index][0]),
            "adcs.earth_sensor.direction_b_y": float(recorder_map["earth_sensor"].tam_S[index][1]),
            "adcs.earth_sensor.direction_b_z": float(recorder_map["earth_sensor"].tam_S[index][2]),
            "adcs.fusion.source_mode": int(recorder_map["fusion_source_mode"].deviceStatus[index]),
            "adcs.fusion.css_used_mask": int(recorder_map["fusion_css_used"].deviceStatus[index]),
            "adcs.fusion.magnetometer_used": int(recorder_map["fusion_mag_used"].deviceStatus[index]),
            "adcs.fusion.body_rate_valid": int(recorder_map["fusion_body_rate_valid"].deviceStatus[index]),
            "adcs.fusion.estimated_mrp_BN_x": float(recorder_map["fusion_attitude"].sigma_BN[index][0]),
            "adcs.fusion.estimated_mrp_BN_y": float(recorder_map["fusion_attitude"].sigma_BN[index][1]),
            "adcs.fusion.estimated_mrp_BN_z": float(recorder_map["fusion_attitude"].sigma_BN[index][2]),
            "adcs.fusion.estimated_omega_BN_B_x": float(recorder_map["fusion_attitude"].omega_BN_B[index][0]),
            "adcs.fusion.estimated_omega_BN_B_y": float(recorder_map["fusion_attitude"].omega_BN_B[index][1]),
            "adcs.fusion.estimated_omega_BN_B_z": float(recorder_map["fusion_attitude"].omega_BN_B[index][2]),
        }
        css_used = row["adcs.fusion.css_used_mask"]
        css_direction = recorder_map["fusion_attitude"].vehSunPntBdy[index] if css_used else (None, None, None)
        for axis, value in zip("xyz", css_direction, strict=True):
            row[f"adcs.fusion.css_sun_direction_b_{axis}"] = float(value) if css_used else None
        if "imu_bias_walk" in recorder_map:
            for axis, component in enumerate("xyz"):
                row[f"adcs.sensor.gyro_bias_walk_rad_s_{component}"] = float(
                    recorder_map["imu_bias_walk"].AngVelPlatform[index][axis]
                )
                row[f"adcs.sensor.accel_bias_walk_m_s2_{component}"] = float(
                    recorder_map["imu_bias_walk"].AccelPlatform[index][axis]
                )
        row.update(attitude_truth)
        if altitude_reference_radius_m is not None:
            row["orbit.altitude_m"] = row["orbit.radius_m"] - altitude_reference_radius_m
        if orbit_earth_reference is not None:
            mu, reference_radius = orbit_earth_reference
            row.update(osculating_orbit_fields(position, velocity, mu_m3_s2=mu, reference_radius_m=reference_radius))
        for axis, component in enumerate('xyz'):
            row[f"attitude.truth.omega_BN_B_{component}"] = float(state.omega_BN_B[index][axis])
        for axis, component in enumerate('xyz'):
            row[f'orbit.position_m_{component}'] = float(position[axis])
            row[f'orbit.velocity_m_s_{component}'] = float(velocity[axis])
            if 'sun_ephemeris' in recorder_map:
                row[f'orbit.sun_position_m_{component}'] = float(recorder_map['sun_ephemeris'].PositionVector[index][axis])
        if eclipse_input is not None:
            input_position = eclipse_input.r_BN_N[index]
            row["orbit.eclipse_spacecraft_source_time_s"] = float(eclipse_source_times[index]) * 1e-9
            row["orbit.eclipse_spacecraft_geometry_valid"] = bool(
                np.isfinite(input_position).all() and np.linalg.norm(input_position) > 0.
            )
            for axis, component in enumerate("xyz"):
                row[f"orbit.eclipse_spacecraft_position_m_{component}"] = float(input_position[axis])
        if "sun_sensor_2" in recorder_map:
            row["adcs.sun_sensor_2.cosine_output"] = float(recorder_map["sun_sensor_2"].OutputData[index])
        if "mag_2" in recorder_map:
            for axis, value in zip("xyz", recorder_map["mag_2"].tam_S[index]):
                row[f"adcs.magnetometer_2.field_sensor_t_{axis}"] = float(value)
        for unit in range(4 if cfg.values.get("rw_configuration") == "pyramid_4" else 3):
            row[f"adcs.rw.operating_speed_limit_rad_s_{unit}"] = float(
                recorder_map["rw_operating_speed_limit"].wheelSpeeds[index][unit])
            row[f"adcs.rw.axial_momentum_nms_{unit}"] = float(
                recorder_map["rw_operating_momentum"].wheelSpeeds[index][unit])
        if "cmg_motion" in recorder_map:
            motion = recorder_map["cmg_motion"]
            for unit in range(4):
                row[f"adcs.cmg.gimbal_angle_rad_{unit}"] = float(motion.gimbalAngles[index][unit])
                row[f"adcs.cmg.gimbal_rate_rad_s_{unit}"] = float(motion.gimbalRates[index][unit])
                row[f"adcs.cmg.fault_active_{unit}"] = False
                row[f"adcs.cmg.degradation_active_{unit}"] = False
                row[f"adcs.cmg.drive_limit_rad_s_{unit}"] = float(recorder_map["cmg_drive_limit"].gimbalRates[index][unit])
                row[f"adcs.cmg.commanded_limit_rad_s_{unit}"] = float(recorder_map["cmg_commanded_limit"].gimbalRates[index][unit])
                row[f"adcs.cmg.home_status_{unit}"] = int(recorder_map[f"cmg_home_{unit}"].deviceStatus[index])
            for axis, value in zip("xyz", recorder_map["cmg_torque"].torqueRequestBody[index]):
                row[f"adcs.cmg.body_torque_nm_{axis}"] = float(value)
        if "bar_torque" in recorder_map:
            for axis, value in zip("xyz", recorder_map["bar_torque"].mtbNetTorque_B[index]):
                row[f"adcs.magnetic_bars.torque_nm_{axis}"] = float(value)
        if "imu_2_raw" in recorder_map:
            for axis, value in zip("xyz", recorder_map["imu_2_raw"].AngVelPlatform[index]):
                row[f"adcs.imu_2.gyro_rad_s_{axis}"] = float(value)
        if "star_2_raw" in recorder_map:
            for component, value in enumerate(recorder_map["star_2_raw"].qInrtl2Case[index]):
                row[f"adcs.star_tracker_2.q{component}"] = float(value)
        for kind, count_key in (("imu", "installed_imus"), ("star", "installed_star_trackers"),
                                ("mag", "installed_magnetometers"), ("css", "installed_sun_sensors")):
            status = int(recorder_map["sensor_route_" + kind].deviceStatus[index])
            prefix = "adcs.sensor_route." + kind + "."
            row.update({prefix + key: value for key, value in (
                ("count", cfg.values.get(count_key, 1)), ("enabled_mask", status & 3),
                ("used_mask", (status >> 2) & 3), ("preferred", (status >> 4) & 3),
            )})
            if kind in ("imu", "star"):
                row[prefix + "fault_mask"] = (status >> 6) & 3
                for unit in range(1, row[prefix + "count"] + 1):
                    row[prefix + f"fault_active_{unit}"] = bool(row[prefix + "fault_mask"] & (1 << (unit - 1)))
        for axis, field in zip("xyz", recorder_map["sensor_route_mag_field"].tam_S[index]):
            row["adcs.sensor_route.mag.field_body_tesla_" + axis] = float(field)
        for name in ("enabled", "active"):
            if (log := recorder_map.get("magnetic_unloading_" + name)) is not None:
                row["adcs.magnetic_unloading." + name] = int(log.deviceStatus[index])
        if "magnetic_unloading_enabled" in recorder_map:
            axial = [row[f"adcs.rw.axial_momentum_nms_{i}"] for i in range(len(rw_axes))]
            row["adcs.magnetic_unloading.momentum_norm_nms"] = float(np.linalg.norm(axial @ np.asarray(rw_axes)))
        if "bar_command" in recorder_map:
            for axis, dipole in zip("xyz", recorder_map["bar_command"].mtbDipoleCmds[index]):
                row[f"adcs.magnetic_bars.dipole_am2_{axis}"] = float(dipole)
            for unit, limit in enumerate(recorder_map["bar_drive_limit"].mtbDipoleCmds[index][:3]):
                row[f"adcs.magnetic_bars.drive_limit_am2_{unit}"] = float(limit)
                row[f"adcs.magnetic_bars.commanded_limit_am2_{unit}"] = float(recorder_map["bar_commanded_limit"].mtbDipoleCmds[index][unit])
                row[f"adcs.magnetic_bars.fault_active_{unit}"] = False
                row[f"adcs.magnetic_bars.degradation_active_{unit}"] = False
        if "srp_force" in recorder_map:
            srp_n = np.asarray(recorder_map["srp_force"].forceExternal_N[index], dtype=float).reshape(3)
            sun_n = np.asarray(recorder_map["sun_ephemeris"].PositionVector[index], dtype=float).reshape(3)
            spacecraft_n = np.asarray(position, dtype=float).reshape(3)
            row.update({
                "orbit.srp_force_norm_n": float(np.linalg.norm(srp_n)),
                "orbit.srp_force_n_x": float(srp_n[0]),
                "orbit.srp_force_n_y": float(srp_n[1]),
                "orbit.srp_force_n_z": float(srp_n[2]),
                "orbit.srp_sun_distance_m": float(np.linalg.norm(sun_n - spacecraft_n)),
            })
        if "atmosphere" in recorder_map:
            atmosphere_sample = recorder_map["atmosphere"]
            row["environment.atmosphere_density_kg_m3"] = float(atmosphere_sample.neutralDensity[index])
            row["environment.atmosphere_temperature_k"] = float(atmosphere_sample.localTemp[index])
        if drag_input is not None:
            row["orbit.drag_input_density_kg_m3"] = float(drag_input.neutralDensity[index])
            row["orbit.drag_density_source_time_s"] = float(drag_source_times[index]) * 1e-9
        if "drag_force" in recorder_map:
            drag_force_b = np.asarray(recorder_map["drag_force"].forceExternal_B[index], dtype=float).reshape(3)
            drag_velocity_b = np.asarray(recorder_map["drag_force"].v_B[index], dtype=float).reshape(3)
            drag_direction_b = np.asarray(recorder_map["drag_force"].v_hat_B[index], dtype=float).reshape(3)
            # DragDynamicEffector owns forceExternal_B.  Its inherited
            # forceExternal_N field is not populated by this module; compute
            # the frame-invariant magnitude from the authoritative body force.
            drag_force_norm = float(np.linalg.norm(drag_force_b))
            drag_power_w = float(drag_force_b @ drag_velocity_b)
            spacecraft_mass = float(cfg.values.get("spacecraft_mass_kg", 100.0))
            row.update({
                "orbit.drag_force_norm_n": drag_force_norm,
                "orbit.drag_force_b_x": float(drag_force_b[0]),
                "orbit.drag_force_b_y": float(drag_force_b[1]),
                "orbit.drag_force_b_z": float(drag_force_b[2]),
                "orbit.drag_force_relative_velocity_power_w": drag_power_w,
                "orbit.drag_relative_velocity_b_m_s_x": float(drag_velocity_b[0]),
                "orbit.drag_relative_velocity_b_m_s_y": float(drag_velocity_b[1]),
                "orbit.drag_relative_velocity_b_m_s_z": float(drag_velocity_b[2]),
                "orbit.drag_relative_speed_m_s": float(np.linalg.norm(drag_velocity_b)),
                "orbit.drag_direction_b_x": float(drag_direction_b[0]),
                "orbit.drag_direction_b_y": float(drag_direction_b[1]),
                "orbit.drag_direction_b_z": float(drag_direction_b[2]),
                "orbit.drag_acceleration_m_s2": drag_force_norm / spacecraft_mass,
            })
        for weather_index, weather_name in enumerate((
            "ap_24_0", "ap_3_0", "ap_3_-3", "ap_3_-6", "ap_3_-9", "ap_3_-12",
            "ap_3_-15", "ap_3_-18", "ap_3_-21", "ap_3_-24", "ap_3_-27",
            "ap_3_-30", "ap_3_-33", "ap_3_-36", "ap_3_-39", "ap_3_-42",
            "ap_3_-45", "ap_3_-48", "ap_3_-51", "ap_3_-54", "ap_3_-57",
            "f107_1944_0", "f107_24_-24",
        )):
            recorder_name = f"space_weather_{weather_index:02d}"
            if recorder_name in recorder_map:
                row[f"environment.space_weather.{weather_name}"] = float(
                    recorder_map[recorder_name].dataValue[index]
                )
        if "earth_orientation" in recorder_map:
            earth_orient = recorder_map["earth_orientation"]
            earth_dcm = np.asarray(earth_orient.J20002Pfix[index], dtype=float).reshape(3, 3)
            row["orbit.earth_orientation_computed"] = int(earth_orient.computeOrient[index])
            for r_idx in range(3):
                for c_idx in range(3):
                    row[f"orbit.earth_fixed_dcm_{r_idx}{c_idx}"] = float(earth_dcm[r_idx, c_idx])
        if "igrf14_earth_frame" in recorder_map:
            # SPICE Earth center and orientation are reference observations
            # only, not a substitute for the native geomagnetic model.
            earth_ref = recorder_map["igrf14_earth_frame"]
            dcm_np = np.asarray(earth_ref.J20002Pfix[index], dtype=float).reshape(3, 3)
            row["environment.igrf14.earth_orientation_computed"] = int(earth_ref.computeOrient[index])
            for axis, component in enumerate("xyz"):
                row[f"environment.igrf14.earth_center_n_m_{component}"] = float(
                    earth_ref.PositionVector[index][axis]
                )
            for row_index in range(3):
                for col_index in range(3):
                    row[f"environment.igrf14.earth_j20002pfix_{row_index}{col_index}"] = float(
                        dcm_np[row_index, col_index]
                    )
        wheel_count = len(_reaction_wheel_axes(str(cfg.values.get("rw_configuration", "orthogonal_3"))))
        for wheel_index in range(3, wheel_count):
            torque_constant = float(cfg.values.get(
                f"rw_motor_torque_constant_nm_per_a_{wheel_index}",
                cfg.values.get("rw_motor_torque_constant_nm_per_a", 0.02)
            ))
            nominal_torque = max(abs(float(cfg.values.get(
                f"rw_max_torque_nm_{wheel_index}", cfg.values.get("rw_max_torque_nm", 0.2)
            ))), 1.0e-12)
            raw_torque = float(recorder_map["rw_command_raw"].motorTorque[index][wheel_index])
            applied_torque = float(recorder_map["rw_command_applied"].motorTorque[index][wheel_index])
            row.update({
                f"adcs.rw.speed_rad_s_{wheel_index}": float(rw_rec.wheelSpeeds[index][wheel_index]),
                f"adcs.rw.measured_speed_rad_s_{wheel_index}": float(recorder_map["rw_measured"].wheelSpeeds[index][wheel_index]),
                f"adcs.rw.command_torque_nm_{wheel_index}": raw_torque,
                f"adcs.rw.motor_current_a_{wheel_index}": applied_torque / torque_constant,
                f"adcs.control.applied_torque_nm_{wheel_index}": float(recorder_map["rw_command_applied"].motorTorque[index][wheel_index]),
                f"adcs.rw.effective_drag_nms_{wheel_index}": float(recorder_map["rw_effective_drag"].motorTorque[index][wheel_index]),
                f"adcs.rw.effective_max_torque_nm_{wheel_index}": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][wheel_index]),
                f"adcs.rw.effective_torque_ratio_{wheel_index}": float(recorder_map["rw_effective_torque_limit"].motorTorque[index][wheel_index]) / nominal_torque,
                f"adcs.rw.effective_max_speed_rad_s_{wheel_index}": float(recorder_map["rw_effective_speed_limit"].wheelSpeeds[index][wheel_index]),
            })
        for wheel_index in range(rw_power_wheel_count):
            wheel_state = recorder_map[f"rw_state_{wheel_index}"]
            actual_torque = float(wheel_state.u_current[index])
            actual_speed = float(wheel_state.Omega[index])
            row[f"adcs.rw.actual_applied_torque_nm_{wheel_index}"] = actual_torque
            row[f"adcs.rw.actual_friction_torque_nm_{wheel_index}"] = float(wheel_state.frictionTorque[index])
            row[f"adcs.rw.actual_speed_rad_s_{wheel_index}"] = actual_speed
            row[f"adcs.rw.actual_mechanical_power_w_{wheel_index}"] = actual_torque * actual_speed
        wheel_body = -np.asarray(rw_axes).T @ [
            row[f"adcs.rw.actual_applied_torque_nm_{i}"] for i in range(rw_power_wheel_count)
        ]
        for axis, torque in zip("xyz", wheel_body):
            row[f"adcs.rw.body_motor_torque_nm_{axis}"] = float(torque)
        row["adcs.rw.body_motor_torque_norm_nm"] = float(np.linalg.norm(wheel_body))
        row["adcs.cmg.body_torque_norm_nm"] = math.hypot(*(row.get(f"adcs.cmg.body_torque_nm_{axis}", 0.) for axis in "xyz"))
        row["adcs.actuator.cmg_installed"] = cmg_installed
        row["adcs.actuator.primary_code"] = (
            int(recorder_map["primary_actuator_mode"].deviceStatus[index])
            if "primary_actuator_mode" in recorder_map else initial_primary_code
        )
        if switch_reason is not None:
            row["adcs.actuator.switch_reason_code"] = int(switch_reason.deviceStatus[index])
            row["adcs.actuator.switch_time_s"] = float(switch_times[index]) / 1.0e9
            row["adcs.actuator.automatic_enabled"] = bool(recorder_map["actuator_automatic"].deviceStatus[index])
        row["label.fault_active"] = bool(recorder_map["event_fault"].deviceStatus[index])
        row["label.degradation_active"] = bool(recorder_map["event_degradation"].deviceStatus[index])
        row["label.constraint_active"] = bool(recorder_map["event_constraint"].deviceStatus[index])
        active_effects = [event.effect for event in cfg.events if event.active_at(row["time_s"])]
        row["event.active_effects"] = ",".join(active_effects)
        row["adcs.event.active_effects"] = row["event.active_effects"]
        row["event.active_fault_ids"] = [
            event.event_id for event in cfg.events
            if event.category == "fault" and event.active_at(row["time_s"])
        ]
        row["event.active_degradation_ids"] = [
            event.event_id for event in cfg.events
            if event.category == "degradation" and event.active_at(row["time_s"])
        ]
        row["event.active_constraint_ids"] = [
            event.event_id for event in cfg.events
            if event.category == "constraint" and event.active_at(row["time_s"])
        ]
        for event in cfg.events:
            if event.effect in DRIVE_EFFECTS and event.active_at(row["time_s"]):
                prefix = "adcs.cmg" if event.effect in CMG_EFFECTS else "adcs.magnetic_bars"
                row[f"{prefix}.{event.category}_active_{event.parameters['unit'] - 1}"] = True
        if not cfg.adcs_only:
            native_tx_antenna = recorder_map["native_tx_antenna"]
            carrier_hz = float(native_tx_antenna.frequency[index])
            configured_rf_power_w = float(native_tx_antenna.P_Tx[index])
            tx_enabled = int(recorder_map["comm_tx_status"].deviceStatus[index])
            battery = recorder_map["battery"]
            storage = recorder_map["storage"]
            native_link = recorder_map["native_link_budget"]
            link_range_m = float(native_link.distance[index])
            capacity = float(battery.storageCapacity[index])
            if not math.isfinite(capacity) or capacity < 0:
                raise ValueError("NATIVE_BATTERY_STATUS_CAPACITY_INVALID")
            if "battery_power_flow" in recorder_map:
                flow = recorder_map["battery_power_flow"]
                for field in ("terminal_power_w", "rejected_charge_w", "unserved_demand_w"):
                    row[f"eps.battery.{field}"] = float(getattr(flow, field)[index])
                for field in ("charge_limit_w", "discharge_limit_w"):
                    value = float(getattr(flow, field)[index])
                    row[f"eps.battery.{field}"] = value if math.isfinite(value) else None
            if (tracker := recorder_map.get("solar_tracker")) is not None:
                row["eps.solar_tracker.tracking"] = int(tracker.tracking[index])
                row["eps.solar_tracker.slew_rate_rad_s"] = float(tracker.slew_rate_rad_s[index])
                alignment = float(tracker.sun_alignment_cos[index])
                row["eps.solar_tracker.sun_alignment_cos"] = alignment if alignment >= -1.0 else None
                for axis, value in zip("xyz", tracker.normal_b[index]):
                    row[f"eps.solar_tracker.normal_b_{axis}"] = float(value)
            row.update(branch_power_trace(recorder_map, index))
            if (recovery := recorder_map.get("pdu_recovery")) is not None:
                for key in ("recovery_order_code", "recovery_delay_s", "recovery_waiting_code", "recovery_off_mask",
                            "shed_order_code", "shed_order_override", "adcs_min_soc", "heater_min_soc",
                            "comm_min_soc", "payload_min_soc"):
                    row[f"eps.pdu.{key}"] = float(getattr(recovery, key)[index])
            if (drive := recorder_map.get("installed_load_drive")) is not None:
                row["eps.power_sink.requested"] = int(drive.requested[index])
                row["eps.power_sink.enabled"] = int(drive.enabled[index])
            payload_active = int(recorder_map["payload_status"].deviceStatus[index])
            timing_log = recorder_map.get("payload_sensor_acquisition", recorder_map.get("payload_observation_timing"))
            if timing_log is not None:
                row["payload.instrument.control_mode_code"] = int(timing_log.control_mode_code[index])
                row["payload.instrument.powered"] = int(timing_log.instrument_powered[index])
                row["payload.sensor.frame_rate_hz"] = float(timing_log.frame_rate_hz[index])
                row["payload.sensor.integration_time_s"] = float(timing_log.integration_time_s[index])
                row["payload.observation_phase"] = int(timing_log.phase[index])
                row["payload.observation_duty"] = float(timing_log.duty[index])
                row["payload.observation_expected_power_w"] = float(timing_log.average_power_w[index])
                row["payload.cumulative_observation_data_bits"] = float(timing_log.cumulative_bits[index])
                if "payload_sensor_acquisition" in recorder_map:
                    row["payload.sensor.off_axis_deg"] = float(timing_log.sensor_angle_deg[index])
                    row["payload.sensor.target_in_fov"] = bool(timing_log.sensor_in_view[index])
                    row["payload.sensor.cumulative_frames"] = int(timing_log.frames[index])
                    row["payload.sensor.sequence.status_code"] = int(timing_log.sequence_status[index])
                    row["payload.sensor.sequence.target_frames"] = int(timing_log.sequence_target_frames[index])
                    row["payload.sensor.sequence.acquired_frames"] = int(timing_log.sequence_acquired_frames[index])
                    stopped_s = float(timing_log.sequence_stopped_s[index])
                    row["payload.sensor.sequence.stopped_s"] = stopped_s if stopped_s >= 0 else None
            downlink_active = int(recorder_map["downlink_status"].deviceStatus[index])
            row.update({
                "eps.solar_array_power_w": float(recorder_map["panel"].netPower[index]),
                "eps.battery_energy_j": float(battery.storageLevel[index]),
                "eps.battery_capacity_j": capacity,
                "eps.effective_battery_capacity_wh": capacity / 3600.0,
                "eps.battery_capacity_ratio": capacity / max(float(cfg.values.get("battery_capacity_wh", 160.0)) * 3600.0, 1.0e-12),
                "eps.solar_array_efficiency_ratio": _active_event_ratio(
                    cfg.events, row["time_s"], effect="solar_panel_efficiency_loss",
                    parameter_names=("remaining_efficiency_ratio", "remaining_ratio"),
                    active_default=0.5,
                ),
                "thermal.radiator_rejection_ratio": _active_event_ratio(
                    cfg.events, row["time_s"], effect="thermal_radiator_rejection_loss",
                    parameter_names=("remaining_rejection_ratio", "remaining_ratio"),
                    active_default=0.5,
                ),
                "eps.battery_energy_wh": float(battery.storageLevel[index]) / 3600.0,
                # A complete capacity-loss event leaves no usable charge.
                "eps.battery_soc": float(battery.storageLevel[index]) / capacity if capacity else 0.0,
                "eps.net_power_w": float(battery.currentNetPower[index]),
                "eps.power_sink.demand_w": -float(recorder_map["installed_power_load"].netPower[index])
                    if "installed_power_load" in recorder_map else 0.,
                "eps.loads.adcs_power_w": sum(
                    max(0.0, -float(recorder_map[f"adcs_power_{wheel_index}"].netPower[index]))
                    for wheel_index in range(rw_power_wheel_count)
                ),
                "eps.loads.payload_power_w": max(0.0, -float(recorder_map["payload_power"].netPower[index])),
                "eps.loads.comm_power_w": (
                    max(0.0, -float(recorder_map["downlink_power"].netPower[index]))
                    + max(0.0, -float(recorder_map["comm_base_power"].netPower[index]))
                ),
                "eps.pdu.payload_enabled": int(recorder_map["pdu_payload_status"].deviceStatus[index]),
                "eps.pdu.adcs_enabled": int(recorder_map["pdu_adcs_status"].deviceStatus[index]),
                "eps.pdu.comm_enabled": int(recorder_map["pdu_comm_status"].deviceStatus[index]),
                "eps.pdu.heater_enabled": int(recorder_map["pdu_heater_status"].deviceStatus[index]),
                "mission.mode_code": int(recorder_map["mission_mode"].deviceStatus[index]),
                "mission.payload_requested": int(recorder_map["payload_request"].deviceCmd[index]),
                "mission.downlink_requested": int(recorder_map["downlink_request"].deviceCmd[index]),
                "payload.active": payload_active,
                "payload.generated_bps": max(float(recorder_map["instrument"].baudRate[index]), 0.0),
                "payload.generated_data_bits": max(float(recorder_map["instrument"].baudRate[index]), 0.0) * sample_interval_s,
                "comm.command_permitted": downlink_active,
                "comm.geometric_access": int(recorder_map["ground_access"].hasAccess[index]),
                "comm.native_cnr": max(float(native_link.CNR1[index]), float(native_link.CNR2[index])),
                "comm.link_budget.carrier_frequency_hz": carrier_hz,
                "comm.link_budget.free_space_path_loss_db": free_space_path_loss_db(link_range_m, carrier_hz)
                    if math.isfinite(link_range_m) and link_range_m > 0 and carrier_hz > 0 else None,
                "comm.gated_cnr": max(float(recorder_map["gated_link_budget"].CNR1[index]), float(recorder_map["gated_link_budget"].CNR2[index])),
                "comm.active": int(recorder_map["downlink_handling"].linkActive[index]),
                "comm.tx_enabled": tx_enabled,
                "comm.transmitter.configured_rf_power_w": configured_rf_power_w,
                "comm.transmitter.actual_rf_power_w": configured_rf_power_w if tx_enabled else 0.0,
                "comm.transmitter.installed_rf_power_w": installed_rf_power_w,
                "comm.idle_enabled": int(recorder_map["comm_idle_status"].deviceStatus[index]),
                "comm.downlink_bps": max(float(recorder_map["downlink_handling"].deliveredDataRate[index]), 0.0),
                "comm.downlink_rate_bps": max(float(recorder_map["downlink_handling"].deliveredDataRate[index]), 0.0),
                "comm.attempted_rate_bps": max(float(recorder_map["downlink_handling"].attemptedDataRate[index]), 0.0),
                "comm.dropped_rate_bps": max(float(recorder_map["downlink_handling"].droppedDataRate[index]), 0.0),
                "comm.ber": max(float(recorder_map["downlink_handling"].ber[index]), 0.0),
                "comm.per": max(float(recorder_map["downlink_handling"].per[index]), 0.0),
                "comm.downlinked_bits": max(float(recorder_map["downlink_handling"].deliveredDataRate[index]), 0.0) * sample_interval_s,
                "comm.cumulative_delivered_bits": float(recorder_map["downlink_handling"].cumulativeDeliveredBits[index]),
                "label.power_safe_mode_engaged": bool(recorder_map["safe_mode_status"].deviceStatus[index]),
                "data.storage_bits": float(storage.storageLevel[index]),
                "data.storage_capacity_bits": float(storage.storageCapacity[index]),
                "data.net_baud_bps": float(storage.currentNetBaud[index]),
                "data.downlink_node_baud_bps": float(recorder_map["downlink_node"].baudRate[index]),
                "thermal.safe": int(recorder_map["thermal_status"].deviceStatus[index]),
                "thermal.payload_temp_k": float(recorder_map["thermal_temp_payload"].temperature[index]),
                "thermal.payload_temp_c": float(recorder_map["thermal_temp_payload"].temperature[index]) - 273.15,
            })
            ledger = recorder_map["storage_balance"]
            if ledger.valid[index]:
                row.update({
                    "data.cumulative_offered_bits": int(ledger.offered_bits[index]),
                    "data.cumulative_admitted_bits": int(ledger.admitted_bits[index]),
                    "data.cumulative_withdrawn_bits": int(ledger.withdrawn_bits[index]),
                })
                if ledger.steps[index] > 0:
                    row["data.max_abs_storage_balance_error_bits"] = float(ledger.max_error_bits[index])
            else:
                # A missed dynamics tick invalidates the cumulative evidence until reset.
                row["data.max_abs_storage_balance_error_bits"] = None
            if "installed_radio" in recorder_map:
                from subsystems.comm_data.installed_radio import InstalledRadio, antenna_trace, station_trace
                radio_log = recorder_map["installed_radio"]
                row.update({f"comm.radio.{key}": float(getattr(radio_log, key)[index]) for key in InstalledRadio.quantities})
                row.update(antenna_trace(radio_log, index))
                row.update(station_trace(radio_log, index))
                row["comm.geometric_access"] = int(radio_log.visible_station_count[index] > 0)
            if (mount := recorder_map.get("antenna_mount")) is not None:
                row["comm.antenna.mount.tracking"] = bool(mount.tracking[index])
                for name in ("off_boresight_deg", "slew_rate_deg_s", "travel_deg"):
                    value = float(getattr(mount, name)[index])
                    row[f"comm.antenna.mount.{name}"] = value if math.isfinite(value) else None
            station_selection = recorder_map.get("ground_station_selector")
            selected_station = int(station_selection.selected_station[index]) if station_selection is not None else int(
                bool(recorder_map["ground_access"].hasAccess[index])
            )
            row["comm.radio.selected_station"] = selected_station
            row["comm.radio.requested_station"] = (
                int(station_selection.requested_station[index]) if station_selection is not None else 0
            )
            row["comm.radio.station_count"] = (
                int(station_selection.station_count[index]) if station_selection is not None else 1
            )
            if station_selection is not None:
                from subsystems.comm_data.installed_radio import station_trace

                row.update(station_trace(station_selection, index))
                row["comm.geometric_access"] = int(station_selection.visible_station_count[index] > 0)
                row["comm.radio.visible_station_count"] = int(station_selection.visible_station_count[index])
                row["comm.radio.eligible_station_count"] = int(station_selection.eligible_station_count[index])
            # The selector forwards site 1's position when no station is eligible.
            # Keep it out of the public telemetry until a station is selected.
            position = recorder_map["selected_ground_state"].r_LN_N[index] if selected_station else (None, None, None)
            for axis, value in zip("xyz", position, strict=True):
                row[f"comm.radio.selected_station_position_m_{axis}"] = float(value) if value is not None else None
            if "rf_margin" in recorder_map:
                from components.link_budget.margin import margin_trace
                from components.transmitter.modcod import modcod_trace
                margin_log = recorder_map["rf_margin"]
                row.update(margin_trace(margin_log, index))
                required_ebn0_db = float(margin_log.required_ebn0_db[index])
                row["comm.link_budget.required_ebn0_db"] = required_ebn0_db if math.isfinite(required_ebn0_db) else None
                row["comm.link_budget.minimum_margin_db"] = float(margin_log.minimum_margin_db[index])
                row["comm.link_budget.threshold_override"] = bool(margin_log.threshold_override[index])
                row.update(modcod_trace(recorder_map["rf_margin"], index))
                if hasattr(recorder_map["rf_margin"], "transmitter_mode_code"):
                    from components.transmitter.startup import startup_trace
                    row.update(startup_trace(recorder_map["rf_margin"], index))
                    row["comm.transmitter.mode_code"] = int(recorder_map["rf_margin"].transmitter_mode_code[index])
            if "fec_delivery" in recorder_map:
                from subsystems.comm_data.fec_delivery import delivery_trace
                row.update(delivery_trace(recorder_map["fec_delivery"], index, row["data.storage_bits"]))
            if hasattr(ledger, "write_limited_bits"):
                from subsystems.comm_data.installed_storage import STORAGE_TOTAL_FIELDS, storage_counter_fields

                row.update({f"comm.storage.partition_{n}.stored_bits": float(bits)
                            for n, bits in enumerate(storage.storedData[index], 1)})
                for field, attr in (*storage_counter_fields(len(storage.storedData[index])), *STORAGE_TOTAL_FIELDS):
                    value = float(getattr(ledger, attr)[index])
                    row[field] = None if "_range_" in attr and value < 0 else value
            if cfg.values.get("storage_queue_routes"):
                from subsystems.comm_data.installed_queues import queue_counter_fields
                packet_mode = cfg.values.get("storage_queue_packet_size_bits") is not None
                row.update({field: float(getattr(ledger, attr)[index])
                            for field, attr in queue_counter_fields(len(cfg.values["storage_queue_routes"]), packet_mode)})
                if packet_mode:
                    rate = float(ledger.packet_delivered_bps[index])
                    delivered = float(ledger.withdrawn_bits[index])
                    previous = float(ledger.withdrawn_bits[index - 1]) if index else 0.0
                    row.update({
                        "comm.downlink_bps": rate,
                        "comm.downlink_rate_bps": rate,
                        "comm.downlinked_bits": delivered - previous,
                        "comm.cumulative_delivered_bits": delivered,
                    })
            heater_electrical_power_w = 0.0
            for thermal_node_name in ("battery", "electronics", "payload", "adcs", "structure", "solar_panel", "comm", "propulsion"):
                heater_key = f"thermal_heater_electrical_{thermal_node_name}"
                if heater_key in recorder_map:
                    heater_power_w = max(0.0, -float(recorder_map[heater_key].netPower[index]))
                    row[f"eps.loads.{thermal_node_name}_thermostat_power_w"] = heater_power_w
                    heater_electrical_power_w += heater_power_w
                temp_key = f"thermal_temp_{thermal_node_name}"
                safe_key = f"thermal_safe_{thermal_node_name}"
                if temp_key in recorder_map:
                    row[f"thermal.{thermal_node_name}_temp_k"] = float(recorder_map[temp_key].temperature[index])
                    row[f"thermal.{thermal_node_name}_safe"] = int(recorder_map[safe_key].deviceStatus[index])
                flow_key = f"thermal_flow_{thermal_node_name}"
                if flow_key in recorder_map:
                    flow = recorder_map[flow_key]
                    row[f"thermal.node_heat_input_{thermal_node_name}_w"] = float(flow.last_heat_input_w[index])
                    row[f"thermal.node_conduction_net_{thermal_node_name}_w"] = float(flow.last_conduction_net_w[index])
            # Heater electrical load is the sum of the actual thermal heater
            # electricalPowerOutMsg recorders, not a parallel PDU-status proxy.
            row["eps.loads.heater_power_w"] = heater_electrical_power_w
            for branch in ("bus", "adcs", "payload", "comm", "heater"):
                row[f"eps.branch.{branch}_power_w"] = 0.0
            for key, recorder in recorder_map.items():
                if key.startswith("branch_actual_"):
                    branch = key.removeprefix("branch_actual_").split("_", 1)[0]
                    field = f"eps.branch.{branch}_power_w"
                    row[field] += max(0.0, -float(recorder.netPower[index]))
            for branch in ("adcs", "payload", "comm", "heater"):
                row.setdefault(f"eps.pdu.{branch}_delivered_power_w", row[f"eps.branch.{branch}_power_w"])
            row["eps.branch.total_power_w"] = max(
                0.0, float(recorder_map["panel"].netPower[index]) - row["eps.net_power_w"]
            )
            for key, recorder in recorder_map.items():
                if key.startswith("thermal_radiator_control_"):
                    name = key.removeprefix("thermal_radiator_control_")
                    row[f"thermal.radiator.{name}.deployable"] = int(recorder.deployable[index])
                    row[f"thermal.radiator.{name}.mode_code"] = int(recorder.control_mode_code[index])
                if not key.startswith("thermal_heater_loop_"):
                    continue
                circuit = key.removeprefix("thermal_heater_loop_")
                fields = ("sensor_code", "target_code", "mode_code", "heater_on", "node_temp_k",
                          "setpoint_k", "hysteresis_k", "max_power_w", "power_w", "delivered_heat_w")
                for field, sampled in zip(fields, recorder.control_sample[index]):
                    value = bool(sampled) if field == "heater_on" else float(sampled)
                    row[f"thermal.heater_loop.{circuit}.{field}"] = value
                    if circuit == "battery":
                        row[f"thermal.heater.{field}"] = value
            battery_flow = recorder_map["thermal_flow_battery"]
            battery_heat_bridge = recorder_map.get("thermal_flow_battery_bridge")
            heater_heat = float(battery_heat_bridge.last_heater_heat_w[index]) if battery_heat_bridge is not None else 0.0
            conduction = float(battery_flow.last_conduction_net_w[index])
            radiation = float(battery_flow.last_radiation_net_w[index])
            net_heat = float(battery_flow.last_net_heat_w[index])
            row.update({
                "thermal.battery.heater_heat_w": heater_heat,
                "thermal.battery.conduction_net_w": conduction,
                "thermal.battery.radiation_net_w": radiation,
                "thermal.battery.other_heat_w": net_heat - heater_heat - conduction - radiation,
                "thermal.battery.net_heat_w": net_heat,
            })
            if "propulsion_fuel" in recorder_map:
                fuel_rec = recorder_map["propulsion_fuel"]
                fuel_mass_kg = float(fuel_rec.fuelMass[index])
                thrust_forces = []
                thrust_factors = []
                for key in sorted(name for name in recorder_map if name.startswith("propulsion_thruster_")):
                    thruster_rec = recorder_map[key]
                    thrust_forces.append(float(thruster_rec.thrustForce[index]))
                    unit_index = len(thrust_forces) - 1
                    nominal = nominal_ratings[unit_index]
                    row[f"propulsion.thruster_available_ratio_{unit_index}"] = (
                        float(thruster_rec.maxThrust[index]) / nominal if nominal else 0.0
                    )
                    rating = float(thruster_rec.maxThrust[index])
                    factor = thrust_forces[-1] / rating if rating > 0. else 0.
                    thrust_factors.append(factor)
                command_widths = recorder_map["propulsion_burn_command"].OnTimeRequest[index]
                if "transfer_phase" in recorder_map:
                    row["transfer.phase"] = int(recorder_map["transfer_phase"].deviceStatus[index])
                if "burn_battery" in recorder_map:
                    source = recorder_map["burn_battery"]
                    decision_soc = float(source.storageLevel[index]) / max(float(source.storageCapacity[index]), 1e-12)
                    threshold = float(cfg.values.get("propulsion_min_burn_soc", .30))
                    row.update({
                        "propulsion.decision_soc": decision_soc,
                        "propulsion.min_burn_soc": threshold,
                        "propulsion.soc_permitted": int(decision_soc >= threshold),
                        "propulsion.mission_inhibit": int(recorder_map["burn_inhibit"].deviceStatus[index]),
                        "propulsion.decision_safe_mode": int(recorder_map["burn_safe"].deviceStatus[index]),
                        "propulsion.decision_safe_reasons": int(recorder_map["burn_reasons"].deviceStatus[index]),
                        "mission.safe_reasons": int(recorder_map["safe_reasons"].deviceStatus[index]),
                    })
                authorized_mask = int(recorder_map["propulsion_authorization"].deviceStatus[index])
                row.update({
                    "propulsion.enabled": 1,
                    "propulsion.burn_active": int(recorder_map["propulsion_burn_status"].deviceStatus[index]),
                    "propulsion.burn_permitted": int(recorder_map["propulsion_permission"].deviceStatus[index]),
                    "propulsion.burn_request_status": int(recorder_map["propulsion_manual_request_status"].deviceStatus[index]),
                    "propulsion.thruster_count": len(thrust_forces),
                    "propulsion.min_pulse_s": float(cfg.values.get("propulsion_min_pulse_s", 0.05)),
                    "propulsion.burn_command_on_time_s": max(
                        (float(value) for value in command_widths),
                        default=0.0,
                    ),
                    "propulsion.nominal_burn_command_on_time_s": max(
                        float(cfg.values.get("propulsion_burn_on_time_s", 0.0)),
                        0.0,
                    ),
                    "propulsion.fuel_mass_kg": fuel_mass_kg,
                    "propulsion.fuel_tank.usable_mass_kg": max(0., fuel_mass_kg - pressure_config.unusable_residual_kg),
                    "propulsion.fuel_tank.pressure_pa": pressure_from_mass(fuel_mass_kg, pressure_config),
                    "propulsion.initial_propellant_kg": propulsion_initial_mass_kg,
                    "propulsion.propellant_used_kg": max(0.0, propulsion_initial_mass_kg - fuel_mass_kg),
                    "propulsion.fuel_mass_dot_kg_s": float(fuel_rec.fuelMassDot[index]),
                    "propulsion.total_thrust_n": sum(thrust_forces),
                    "propulsion.max_thrust_factor": max(thrust_factors, default=0.0),
                    "propulsion.electrical_power_w": sum(
                        max(0.0, -float(recorder_map[f"propulsion_power_{i}"].netPower[index]))
                        for i in range(len(thrust_factors))
                    ),
                    "propulsion.thrust_force_n_0": thrust_forces[0] if thrust_forces else 0.0,
                    "propulsion.thrust_force_n_1": thrust_forces[1] if len(thrust_forces) > 1 else 0.0,
                })
                if "propulsion_feed_status" in recorder_map:
                    row["propulsion.fuel_tank.feed_open"] = bool(
                        recorder_map["propulsion_feed_status"].deviceStatus[index]
                    )
                for thruster_index, factor in enumerate(thrust_factors):
                    row[f"propulsion.thruster_authorized_{thruster_index}"] = int(bool(authorized_mask & (1 << thruster_index)))
                    row[f"propulsion.thruster_command_on_time_s_{thruster_index}"] = float(command_widths[thruster_index])
                    row[f"propulsion.thrust_force_n_{thruster_index}"] = thrust_forces[thruster_index]
                    row[f"propulsion.thrust_factor_{thruster_index}"] = factor
                    row[f"propulsion.electrical_power_w_{thruster_index}"] = max(
                        0.0, -float(recorder_map[f"propulsion_power_{thruster_index}"].netPower[index]),
                    )
            else:
                row["propulsion.enabled"] = 0
                row["propulsion.burn_request_status"] = 0
                row["propulsion.thruster_count"] = 0
                row["propulsion.min_pulse_s"] = float(cfg.values.get("propulsion_min_pulse_s", 0.05))
        for unit in (1, 2):
            timing_key = f"imu_timing_{unit}"
            if timing_key in recorder_map:
                timing = recorder_map[timing_key]
                for metric in ("sample_time_s", "sample_age_s"):
                    value = float(getattr(timing, metric)[index])
                    row[f"adcs.imu_{unit}.{metric}"] = value if value >= 0 else None
                prefix = f"adcs.sensor_timing.imu.{unit}."
                for key in ("period_s", "sample_time_s", "last_output_s", "reset_count", "valid"):
                    row[prefix + key] = float(getattr(timing, key)[index])
            for kind in ("mag", "css"):
                if (timing := recorder_map.get(f"{kind}_timing_{unit}")) is not None:
                    prefix = f"adcs.sensor_timing.{kind}.{unit}."
                    for key in ("period_s", "sample_time_s", "last_output_s", "reset_count", "valid"):
                        row[prefix + key] = float(getattr(timing, key)[index])
            for kind, channels in (("imu", ("imu_gyro", "imu_accel")), ("mag", ("mag",)), ("css", ("css",))):
                calibration_record = recorder_map.get(f"{kind}_timing_{unit}")
                if calibration_record is None:
                    continue
                calibration = calibration_record.applied_calibration[index]
                for offset, channel in enumerate(channels):
                    axes = "x" if channel == "css" else "xyz"
                    for axis, value in zip(axes, calibration[3 * offset:3 * offset + 3]):
                        row[f"adcs.sensor_calibration.{channel}.{unit}.{axis}"] = float(
                            value * (1e6 if channel == "mag" else 1.0))
            exposure_key = f"star_exposure_{unit}"
            if exposure_key in recorder_map:
                exposure = recorder_map[exposure_key]
                for metric in ("sample_time_s", "sample_age_s", "sun_separation_deg"):
                    value = float(getattr(exposure, metric)[index])
                    row[f"adcs.star_tracker_{unit}.{metric}"] = value if value >= 0 else None
                for metric in ("valid", "sun_excluded"):
                    row[f"adcs.star_tracker_{unit}.{metric}"] = bool(getattr(exposure, metric)[index])
                prefix = f"adcs.sensor_timing.star.{unit}."
                for key, source in (("period_s", "period"), ("last_output_s", "last_output_s"),
                                    ("reset_count", "reset_count"), ("valid", "valid"),
                                    ("sample_time_s", "sample_time_s")):
                    row[prefix + key] = float(getattr(exposure, source)[index])
                for axis, value in zip("xyz", exposure.applied_alignment_deg[index]):
                    row[f"adcs.sensor_calibration.star.{unit}.{axis}"] = float(value)
        if "mission_timeline_status" in recorder_map:
            row.update({
                "mission.timeline.status": int(recorder_map["mission_timeline_status"].deviceStatus[index]),
                "mission.timeline.completed_steps": int(recorder_map["mission_timeline_completed"].deviceStatus[index]),
                "mission.timeline.remaining_steps": int(recorder_map["mission_timeline_remaining"].deviceStatus[index]),
                "mission.timeline.total_steps": int(recorder_map["mission_timeline_total"].deviceStatus[index]),
            })
        rows.append(row)

    return rows


def _star_exposure_settings(values, tracker_index, step_s):
    def setting(name, default=None):
        key = "star_tracker_" + name
        return values.get(("second_" if tracker_index else "") + key, values.get(key, default))

    exposure = setting("exposure_time_s", 0.)
    delay = setting("output_delay_s", 0.)
    period = setting("frame_period_s")
    exclusion = setting("sun_exclusion_angle_deg")
    if period is None and not exposure and not delay and exclusion is None:
        return None
    period = period if period is not None else exposure or step_s
    if (not all(math.isfinite(value) for value in (period, exposure, delay)) or
            period <= 0 or not 0 <= exposure <= period or delay < 0 or
            (exclusion is not None and (not math.isfinite(exclusion) or not 0 <= exclusion <= 180))):
        raise ValueError(f"{tracker_index + 1} 号星敏的曝光时间须不超过曝光周期，延迟须非负，太阳规避半角须在 0 至 180° 之间")
    return period, exposure, delay, exclusion


def validate_native_sampling(step_s: float, sample_s: float) -> None:
    """Native recorders run on dynamics ticks; never round their cadence up."""
    if not (math.isfinite(step_s) and math.isfinite(sample_s)) or step_s < 1.0e-4:
        raise ValueError('NATIVE_SAMPLING_INVALID: step_s must be finite and at least 0.0001 s')
    # Match Basilisk macros.sec2nano, including its nearest-nanosecond rounding.
    step_ns = int(step_s * 1e9 + .5)
    sample_ns = int(sample_s * 1e9 + .5)
    if sample_ns < step_ns or sample_ns % step_ns:
        raise ValueError('NATIVE_SAMPLING_MISALIGNED: sample_s must be an integer multiple of step_s')


@dataclass(frozen=True)
class UnifiedRuntimeConfig:
    capability_id: str
    duration_s: float
    step_s: float
    sample_s: float
    adcs_only: bool
    values: dict[str, Any]
    events: tuple[BSKEventSpec, ...]
    required_couplings: tuple[str, ...] = ()
    telemetry_streams: tuple[dict[str, Any], ...] = ()
    execution_stops_s: tuple[float, ...] = ()
    execution_controller: Any = None
    # Only opt-in persistent interactive sessions may extend beyond setup duration.
    interactive_unbounded: bool = False
    # Only the trusted local native Vizard exporter may set this. Not a TaskSpec
    # parameter or HTTP API path. Disabled in persistent/interactive sessions.
    vizard_save_file: str | None = None
    transfer_plan: dict | None = None
    # In-process V3 only. Never accepted from task values or command payloads.
    twin_power_profile: Any = None
    twin_thermal_profile: Any = None
    twin_attitude_profile: Any = None
    twin_initial_state: Any = None

    def __post_init__(self) -> None:
        validate_native_sampling(self.step_s, self.sample_s)
        for stream in self.telemetry_streams:
            validate_native_sampling(self.step_s, float(stream.get('sample_s', self.sample_s)))


def _fusion_units(values):
    result = {}
    for sensor, count_key, default in (
        ("imu", "installed_imus", "installed"), ("star", "installed_star_trackers", "installed"),
        ("mag", "installed_magnetometers", "first"), ("css", "installed_sun_sensors", "off"),
    ):
        selection = values.get(f"fusion_{sensor}_units", default)
        count = values.get(count_key, 1)
        choices = {"first": (1,), "second": (2,), "both": (1, 2)}
        if default == "installed":
            choices["installed"] = tuple(range(1, count + 1))
        if default == "off":
            choices["off"] = ()
        if selection not in choices or any(n > count for n in choices[selection]):
            raise ValueError(f"fusion_{sensor}_units：所选编号超出装机范围")
        result[sensor] = choices[selection]
    return result


class UnifiedNativeRuntime:
    """Build and execute the native mixed-origin Basilisk model graph."""

    OFFICIAL_MODULES = (
        "spacecraft", "reaction_wheels", "eclipse", "star_tracker", "imu", "coarse_sun_sensor",
        "magnetic_field", "magnetometer", "inertial_guidance", "attitude_error",
        "mrp_feedback", "rw_motor_torque",
    )
    WHOLE_OFFICIAL_MODULES = (
        "solar_panel", "bus_power", "reaction_wheel_power", "antenna_power",
        "battery", "payload_instrument", "transmitter", "storage", "payload_thermal",
    )
    PROJECT_MODULES = (
        "project_native_event_status", "project_imu_fault_injector",
        "project_adcs_sensor_fusion", "project_rw_command_fault_manager",
        "project_star_tracker_fault_injector", "project_sun_vector_fault_injector",
        "project_power_data_mode_gate", "project_whole_parameter_event_controller",
        "project_comm_downlink_status_adapter",
    )

    def __init__(
        self, config: UnifiedRuntimeConfig, *,
        _test_only_fresh_native_graph_probe: Any = None,
    ) -> None:
        self.config = config
        for event in config.events:
            validate_thruster_event(event, config.values)
            validate_sensor_event(event, config.values)
            validate_drive_event(event, config.values)
            validate_branch_trip(event)
            if event.effect in RW_COMMAND_EVENT_EFFECTS:
                axes = _reaction_wheel_axes(str(config.values.get("rw_configuration", "orthogonal_3")))
                _validate_wheel_target(event, len(axes))
        # Isolated test process only. This hook never appears in TaskSpec,
        # the persistent runtime, HTTP handlers or a recoverable checkpoint.
        if _test_only_fresh_native_graph_probe is not None:
            if (
                not callable(_test_only_fresh_native_graph_probe)
                or config.execution_controller is not None
                or config.interactive_unbounded
            ):
                raise ValueError("R9D_NATIVE_TEST_PROBE_NOT_PERMITTED")
        self._test_only_fresh_native_graph_probe = _test_only_fresh_native_graph_probe

    def run(self) -> SimulationResult:
        from .orbital_environment import NativeOrbitalEnvironment
        from .srp_environment import NativeSrpSelection
        # Reject unsupported SRP selections before scheduling any native physics.
        self._srp_selection = NativeSrpSelection.from_values(
            self.config.values,
            environment_profile=str(self.config.values.get("environment_profile", "simplified")),
            adcs_only=self.config.adcs_only,
        )
        with NativeOrbitalEnvironment(self.config.values, self.config.duration_s) as environment:
            self._orbital_environment = environment
            return self._run()

    def _run(self) -> SimulationResult:
        from Basilisk.architecture import messaging  # type: ignore
        from .project_native_modules import (
            AdcsSensorFusion,
            EarthHorizonSensor,
            ImuFaultInjector,
            NativeEventStatus,
            NativeRfDownlinkGate,
            StorageBalanceObserver,
            PowerDataModeGate,
            PropulsionBurnController,
            ReactionWheelCommandFaultManager,
            ReactionWheelSpeedFaultInjector,
            StarTrackerFaultInjector,
            SunDirectionSensor,
            SunVectorFaultInjector,
            WholeSpacecraftParameterEventController,
        )
        from Basilisk.fswAlgorithms import attTrackingError, inertial3D, mrpFeedback, rwMotorTorque  # type: ignore
        from Basilisk.simulation import (  # type: ignore
            coarseSunSensor,
            dragDynamicEffector,
            eclipse,
            imuSensor,
            msisAtmosphere,
            magneticFieldCenteredDipole,
            magnetometer,
            reactionWheelStateEffector,
            radiationPressure,
            simpleBattery,
            simpleInstrument,
            simplePowerSink,
            simpleSolarPanel,
            simpleStorageUnit,
            spaceWeatherData,
            spacecraft,
            starTracker,
            zeroWindModel,
        )
        from Basilisk.utilities import (  # type: ignore
            RigidBodyKinematics, SimulationBaseClass, macros, orbitalMotion, simHelpers, simIncludeGravBody, simIncludeRW,
        )

        cfg = self.config
        if cfg.vizard_save_file is not None and (cfg.execution_controller is not None or cfg.interactive_unbounded):
            raise ValueError("VIZARD_NATIVE_RECORDING_FINITE_ONLY")
        values = cfg.values
        sim = SimulationBaseClass.SimBaseClass()
        process_name = "UnifiedNativeProcess"
        task_name = "UnifiedNativeTask"
        process = sim.CreateNewProcess(process_name)
        native_task = sim.CreateNewTask(task_name, macros.sec2nano(cfg.step_s))
        process.addTask(native_task)
        instantiated: list[dict[str, str]] = []
        connections: list[str] = []
        record_sources: list[str] = []

        def add(model: Any, tag: str, source: str, priority: int) -> Any:
            model.ModelTag = tag
            sim.AddModelToTask(task_name, model, None, priority)
            instantiated.append({"tag": tag, "source": source})
            return model

        def connected(source: str, target: str) -> None:
            connections.append(f"{source}->{target}")

        event_status = NativeEventStatus(cfg.events)
        add(event_status, "project_native_event_status", "basilisk_project_native", 110)

        sc = spacecraft.Spacecraft()
        sc.hub.mHub = float(values.get("spacecraft_mass_kg", 100.0))
        # Configurable diagonal rigid-body inertia in the body B frame.
        # Preserve the historical nominal values when omitted; mass is a
        # separate independent input and never silently rescales inertia.
        inertia = [float(values.get(f"spacecraft_inertia_{axis}_kg_m2", default))
                   for axis, default in (("xx", 100.0), ("yy", 80.0), ("zz", 60.0))]
        if any(not math.isfinite(moment) or not 0. < moment <= 10000. for moment in inertia):
            raise ValueError("NATIVE_SPACECRAFT_PRINCIPAL_INERTIA_INVALID")
        xx, yy, zz = inertia
        if xx >= yy + zz or yy >= xx + zz or zz >= xx + yy:
            raise ValueError("NATIVE_SPACECRAFT_PRINCIPAL_INERTIA_TRIANGLE_VIOLATION")
        sc.hub.IHubPntBc_B = [[xx, 0.0, 0.0], [0.0, yy, 0.0], [0.0, 0.0, zz]]
        gravity_factory = simIncludeGravBody.gravBodyFactory()
        earth = gravity_factory.createEarth()
        if cfg.transfer_plan:
            earth.mu = cfg.transfer_plan["earth_mu_m3_s2"]
        standalone_j2 = (cfg.transfer_plan.get("j2") if cfg.transfer_plan else
                         not cfg.adcs_only and values.get("propulsion_transfer_j2", False))
        if standalone_j2 and self._orbital_environment.profile == "simplified":
            from .orbital_environment import THIRD_PARTY_DIR
            from pathlib import Path as AssetPath
            from os import getenv
            asset = AssetPath(getenv("SAT_SIM_ASSET_ROOT",str(THIRD_PARTY_DIR))) / "gravity" / "GGM03S-J2-only.txt"
            if not asset.is_file() and not getenv("SAT_SIM_ASSET_ROOT"):
                # Lite distribution includes the same normalized GGM03S C20 only.
                asset = AssetPath(__file__).resolve().parents[1] / "orbit" / "earth-j2.txt"
            if not asset.is_file():
                raise ValueError("缺少地球 J2 引力系数文件")
            earth.useSphericalHarmonicsGravityModel(str(asset),2)
        earth.isCentralBody = True
        self._orbital_environment.configure_gravity(gravity_factory, earth, sc, add)
        elements = orbitalMotion.ClassicElements()
        elements.a = float(values.get("orbit_radius_m", 7_000_000.0))
        elements.e = float(values.get("eccentricity", 0.001))
        elements.i = math.radians(float(values.get("inclination_deg", 35.0)))
        elements.Omega = math.radians(float(values.get('raan_deg', 0.0)))
        elements.omega = math.radians(float(values.get('arg_perigee_deg', 0.0)))
        elements.f = float(values.get("initial_true_anomaly_rad", 0.0))
        position, velocity = orbitalMotion.elem2rv(earth.mu, elements)
        if cfg.twin_initial_state is not None:
            position, velocity = cfg.twin_initial_state.position, cfg.twin_initial_state.velocity
        sc.hub.r_CN_NInit = position
        sc.hub.v_CN_NInit = velocity
        initial_error_deg = float(values.get("initial_pointing_error_deg", 8.0))
        sc.hub.sigma_BNInit = [math.tan(math.radians(initial_error_deg) / 4.0), 0.0, 0.0]
        if cfg.twin_initial_state is not None:
            sc.hub.sigma_BNInit = cfg.twin_initial_state.mrp
        initial_body_rate = [
            values.get("initial_body_rate_x_rad_s", 0.01),
            values.get("initial_body_rate_y_rad_s", -0.004),
            values.get("initial_body_rate_z_rad_s", 0.002),
        ]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in initial_body_rate):
            raise ValueError("INITIAL_BODY_RATE_REQUIRES_FINITE_NUMBERS")
        sc.hub.omega_BN_BInit = initial_body_rate
        add(sc, "spacecraft", "basilisk_official_native", 100)

        rw = reactionWheelStateEffector.ReactionWheelStateEffector()
        rw_factory = simIncludeRW.rwFactory()
        rw_axes = _reaction_wheel_axes(str(values.get("rw_configuration", "orthogonal_3")))
        # Native physical installation geometry: do not rewrite the official
        # axis/point pair into a synthetic moment or a telemetry-only setting.
        from .rw_geometry import resolve_rw_geometry
        rw_axes, rw_positions = resolve_rw_geometry(values, rw_axes)
        # R8-C: pass validated initial speeds and torque limits into the
        # *actual* Basilisk reaction-wheel factory (not merely into the
        # downstream fault manager or synthetic telemetry).
        # The downstream native command clamp uses the same value below.
        rw_hardware_u_max = float(values.get("rw_max_torque_nm", 0.2))
        if not math.isfinite(rw_hardware_u_max) or not 0.0 < rw_hardware_u_max <= 0.2:
            raise ValueError("NATIVE_RW_HARDWARE_TORQUE_LIMIT_INVALID")
        if len(rw_axes) != 4 and values.get("rw_max_torque_nm_3") is not None:
            raise ValueError("NATIVE_RW4_TORQUE_LIMIT_REQUIRES_PYRAMID_4")
        rw_hardware_u_max_by_wheel: list[float] = []
        for wheel_index in range(len(rw_axes)):
            raw = values.get(f"rw_max_torque_nm_{wheel_index}", rw_hardware_u_max)
            if type(raw) not in (int, float):
                raise ValueError("NATIVE_RW_PER_WHEEL_TORQUE_LIMIT_INVALID")
            limit = float(raw)
            if not math.isfinite(limit) or not 0.0 < limit <= 0.2:
                raise ValueError("NATIVE_RW_PER_WHEEL_TORQUE_LIMIT_INVALID")
            rw_hardware_u_max_by_wheel.append(limit)
        # Preserve the pre-existing shared-driver rejection contract even
        # when wheel overrides exist; the old finite public API and native
        # regression tests require NATIVE_RW_ELECTRICAL_LIMIT_INVALID.
        for base, default, lower, upper in (
            ("rw_motor_current_limit_a", 10., 0., 20.),
            ("rw_motor_torque_constant_nm_per_a", .02, 0., .2),
        ):
            raw_shared = values.get(base, default)
            if (type(raw_shared) not in (int, float) or not math.isfinite(raw_shared)
                    or not lower <= raw_shared <= upper
                    or (base.endswith("nm_per_a") and raw_shared <= 0.)):
                raise ValueError("NATIVE_RW_ELECTRICAL_LIMIT_INVALID")
        # Validate each electrical driver before constructing native RW and
        # dispatching commands. A nonexistent RW4 must never be silently used.
        if len(rw_axes) != 4 and any(
            values.get(f"{base}_3") is not None
            for base in ("rw_motor_current_limit_a", "rw_motor_torque_constant_nm_per_a")
        ):
            raise ValueError("NATIVE_RW4_ELECTRICAL_REQUIRES_PYRAMID_4")
        rw_currents_a: list[float] = []
        rw_torque_constants: list[float] = []
        for wheel_index in range(len(rw_axes)):
            for base, default, low, high, result_list in (
                ("rw_motor_current_limit_a", 10., 0., 20., rw_currents_a),
                ("rw_motor_torque_constant_nm_per_a", .02, 0., .2, rw_torque_constants),
            ):
                raw = values.get(f"{base}_{wheel_index}", values.get(base, default))
                if type(raw) not in (int, float) or not math.isfinite(raw):
                    raise ValueError("NATIVE_RW_PER_WHEEL_ELECTRICAL_INVALID")
                number = float(raw)
                if not low <= number <= high or (base.endswith("nm_per_a") and number <= 0.):
                    raise ValueError("NATIVE_RW_PER_WHEEL_ELECTRICAL_INVALID")
                result_list.append(number)
        rw_friction_mode = str(values.get("rw_friction_mode", "disabled"))
        rw_coulomb = float(values.get("rw_coulomb_friction_nm", 0.0))
        rw_viscous = float(values.get("rw_viscous_friction_nms", 0.0))
        rw_mount_radius = float(values.get("rw_mount_radius_m", 0.0))
        if rw_friction_mode not in {"disabled", "coulomb_viscous", "per_wheel"}:
            raise ValueError("NATIVE_RW_FRICTION_MODE_INVALID")
        if any(not math.isfinite(x) for x in (rw_coulomb, rw_viscous, rw_mount_radius)):
            raise ValueError("NATIVE_RW_FRICTION_OR_MOUNT_NOT_FINITE")
        if not (0 <= rw_coulomb <= .01 and 0 <= rw_viscous <= .01 and 0 <= rw_mount_radius <= .25):
            raise ValueError("NATIVE_RW_FRICTION_OR_MOUNT_OUT_OF_RANGE")
        if rw_friction_mode == "disabled" and (rw_coulomb > 0 or rw_viscous > 0):
            raise ValueError("NATIVE_RW_FRICTION_DISABLED_REQUIRES_ZERO")
        if rw_friction_mode == "coulomb_viscous" and rw_coulomb == rw_viscous == 0:
            raise ValueError("NATIVE_RW_FRICTION_ENABLED_REQUIRES_NONZERO")
        # Validate every physically instantiated wheel before constructing any
        # Basilisk hardware: three-wheel configurations must never silently
        # accept a nonexistent RW4 parameter (even if its value is zero).
        if len(rw_axes) != 4 and any(
            values.get(f"rw_{kind}_friction_{suffix}_3") is not None
            for kind, suffix in (("coulomb", "nm"), ("viscous", "nms"))
        ):
            raise ValueError("NATIVE_RW4_FRICTION_REQUIRES_PYRAMID_4")
        per_wheel_coefficients: list[tuple[float, float]] = []
        for wheel_index in range(len(rw_axes)):
            coefficients: list[float] = []
            for kind, suffix in (("coulomb", "nm"), ("viscous", "nms")):
                raw = values.get(f"rw_{kind}_friction_{suffix}_{wheel_index}", 0.0)
                try:
                    value = float(raw)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError("NATIVE_RW_PER_WHEEL_FRICTION_INVALID") from exc
                if not math.isfinite(value) or not 0. <= value <= 0.01:
                    raise ValueError("NATIVE_RW_PER_WHEEL_FRICTION_INVALID")
                coefficients.append(value)
            per_wheel_coefficients.append((coefficients[0], coefficients[1]))
        if rw_friction_mode != "per_wheel" and any(
            c > 0. or v > 0. for c, v in per_wheel_coefficients
        ):
            raise ValueError("NATIVE_RW_PER_WHEEL_FRICTION_MODE_MISMATCH")
        if rw_friction_mode == "per_wheel":
            if rw_coulomb > 0. or rw_viscous > 0.:
                raise ValueError("NATIVE_RW_PER_WHEEL_FRICTION_FORBIDS_SHARED")
            if not any(c > 0. or v > 0. for c, v in per_wheel_coefficients):
                raise ValueError("NATIVE_RW_PER_WHEEL_FRICTION_REQUIRES_NONZERO")
        # Preserve the original frictionless nominal hardware and identical
        # legacy group-wide friction when the new mode is not requested.
        if cfg.adcs_only:
            adcs_power_base_w = 12.0
            adcs_drive_efficiency = 0.75
            adcs_max_power_w = 120.0
        else:
            adcs_power_base_w = float(values.get("adcs_power_w", 12.0))
            adcs_drive_efficiency = float(values.get("adcs_drive_efficiency", 0.75))
            adcs_max_power_w = float(values.get("adcs_max_power_w", 120.0))
            if (
                not math.isfinite(adcs_power_base_w)
                or not math.isfinite(adcs_drive_efficiency)
                or not math.isfinite(adcs_max_power_w)
                or adcs_power_base_w < 0.0
                or not 0.0 < adcs_drive_efficiency <= 1.0
                or adcs_max_power_w < adcs_power_base_w
                or adcs_max_power_w <= 0.0
            ):
                raise ValueError("NATIVE_ADCS_POWER_PROFILE_INVALID")
            # adcs_max_power_w is a fail-closed observation envelope below,
            # not a physical RW P_max actuator limit. Leave Basilisk P_max at
            # its native disabled default so this power-accounting change does
            # not silently alter reaction-wheel dynamics.
        rw_actual_masses_kg: list[float] = []
        for index, axis in enumerate(rw_axes):
            if rw_friction_mode == "per_wheel":
                wheel_coulomb, wheel_viscous = per_wheel_coefficients[index]
                # Basilisk supports a frictionless wheel amongst other wheels
                # with friction; disabling it removes unexpected motor drag.
                use_wheel_friction = bool(wheel_coulomb or wheel_viscous)
            else:
                wheel_coulomb, wheel_viscous = rw_coulomb, rw_viscous
                use_wheel_friction = rw_friction_mode == "coulomb_viscous"
            rw_friction_kwargs = ({"useRWfriction": True, "fCoulomb": wheel_coulomb,
                                   "fStatic": 0.0, "betaStatic": -1.0,
                                   "cViscous": wheel_viscous}
                                  if use_wheel_friction else {"useRWfriction": False})
            # The simIncludeRW.rwFactory API uses RPM for Omega, whereas
            # physical telemetry and the operator schema use rad/s.
            # Retain the pre-R8-C baseline physical 100/200/300/400 RPM
            # when a speed was not explicitly specified.
            default_rpm = 100.0 * (index + 1)
            omega_init_rad_s = float(values.get(
                f"rw_initial_speed_rad_s_{index}", default_rpm * (2.0 * math.pi / 60.0),
            ))
            if not math.isfinite(omega_init_rad_s) or abs(omega_init_rad_s) > 500.0:
                raise ValueError("NATIVE_RW_INITIAL_SPEED_INVALID")
            omega_factory_rpm = omega_init_rad_s * (60.0 / (2.0 * math.pi))
            # HR16 allows exactly 50, 75, or 100 N*m*s. Other values cause
            # the upstream rwFactory to terminate the process; reject them
            # here before entering Basilisk. Configures physical Js=H/Omega_max.
            momentum_key = f"rw_max_momentum_nms_{index}"
            momentum_value = values.get(momentum_key, 50)
            if type(momentum_value) not in (int, float) or not math.isfinite(momentum_value) or momentum_value not in (50, 75, 100):
                raise ValueError("NATIVE_RW_HR16_MOMENTUM_UNSUPPORTED")
            official_rw_device = rw_factory.create(
                "Honeywell_HR16", list(axis), maxMomentum=float(momentum_value),
                Omega=omega_factory_rpm, u_max=rw_hardware_u_max_by_wheel[index],
                label=f"RW{index + 1}",
                rWB_B=list(rw_positions[index]),
                **rw_friction_kwargs,
            )
            # For BalancedWheels in pinned Basilisk 2.11, rotor mass is
            # assumed included in hub.mHub/IHub; it is NOT re-counted by the
            # effector when moving rWB_B. Use official wheel.mass for the
            # incremental rigid-body mass relocation below.
            rw_actual_masses_kg.append(float(official_rw_device.mass))
        if any(any(abs(v) > 0. for v in loc) for loc in rw_positions):
            from .rw_geometry import relocated_rw_hub_mass_properties
            new_hub_com_b, new_hub_inertia_b = relocated_rw_hub_mass_properties(
                total_mass_kg=float(sc.hub.mHub),
                nominal_inertia_b=[[inertia[0], 0., 0.],
                                   [0., inertia[1], 0.],
                                   [0., 0., inertia[2]]],
                rw_masses_kg=rw_actual_masses_kg,
                rw_positions_b_m=rw_positions,
            )
            sc.hub.r_BcB_B = list(new_hub_com_b)
            sc.hub.IHubPntBc_B = [list(row) for row in new_hub_inertia_b]
        # RW4 parameters have no physical owner in a three-wheel graph;
        # reject them instead of silently dropping a requested hardware edit.
        if len(rw_axes) != 4 and values.get("rw_initial_speed_rad_s_3") is not None:
            raise ValueError("NATIVE_RW4_INITIAL_SPEED_REQUIRES_PYRAMID_4")
        if len(rw_axes) != 4 and values.get("rw_max_momentum_nms_3") is not None:
            raise ValueError("NATIVE_RW4_MOMENTUM_REQUIRES_PYRAMID_4")
        # Read the official device records before integration changes Omega.
        installed_wheels = [
            {"instance": index + 1,
             "axis_b": np.asarray(device.gsHat_B).reshape(3).tolist(),
             "position_b_m": np.asarray(device.rWB_B).reshape(3).tolist(),
             "initial_speed_rad_s": float(device.Omega)}
            for index, device in enumerate(rw_factory.rwList.values())
        ]
        rw_factory.addToSpacecraft("reaction_wheels", rw, sc)
        add(rw, "reaction_wheels", "basilisk_official_native", 99)
        rw_config = rw_factory.getConfigMessage()
        connected("reaction_wheels", "spacecraft")

        sun_payload = messaging.SpicePlanetStateMsgPayload()
        sun_payload.PositionVector = [149_597_870_700.0, 0.0, 0.0]
        sun_payload.VelocityVector = [0.0, 0.0, 0.0]
        sun_payload.PlanetName = "sun"
        sun_msg = messaging.SpicePlanetStateMsg().write(sun_payload)
        earth_payload = messaging.SpicePlanetStateMsgPayload()
        earth_payload.PositionVector = [0.0, 0.0, 0.0]
        earth_payload.VelocityVector = [0.0, 0.0, 0.0]
        earth_payload.PlanetName = "earth"
        earth_msg = messaging.SpicePlanetStateMsg().write(earth_payload)
        ephemeris = self._orbital_environment.ephemeris_messages()
        if ephemeris is not None:
            sun_msg, earth_msg = ephemeris

        space_weather = None
        atmosphere_model = None
        wind_model = None
        drag_effector = None
        if self._orbital_environment.drag_enabled:
            month_name = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")[self._orbital_environment.epoch.month - 1]
            epoch_string = self._orbital_environment.epoch.strftime(f"%Y {month_name} %d %H:%M:%S.%f")
            epoch_message = simHelpers.timeStringToGregorianUTCMsg(epoch_string)

            # Official Basilisk CelesTrak publisher. It must update before
            # MsisAtmosphere reads its 23 input channels in the same task.
            space_weather = spaceWeatherData.SpaceWeatherData()
            space_weather.loadSpaceWeatherFile(self._orbital_environment.space_weather_asset.path)
            space_weather.epochInMsg.subscribeTo(epoch_message)
            add(space_weather, "space_weather_data", "basilisk_official_native", 98)

            atmosphere_model = msisAtmosphere.MsisAtmosphere()
            atmosphere_model.planetPosInMsg.subscribeTo(earth_msg)
            atmosphere_model.epochInMsg.subscribeTo(epoch_message)
            atmosphere_model.addSpacecraftToModel(sc.scStateOutMsg)
            for message_index in range(23):
                atmosphere_model.swDataInMsgs[message_index].subscribeTo(
                    space_weather.swDataOutMsgs[message_index]
                )
                connected(
                    f"space_weather_data.swDataOutMsgs[{message_index}]",
                    f"msis_atmosphere.swDataInMsgs[{message_index}]",
                )
            add(atmosphere_model, "msis_atmosphere", "basilisk_official_native", 97)
            connected("spice_ephemeris.earth", "msis_atmosphere.planetPosInMsg")
            connected("spacecraft.scStateOutMsg", "msis_atmosphere.scStateInMsgs")

            # ZeroWindModel represents atmospheric co-rotation with Earth.
            # It is not a thermospheric wind model.
            wind_model = zeroWindModel.ZeroWindModel()
            wind_model.planetPosInMsg.subscribeTo(earth_msg)
            wind_model.addSpacecraftToModel(sc.scStateOutMsg)
            add(wind_model, "zero_wind_model", "basilisk_official_native", 96)
            connected("spice_ephemeris.earth", "zero_wind_model.planetPosInMsg")
            connected("spacecraft.scStateOutMsg", "zero_wind_model.scStateInMsgs")

            drag_effector = dragDynamicEffector.DragDynamicEffector()
            drag_effector.ModelTag = "nrlmsise_drag_effector"
            # Mirror the upstream Basilisk scenario API: mutate the
            # effector-owned coreParams in place.  Do not assign a detached
            # DragBaseData value through the SWIG property.
            drag_effector.coreParams.projectedArea = self._orbital_environment.drag_area_m2
            drag_effector.coreParams.dragCoeff = self._orbital_environment.drag_coefficient
            drag_effector.coreParams.comOffset = [0.0, 0.0, 0.0]
            drag_effector.atmoDensInMsg.subscribeTo(atmosphere_model.envOutMsgs[0])
            drag_effector.windVelInMsg.subscribeTo(wind_model.envOutMsgs[0])
            sc.addDynamicEffector(drag_effector)
            add(drag_effector, "nrlmsise_drag_effector", "basilisk_official_native", 94)
            connected("msis_atmosphere.envOutMsgs[0]", "nrlmsise_drag_effector.atmoDensInMsg")
            connected("zero_wind_model.envOutMsgs[0]", "nrlmsise_drag_effector.windVelInMsg")
            connected("nrlmsise_drag_effector", "spacecraft.dynamicEffectors")

        eclipse_model = eclipse.Eclipse()
        eclipse_model.sunInMsg.subscribeTo(sun_msg)
        eclipse_model.addPlanetToModel(earth_msg)
        eclipse_model.addSpacecraftToModel(sc.scStateOutMsg)
        # When SRP is explicitly enabled, eclipse must publish before the
        # SRP effector (and spacecraft dynamics) execute on the current tick.
        # The previous R0 update order is unchanged when SRP is disabled.
        add(eclipse_model, "eclipse", "basilisk_official_native",
            105 if self._srp_selection.enabled else 95)
        connected("spacecraft.scStateOutMsg", "eclipse")

        srp_effector = None
        if self._srp_selection.enabled:
            srp_effector = radiationPressure.RadiationPressure()
            srp_effector.setUseCannonballModel()
            srp_effector.area = self._srp_selection.reference_area_m2
            srp_effector.coefficientReflection = self._srp_selection.coefficient_reflection
            srp_effector.sunEphmInMsg.subscribeTo(sun_msg)
            srp_effector.sunEclipseInMsg.subscribeTo(eclipse_model.eclipseOutMsgs[0])
            sc.addDynamicEffector(srp_effector)
            add(srp_effector, "spice_eclipse_cannonball_srp", "basilisk_official_native", 101)
            connected("spice_ephemeris.sun", "spice_eclipse_cannonball_srp.sunEphmInMsg")
            connected("eclipse.eclipseOutMsgs[0]", "spice_eclipse_cannonball_srp.sunEclipseInMsg")
            connected("spice_eclipse_cannonball_srp", "spacecraft.dynamicEffectors")

        # Guard the shared random seed before the native star tracker, IMU
        # and project event injectors consume it. The SWIG RNGSeed is unsigned;
        # direct finite TaskSpecs must never allow negative/wrapped seeds.
        raw_sim_seed = values.get("simulation_seed", 0)
        if type(raw_sim_seed) is not int or not 0 <= raw_sim_seed <= 2147483647:
            raise ValueError("NATIVE_SIMULATION_SEED_INVALID")
        # Real Basilisk 3-2-1 body-to-case installation. Default (0,0,0)
        # remains identity, so existing whole-spacecraft runs are unchanged.
        tracker_euler_321 = [
            math.radians(float(values.get("star_tracker_mount_yaw_deg", 0.0))),
            math.radians(float(values.get("star_tracker_mount_pitch_deg", 0.0))),
            math.radians(float(values.get("star_tracker_mount_roll_deg", 0.0))),
        ]
        def second_mount(sensor, defaults):
            angles = []
            for axis, default in zip(("yaw", "pitch", "roll"), defaults):
                key = f"second_{sensor}_mount_{axis}_deg"
                if key not in values:
                    angles.append(default)
                    continue
                angle = values[key]
                limit = 89 if axis == "pitch" else 180
                if type(angle) not in (float, int) or not -limit <= angle <= limit:
                    raise ValueError(f"{key} must be within ±{limit} degrees")
                angles.append(math.radians(angle))
            return angles

        selected = _fusion_units(values)
        tracker_count = values.get("installed_star_trackers", 1)
        combination = values.get("attitude_sensor_combination", "automatic")
        if type(tracker_count) is not int or not 0 <= tracker_count <= 2:
            raise ValueError("NATIVE_STAR_TRACKER_COUNT_INVALID")
        if combination not in ("automatic", "star", "vectors", "sun_magnetic", "earth_magnetic", "imu_only", "star_imu") or (combination in ("star", "star_imu") and tracker_count == 0):
            raise ValueError("NATIVE_ATTITUDE_SENSOR_COMBINATION_INVALID")
        tracker_dcm_cb = np.asarray(RigidBodyKinematics.euler3212C(tracker_euler_321)).reshape(3, 3)
        star_noise_std_arcsec = float(values.get("star_tracker_noise_std_arcsec", 0.0))
        if not 0 <= star_noise_std_arcsec <= 3600:
            raise ValueError("NATIVE_STAR_TRACKER_NOISE_STD_OUT_OF_RANGE")
        trackers = []
        for tracker_index in range(tracker_count):
            tracker = starTracker.StarTracker()
            tracker_mount = second_mount("star_tracker", tracker_euler_321) if tracker_index else tracker_euler_321
            tracker.dcm_CB = RigidBodyKinematics.euler3212C(tracker_mount).tolist()
            sensor_noise = values.get("second_star_tracker_noise_std_arcsec", star_noise_std_arcsec) if tracker_index else star_noise_std_arcsec
            if sensor_noise:
                sigma = math.radians(sensor_noise / 3600.0)
                tracker.PMatrix = (np.eye(3) * sigma).tolist()
                tracker.setAMatrix(np.zeros((3, 3)).tolist())
                tracker.RNGSeed = (int(values.get("simulation_seed", 0)) + tracker_index) % 2**32
            tracker.scStateInMsg.subscribeTo(sc.scStateOutMsg)
            tag = "star_tracker" if tracker_index == 0 else "star_tracker_2"
            add(tracker, tag, "basilisk_official_native", 90)
            connected("spacecraft.scStateOutMsg", tag)
            trackers.append(tracker)
        star_raw = trackers[0].sensorOutMsg if trackers else messaging.STSensorMsg().write(messaging.STSensorMsgPayload())

        # Official IMU method accepts yaw, pitch, roll in radians. Sensor
        # location is a 3-D body-frame vector, not an Euler parameter.
        imu_mount_321 = [
            math.radians(float(values.get("imu_mount_yaw_deg", 0.0))),
            math.radians(float(values.get("imu_mount_pitch_deg", 0.0))),
            math.radians(float(values.get("imu_mount_roll_deg", 0.0))),
        ]
        imu_count = values.get("installed_imus", 1)
        if type(imu_count) is not int or imu_count not in (1, 2):
            raise ValueError("NATIVE_IMU_COUNT_INVALID")
        imu_dcm_pb = np.asarray(RigidBodyKinematics.euler3212C(imu_mount_321))
        imu_instances = []
        imu_outputs = []
        imu_timing = []
        for imu_index in range(imu_count):
            imu = imuSensor.ImuSensor()
            calibration = values if not imu_index else {**values, **{
                key.removeprefix("second_"): value for key, value in values.items() if key.startswith("second_imu_")
            }}
            # dcm_PB maps body B -> IMU platform P. Fusion transforms measured
            # angular velocity back to B using dcm_PB.T.
            platform_mount = second_mount("imu", imu_mount_321) if imu_index else imu_mount_321
            imu.setBodyToPlatformDCM(*platform_mount)
            imu.sensorPos_B = [
                float(calibration.get("imu_position_b_x_m", 0.0)),
                float(calibration.get("imu_position_b_y_m", 0.0)),
                float(calibration.get("imu_position_b_z_m", 0.0)),
            ]
            # These are the official native sensor biases and saturation limits,
            # NOT the separate event-triggered project IMU fault injector.
            gyro_bias = [float(calibration.get(f"imu_gyro_bias_rad_s_{axis}", 0.0))
                         for axis in "xyz"]
            accel_bias = [float(calibration.get(f"imu_accel_bias_m_s2_{axis}", 0.0))
                          for axis in "xyz"]
            if not all(math.isfinite(v) for v in (*gyro_bias, *accel_bias)):
                raise ValueError("NATIVE_IMU_BIAS_NOT_FINITE")
            if any(abs(v) > 0.1 for v in gyro_bias) or any(abs(v) > 1.0 for v in accel_bias):
                raise ValueError("NATIVE_IMU_BIAS_OUT_OF_RANGE")
            imu.senRotBias = gyro_bias
            imu.senTransBias = accel_bias
            from .imu_calibration import configure_imu
            for sensor, prop in (("gyro", "gyroScale"), ("accel", "accelScale")):
                key = f"imu_{sensor}_scale"
                if key in calibration:
                    gains = calibration[key]
                    if (not isinstance(gains, (list, tuple)) or len(gains) != 3 or
                            not all(type(v) in (int, float) and math.isfinite(v) for v in gains)):
                        raise ValueError("NATIVE_IMU_SCALE_VECTOR_INVALID")
                    setattr(imu, prop, [[float(v)] for v in gains])
            imu_bias_walk = configure_imu(imu, calibration, gyro_bias, accel_bias,
                                          int(values.get("simulation_seed", 0)) + imu_index)
            imu.scStateInMsg.subscribeTo(sc.scStateOutMsg)
            tag = "imu" if imu_index == 0 else "imu_2"
            add(imu, tag, "basilisk_official_native", 90)
            connected("spacecraft.scStateOutMsg", tag)
            if imu_bias_walk is not None:
                add(imu_bias_walk, "project_imu_bias_random_walk" if imu_index == 0 else "project_imu_2_bias_random_walk", "basilisk_project_native", 91)

            imu_instances.append((imu, imu_bias_walk))
            period = calibration.get("imu_measurement_period_s")
            delay = calibration.get("imu_measurement_delay_s") or 0.0
            timing = None
            if period is not None or delay or cfg.execution_controller is not None:
                from .imu_measurement_timing import ImuMeasurementTiming
                # Wire an output stage at setup, so telecommands never rewire the live graph.
                period = cfg.step_s if period is None and not delay else period
                timing = ImuMeasurementTiming(imu.sensorOutMsg, period, delay)
                timing_tag = f"imu_timing_{imu_index + 1}"
                add(timing, timing_tag, "basilisk_project_native", 88)
                connected(f"{tag}.sensorOutMsg", timing_tag)
            imu_timing.append(timing)
            imu_outputs.append(timing.output if timing is not None else imu.sensorOutMsg)
        imu, imu_bias_walk = imu_instances[0]

        sun_sensor = coarseSunSensor.CoarseSunSensor()
        from .sun_sensor_geometry import resolve_sun_sensor_boresight
        def configure_css(sensor, second=False):
            settings = values if not second else {**values, **{
                key.removeprefix("second_"): value for key, value in values.items() if key.startswith("second_sun_sensor_")
            }}
            sensor.nHat_B = list(resolve_sun_sensor_boresight(values, second=second))
            fov_deg = settings.get("sun_sensor_fov_deg", 80.0)
            if type(fov_deg) not in (int, float) or not math.isfinite(fov_deg) or not 0. < fov_deg <= 180.:
                raise ValueError("NATIVE_SUN_SENSOR_FOV_INVALID")
            sensor.fov = math.radians(float(fov_deg))
            css_calibration = (
                ("sun_sensor_scale_factor", "scaleFactor", 1., .001, 4.),
                ("sun_sensor_bias_normalized", "senBias", 0., -.5, .5),
                ("sun_sensor_kelly_factor", "kellyFactor", 0., 0., 1.),
                ("sun_sensor_min_output", "minOutput", 0., 0., 4.),
                ("sun_sensor_max_output", "maxOutput", 1e6, 1e-12, 1e6),
            )
            css_values: dict[str, float] = {}
            for key, native_attribute, default, minimum, maximum in css_calibration:
                raw = settings.get(key, default)
                if type(raw) not in (int, float) or not math.isfinite(raw):
                    raise ValueError("NATIVE_SUN_SENSOR_CALIBRATION_INVALID")
                numeric = float(raw)
                if not minimum <= numeric <= maximum or (key == "sun_sensor_max_output" and numeric <= 0.):
                    raise ValueError("NATIVE_SUN_SENSOR_CALIBRATION_INVALID")
                css_values[key] = numeric
                setattr(sensor, native_attribute, numeric)
            if css_values["sun_sensor_min_output"] >= css_values["sun_sensor_max_output"]:
                raise ValueError("NATIVE_SUN_SENSOR_OUTPUT_BOUNDS_INVALID")

        configure_css(sun_sensor)
        sun_sensor.stateInMsg.subscribeTo(sc.scStateOutMsg)
        sun_sensor.sunInMsg.subscribeTo(sun_msg)
        sun_sensor.sunEclipseInMsg.subscribeTo(eclipse_model.eclipseOutMsgs[0])
        add(sun_sensor, "coarse_sun_sensor", "basilisk_official_native", 89)
        connected("spacecraft.scStateOutMsg", "coarse_sun_sensor")
        connected("eclipse.eclipseOutMsgs[0]", "coarse_sun_sensor")

        css_count = values.get("installed_sun_sensors", 1)
        if type(css_count) is not int or css_count not in (1, 2):
            raise ValueError("NATIVE_CSS_COUNT_INVALID")
        if css_count == 2:
            second_css = coarseSunSensor.CoarseSunSensor()
            configure_css(second_css, second=True)
            second_css.stateInMsg.subscribeTo(sc.scStateOutMsg)
            second_css.sunInMsg.subscribeTo(sun_msg)
            second_css.sunEclipseInMsg.subscribeTo(eclipse_model.eclipseOutMsgs[0])
            add(second_css, "coarse_sun_sensor_2", "basilisk_official_native", 89)
            connected("spacecraft.scStateOutMsg", "coarse_sun_sensor_2")

        earth_sensor = EarthHorizonSensor()
        earth_sensor.stateInMsg.subscribeTo(sc.scStateOutMsg)
        add(earth_sensor, "project_earth_horizon_sensor", "basilisk_project_native", 89)
        connected("spacecraft.scStateOutMsg", "project_earth_horizon_sensor")

        sun_direction = SunDirectionSensor()
        sun_direction.stateInMsg.subscribeTo(sc.scStateOutMsg)
        sun_direction.sunInMsg.subscribeTo(sun_msg)
        add(sun_direction, "project_sun_direction_sensor", "basilisk_project_native", 89)
        connected("spacecraft.scStateOutMsg", "project_sun_direction_sensor")
        connected("sun_ephemeris", "project_sun_direction_sensor")

        magnetic = self._orbital_environment.magnetic_model(earth_msg)
        if magnetic is None:
            magnetic = magneticFieldCenteredDipole.MagneticFieldCenteredDipole()
            magnetic.planetRadius = 6_371_200.0
            magnetic.g10 = -30_926e-9
            magnetic.g11 = -2_318e-9
            magnetic.h11 = 5_817e-9
        magnetic.addSpacecraftToModel(sc.scStateOutMsg)
        add(magnetic, "magnetic_field", "basilisk_official_native", 90)
        connected("spacecraft.scStateOutMsg", "magnetic_field")

        magnetometer_model = magnetometer.Magnetometer()
        # This is a physical Basilisk magnetometer, not a magnetic-field
        # telemetry rotation. Validate direct finite TaskSpec values before
        # forwarding to upstream SWIG to avoid quiet NaN propagation.
        angles = []
        for name, low, high in (
            ("magnetometer_mount_yaw_deg", -180., 180.),
            ("magnetometer_mount_pitch_deg", -89., 89.),
            ("magnetometer_mount_roll_deg", -180., 180.),
        ):
            raw = values.get(name, 0.)
            if type(raw) not in (int, float) or not math.isfinite(raw) or not low <= raw <= high:
                raise ValueError("NATIVE_MAGNETOMETER_MOUNT_INVALID")
            angles.append(math.radians(float(raw)))
        mag_bias = []
        for axis in "xyz":
            raw = values.get(f"magnetometer_bias_tesla_{axis}", 0.)
            if type(raw) not in (int, float) or not math.isfinite(raw) or abs(raw) > 1e-4:
                raise ValueError("NATIVE_MAGNETOMETER_BIAS_INVALID")
            mag_bias.append(float(raw))
        mag_scale = values.get("magnetometer_scale_factor", 1.)
        if type(mag_scale) not in (int, float) or not math.isfinite(mag_scale) or not 0. < mag_scale <= 2.:
            raise ValueError("NATIVE_MAGNETOMETER_SCALE_INVALID")
        # dcm_SB maps body B -> magnetometer sensor S. Fusion transforms
        # tam_S back to B using dcm_SB.T.
        magnetometer_dcm_sb = np.asarray(RigidBodyKinematics.euler3212C(angles), dtype=float).reshape(3, 3)
        magnetometer_model.setBodyToSensorDCM(*angles)
        magnetometer_model.senBias = mag_bias
        magnetometer_model.scaleFactor = float(mag_scale)
        magnetometer_model.stateInMsg.subscribeTo(sc.scStateOutMsg)
        magnetometer_model.magInMsg.subscribeTo(magnetic.envOutMsgs[0])
        add(magnetometer_model, "magnetometer", "basilisk_official_native", 85)
        connected("magnetic_field.envOutMsgs[0]", "magnetometer")

        mag_count = values.get("installed_magnetometers", 1)
        if type(mag_count) is not int or mag_count not in (1, 2):
            raise ValueError("NATIVE_MAGNETOMETER_COUNT_INVALID")
        if mag_count == 2:
            second_mag = magnetometer.Magnetometer()
            # Rotate the spare about its sensor Z axis by 180 degrees.
            spare_dcm = np.diag([-1., -1., 1.]) @ magnetometer_dcm_sb
            second_angles = second_mount("magnetometer", RigidBodyKinematics.C2Euler321(spare_dcm))
            second_mag.setBodyToSensorDCM(*second_angles)
            second_mag.senBias = [values.get(f"second_magnetometer_bias_tesla_{axis}", bias) for axis, bias in zip("xyz", mag_bias)]
            second_mag.scaleFactor = float(values.get("second_magnetometer_scale_factor", mag_scale))
            second_mag.stateInMsg.subscribeTo(sc.scStateOutMsg)
            second_mag.magInMsg.subscribeTo(magnetic.envOutMsgs[0])
            add(second_mag, "magnetometer_2", "basilisk_official_native", 85)
            connected("magnetic_field.envOutMsgs[0]", "magnetometer_2")

        from components.magnetometer.readout import installed_readout_settings
        from .project_native_modules import MagnetometerReadout

        mag_models = [magnetometer_model] if mag_count == 1 else [magnetometer_model, second_mag]
        mag_outputs = []
        mag_output_names = []
        mag_timing = []
        css_timing = []
        from .imu_measurement_timing import MeasurementOutputTiming

        def install_readout_timing(name, source_name, source, message_factory, payload_factory, calibration_field):
            if cfg.execution_controller is None:
                return None
            stage = MeasurementOutputTiming(source, cfg.step_s, 0.0, message_factory, payload_factory,
                                            calibration_fields=(calibration_field,))
            add(stage, name, "basilisk_project_native", 83)
            connected(source_name, name)
            return stage

        for unit, sensor in enumerate(mag_models, 1):
            sensor_name = "magnetometer" if unit == 1 else "magnetometer_2"
            message_name = f"{sensor_name}.tamDataOutMsg"
            settings = installed_readout_settings(values, unit)
            output = sensor.tamDataOutMsg
            if settings is not None:
                readout = MagnetometerReadout(output, settings)
                readout_name = f"{sensor_name}_readout"
                add(readout, readout_name, "basilisk_project_native", 84)
                connected(message_name, readout_name)
                output, message_name = readout.output, f"{readout_name}.output"
            stage = install_readout_timing(f"mag_timing_{unit}", message_name, output,
                                           messaging.TAMSensorMsg, messaging.TAMSensorMsgPayload, "tam_S")
            mag_timing.append(stage)
            mag_outputs.append(stage.output if stage is not None else output)
            mag_output_names.append(f"mag_timing_{unit}.output" if stage is not None else message_name)

        imu_fault = ImuFaultInjector(
            cfg.events,
            seed=int(values.get("simulation_seed", values.get("random_seed", 0))),
            base_noise_std_rad_s=float(values.get("gyro_base_noise_std_rad_s", 1.0e-5)),
        )
        imu_primary = selected["imu"][0] - 1
        imu_fault.imuInMsg.subscribeTo(imu_outputs[imu_primary])
        imu_fault.primary_timing = imu_timing[imu_primary]
        fusion_imu_dcm = RigidBodyKinematics.euler3212C(platform_mount) if imu_primary else imu_dcm_pb
        if len(selected["imu"]) == 2:
            imu_fault.second_to_first = imu_dcm_pb @ RigidBodyKinematics.euler3212C(platform_mount).T
            imu_fault.second_imu = imu_outputs[1]
            imu_fault.second_timing = imu_timing[1]
            connected("imu_timing_2.output" if imu_timing[1] else "imu_2.sensorOutMsg", "project_imu_fault_injector")
        imu_mounts = [imu_dcm_pb]
        if imu_count == 2:
            imu_mounts.append(RigidBodyKinematics.euler3212C(platform_mount))
        imu_fault.configure_routing(selected["imu"], imu_outputs, imu_timing,
                                    [fusion_imu_dcm @ mount.T for mount in imu_mounts])
        for index in set(range(imu_count)) - {unit - 1 for unit in selected["imu"]}:
            source = f"imu_timing_{index + 1}.output" if imu_timing[index] else (
                "imu_2.sensorOutMsg" if index else "imu.sensorOutMsg")
            connected(source, "project_imu_fault_injector")
        add(imu_fault, "project_imu_fault_injector", "basilisk_project_native", 84)
        imu_source = (f"imu_timing_{imu_primary + 1}.output" if imu_timing[imu_primary]
                      else "imu_2.sensorOutMsg" if imu_primary else "imu.sensorOutMsg")
        connected(imu_source, "project_imu_fault_injector")
        connected("project_imu_fault_injector.imuValidOutMsg", "project_adcs_sensor_fusion")

        star_fault = StarTrackerFaultInjector(cfg.events, seed=int(values.get("simulation_seed", 0)))
        star_secondary = selected["star"] == (2,)
        fusion_star_dcm = np.asarray(trackers[1].dcm_CB) if star_secondary else tracker_dcm_cb
        star_fault.installed = bool(trackers)
        if len(selected["star"]) == 2:
            second_dcm = np.asarray(trackers[1].dcm_CB)
            star_fault.second_to_first = tracker_dcm_cb @ second_dcm.T
            star_fault.second_boresight_b = second_dcm[2].copy()
        half_fov = float(values.get("star_tracker_earth_occlusion_half_fov_deg", 0.0))
        if not 0 <= half_fov <= 89:
            raise ValueError("star_tracker_earth_occlusion_half_fov_deg must be in [0, 89]")
        second_half_fov = float(values.get("second_star_tracker_earth_occlusion_half_fov_deg", half_fov))
        if not 0 <= second_half_fov <= 89:
            raise ValueError("second_star_tracker_earth_occlusion_half_fov_deg must be in [0, 89]")
        if half_fov or second_half_fov:
            star_fault.earth_occultation_half_angle_rad = math.radians(second_half_fov if star_secondary else half_fov)
            star_fault.second_half_angle_rad = math.radians(second_half_fov)
            star_fault.boresight_b = fusion_star_dcm[2].copy()
            star_fault.spacecraftStateInMsg.subscribeTo(sc.scStateOutMsg)
            connected("spacecraft.scStateOutMsg", "project_star_tracker_fault_injector")
        from .star_tracker_exposure import StarTrackerExposure
        star_exposures, star_outputs = [], []
        for tracker_index, tracker in enumerate(trackers):
            settings = _star_exposure_settings(values, tracker_index, cfg.step_s)
            if settings is None and cfg.execution_controller is not None:
                settings = (cfg.step_s, 0.0, 0.0, None)
            exposure = None
            if settings:
                boresight = np.asarray(tracker.dcm_CB)[2].copy()
                fov = math.radians(second_half_fov if tracker_index else half_fov)
                exposure = StarTrackerExposure(settings, tracker.sensorOutMsg, sc.scStateOutMsg, sun_msg, boresight,
                                               lambda now, axis=boresight, angle=fov: star_fault.optical_blocked(now, axis, angle))
                tag = f"star_exposure_{tracker_index + 1}"
                add(exposure, tag, "basilisk_project_native", 88)
                connected("spacecraft.scStateOutMsg", tag)
                connected("sun.PositionVector", tag)
                connected("star_tracker_2.sensorOutMsg" if tracker_index else "star_tracker.sensorOutMsg", tag)
            star_exposures.append(exposure)
            star_outputs.append(exposure.output if exposure else tracker.sensorOutMsg)
        primary = int(star_secondary)
        star_fault.starInMsg.subscribeTo(star_outputs[primary] if trackers else star_raw)
        if trackers:
            star_fault.primary_exposure = star_exposures[primary]
        if len(selected["star"]) == 2:
            star_fault.second_tracker = star_outputs[1]
            star_fault.second_exposure = star_exposures[1]
            connected("star_exposure_2.output" if star_exposures[1] else "star_tracker_2.sensorOutMsg", "project_star_tracker_fault_injector")
        tracker_mounts = [np.asarray(tracker.dcm_CB) for tracker in trackers]
        star_fault.configure_routing(selected["star"], star_outputs, star_exposures,
                                     [fusion_star_dcm @ mount.T for mount in tracker_mounts],
                                     [mount[2].copy() for mount in tracker_mounts],
                                     [math.radians(second_half_fov if i else half_fov)
                                      for i in range(len(trackers))])
        for index in set(range(len(trackers))) - {unit - 1 for unit in selected["star"]}:
            source = f"star_exposure_{index + 1}.output" if star_exposures[index] else (
                "star_tracker_2.sensorOutMsg" if index else "star_tracker.sensorOutMsg")
            connected(source, "project_star_tracker_fault_injector")
        add(star_fault, "project_star_tracker_fault_injector", "basilisk_project_native", 84)
        if trackers:
            source = (f"star_exposure_{primary + 1}.output" if star_exposures[primary]
                      else "star_tracker_2.sensorOutMsg" if star_secondary else "star_tracker.sensorOutMsg")
            connected(source, "project_star_tracker_fault_injector")

        sun_fault = SunVectorFaultInjector(cfg.events, seed=int(values.get("simulation_seed", 0)))
        sun_fault.vectorInMsg.subscribeTo(sun_direction.bodyOutMsg)
        add(sun_fault, "project_sun_vector_fault_injector", "basilisk_project_native", 84)
        connected("project_sun_direction_sensor.bodyOutMsg", "project_sun_vector_fault_injector")

        fusion = AdcsSensorFusion()
        fusion.combination = "vectors" if not trackers and combination == "automatic" else combination
        if combination in ("star", "imu_only", "star_imu"):
            seed_angles = [values.get(f"navigation_initial_{axis}_deg", default)
                           for axis, default in (("yaw", 0.), ("pitch", 0.), ("roll", initial_error_deg))]
            fusion.initial_attitude = RigidBodyKinematics.euler3212C(np.radians(seed_angles))
        fusion.starMountDcmCB = fusion_star_dcm.tolist()
        fusion.imuMountDcmPB = fusion_imu_dcm.tolist()
        fusion.magMountDcmSB = magnetometer_dcm_sb.tolist()
        fusion.starInMsg.subscribeTo(star_fault.starOutMsg)
        fusion.imuInMsg.subscribeTo(imu_fault.imuOutMsg)
        fusion.imuValidInMsg.subscribeTo(imu_fault.imuValidOutMsg)
        mag_secondary = selected["mag"] == (2,)
        vector_events = getattr(cfg.twin_attitude_profile, "injection", None)
        if getattr(vector_events, "vectors", False):
            mag_outputs[0] = vector_events.install_vectors(mag_outputs[0], sun_fault, add)
        fusion.magInMsg.subscribeTo(mag_outputs[int(mag_secondary)])
        if mag_secondary:
            fusion.magMountDcmSB = RigidBodyKinematics.euler3212C(second_angles)
        if len(selected["mag"]) == 2:
            fusion.second_mag = mag_outputs[1]
            fusion.second_mag_mount = RigidBodyKinematics.euler3212C(second_angles)
        mag_mounts = [magnetometer_dcm_sb]
        if mag_count == 2:
            mag_mounts.append(RigidBodyKinematics.euler3212C(second_angles))
        fusion.configure_vector_routing(mag_outputs, mag_mounts, selected["mag"], css_count, selected["css"])
        for unit in range(1, css_count + 1):
            sensor = sun_sensor if unit == 1 else second_css
            name = ("coarse_sun_sensor" if unit == 1 else "coarse_sun_sensor_2") + ".cssDataOutMsg"
            stage = install_readout_timing(f"css_timing_{unit}", name, sensor.cssDataOutMsg,
                                           messaging.CSSRawDataMsg, messaging.CSSRawDataMsgPayload, "OutputData")
            css_timing.append(stage)
            if combination not in ("imu_only", "star_imu"):
                source = stage.output if stage is not None else sensor.cssDataOutMsg
                fusion.css_units.append((unit, sensor, source.addSubscriber()))
                connected(f"css_timing_{unit}.output" if stage is not None else name, "project_adcs_sensor_fusion")
        fusion.mag_timing, fusion.css_timing = mag_timing, css_timing
        if fusion.css_units:
            fusion.cssSunInMsg.subscribeTo(sun_msg)
            fusion.cssOrbitInMsg.subscribeTo(sc.scStateOutMsg)
            fusion.shadowInMsg.subscribeTo(eclipse_model.eclipseOutMsgs[0])
        fusion.magReferenceInMsg.subscribeTo(magnetic.envOutMsgs[0])
        fusion.sunBodyInMsg.subscribeTo(sun_fault.vectorOutMsg)
        fusion.sunReferenceInMsg.subscribeTo(sun_direction.referenceOutMsg)
        fusion.earthBodyInMsg.subscribeTo(earth_sensor.directionOutMsg)
        fusion.earthReferenceInMsg.subscribeTo(earth_sensor.referenceOutMsg)
        fusion.starValidInMsg.subscribeTo(star_fault.validOutMsg)
        fusion.sunValidInMsg.subscribeTo(sun_fault.validOutMsg)
        add(fusion, "project_adcs_sensor_fusion", "basilisk_project_native", 80)
        connected("project_star_tracker_fault_injector.starOutMsg", "project_adcs_sensor_fusion")
        connected("project_imu_fault_injector.imuOutMsg", "project_adcs_sensor_fusion")
        for name in mag_output_names:
            connected(name, "project_adcs_sensor_fusion")
        connected("magnetic_field.envOutMsgs[0]", "project_adcs_sensor_fusion")
        connected("project_sun_vector_fault_injector.vectorOutMsg", "project_adcs_sensor_fusion")
        connected("project_earth_horizon_sensor.directionOutMsg", "project_adcs_sensor_fusion")

        rw_speed_fault = ReactionWheelSpeedFaultInjector(cfg.events, wheel_count=len(rw_axes))
        rw_speed_fault.speedInMsg.subscribeTo(rw.rwSpeedOutMsg)
        add(rw_speed_fault, "project_rw_speed_fault_injector", "basilisk_project_native", 79)
        connected("reaction_wheels.rwSpeedOutMsg", "project_rw_speed_fault_injector")

        reference = inertial3D.inertial3D()
        reference.sigma_R0N = [float(values.get(f"reference_mrp_{axis}", 0.0)) for axis in "xyz"]
        add(reference, "inertial_guidance", "basilisk_official_native", 75)
        tracking = attTrackingError.attTrackingError()
        tracking.attRefInMsg.subscribeTo(reference.attRefOutMsg)
        tracking.attNavInMsg.subscribeTo(fusion.attOutMsg)
        add(tracking, "attitude_error", "basilisk_official_native", 70)
        connected("project_adcs_sensor_fusion.attOutMsg", "attitude_error")

        controller = mrpFeedback.mrpFeedback()
        controller.K = float(values.get("controller_k", 3.5))
        controller.P = float(values.get("controller_p", 30.0))
        controller.Ki = -1.0
        controller.integralLimit = -1.0
        controller.guidInMsg.subscribeTo(tracking.attGuidOutMsg)
        vehicle = messaging.VehicleConfigMsgPayload()
        # FSW must use the inertia of the actual Basilisk hub about its
        # center of mass, including any P0-14 RW relocation increments.
        # The former hardcoded 100/80/60 silently disagreed with user-
        # configured principal inertia and B-frame shifted RW mass.
        # mrpFeedback reads this configuration on Reset, not each tick.
        hub_inertia_com_b = np.asarray(sc.hub.IHubPntBc_B, dtype=float).reshape(3, 3)
        hub_com_b = np.asarray(sc.hub.r_BcB_B, dtype=float).reshape(3)
        if (not np.all(np.isfinite(hub_inertia_com_b))
                or not np.all(np.isfinite(hub_com_b))
                or not np.allclose(hub_inertia_com_b, hub_inertia_com_b.T, atol=1e-10)
                or min(np.linalg.eigvalsh(hub_inertia_com_b)) <= 0.):
            raise ValueError("NATIVE_FSW_VEHICLE_MASS_PROPERTIES_INVALID")
        vehicle.ISCPntB_B = hub_inertia_com_b.reshape(-1).tolist()
        vehicle.CoM_B = hub_com_b.tolist()
        vehicle.massSC = float(sc.hub.mHub)
        vehicle_msg = messaging.VehicleConfigMsg().write(vehicle)
        controller.vehConfigInMsg.subscribeTo(vehicle_msg)
        controller.rwParamsInMsg.subscribeTo(rw_config)
        controller.rwSpeedsInMsg.subscribeTo(rw_speed_fault.speedOutMsg)
        add(controller, "mrp_feedback", "basilisk_official_native", 65)
        if cfg.twin_attitude_profile is not None:
            cfg.twin_attitude_profile.attach(sim, task_name, rw, controller, tracking.attGuidOutMsg,
                                             vehicle_msg, rw_config, rw_speed_fault.speedOutMsg)
        connected("attitude_error.attGuidOutMsg", "mrp_feedback")
        connected("project_rw_speed_fault_injector.speedOutMsg", "mrp_feedback")

        motor = rwMotorTorque.rwMotorTorque()
        motor.controlAxes_B = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
        actuator, cmg_installed = _attitude_actuator_setup(values)
        auto_thresholds = _automatic_actuator_thresholds(values, cmg_installed)
        actuator_router = None
        unloading_installed = bool(values.get("magnetic_unloading_installed", False))
        if unloading_installed and actuator == "magnetic_bars":
            raise ValueError("磁卸载装机需选择反作用轮或 CMG 主用")
        bars_installed = actuator == "magnetic_bars" or unloading_installed
        if bars_installed:
            from components.mtb.builder import bar_alignment, build_mtb_effector_bundle
            from .project_native_modules import MagneticBarController, MagneticMomentumUnloader
            limit = float(values.get("magnetic_bar_limit_am2", 0.2))
            if not 0 < limit <= 100:
                raise ValueError("NATIVE_MAGNETIC_BAR_LIMIT_INVALID")
            from components.mtb.schemas import MtbSpec
            limits = [float(values.get("magnetic_bar_limit_am2_"+a, limit)) for a in "xyz"]
            initial = [float(values.get("magnetic_bar_initial_am2_"+a, 0.)) for a in "xyz"]
            lag_s = float(values.get("magnetic_bar_lag_s", 0.))
            if not math.isfinite(lag_s) or lag_s < 0 or not all(
                    0 <= bound <= 100 and abs(moment) <= bound for bound, moment in zip(limits, initial)):
                raise ValueError("磁棒初始磁矩须在各棒限幅内，响应时间须为非负有限数值")
            alignment = bar_alignment(values, prefix="magnetic_bar_")
            bars = build_mtb_effector_bundle(specs=[MtbSpec(tuple(axis), bound)
                                                    for axis, bound in zip(alignment.T, limits)])
            drive_model = MagneticMomentumUnloader if unloading_installed else MagneticBarController
            bar_drive = drive_model(controller.cmdTorqueOutMsg, mag_outputs[0], magnetometer_dcm_sb,
                                    alignment, limits, lag_s, initial)
            bar_drive.events = tuple(e for e in cfg.events if e.effect in BAR_EFFECTS)
            add(bar_drive, "magnetic_bar_controller", "basilisk_project_native", 61)
            bars.effector.mtbCmdInMsg.subscribeTo(bar_drive.command)
            bars.effector.magInMsg.subscribeTo(magnetic.envOutMsgs[0])
            sc.addDynamicEffector(bars.effector)
            add(bars.effector, "magnetic_bars", "basilisk_official_native", 60)
            connected(mag_output_names[0], "magnetic_bar_controller")
            connected("magnetic_bar_controller.command", "magnetic_bars")
            connected("magnetic_bars", "spacecraft.dynamicEffectors")
        if cmg_installed:
            from Basilisk.simulation import extForceTorque
            from .project_native_modules import PrimaryActuatorRouter, PyramidCmgController
            actuator_router = PrimaryActuatorRouter(
                controller.cmdTorqueOutMsg, actuator, tracking.attGuidOutMsg, auto_thresholds,
            )
            add(actuator_router, "primary_actuator_router", "basilisk_project_native", 62)
            cmg = PyramidCmgController(controller.cmdTorqueOutMsg, sc.scStateOutMsg, values, cfg.step_s, actuator_router)
            cmg.events = tuple(e for e in cfg.events if e.effect in CMG_EFFECTS)
            add(cmg, "project_cmg_steering", "basilisk_project_native", 61)
            effector = extForceTorque.ExtForceTorque()
            effector.cmdTorqueInMsg.subscribeTo(cmg.torque)
            sc.addDynamicEffector(effector)
            add(effector, "cmg_body_torque", "basilisk_official_native", 60)
            # Spacecraft initialization evaluates dynamics before the effector's
            # first scheduled input read. Prime its native command buffer.
            cmg.torque.write(messaging.CmdTorqueBodyMsgPayload(), 0, cmg.moduleID)
            effector.UpdateState(0)
            connected("mrp_feedback.cmdTorqueOutMsg", "project_cmg_steering")
            connected("project_cmg_steering.torque", "cmg_body_torque")
            connected("cmg_body_torque", "spacecraft.dynamicEffectors")
        if actuator_router is not None:
            wheel_request = actuator_router.wheel_request
            wheel_source = "primary_actuator_router.wheel_request"
            connected("mrp_feedback.cmdTorqueOutMsg", "primary_actuator_router")
        elif actuator != "wheels":
            passive_wheel_request = messaging.CmdTorqueBodyMsg().write(messaging.CmdTorqueBodyMsgPayload())
            wheel_request = passive_wheel_request
            wheel_source = None
        else:
            wheel_request = controller.cmdTorqueOutMsg
            wheel_source = "mrp_feedback.cmdTorqueOutMsg"
        if unloading_installed:
            gain = float(values.get("magnetic_unloading_gain_per_s", 0.05))
            if not 1e-6 <= gain <= 1:
                raise ValueError("磁卸载增益须在 0.000001～1 s⁻¹ 范围内")

            def unloading_permitted():
                primary = actuator_router.primary if actuator_router is not None else actuator
                return (primary == "wheels" and bool(values.get("adcs_control_loop_enabled", True))
                        and values.get("adcs_control_mode", "inertial_pointing") == "inertial_pointing")

            bar_drive.configure_unloading(wheel_request, rw.rwSpeedOutMsg, rw_factory.rwList.values(),
                                          gain, unloading_permitted)
            connected(wheel_source, "magnetic_bar_controller")
            connected("reaction_wheels.rwSpeedOutMsg", "magnetic_bar_controller")
            wheel_request = bar_drive.wheel_output
            wheel_source = "magnetic_bar_controller.wheel_output"
        motor.vehControlInMsg.subscribeTo(wheel_request)
        if wheel_source is not None:
            connected(wheel_source, "rw_motor_torque")
        motor.rwParamsInMsg.subscribeTo(rw_config)
        add(motor, "rw_motor_torque", "basilisk_official_native", 60)

        rw_fault = ReactionWheelCommandFaultManager(
            cfg.events, wheel_count=len(rw_axes), max_torque_nm=rw_hardware_u_max,
            wheel_max_torques_nm=rw_hardware_u_max_by_wheel,
            motor_current_limit_a=values.get("rw_motor_current_limit_a", 10.0),
            motor_torque_constant_nm_per_a=values.get("rw_motor_torque_constant_nm_per_a", 0.02),
            wheel_current_limits_a=rw_currents_a,
            wheel_torque_constants_nm_per_a=rw_torque_constants,
            command_deadband_nm=values.get("rw_command_deadband_nm", 0.0),
            motor_response_time_constant_s=values.get("rw_motor_response_time_constant_s", 0.0),
        )
        rw_fault.configure_operating_limits(rw_factory.rwList.values(), cfg.step_s)
        rw_fault.commandInMsg.subscribeTo(motor.rwMotorTorqueOutMsg)
        rw_fault.speedInMsg.subscribeTo(rw.rwSpeedOutMsg)
        rw.rwMotorCmdInMsg.subscribeTo(rw_fault.commandOutMsg)
        add(rw_fault, "project_rw_command_fault_manager", "basilisk_project_native", 59)
        connected("rw_motor_torque.rwMotorTorqueOutMsg", "project_rw_command_fault_manager")
        connected("reaction_wheels.rwSpeedOutMsg", "project_rw_command_fault_manager")
        connected("project_rw_command_fault_manager.commandOutMsg", "reaction_wheels")

        recorder_map: dict[str, Any] = {}
        whole_modules: dict[str, Any] = {}
        propulsion_initial_mass_kg: float | None = None
        if not cfg.adcs_only:
            from components.pdu.branch_limits import branch_limits
            from components.pdu.native_branch_limits import BranchPowerLimiter

            limits = branch_limits(values, "pdu_branch_power_limits_w", installed=True)
            branch_limiters = {branch: BranchPowerLimiter(branch, limit) for branch, limit in limits.items()}
            delivered_power = {}
            branch_actual = {key: [] for key in ("bus", "adcs", "payload", "comm", "heater")}

            def connect_branch_power(branch, node):
                raw = node.nodePowerOutMsg
                limiter = branch_limiters.get(branch)
                available = limiter.attach(raw) if limiter is not None else raw
                delivered_power[node.ModelTag] = available
                branch_actual[branch].append(available)
                battery.addPowerNodeToModel(available)
                source = f"{node.ModelTag}.nodePowerOutMsg"
                if limiter is not None:
                    connected(source, limiter.ModelTag)
                    source = limiter.ModelTag
                connected(source, "battery")

            panel = simpleSolarPanel.SimpleSolarPanel()
            # A fixed body-frame normal on the *official* Basilisk panel.
            # Not an articulated/tracking panel. Check again at the runtime
            # boundary: finite TaskSpecs do not pass the continuous Pydantic form.
            panel_normal_b = [float(values.get(f"solar_normal_b_{axis}", default))
                              for axis, default in zip("xyz", (1.0, 0.0, 0.0))]
            normal_sq = sum(x * x for x in panel_normal_b)
            if (any(not math.isfinite(x) or abs(x) > 1.0 for x in panel_normal_b)
                    or not 0.999 <= normal_sq <= 1.001):
                raise ValueError("NATIVE_SOLAR_PANEL_NORMAL_B_NOT_UNIT")
            panel.setPanelParameters(panel_normal_b, float(values.get("solar_panel_area_m2", 2.5)), float(values.get("solar_efficiency", 0.28)))
            panel.sunInMsg.subscribeTo(sun_msg)
            panel.stateInMsg.subscribeTo(sc.scStateOutMsg)
            panel.sunEclipseInMsg.subscribeTo(eclipse_model.eclipseOutMsgs[0])
            add(panel, "solar_panel", "basilisk_official_native", 55)
            # Tracking is project-owned kinematics executed in the SAME
            # Basilisk task, prior to the official panel update at priority 55.
            # The official panel still calculates the actual power and eclipse.
            tracking_enabled = values.get("solar_tracking_enabled", False)
            tracking_rate = float(values.get("solar_tracking_max_slew_rad_s", 0.))
            if not isinstance(tracking_enabled, bool) or not math.isfinite(tracking_rate) or not 0. <= tracking_rate <= 1.:
                raise ValueError("NATIVE_SOLAR_TRACKING_CONFIG_INVALID")
            if tracking_enabled != (tracking_rate > 0.):
                raise ValueError("NATIVE_SOLAR_TRACKING_RATE_ENABLE_MISMATCH")
            if tracking_enabled:
                from .solar_tracking import BasiliskScheduledSolarNormalTracker
                panel_tracker = BasiliskScheduledSolarNormalTracker(
                    panel, max_slew_rate_rad_s=tracking_rate,
                )
                panel_tracker.scStateInMsg.subscribeTo(sc.scStateOutMsg)
                panel_tracker.sunInMsg.subscribeTo(sun_msg)
                add(panel_tracker, "project_solar_normal_tracker", "basilisk_project_native", 57)
                whole_modules["solar_tracker"] = panel_tracker
                connected("spacecraft.scStateOutMsg", "project_solar_normal_tracker")
                connected("sun_ephemeris", "project_solar_normal_tracker")
                connected("project_solar_normal_tracker.normal_B", "solar_panel.nHat_B")
            connected("eclipse.eclipseOutMsgs[0]", "solar_panel")

            power_nodes = []
            # Only the always-on bus remains static.  ADCS, payload, communication
            # and propulsion draw are supplied by message-driven native power nodes.
            sink = simplePowerSink.SimplePowerSink()
            sink.nodePowerOut = -float(values.get("bus_power_w", 18.0))
            add(sink, "bus_power", "basilisk_official_native", 55)
            power_nodes.append(sink)
            whole_modules["bus_power"] = sink

            from components.battery.builder import ComponentBatteryStorage, build_installed_battery
            from components.battery.schemas import BatteryConfig
            battery = build_installed_battery("battery", BatteryConfig(
                capacity_wh=float(values.get("battery_capacity_wh", 160)), initial_soc=float(values.get("initial_soc", .62)),
                charge_efficiency=float(values.get("battery_charge_efficiency", 1)),
                discharge_efficiency=float(values.get("battery_discharge_efficiency", 1)),
                min_soc=float(values.get("min_soc", 0)), max_soc=float(values.get("max_soc", 1)),
                max_charge_power_w=float(values.get("battery_max_charge_power_w", math.inf)),
                max_discharge_power_w=float(values.get("battery_max_discharge_power_w", math.inf)),
            ))
            battery.addPowerNodeToModel(panel.nodePowerOutMsg)
            for node in power_nodes:
                connect_branch_power("bus", node)
            # Integrate after the heater (priority 0) and all other electrical
            # nodes. Decisions earlier in the tick read the last battery state.
            add(battery, "battery", "project_deterministic_model" if isinstance(battery, ComponentBatteryStorage) else "basilisk_official_native",
                -2 if branch_limiters or hasattr(cfg.twin_attitude_profile,"eps_events") else -1)
            connected("solar_panel.nodePowerOutMsg", "battery")

            from components.pdu.builder import ConstantDeviceRequest, PduLoadSheddingConfig, PduLoadSheddingSysModel
            pdu_requests = {
                name: ConstantDeviceRequest(f"unified{name.title()}PowerRequest", True)
                for name in ("payload", "adcs", "comm", "heater")
            }
            from components.pdu.recovery import recovery_policy
            pdu = PduLoadSheddingSysModel(PduLoadSheddingConfig(
                payload_min_soc=float(values.get("payload_min_soc", 0.55)),
                comm_min_soc=float(values.get("comm_min_soc", 0.50)),
                heater_min_soc=float(values.get("heater_min_soc", 0.30)),
                adcs_min_soc=float(values.get("adcs_min_soc", 0.20)),
                recovery_soc=float(values.get("pdu_recovery_soc", 0.65)),
                recovery_policy=recovery_policy(values),
                fallback_initial_soc=float(values.get("initial_soc", 0.62)),
            ))
            pdu.batteryStatusInMsg.subscribeTo(battery.batPowerOutMsg)
            pdu.events = tuple(event for event in cfg.events if event.effect == "eps_branch_trip")
            pdu.payloadRequestInMsg.subscribeTo(pdu_requests["payload"].deviceCmdOutMsg)
            pdu.adcsRequestInMsg.subscribeTo(pdu_requests["adcs"].deviceCmdOutMsg)
            pdu.commRequestInMsg.subscribeTo(pdu_requests["comm"].deviceCmdOutMsg)
            pdu.heaterRequestInMsg.subscribeTo(pdu_requests["heater"].deviceCmdOutMsg)
            for request_name, request_model in pdu_requests.items():
                add(request_model, f"project_{request_name}_power_request", "basilisk_project_native", 64)
            # Read the previous battery sample before computing this tick's
            # actuator commands, so a tripped drive cannot apply powered torque.
            add(pdu, "project_eps_pdu", "basilisk_project_native", 63)
            connected("battery.batPowerOutMsg", "project_eps_pdu")
            for drive in [rw_fault, *([cmg] if cmg_installed else []), *([bar_drive] if bars_installed else [])]:
                drive.powerPermitInMsg.subscribeTo(pdu.adcsStatusOutMsg)
                connected("project_eps_pdu.adcsStatusOutMsg", drive.ModelTag)

            gate = PowerDataModeGate(
                min_soc=float(values.get("min_operational_soc", 0.20)),
                max_pointing_error_deg=float(values.get("payload_max_pointing_error_deg", 20.0)),
                comm_max_pointing_error_deg=float(values.get("comm_max_pointing_error_deg", values.get("payload_max_pointing_error_deg", 20.0))),
                events=cfg.events,
            )
            gate.batteryInMsg.subscribeTo(battery.batPowerOutMsg)
            gate.guidInMsg.subscribeTo(tracking.attGuidOutMsg)
            add(gate, "project_power_data_mode_gate", "basilisk_project_native", 45)
            gate.subscribe_power_permits(
                payload_status_msg=pdu.payloadStatusOutMsg,
                comm_status_msg=pdu.commStatusOutMsg,
            )
            whole_modules["gate"] = gate
            whole_modules["pdu"] = pdu
            whole_modules["pdu_requests"] = pdu_requests
            connected("battery.batPowerOutMsg", "project_power_data_mode_gate")
            connected("attitude_error.attGuidOutMsg", "project_power_data_mode_gate")
            connected("project_eps_pdu.payloadStatusOutMsg", "project_power_data_mode_gate")
            connected("project_eps_pdu.commStatusOutMsg", "project_power_data_mode_gate")

            from components.power_sink.installed import installed_load

            load = installed_load(values)
            if load is not None:
                from components.power_sink.native_installed import InstalledLoadDrive

                installed_sink = simplePowerSink.SimplePowerSink()
                drive = InstalledLoadDrive(load, installed_sink, pdu, mode_status=gate.modeCodeOutMsg,
                                           safe_status=gate.safeModeStatusOutMsg)
                add(drive, drive.ModelTag, "basilisk_project_native", 44)
                add(installed_sink, "installed_power_load", "basilisk_official_native", 43)
                whole_modules["installed_power_load"] = installed_sink
                whole_modules["installed_load_drive"] = drive
                connect_branch_power(load.branch, installed_sink)
                if load.branch != "bus":
                    connected(f"project_eps_pdu.{load.branch}StatusOutMsg", drive.ModelTag)
                connected("project_power_data_mode_gate.modeCodeOutMsg", drive.ModelTag)
                connected(f"{drive.ModelTag}.nodePowerOut", installed_sink.ModelTag)

            instrument = simpleInstrument.SimpleInstrument()
            instrument.nodeBaudRate = float(values.get("payload_data_rate_bps", 2_500_000.0))
            instrument.nodeDataName = "payload"
            from components.payload.timing import observation_timing
            from components.payload_sensor.acquisition import sensor_acquisition

            timing_options = observation_timing(values, "payload_")
            sensor_options = sensor_acquisition(values, "payload_sensor_")
            payload_faults = getattr(cfg.twin_attitude_profile, "payload_events", None)
            if payload_faults:
                sensor_options = sensor_acquisition(dict(frame_rate_hz=4., bits_per_frame=625000))
            payload_timing = None
            if timing_options is not None or sensor_options is not None:
                from components.payload.native_timing import NativeObservationTiming

                timing_class = payload_faults.timing_class(NativeObservationTiming) if payload_faults else NativeObservationTiming
                payload_timing = timing_class(
                    timing_options or (0., 0., math.inf),
                    instrument, pdu_requests["payload"].deviceCmdOutMsg, gate.payloadStatusOutMsg,
                    pdu.payloadStatusOutMsg, gate.modeCodeOutMsg, float(values.get("payload_power_w", 38.)),
                    float(values.get("payload_standby_power_w", 0.)),
                    sensor=sensor_options, guidance=tracking.attGuidOutMsg if sensor_options else None,
                )
                add(payload_timing, payload_timing.ModelTag, "basilisk_project_native", 41)
                whole_modules["payload_observation_timing"] = payload_timing
                pdu_requests["payload"].request_override = payload_timing.sequence_request
                instrument.nodeStatusInMsg.subscribeTo(payload_timing.command)
                connected("project_power_data_mode_gate.payloadStatusOutMsg", payload_timing.ModelTag)
                connected("project_eps_pdu.payloadStatusOutMsg", payload_timing.ModelTag)
                connected(f"{payload_timing.ModelTag}.command", "payload_instrument")
            else:
                instrument.nodeStatusInMsg.subscribeTo(gate.payloadCmdOutMsg)
                connected("project_power_data_mode_gate.payloadCmdOutMsg", "payload_instrument")
            add(instrument, "payload_instrument", "basilisk_official_native", 40)

            # Native DownlinkHandling is the only production downlink model.
            # Do not register an unbound SimpleTransmitter compatibility object:
            # Basilisk transmitters require at least one storage input, and an
            # unbound instance publishes uninitialised messages and can corrupt
            # the native task at execution time.
            from subsystems.comm_data.installed_storage import (
                InstalledStoragePartitions, installed_storage_settings, partition_settings, storage_policy, storage_rate_limits,
            )
            from subsystems.comm_data.installed_queues import InstalledStorageQueues, queue_routing
            partitions = installed_storage_settings(values)
            queues = queue_routing(values, partition_settings(values))
            full_disk_policy = storage_policy(values)
            rate_limits = storage_rate_limits(values)
            downlink_request = float(values.get("downlink_rate_bps", 1_500_000.0))
            if queues:
                storage = InstalledStorageQueues(partitions, queues, "payload", instrument.nodeDataOutMsg, cfg.step_s,
                                                 full_disk_policy=full_disk_policy, rate_limits=rate_limits)
                downlink_request = min(downlink_request, storage.partition_read_limit_bps)
            elif partitions:
                storage = InstalledStoragePartitions(partitions, "payload", instrument.nodeDataOutMsg,
                                                     full_disk_policy=full_disk_policy, rate_limits=rate_limits, step_s=cfg.step_s)
                downlink_request = min(downlink_request, storage.partition_read_limit_bps)
            else:
                storage = simpleStorageUnit.SimpleStorageUnit()
                storage.storageCapacity = float(values.get("storage_capacity_bits", 6_000_000_000.0))
                storage.addDataNodeToModel(instrument.nodeDataOutMsg)

            from subsystems.comm_data.builder import (
                build_comm_data_native_odh_downlink,
                build_whole_spacecraft_native_rf_access_chain,
            )
            from subsystems.comm_data.installed_radio import GroundStationSelector, InstalledRadio, station_configs, station_windows
            from subsystems.comm_data.fec_delivery import FecPacketDownlink, delivery_settings
            from components.antenna.rf_response import antenna_response
            from components.link_budget.margin import INSTALLED_MARGIN_KEYS, link_margin_settings
            from components.ground_station.receiver import receiver_overrides
            from components.transmitter.modcod import FEC_DELIVERY_KEY, MODCOD_KEYS, WAVEFORM_KEY, modcod_settings
            from components.transmitter.startup import STARTUP_KEY, transmitter_startup_delay
            downlink_frequency_hz = _downlink_carrier_hz(values)
            downlink_bandwidth_hz = float(values.get("downlink_bandwidth_hz", 1.0e6))
            antenna_options = antenna_response(values, "rf_antenna_")
            antenna_mount_enabled = bool(values.get("spacecraft_antenna_mount_enabled", False))
            spacecraft_antenna_orientation = tuple(float(x) for x in values.get(
                "spacecraft_antenna_orientation_b", (0.0, -0.41421356237309503, 0.0),
            ))
            native_pointing_loss = bool(values.get("link_pointing_loss_enabled", True))
            installed_antenna = bool(antenna_options.pattern or antenna_options.band_hz is not None or
                                     antenna_options.power_coupling != 1.)
            stations = station_configs(values)
            receivers = receiver_overrides(values, len(stations))
            access_chains = tuple(build_whole_spacecraft_native_rf_access_chain(
                ground_config=ground_config,
                sc_state_msg=sc.scStateOutMsg,
                frequency_hz=downlink_frequency_hz,
                ground_frequency_hz=values.get("downlink_receiver_frequency_hz"),
                ground_receiver=receiver,
                bandwidth_hz=downlink_bandwidth_hz,
                spacecraft_orientation_b=spacecraft_antenna_orientation,
                # Basilisk assumes the ground antenna is tracked. Replace its
                # spacecraft Gaussian response only when a measured cut is supplied.
                pointing_loss_enabled=not antenna_mount_enabled and not antenna_options.pattern and native_pointing_loss,
                frequency_loss_enabled=bool(values.get("link_frequency_loss_enabled", True)),
                atmospheric_attenuation_enabled=bool(values.get("link_atmospheric_attenuation_enabled", False)),
                sun_msg=sun_msg,
                planet_msgs=(earth_msg,),
                eclipse_msg=eclipse_model.eclipseOutMsgs[0],
            ) for ground_config, receiver in zip(stations, receivers, strict=True))
            rf_access = access_chains[0]
            for index, chain in enumerate(access_chains, 1):
                suffix = "" if index == 1 else f"_{index}"
                for model, tag, priority in (
                    (chain.ground_location, "ground_location", 58),
                    (chain.spacecraft_antenna, "spacecraft_antenna", 57),
                    (chain.ground_antenna, "ground_antenna", 57),
                    (chain.link_budget, "native_link_budget", 56),
                ):
                    add(model, tag + suffix, "basilisk_official_native", priority)
                connected("spacecraft.scStateOutMsg", "ground_location" + suffix)
                connected("spacecraft.scStateOutMsg", "spacecraft_antenna" + suffix)
                connected(f"ground_location{suffix}.currentGroundStateOutMsg", "ground_antenna" + suffix)
                connected(f"spacecraft_antenna{suffix}.antennaOutMsg", "native_link_budget" + suffix)
                connected(f"ground_antenna{suffix}.antennaOutMsg", "native_link_budget" + suffix)
            selected_ground = rf_access.ground_location
            selected_access = rf_access.access_msg
            selected_link = rf_access.link_budget_msg
            windows = station_windows(values, len(access_chains))
            receiver_bandwidths = tuple(receiver.get("bandwidth_hz") for receiver in receivers)
            select_station = (cfg.execution_controller is not None or len(access_chains) > 1
                              or any(windows) or any(receiver_bandwidths))
            if select_station:
                selected_ground = GroundStationSelector(
                    (chain.ground_location for chain in access_chains),
                    (chain.link_budget_msg for chain in access_chains),
                    windows=windows,
                    receiver_bandwidths=receiver_bandwidths,
                    transmit_bandwidth_hz=downlink_bandwidth_hz,
                )
                add(selected_ground, "ground_station_selector", "basilisk_project_native", 55)
                whole_modules["ground_station_selector"] = selected_ground
                selected_access = selected_ground.accessOutMsgs[0]
                selected_link = selected_ground.linkBudgetOutMsg
                for index in range(1, len(access_chains) + 1):
                    suffix = "" if index == 1 else f"_{index}"
                    connected(f"ground_location{suffix}.accessOutMsgs[0]", "ground_station_selector")
                    connected(f"native_link_budget{suffix}.linkBudgetOutPayload", "ground_station_selector")
            access_source = "ground_station_selector" if select_station else "ground_location"
            link_source = "ground_station_selector" if select_station else "native_link_budget"

            modulation = modcod_settings(values)
            startup_delay = transmitter_startup_delay(values)
            if startup_delay is None and cfg.execution_controller is not None:
                startup_delay = 0.0
            rf_gate = NativeRfDownlinkGate(
                max_pointing_error_deg=float(values.get("comm_max_pointing_error_deg", values.get("payload_max_pointing_error_deg", 20.0))),
                margin_threshold=link_margin_settings(values, "rf_"),
                modcod_settings=modulation,
                startup_delay_s=startup_delay,
                misc_loss_db=float(values.get("rf_misc_loss_db", 0.0)),
            )
            rf_gate.accessInMsg.subscribeTo(selected_access)
            rf_gate.linkBudgetInMsg.subscribeTo(selected_link)
            rf_gate.guidInMsg.subscribeTo(tracking.attGuidOutMsg)
            rf_gate.commandPermitInMsg.subscribeTo(gate.downlinkStatusOutMsg)
            if startup_delay is not None:
                rf_gate.transmitterRequestInMsg.subscribeTo(pdu_requests["comm"].deviceCmdOutMsg)
                rf_gate.transmitterPowerInMsg.subscribeTo(pdu.commStatusOutMsg)
                connected("project_eps_pdu.commStatusOutMsg", "project_native_rf_downlink_gate")
                connected(f"{pdu_requests['comm'].ModelTag}.deviceCmdOutMsg", "project_native_rf_downlink_gate")
            # Thermal subscription is completed after the network is built below.
            fec_settings = delivery_settings(values, queues.packet_bits if queues else None)
            if fec_settings:
                from subsystems.comm_data.packet_waveform import selected_waveform_packet
                native_downlink = FecPacketDownlink(
                    storage, "payload", downlink_request, fec_settings,
                    lambda: (rf_gate.modcod_profile, rf_gate.predicted_ebn0_db, rf_gate.link_active),
                    available_rate=lambda: rf_gate.modcod_rate_bps,
                    waveform_packet=selected_waveform_packet(values),
                )
                storage.addDataNodeToModel(native_downlink.nodeDataOutMsg)
            else:
                native_downlink, _owned_link_msg = build_comm_data_native_odh_downlink(
                    storage=storage,
                    data_name="payload",
                    bit_rate_request_bps=downlink_request,
                    packet_size_bits=float(
                        queues.packet_bits if queues and queues.packet_bits else values.get("downlink_packet_size_bits", 256.0)
                    ),
                    max_retransmissions=int(values.get("downlink_max_retransmissions", 10)),
                    link_active=False,
                    cnr_linear=0.0,
                    bandwidth_hz=downlink_bandwidth_hz,
                    frequency_hz=downlink_frequency_hz,
                    link_budget_msg=rf_gate.linkBudgetOutMsg,
                )
            # Complete every storage data-node subscription before registering
            # the storage model with the Basilisk task.  Mutating a native
            # subscriber vector after task registration can leave the C++
            # module with an invalid input topology.
            rf_gate.rate_request = native_downlink.getBitRateRequest
            if modulation:
                rf_gate.rate_request = lambda: downlink_request
                rf_gate.write_rate = native_downlink.setBitRateRequest
            component_rate = any(key.startswith("rf_") and not key.startswith("rf_antenna_") and
                                 key not in (INSTALLED_MARGIN_KEYS | MODCOD_KEYS | {STARTUP_KEY, WAVEFORM_KEY, FEC_DELIVERY_KEY}) for key in values)
            if component_rate or installed_antenna or antenna_mount_enabled:
                radio = InstalledRadio(values, sc.scStateOutMsg, selected_ground,
                                       downlink_request, downlink=native_downlink if component_rate else None)
                if modulation and component_rate:
                    rf_gate.rate_request = lambda: radio.effective_rate_bps
                if antenna_mount_enabled:
                    from components.antenna.pointing_mount import AntennaPointingMount

                    antenna_mount = AntennaPointingMount(
                        spacecraft_antenna_orientation,
                        float(values.get("spacecraft_antenna_mount_rate_deg_s", 30.0)),
                        float(values.get("spacecraft_antenna_mount_travel_deg", 90.0)),
                    )
                    antenna_mount.spacecraftInMsg.subscribeTo(sc.scStateOutMsg)
                    antenna_mount.groundInMsg.subscribeTo(selected_ground.currentGroundStateOutMsg)
                    antenna_mount.accessInMsg.subscribeTo(selected_access)
                    add(antenna_mount, antenna_mount.ModelTag, "basilisk_project_native", 46)
                    connected("spacecraft.scStateOutMsg", antenna_mount.ModelTag)
                    connected(f"{access_source}.currentGroundStateOutMsg", antenna_mount.ModelTag)
                    connected(antenna_mount.ModelTag, radio.ModelTag)
                    radio.pointing_mount = antenna_mount
                    radio.mount_pointing_loss_enabled = native_pointing_loss
                    whole_modules["antenna_mount"] = antenna_mount
                if installed_antenna or antenna_mount_enabled:
                    native_antenna = rf_access.spacecraft_antenna
                    reference_gain = (native_antenna.getAntennaDdB()
                                      + 10 * math.log10(native_antenna.getAntennaRadEfficiency()))
                    rf_gate.antenna_power_ratio = lambda: radio.native_antenna_power_ratio(reference_gain)
                add(radio, "installed_component_radio", "basilisk_project_native", 45)
                whole_modules["installed_radio"] = radio
                connected("spacecraft.scStateOutMsg", radio.ModelTag)
                connected(f"{access_source}.currentGroundStateOutMsg", radio.ModelTag)
                if installed_antenna or antenna_mount_enabled:
                    connected(radio.ModelTag, "project_native_rf_downlink_gate")
                if component_rate:
                    connected(radio.ModelTag, "native_downlink_handling")
            add(rf_gate, "project_native_rf_downlink_gate", "basilisk_project_native", 44)
            add(native_downlink, "native_downlink_handling",
                "basilisk_project_native" if fec_settings else "basilisk_official_native", 38)
            add(storage, "storage", "basilisk_project_native" if partitions else "basilisk_official_native", 35)
            if partitions:
                balance = storage
                connected("storage.readStorageOutMsg", "native_downlink_handling")
            else:
                balance = StorageBalanceObserver(instrument.nodeDataOutMsg, native_downlink.nodeDataOutMsg,
                                                 storage.storageUnitDataOutMsg)
                if payload_faults:
                    payload_faults.balance = balance
                add(balance, "project_storage_balance_observer", "basilisk_project_native", 34)
                connected("payload_instrument.nodeDataOutMsg", balance.ModelTag)
                connected("native_downlink_handling.nodeDataOutMsg", balance.ModelTag)
                connected("storage.storageUnitDataOutMsg", balance.ModelTag)
            connected("payload_instrument.nodeDataOutMsg", "storage")
            connected(f"{access_source}.accessOutMsgs[0]", "project_native_rf_downlink_gate")
            connected(f"{link_source}.{'linkBudgetOutMsg' if select_station else 'linkBudgetOutPayload'}",
                      "project_native_rf_downlink_gate")
            connected("project_power_data_mode_gate.downlinkStatusOutMsg", "project_native_rf_downlink_gate")
            connected("project_native_rf_downlink_gate.linkBudgetOutMsg", "native_downlink_handling")
            connected("native_downlink_handling.nodeDataOutMsg", "storage")

            # Use Basilisk's official ReactionWheelPower module per wheel.
            # Each module reads the actual C++ RWConfigLogMsg (Omega/u_current)
            # emitted by reactionWheelStateEffector after native actuator limits.
            # Priority 48 runs after PDU status and before recorder sampling.
            from Basilisk.simulation import ReactionWheelPower
            adcs_power_nodes = []
            for wheel_index, rw_state_msg in enumerate(rw.rwOutMsgs):
                power_node = ReactionWheelPower.ReactionWheelPower()
                power_node.ModelTag = f"reaction_wheel_power_{wheel_index}"
                power_node.basePowerNeed = adcs_power_base_w / len(rw_axes)
                power_node.elecToMechEfficiency = adcs_drive_efficiency
                # -1 disables regenerative braking; preserve the previous
                # bridge's no-energy-recovery assumption.
                power_node.mechToElecEfficiency = -1.0
                power_node.rwStateInMsg.subscribeTo(rw_state_msg)
                power_node.nodeStatusInMsg.subscribeTo(pdu.adcsStatusOutMsg)
                add(power_node, power_node.ModelTag, "basilisk_official_native", 48)
                connect_branch_power("adcs", power_node)
                connected(f"reaction_wheels.rwOutMsgs[{wheel_index}]", power_node.ModelTag)
                connected("project_eps_pdu.adcsStatusOutMsg", power_node.ModelTag)
                adcs_power_nodes.append(power_node)
            # Fixed active-mode Payload load: actual instrument activity and
            # PDU permission gate an official Basilisk SimplePowerSink.
            payload_status_adapter = PayloadActivityStatusAdapter(
                "project_payload_activity_status_adapter",
                data_msg=instrument.nodeDataOutMsg,
                enable_status_msg=pdu.payloadStatusOutMsg,
            )
            add(payload_status_adapter, payload_status_adapter.ModelTag, "basilisk_project_native", 39)
            from Basilisk.simulation import simplePowerSink
            payload_power_node = simplePowerSink.SimplePowerSink()
            payload_power_node.ModelTag = "native_payload_power"
            payload_power_node.nodePowerOut = -abs(float(values.get("payload_power_w", 38.0)))
            payload_power_node.powerStatus = 0
            if payload_timing is None:
                payload_power_node.nodeStatusInMsg.subscribeTo(payload_status_adapter.activeStatusOutMsg)
                connected(f"{payload_status_adapter.ModelTag}.activeStatusOutMsg", payload_power_node.ModelTag)
            else:
                payload_timing.power_sink = payload_power_node
                payload_power_node.nodeStatusInMsg.subscribeTo(pdu.payloadStatusOutMsg)
                connected(f"{payload_timing.ModelTag}.average_power_w", payload_power_node.ModelTag)
            add(payload_power_node, payload_power_node.ModelTag, "basilisk_official_native", 38)
            connect_branch_power("payload", payload_power_node)
            connected("payload_instrument.nodeDataOutMsg", payload_status_adapter.ModelTag)
            connected("project_eps_pdu.payloadStatusOutMsg", payload_status_adapter.ModelTag)
            comm_active_power_w = float(values.get("downlink_power_w", 16.0))
            comm_antenna_tx_power_w = float(rf_access.spacecraft_antenna.getAntennaP_Tx())
            if (
                not math.isfinite(comm_active_power_w)
                or not math.isfinite(comm_antenna_tx_power_w)
                or comm_active_power_w <= 0.0
                or comm_antenna_tx_power_w <= 0.0
                or comm_active_power_w + 1e-9 < comm_antenna_tx_power_w
            ):
                raise ValueError("NATIVE_COMM_ANTENNA_POWER_PROFILE_INVALID")
            comm_antenna_base_power_w = comm_active_power_w - comm_antenna_tx_power_w
            comm_status_adapter = DownlinkAntennaStatusAdapter(
                "project_comm_downlink_status_adapter",
                downlink_msg=native_downlink.downlinkOutMsg,
                enable_status_msg=pdu.commStatusOutMsg,
                antenna_msg=rf_access.spacecraft_antenna.antennaOutMsg,
            )
            add(comm_status_adapter, comm_status_adapter.ModelTag, "basilisk_project_native", 37)
            from Basilisk.simulation import antennaPower, simplePowerSink
            comm_power_node = antennaPower.AntennaPower()
            comm_power_node.ModelTag = "native_comm_antenna_power"
            # The official AntennaPower node consumes a power-only gated copy
            # of the physical SimpleAntenna log. Keep its own base draw at zero;
            # non-RF electronics overhead is a separate PDU-gated official sink.
            comm_power_node.basePowerNeed = 0.0
            comm_power_node.antennaSetStateInMsg.subscribeTo(comm_status_adapter.antennaPowerOutMsg)
            add(comm_power_node, comm_power_node.ModelTag, "basilisk_official_native", 36)
            connect_branch_power("comm", comm_power_node)

            comm_base_power_node = simplePowerSink.SimplePowerSink()
            comm_base_power_node.ModelTag = "native_comm_base_power"
            comm_base_power_node.nodePowerOut = -comm_antenna_base_power_w
            comm_base_power_node.powerStatus = 0
            comm_base_power_node.nodeStatusInMsg.subscribeTo(comm_status_adapter.txStatusOutMsg)
            add(comm_base_power_node, comm_base_power_node.ModelTag, "basilisk_official_native", 36)
            connect_branch_power("comm", comm_base_power_node)

            connected("spacecraft_antenna.antennaOutMsg", "project_comm_downlink_status_adapter")
            connected("native_downlink.downlinkOutMsg", "project_comm_downlink_status_adapter")
            connected("project_eps_pdu.commStatusOutMsg", "project_comm_downlink_status_adapter")
            connected("project_comm_downlink_status_adapter.antennaPowerOutMsg", comm_power_node.ModelTag)
            connected("project_comm_downlink_status_adapter.txStatusOutMsg", comm_base_power_node.ModelTag)
            whole_modules.update({
                "adcs_power_nodes": adcs_power_nodes,
                "payload_power_node": payload_power_node,
                "payload_status_adapter": payload_status_adapter,
                "comm_power_node": comm_power_node,
                "comm_base_power_node": comm_base_power_node,
                "comm_status_adapter": comm_status_adapter,
                "comm_antenna_base_power_w": comm_antenna_base_power_w,
                "comm_antenna_tx_power_w": comm_antenna_tx_power_w,
                "rf_access": rf_access,
                "rf_access_chains": access_chains,
                "rf_receivers_follow_carrier": tuple(
                    "frequency_hz" not in receiver and values.get("downlink_receiver_frequency_hz") is None
                    for receiver in receivers
                ),
                "selected_ground_access": selected_access,
                "selected_ground_state": selected_ground.currentGroundStateOutMsg,
                "selected_native_link": selected_link,
                "rf_gate": rf_gate,
                "native_downlink": native_downlink,
                "storage_balance": balance,
            })

            propulsion_enabled = bool(
                values.get("propulsion_enabled", values.get("enable_propulsion", False))
            ) or any(
                event.effect in {
                    "propulsion_thruster_ignition_failure",
                    "propulsion_burn_impulse_loss",
                }
                for event in cfg.events
            )
            if propulsion_enabled:
                from subsystems.propulsion.builder import (
                    build_nominal_propulsion_config,
                    build_propulsion_basilisk_assembly_graph, installed_thruster_geometry,
                )

                propulsion_cfg = build_nominal_propulsion_config(thruster_count=values.get("propulsion_thruster_count", 2))
                thruster_count = int(propulsion_cfg.thruster_command.num_thrusters)
                burn_on_time_s = max(float(values.get("propulsion_burn_on_time_s", 0.5)), 0.0)
                burn_start_s = max(float(values.get("propulsion_burn_start_s", 30.0)), 0.0)
                initial_propellant_kg = max(float(values.get("propulsion_initial_propellant_kg", 1.0)), 0.0)
                tank_capacity_kg = max(float(values.get("propulsion_tank_capacity_kg", 2.0)), initial_propellant_kg)
                from components.fuel_tank.model import installed_tank_config

                reserve = installed_tank_config(values, tank_capacity_kg).unusable_residual_kg
                min_burn_soc = max(0.0, min(float(values.get("propulsion_min_burn_soc", 0.30)), 1.0))
                geometry = installed_thruster_geometry(values)
                min_pulse_s = float(values.get("propulsion_min_pulse_s", .05))
                if not math.isfinite(min_pulse_s) or not 0 < min_pulse_s <= 10:
                    raise ValueError("NATIVE_PROPULSION_MIN_PULSE_OUT_OF_RANGE")
                propulsion_cfg = replace(
                    propulsion_cfg,
                    thruster_command=replace(
                        propulsion_cfg.thruster_command,
                        nominal_on_time_s=burn_on_time_s,
                        active_ids=tuple(range(thruster_count)),
                        min_pulse_s=min_pulse_s,
                    ),
                    # NativePulseInterval integrates the ramps once per dynamics interval.
                    thruster_physical=replace(geometry, valve_transients=tuple(
                        (op, cl, 0., 0.) for op, cl, _, _ in geometry.valve_transients
                    )),
                    fuel_tank=replace(
                        propulsion_cfg.fuel_tank,
                        initial_mass_kg=initial_propellant_kg,
                        capacity_kg=tank_capacity_kg,
                    ),
                    min_soc_for_burn=min_burn_soc,
                    require_eps_permission=True,
                )
                propulsion_graph = build_propulsion_basilisk_assembly_graph(
                    propulsion_cfg,
                    on_time_s=tuple(0.0 for _ in range(thruster_count)),
                )
                # The installed tank's propMassInit is the run-wide reference.
                # Interactive recorders keep only the current segment.
                propulsion_initial_mass_kg = float(propulsion_cfg.fuel_tank.initial_mass_kg)
                sc.addDynamicEffector(propulsion_graph.thruster_effector)
                propulsion_graph.fuel_tank.addThrusterSet(propulsion_graph.thruster_effector)
                sc.addStateEffector(propulsion_graph.fuel_tank)
                from components.thruster.native_interval import NativePulseInterval, RestorePulseRatings
                interval = NativePulseInterval(propulsion_graph.thruster_effector, geometry.valve_transients)
                if hasattr(cfg.twin_attitude_profile, "prop_events"):
                    cfg.twin_attitude_profile.prop_events.install(add, sc, propulsion_graph.fuel_tank, interval)
                    whole_modules["prop_events"] = cfg.twin_attitude_profile.prop_events
                restore_interval = RestorePulseRatings(interval)
                add(interval, interval.ModelTag, "basilisk_project_native", 105)
                add(restore_interval, restore_interval.ModelTag, "basilisk_project_native", 98)
                whole_modules["propulsion_interval"] = interval
                whole_modules["propulsion_interval_restore"] = restore_interval
                add(propulsion_graph.thruster_effector, "propulsion_thrusters", "basilisk_official_native", 97)
                add(propulsion_graph.fuel_tank, "propulsion_fuel_tank", "basilisk_official_native", 95)
                if cfg.execution_controller is not None or any(event.effect in THRUSTER_EFFECTS for event in cfg.events):
                    effects, restore = make_thruster_effects(propulsion_graph.thruster_effector, cfg.events)
                    add(effects, effects.ModelTag, "basilisk_project_native", 106)
                    add(restore, restore.ModelTag, "basilisk_project_native", 96)
                    whole_modules["thruster_effects"] = effects
                    whole_modules["thruster_effects_restore"] = restore
                    connected(effects.ModelTag, "propulsion_thrusters")
                    connected("propulsion_thrusters", restore.ModelTag)
                if propulsion_enabled:
                    from components.fuel_tank.native_feed import TankFeedLimit, TankFeedRestore

                    feed = TankFeedLimit(sc, propulsion_graph.fuel_tank, propulsion_graph.thruster_effector, reserve, interval=interval)
                    add(feed, feed.ModelTag, "basilisk_project_native", 103)
                    restore_feed = TankFeedRestore(feed)
                    add(restore_feed, restore_feed.ModelTag, "basilisk_project_native", 99)
                    connected("propulsion_fuel_tank.massState", feed.ModelTag)
                    connected(feed.ModelTag, "propulsion_thrusters")
                    whole_modules["propulsion_feed"] = feed
                propulsion_controller = PropulsionBurnController(
                    burn_start_s=burn_start_s,
                    on_time_s=tuple(burn_on_time_s for _ in range(thruster_count)),
                    min_soc=min_burn_soc,
                    min_pulse_s=min_pulse_s,
                    events=cfg.events,
                )
                from sat_sim.nominal_schedule import schedule_rows
                propulsion_controller.schedule = schedule_rows(values, "pulse_schedule", cfg.duration_s, cfg.step_s)
                if cfg.transfer_plan or cfg.execution_controller is not None:
                    from .transfer_guidance import TransferGuidance
                    factory = getattr(cfg.twin_attitude_profile, "guidance_factory", TransferGuidance)
                    guidance = factory(sc, reference, propulsion_controller, cfg.step_s)
                    if factory is not TransferGuidance:
                        guidance.bind(cfg.twin_attitude_profile)
                    guidance.tank_message = propulsion_graph.fuel_tank.fuelTankOutMsg
                    if cfg.transfer_plan:
                        guidance.arm(cfg.transfer_plan)
                    add(guidance, guidance.ModelTag, "basilisk_project_native", 104)
                    whole_modules["transfer_guidance"] = guidance
                propulsion_controller.batteryInMsg.subscribeTo(battery.batPowerOutMsg)
                propulsion_controller.safeModeInMsg.subscribeTo(gate.safeModeStatusOutMsg)
                add(propulsion_controller, "project_propulsion_burn_controller", "basilisk_project_native", 102)
                connected("battery.batPowerOutMsg", "project_propulsion_burn_controller")
                connected("project_power_data_mode_gate.safeModeStatusOutMsg", "project_propulsion_burn_controller")
                timing = geometry.valve_transients
                if any(open_s or close_s for open_s, close_s, _, _ in timing):
                    from components.thruster.native_valve import ThrusterValveDelays

                    valve = ThrusterValveDelays(propulsion_controller.commandOutMsg, timing, min_pulse_s)
                    add(valve, valve.ModelTag, "basilisk_project_native", 101)
                    whole_modules["propulsion_thruster_valve"] = valve
                    propulsion_graph.thruster_effector.cmdsInMsg.subscribeTo(valve.output)
                    connected("project_propulsion_burn_controller.commandOutMsg", valve.ModelTag)
                    connected(f"{valve.ModelTag}.output", "propulsion_thrusters")
                else:
                    propulsion_graph.thruster_effector.cmdsInMsg.subscribeTo(propulsion_controller.commandOutMsg)
                    connected("project_propulsion_burn_controller.commandOutMsg", "propulsion_thrusters")
                connected("propulsion_thrusters", "spacecraft")
                connected("propulsion_thrusters", "propulsion_fuel_tank")
                connected("propulsion_fuel_tank", "spacecraft")
                propulsion_power_w = float(values.get("propulsion_power_w", 20.0))
                if not math.isfinite(propulsion_power_w) or not 0.0 <= propulsion_power_w <= 500.0:
                    raise ValueError("NATIVE_PROPULSION_POWER_OUT_OF_RANGE")
                propulsion_power_nodes = []
                propulsion_status_adapters = []
                for thruster_index, thruster_msg in enumerate(propulsion_graph.thruster_effector.thrusterOutMsgs):
                    status_adapter = ThrusterActivityStatusAdapter(
                        f"project_propulsion_activity_status_{thruster_index}",
                        thruster_output_msg=thruster_msg,
                        require_positive_thrust=True,
                    )
                    # Burn-start permission does not abort an issued burn and
                    # must never erase electrical draw from ongoing activity.
                    add(status_adapter, status_adapter.ModelTag, "basilisk_project_native", 56)
                    power_node = simplePowerSink.SimplePowerSink()
                    power_node.ModelTag = f"native_propulsion_power_{thruster_index}"
                    power_node.nodePowerOut = -propulsion_power_w
                    power_node.nodeStatusInMsg.subscribeTo(status_adapter.activeStatusOutMsg)
                    add(power_node, power_node.ModelTag, "basilisk_official_native", 54)
                    battery.addPowerNodeToModel(power_node.nodePowerOutMsg)
                    connected(f"propulsion_thrusters.thrusterOutMsgs[{thruster_index}]", status_adapter.ModelTag)
                    connected(f"{status_adapter.ModelTag}.activeStatusOutMsg", power_node.ModelTag)
                    connected(f"{power_node.ModelTag}.nodePowerOutMsg", "battery")
                    propulsion_status_adapters.append(status_adapter)
                    propulsion_power_nodes.append(power_node)
                whole_modules.update({
                    "propulsion_graph": propulsion_graph,
                    "propulsion_controller": propulsion_controller,
                    "propulsion_thrusters": propulsion_graph.thruster_effector,
                    "propulsion_fuel_tank": propulsion_graph.fuel_tank,
                    "propulsion_power_nodes": tuple(propulsion_power_nodes),
                    "propulsion_status_adapters": tuple(propulsion_status_adapters),
                })

            from subsystems.thermal.builder import (
                attach_thermal_network_graph_to_task,
                build_thermal_network_assembly_graph,
            )
            from subsystems.thermal.network_config import (
                ThermalConductionPath,
                ThermalNodeParams,
                build_nominal_thermal_network_config,
            )
            base_thermal_cfg = build_nominal_thermal_network_config()
            # Internal dissipation must be funded by actual EPS messages. The
            # standalone network defaults otherwise duplicate active-load heat.
            thermal_nodes = {name: replace(node, internal_heat_w=0.0)
                             for name, node in base_thermal_cfg.nodes.items()}
            battery_node = thermal_nodes["battery"]
            thermal_nodes["battery"] = replace(
                battery_node,
                initial_temp_k=float(values.get("initial_battery_temp_k", battery_node.initial_temp_k)),
            )
            # Add explicit communication and propulsion nodes so local thermal
            # margins are not hidden inside the electronics/payload temperatures.
            thermal_nodes["comm"] = ThermalNodeParams(
                mass_kg=float(values.get("comm_thermal_mass_kg", 2.5)),
                specific_heat_j_per_kg_k=float(values.get("comm_specific_heat_j_kg_k", 700.0)),
                surface_area_m2=float(values.get("comm_radiating_area_m2", 0.08)),
                emissivity=float(values.get("comm_emissivity", 0.80)),
                absorptivity=float(values.get("comm_absorptivity", 0.25)),
                initial_temp_k=float(values.get("initial_comm_temp_k", 295.0)),
                min_temp_k=float(values.get("comm_min_temp_k", 230.0)),
                max_temp_k=float(values.get("comm_max_temp_k", 335.0)),
            )
            thermal_nodes["propulsion"] = ThermalNodeParams(
                mass_kg=float(values.get("propulsion_thermal_mass_kg", 4.0)),
                specific_heat_j_per_kg_k=float(values.get("propulsion_specific_heat_j_kg_k", 650.0)),
                surface_area_m2=float(values.get("propulsion_radiating_area_m2", 0.10)),
                emissivity=float(values.get("propulsion_emissivity", 0.80)),
                absorptivity=float(values.get("propulsion_absorptivity", 0.25)),
                initial_temp_k=float(values.get("initial_propulsion_temp_k", 292.0)),
                min_temp_k=float(values.get("propulsion_min_temp_k", 220.0)),
                max_temp_k=float(values.get("propulsion_max_temp_k", 350.0)),
            )
            # User-facing project thermal-network physics: these values modify
            # the actual Basilisk-scheduled ThermalNetworkSysModel, never a
            # synthetic post-run curve or an upstream Basilisk heat module.
            payload_node = thermal_nodes["payload"]
            thermal_fields = {
                "payload_thermal_mass_kg": (3., 0., 50.),
                "payload_specific_heat_j_kg_k": (600., 0., 3000.),
                "payload_thermal_emissivity": (.75, 0., 1.),
                "payload_radiator_area_m2": (.25, 0., 5.),
                "battery_heater_power_w": (12., 0., 100.),
                "battery_heater_setpoint_k": (286., 240., 310.),
                "solar_panel_structure_conductance_w_k": (2., 0., 20.),
            }
            thermal_operator = {key: float(values.get(key, default))
                                for key, (default, _, _) in thermal_fields.items()}
            for key, val in thermal_operator.items():
                _, lower, upper = thermal_fields[key]
                if not math.isfinite(val) or val < lower or val > upper or (
                    key in {"payload_thermal_mass_kg", "payload_specific_heat_j_kg_k"} and val <= 0
                ):
                    raise ValueError(f"NATIVE_THERMAL_FIELD_OUT_OF_RANGE:{key}")
            thermal_nodes["payload"] = replace(
                payload_node,
                initial_temp_k=float(values.get("initial_payload_temp_k", payload_node.initial_temp_k)),
                surface_area_m2=float(values.get("payload_surface_area_m2", payload_node.surface_area_m2)),
                absorptivity=float(values.get("payload_thermal_absorptivity", payload_node.absorptivity)),
                mass_kg=thermal_operator["payload_thermal_mass_kg"],
                specific_heat_j_per_kg_k=thermal_operator["payload_specific_heat_j_kg_k"],
                emissivity=thermal_operator["payload_thermal_emissivity"],
            )
            thermal_radiators = dict(base_thermal_cfg.radiators)
            from components.radiator.surface import installed_surface

            radiator_surface = installed_surface(values)
            thermal_radiators["payload"] = replace(
                thermal_radiators["payload"],
                area_m2=thermal_operator["payload_radiator_area_m2"],
                emissivity=values.get("payload_radiator_emissivity", thermal_radiators["payload"].emissivity),
                surface=radiator_surface,
                deployable=thermal_radiators["payload"].deployable if radiator_surface is None else False,
            )
            thermal_heaters = dict(base_thermal_cfg.heaters)
            thermal_heaters["battery"] = replace(
                thermal_heaters["battery"],
                power_w=thermal_operator["battery_heater_power_w"],
                setpoint_k=thermal_operator["battery_heater_setpoint_k"],
                efficiency=values.get("heater_thermal_efficiency", thermal_heaters["battery"].efficiency),
                initial_on=values.get("heater_initial_on"),
                sensor_node=values.get("heater_sensor_node"),
                target_node=values.get("heater_target_node"),
                hysteresis_k=2 * values.get("heater_deadband_k", thermal_heaters["battery"].hysteresis_k / 2.),
            )
            # Replace the existing link, rather than adding a parallel hidden
            # conductance. The original 2 W/K remains the compatibility default.
            conduction_paths = [
                replace(path, conductance_w_per_k=thermal_operator["solar_panel_structure_conductance_w_k"])
                if {path.from_node, path.to_node} == {"solar_panel", "structure"} else path
                for path in base_thermal_cfg.conduction_paths
            ] + [
                ThermalConductionPath("comm", "structure", float(values.get("comm_structure_conductance_w_k", 0.35))),
                ThermalConductionPath("propulsion", "structure", float(values.get("propulsion_structure_conductance_w_k", 0.45))),
            ]
            from subsystems.thermal.installed_routing import apply_conduction_overrides, conduction_overrides, heat_destinations

            heat_routes = heat_destinations(values, whole=True)
            conduction_paths = apply_conduction_overrides(conduction_paths, conduction_overrides(values))
            thermal_cfg = replace(
                base_thermal_cfg,
                nodes=thermal_nodes,
                conduction_paths=conduction_paths,
                radiators=thermal_radiators,
                heaters=thermal_heaters,
                solar_panels=None,  # Native finite-Earth boundary supplies external heat below.
                duration_s=max(cfg.duration_s, cfg.step_s),
                step_s=cfg.step_s,
            )
            housekeeping_allocation = (
                {"battery": 2./18., "electronics": 8./18., "adcs": 3./18., "solar_panel": 5./18.}
                if heat_routes["bus"] == "distributed" else {heat_routes["bus"]: 1.}
            )
            thermal_inputs = [
                (delivered_power[sink.ModelTag], fraction, node, f"bus_{node}")
                for node, fraction in housekeeping_allocation.items()
            ] + [
                (delivered_power[payload_power_node.ModelTag], 0.95, heat_routes["payload"], "payload.instrument_active"),
                (delivered_power[comm_power_node.ModelTag], 0.90, heat_routes["comm"], "comm_antenna_tx"),
                (delivered_power[comm_base_power_node.ModelTag], 0.90, heat_routes["comm"], "comm_base_tx"),
            ]
            for wheel_index, power_node in enumerate(whole_modules["adcs_power_nodes"]):
                thermal_inputs.append((delivered_power[power_node.ModelTag], 0.90, heat_routes["adcs"], f"adcs_rw_{wheel_index}"))
            for power_node in whole_modules.get("propulsion_power_nodes", ()):
                thermal_inputs.append((power_node.nodePowerOutMsg, 0.85, heat_routes["propulsion"], "propulsion_activity"))
            thermal_graph = build_thermal_network_assembly_graph(
                duration_s=cfg.duration_s,
                step_s=cfg.step_s,
                power_inputs=thermal_inputs,
                eclipse_msg=eclipse_model.eclipseOutMsgs[0],
                thermal_network_cfg=thermal_cfg,
            )
            attach_thermal_network_graph_to_task(sim, task_name, thermal_graph, power_sampling_task_name=task_name)
            if cfg.twin_thermal_profile is not None:
                cfg.twin_thermal_profile.attach(sim, task_name, thermal_graph.network)
            from .thermal_environment import NativeThermalEnvironment
            thermal_graph.network.radiative_environment = NativeThermalEnvironment(
                spacecraft_msg=sc.scStateOutMsg, sun_msg=sun_msg, earth_msg=earth_msg,
                eclipse_msg=eclipse_model.eclipseOutMsgs[0], panel=panel,
                earth_ir_exitance_w_m2=values.get('thermal_earth_ir_w_m2', 234.),
                earth_albedo=values.get('thermal_earth_albedo', .30),
                panel_front_absorptivity=values.get('thermal_panel_front_absorptivity', .90),
                panel_back_absorptivity=values.get('thermal_panel_back_absorptivity', .35),
            )
            instantiated.append({"tag": "thermal_network", "source": "project_deterministic_model"})
            for name in sorted(thermal_graph.nodes):
                instantiated.append({"tag": f"thermal_node_{name}", "source": "project_deterministic_model"})
            for heater in thermal_graph.heaters.values():
                heater.subscribe_enable(pdu.heaterStatusOutMsg)
                if "heater" in branch_limiters:
                    branch_limiters["heater"].attach(heater.electricalPowerOutMsg, apply=heater.apply_power_allocation)
                battery.addPowerNodeToModel(heater.electricalPowerOutMsg)
                branch_actual["heater"].append(heater.electricalPowerOutMsg)
            for branch, limiter in branch_limiters.items():
                add(limiter, limiter.ModelTag, "basilisk_project_native", -1)
            whole_modules["branch_limiters"] = branch_limiters
            whole_modules["branch_actual"] = branch_actual
            gate.subscribe_thermal_status(thermal_graph.network.thermalStatusOutMsg)
            rf_gate.thermalStatusInMsg.subscribeTo(thermal_graph.network.thermalStatusOutMsg)
            connected("thermal_network.thermalStatusOutMsg", "project_power_data_mode_gate")
            connected("thermal_network.thermalStatusOutMsg", "project_native_rf_downlink_gate")
            connected("project_eps_pdu.heaterStatusOutMsg", "thermal_network.heaters")
            connected("thermal_network.heaters.electricalPowerOutMsg", "battery")

            if hasattr(cfg.twin_attitude_profile,"comm_events"):
                cfg.twin_attitude_profile.comm_events.install(add, rf_gate, storage)
            if hasattr(cfg.twin_attitude_profile,"thermal_events"):
                cfg.twin_attitude_profile.thermal_events.install(add, thermal_graph)
            if hasattr(cfg.twin_attitude_profile,"eps_events"):
                cfg.twin_attitude_profile.eps_events.install(add,panel,battery,branch_actual,pdu)
            parameter_events = WholeSpacecraftParameterEventController(
                cfg.events, battery=battery, solar_panel=panel, thermal=thermal_graph.network
            )
            parameter_events.twin_power_profile = cfg.twin_power_profile
            add(parameter_events, "project_whole_parameter_event_controller", "basilisk_project_native", 58)
            connected("project_whole_parameter_event_controller", "solar_panel.parameters")
            connected("project_whole_parameter_event_controller", "battery.parameters")
            connected("project_whole_parameter_event_controller", "thermal_network.radiators")

            whole_modules.update({
                "panel": panel, "battery": battery, "instrument": instrument,
                "storage": storage, "thermal": thermal_graph.network,
                "thermal_graph": thermal_graph, "parameter_events": parameter_events,
            })


        # Install the mission timeline before constructing native message recorders.
        def apply_mission_mode(mode, overrides):
            # Old tasks and the historical inertialPoint command requested both services.
            profiles = {"standby": (0, False, False), "observation": (1, True, False),
                        "downlink": (2, False, True), "safe": (3, False, False),
                        "inertialPoint": (4, True, True)}
            code, payload, downlink = profiles[mode]
            safe = mode == "safe"
            whole_modules["gate"].mission_mode_code = code
            controller_burn = whole_modules.get("propulsion_controller")
            if controller_burn is not None:
                controller_burn.mission_inhibit = safe
            requests = whole_modules["pdu_requests"]
            for channel, default, key in (("payload", payload, "mission_payload_request"),
                                          ("comm", downlink, "mission_downlink_request")):
                policy = overrides.get(key, "auto")
                requests[channel].requested = not safe and (default if policy == "auto" else policy == "on_request")
            requests["adcs"].requested = True
            requests["heater"].requested = True

        if not cfg.adcs_only:
            apply_mission_mode(values.get("mission_mode", "inertialPoint"), values)
            from sat_sim.nominal_schedule import schedule_rows
            from .project_native_modules import MissionTimeline
            timeline = schedule_rows(values, "mission_schedule", cfg.duration_s, cfg.step_s)
            # An empty timeline is a real native state, not missing telemetry.
            # Keep whole-spacecraft trace schemas identical for single, segmented
            # and persistent execution, even when no mission rows are configured.
            injection = getattr(cfg.twin_attitude_profile, "injection", None)
            if hasattr(injection, "bind"):
                injection.bind(star_fault, imu_fault)
            if hasattr(cfg.twin_attitude_profile, "timed_commands"):
                from sat_sim.interactive.twin_mission import TwinTimeline
                timeline_controller = TwinTimeline(timeline, apply_mission_mode,
                                                   cfg.twin_attitude_profile.timed_commands, whole_modules)
                cfg.twin_attitude_profile.mission = timeline_controller
            else:
                timeline_controller = MissionTimeline(timeline, apply_mission_mode)
            add(timeline_controller, "mission_timeline", "basilisk_project_native", 130)
            whole_modules["mission_timeline"] = timeline_controller

        messages = {
            "state": sc.scStateOutMsg,
            "guid": tracking.attGuidOutMsg,
            "reference": reference.attRefOutMsg,
            "rw": rw.rwSpeedOutMsg,
            "rw_measured": rw_speed_fault.speedOutMsg,
            "rw_command_raw": motor.rwMotorTorqueOutMsg,
            "rw_command_applied": rw_fault.commandOutMsg,
            "rw_effective_drag": rw_fault.dragOutMsg,
            "rw_effective_torque_limit": rw_fault.torqueLimitOutMsg,
            "rw_effective_speed_limit": rw_fault.speedLimitOutMsg,
            "rw_operating_speed_limit": rw_fault.operatingLimitOutMsg,
            "rw_operating_momentum": rw_fault.operatingMomentumOutMsg,
            "star_raw": star_raw,
            "star": star_fault.starOutMsg,
            "star_valid": star_fault.validOutMsg,
            "imu_raw": imu.sensorOutMsg,
            "imu": imu_fault.imuOutMsg,
            "imu_valid": imu_fault.imuValidOutMsg,
            "sensor_route_imu": imu_fault.route.status,
            "sensor_route_star": star_fault.route.status,
            "sensor_route_mag": fusion.mag_route.status,
            "sensor_route_css": fusion.css_route.status,
            "sensor_route_mag_field": fusion.mag_used_field,
            "imu_bias": imu_fault.biasOutMsg,
            "imu_noise": imu_fault.noiseOutMsg,
            "mag": mag_outputs[0],
            "mag_reference": magnetic.envOutMsgs[0],
            "sun_sensor": sun_sensor.cssDataOutMsg,
            "sun_vector_raw": sun_direction.bodyOutMsg,
            "sun_vector": sun_fault.vectorOutMsg,
            "sun_valid": sun_fault.validOutMsg,
            "fusion_source_mode": fusion.sourceModeOutMsg,
            "fusion_css_used": fusion.cssUsedOutMsg,
            "fusion_mag_used": fusion.magUsedOutMsg,
            "fusion_body_rate_valid": fusion.bodyRateValidOutMsg,
            "fusion_attitude": fusion.attOutMsg,
            "earth_sensor": earth_sensor.directionOutMsg,
            "earth_reference": earth_sensor.referenceOutMsg,
            "eclipse": eclipse_model.eclipseOutMsgs[0],
            "event_fault": event_status.faultOutMsg,
            "event_degradation": event_status.degradationOutMsg,
            "event_constraint": event_status.constraintOutMsg,
        }
        if imu_bias_walk is not None:
            messages["imu_bias_walk"] = imu_bias_walk.biasWalkOutMsg
        if space_weather is not None and atmosphere_model is not None and wind_model is not None:
            messages["atmosphere"] = atmosphere_model.envOutMsgs[0]
            messages["wind"] = wind_model.envOutMsgs[0]
            for message_index, weather_message in enumerate(space_weather.swDataOutMsgs):
                messages[f"space_weather_{message_index:02d}"] = weather_message
        for wheel_index, rw_state_msg in enumerate(rw.rwOutMsgs):
            messages[f"rw_state_{wheel_index}"] = rw_state_msg
        if not cfg.adcs_only:
            messages.update({
                "battery": whole_modules["battery"].batPowerOutMsg,
                "panel": whole_modules["panel"].nodePowerOutMsg,
                "bus_power": whole_modules["bus_power"].nodePowerOutMsg,
                "payload_power": whole_modules["payload_power_node"].nodePowerOutMsg,
                "downlink_power": whole_modules["comm_power_node"].nodePowerOutMsg,
                "comm_base_power": whole_modules["comm_base_power_node"].nodePowerOutMsg,
                "comm_tx_status": whole_modules["comm_status_adapter"].txStatusOutMsg,
                "comm_idle_status": whole_modules["comm_status_adapter"].idleStatusOutMsg,
                "instrument": whole_modules["instrument"].nodeDataOutMsg,
                "storage": whole_modules["storage"].storageUnitDataOutMsg,
                "temperature": whole_modules["thermal_graph"].nodes["payload"].tempOutMsg,
                "thermal_status": whole_modules["thermal"].thermalStatusOutMsg,
                **({"installed_radio": whole_modules["installed_radio"]} if "installed_radio" in whole_modules else {}),
                "ground_access": whole_modules["selected_ground_access"],
                "selected_ground_state": whole_modules["selected_ground_state"],
                "native_link_budget": whole_modules["selected_native_link"],
                "native_tx_antenna": whole_modules["rf_access"].spacecraft_antenna.antennaOutMsg,
                "gated_link_budget": whole_modules["rf_gate"].linkBudgetOutMsg,
                "rf_margin": whole_modules["rf_gate"],
                "downlink_handling": whole_modules["native_downlink"].downlinkOutMsg,
                **({"fec_delivery": whole_modules["native_downlink"]} if values.get("rf_fec_delivery_enabled") else {}),
                "downlink_node": whole_modules["native_downlink"].nodeDataOutMsg,
                "storage_balance": whole_modules["storage_balance"],
                "payload_status": whole_modules["gate"].payloadStatusOutMsg,
                "downlink_status": whole_modules["gate"].downlinkStatusOutMsg,
                "safe_mode_status": whole_modules["gate"].safeModeStatusOutMsg,
                "mission_mode": whole_modules["gate"].modeCodeOutMsg,
                "payload_request": whole_modules["pdu_requests"]["payload"].deviceCmdOutMsg,
                "downlink_request": whole_modules["pdu_requests"]["comm"].deviceCmdOutMsg,
                "pdu_payload_status": whole_modules["pdu"].payloadStatusOutMsg,
                "pdu_adcs_status": whole_modules["pdu"].adcsStatusOutMsg,
                "pdu_comm_status": whole_modules["pdu"].commStatusOutMsg,
                "pdu_heater_status": whole_modules["pdu"].heaterStatusOutMsg,
            })
            if "antenna_mount" in whole_modules:
                messages["antenna_mount"] = whole_modules["antenna_mount"]
            if "ground_station_selector" in whole_modules:
                messages["ground_station_selector"] = whole_modules["ground_station_selector"]
            if "installed_power_load" in whole_modules:
                messages["installed_power_load"] = whole_modules["installed_power_load"].nodePowerOutMsg
                messages["installed_load_drive"] = whole_modules["installed_load_drive"]
            if cfg.execution_controller is not None:
                messages["pdu_recovery"] = whole_modules["pdu"]
            messages.update({f"branch_limit_{branch}": limiter for branch, limiter in whole_modules["branch_limiters"].items()})
            for branch, sources in whole_modules["branch_actual"].items():
                messages.update({f"branch_actual_{branch}_{index}": source for index, source in enumerate(sources)})
            if "payload_observation_timing" in whole_modules:
                timing_drive = whole_modules["payload_observation_timing"]
                recorder_key = "payload_sensor_acquisition" if timing_drive.sensor else "payload_observation_timing"
                messages[recorder_key] = timing_drive
                messages["payload_status"] = timing_drive.status
            if isinstance(whole_modules["battery"], ComponentBatteryStorage):
                messages["battery_power_flow"] = whole_modules["battery"]
            if "solar_tracker" in whole_modules:
                messages["solar_tracker"] = whole_modules["solar_tracker"]
            for wheel_index, power_node in enumerate(whole_modules["adcs_power_nodes"]):
                messages[f"adcs_power_{wheel_index}"] = power_node.nodePowerOutMsg
            for thermal_node_name, thermal_node in whole_modules["thermal_graph"].nodes.items():
                messages[f"thermal_temp_{thermal_node_name}"] = thermal_node.temperatureOutMsg
                messages[f"thermal_safe_{thermal_node_name}"] = thermal_node.thermalStatusOutMsg
                messages[f"thermal_flow_{thermal_node_name}"] = thermal_node
            for name, heater in whole_modules["thermal_graph"].heaters.items():
                messages[f"thermal_heater_electrical_{name}"] = heater.electricalPowerOutMsg
                messages[f"thermal_heater_loop_{name}"] = heater
            if cfg.execution_controller is not None:
                messages.update({f"thermal_radiator_control_{name}": radiator
                                 for name, radiator in whole_modules["thermal_graph"].radiators.items()})
            battery_heat_bridge = whole_modules["thermal_graph"].network.power_bridges.get("battery")
            if battery_heat_bridge is not None:
                messages["thermal_flow_battery_bridge"] = battery_heat_bridge
            if "propulsion_controller" in whole_modules:
                messages.update({
                    "burn_battery": battery.batPowerOutMsg,
                    "burn_safe": gate.safeModeStatusOutMsg,
                    "burn_reasons": gate.safeReasonOutMsg,
                    "safe_reasons": gate.safeReasonOutMsg,
                    "burn_inhibit": whole_modules["propulsion_controller"].inhibitOutMsg,
                })
                if "transfer_guidance" in whole_modules:
                    messages["transfer_phase"] = whole_modules["transfer_guidance"].status
                messages.update({
                    "propulsion_fuel": whole_modules["propulsion_fuel_tank"].fuelTankOutMsg,
                    "propulsion_burn_status": whole_modules["propulsion_controller"].burnStatusOutMsg,
                    "propulsion_permission": whole_modules["propulsion_controller"].permissionStatusOutMsg,
                    "propulsion_authorization": whole_modules["propulsion_controller"].thrusterAuthorizationOutMsg,
                    **({"propulsion_feed_status": whole_modules["propulsion_controller"].feedStatusOutMsg}
                       if "propulsion_feed" in whole_modules else {}),
                    "propulsion_burn_command": whole_modules["propulsion_controller"].commandOutMsg,
                    "propulsion_manual_request_status": whole_modules["propulsion_controller"].manualRequestStatusOutMsg,
                })
                for thruster_index, power_node in enumerate(whole_modules["propulsion_power_nodes"]):
                    messages[f"propulsion_power_{thruster_index}"] = power_node.nodePowerOutMsg
                    messages[f"propulsion_active_status_{thruster_index}"] = (
                        whole_modules["propulsion_status_adapters"][thruster_index].activeStatusOutMsg
                    )
                for thruster_index, thruster_msg in enumerate(whole_modules["propulsion_thrusters"].thrusterOutMsgs):
                    messages[f"propulsion_thruster_{thruster_index}"] = thruster_msg
        if ephemeris is not None:
            messages['sun_ephemeris'] = sun_msg
            if self._orbital_environment.full_gravity:
                messages["earth_orientation"] = earth_msg
            if self._orbital_environment.igrf14_asset is not None:
                messages["igrf14_earth_frame"] = earth_msg
        power_recorder_priorities = {
            name: -3 if whole_modules.get("branch_limiters") else -2 for name in messages
            if name in ("battery", "battery_power_flow")
            or name.startswith(("thermal_heater_", "thermal_flow_", "branch_limit_", "branch_actual_"))
        }
        # Snapshot input messages before the burn controller (102), not the
        # new battery and gate outputs produced later in the same tick.
        for source in ("burn_battery", "burn_safe", "burn_reasons"):
            if source in messages:
                power_recorder_priorities[source] = 103
        if css_count == 2:
            messages["sun_sensor_2"] = second_css.cssDataOutMsg
        if mag_count == 2:
            messages["mag_2"] = mag_outputs[1]
        if imu_count == 2:
            messages["imu_2_raw"] = imu_instances[1][0].sensorOutMsg
        for kind, stages in (("imu", imu_timing), ("mag", mag_timing), ("css", css_timing)):
            messages.update({f"{kind}_timing_{n}": timing for n, timing in enumerate(stages, 1) if timing is not None})
        if tracker_count == 2:
            messages["star_2_raw"] = trackers[1].sensorOutMsg
        messages.update({f"star_exposure_{n}": exposure for n, exposure in enumerate(star_exposures, 1) if exposure is not None})
        if cmg_installed:
            messages["cmg_motion"] = cmg.motion
            messages["cmg_drive_limit"] = cmg.limit_status
            messages["cmg_commanded_limit"] = cmg.commanded_limits
            messages.update({f"cmg_home_{i}": status for i, status in enumerate(cmg.home_status)})
            messages["cmg_torque"] = cmg.torque
            messages["primary_actuator_mode"] = actuator_router.mode
            messages["actuator_switch_reason"] = actuator_router.reason
            messages["actuator_automatic"] = actuator_router.automatic_status
        if bars_installed:
            messages["bar_torque"] = bars.effector.mtbOutMsg
            messages["bar_command"] = bar_drive.command
            messages["bar_drive_limit"] = bar_drive.limit_status
            messages["bar_commanded_limit"] = bar_drive.commanded_limits
        if unloading_installed:
            messages["magnetic_unloading_enabled"] = bar_drive.enabled_status
            messages["magnetic_unloading_active"] = bar_drive.active_status
        if "mission_timeline" in whole_modules:
            timeline_controller = whole_modules["mission_timeline"]
            messages.update({
                "mission_timeline_status": timeline_controller.statusOutMsg,
                "mission_timeline_completed": timeline_controller.completedOutMsg,
                "mission_timeline_remaining": timeline_controller.remainingOutMsg,
                "mission_timeline_total": timeline_controller.totalOutMsg,
            })
        for name, message in messages.items():
            recorder = message.recorder(macros.sec2nano(cfg.sample_s))
            sim.AddModelToTask(task_name, recorder, None, power_recorder_priorities.get(name, 1))
            recorder_map[name] = recorder
            record_sources.append(name)
        if drag_effector is not None:
            # Dynamics runs at priority 100; MSIS publishes the next density
            # at 97. Record the published input before either executes.
            density_input = atmosphere_model.envOutMsgs[0].recorder(macros.sec2nano(cfg.sample_s))
            sim.AddModelToTask(task_name, density_input, None, 101)
            recorder_map["drag_density_input"] = density_input
            record_sources.append("drag_density_input")
            drag_log = drag_effector.logger(
                ["forceExternal_B", "v_B", "v_hat_B"],
                macros.sec2nano(cfg.sample_s),
            )
            sim.AddModelToTask(task_name, drag_log, None, 1)
            recorder_map["drag_force"] = drag_log
            record_sources.append("drag_force")
        if srp_effector is not None:
            # Capture the actual state message before Eclipse (105) reads it.
            # The ordinary spacecraft recorder samples after dynamics (100).
            source_recorder = sc.scStateOutMsg.recorder(macros.sec2nano(cfg.sample_s))
            sim.AddModelToTask(task_name, source_recorder, None, 106)
            recorder_map["eclipse_spacecraft_input"] = source_recorder
            record_sources.append("eclipse_spacecraft_input")
            # RadiationPressure writes inherited forceExternal_N (inertial
            # Newtons), NOT the DragDynamicEffector body-frame force field.
            srp_log = srp_effector.logger(["forceExternal_N"], macros.sec2nano(cfg.sample_s))
            sim.AddModelToTask(task_name, srp_log, None, 1)
            recorder_map["srp_force"] = srp_log
            record_sources.append("srp_force")
        if not cfg.adcs_only and "pdu" in whole_modules:
            # Preserve fast PDU transition evidence even when output telemetry
            # is sampled more slowly than the native simulation task. Reduced
            # ADCS/event fixtures may not instantiate an EPS PDU.
            pdu_heater_status_fast = whole_modules["pdu"].heaterStatusOutMsg.recorder(
                macros.sec2nano(cfg.step_s)
            )
            sim.AddModelToTask(task_name, pdu_heater_status_fast, None, 1)
            recorder_map["pdu_heater_status_fast"] = pdu_heater_status_fast
            record_sources.append("pdu_heater_status_fast")
        for index, power_node in enumerate(whole_modules.get("propulsion_power_nodes", ())):
            for name, message in (
                (f"propulsion_health_power_{index}", power_node.nodePowerOutMsg),
                (f"propulsion_health_state_{index}", whole_modules["propulsion_thrusters"].thrusterOutMsgs[index]),
            ):
                recorder = message.recorder(macros.sec2nano(cfg.step_s))
                sim.AddModelToTask(task_name, recorder, None, 1)
                recorder_map[name] = recorder
                record_sources.append(name)

        from sat_sim.basilisk_recorder_groups import attach_grouped_message_recorders, group_manifest
        recorder_groups = attach_grouped_message_recorders(
            sim=sim, task_name=task_name, message_handles=messages, streams=cfg.telemetry_streams,
            recorder_priorities=power_recorder_priorities,
        )

        vizard_recording_file = None
        if cfg.vizard_save_file is not None:
            from .vizard_native_export import connect_native_vizard_recording
            viz_module, vizard_recording_file = connect_native_vizard_recording(
                sim, task_name, sc, rw_effector=rw, output_file=cfg.vizard_save_file,
            )
            # vizSupport adds the real upstream vizInterface module to this
            # Basilisk task; Vizard is a post-processing output, not a solver.
            instantiated.append({"tag": "native_vizard_vizInterface", "source": "basilisk_official_native"})
            connected("spacecraft.scStateOutMsg", "native_vizard_vizInterface")
            connected("reaction_wheels", "native_vizard_vizInterface")

        nominal_control = {
            "K": float(controller.K),
            "P": float(controller.P),
            "Ki": float(controller.Ki),
        }
        nominal_min_soc = float(whole_modules["gate"].min_soc) if not cfg.adcs_only else 0.0
        # Read operational defaults without mutating the caller-owned initial
        # runtime configuration. Explicit telecommands update the live values.
        def apply_adcs_control_strategy() -> None:
            strategy = str(cfg.values.get("adcs_control_mode", "inertial_pointing"))
            loop_enabled = bool(cfg.values.get("adcs_control_loop_enabled", True))
            active = loop_enabled and strategy == "inertial_pointing"
            controller.K = nominal_control["K"] if active else 0.0
            controller.P = nominal_control["P"] if active else 0.0
            controller.Ki = nominal_control["Ki"] if active else -1.0

        apply_adcs_control_strategy()
        instrument_rate_source = whole_modules.get("payload_observation_timing")
        instrument_rate_attribute = "rate_bps"
        if instrument_rate_source is None:
            instrument_rate_source = whole_modules.get("instrument")
            instrument_rate_attribute = "nodeBaudRate"
        nominal_instrument_rate = float(getattr(instrument_rate_source, instrument_rate_attribute, 0.0))
        interactive_one_shot = {"reset_instrument_rate": False}
        interactive_events: list[BSKEventSpec] = []

        def apply_interactive_command(command: Any, current_time_s: float, segment_duration_s: float) -> None:
            nonlocal downlink_request, nominal_instrument_rate
            operation = str(command.operation)
            parameters = dict(command.parameters)
            maneuver = whole_modules.get("transfer_guidance")
            if maneuver and maneuver.controlling:
                if operation in ("adcs.target.set","adcs.strategy.set"):
                    raise CommandExecutionRejected("变轨正在控制姿态，请先取消变轨")
                if operation == "propulsion.burn.set":
                    if parameters["action"] == "start":
                        raise CommandExecutionRejected("变轨执行中，不能同时手动点火")
                    maneuver.command({"action":"cancel"},current_time_s,None)
                    return
            if operation == "propulsion.transfer.set":
                if not maneuver:
                    raise CommandExecutionRejected("需要启用整星推进分系统")
                def build_plan(request):
                    from sat_sim.orbit.whole_transfer import live_plan
                    from sat_sim.orbit.transfer_engine import Engine
                    drive=maneuver.controller
                    if not maneuver.state.isWritten():
                        raise ValueError("请等待首帧轨道遥测")
                    if drive.burn_in_progress(current_time_s) or drive.schedule or (
                        not drive._issued and not drive._manual_override and any(drive.on_time_s)
                    ):
                        raise ValueError("存在推进计划或脉冲，请先停止推进")
                    if (thruster_count!=2 or not np.allclose(geometry.directions_b,[[1,0,0]]*2)
                            or not np.allclose(np.sum(geometry.lever_arms_b_m,axis=0)[1:],0)
                            or len(set(geometry.thrust_n))!=1 or len(set(geometry.isp_s))!=1
                            or any(any(t) for t in geometry.valve_transients)):
                        raise ValueError("需要两台对称、等推力、沿本体正 X 轴的无延迟推力器")
                    engine=Engine(spacecraft_mass_kg=float(sc.hub.mHub),
                        propulsion_initial_propellant_kg=float(whole_modules["propulsion_fuel_tank"].fuelTankOutMsg.read().fuelMass),
                        propulsion_tank_capacity_kg=tank_capacity_kg,tank_unusable_residual_kg=reserve,
                        propulsion_thrust_n=geometry.thrust_n[0],propulsion_isp_s=geometry.isp_s[0],
                        propulsion_min_pulse_s=drive.min_pulse_s)
                    return live_plan(request,current_time_s,cfg,maneuver.state(),engine,earth.mu)
                try:
                    maneuver.command(parameters,current_time_s,build_plan)
                except (ValueError,RuntimeError) as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.target.set":
                reference.sigma_R0N = [float(value) for value in parameters["sigma_rn"]]
            elif operation == "adcs.wheel.operating_limit.set":
                index = parameters["unit"] - 1
                if not 0 <= index < rw_fault.wheel_count:
                    raise CommandExecutionRejected("当前会话未装载此编号的反作用轮")
                try:
                    rw_fault.set_operating_limit(index, parameters["mode"], parameters["limit"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.sensor.calibration.set":
                channel = parameters["channel"]
                stages, field = {
                    "imu_gyro": (imu_timing, "AngVelPlatform"),
                    "imu_accel": (imu_timing, "AccelPlatform"),
                    "mag": (mag_timing, "tam_S"),
                    "css": (css_timing, "OutputData"),
                    "star": (star_exposures, None),
                }[channel]
                unit = parameters["unit"] - 1
                if not 0 <= unit < len(stages) or stages[unit] is None:
                    raise CommandExecutionRejected("当前会话未装载此编号的标定通道")
                correction = parameters["correction"] if parameters["action"] == "apply" else [0.0, 0.0, 0.0]
                if channel == "css" and any(correction[1:]):
                    raise CommandExecutionRejected("粗太阳敏感器只接受单路光强修正")
                scale = 1e-6 if channel == "mag" else 1.0
                try:
                    if channel == "star":
                        stages[unit].set_alignment(correction)
                    else:
                        stages[unit].set_calibration(field, [float(value) * scale for value in correction])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.sensor.timing.set":
                stages = {"imu": imu_timing, "star": star_exposures,
                          "mag": mag_timing, "css": css_timing}[parameters["sensor"]]
                unit = parameters["unit"] - 1
                if not 0 <= unit < len(stages) or stages[unit] is None:
                    raise CommandExecutionRejected("当前会话未装载此编号的测量输出模型")
                stage = stages[unit]
                try:
                    if parameters["action"] == "reset":
                        stage.reset_readout(round(current_time_s * 1e9))
                    else:
                        period = parameters["period_s"]
                        try:
                            validate_native_sampling(cfg.step_s, period)
                        except ValueError as exc:
                            raise ValueError("输出周期须为积分步长的正整数倍") from exc
                        stage.set_output_period(period, round(current_time_s * 1e9))
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.sensor.route.set":
                route = {"imu": imu_fault.route, "star": star_fault.route,
                         "mag": fusion.mag_route, "css": fusion.css_route}[parameters["sensor"]]
                try:
                    route.request(parameters["unit"], parameters["action"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.magnetic_unloading.set":
                if not unloading_installed:
                    raise CommandExecutionRejected("当前会话未装载磁卸载磁力矩器")
                try:
                    bar_drive.request_unloading(parameters["enabled"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.magnetic_bar.drive.set":
                if not bars_installed:
                    raise CommandExecutionRejected("当前会话未装载磁力矩器")
                mode = parameters["mode"]
                limit = None if mode == "restore" else 0.0 if mode == "disable" else parameters["limit"]
                try:
                    bar_drive.set_drive_limit(parameters["unit"] - 1, limit)
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.cmg.home.set":
                if not cmg_installed:
                    raise CommandExecutionRejected("当前会话未装载 CMG")
                try:
                    cmg.request_home(parameters["unit"] - 1, parameters["action"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation in {"adcs.wheel.drive.set", "adcs.cmg.drive.set"}:
                drive = (cmg if cmg_installed else None) if operation == "adcs.cmg.drive.set" else rw_fault
                count = 4 if operation == "adcs.cmg.drive.set" else rw_fault.wheel_count
                index = parameters["unit"] - 1
                if drive is None or not 0 <= index < count:
                    raise CommandExecutionRejected("当前会话未装载此编号的执行机构")
                mode = parameters["mode"]
                limit = None if mode == "restore" else 0.0 if mode == "disable" else parameters["limit"]
                try:
                    drive.set_drive_limit(index, limit)
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "adcs.actuator.set":
                if actuator_router is None:
                    raise ValueError("需同时装机反作用轮和 CMG，才能切换主用执行机构")
                primary = parameters["actuator"]
                if primary == "auto" and auto_thresholds is None:
                    raise ValueError("请先在任务配置中启用自动切换")
                if primary not in ("wheels", "cmg_pyramid", "auto"):
                    raise ValueError("主用执行机构仅可切换至装机的反作用轮或 CMG")
                actuator_router.pending_selection = primary
            elif operation == "adcs.control.set":
                cfg.values["adcs_control_loop_enabled"] = bool(parameters["enabled"])
                apply_adcs_control_strategy()
            elif operation == "adcs.strategy.set":
                strategy = str(parameters["strategy"])
                if strategy not in {"inertial_pointing", "coast"}:
                    raise ValueError("姿控策略仅支持 inertial_pointing 或 coast")
                cfg.values["adcs_control_mode"] = strategy
                apply_adcs_control_strategy()
            elif operation in {"mission.timeline.load", "mission.timeline.control.set"}:
                timeline_controller = whole_modules.get("mission_timeline")
                if timeline_controller is None:
                    raise CommandExecutionRejected("当前会话未装载任务时间线控制器")
                if operation == "mission.timeline.control.set":
                    timeline_controller.control(str(parameters["action"]), current_time_s)
                else:
                    horizon_s = (
                        math.inf if cfg.interactive_unbounded
                        else max(cfg.duration_s - current_time_s, cfg.step_s)
                    )
                    from sat_sim.nominal_schedule import schedule_rows
                    try:
                        rows = schedule_rows(
                            {"mission_schedule": parameters["schedule"]},
                            "mission_schedule", horizon_s, cfg.step_s,
                        )
                    except ValueError as exc:
                        raise CommandExecutionRejected(str(exc)) from exc
                    timeline_controller.load(rows, current_time_s)
            elif operation == "session.mode.set":
                if cfg.adcs_only:
                    raise ValueError("session.mode.set requires whole-spacecraft runtime")
                apply_mission_mode(str(parameters["mode"]), {})
            elif operation == "payload.sensor.sequence.set":
                timing = whole_modules.get("payload_observation_timing")
                if timing is None:
                    raise CommandExecutionRejected("当前会话未装载按帧采集的载荷传感器")
                action = parameters["action"]
                if action == "start" and whole_modules["gate"].mission_mode_code == 3:
                    raise CommandExecutionRejected("安全模式下无法启动载荷采集序列")
                try:
                    timing.set_sequence(action, parameters.get("frames"), current_time_s)
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation in {"payload.instrument.mode.set", "payload.sensor.exposure.set"}:
                timing = whole_modules.get("payload_observation_timing")
                if timing is None:
                    raise CommandExecutionRejected("当前会话未配置载荷仪器时序或传感器采集模型")
                try:
                    if operation == "payload.instrument.mode.set":
                        timing.set_control_mode(parameters["mode"])
                        if parameters["mode"] != "inherit":
                            timing.cancel_sequence(current_time_s)
                    else:
                        timing.set_exposure(parameters["frame_rate_hz"], parameters["integration_time_s"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "payload.observation.set":
                if cfg.adcs_only:
                    raise ValueError("载荷观测指令需要整星实时会话")
                timing = whole_modules.get("payload_observation_timing")
                if timing is not None and not parameters["enabled"]:
                    timing.cancel_sequence(current_time_s)
                permitted_mode = whole_modules["gate"].mission_mode_code != 3
                whole_modules["pdu_requests"]["payload"].requested = permitted_mode and bool(parameters["enabled"])
            elif operation == "payload.data_rate.set":
                if instrument_rate_source is None:
                    raise ValueError("载荷数据率指令需要整星实时会话")
                nominal_instrument_rate = float(parameters["rate_bps"])
                setattr(instrument_rate_source, instrument_rate_attribute, nominal_instrument_rate)
            elif operation == "eps.load.set":
                if cfg.adcs_only:
                    raise ValueError("EPS command requires whole-spacecraft runtime")
                load_name = {"downlink": "comm"}.get(str(parameters["load_id"]), str(parameters["load_id"]))
                if load_name == "payload" and not parameters["enabled"]:
                    if (timing := whole_modules.get("payload_observation_timing")) is not None:
                        timing.cancel_sequence(current_time_s)
                safe = whole_modules["gate"].mission_mode_code == 3
                whole_modules["pdu_requests"][load_name].requested = (
                    load_name in ("adcs", "heater") if safe else bool(parameters["enabled"])
                )
            elif operation == "eps.power_sink.set":
                drive = whole_modules.get("installed_load_drive")
                if drive is None:
                    raise CommandExecutionRejected("当前会话未安装独立功率负载")
                drive.requested = parameters["enabled"]
            elif operation == "eps.pdu.shedding.set":
                from components.pdu.recovery import BRANCHES

                pdu_model = whole_modules.get("pdu")
                if pdu_model is None:
                    raise CommandExecutionRejected("配电卸载指令需要整星配电模型")
                order = None
                if parameters["action"] == "set":
                    values_order = parameters.get("order")
                    if not isinstance(values_order, list) or sorted(values_order) != [1, 2, 3, 4]:
                        raise CommandExecutionRejected("请选择四条不同支路的卸载顺序")
                    order = tuple(BRANCHES[index - 1] for index in values_order)
                pdu_model.set_shedding_order(order)
            elif operation == "eps.pdu.recovery.set":
                from components.pdu.recovery import BRANCHES, recovery_policy

                pdu = whole_modules.get("pdu")
                if pdu is None:
                    raise CommandExecutionRejected("当前会话未安装配电单元")
                policy = pdu.config.recovery_policy
                if parameters["action"] == "set":
                    order = parameters["order"]
                    if len(order) != len(BRANCHES) or set(order) != set(range(1, len(BRANCHES) + 1)):
                        raise CommandExecutionRejected("恢复顺序须为四条支路的完整排列")
                    try:
                        policy = recovery_policy({
                            "pdu_restore_order": [BRANCHES[i - 1] for i in order],
                            "pdu_restore_delay_s": parameters["delay_s"],
                        })
                    except ValueError as exc:
                        raise CommandExecutionRejected(str(exc)) from exc
                pdu.set_recovery_policy(policy)
            elif operation == "eps.battery.power_limit.set":
                battery = whole_modules.get("battery")
                if battery is None or not isinstance(battery, ComponentBatteryStorage):
                    raise CommandExecutionRejected("当前会话使用基础蓄电池模型。请先在蓄电池单机页配置充电或放电功率上限")
                try:
                    battery.set_power_limit(parameters["direction"],
                                            parameters["limit_w"] if parameters["action"] == "set" else None)
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "eps.solar_array.tracking.set":
                tracker = whole_modules.get("solar_tracker")
                if tracker is None:
                    raise CommandExecutionRejected("当前会话未启用太阳电池阵跟踪模型")
                tracker.set_tracking(parameters["tracking"])
            elif operation == "eps.protection.set":
                if cfg.adcs_only:
                    raise ValueError("EPS command requires whole-spacecraft runtime")
                whole_modules["gate"].min_soc = nominal_min_soc if bool(parameters["enabled"]) else 0.0
            elif operation == "eps.branch.limit.set":
                if cfg.adcs_only:
                    raise CommandExecutionRejected("支路功率限值指令需要整星实时会话")
                branch = str(parameters["branch"])
                limit_w = float(parameters["limit_w"])
                if branch not in {"bus", "adcs", "payload", "comm", "heater"}:
                    raise CommandExecutionRejected("未知的配电支路")
                if not math.isfinite(limit_w) or not 0.0 <= limit_w <= 500.0:
                    raise CommandExecutionRejected("支路功率限值须在 0～500 W 范围内")
                limiter = whole_modules.get("branch_limiters", {}).get(branch)
                if limiter is None:
                    raise CommandExecutionRejected(f"{branch} 支路未配置可遥控的功率限制器")
                limiter.limit = limit_w
                cfg.values.setdefault("pdu_branch_power_limits_w", {})[branch] = limit_w
            elif operation == "thermal.radiator.control.set":
                thermal_graph = whole_modules.get("thermal_graph")
                radiator = thermal_graph.radiators.get(parameters["radiator"]) if thermal_graph is not None else None
                if radiator is None:
                    raise CommandExecutionRejected("当前整星模型未装载所选散热器")
                try:
                    radiator.set_control_mode(parameters["mode"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation in {"thermal.heater.control.set", "thermal.heater.parameters.set", "thermal.heater.sensor.set"}:
                thermal_graph = whole_modules.get("thermal_graph")
                circuit = parameters.get("circuit", "battery")
                heater = thermal_graph.heaters.get(circuit) if thermal_graph is not None else None
                if heater is None:
                    raise CommandExecutionRejected("当前整星模型未装载所选加热回路")
                if operation == "thermal.heater.control.set":
                    try:
                        heater.set_control_mode(parameters["mode"])
                    except ValueError as exc:
                        raise CommandExecutionRejected(str(exc)) from exc
                    if circuit == "battery":
                        cfg.values["battery_heater_control_mode"] = heater.control_mode
                elif operation == "thermal.heater.sensor.set":
                    sensor = parameters["sensor"]
                    node = thermal_graph.nodes.get(sensor)
                    if node is None:
                        raise CommandExecutionRejected("当前整星模型未装载所选测点")
                    heater.set_node(node)
                else:
                    setpoint_k = float(parameters["setpoint_k"])
                    hysteresis_k = float(parameters["hysteresis_k"])
                    power_w = float(parameters["power_w"])
                    if (not 240.0 <= setpoint_k <= 310.0
                            or not 0.0 <= hysteresis_k <= 20.0
                            or not 0.0 <= power_w <= 100.0):
                        raise CommandExecutionRejected("热控加热器参数超出允许范围")
                    heater.params = replace(heater.params, setpoint_k=setpoint_k,
                                            hysteresis_k=hysteresis_k, power_w=power_w)
                    if circuit == "battery":
                        cfg.values.update(battery_heater_setpoint_k=setpoint_k,
                                          battery_heater_hysteresis_k=hysteresis_k,
                                          heater_deadband_k=hysteresis_k / 2.0,
                                          battery_heater_power_w=power_w)
            elif operation == "propulsion.tank.feed.set":
                feed = whole_modules.get("propulsion_feed")
                if feed is None:
                    raise CommandExecutionRejected("当前会话未装载可隔离的贮箱供给")
                controller = whole_modules["propulsion_controller"]
                open_feed = parameters["open"]
                if not open_feed and feed.feed_open:
                    valve = whole_modules.get("propulsion_thruster_valve")
                    valve_pending = valve is not None and any(
                        window.requested_until > current_time_s + 1e-10 or window.closes_at > current_time_s + 1e-10
                        for window in valve.windows
                    )
                    if controller.burn_in_progress(current_time_s) or feed.pulse_in_progress(current_time_s) or valve_pending:
                        raise CommandExecutionRejected("推进脉冲仍在执行或等待阀门动作，结束后可隔离贮箱")
                feed.feed_open = controller.feed_open = open_feed
            elif operation == "propulsion.thruster.authorization.set":
                propulsion_controller = whole_modules.get("propulsion_controller")
                if propulsion_controller is None:
                    raise CommandExecutionRejected("当前整星模型未装载推进分系统")
                try:
                    propulsion_controller.set_thruster_authorized(parameters["thruster_index"], parameters["enabled"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "propulsion.burn.set":
                if cfg.adcs_only:
                    raise CommandExecutionRejected("推进点火遥控需要整星实时会话")
                propulsion_controller = whole_modules.get("propulsion_controller")
                if propulsion_controller is None:
                    raise CommandExecutionRejected("当前整星模型未装载推进分系统")
                action = str(parameters["action"])
                if action == "stop":
                    propulsion_controller.cancel_burn()
                elif action == "start":
                    if not propulsion_controller.feed_open:
                        raise CommandExecutionRejected("贮箱供给已隔离")
                    index = parameters["thruster_index"]
                    if not 0 <= index < len(propulsion_controller.thruster_authorized):
                        raise CommandExecutionRejected("当前会话未装载此编号的推力器")
                    if not propulsion_controller.thruster_authorized[index]:
                        raise CommandExecutionRejected(f"{index + 1} 号推力器禁止点火，请先恢复授权")
                    duration_s = parameters["duration_s"]
                    if duration_s < propulsion_controller.min_pulse_s:
                        raise CommandExecutionRejected(f"点火时长不得小于最短脉宽 {propulsion_controller.min_pulse_s:g} s")
                    if propulsion_controller.schedule:
                        raise CommandExecutionRejected("已配置逐台点火计划，请先停止推进并清除剩余计划")
                    if propulsion_controller.burn_in_progress(current_time_s):
                        raise CommandExecutionRejected("推进脉冲正在执行、等待点火或正在停止，请稍后重试")
                    previous_status = propulsion_controller.manual_request_status
                    accepted = propulsion_controller.request_manual_burn(
                        thruster_index=index,
                        duration_s=duration_s,
                        execute_at_s=current_time_s + cfg.step_s,
                        current_time_s=current_time_s,
                    )
                    if not accepted:
                        propulsion_controller.manual_request_status = previous_status
                        raise CommandExecutionRejected("当前推进点火请求无法执行")
                else:
                    raise CommandExecutionRejected("推进点火操作仅支持 start 或 stop")
            elif operation == "comm_data.generate":
                if cfg.adcs_only:
                    raise ValueError("Comm/Data command requires whole-spacecraft runtime")
                setattr(instrument_rate_source, instrument_rate_attribute,
                        float(parameters["bits"]) / max(segment_duration_s, cfg.step_s))
                interactive_one_shot["reset_instrument_rate"] = True
            elif operation == "comm_data.storage.read_range.set":
                from subsystems.comm_data.installed_storage import InstalledStoragePartitions

                storage = whole_modules.get("storage")
                if not isinstance(storage, InstalledStoragePartitions):
                    raise CommandExecutionRejected("当前会话未配置支持下传范围的存储分区")
                bits = parameters.get("bits") if parameters["action"] == "limit" else None
                if parameters["action"] == "limit" and bits is None:
                    raise CommandExecutionRejected("请填写下传范围的比特数")
                try:
                    storage.set_read_range(parameters["partition"], bits)
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "comm_data.storage.permission.set":
                from subsystems.comm_data.installed_storage import InstalledStoragePartitions

                storage = whole_modules.get("storage")
                if not isinstance(storage, InstalledStoragePartitions):
                    raise CommandExecutionRejected("当前会话未配置可遥控的存储分区")
                try:
                    storage.set_partition_permissions(
                        parameters["partition"], read_enabled=parameters["read_enabled"],
                        write_enabled=parameters["write_enabled"],
                    )
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation in {"comm_data.queue.set", "comm_data.queue.routing.set"}:
                from subsystems.comm_data.installed_queues import InstalledStorageQueues

                storage = whole_modules.get("storage")
                if not isinstance(storage, InstalledStorageQueues):
                    raise CommandExecutionRejected("当前会话未配置下传队列")
                try:
                    if operation == "comm_data.queue.routing.set":
                        storage.request_routing(
                            priorities=parameters.get("priorities"), weights=parameters.get("weights"),
                            restore=parameters["action"] == "restore",
                        )
                    else:
                        storage.request_queue(parameters["queue"], scheduler=parameters.get("scheduler", "strict_priority"))
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "comm_data.link_budget.threshold.set":
                from components.link_budget.margin import link_margin_settings

                rf_gate = whole_modules.get("rf_gate")
                if rf_gate is None:
                    raise CommandExecutionRejected("当前会话未装载星地下行链路")
                threshold = None
                if parameters["action"] == "set":
                    required = parameters.get("required_ebn0_db")
                    minimum = parameters.get("minimum_margin_db")
                    if required is None or minimum is None:
                        raise CommandExecutionRejected("请同时填写所需 Eb/N₀ 和最低链路余量")
                    try:
                        threshold = link_margin_settings({
                            "required_ebn0_db": required, "required_margin_db": minimum,
                        })
                    except ValueError as exc:
                        raise CommandExecutionRejected(str(exc)) from exc
                rf_gate.set_link_margin(threshold)
            elif operation == "comm_data.antenna.pointing.set":
                antenna_mount = whole_modules.get("antenna_mount")
                if antenna_mount is None:
                    raise CommandExecutionRejected("当前会话未配置可转向天线")
                antenna_mount.tracking = parameters["tracking"]
            elif operation == "comm_data.transmitter.power.set":
                chains = whole_modules.get("rf_access_chains")
                if not chains:
                    raise CommandExecutionRejected("当前会话未装载星地射频链路")
                installed_power_w = whole_modules["comm_antenna_tx_power_w"]
                power_w = installed_power_w
                if parameters["action"] == "set":
                    power_w = parameters.get("power_w")
                    if power_w is None or not 0.001 <= power_w <= installed_power_w:
                        raise CommandExecutionRejected(f"发射功率须至少为 0.001 W，且不超过装机值 {installed_power_w:g} W")
                for chain in chains:
                    chain.spacecraft_antenna.setAntennaP_Tx(power_w)
                whole_modules["rf_gate"].remote_rf_power_ratio = power_w / installed_power_w
                if (radio := whole_modules.get("installed_radio")) is not None:
                    radio.remote_rf_power_ratio = power_w / installed_power_w
            elif operation == "comm_data.transmitter.frequency.set":
                chains = whole_modules.get("rf_access_chains")
                if not chains:
                    raise CommandExecutionRejected("当前会话未装载星地射频链路")
                frequency_hz = downlink_frequency_hz
                if parameters["action"] == "set":
                    frequency_hz = float(parameters["frequency_hz"])
                    if not 30e6 <= frequency_hz <= 60e9:
                        raise CommandExecutionRejected("下行载波频率须在 0.03 至 60 GHz 之间")
                for chain, follows in zip(chains, whole_modules["rf_receivers_follow_carrier"], strict=True):
                    chain.spacecraft_antenna.setAntennaFrequency(frequency_hz)
                    if follows:
                        chain.ground_antenna.setAntennaFrequency(frequency_hz)
                if (radio := whole_modules.get("installed_radio")) is not None:
                    radio.link = replace(radio.link, freq_hz=frequency_hz)
            elif operation == "comm_data.transmitter.mode.set":
                rf_gate = whole_modules.get("rf_gate")
                if rf_gate is None or rf_gate.startup is None:
                    raise CommandExecutionRejected("当前会话未装载可遥控发射机")
                try:
                    rf_gate.set_transmitter_mode(parameters["mode"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "comm_data.modcod.set":
                gate = whole_modules.get("rf_gate")
                if gate is None or gate.modcod is None:
                    raise CommandExecutionRejected("当前会话未启用调制编码模型")
                try:
                    gate.modcod.request_profile(parameters["profile"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "comm_data.station.reception.set":
                selector = whole_modules.get("ground_station_selector")
                if selector is None:
                    raise CommandExecutionRejected("当前会话未配置地面站接收控制")
                try:
                    selector.set_reception(
                        parameters["station"], parameters["mode"], now_s=current_time_s,
                        start_s=parameters.get("start_s"), end_s=parameters.get("end_s"),
                    )
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "comm_data.station.set":
                selector = whole_modules.get("ground_station_selector")
                if selector is None:
                    raise CommandExecutionRejected("当前会话未配置多站选择")
                try:
                    selector.request_station(parameters["station"])
                except ValueError as exc:
                    raise CommandExecutionRejected(str(exc)) from exc
            elif operation == "comm_data.downlink.set":
                if cfg.adcs_only:
                    raise ValueError("Comm/Data command requires whole-spacecraft runtime")
                whole_modules["pdu_requests"]["comm"].requested = bool(parameters["enabled"]) and whole_modules["gate"].mission_mode_code != 3
                downlink_request = float(parameters["rate_bps"])
                read_limit = getattr(whole_modules["storage"], "partition_read_limit_bps", None)
                if read_limit is not None:
                    downlink_request = min(downlink_request, read_limit)
                if "installed_radio" in whole_modules:
                    whole_modules["installed_radio"].request_bps = downlink_request
                whole_modules["native_downlink"].setBitRateRequest(downlink_request)
            elif operation in {"session.event.inject", "session.fault.inject", "adcs.temporary.fault.inject"}:
                if operation == "session.event.inject":
                    from sat_sim.interactive.event_commands import compile_event

                    try:
                        start = round(current_time_s + segment_duration_s, 9)
                        raw = compile_event(cfg.capability_id, command, start, cfg.step_s,
                                            None if cfg.interactive_unbounded else cfg.duration_s)
                        event, = parse_bsk_events({"events": {parameters["kind"] + "s": [raw]}})
                        validate_drive_event(event, values)
                        validate_thruster_event(event, values)
                        validate_sensor_event(event, values)
                        validate_branch_trip(event)
                    except ValueError as exc:
                        raise CommandExecutionRejected(str(exc)) from exc
                    effect, effect_parameters = event.effect, event.parameters
                else:
                    if cfg.adcs_only != (operation == "adcs.temporary.fault.inject"):
                        raise CommandExecutionRejected("故障指令与本次会话的仿真层级不匹配")
                    effect = parameters["effect"]
                    expected = {
                        "adcs_rw_jamming": {"wheel_index", "brake_torque_nm"},
                        "adcs_rw_motor_failure": {"wheel_index"},
                        "adcs_star_tracker_dropout": set(),
                        "gyro_bias_step": {"bias_step_deg_s"},
                        "eps_battery_capacity_loss": {"remaining_capacity_ratio"},
                        "payload_instrument_off": set(),
                        "comm_data_downlink_link_loss": set(),
                        "propulsion_thruster_ignition_failure": set(),
                    }
                    if cfg.adcs_only and effect not in {"adcs_rw_jamming", "adcs_rw_motor_failure",
                                                        "adcs_star_tracker_dropout", "gyro_bias_step"}:
                        raise CommandExecutionRejected("姿控分系统不支持此故障类型")
                    effect_parameters = {key: value for key, value in parameters.items() if key not in {"effect", "duration_s"}}
                    if effect not in expected or set(effect_parameters) != expected[effect]:
                        raise CommandExecutionRejected("故障类型与参数不匹配")
                    duration = parameters["duration_s"]
                    start = round(current_time_s + segment_duration_s, 9)
                    end = round(start + duration, 9)
                    if not math.isfinite(duration) or duration + 1e-9 < cfg.step_s:
                        raise CommandExecutionRejected("持续时间不得小于积分步长")
                    if not cfg.interactive_unbounded and end > cfg.duration_s + 1e-9:
                        raise CommandExecutionRejected("故障结束时刻超过限时会话时长")
                    if effect == "gyro_bias_step" and not all(math.isfinite(x) for x in effect_parameters["bias_step_deg_s"]):
                        raise CommandExecutionRejected("陀螺偏置必须是有限数值")
                    event = BSKEventSpec(f"interactive:{command.command_id}", "fault", effect,
                                         str(command.target), start, end, effect_parameters)
                if "wheel_index" in effect_parameters:
                    try:
                        _validate_wheel_target(event, rw_fault.wheel_count)
                    except ValueError as exc:
                        raise CommandExecutionRejected("目标反作用轮未装机") from exc
                    destination = rw_fault
                elif effect in CMG_EFFECTS:
                    destination = cmg
                elif effect in BAR_EFFECTS:
                    destination = bar_drive
                elif effect in {"adcs_star_tracker_dropout", "adcs_star_unit_dropout"}:
                    if tracker_count == 0:
                        raise CommandExecutionRejected("当前未装机星敏感器")
                    destination = star_fault
                elif effect in {"gyro_bias_step", "gyro_noise_increase", "adcs_imu_unit_loss"}:
                    destination = imu_fault
                elif effect == "eps_branch_trip":
                    destination = whole_modules["pdu"]
                elif effect in {"eps_battery_capacity_loss", "solar_panel_efficiency_loss",
                                "thermal_radiator_rejection_loss"}:
                    destination = whole_modules["parameter_events"]
                elif effect in THRUSTER_EFFECTS or effect in {"propulsion_thruster_ignition_failure",
                                                             "propulsion_burn_impulse_loss"}:
                    destination = whole_modules.get("thruster_effects" if effect in THRUSTER_EFFECTS
                                                    else "propulsion_controller")
                    if destination is None:
                        raise CommandExecutionRejected("当前会话未启用推进")
                elif effect in {"payload_instrument_off", "comm_data_downlink_link_loss"}:
                    destination = whole_modules["gate"]
                else:
                    raise CommandExecutionRejected("当前模型没有可执行此事件的设备")
                destination.events = (*destination.events, event)
                event_status.events = (*event_status.events, event)
                interactive_events.append(event)
            elif operation in {"adcs.fault.inject", "eps.fault.inject", "comm_data.fault.inject"}:
                severity = max(0.0, min(float(parameters["severity"]), 1.0))
                fault_id = str(parameters["fault_id"])
                effect_parameters: dict[str, Any]
                if operation == "adcs.fault.inject":
                    effect = {
                        "rw_jam": "adcs_rw_jamming",
                        "rw_friction": "rw_friction_degradation",
                        "sensor_bias": "gyro_bias_step",
                    }[fault_id]
                    effect_parameters = {
                        "wheel_index": 0,
                        "brake_torque_nm": 0.2 * severity,
                        "drag_nms": 0.02 * severity,
                        "bias_step_deg_s": [0.1 * severity, 0.0, 0.0],
                    }
                elif operation == "eps.fault.inject":
                    if cfg.adcs_only:
                        raise ValueError("EPS fault requires whole-spacecraft runtime")
                    effect = {
                        "battery_capacity_loss": "eps_battery_capacity_loss",
                        "solar_array_degradation": "solar_panel_efficiency_loss",
                    }[fault_id]
                    effect_parameters = {"remaining_capacity_ratio": 1.0 - severity, "remaining_efficiency_ratio": 1.0 - severity}
                else:
                    if cfg.adcs_only:
                        raise ValueError("Comm/Data fault requires whole-spacecraft runtime")
                    effect = {"transmitter_loss": "comm_data_downlink_link_loss"}[fault_id]
                    effect_parameters = {"severity": severity}
                event = BSKEventSpec(
                    event_id=f"interactive:{command.command_id}", category="fault", effect=effect,
                    target=str(command.target), start_s=current_time_s, parameters=effect_parameters,
                )
                interactive_events.append(event)
                event_status.events = (*event_status.events, event)
                if effect in rw_fault.EFFECTS:
                    rw_fault.events = (*rw_fault.events, event)
                if effect in imu_fault.EFFECTS:
                    imu_fault.events = (*imu_fault.events, event)
                if not cfg.adcs_only:
                    if effect in whole_modules["parameter_events"].EFFECTS:
                        whole_modules["parameter_events"].events = (*whole_modules["parameter_events"].events, event)
                    if effect in {"comm_data_downlink_link_loss", "payload_instrument_off", "power_safe_mode_threshold"}:
                        whole_modules["gate"].events = (*whole_modules["gate"].events, event)
            else:
                raise ValueError(f"operation has no unified runtime adapter: {operation}")

        sim.InitializeSimulation()
        if cfg.twin_initial_state is not None and cfg.twin_initial_state.bits:
            whole_modules["storage"].setDataBuffer(cfg.twin_initial_state.bits)
        if "battery" in whole_modules:
            # First-tick load decisions need a previous battery state. Leave
            # independent permission and safe-mode reset interlocks intact.
            # The official battery replaces it before the t=0 recorders run.
            battery = whole_modules["battery"]
            initial_status = messaging.PowerStorageStatusMsgPayload()
            initial_status.storageCapacity = battery.storageCapacity
            initial_status.storageLevel = battery.storedCharge_Init
            battery.batPowerOutMsg.write(initial_status, 0, battery.moduleID)
        orbital_environment_evidence = self._orbital_environment.evidence()
        if standalone_j2 and self._orbital_environment.spice is None:
            orbital_environment_evidence["gravity"] = "earth_J2"
        if standalone_j2 or self._orbital_environment.spice is not None:
            harmonics = earth.gravityModel
            orbital_environment_evidence["initialized_earth_gravity"] = {
                "body_mu_m3_s2": earth.mu,
                "body_equatorial_radius_m": earth.radEquator,
                "harmonics_mu_m3_s2": harmonics.muBody,
                "harmonics_equatorial_radius_m": harmonics.radEquator,
                "harmonics_degree": harmonics.maxDeg,
            }
        if self._test_only_fresh_native_graph_probe is not None:
            # Strictly after Basilisk has registered all native StateData,
            # strictly before executing the FIRST simulation time step.
            # The R9-D lab callback inspects imported vectors and explicitly
            # exits the isolated child. Do not use for session resumption.
            self._test_only_fresh_native_graph_probe(
                sim=sim, process=process, task=native_task,
                spacecraft=sc, rw_effector=rw, controller=controller,
                wheel_count=len(rw_axes), whole_modules=whole_modules,
                rw_command_fault_manager=rw_fault, allocator=motor,
            )
        execution_stops: list[float] = []
        segment_count = 0
        previous_stop_s = 0.0
        last_live_rows: list[dict[str, Any]] = []
        # Native recorders are cleared between controlled segments. Preserve
        # all-history mission bounds in constant memory before each clear.
        history_bounds = {"energy": True, "data": True, "thermal": True}
        history_sample_count = 0
        propulsion_health_history: dict[str, Any] | None = None

        def observe_propulsion_power():
            nonlocal propulsion_health_history
            adapters = whole_modules.get("propulsion_status_adapters", ())
            if adapters:
                health = _native_propulsion_power_health(
                    _propulsion_health_rows(recorder_map, len(adapters), True),
                    active_power_per_thruster_w=float(values.get("propulsion_power_w", 20.0)),
                    adapters=adapters,
                )
                propulsion_health_history = _merge_propulsion_power_health(propulsion_health_history, health)

        def observe_mission_bounds(observed_rows):
            nonlocal history_sample_count
            if cfg.adcs_only:
                return
            for row in observed_rows:
                history_sample_count += 1
                history_bounds["energy"] &= 0.0 <= row["eps.battery_energy_j"] <= row["eps.battery_capacity_j"] + 1e-6
                history_bounds["data"] &= 0.0 <= row["data.storage_bits"] <= row["data.storage_capacity_bits"] + 1e-6
                history_bounds["thermal"] &= row.get("thermal.safe", 1) == 1

        gravity_source = self._orbital_environment.gravity_asset
        altitude_radius = float(gravity_source["reference_radius_m"]) if gravity_source else None
        orbit_earth_reference = None if cfg.adcs_only else (
            float(earth.mu), altitude_radius if altitude_radius is not None else float(earth.radEquator),
        )
        if cfg.execution_controller is not None:
            cfg.execution_controller.runtime_prepared()
            emitted_count = 0
            while True:
                stop_time_s = cfg.execution_controller.wait_for_advance()
                if stop_time_s is None:
                    break
                if stop_time_s == "__NATIVE_CHECKPOINT_AUDIT__":
                    # Capture directly from the *current native model graph*
                    # while its worker owns the paused simulation state.
                    # Observed output messages do not include integrator,
                    # controller-memory or subsystem private state: this is a
                    # fail-closed capability audit, not a resume checkpoint.
                    from sat_sim.interactive.native_checkpoint_audit import (
                        capture_observations, capture_scheduler_phase,
                        create_coverage_report,
                    )
                    import threading
                    observations, unavailable = capture_observations(
                        spacecraft=sc, reference=reference, controller=controller,
                        battery=battery if not cfg.adcs_only else None,
                        storage=storage if not cfg.adcs_only else None,
                    )
                    from sat_sim.interactive.native_state_pilot import capture_state_subset
                    from sat_sim.interactive.native_whole_adcs_observation import (
                        capture_live_adcs_owner_observation,
                    )
                    pilot_subset = None
                    native_adcs_owners = None
                    try:
                        pilot_subset = capture_state_subset(sc, expected_rw_count=len(rw_axes))
                    except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
                        unavailable["native_state_subset_pilot"] = f"{type(exc).__name__}: {exc}"
                    if pilot_subset is not None:
                        try:
                            native_adcs_owners = capture_live_adcs_owner_observation(
                                sim=sim, spacecraft=sc, rw_effector=rw,
                                controller=controller, allocator=motor,
                                applied_command_source=rw_fault,
                                native_state_subset=pilot_subset,
                            )
                        except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
                            unavailable["native_adcs_owner_observations"] = (
                                f"{type(exc).__name__}: {exc}"
                            )
                    else:
                        unavailable["native_adcs_owner_observations"] = (
                            "NATIVE_ADCS_STATE_SUBSET_UNAVAILABLE"
                        )
                    from sat_sim.interactive.native_joint_owner_observation import (
                        capture_joint_owner_observation,
                    )
                    phase = capture_scheduler_phase(sim)
                    from sat_sim.interactive.native_whole_clock_fsw_lab import capture_memento
                    clock_fsw = None
                    try:
                        clock_fsw = capture_memento(
                            sim=sim, process=process, task=native_task,
                            spacecraft=sc, controller=controller,
                            expected_rw_count=len(rw_axes),
                        )
                    except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
                        unavailable["native_clock_fsw_lab"] = f"{type(exc).__name__}: {exc}"
                    native_joint = None
                    if not cfg.adcs_only:
                        try:
                            native_joint = capture_joint_owner_observation(
                                scheduler_phase=phase,
                                battery=whole_modules["battery"],
                                panel=whole_modules["panel"],
                                pdu=whole_modules["pdu"],
                                thermal_graph=whole_modules["thermal_graph"],
                                storage=whole_modules["storage"],
                                downlink=whole_modules["native_downlink"],
                            )
                        except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
                            unavailable["native_joint_owner_observations"] = (
                                f"{type(exc).__name__}: {exc}"
                            )
                    report = create_coverage_report(
                        sim_time_s=previous_stop_s,
                        observations=observations, unavailable=unavailable,
                        native_worker_ident=threading.get_ident(),
                        state_subset_pilot=pilot_subset,
                        native_adcs_owner_observations=native_adcs_owners,
                        native_joint_owner_observations=native_joint,
                        native_clock_fsw_lab=clock_fsw,
                        scheduler_phase=phase,
                    )
                    cfg.execution_controller.runtime_audited(report)
                    continue
                # Interactive telemetry has already copied the preceding
                # delta into its bounded bus/workspace.  Keeping every native
                # recorder sample as well makes long sessions progressively
                # slower and duplicates the authoritative archive.  Clear
                # only between controlled segments so the latest segment is
                # still available to the final native summary.  Batch runs do
                # not enter this branch and retain their complete trace.
                # Propulsion evidence was already folded after the previous
                # native quantum, even if no slower export row was emitted.
                if segment_count:
                    for name, recorder in recorder_map.items():
                        if name.startswith("propulsion_health_"):
                            recorder.clear()
                if emitted_count:
                    for recorder in recorder_map.values():
                        recorder.clear()
                    for group in recorder_groups.values():
                        for recorder in group.recorders.values():
                            recorder.clear()
                    for module in (whole_modules.get("thermal"), whole_modules.get("gate")):
                        trace = getattr(module, "trace", None)
                        if isinstance(trace, list):
                            trace.clear()
                    # V3 wheel experiments archive each segment and abort the
                    # graph without a final health report. Only these traces
                    # duplicate the exported data. Leave control states intact.
                    if getattr(cfg.twin_attitude_profile, "compact_traces", False):
                        for name in ("pdu", "rf_gate", "payload_status_adapter", "comm_status_adapter"):
                            trace = getattr(whole_modules.get(name), "trace", None)
                            if isinstance(trace, list):
                                trace.clear()
                    emitted_count = 0
                if stop_time_s <= previous_stop_s or (not cfg.interactive_unbounded and stop_time_s > cfg.duration_s):
                    raise ValueError("controlled execution stop must increase and remain within duration_s")
                for command in cfg.execution_controller.take_commands():
                    try:
                        apply_interactive_command(command, previous_stop_s, stop_time_s - previous_stop_s)
                    except CommandExecutionRejected as exc:
                        cfg.execution_controller.record_command_rejection(command.command_id, str(exc))
                jump = getattr(cfg.twin_attitude_profile,"jump_hook",None)
                if not segment_count and jump:
                    sim.ConfigureStopTime(0)
                    sim.ExecuteSimulation()
                    jump(cfg.twin_attitude_profile,sim,sc,rw,controller,fusion,rw_speed_fault,rw_fault,reference,imu_timing+mag_timing+css_timing, energy=(battery, thermal_graph, panel, branch_actual, storage, native_downlink, instrument, whole_modules.get("ground_station_selector"), rf_gate), propulsion=whole_modules if cfg.transfer_plan else None)
                    if sim.TotalSim.CurrentNanos!=macros.sec2nano(stop_time_s):
                        raise ValueError("姿控恢复时刻错误")
                    for recorder in recorder_map.values():
                        if hasattr(recorder, "_next_update_time"):
                            recorder.Reset(sim.TotalSim.CurrentNanos)
                        recorder.UpdateState(sim.TotalSim.CurrentNanos)
                    for group in recorder_groups.values():
                        for recorder in group.recorders.values():
                            recorder.UpdateState(sim.TotalSim.CurrentNanos)
                    previous_stop_s=stop_time_s
                    segment_count=1
                    emitted_count=len(recorder_map["state"].times())
                    cfg.execution_controller.runtime_advanced(stop_time_s, ())
                    continue
                sim.ConfigureStopTime(macros.sec2nano(stop_time_s))
                sim.ExecuteSimulation()
                native_hook = getattr(cfg.twin_attitude_profile, "native_hook", None)
                if native_hook:
                    native_hook(cfg.twin_attitude_profile, sim, sc, rw, controller, fusion, rw_speed_fault, rw_fault, reference, imu_timing+mag_timing+css_timing, energy=(battery, thermal_graph, panel, branch_actual, storage, native_downlink, instrument, whole_modules.get("ground_station_selector"), rf_gate), propulsion=whole_modules if cfg.transfer_plan else None)
                if interactive_one_shot["reset_instrument_rate"]:
                    setattr(instrument_rate_source, instrument_rate_attribute, nominal_instrument_rate)
                    interactive_one_shot["reset_instrument_rate"] = False
                segment_count += 1
                previous_stop_s = stop_time_s
                if not cfg.interactive_unbounded:
                    execution_stops.append(stop_time_s)
                live_cfg = replace(cfg, events=(*cfg.events, *interactive_events))
                live_rows = _build_unified_rows(
                    recorder_map,
                    live_cfg,
                    cfg.sample_s,
                    start_index=emitted_count,
                    installed_rf_power_w=whole_modules.get("comm_antenna_tx_power_w"),
                    altitude_reference_radius_m=altitude_radius,
                    orbit_earth_reference=orbit_earth_reference,
                    propulsion_initial_mass_kg=propulsion_initial_mass_kg,
                )
                if not cfg.adcs_only:
                    transfer = whole_modules.get("transfer_guidance")
                    if transfer is not None:
                        from sat_sim.orbit.whole_transfer import overlay_live_transfer
                        overlay = getattr(transfer, "overlay", overlay_live_transfer)
                        overlay(live_rows, transfer.plan,
                                              standalone_j2 or self._orbital_environment.profile == "spice_wmm")
                    if cfg.twin_attitude_profile is not None and cfg.transfer_plan:
                        from sat_sim.interactive.twin_propulsion import impulse
                        for row in live_rows:
                            row["propulsion.impulse_ns"] = impulse(row["propulsion.propellant_used_kg"])
                    _overlay_pdu_decisions(live_rows, whole_modules["pdu"])
                    _overlay_exact_thermal_trace(live_rows, whole_modules["thermal"], tolerance_s=max(cfg.step_s, cfg.sample_s) + 1.0e-9)
                if cfg.twin_power_profile is not None:
                    for row in live_rows:
                        row["eps.panel_efficiency"] = cfg.twin_power_profile.recorded(row["time_s"])
                if cfg.twin_thermal_profile is not None:
                    for row in live_rows:
                        row.update(cfg.twin_thermal_profile.recorded(row["time_s"]))
                if cfg.twin_attitude_profile is not None:
                    for row in live_rows:
                        row.update(cfg.twin_attitude_profile.recorded(row["time_s"]))
                        if hasattr(cfg.twin_attitude_profile, "mission"):
                            cfg.twin_attitude_profile.mission.annotate(row)
                observe_mission_bounds(live_rows)
                observe_propulsion_power()
                if live_rows:
                    last_live_rows = live_rows
                cfg.execution_controller.runtime_advanced(stop_time_s, tuple(live_rows))
                emitted_count = len(recorder_map["state"].times())
            if cfg.interactive_unbounded and segment_count:
                # Keep the terminal stop only: unbounded sessions must not store all quanta.
                execution_stops = [previous_stop_s]
        else:
            requested_stops = tuple(float(value) for value in cfg.execution_stops_s)
            if requested_stops:
                if any(stop <= 0.0 or stop > cfg.duration_s for stop in requested_stops):
                    raise ValueError("execution stops must be within (0, duration_s]")
                if any(right <= left for left, right in zip(requested_stops, requested_stops[1:], strict=False)):
                    raise ValueError("execution stops must increase strictly")
            execution_stops = list(requested_stops)
            if not execution_stops or execution_stops[-1] < cfg.duration_s:
                execution_stops.append(cfg.duration_s)
            for stop_time_s in execution_stops:
                sim.ConfigureStopTime(macros.sec2nano(stop_time_s))
                sim.ExecuteSimulation()
            segment_count = len(execution_stops)
            observe_propulsion_power()

        if interactive_events:
            cfg = replace(cfg, events=(*cfg.events, *interactive_events), execution_controller=None)

        rows = _build_unified_rows(
            recorder_map, cfg, cfg.sample_s, altitude_reference_radius_m=altitude_radius,
            orbit_earth_reference=orbit_earth_reference,
            propulsion_initial_mass_kg=propulsion_initial_mass_kg,
            installed_rf_power_w=whole_modules.get("comm_antenna_tx_power_w"),
        )
        if cfg.execution_controller is not None and not rows:
            # A final partial quantum may be shorter than the native recorder
            # cadence.  The preceding published row is still the correct
            # terminal evidence; do not fail finalization merely because this
            # last integration slice emitted no new sample.
            rows = list(last_live_rows)
        if not cfg.adcs_only:
            _overlay_pdu_decisions(rows, whole_modules["pdu"])
            _overlay_exact_thermal_trace(rows, whole_modules["thermal"], tolerance_s=max(cfg.step_s, cfg.sample_s) + 1.0e-9)
        native_streams: list[dict[str, Any]] = []
        for group in recorder_groups.values():
            stream_rows = _build_unified_rows(group.recorders, cfg, group.spec.sample_s,
                                              altitude_reference_radius_m=altitude_radius,
                                              orbit_earth_reference=orbit_earth_reference,
                                              propulsion_initial_mass_kg=propulsion_initial_mass_kg,
                                              installed_rf_power_w=whole_modules.get("comm_antenna_tx_power_w"))
            if not cfg.adcs_only:
                _overlay_pdu_decisions(stream_rows, whole_modules["pdu"])
                _overlay_exact_thermal_trace(
                    stream_rows,
                    whole_modules["thermal"],
                    tolerance_s=max(cfg.step_s, group.spec.sample_s) + 1.0e-9,
                )
            native_streams.append({
                "stream_id": group.spec.stream_id,
                "sample_s": group.spec.sample_s,
                "format": group.spec.format,
                "fields": list(group.spec.fields),
                "rows": stream_rows,
                "recorder_sources": sorted(group.recorders),
                "task_name": group.task_name,
                "native_recorder": True,
            })
        native_multi_rate = {**group_manifest(recorder_groups), "streams": native_streams}

        if not history_sample_count:
            observe_mission_bounds(rows)
        final = rows[-1]
        bridge_health: dict[str, dict[str, Any]] = {}
        runtime_read_errors: list[str] = []
        causal_evidence: dict[str, Any] = {"status": "PASS", "requirements": []}
        if not cfg.adcs_only:
            bridge_health = {
                "heater": _native_heater_power_health(
                    rows,
                    heater_names=tuple(whole_modules["thermal_graph"].heaters),
                    pdu_status_recorder=recorder_map.get("pdu_heater_status_fast"),
                ),
                "payload": _native_payload_power_health(
                    rows,
                    active_power_w=float(values.get("payload_power_w", 38.0)),
                    adapter_trace=whole_modules["payload_status_adapter"].trace,
                ),
                "adcs": _native_adcs_power_health(rows, cfg),
                "comm": _native_comm_antenna_power_health(
                    rows,
                    base_power_w=whole_modules["comm_antenna_base_power_w"],
                    tx_power_w=whole_modules["comm_antenna_tx_power_w"],
                    adapter_trace=whole_modules["comm_status_adapter"].trace,
                ),
            }
            if "propulsion_power_nodes" in whole_modules:
                bridge_health["propulsion"] = propulsion_health_history or _native_propulsion_power_health(
                    [], active_power_per_thruster_w=float(values.get("propulsion_power_w", 20.0)),
                    adapters=whole_modules["propulsion_status_adapters"],
                )
            for name, health in bridge_health.items():
                runtime_read_errors.extend(f"{name}: {item}" for item in health.get("errors", []))
            runtime_read_errors.extend(
                f"payload_status_adapter: {sample.error}"
                for sample in whole_modules["payload_status_adapter"].trace
                if sample.error and (
                    sample.input_status is InputReadStatus.ERROR
                    or (sample.time_ns > 0 and sample.input_status is InputReadStatus.NOT_READY)
                )
            )
            runtime_read_errors.extend(
                f"comm_status_adapter: {sample.error}"
                for sample in whole_modules["comm_status_adapter"].trace
                if sample.error and (
                    sample.input_status is InputReadStatus.ERROR
                    or (sample.time_ns > 0 and sample.input_status is InputReadStatus.NOT_READY)
                )
            )
            runtime_read_errors.extend(f"rf_gate: {item}" for item in getattr(whole_modules["rf_gate"], "read_errors", ()))
            runtime_read_errors.extend(f"thermal: {item}" for item in getattr(whole_modules["thermal"], "read_errors", ()))
            causal_evidence = _required_coupling_evidence(cfg.required_couplings, bridge_health, rows)

        execution_status = "FAIL" if runtime_read_errors else "PASS"
        mission_status = "PASS"
        mission_reason_codes: list[str] = []
        energy_bounds = True
        data_bounds = True
        thermal_bounds = True
        if not cfg.adcs_only:
            energy_bounds = history_bounds["energy"]
            data_bounds = history_bounds["data"]
            thermal_bounds = history_bounds["thermal"]
            if not energy_bounds:
                mission_reason_codes.append("ENERGY_BOUNDS_FAILED")
            if not data_bounds:
                mission_reason_codes.append("DATA_BOUNDS_FAILED")
            if not thermal_bounds:
                mission_reason_codes.append("THERMAL_LIMIT_EXCEEDED")
            if causal_evidence.get("status") == "FAIL":
                mission_reason_codes.append("CAUSAL_REQUIREMENT_FAILED")
            elif causal_evidence.get("status") == "INCONCLUSIVE":
                mission_status = "INCONCLUSIVE"
                mission_reason_codes.append("CAUSAL_REQUIREMENT_NOT_EXERCISED")
            if any(code != "CAUSAL_REQUIREMENT_NOT_EXERCISED" for code in mission_reason_codes):
                mission_status = "FAIL"
        if execution_status == "FAIL":
            overall_status = "FAIL"
        elif mission_status == "FAIL":
            overall_status = "FAIL"
        elif mission_status == "INCONCLUSIVE":
            overall_status = "INCONCLUSIVE"
        else:
            overall_status = "PASS"

        official_count = sum(1 for item in instantiated if item["source"] == "basilisk_official_native")
        project_count = sum(1 for item in instantiated if item["source"] in {"basilisk_project_native", "project_deterministic_model"})
        engineering_proxy_count = sum(1 for item in instantiated if item["source"] == "engineering_proxy")
        summary = {
            # Legacy completion field retained for campaign compatibility.  New
            # consumers must use the three explicit status fields below.
            "status": "complete",
            "status_semantics_version": "v0.5.7.3",
            "execution_status": execution_status,
            "mission_status": mission_status,
            "mission_bounds_scope": "all_published_runtime_samples",
            "mission_bounds_sample_count": history_sample_count,
            "overall_status": overall_status,
            "mission_reason_codes": mission_reason_codes,
            "capability_id": cfg.capability_id,
            "engine": "basilisk_unified_native_runtime",
            "orbital_environment": orbital_environment_evidence,
            "backend_type": "basilisk_native_mixed",
            "runtime_truth_status": "instantiated_connected_recorded_unified",
            "process_count": 1,
            "task_count": 1,
            "instantiated_module_count": len(instantiated),
            "official_module_count": official_count,
            "project_native_module_count": project_count,
            "engineering_proxy_module_count": engineering_proxy_count,
            "external_module_count": 0,
            "external_or_proxy_module_count": engineering_proxy_count,
            "connected_message_count": len(connections),
            "recorder_count": len(recorder_map),
            "execution_segment_count": segment_count,
            "execution_stops_s": list(execution_stops),
            "trace_rows": len(rows),
            "initial_pointing_error_deg": rows[0]["adcs.pointing_error_deg"],
            "final_pointing_error_deg": final["adcs.pointing_error_deg"],
            "adcs_closed_loop_improved": final["adcs.pointing_error_deg"] < rows[0]["adcs.pointing_error_deg"],
            "initial_truth_pointing_error_deg": rows[0]["attitude.truth.pointing_error_deg"],
            "final_truth_pointing_error_deg": final["attitude.truth.pointing_error_deg"],
            "adcs_truth_closed_loop_improved": (
                final["attitude.truth.pointing_error_deg"] < rows[0]["attitude.truth.pointing_error_deg"]
            ),
            "initial_orbit_radius_m": rows[0]["orbit.radius_m"],
            "final_orbit_radius_m": final["orbit.radius_m"],
            "runtime_message_read_error_count": len(runtime_read_errors),
            "runtime_message_read_errors": runtime_read_errors[:20],
        }
        gyro_walk_std = values.get("imu_gyro_bias_random_walk_std_rad_s_sqrt_s", 0.)
        accel_walk_std = values.get("imu_accel_bias_random_walk_std_m_s2_sqrt_s", 0.)
        gyro_lsb = values.get("imu_gyro_quantization_lsb_rad_s", 0.)
        accel_lsb = values.get("imu_accel_quantization_lsb_m_s2", 0.)
        if gyro_walk_std > 0. or accel_walk_std > 0.:
            summary["imu_bias_random_walk"] = {
                "source": "project_native_modules.ImuBiasRandomWalk",
                "target": "official Basilisk ImuSensor.senRotBias/senTransBias before measurement update",
                "gyro_increment_std_rad_s_sqrt_s": gyro_walk_std,
                "accel_increment_std_m_s2_sqrt_s": accel_walk_std,
                "sample_clock": "Basilisk scheduler current_sim_nanos",
                "project_sysmodel_priority": 91,
                "official_imu_priority": 90,
                "seed_streams": "simulation_seed with distinct deterministic gyro/accelerometer derivations",
                "installation_evidence": "NOT_PROVIDED",
                "hardware_calibration": False,
            }
        if gyro_lsb > 0. or accel_lsb > 0.:
            summary["imu_quantization"] = {
                "source": "Basilisk.simulation.imuSensor.ImuSensor.setLSBs",
                "gyro_lsb_rad_s": gyro_lsb,
                "accel_lsb_m_s2": accel_lsb,
                "applies_to": "official_native_raw_imu_sensor_output",
                "installation_evidence": "NOT_PROVIDED",
                "hardware_calibration": False,
            }
        if self._orbital_environment.drag_enabled:
            density_values = [
                float(row["environment.atmosphere_density_kg_m3"])
                for row in rows if "environment.atmosphere_density_kg_m3" in row
            ]
            drag_force_values = [
                float(row["orbit.drag_force_norm_n"])
                for row in rows if "orbit.drag_force_norm_n" in row
            ]
            drag_speed_values = [
                float(row["orbit.drag_relative_speed_m_s"])
                for row in rows if "orbit.drag_relative_speed_m_s" in row
            ]
            drag_power_values = [
                float(row["orbit.drag_force_relative_velocity_power_w"])
                for row in rows if "orbit.drag_force_relative_velocity_power_w" in row
            ]
            if (
                len(density_values) != len(rows)
                or len(drag_force_values) != len(rows)
                or len(drag_speed_values) != len(rows)
                or len(drag_power_values) != len(rows)
                or not density_values
                or any(not math.isfinite(value) or value <= 0.0 for value in density_values)
                or any(not math.isfinite(value) or value < 0.0 for value in drag_force_values)
                or any(not math.isfinite(value) or value <= 1.0 for value in drag_speed_values)
                or any(not math.isfinite(value) or value > 1.0e-12 for value in drag_power_values)
                or min(drag_power_values, default=0.0) >= 0.0
                or max(drag_force_values, default=0.0) <= 0.0
            ):
                raise RuntimeError("NRLMSISE_RUNTIME_OUTPUT_INVALID")
            summary["aerodynamic_environment"] = {
                "status": "PASS",
                "atmosphere_model": "Basilisk.simulation.msisAtmosphere.MsisAtmosphere",
                "space_weather_model": "Basilisk.simulation.spaceWeatherData.SpaceWeatherData",
                "space_weather_asset": self._orbital_environment.space_weather_evidence,
                "drag_model": "Basilisk.simulation.dragDynamicEffector.DragDynamicEffector",
                "wind_model": "Basilisk.simulation.zeroWindModel.ZeroWindModel",
                "wind_model_scope": "earth_co_rotation_zero_thermospheric_wind",
                "projected_area_model": "constant_scalar_engineering_assumption",
                "projected_area_m2": self._orbital_environment.drag_area_m2,
                "drag_coefficient": self._orbital_environment.drag_coefficient,
                "configured_dynamic_effector_area_m2": float(drag_effector.coreParams.projectedArea),
                "configured_dynamic_effector_cd": float(drag_effector.coreParams.dragCoeff),
                "relative_speed_max_m_s": max(
                    float(row["orbit.drag_relative_speed_m_s"]) for row in rows
                ),
                "density_min_kg_m3": min(density_values),
                "density_max_kg_m3": max(density_values),
                "drag_force_max_n": max(drag_force_values),
                "sample_count": len(density_values),
                "space_weather_interpolation": False,
                "stale_space_weather_fallback": False,
                "flight_validation": False,
            }
        if cmg_installed:
            summary["cmg_installation"] = {
                "count": 4, "geometry": "symmetric_pyramid", "model": "constant_wheel_momentum_limited_gimbal_drive",
                "wheel_momentum_per_unit_nms": float(cmg.momentum[0]) if (cmg.momentum == cmg.momentum[0]).all() else None,
                "gimbal_rate_limit_rad_s": float(cmg.rate_limit[0]) if (cmg.rate_limit == cmg.rate_limit[0]).all() else None,
                "units": [{"number": i+1, "wheel_momentum_nms": float(cmg.momentum[i]),
                           "gimbal_rate_limit_rad_s": c.gimbal_rate_limit_rad_s,
                           "gimbal_travel_limit_rad": c.gimbal_travel_limit_rad,
                           "effective_gimbal_accel_limit_rad_s2": c.gimbal_accel_limit_rad_s2,
                           "initial_gimbal_angle_rad": c.gimbal_angle_rad} for i, c in enumerate(cmg.configs)],
                "torque_frame": "body_B", "wheel_assembly": "active" if actuator_router.primary == "wheels" else "passive",
            }
        summary["installed_reaction_wheels"] = installed_wheels
        if cfg.adcs_only and "rw_wheel_inertia_kg_m2" in values:
            from sat_sim.rw_actuator_contract import contract_from_parameters
            summary["wheel_diagnostic_contract"] = contract_from_parameters(values).model_dump()
        summary["adcs_fusion"] = {
            "installed_star_trackers": tracker_count,
            "installed_imus": imu_count,
            "installed_sun_sensors": css_count,
            "installed_magnetometers": mag_count,
            "active_attitude_actuator": actuator,
            "final_primary_attitude_actuator": actuator_router.primary if actuator_router is not None else actuator,
            "attitude_estimator": {"imu_only":"imu_dead_reckoning", "star_imu":"star_tracker_with_imu_coast", "star":"star_tracker", "vectors":"vector_triad", "sun_magnetic":"sun_magnetic_triad", "earth_magnetic":"earth_magnetic_triad", "automatic":"star_tracker_plus_sun_magnetic_field_triad_quaternion_slerp"}[combination],
            "estimator_class": "deterministic_engineering_estimator_not_mekf_or_kalman",
            "attitude_frame": "body_B_relative_to_inertial_N",
            "body_rate_frame": "body_B",
            "star_tracker_measurement": "official_qInrtl2Case_N_to_C_transformed_with_dcm_CB_to_body_B",
            "imu_angular_rate_measurement": "official_AngVelPlatform_in_P_transformed_with_dcm_PB_transpose_to_body_B",
            "imu_startup_validity": "first_zeroed_Basilisk_2_11_0_update_is_invalid_until_IMU_message_write_time_advances; estimator_holds_last_valid_body_rate",
            "imu_validity_semantics": (
                "invalid_until_all_selected_imus_have_delivered_samples; hold_last_delivered_sample_between_updates; "
                "invalid_for_signal_loss_stuck_zero_or_axis_dropout"
                if any(imu_timing) else
                "invalid_until_new_sample_time; also_invalid_for_signal_loss_stuck_zero_or_axis_dropout; bias_and_noise_degradations_remain_measured_samples"
            ),
            "magnetometer_measurement": "official_tam_S_in_S_transformed_with_dcm_SB_transpose_to_body_B_and_fused_with_magField_N",
            "sun_earth_measurements": "project_ideal_geometry_vectors_from_environment_and_spacecraft_truth_not_official_CSS_direction",
            "magnetometer_used_sample_count": sum(int(row.get("adcs.fusion.magnetometer_used", 0)) for row in rows),
            "imu_sample_valid_count": sum(int(row.get("adcs.sensor.imu_sample_valid", 0)) for row in rows),
            "body_rate_valid_sample_count": sum(int(row.get("adcs.fusion.body_rate_valid", 0)) for row in rows),
            "first_valid_body_rate_time_s": next(
                (float(row["time_s"]) for row in rows if int(row.get("adcs.fusion.body_rate_valid", 0)) == 1),
                None,
            ),
            "sensor_mounting_dcms": {
                "star_tracker_dcm_CB": np.asarray(tracker_dcm_cb, dtype=float).tolist(),
                "imu_dcm_PB": np.asarray(imu_dcm_pb, dtype=float).tolist(),
                "magnetometer_dcm_SB": np.asarray(magnetometer_dcm_sb, dtype=float).tolist(),
            },
            "limitations": [
                "not a flight-correlated estimator or MEKF/Kalman filter",
                "StarTracker has no optical star catalog, star centroiding or FOV occultation model",
                "Sun/Earth vector measurements are ideal project-native geometry sensors; CSS provides optional scalar irradiance aiding",
                "IMU is a measured rate input, not a full strapdown navigation solution",
            ],
        }
        if not cfg.adcs_only:
            link = whole_modules["rf_access"].link_budget
            downlink = whole_modules["native_downlink"]
            summary["downlink_configuration"] = {
                "carrier_frequency_hz": downlink_frequency_hz,
                "atmospheric_attenuation": bool(link.atmosAtt),
                "frequency_loss": bool(link.freqLoss),
                "packet_size_bits": float(downlink.getPacketSizeBits()),
                "max_retransmissions": int(downlink.getMaxRetransmissions()),
                "fec_delivery_enabled": bool(values.get("rf_fec_delivery_enabled")),
            }
            if values.get("rf_fec_delivery_enabled"):
                summary["downlink_configuration"].update(
                    feedback_delay_s=downlink.feedback_delay, retransmission_timeout_s=downlink.timeout,
                    window_size=downlink.window_size,
                    fail_first_sequence=downlink.first_failure, lose_first_ack_sequence=downlink.ack_loss,
                    ground_buffer_packets=downlink.ground_capacity, ground_gap_wait_s=downlink.ground_gap_wait,
                    ground_flow_control=downlink.flow_control,
                    window_probe_interval_s=downlink.probe_interval, drop_first_window_reopen=downlink.drop_reopen,
                    missing_sequence=downlink.missing_sequence,
                )
            resource_status = "FAIL" if any(health.get("status") == "FAIL" for health in bridge_health.values()) else "PASS"
            summary.update({
                "comm_power_model": {
                    "implementation": "Basilisk.simulation.antennaPower.AntennaPower",
                    "antenna_input_message": "DownlinkAntennaStatusAdapter.antennaPowerOutMsg (gated copy of SimpleAntenna.antennaOutMsg)",
                    "antenna_source_message": "SimpleAntenna.antennaOutMsg",
                    "status_adapter": "DownlinkAntennaStatusAdapter",
                    "base_power_node": "Basilisk.simulation.simplePowerSink.SimplePowerSink",
                    "status_inputs": [
                        "DownlinkHandling.downlinkOutMsg.linkActive",
                        "DownlinkHandling.downlinkOutMsg.attemptedDataRate",
                        "project_eps_pdu.commStatusOutMsg",
                        "SimpleAntenna.antennaOutMsg.P_Tx",
                    ],
                    "tx_enable_condition": "PDU_Comm_enabled && linkActive && attemptedDataRate > 0 && antennaState in {TX,RXTX} && P_Tx > 0",
                    "antenna_tx_power_w": whole_modules["comm_antenna_tx_power_w"],
                    "base_power_w": whole_modules["comm_antenna_base_power_w"],
                    "base_power_is_separate_pdu_gated_sink": True,
                    "total_active_tx_power_w": (
                        whole_modules["comm_antenna_tx_power_w"]
                        + whole_modules["comm_antenna_base_power_w"]
                    ),
                    "idle_power_w": 0.0,
                    "failed_packet_transmissions_consume_tx_power": True,
                    "limitations": [
                        "constant TX-mode draw while an RF attempt is active",
                        "does not model RF PA efficiency, output-power control or rate-dependent DC draw",
                        "antenna P_Tx remains the RF link-budget transmit power, not a DC bus measurement",
                    ],
                },
                "adcs_power_model": {
                    "implementation": "Basilisk.simulation.ReactionWheelPower",
                    "input_message": "reactionWheelStateEffector.rwOutMsgs[i]",
                    "input_fields": {"Omega": "rad/s", "u_current": "N*m (applied motor torque)"},
                    "output_message": "PowerNodeUsageMsg",
                    "power_equation": "P_base_i + abs(Omega_i*u_current_i)/elecToMechEfficiency",
                    "base_power_w_total": adcs_power_base_w,
                    "base_power_w_per_wheel": adcs_power_base_w / len(rw_axes),
                    "elec_to_mech_efficiency": adcs_drive_efficiency,
                    "mech_to_elec_efficiency": -1.0,
                    "max_power_monitoring_w_total": adcs_max_power_w,
                    "power_limit_semantics": "monitoring_only_fail_closed_no_actuator_clamp",
                    "pdu_status_message": "project_eps_pdu.adcsStatusOutMsg",
                    "limitations": [
                        "mechanical-work power model; not a winding resistance or bus-voltage circuit model",
                        "does not calculate copper loss, inverter switching loss or motor current dynamics",
                        "base power and conversion efficiency remain explicit engineering assumptions",
                    ],
                },
                "thermal_environment": whole_modules["thermal"].radiative_environment.evidence(),
                "thermal_conduction_paths": [
                    {"from_node": path.from_node, "to_node": path.to_node,
                     "conductance_w_per_k": path.conductance_w_per_k}
                    for path in whole_modules["thermal"].config.conduction_paths
                ],
                "thermal_internal_power_accounting": {
                    "constant_internal_heat_w": 0.0,
                    "housekeeping_allocation": housekeeping_allocation,
                    "equipment_heat_destinations": heat_routes,
                    "housekeeping_source": "actual_bus_power_message",
                    "thermostats": "full_electrical_power_debited_from_native_battery; heat=electrical*efficiency",
                    "heater_power_authority": "ThermalHeater.electricalPowerOutMsg_per_node; deposited_heat=ThermalHeater.powerOutMsg",
                    "boundary": "unallocated_electrical_to_heat_fraction_outside_lumped_nodes; not_full_electromechanical_conservation",
                },
                "final_battery_soc": final["eps.battery_soc"],
                "final_storage_bits": final["data.storage_bits"],
                "energy_bounds_pass": energy_bounds,
                "data_bounds_pass": data_bounds,
                "thermal_bounds_pass": thermal_bounds,
                "coupling_integrity_pass": bool(energy_bounds and data_bounds and len(connections) >= 20 and resource_status == "PASS"),
                "resource_feedback_closure_status": resource_status,
                "resource_feedback_bridge_health": bridge_health,
                "causal_requirement_evidence_status": causal_evidence.get("status", "INCONCLUSIVE"),
                "coupling_causality_status": "NOT_EVALUATED_PAIRED_RUN_REQUIRED",
                "coupling_claim_scope": "single_run_wiring_numerics_conservation_and_response_observation_only",
                "causal_requirement_evidence": causal_evidence,
                "pdu_payload_feedback_observed": bool(bridge_health.get("payload", {}).get("enabled_transition_observed") and bridge_health.get("payload", {}).get("directional_response_pass")),
                "pdu_comm_feedback_observed": bool(bridge_health.get("comm", {}).get("enabled_transition_observed") and bridge_health.get("comm", {}).get("directional_response_pass")),
                "adcs_dynamic_power_observed": bool(bridge_health.get("adcs", {}).get("stimulus_observed") and bridge_health.get("adcs", {}).get("directional_response_pass")),
                "payload_dynamic_power_observed": bool(bridge_health.get("payload", {}).get("stimulus_observed") and bridge_health.get("payload", {}).get("directional_response_pass")),
                "comm_dynamic_power_observed": bool(bridge_health.get("comm", {}).get("stimulus_observed") and bridge_health.get("comm", {}).get("directional_response_pass")),
                "heater_pdu_power_feedback_observed": bool(bridge_health.get("heater", {}).get("enabled_transition_observed") and bridge_health.get("heater", {}).get("directional_response_pass")),
                "propulsion_enabled": bool(final.get("propulsion.enabled", 0)),
            })
            if bool(final.get("propulsion.enabled", 0)):
                summary.update({
                    "initial_propellant_kg": final["propulsion.initial_propellant_kg"],
                    "final_propellant_kg": final["propulsion.fuel_mass_kg"],
                    "propellant_used_kg": final["propulsion.propellant_used_kg"],
                    "max_total_thrust_n": max(float(row.get("propulsion.total_thrust_n", 0.0)) for row in rows),
                    "propulsion_burn_observed": any(bool(row.get("propulsion.burn_active", 0)) for row in rows),
                    "propulsion_permission_observed": any(bool(row.get("propulsion.burn_permitted", 0)) for row in rows),
                    "propulsion_power_model": {
                        "implementation": "Basilisk.simulation.simplePowerSink.SimplePowerSink",
                        "node_count": len(whole_modules["propulsion_power_nodes"]),
                        "active_power_per_thruster_w": float(values.get("propulsion_power_w", 20.0)),
                        "activity_source": "thrusterDynamicEffector.thrusterOutMsgs[].thrustFactor > 0",
                        "permission_semantics": "burn_start_only_not_power_supply",
                        "electrical_to_local_heat_fraction": 0.85,
                        "limitations": [
                            "configured fixed auxiliary electrical load per active thruster; zero idle load",
                            "activity proxy for valve/controller load; not measured electrical state or hardware calibration",
                            "not exhaust power, propulsion efficiency, valve transients or combustion/plume heating",
                        ],
                    },
                })

        if self._srp_selection.enabled:
            srp_forces = [float(row["orbit.srp_force_norm_n"]) for row in rows]
            srp_illuminations = [float(row["orbit.eclipse_factor"]) for row in rows]
            srp_distances = [float(row["orbit.srp_sun_distance_m"]) for row in rows]
            if (not srp_forces or len(srp_forces) != len(rows)
                    or any(not math.isfinite(force) or force < 0. for force in srp_forces)
                    or any(not math.isfinite(factor) or not 0. <= factor <= 1. for factor in srp_illuminations)
                    or any(not math.isfinite(distance) or distance <= 0. for distance in srp_distances)
                    or (any(factor > 0.9 for factor in srp_illuminations) and max(srp_forces) <= 0.)):
                raise RuntimeError("NATIVE_SRP_RUNTIME_OUTPUT_INVALID")
            summary["solar_radiation_pressure"] = {
                "status": "PASS",
                "model": "Basilisk.simulation.radiationPressure.RadiationPressure",
                "model_mode": "cannonball",
                "sun_source": "JPL_DE430_SPICE",
                "eclipse_source": "Basilisk.simulation.eclipse.Eclipse",
                "reference_area_m2": self._srp_selection.reference_area_m2,
                "coefficient_reflection": self._srp_selection.coefficient_reflection,
                "force_frame": "N_INERTIAL",
                "eclipse_spacecraft_input": "pre-Eclipse scStateOutMsg; source time is the message write time",
                "force_sampling": "forceExternal_N recorded after the spacecraft dynamics update",
                "force_max_n": max(srp_forces),
                "force_min_n": min(srp_forces),
                "illumination_min": min(srp_illuminations),
                "illumination_max": max(srp_illuminations),
                "sun_distance_min_m": min(srp_distances),
                "sample_count": len(rows),
                "engineering_assumption_only": True,
                "flight_calibrated": False,
                "surface_attitude_dependency": False,
            }
        if self._orbital_environment.full_gravity:
            # This is evidence for the real optional model, never a promotion of
            # a renamed J2-only file or a claim of independent orbit accuracy.
            summary["gravity_harmonics"] = {
                "selector": cfg.values.get("earth_gravity_model", "legacy_j2_only"),
                "degree_and_order": self._orbital_environment.gravity_degree,
                "source_git_blob_sha1": self._orbital_environment.gravity_asset["source_git_blob_sha1"],
                "source_sha256": self._orbital_environment.gravity_asset["sha256"],
                "reference_frame": "Earth_planet_fixed_from_SPICE",
                "orientation_recorded": True,
                "degree3_4_coefficients_present": True,
                "flight_validation": False,
                "tesseral_terms_included": True,
            }
        fault_environment = BSKRLStyleFaultAdapter().summarize(cfg.events, tuple(rows))
        summary.update({
            "runtime_event_count": len(cfg.events),
            "fault_environment_episode_count": fault_environment.episode_count,
            "physical_effect_verified_count": sum(
                1 for episode in fault_environment.episodes
                if bool(episode.get("evidence_summary", {}).get("physical_effect_verified"))
            ),
        })

        if not cfg.adcs_only:
            from integration.whole_resource_inventory import unified_power_inventory
            from integration.thermal_resource_evidence import build_thermal_resource_evidence
            power_inventory = unified_power_inventory(sim, whole_modules, recorder_map)
            thermal_evidence = build_thermal_resource_evidence(whole_modules["thermal_graph"])
            summary["power_authority_inventory"] = power_inventory
            summary["resource_closure_evidence"] = {
                "scope": "electrical authority census and measured internal-heat transfer",
                "status": "PASS" if power_inventory["status"] == thermal_evidence["status"] == "PASS" else "FAIL",
                "thermal_transfer": thermal_evidence,
            }
            summary["module_count_scope"] = "legacy construction ledger; full scheduled census in power_authority_inventory.scheduled_models"
            if summary["resource_closure_evidence"]["status"] == "FAIL":
                summary["execution_status"] = "FAIL"
                summary["overall_status"] = "FAIL"

        metadata = {
            "runtime_manifest": {
                "process": process_name,
                "task": task_name,
                "instantiated_modules": instantiated,
                "module_count_scope": "legacy construction ledger; full scheduled census in power_authority_inventory",
                "connections": connections,
                "recorded_sources": record_sources,
                "excluded_runtime_categories": ["external_solver", "curve_only_proxy"],
            },
            "model_source_boundary": {
                "official_basilisk_native": [item["tag"] for item in instantiated if item["source"] == "basilisk_official_native"],
                "project_deterministic_model": [item["tag"] for item in instantiated if item["source"] in {"basilisk_project_native", "project_deterministic_model"}],
                "engineering_proxy": [item["tag"] for item in instantiated if item["source"] == "engineering_proxy"],
                "external_solver": [],
                # Backward-compatible read aliases retained for v0.5.4.x/v0.5.6.4
                # evidence consumers.  The canonical keys above are authoritative.
                "basilisk_official_native": [item["tag"] for item in instantiated if item["source"] == "basilisk_official_native"],
                "basilisk_project_native": [item["tag"] for item in instantiated if item["source"] in {"basilisk_project_native", "project_deterministic_model"}],
                "external_or_proxy": [item["tag"] for item in instantiated if item["source"] == "engineering_proxy"],
            },
            "runtime_status_semantics": {
                "legacy_status": summary["status"],
                "execution_status": summary["execution_status"],
                "mission_status": summary["mission_status"],
                "overall_status": summary["overall_status"],
            },
            "modifiers_applied_by_adapter": True,
            "fault_environment": fault_environment.to_dict(),
            "native_multi_rate_telemetry": native_multi_rate,
        }
        if vizard_recording_file is not None:
            from .vizard_native_export import verify_native_vizard_recording
            recording_evidence = verify_native_vizard_recording(vizard_recording_file)
            metadata["vizard_native_recording"] = recording_evidence
            summary["vizard_native_recording_status"] = recording_evidence["status"]
        labels = {
            "run_labels": [{"capability_id": cfg.capability_id, "engine": summary["engine"]}],
            "event_labels": [event.to_dict() for event in cfg.events],
            "fault_environment": fault_environment.to_dict(),
        }
        if cfg.values.get("rf_waveform_enabled") and cfg.values.get("rf_fec_delivery_enabled") and not cfg.adcs_only:
            from subsystems.comm_data.packet_waveform import attach_packet_waveforms
            fec = whole_modules["native_downlink"]
            summary["waveform_observation"] = attach_packet_waveforms(rows, fec.waveform_packet, fec.packet_waveforms)
        elif cfg.values.get("rf_waveform_enabled"):
            from components.transmitter.baseband import add_waveform_observations

            summary["waveform_observation"] = add_waveform_observations(rows)
        return SimulationResult(summary=summary, trace_rows=tuple(rows), labels=labels, metadata=metadata)


def _config(spec: Mapping[str, Any], capability_id: str, adcs_only: bool) -> UnifiedRuntimeConfig:
    return UnifiedRuntimeConfig(
        capability_id=capability_id,
        duration_s=max(_sim_number(spec, "duration_s", 120.0), 1.0),
        step_s=max(_sim_number(spec, "step_s", 0.2), 1.0e-4),
        sample_s=max(_sim_number(spec, "sample_s", 2.0), _sim_number(spec, "step_s", 0.2)),
        adcs_only=adcs_only,
        values=_parameter_values(spec),
        events=parse_bsk_events(spec),
        required_couplings=tuple(str(item) for item in (_mapping(spec.get("mission")).get("required_couplings") or ())),
        telemetry_streams=tuple(
            dict(item) for item in (_mapping(spec.get("outputs")).get("telemetry_streams") or ())
            if isinstance(item, Mapping)
        ),
    )


class _BaseUnifiedAdapter:
    capability_id = ""
    adcs_only = False

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> tuple[ValidationIssue, ...]:
        model = _mapping(spec.get("model"))
        issues: list[ValidationIssue] = []
        from components.pdu.recovery import recovery_policy
        from components.pdu.branch_limits import branch_limits
        parameters = _mapping(spec.get("parameters"))
        try:
            recovery_policy(_mapping(parameters.get("values")) or parameters)
        except ValueError as error:
            issues.append(ValidationIssue("error", "$.parameters.values.pdu_restore_order", str(error), "recovery"))
        try:
            branch_limits(_mapping(parameters.get("values")) or parameters, "pdu_branch_power_limits_w", installed=True)
        except ValueError as error:
            issues.append(ValidationIssue("error", "$.parameters.values.pdu_branch_power_limits_w", str(error), "range"))
        if (model.get("capability_id") or spec.get("capability_id")) != self.capability_id:
            issues.append(ValidationIssue("error", "$.model.capability_id", f"must be {self.capability_id!r}", "capability"))
        simulation = _mapping(spec.get("simulation"))
        backend = str(simulation.get("backend") or "basilisk")
        if backend != "basilisk":
            issues.append(ValidationIssue("error", "$.simulation.backend", "must be 'basilisk'", "backend"))
        assurance = _mapping(spec.get("assurance"))
        if assurance.get("allow_proxy") is True:
            issues.append(ValidationIssue("warning", "$.assurance.allow_proxy", "proxy permission is unnecessary; this capability contains no proxy runtime", "assurance"))
        duration_s = _sim_number(spec, "duration_s", 120.0)
        for key, default in (("duration_s", 120.0), ("step_s", 0.2), ("sample_s", 2.0)):
            if _sim_number(spec, key, default) <= 0.0:
                issues.append(ValidationIssue("error", f"$.simulation.{key}", "must be a positive number", "range"))
        try:
            validate_native_sampling(_sim_number(spec, 'step_s', .2), _sim_number(spec, 'sample_s', 2.))
            for stream in _mapping(spec.get('outputs')).get('telemetry_streams', ()):
                if isinstance(stream, Mapping):
                    validate_native_sampling(_sim_number(spec, 'step_s', .2), float(stream.get('sample_s', _sim_number(spec, 'sample_s', 2.))))
        except (ValueError, TypeError) as exc:
            issues.append(ValidationIssue('error', '$.simulation.sample_s', str(exc), 'native_sampling'))
        values = _parameter_values(spec)
        try:
            _, cmg_installed = _attitude_actuator_setup(values)
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.adcs_actuator_installation", str(exc), "actuator_installation"))
        else:
            try:
                _automatic_actuator_thresholds(values, cmg_installed)
            except (ValueError, TypeError) as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.adcs_auto_handover", str(exc), "actuator_handover"))
        if not self.adcs_only:
            from components.antenna.rf_response import antenna_response
            from components.power_sink.installed import installed_load
            from components.payload_sensor.acquisition import sensor_acquisition
            from components.radiator.surface import installed_surface
            from subsystems.thermal.installed_routing import conduction_overrides, heat_destinations

            try:
                heat_destinations(values, whole=True)
                conduction_overrides(values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values", str(exc), "thermal_routing"))
            try:
                antenna_response(values, "rf_antenna_")
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values", str(exc), "antenna"))
            try:
                sensor_acquisition(values, "payload_sensor_")
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values", str(exc), "payload_sensor"))
            try:
                installed_load(values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.power_sink_branch", str(exc), "configuration"))
            try:
                installed_surface(values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.radiator_normal_b", str(exc), "geometry"))
        if values.get("magnetic_unloading_installed") and values.get("active_attitude_actuator") == "magnetic_bars":
            issues.append(ValidationIssue("error", "$.parameters.values.magnetic_unloading_installed",
                                          "磁卸载装机需选择反作用轮或 CMG 主用", "configuration"))
        if values.get("active_attitude_actuator") == "magnetic_bars" or values.get("magnetic_unloading_installed"):
            from components.mtb.builder import bar_alignment

            try:
                bar_alignment(values, prefix="magnetic_bar_")
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values", str(exc), "geometry"))
        from components.magnetometer.readout import installed_readout_settings
        try:
            for unit in range(1, 3 if values.get("installed_magnetometers", 1) == 2 else 2):
                installed_readout_settings(values, unit)
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.magnetometer_measurement_range_t", str(exc), "range"))
        try:
            for tracker_index in range(2 if values.get("installed_star_trackers", 1) == 2 else 1):
                _star_exposure_settings(values, tracker_index, _sim_number(spec, "step_s", 0.2))
        except (TypeError, ValueError) as exc:
            issues.append(ValidationIssue("error", "$.parameters.values.star_tracker_exposure_time_s", str(exc), "range"))
        if not self.adcs_only:
            from components.link_budget.margin import link_margin_settings
            from components.transmitter.modcod import modcod_settings
            from components.transmitter.startup import STARTUP_KEY, transmitter_startup_delay
            try:
                transmitter_startup_delay(values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values." + STARTUP_KEY, str(exc), "range"))
            try:
                link_margin_settings(values, "rf_")
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.rf_required_ebn0_db", str(exc), "range"))
            try:
                modcod_settings(values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.rf_modcod_mode", str(exc), "range"))
            from components.ground_station.availability import station_windows
            from subsystems.comm_data.configuration import station_configs
            from subsystems.comm_data.configuration import installed_storage_settings, partition_settings, storage_policy
            from subsystems.comm_data.configuration import queue_routing
            try:
                stations = station_configs(values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.rf_station_network", str(exc), "range"))
            else:
                try:
                    station_windows(values, len(stations))
                except ValueError as exc:
                    issues.append(ValidationIssue("error", "$.parameters.values.rf_station_windows", str(exc), "range"))
                from components.ground_station.receiver import RECEIVER_KEY, receiver_overrides
                try:
                    receiver_overrides(values, len(stations))
                except ValueError as exc:
                    issues.append(ValidationIssue("error", "$.parameters.values." + RECEIVER_KEY, str(exc), "range"))
            try:
                installed_storage_settings(values)
                storage_policy(values)
                partitions = partition_settings(values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.storage_partitions", str(exc), "range"))
            else:
                try:
                    routing = queue_routing(values, partitions)
                except ValueError as exc:
                    issues.append(ValidationIssue("error", "$.parameters.values.storage_queue_routes", str(exc), "range"))
                else:
                    from subsystems.comm_data.configuration import delivery_settings
                    from components.transmitter.modcod import FEC_DELIVERY_KEY
                    try:
                        delivery_settings(values, routing.packet_bits if routing else None)
                    except ValueError as exc:
                        issues.append(ValidationIssue("error", "$.parameters.values." + FEC_DELIVERY_KEY, str(exc), "range"))
                    if not values.get(FEC_DELIVERY_KEY) and values.get("downlink_max_retransmissions") == 0:
                        issues.append(ValidationIssue("error", "$.parameters.values.downlink_max_retransmissions",
                                                      "原生下行模型的最大重传次数至少为 1。", "range"))
        from .sun_sensor_geometry import resolve_sun_sensor_boresight
        try:
            resolve_sun_sensor_boresight(values)
            resolve_sun_sensor_boresight(values, second=True)
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.values", f"太阳敏感器安装法线须填写完整的三维单位向量。{exc}", "geometry"))
        try:
            _fusion_units(values)
        except (ValueError, TypeError) as exc:
            issues.append(ValidationIssue("error", "$.parameters.values", str(exc), "configuration"))
        if values.get("installed_star_trackers", 1) == 0 and values.get("attitude_sensor_combination") in ("star", "star_imu"):
            issues.append(ValidationIssue("error", "$.parameters.values.attitude_sensor_combination", "所选模式需要至少一台星敏感器。", "configuration"))
        if values.get("environment_profile", "simplified") != "spice_wmm" and (
            values.get("third_body_gravity", "profile_default") not in ("none", "profile_default")
            or values.get("earth_gravity_model", "legacy_j2_only") != "legacy_j2_only"
            or values.get("atmosphere_model", "none") != "none" or values.get("srp_model", "disabled") != "disabled"
            or values.get("magnetic_field_model", "wmm2025") != "wmm2025"
        ):
            issues.append(ValidationIssue("error", "$.parameters.values.environment_profile", "所选摄动或地磁模型需要星历环境（SPICE/WMM）。", "configuration"))
        if values.get("srp_model") == "cannonball" and any(values.get(key) is None for key in ("srp_reference_area_m2", "srp_coefficient_reflection")):
            issues.append(ValidationIssue("error", "$.parameters.values.srp_model", "等效球体光压需要填写参考面积和反射系数。", "configuration"))
        if not self.adcs_only:
            if "star_tracker_earth_occlusion_half_fov_deg" in values:
                angle = values["star_tracker_earth_occlusion_half_fov_deg"]
                if type(angle) not in (int, float) or not 0 <= angle <= 89:
                    issues.append(ValidationIssue("error", "$.parameters.values.star_tracker_earth_occlusion_half_fov_deg",
                        "must be a number within [0, 89] degrees", "range"))
            for thermal_node_name in ("battery", "payload"):
                field = f"initial_{thermal_node_name}_temp_k"
                if field not in values:
                    continue
                from subsystems.thermal.network_config import build_nominal_thermal_network_config

                node = build_nominal_thermal_network_config().nodes[thermal_node_name]
                try:
                    temperature = float(values[field])
                except (TypeError, ValueError, OverflowError):
                    temperature = math.nan
                if not node.min_temp_k <= temperature <= node.max_temp_k:
                    issues.append(ValidationIssue("error", f"$.parameters.values.{field}",
                        f"must be within [{node.min_temp_k}, {node.max_temp_k}] K", "range"))
            propulsion_enabled = bool(
                values.get("propulsion_enabled", values.get("enable_propulsion", False))
            ) or any(
                event.effect in {
                    "propulsion_thruster_ignition_failure",
                    "propulsion_burn_impulse_loss",
                }
                for event in parse_bsk_events(spec)
            )
            from sat_sim.nominal_schedule import schedule_rows
            for key in ("pulse_schedule", "mission_schedule"):
                try:
                    schedule_rows(values, key, duration_s, _sim_number(spec,"step_s",.2))
                    if key == "pulse_schedule" and values.get(key) and not propulsion_enabled:
                        raise ValueError("整星执行点火计划需启用推进分系统")
                except (TypeError, ValueError) as exc:
                    issues.append(ValidationIssue("error", "$.parameters.values."+key, str(exc), "schedule"))
            from components.fuel_tank.model import validate_residual_mass

            tank_capacity_kg = float(values.get("propulsion_tank_capacity_kg", 2.0))
            try:
                validate_residual_mass(values.get("tank_unusable_residual_kg", 0.), tank_capacity_kg)
            except ValueError as exc:
                issues.append(ValidationIssue("error", "$.parameters.values.tank_unusable_residual_kg", str(exc), "range"))
            if propulsion_enabled:
                from subsystems.propulsion.builder import installed_thruster_geometry
                try:
                    installed_thruster_geometry(values)
                except (TypeError, ValueError) as exc:
                    issues.append(ValidationIssue("error", "$.parameters.values", str(exc), "configuration"))
                burn_start_s = float(values.get("propulsion_burn_start_s", 30.0))
                burn_on_time_s = float(values.get("propulsion_burn_on_time_s", 4.0))
                initial_propellant_kg = float(values.get("propulsion_initial_propellant_kg", 1.0))
                min_burn_soc = float(values.get("propulsion_min_burn_soc", 0.30))
                if not values.get("pulse_schedule") and (burn_start_s < 0.0 or burn_start_s > duration_s):
                    issues.append(ValidationIssue("error", "$.parameters.values.propulsion_burn_start_s", "must be within simulation duration", "time"))
                if not values.get("pulse_schedule") and burn_on_time_s < 0.0:
                    issues.append(ValidationIssue("error", "$.parameters.values.propulsion_burn_on_time_s", "burn duration must be nonnegative", "range"))
                if not values.get("pulse_schedule") and (burn_start_s + burn_on_time_s > duration_s + 1.0e-12):
                    issues.append(ValidationIssue("warning", "$.parameters.values.propulsion_burn_on_time_s", "burn extends beyond simulation duration", "time"))
                if initial_propellant_kg < 0.0 or tank_capacity_kg <= 0.0 or initial_propellant_kg > tank_capacity_kg:
                    issues.append(ValidationIssue("error", "$.parameters.values.propulsion_initial_propellant_kg", "must be within [0, propulsion_tank_capacity_kg]", "range"))
                if not 0.0 <= min_burn_soc <= 1.0:
                    issues.append(ValidationIssue("error", "$.parameters.values.propulsion_min_burn_soc", "must be within [0, 1]", "range"))
                if burn_on_time_s < _sim_number(spec, "sample_s", 2.0):
                    issues.append(ValidationIssue("warning", "$.parameters.values.propulsion_burn_on_time_s", "burn is shorter than sample_s; thrust pulse may be absent from sampled trace although fuel use remains recorded", "observability"))
        supported = ADCS_NATIVE_EVENT_EFFECTS if self.adcs_only else WHOLE_NATIVE_EVENT_EFFECTS
        for index, event in enumerate(parse_bsk_events(spec)):
            try:
                validate_thruster_event(event, values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", f"$.events[{index}].parameters", str(exc), "installed_thruster"))
            try:
                validate_branch_trip(event)
            except ValueError as exc:
                issues.append(ValidationIssue("error", f"$.events[{index}].parameters.branch", str(exc), "installed_branch"))
            try:
                validate_sensor_event(event, values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", f"$.events[{index}].parameters.unit", str(exc), "installed_sensor"))
            try:
                validate_drive_event(event, values)
            except ValueError as exc:
                issues.append(ValidationIssue("error", f"$.events[{index}].parameters", str(exc), "installed_drive"))
            if event.effect not in supported:
                issues.append(ValidationIssue(
                    "error", f"$.events[{index}].effect",
                    f"effect {event.effect!r} is not migrated into this unified runtime", "event_effect",
                ))
            if event.start_s < 0.0:
                issues.append(ValidationIssue("error", f"$.events[{index}].start_s", "must be non-negative", "time"))
            if event.end_s is not None and event.end_s < event.start_s:
                issues.append(ValidationIssue("error", f"$.events[{index}].end_s", "must not precede start_s", "time"))
            if event.start_s > duration_s:
                issues.append(ValidationIssue("error", f"$.events[{index}].start_s", "must not exceed simulation duration", "time"))
            if event.effect in RW_COMMAND_EVENT_EFFECTS:
                axes = _reaction_wheel_axes(str(_parameter_values(spec).get("rw_configuration", "orthogonal_3")))
                try:
                    _validate_wheel_target(event, len(axes))
                except ValueError as exc:
                    issues.append(ValidationIssue("error", f"$.events[{index}].parameters.wheel_index", str(exc), "range"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        return UnifiedNativeRuntime(_config(spec, self.capability_id, self.adcs_only)).run()

    def generate_python(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> str:
        import json
        return (
            "# Auto-generated unified Basilisk runtime\n"
            f"from {self.__class__.__module__} import {self.__class__.__name__}\n\n"
            f"TASK_SPEC = {json.dumps(spec, ensure_ascii=False, indent=2)}\n\n"
            "if __name__ == '__main__':\n"
            f"    print({self.__class__.__name__}().run(TASK_SPEC).summary)\n"
        )

    def output_schema(self, capability: Mapping[str, Any] | None = None) -> dict[str, Any]:
        summary_fields = [
            "status",
            "runtime_truth_status",
            "official_module_count",
            "project_native_module_count",
            "external_or_proxy_module_count",
        ]
        trace_fields = [
            "time_s",
            "adcs.pointing_error_deg",
            "adcs.rw.speed_rad_s_*",
            "propulsion.*",
        ]
        if not self.adcs_only:
            summary_fields.extend([
                "resource_feedback_closure_status",
                "comm_dynamic_power_observed",
                "comm_power_model",
                "resource_feedback_bridge_health",
            ])
            trace_fields.extend([
                "eps.pdu.comm_enabled",
                "eps.loads.comm_power_w",
                "comm.active",
                "comm.tx_enabled",
                "comm.idle_enabled",
                "comm.attempted_rate_bps",
                "thermal.comm_heat_input_w",
            ])
        return {
            "summary": summary_fields,
            "trace_fields": trace_fields,
            "metadata": ["runtime_manifest", "model_source_boundary", "fault_environment"],
        }


class AdcsUnifiedNativeAdapter(_BaseUnifiedAdapter):
    capability_id = ADCS_UNIFIED_CAPABILITY_ID
    adcs_only = True


class WholeSpacecraftUnifiedNativeAdapter(_BaseUnifiedAdapter):
    capability_id = WHOLE_UNIFIED_CAPABILITY_ID
    adcs_only = False


__all__ = [
    "ADCS_UNIFIED_CAPABILITY_ID", "WHOLE_UNIFIED_CAPABILITY_ID",
    "AdcsUnifiedNativeAdapter", "WholeSpacecraftUnifiedNativeAdapter", "UnifiedNativeRuntime",
]
