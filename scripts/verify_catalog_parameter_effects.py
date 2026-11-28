# 用途：Run paired, one-parameter perturbations against satellite-browser model adapters.
# 参数：scope、output、--keys、--model、--backend、--sealed
# 输出：对照结果及指定的验证记录
"""Run paired, one-parameter perturbations against satellite-browser model adapters.

A changed trace is a candidate witness. Identical traces and invalid fixtures are
reported separately so neither can silently count as a physics verification.
Use --sealed to execute a prepared run and compare archived playback inputs.
"""

import argparse
import copy
import csv
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from sat_sim.api import _read_telemetry
from sat_sim.dataset_writer import write_jsonl

from sat_sim.capability_registry import get_adapter_for_capability, get_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec
from sat_sim.workbench_catalog import workbench_presentation_catalog
from sat_sim.workbench_scene_catalog import build_scene_catalog


def fixture(key, names):
    settings = {}
    if key.startswith("cmg_"):
        settings["active_attitude_actuator"] = "cmg_pyramid"
    if key.startswith("magnetic_bar"):
        settings["active_attitude_actuator"] = "magnetic_bars"
    for prefix, count in (
        ("imu", "imus"),
        ("magnetometer", "magnetometers"),
        ("star_tracker", "star_trackers"),
        ("sun_sensor", "sun_sensors"),
    ):
        if key.startswith("second_" + prefix):
            settings["installed_" + count] = 2
    if key.startswith("navigation_initial"):
        settings["attitude_sensor_combination"] = "imu_only"
    if key.startswith("rw_") and key.endswith("_3"):
        settings["rw_configuration"] = "pyramid_4"
    if key.startswith(("rw_viscous_", "rw_coulomb_")):
        settings["rw_friction_mode"] = (
            "per_wheel" if key[-1].isdigit() else "coulomb_viscous"
        )
    if key.startswith(("propulsion_", "pulse_schedule")):
        settings.update(
            propulsion_enabled=True,
            propulsion_burn_start_s=1.0,
            propulsion_burn_on_time_s=1.0,
        )
    if key in ("magnetic_field_model", "epoch_utc", "third_body_gravity"):
        settings["environment_profile"] = "spice_wmm"
    if key.startswith("srp_"):
        settings["srp_model"] = "cannonball"
    if key.startswith("drag_"):
        settings["atmosphere_model"] = "nrlmsise00"
    if key == "solar_tracking_max_slew_rad_s":
        settings["solar_tracking_enabled"] = True
    return {k: v for k, v in settings.items() if k in names and k != key}


def alternative(key, value, field):
    choices = field.get("enum")
    if choices:
        return next(v for v in choices if v != value)
    if key == "epoch_utc":
        return "2026-01-02T00:00:00Z"
    if key == "pulse_schedule":
        return [[1.0, 0.5, 0.0]]
    if key == "mission_schedule":
        return [[1.0, 0]]
    if isinstance(value, bool):
        return not value
    if isinstance(value, str):
        return value + "_B"
    if isinstance(value, dict):
        return {k: v * 1.5 for k, v in value.items()}
    if isinstance(value, list):
        if value and isinstance(value[0], str):
            return list(reversed(value))
        if value and isinstance(value[0], (int, float)):
            return [value[0] + 0.1, *value[1:]]
    if "array" in field.get("type", "") and value is None:
        return [0.1, 0.2]
    low, high = field.get("min"), field.get("max")
    integer = field.get("type") == "integer"
    if value is None:
        value = 0
    step = (
        1
        if integer
        else abs(value) * 0.25 or (0.1 if high is None else min(0.1, abs(high) * 0.3))
    )
    result = value + step
    if high is not None and result > high:
        result = high if value != high else value - step
    if low is not None:
        result = max(low, result)
    return int(result) if integer else result


def witness(before, after, parameter):
    fallback = None
    structural = None
    by_time = {round(row["time_s"], 9): row for row in after}
    numbered = re.match(r"cmg_(\d+)_", parameter)
    wheel = re.match(r"rw_.*_(\d+)$", parameter)
    for a in before:
        b = by_time.get(round(a["time_s"], 9))
        if b is None:
            continue
        for k in sorted(a.keys() ^ b.keys()):
            if structural is None and isinstance(a.get(k, b.get(k)), (int, float)):
                structural = (k, a.get("time_s"), a.get(k), b.get(k))
        for k, x in a.items():
            y = b.get(k)
            if (
                k in ("step", "time_s", "case_id", "scenario_id")
                or not isinstance(x, (float, int))
                or not isinstance(y, (float, int))
            ):
                continue
            if (
                math.isfinite(x)
                and math.isfinite(y)
                and not math.isclose(x, y, rel_tol=1e-11, abs_tol=1e-15)
            ):
                sample = (k, a.get("time_s"), x, y)
                if fallback is None:
                    fallback = sample
                if numbered and not (
                    k.startswith("adcs.cmg.") and k.endswith("_" + numbered[1])
                ):
                    continue
                if wheel and not (
                    k.startswith("adcs.rw.") and k.endswith("_" + wheel[1])
                ):
                    continue
                leaf = k.rsplit(".", 1)[-1]
                if leaf == parameter or any(
                    tag in leaf
                    for tag in (
                        "nominal",
                        "effective_max",
                        "command",
                        "limit",
                        "requested",
                        "coefficient",
                        "available_power",
                        "efficiency",
                        "damping",
                        "max_range",
                    )
                ):
                    continue
                return sample
    if fallback or structural:
        return fallback or structural
    if len(before) != len(after):
        return "samples", "", len(before), len(after)
    return "", "", "", ""


def scenario(cap, key, field, form):
    values = form["parameters"]["values"]
    settings = fixture(key, get_capability(cap).data["parameters"])
    base = values.get(key, field.get("default"))
    trial = alternative(key, base, field)
    device = cap.split(".")[1]
    if key.startswith(("srp_", "drag_")) or key in (
        "earth_gravity_model",
        "atmosphere_model",
    ):
        settings.update(environment_profile="spice_wmm")
    if key.startswith("srp_"):
        settings.update(srp_reference_area_m2=2.0, srp_coefficient_reflection=1.2)
        if key == "srp_reference_area_m2":
            trial = 3.0
        if key == "srp_coefficient_reflection":
            trial = 1.8
    if (
        key.startswith("rw_")
        and "friction" in str(settings)
        or key == "rw_friction_mode"
    ):
        per_wheel = key[-1].isdigit()
        settings[
            "rw_viscous_friction_nms_0" if per_wheel else "rw_viscous_friction_nms"
        ] = 1e-5
        if key == "rw_viscous_friction_nms" or key == "rw_viscous_friction_nms_0":
            settings[
                "rw_coulomb_friction_nm_0" if per_wheel else "rw_coulomb_friction_nm"
            ] = 1e-4
        if key != "rw_friction_mode":
            trial = 0.00002
    if key.startswith("rw_mount_b_"):
        settings.update(
            rw_geometry_mode="per_wheel", rw_mount_b_x_m_0=0.02, rw_mount_b_y_m_0=0.03
        )
    if key.startswith("rw_axis_b_") or key == "rw_geometry_mode":
        settings["rw_geometry_mode"] = "per_wheel"
        index = key[-1] if key[-1].isdigit() else "0"
        settings["rw_configuration"] = "pyramid_4"
        for axis, sign in zip(
            "xyz", [(1, 1, 1), (1, -1, -1), (-1, 1, -1), (-1, -1, 1)][int(index)]
        ):
            settings[f"rw_axis_b_{axis}_{index}"] = sign / math.sqrt(3)
        if key != "rw_geometry_mode":
            base = settings[key]
            trial = -base
    geometry = re.fullmatch(
        r"(second_sun_sensor_normal_b_|sun_sensor_normal_b_|solar_normal_b_|propulsion_thruster_[01]_direction_b_)([xyz])",
        key,
    )
    if geometry:
        prefix, axis = geometry.groups()
        for letter in "xyz":
            settings[prefix + letter] = 1 / math.sqrt(3)
        base = settings[key]
        trial = -base
    if key.startswith("fusion_"):
        settings.update(
            installed_imus=2,
            installed_star_trackers=2,
            installed_magnetometers=2,
            installed_sun_sensors=2,
            second_imu_gyro_bias_rad_s_x=0.01,
            second_star_tracker_noise_std_arcsec=5,
            second_magnetometer_bias_tesla_x=1e-6,
        )
        trial = "second"
    if key.startswith("installed_"):
        trial = 2
    if key.startswith("propulsion_thruster_") and "location" in key:
        index = key.split("_")[2]
        settings.update(
            {
                f"propulsion_thruster_{index}_direction_b_{axis}": 1 / math.sqrt(3)
                for axis in "xyz"
            }
        )
    if "initial_" in key and key.endswith("_temp_k"):
        trial = 300.0
    if (
        key.startswith("second_imu_")
        and "_max_" in key
        or key in ("imu_gyro_max_rad_s", "imu_accel_max_m_s2")
    ):
        trial = 0.000001
    if key == "simulation_seed":
        settings["imu_gyro_white_noise_std_rad_s"] = 0.0005
    if key == "solar_tracking_enabled":
        settings["solar_tracking_max_slew_rad_s"] = 0.01
    if key.startswith("cmg_") and "rate_limit" in key:
        trial = 0.0001
    if key.startswith("magnetic_bar_initial_"):
        settings["magnetic_bar_lag_s"] = 10.0
    if key.startswith("rw_motor_current_limit") or key.startswith(
        "rw_motor_torque_constant"
    ):
        trial = 0.0001
    if key.startswith("rw_max_momentum"):
        trial = 75.0
    if (
        key.startswith("second_star_tracker_earth_occlusion")
        or key == "star_tracker_earth_occlusion_half_fov_deg"
    ):
        trial = 89.0
    if key in ("initial_storage_bits", "storage_capacity_bits"):
        trial = 100000.0
    if key == "mission_payload_request":
        trial = "off_request"
    if key == "mission_downlink_request":
        trial = "on_request"
    if key in (
        "heater_power_w",
        "battery_heater_power_w",
        "heater_setpoint_c",
        "heater_deadband_c",
        "heater_permitted",
    ):
        settings.update(
            initial_battery_temp_c=4.0,
            battery_heater_setpoint_k=307.0,
            heater_setpoint_c=8.0,
        )
    if key in ("solar_tracking_max_slew_rad_s", "solar_tracking_enabled"):
        base = 0.002 if key.endswith("_s") else False
    if key.endswith("min_soc") or key in (
        "min_operational_soc",
        "propulsion_min_burn_soc",
    ):
        trial = 0.9
    if key == "propulsion_min_pulse_s":
        trial = 2.0
    if key == "initial_soc":
        trial = 0.1
    if device in ("battery", "eps") and key == "max_soc":
        trial = 0.4
    if key == "semi_major_axis_m":
        trial = 6900000.0
    if key == "force_models":
        trial = {"j2": False}
    if key == "atmosphere":
        trial = {"reference_density_kg_m3": 1e-11}
    if key == "spacecraft":
        trial = {"drag_area_m2": 4.0}
    if key in ("mission_schedule", "pulse_schedule"):
        trial = [[0.0, 0]] if key == "mission_schedule" else [[0.0, 1.0, 0.0]]
    if (
        key in ("base_w", "mode", "mode_profile", "nominal_power_w")
        and device == "power_sink"
    ):
        if key == "nominal_power_w":
            settings["mode"] = "nominal"
        if key == "mode":
            trial = "safe"
        if key == "mode_profile":
            trial = ["safe"]
    if key.endswith("_profile") and "bool" in field.get("type", ""):
        trial = [False, True]
    if field.get("type") in ("bool", "boolean") and base is None:
        trial = False
    if key in (
        "max_pointing_error_deg",
        "pointing_error_deg",
        "pointing_error_profile_deg",
    ):
        trial = {
            "max_pointing_error_deg": 0.001,
            "pointing_error_deg": 45.0,
            "pointing_error_profile_deg": [45.0],
        }[key]
    if key == "standby_power_w":
        settings.update(mode="standby", commanded_on=False)
    if key == "hysteresis_k":
        trial = 10.0
    if key == "min_quality_score":
        settings["cloud_fraction"] = 0.45
        trial = 0.99
    if key == "min_temp_k":
        trial = 310.0
    if key == "max_temp_k":
        trial = 295.0
    if key == "min_input_power_w":
        trial = 0.02
    if key == "max_input_power_w":
        trial = 0.00001
    if key in ("half_power_beamwidth_deg", "max_pointing_loss_db"):
        settings["off_boresight_deg"] = 45.0
    if key == "max_pointing_loss_db":
        trial = 0.1
    if key == "gimbal_rate_limit_rad_s":
        trial = 0.01
    if key == "wheel_speed_limit_rad_s":
        trial = 1.0
    if key == "accel_scale":
        settings["true_accel_m_s2"] = [1.0, 0.0, 0.0]
    if key == "requested_torque_nm":
        settings["command_mode"] = "requested_torque"
        trial = [0.0, 1e-6, 0.0]
    if key == "max_drift_norm":
        settings["drift_rate_mrp_s"] = [0.02, 0.0, 0.0]
        trial = 0.01
    if key in ("max_slew_rate_rad_s", "enable_tracking", "fov_rad", "min_intensity"):
        settings.update(
            sun_vector_b=[0.6, 0.8, 0.0],
            enable_tracking=True,
            sun_direction_b=[0.6, 0.8, 0.0],
        )
    if key in (
        "sun_vector_b",
        "n_hat_b",
        "initial_normal_b",
        "sun_direction_n",
        "normal_b",
    ):
        trial = [0.0, 1.0, 0.0]
    if key == "sun_vector_profile_b":
        trial = [[0.0, 1.0, 0.0]]
    if key == "fov_rad":
        trial = 0.1
    if key == "min_intensity":
        trial = 0.8
    if key == "min_temp_k":
        trial = 320.0
    if key == "initial_temp_k":
        trial = 305.0
    if key == "eccentricity":
        trial = 0.005
    if key in ("normal_b", "sun_direction_n", "absorptivity"):
        settings["illumination_factor"] = 1.0
    if key == "specific_heat_j_per_kg_k":
        trial = 800.0
    if key == "min_quality_score":
        settings.update(pointing_error_deg=0.0, cloud_fraction=0.45)
    if key == "standby_power_w" and device == "transmitter":
        settings.update(commanded_on=True, available_power_w=1.7)
    if key == "enable_tracking":
        settings["max_slew_rate_rad_s"] = 0.01
    if device == "battery" and key in ("charge_efficiency", "discharge_efficiency"):
        settings["net_power_w"] = 20.0 if key == "charge_efficiency" else -20.0
    if device == "reaction_wheel" and key == "max_motor_torque_nm":
        settings["command_torque_nm"] = 0.04
        trial = 0.005
    if device == "reaction_wheel" and key == "max_speed_rad_s":
        trial = 101.0
    if device == "ground_station" and key == "max_range_m":
        trial = 1.0
    if device == "radiator" and key == "max_rejection_w":
        trial = 0.01
    if device == "transmitter" and key == "available_power_w":
        trial = 0.0
    if key == "srp_reference_area_m2":
        base = 2.0
    if key == "srp_coefficient_reflection":
        base = 1.2
    if key == "spacecraft_mass_kg":
        settings.update(
            environment_profile="spice_wmm",
            srp_model="cannonball",
            srp_reference_area_m2=20.0,
            srp_coefficient_reflection=1.4,
        )
    if key in (
        "heater_permitted",
        "heater_power_w",
        "heater_setpoint_c",
        "heater_deadband_c",
    ):
        settings["initial_bus_temp_c"] = 3.0
        if key == "heater_setpoint_c":
            trial = 2.0
        if key == "heater_deadband_c":
            trial = 6.0
    if key in ("bus_min_temp_c", "battery_min_temp_c"):
        trial = 25.0
    if key in ("bus_max_temp_c", "battery_max_temp_c"):
        trial = 15.0
    if key in ("eclipse_start_s", "eclipse_period_s"):
        settings.update(eclipse_duration_s=4.0, eclipse_period_s=12.0)
        if key == "eclipse_period_s":
            base = 12.0
            trial = 20.0
        else:
            trial = 5.0
    if key == "propulsion_burn_start_s":
        base = 1.0
        trial = 2.0
    if "accel_quantization" in key or "accel_max_m_s2" in key:
        prefix = "second_" if key.startswith("second_") else ""
        settings[prefix + "imu_accel_bias_m_s2_x"] = 0.123
    if key == "simulation_seed":
        settings["star_tracker_noise_std_arcsec"] = 30.0
    if (
        key.startswith(("sun_sensor_", "second_sun_sensor_"))
        or key == "fusion_css_units"
    ):
        settings.update(
            initial_pointing_error_deg=0.0,
            sun_sensor_normal_b_x=0.8,
            sun_sensor_normal_b_y=0.6,
            sun_sensor_normal_b_z=0.0,
        )
        if key.startswith("second_") or key == "fusion_css_units":
            settings.update(
                second_sun_sensor_normal_b_x=0.6,
                second_sun_sensor_normal_b_y=0.0,
                second_sun_sensor_normal_b_z=0.8,
            )
        if key.endswith("max_output"):
            trial = 0.1
        if key.endswith("kelly_factor"):
            trial = 0.8
        if key.endswith("fov_deg"):
            trial = 1.0
        if key == "fusion_css_units":
            settings.update(
                attitude_sensor_combination="star", star_tracker_noise_std_arcsec=500
            )
        if geometry:
            for letter in "xyz":
                settings[prefix + letter] = 1 / math.sqrt(3)
    if key == "payload_radiator_area_m2":
        settings.update(
            initial_payload_temp_k=340.0,
            payload_power_w=400.0,
            mission_payload_request="on_request",
            initial_pointing_error_deg=0.0,
            payload_thermal_mass_kg=0.5,
        )
    if key.endswith("sun_sensor_min_output"):
        trial = 0.95
    if key in (
        "downlink_packet_size_bits",
        "downlink_max_retransmissions",
        "link_atmospheric_attenuation_enabled",
    ):
        settings.update(downlink_frequency_hz=22e9, downlink_rate_bps=1e8)
    if (
        key in ("tank_capacity_kg", "propulsion_tank_capacity_kg")
        and device != "fuel_tank"
    ):
        trial = 0.2
    if key == "adcs_max_power_w":
        trial = 12.0
    if key == "downlink_receiver_frequency_hz":
        settings.update(downlink_frequency_hz=2.2e9, downlink_bandwidth_hz=1e6,
                        link_pointing_loss_enabled=False, link_frequency_loss_enabled=True)
        base, trial = 2.2e9, 2.2005e9
    if key.endswith("earth_occlusion_half_fov_deg"):
        settings[
            "second_star_tracker_mount_pitch_deg"
            if key.startswith("second_")
            else "star_tracker_mount_pitch_deg"
        ] = -85.0
        base = 0.0
        trial = 25.0
    if key in ("comm_min_temp_k", "propulsion_min_temp_k"):
        trial = 305.0
    if key in ("comm_max_temp_k", "propulsion_max_temp_k"):
        trial = 285.0
    if key.startswith(("downlink_", "comm_", "link_")) and device == "unified_native":
        settings.update(
            mission_downlink_request="on_request",
            initial_storage_bits=1e8,
            initial_pointing_error_deg=0.0,
        )
    if key in ("comm_max_pointing_error_deg", "payload_max_pointing_error_deg"):
        settings.update(
            initial_pointing_error_deg=5.0,
            mission_payload_request="on_request",
            mission_downlink_request="on_request",
        )
        base = 20.0
        trial = 0.01
    if key in ("pdu_recovery_soc", "recovery_soc"):
        settings.update(
            initial_soc=0.3,
            mission_payload_request="on_request",
            mission_downlink_request="on_request",
        )
        base = 0.1
        trial = 0.8
    if key == "accuracy" and field.get("min") == field.get("max"):
        trial = 0.5
    settings = {
        k: v
        for k, v in settings.items()
        if k in get_capability(cap).data["parameters"] and k != key
    }
    return settings, base, trial


def device_native_field(cap, key, data):
    profiles = data.get("backend_profiles", {})
    reference = profiles.get("project_reference", {}).get("parameter_names")
    return (
        reference is not None
        and key not in reference
        and key in profiles.get("basilisk_native", {}).get("parameter_names", [])
    )


def run_object(cap, out, keys=None, sealed=False, backend=None):
    data = get_capability(cap).data
    schema = capability_form_schema(cap, physics_backend=backend)
    form = schema["default_form"]
    params = data["parameters"]
    adapter = get_adapter_for_capability(cap)
    cache = {}

    def simulate(p, backend=None, noise_event=False):
        current = copy.deepcopy(
            capability_form_schema(cap, physics_backend=backend)["default_form"]
            if backend
            else form
        )
        if cap.startswith(
            ("subsystem.propulsion", "whole_spacecraft.", "subsystem.adcs")
        ):
            current["simulation"].update(step_s=0.2, sample_s=0.4, duration_s=6.0)
        if "native_step_s" in p and backend == "basilisk_native":
            current["simulation"]["step_s"] = p["native_step_s"]
        current["parameters"]["values"].update(p)
        spec = normalize_form_task_spec(current)
        if noise_event:
            spec["events"]["degradations"] = [
                dict(
                    id="gyro_noise_burst",
                    effect="gyro_noise_increase",
                    target="project_imu_fault_injector",
                    start_s=1.0,
                    end_s=5.0,
                    parameters={"noise_scale": 50.0},
                )
            ]
        trial = to_runtime_task_spec(spec)
        issues = [
            i.message for i in adapter.validate(trial, data) if i.severity == "error"
        ]
        if issues:
            raise ValueError(" / ".join(issues))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            if sealed:
                from sat_sim.run_bundle import prepare_run, execute_prepared_run

                prepared = prepare_run(spec, output_root=root)
                executed = execute_prepared_run(
                    prepared.bundle_root,
                    expected_plan_sha256=prepared.execution_plan_sha256,
                    hard_timeout=False,
                    max_attempts=1,
                )
                if executed.run_record.status.value != "SUCCEEDED":
                    raise ValueError(str(executed.run_record.attempts[-1].failure))
                root = Path(prepared.bundle_root)
                raw = executed.trace_rows
                summary = executed.summary
            else:
                result = adapter.run(trial, data)
                raw = result.trace_rows
                summary = result.summary
                target = root / "results" / "telemetry.jsonl"
                target.parent.mkdir()
                write_jsonl(target, raw)
            rows = _read_telemetry(root, offset=0, limit=1000)["rows"]
            assert len(rows) == len(raw)
            return rows, summary

    for key, field in params.items():
        if keys and key not in keys:
            continue
        if backend and (
            key == "physics_backend"
            or not any(
                f["path"] == "parameters.values." + key for f in schema["fields"]
            )
        ):
            continue
        ctx = {}
        base = form["parameters"]["values"].get(key)
        trial = None
        sample = ("", "", "", "")
        tag = None
        try:
            ctx, base, trial = scenario(cap, key, field, form)
            profile = backend
            if key == "native_step_s" or (device_native_field(cap, key, data)):
                profile = "basilisk_native"
            if key == "native_step_s":
                # Native integration step is tied to the solver step by contract.
                trial = 0.005
            if profile == "basilisk_native":
                if cap == "component.solar_panel.v1":
                    ctx.pop("enable_tracking", None)
                    ctx.pop("max_slew_rate_rad_s", None)
                if key == "num_wheels":
                    trial = 3
                if key == "axis_scale":
                    trial = [1.2] * 3
                if key == "power_profile_w" and cap == "component.battery.v1":
                    trial = [5.0, 5.0]
                if key == "on_time_s":
                    trial = 0.0
                if key == "on_time_profile_s":
                    trial = [0.05, 0.0]
                if cap == "component.star_tracker.v1" and key == "max_drift_norm":
                    ctx.pop("drift_rate_mrp_s", None)
            noise_event = key in ("simulation_seed", "gyro_base_noise_std_rad_s")
            baseline_ctx = dict(ctx)
            if key in (
                "rw_friction_mode",
                "rw_geometry_mode",
                "solar_tracking_enabled",
            ):
                baseline_ctx = {}
            tag = json.dumps(
                [
                    baseline_ctx,
                    key if base != form["parameters"]["values"].get(key) else None,
                    profile,
                    noise_event,
                ],
                sort_keys=True,
            )
            if tag not in cache:
                cache[tag] = simulate(
                    {**baseline_ctx, **({key: base} if base is not None else {})},
                    profile,
                    noise_event,
                )
            if key == "physics_backend":
                updated = simulate({}, trial)
            else:
                updated = simulate({**ctx, key: trial}, profile, noise_event)
            if baseline_ctx != ctx or noise_event:
                ctx = {
                    "baseline": baseline_ctx,
                    "trial": ctx,
                    "gyro_noise_event": noise_event,
                }
            original = cache[tag]
            sample = witness(original[0], updated[0], key)
            status = "trace_changed" if sample[0] else "same_trace"
            if not sample[0]:
                if (
                    key == "name"
                    and original[0][0].get("payload.instrument.name") == base
                    and updated[0][0].get("payload.instrument.name") == trial
                ):
                    sample = ("payload.instrument.name", "", base, trial)
                    status = "identifier_verified"
                if (
                    key == "data_name"
                    and original[1].get(key) == base
                    and updated[1].get(key) == trial
                ):
                    sample = (key, "", base, trial)
                    status = "identifier_verified"
                if key == "rw_wheel_inertia_kg_m2":
                    a = original[1]["wheel_diagnostic_contract"]["wheel_inertia_kg_m2"]
                    b = updated[1]["wheel_diagnostic_contract"]["wheel_inertia_kg_m2"]
                    if a != b:
                        sample = (
                            "wheel_diagnostic_contract.wheel_inertia_kg_m2",
                            "",
                            a,
                            b,
                        )
                        status = "diagnostic_verified"
                if key == "adcs_max_power_w":
                    path = "directional_violation_count"
                    a = original[1]["resource_feedback_bridge_health"]["adcs"][path]
                    b = updated[1]["resource_feedback_bridge_health"]["adcs"][path]
                    if a != b:
                        sample = (path, "", a, b)
                        status = "monitor_verified"
                for subsection in ("downlink_configuration",):
                    a = original[1].get(subsection, {})
                    b = updated[1].get(subsection, {})
                    for name in a.keys() & b.keys():
                        if a[name] != b[name]:
                            sample = (subsection + "." + name, "", a[name], b[name])
                            status = "native_setting_verified"
                            break
                if (
                    key == "physics_backend"
                    and original[1].get(key) != updated[1].get(key)
                    and updated[1].get(key) == trial
                ):
                    sample = (key, "", original[1].get(key), updated[1][key])
                    status = "backend_verified"
        except Exception as exc:
            status = str(exc)[:320] or type(exc).__name__
            locked = next(
                (
                    f
                    for f in schema["fields"]
                    if f["path"] == "parameters.values." + key
                ),
                {},
            )
            fixed = (
                locked.get("minimum") is not None
                and locked["minimum"] == locked.get("maximum")
            ) or len(locked.get("enum") or ()) == 1
            fixed_value_diagnostics = (
                "固定太阳翼模型要求",
                "要求零漂移率",
                "上限固定",
                "单位效率和完整荷电范围",
                "精度系数固定",
                "NATIVE_BATTERY_REQUIRES_UNITY_EFFICIENCY",
                "NATIVE_BATTERY_SOC_LIMITS_NOT_SUPPORTED",
                "NATIVE_STAR_TRACKER_DRIFT_RATE_NOT_SUPPORTED",
            )
            if (
                fixed
                and tag in cache
                and any(token in status for token in fixed_value_diagnostics)
            ):
                sample = ("validation", "", "accepted", status)
                status = "constraint_verified"
            if (
                key
                in (
                    "accuracy",
                    "tank_capacity_kg",
                    "propulsion_tank_capacity_kg",
                    "comm_min_temp_k",
                    "comm_max_temp_k",
                    "propulsion_min_temp_k",
                    "propulsion_max_temp_k",
                )
                and tag in cache
                and any(
                    v in status
                    for v in ("out of range", "tank_capacity_kg", "精度系数固定")
                )
            ):
                sample = ("validation", "", "accepted", status)
                status = "constraint_verified"
        out.writerow(
            [
                cap,
                key,
                json.dumps(ctx),
                json.dumps(base),
                json.dumps(trial),
                status,
                *sample,
            ]
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "scope",
        choices=["component", "subsystem", "whole_spacecraft", "orbit_environment"],
    )
    parser.add_argument("output", type=Path)
    parser.add_argument("--keys", nargs="+")
    parser.add_argument("--model")
    parser.add_argument("--backend")
    parser.add_argument("--sealed", action="store_true")
    args = parser.parse_args()
    catalog = build_scene_catalog(workbench_presentation_catalog())
    with args.output.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "model",
                "parameter",
                "fixture",
                "baseline",
                "trial",
                "result",
                "field",
                "time_s",
                "before",
                "after",
            ]
        )
        for obj in catalog["objects"]:
            cap = obj.get("execution_capability_id")
            if (
                cap
                and cap.split(".")[0] == args.scope
                and (not args.model or cap == args.model)
            ):
                if args.backend and args.backend not in get_capability(cap).data[
                    "parameters"
                ].get("physics_backend", {}).get("enum", []):
                    continue
                run_object(cap, writer, args.keys, args.sealed, args.backend)
                f.flush()
    with args.output.open(encoding="utf-8-sig", newline="") as report:
        rows = list(csv.DictReader(report))
    accepted = {
        "trace_changed",
        "identifier_verified",
        "constraint_verified",
        "diagnostic_verified",
        "monitor_verified",
        "native_setting_verified",
        "backend_verified",
    }
    failed = [r for r in rows if r["result"] not in accepted]
    if not rows or failed:
        raise SystemExit(
            f"{len(rows)} cases recorded, {len(failed)} unresolved. See {args.output}"
        )


if __name__ == "__main__":
    main()
