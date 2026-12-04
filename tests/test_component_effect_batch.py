from __future__ import annotations

import math

import pytest

from sat_sim.capability_registry import get_adapter_for_capability, get_capability

CASES = (
    ("component.data_queue.v1", "data_queue", "read_stall", "throughput_decay", "comm.data_queue.downlink_bps", "lower"),
    ("component.heater.v1", "heater", "stuck_off", "heating_efficiency_decay", "thermal.heater.power_w", "lower"),
    ("component.link_budget.v1", "link_budget", "jamming", "margin_erosion", "comm.link_budget.effective_rate_bps", "lower"),
    ("component.onboard_storage.v1", "onboard_storage", "bad_block", "capacity_loss", "comm.storage.effective_capacity_bits", "lower"),
    ("component.payload.v1", "payload", "instrument_off", "sensitivity_decay", "payload.instrument.generated_bps", "lower"),
    ("component.payload_sensor.v1", "payload_sensor", "pixel_dropout", "responsivity_decay", "payload.sensor.effective_data_rate_bps", "lower"),
    ("component.power_sink.v1", "power_sink", "overload", "load_drift", "eps.power_sink.demand_w", "higher"),
    ("component.thermal_node.v1", "thermal_node", "thermal_runaway", "thermal_resistance_growth", "thermal.node.temp_k", "higher"),
)


def _spec(capability_id: str, target: str, mode: str, kind: str | None = None, effect: str | None = None) -> dict:
    modifiers: dict[str, list[dict]] = {}
    if kind and effect:
        modifiers[kind] = [{
            "modifier_type": effect,
            "start_s": 2.0,
            "duration_s": 6.0,
            "severity": 0.8,
            "parameters": {"rate_per_s": 0.2, "max_fraction": 0.8},
        }]
    return {
        "task_id": f"{target}_{mode}",
        "task_type": "component",
        "capability_id": capability_id,
        "target": {"level": "component", "name": target, "mode": mode},
        "simulation": {"duration_s": 10.0, "sample_s": 1.0},
        "parameters": {
            "generated_bps": 1000.0,
            "downlink_bps": 500.0,
            "node_temp_k": 280.0,
            "power_w": 10.0,
        },
        "modifiers": modifiers,
    }


def test_first_effect_batch_has_windowed_fault_and_degradation_physics() -> None:
    for capability_id, target, fault, degradation, field, direction in CASES:
        adapter = get_adapter_for_capability(capability_id)
        contract = get_capability(capability_id)
        nominal = adapter.run(_spec(capability_id, target, "nominal"), contract.data)
        fault_spec = _spec(capability_id, target, "fault", "faults", fault)
        degradation_spec = _spec(capability_id, target, "degradation", "degradations", degradation)
        assert not [issue for issue in adapter.validate(fault_spec, contract.data) if issue.severity == "error"]
        assert not [issue for issue in adapter.validate(degradation_spec, contract.data) if issue.severity == "error"]
        fault_result = adapter.run(fault_spec, contract.data)
        degradation_result = adapter.run(degradation_spec, contract.data)

        nominal_active = next(row for row in nominal.trace_rows if row["time_s"] == 6.0)
        fault_active = next(row for row in fault_result.trace_rows if row["time_s"] == 6.0)
        degradation_active = next(row for row in degradation_result.trace_rows if row["time_s"] == 6.0)
        assert fault_active["label.fault_active"] is True
        assert degradation_active["label.degradation_active"] is True
        assert next(row for row in fault_result.trace_rows if row["time_s"] == 0.0)["label.fault_active"] is False
        assert next(row for row in fault_result.trace_rows if row["time_s"] == 10.0)["label.fault_active"] is False
        assert all(
            math.isfinite(float(row[field]))
            for row in (*nominal.trace_rows, *fault_result.trace_rows, *degradation_result.trace_rows)
        )
        if direction == "lower":
            assert float(fault_active[field]) < float(nominal_active[field]), (capability_id, field)
            assert float(degradation_active[field]) < float(nominal_active[field]), (capability_id, field)
        else:
            assert float(fault_active[field]) > float(nominal_active[field]), (capability_id, field)
            assert float(degradation_active[field]) > float(nominal_active[field]), (capability_id, field)


def test_first_effect_batch_rejects_unknown_effects() -> None:
    for capability_id, target, *_ in CASES:
        adapter = get_adapter_for_capability(capability_id)
        spec = _spec(capability_id, target, "fault", "faults", "invented_effect")
        issues = adapter.validate(spec, get_capability(capability_id).data)
        assert any(issue.severity == "error" and "unsupported" in issue.message for issue in issues)


def test_thermal_fault_between_recorded_frames_still_changes_the_heat_balance() -> None:
    capability = "component.thermal_node.v1"
    adapter = get_adapter_for_capability(capability)
    spec = _spec(capability, "thermal_node", "fault", "faults", "thermal_runaway")
    spec["parameters"].update(ambient_k=300.0, initial_temp_k=300.0, tau_s=10.0)
    spec["modifiers"]["faults"][0].update(start_s=0.25, duration_s=0.5, severity=0.5)

    rows = adapter.run(spec).trace_rows

    assert rows[1]["thermal.node.temp_k"] == pytest.approx(301.9440625)
    assert rows[1]["thermal.node.power_w"] == 10.0
    assert not any(row["label.fault_active"] for row in rows)


@pytest.mark.parametrize(("effect", "field", "active_value"), [
    ("gimbal_stuck", "adcs.cmg.commanded_gimbal_rate_rad_s", 0.0),
    ("wheel_drive_fault", "adcs.cmg.commanded_wheel_torque_nm", 0.0),
    ("rate_limit_fault", "adcs.cmg.commanded_gimbal_rate_rad_s", 0.02),
])
def test_cmg_fault_commands_and_state_align_with_event_window(effect, field, active_value):
    capability = "component.cmg.v1"
    adapter = get_adapter_for_capability(capability)
    nominal = adapter.run(_spec(capability, "cmg", "nominal")).trace_rows
    result = adapter.run(_spec(capability, "cmg", "fault", "faults", effect))
    assert result.metadata["modifiers_applied_by_adapter"] is True
    run = result.trace_rows
    assert [row["time_s"] for row in run if row["label.fault_active"]] == list(range(2, 8))
    assert run[2][field] == pytest.approx(active_value)
    assert run[8][field] == nominal[8][field]
    angle, speed = "adcs.cmg.gimbal_angle_rad", "adcs.cmg.wheel_speed_rad_s"
    assert run[2][angle] == nominal[2][angle]
    assert run[2][speed] == nominal[2][speed]
    if effect == "gimbal_stuck":
        assert run[8][angle] == run[2][angle]
    elif effect == "wheel_drive_fault":
        assert run[8][speed] == run[2][speed]


def test_mtb_open_coil_has_zero_dipole_only_on_selected_bar():
    capability = "component.mtb.v1"
    adapter = get_adapter_for_capability(capability)
    spec = _spec(capability, "mtb", "fault", "faults", "mtb_coil_open")
    spec["parameters"]["command_dipole_am2"] = [0.12, 0.1, 0.0]
    spec["modifiers"]["faults"][0]["parameters"] = {"axis_index": 1}
    result = adapter.run(spec)
    assert result.metadata["modifiers_applied_by_adapter"] is True
    rows = result.trace_rows
    dipole_x, dipole_y = "adcs.mtb.actual_dipole_am2_0", "adcs.mtb.actual_dipole_am2_1"
    assert rows[1][dipole_y] > 0
    assert rows[2][dipole_y] == 0 and rows[2][dipole_x] > 0
    assert [row["time_s"] for row in rows if row["label.fault_active"]] == list(range(2, 8))
    assert rows[8][dipole_y] > 0


@pytest.mark.parametrize(("target", "effect", "parameters", "field", "value"), [
    ("imu", "bias_step", {"axis_index": 1, "bias_rad_s": -.04}, "adcs.imu.gyro_y_rad_s", .16),
    ("imu", "axis_dropout", {"axis_index": 1}, "adcs.imu.gyro_y_rad_s", 0.),
    ("magnetometer", "axis_bias", {"axis_index": 2, "bias_ut": 12.}, "adcs.magnetometer.field_z_t", 52e-6),
    ("magnetometer", "axis_dropout", {"axis_index": 2}, "adcs.magnetometer.field_z_t", 0.),
    ("magnetometer", "saturation", {}, "adcs.magnetometer.field_z_t", 1e-6),
    ("star_tracker", "dropout", {}, "adcs.star_tracker.valid", False),
    ("star_tracker", "blinding", {}, "adcs.star_tracker.valid", False),
    ("star_tracker", "misalignment", {"mrp_offset": .03}, "adcs.star_tracker.sigma_x", .13),
    ("sun_sensor", "false_eclipse", {}, "adcs.sun_sensor.intensity", 0.),
    ("sun_sensor", "cell_failure", {"loss_fraction": .3}, "adcs.sun_sensor.intensity", .7),
    ("sun_sensor", "contamination", {"transmission_ratio": .6}, "adcs.sun_sensor.intensity", .6),
])
def test_independent_sensor_fault_uses_selected_parameters(target, effect, parameters, field, value):
    capability = f"component.{target}.v1"
    adapter = get_adapter_for_capability(capability)
    nominal = adapter.run(_spec(capability, target, "nominal")).trace_rows
    spec = _spec(capability, target, "fault", "faults", effect)
    spec["modifiers"]["faults"][0]["parameters"] = parameters
    result = adapter.run(spec)
    assert result.metadata["modifiers_applied_by_adapter"] is True
    rows = result.trace_rows
    assert [row["time_s"] for row in rows if row["label.fault_active"]] == list(range(2, 8))
    assert rows[1][field] == nominal[1][field] and rows[8][field] == nominal[8][field]
    assert rows[2][field] == pytest.approx(value)
    if "axis_index" in parameters:
        untouched = "adcs.imu.gyro_x_rad_s" if target == "imu" else "adcs.magnetometer.field_x_t"
        assert [row[untouched] for row in rows] == [row[untouched] for row in nominal]


def test_imu_noise_burst_varies_on_selected_axis_without_changing_other_outputs():
    capability = "component.imu.v1"
    adapter = get_adapter_for_capability(capability)
    nominal_spec = _spec(capability, "imu", "nominal")
    nominal_spec["parameters"]["imu_gyro_white_noise_std_rad_s"] = .01
    nominal = adapter.run(nominal_spec).trace_rows
    spec = _spec(capability, "imu", "fault", "faults", "noise_burst")
    spec["parameters"] = nominal_spec["parameters"]
    spec["modifiers"]["faults"][0]["parameters"] = {"axis_index": 1, "noise_std_rad_s": .12}
    rows = adapter.run(spec).trace_rows
    x, y = "adcs.imu.gyro_x_rad_s", "adcs.imu.gyro_y_rad_s"
    assert [row[x] for row in rows] == [row[x] for row in nominal]
    errors = [row[y] - base[y] for row, base in zip(rows, nominal, strict=True)]
    assert errors[0:2] + errors[8:] == [0.] * 5
    assert min(errors[2:8]) < 0 < max(errors[2:8])


@pytest.mark.parametrize(("effect", "parameters", "width", "expected_impulse"), [
    ("valve_stuck_closed", {}, .5, 3.75),
    ("valve_stuck_open", {}, 0., 2.5),
    ("nozzle_blockage", {"remaining_thrust_ratio": .4}, .5, 4.25),
])
def test_thruster_fault_window_can_start_and_end_between_recorded_frames(effect, parameters, width, expected_impulse):
    capability = "component.thruster.v1"
    spec = _spec(capability, "thruster", "fault", "faults", effect)
    spec["parameters"] = {"thrust_n": 1., "isp_s": 200., "on_time_s": width}
    spec["modifiers"]["faults"][0].update(start_s=2.25, duration_s=2.5, parameters=parameters)
    result = get_adapter_for_capability(capability).run(spec)
    final = result.trace_rows[-1]
    assert result.metadata["modifiers_applied_by_adapter"] is True
    assert [row["time_s"] for row in result.trace_rows if row["label.fault_active"]] == [3., 4.]
    assert final["propulsion.thruster.cumulative_impulse_ns"] == pytest.approx(expected_impulse)
    assert final["propulsion.thruster.cumulative_propellant_kg"] == pytest.approx(expected_impulse / (200. * 9.80665))


@pytest.mark.parametrize(("effect", "parameters", "mass_difference"), [
    ("leak", {"leak_rate_kg_s": .02}, -.05),
    ("outlet_blockage", {"remaining_flow_ratio": .5}, .0125),
    ("pressure_sensor_fault", {"reading_ratio": .25}, 0.),
])
def test_tank_fault_separates_flow_and_physical_pressure_from_indication(effect, parameters, mass_difference):
    capability = "component.fuel_tank.v1"
    adapter = get_adapter_for_capability(capability)
    base_spec = _spec(capability, "fuel_tank", "nominal")
    base_spec["parameters"] = {"initial_mass_kg": 2., "mass_flow_kg_s": .01}
    base = adapter.run(base_spec).trace_rows
    spec = _spec(capability, "fuel_tank", "fault", "faults", effect)
    spec["parameters"] = base_spec["parameters"]
    spec["modifiers"]["faults"][0].update(start_s=2.25, duration_s=2.5, parameters=parameters)
    result = adapter.run(spec)
    rows = result.trace_rows
    mass, measured, actual = ("propulsion.fuel_tank." + name for name in ("propellant_mass_kg", "pressure_pa", "true_pressure_pa"))
    assert result.metadata["modifiers_applied_by_adapter"] is True
    assert [row["time_s"] for row in rows if row["label.fault_active"]] == [3., 4.]
    assert rows[2][mass] == base[2][mass]
    assert rows[-1][mass] == pytest.approx(base[-1][mass] + mass_difference)
    if effect == "pressure_sensor_fault":
        assert [row[actual] for row in rows] == [row[actual] for row in base]
        assert rows[3][measured] == rows[3][actual] * .25
        assert rows[5][measured] == rows[5][actual]


@pytest.mark.parametrize(("effect", "parameters", "power_ratio", "deployed"), [
    ("solar_panel_failure", {"failed_panel_count": 1}, .75, 1.),
    ("solar_panel_degradation", {"remaining_power_ratio": .6}, .6, 1.),
    ("deployment_failure", {"remaining_deployment_ratio": .3}, .3, .3),
])
def test_solar_fault_power_and_deployment_follow_the_active_frame(effect, parameters, power_ratio, deployed):
    capability = "component.solar_panel.v1"
    adapter = get_adapter_for_capability(capability)
    spec = _spec(capability, "solar_panel", "fault", "faults", effect)
    spec["parameters"] = {"panel_count": 4, "max_power_w": 10., "efficiency": 1.}
    spec["modifiers"]["faults"][0]["parameters"] = parameters
    rows = adapter.run(spec).trace_rows
    power = "eps.solar.array_power_w"
    assert rows[1][power] == rows[8][power] == 40.
    assert rows[2][power] == pytest.approx(40. * power_ratio)
    assert rows[2]["eps.solar.deployment_fraction"] == pytest.approx(deployed)
    assert [row["time_s"] for row in rows if row["label.fault_active"]] == list(range(2, 8))


def test_battery_open_circuit_integrates_only_energized_parts_of_sample_intervals():
    capability = "component.battery.v1"
    spec = _spec(capability, "battery", "fault", "faults", "open_circuit")
    spec["parameters"] = {"capacity_wh": 100., "initial_soc": .5, "net_power_w": -36., "discharge_efficiency": 1.0}
    spec["modifiers"]["faults"][0].update(start_s=2.25, duration_s=2.5)
    rows = get_adapter_for_capability(capability).run(spec).trace_rows
    assert rows[3]["eps.battery.applied_power_w"] == pytest.approx(-9.)
    assert rows[4]["eps.battery.terminal_power_w"] == 0.
    assert rows[5]["eps.battery.applied_power_w"] == pytest.approx(-9.)
    assert rows[-1]["eps.battery.storage_wh"] == pytest.approx(50. - .01 * 7.5)


def test_battery_capacity_fault_applies_each_event_once_at_its_onset():
    capability = "component.battery.v1"
    spec = _spec(capability, "battery", "fault", "faults", "sudden_capacity_loss")
    spec["parameters"] = {"capacity_wh": 100., "initial_soc": .8, "net_power_w": 0.}
    spec["modifiers"]["faults"] = [{"modifier_type": "sudden_capacity_loss", "start_s": t, "parameters": {"remaining_capacity_ratio": .5}}
                                   for t in (2., 5.)]
    rows = get_adapter_for_capability(capability).run(spec).trace_rows
    key = "eps.battery.effective_capacity_wh"
    assert [rows[i][key] for i in (1, 2, 4, 5, 10)] == [100., 50., 50., 25., 25.]
    assert rows[5]["eps.battery.storage_wh"] == 25.


@pytest.mark.parametrize(("effect", "parameters", "requested"), [
    ("channel_trip", {"branch": "comm"}, 25.),
    ("over_current", {"branch": "comm", "extra_load_w": 90.}, 115.),
    ("switch_stuck", {"branch": "comm", "position": "off"}, 25.),
])
def test_pdu_fault_keeps_request_visible_and_cuts_target_branch(effect, parameters, requested):
    capability = "component.pdu.v1"
    spec = _spec(capability, "pdu", "fault", "faults", effect)
    spec["parameters"] = {"loads_w": {"adcs": 35., "comm": 25.}, "bus_max_w": 100., "shed_order": ["comm", "adcs"]}
    spec["modifiers"]["faults"][0]["parameters"] = parameters
    rows = get_adapter_for_capability(capability).run(spec).trace_rows
    assert rows[2]["eps.pdu.comm_requested_power_w"] == requested
    assert rows[2]["eps.pdu.comm_delivered_power_w"] == 0.
    assert rows[2]["eps.pdu.adcs_delivered_power_w"] == 35.
    assert rows[8]["eps.pdu.comm_delivered_power_w"] == 25.


def test_pdu_stuck_on_still_respects_independent_bus_protection():
    capability = "component.pdu.v1"
    spec = _spec(capability, "pdu", "fault", "faults", "switch_stuck")
    spec["parameters"] = {"loads_w": {"comm": 80.}, "bus_max_w": 70., "shed_order": ["comm"],
                          "pdu_initial_off_branches": ["comm"], "pdu_restore_delay_s": 100.}
    spec["modifiers"]["faults"][0]["parameters"] = {"branch": "comm", "position": "on"}
    rows = get_adapter_for_capability(capability).run(spec).trace_rows
    assert rows[2]["eps.pdu.comm_delivered_power_w"] == 0.
    assert rows[2]["eps.pdu.shed_count"] == 1
