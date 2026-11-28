# 用途：Compare sealed physical telemetry at common timestamps for weak catalog witnesses.
# 参数：scope、--keys
# 输出：对照结果及指定的验证记录
"""Compare sealed physical telemetry at common timestamps for weak catalog witnesses."""

import argparse
import csv
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from sat_sim.api import _read_telemetry
from sat_sim.form_schema import capability_form_schema
from sat_sim.run_bundle import execute_prepared_run, prepare_run
from sat_sim.unified_agent import normalize_form_task_spec

ECHO = {
    "net_power_w": "eps.battery.soc",
    "capacity_kg": "propulsion.fuel_tank.propellant_mass_kg",
    "capacity_bits": r"comm.(storage.stored_bits|data_queue.queue_bits)",
    "high_watermark": "label.storage_high_watermark",
    "dipole_limit_am2": "adcs.mtb.actual_dipole_am2_0",
    "max_speed_rad_s": "adcs.reaction_wheel.speed_rad_s_0",
    "max_rate_bps": "comm.transmitter.effective_rate_bps",
    "min_elevation_deg": "ground_station.has_access",
    "rw_max_torque_nm_2": "adcs.rw.actual_applied_torque_nm_2",
    "peak_gain_dbi": "comm.antenna.gain_dbi",
    "off_boresight_profile_deg": "comm.antenna.gain_dbi",
    "magnetic_field_t": "adcs.mtb.*torque",
    "generated_profile_bps": r"comm.(storage.stored_bits|data_queue.queue_bits)",
    "downlink_profile_bps": r"comm.(storage.stored_bits|data_queue.queue_bits)",
}
INPUT_CHANNELS = {
    "adcs.rw.effective_torque_ratio_1": "adcs.rw.actual_applied_torque_nm_1",
    "adcs.rw.effective_torque_ratio_2": "adcs.rw.actual_applied_torque_nm_2",
    "thermal.heat.internal_power_w": "thermal.node.bus_temp_c",
    "comm.link_budget.slant_range_m": "comm.link_budget.fspl_db",
    "payload.sensor.pointing_error_deg": "payload.sensor.quality_score",
    "payload.sensor.cloud_fraction": "payload.sensor.quality_score",
    "thermal.radiator.heat_load_w": "thermal.radiator.margin_w",
    "thermal.node.effective_tau_s": "thermal.node.temp_k",
    "thermal.node.effective_heat_gain_k_per_w": "thermal.node.temp_k",
    "thermal.node.power_w": "thermal.node.temp_k",
    "eps.battery.net_power_w": "eps.battery.soc",
    "propulsion.thruster.effective_thrust_n": "propulsion.thruster.cumulative_impulse_ns",
    "propulsion.thruster.effective_isp_s": "propulsion.thruster.cumulative_propellant_kg",
    "propulsion.thruster.on_time_s": "propulsion.thruster.cumulative_impulse_ns",
}


def run(model, values, timing):
    form = capability_form_schema(model, physics_backend=values.get("physics_backend"))[
        "default_form"
    ]
    form["simulation"].update(timing)
    form["parameters"]["values"].update(values)
    with TemporaryDirectory() as root:
        prepared = prepare_run(normalize_form_task_spec(form), output_root=root)
        executed = execute_prepared_run(
            prepared.bundle_root,
            expected_plan_sha256=prepared.execution_plan_sha256,
            hard_timeout=False,
            max_attempts=1,
        )
        if executed.run_record.status.value != "SUCCEEDED":
            raise ValueError(str(executed.run_record.attempts[-1].failure))
        data = _read_telemetry(Path(prepared.bundle_root), offset=0, limit=10000)
        assert len(data["rows"]) == data["total"]
        return {round(row["time_s"], 9): row for row in data["rows"]}


def conditions(row, profile):
    key = row["parameter"]
    ctx = json.loads(row["fixture"])
    left = dict(ctx.get("baseline", ctx))
    right = dict(ctx.get("trial", ctx))
    if key == "rw_geometry_mode":
        left = {"rw_configuration": "pyramid_4", "rw_mount_radius_m": 0.2}
    if key == "propulsion_thruster_count" and not row["model"].startswith("subsystem."):
        left.update(propulsion_burn_start_s=1.0, propulsion_burn_on_time_s=2.0)
        right.update(left)
    component = row["model"].split(".")[1]
    shared = {}
    if key == "atmosphere_model":
        shared.update(orbit_radius_m=6700000.0, drag_area_m2=8.0)
    if key == "installed_imus":
        right.update(second_imu_gyro_bias_rad_s_x=0.01)
    if key == "installed_star_trackers":
        right.update(second_star_tracker_noise_std_arcsec=500)
    if key == "installed_magnetometers":
        left.update(
            fusion_mag_units="first", attitude_sensor_combination="earth_magnetic"
        )
        right.update(
            fusion_mag_units="both",
            attitude_sensor_combination="earth_magnetic",
            second_magnetometer_bias_tesla_x=1e-6,
        )
    if key == "installed_sun_sensors":
        shared.update(
            attitude_sensor_combination="star",
            star_tracker_noise_std_arcsec=500,
            initial_pointing_error_deg=0,
            sun_sensor_normal_b_x=0.8,
            sun_sensor_normal_b_y=0.6,
            sun_sensor_normal_b_z=0.0,
        )
        left.update(fusion_css_units="first")
        right.update(
            fusion_css_units="both",
            second_sun_sensor_normal_b_x=0.6,
            second_sun_sensor_normal_b_y=0.0,
            second_sun_sensor_normal_b_z=0.8,
        )
    if key == "capacity_bits":
        shared.update(generated_bps=1e8, downlink_bps=0.0)
    if key == "high_watermark":
        shared.update(initial_stored_bits=19e6)
    if key == "dipole_limit_am2":
        shared.update(command_mode="direct_dipole", command_dipole_am2=[1.0, 0.0, 0.0])
    if key == "max_rate_bps":
        shared.update(requested_rate_bps=2e6)
    if key == "min_elevation_deg":
        shared.update(phase0_deg=10, max_range_m=1e8)
    if key == "downlink_profile_bps":
        shared.update(
            **{
                "initial_stored_bits"
                if component == "onboard_storage"
                else "initial_queue_bits": 10000
            }
        )
    if component == "mtb" and key == "magnetic_field_t":
        shared.update(command_dipole_am2=[0.0, 0.1, 0.0])
    left.update(shared)
    right.update(shared)
    timing = dict(step_s=0.2, sample_s=0.4, duration_s=6.0)
    if row["model"].startswith("component."):
        timing = dict(step_s=0.1, sample_s=0.1, duration_s=1.0)
        if component == "thruster":
            timing.update(step_s=0.01)
    if key.startswith("link_") or key == "downlink_packet_size_bits":
        left.update(link_pointing_loss_enabled=False, comm_max_pointing_error_deg=180.0)
        right.update(left)
        if key == "downlink_packet_size_bits":
            left["downlink_rate_bps"] = right["downlink_rate_bps"] = 1.5e6
        if key == "link_frequency_loss_enabled":
            left["downlink_receiver_frequency_hz"] = right[
                "downlink_receiver_frequency_hz"
            ] = 2.2005e9
    for settings, side in ((left, "baseline"), (right, "trial")):
        value = json.loads(row[side])
        if value is not None:
            settings[key] = value
        if profile:
            settings["physics_backend"] = profile
    if key == "min_elevation_deg":
        left[key] = 1.0
        right[key] = 65.0
    if key == "rw_max_torque_nm_2":
        right[key] = 1e-5
    if key == "max_speed_rad_s":
        left[key] = 1000.0
        right[key] = 100.005
    if key == "magnetic_field_t":
        right[key] = [4e-5, -1e-5, 3e-5]
    if component == "thruster":
        timing.update(step_s=0.01)
        if key == "on_time_profile_s":
            right[key] = [0.05, 0.0]
    if key == "slant_range_profile_m":
        right[key] = [1e6, 2e6]
    return left, right, timing


def quantity(model, key):
    if key == "magnetic_field_t" and "magnetometer" in model:
        return r"adcs.magnetometer.field_[xyz]"
    if key == "capacity_kg":
        return r"propulsion.fuel_tank.(pressure_pa|propellant_mass_kg)"
    if key in ECHO:
        return ECHO[key]
    component = model.split(".")[1]
    if key == "num_wheels":
        return r"adcs.reaction_wheel.(momentum_norm|.*energy)"
    if key == "physics_backend":
        return {
            "imu": r"adcs.imu.(gyro|accel)_[xyz]",
            "magnetometer": r"adcs.magnetometer.field",
            "reaction_wheel": r"adcs.reaction_wheel.(speed|momentum_norm)",
            "fuel_tank": r"propulsion.fuel_tank.propellant_mass",
            "thermal_node": r"thermal.node.temp",
            "star_tracker": r"adcs.star_tracker.sigma",
            "thruster": r"propulsion.thruster.cumulative_impulse",
        }[component]
    if key.startswith("rw_"):
        return r"adcs.rw.speed_rad_s_0"
    if key.startswith("imu_"):
        return r"adcs.sensor." + (
            "gyro_measured" if "gyro" in key else "accel_measured"
        )
    if key.startswith("propulsion"):
        return r"(orbit.velocity_m_s|propulsion.(thrust_force_n$|fuel_mass_kg|propellant_mass|total_thrust|.*impulse|.*remaining_mass))"
    if key.startswith("link_") or key == "downlink_receiver_frequency_hz":
        return r"comm.native_cnr"
    if key == "downlink_packet_size_bits":
        return r"comm.per$"
    if key == "magnetic_field_model":
        return r"adcs.magnetometer.tesla"
    if key.startswith("installed_"):
        return r"adcs.(sensor.gyro_measured_body|pointing_error|estimat)"
    if key == "active_attitude_actuator":
        return r"adcs.(body_rate|pointing_error)"
    return r"(orbit.(velocity_m_s|position_m)|adcs.sun_sensor.cosine_output)"


def compare(a, b, pattern):
    times = sorted(set(a) & set(b))
    candidates = []
    for field in sorted(set().union(*(a[t].keys() & b[t].keys() for t in times))):
        if not re.match(pattern, field):
            continue
        pairs = [
            (t, a[t][field], b[t][field])
            for t in times
            if all(
                isinstance(r[t].get(field), (int, float)) and math.isfinite(r[t][field])
                for r in (a, b)
            )
        ]
        if len(pairs) < 2:
            continue
        scale = max(max(abs(x), abs(y)) for _, x, y in pairs)
        delta = max(abs(x - y) for _, x, y in pairs)
        candidates.append((delta / max(scale, 1e-15), scale, field, pairs))
    ratio, _, field, pairs = max(candidates, default=(0, 0, "", []))
    return ratio, field, pairs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("scope")
    parser.add_argument("--keys", nargs="+")
    args = parser.parse_args()
    folder = Path("reports/parameter_effects")
    with (folder / (args.scope + ".csv")).open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if args.scope == "whole_spacecraft":
        with (folder / "receiver.csv").open(encoding="utf-8-sig") as f:
            rows.extend(csv.DictReader(f))
    failures = []
    suffix = ".selected.curves.csv" if args.keys else ".curves.csv"
    with (folder / (args.scope + suffix)).open(
        "w", encoding="utf-8-sig", newline=""
    ) as out:
        writer = csv.writer(out)
        writer.writerow(
            [
                "model",
                "parameter",
                "baseline_inputs",
                "trial_inputs",
                "time_s",
                "field",
                "baseline",
                "trial",
                "result",
            ]
        )
        cache = {}
        for row in rows:
            key = row["parameter"]
            if args.keys and key not in args.keys:
                continue
            if (
                key != "downlink_receiver_frequency_hz"
                and row["field"] not in INPUT_CHANNELS
                and key not in ECHO
                and row["result"] != "native_setting_verified"
                and (
                    row["result"] != "trace_changed"
                    or (row["before"] and row["after"] and row["field"] != "samples")
                )
            ):
                continue
            left, right, timing = conditions(
                row, "basilisk_native" if args.scope == "component_basilisk" else None
            )
            prefix = [
                row["model"],
                key,
                json.dumps(left, sort_keys=True),
                json.dumps(right, sort_keys=True),
            ]
            try:
                traces = []
                for values in (left, right):
                    tag = (row["model"], json.dumps([values, timing], sort_keys=True))
                    if tag not in cache:
                        cache[tag] = run(row["model"], values, timing)
                    traces.append(cache[tag])
                pattern = INPUT_CHANNELS.get(row["field"]) or quantity(
                    row["model"], key
                )
                ratio, field, pairs = compare(*traces, pattern)
                status = "curve_changed" if ratio > 1e-10 else "curve_equal"
                # Equivalent equations for these matched backend inputs may
                # give the same result. Native tank capacity is a fill bound.
                parity_case = key == "physics_backend" and row["model"].split(".")[1] in {
                    "fuel_tank", "imu", "magnetometer", "star_tracker", "thruster"
                }
                capacity_bound = args.scope == "component_basilisk" and key == "capacity_kg"
                if pairs and status == "curve_equal" and not (parity_case or capacity_bound):
                    failures.append(key)
                for t, x, y in pairs:
                    writer.writerow([*prefix, t, field, x, y, status])
                if not pairs:
                    failures.append(key)
                    writer.writerow([*prefix, "", "", "", "", "no_common_quantity"])
            except Exception as exc:
                failures.append(key)
                writer.writerow([*prefix, "", "", "", "", str(exc)])
            out.flush()
    if failures:
        raise SystemExit(f"No verified curve for {failures}")


if __name__ == "__main__":
    main()
