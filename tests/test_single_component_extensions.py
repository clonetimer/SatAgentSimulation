from pytest import approx

from sat_sim.capability_registry import get_adapter_for_capability


def trace(component, *, faults=(), **parameters):
    capability = f"component.{component}.v1"
    spec = {
        "capability_id": capability,
        "task_type": "component",
        "target": {"level": "component", "name": component, "mode": "nominal"},
        "parameters": parameters,
        "faults": list(faults),
        "simulation": {"duration_s": 5.0, "sample_s": 1.0},
    }
    return get_adapter_for_capability(capability).run(spec).trace_rows


def test_link_closes_below_required_margin_at_the_same_range():
    base = trace("link_budget")[0]
    required = base["comm.link_budget.ebn0_db"] - 1.0
    row = trace("link_budget", required_ebn0_db=required, required_margin_db=2.0)[0]
    assert row["comm.link_budget.margin_db"] == approx(1.0)
    assert row["comm.link_budget.ebn0_db"] == base["comm.link_budget.ebn0_db"]
    assert base["comm.link_budget.effective_rate_bps"] > 0
    assert row["comm.link_budget.effective_rate_bps"] == 0


def test_power_sink_averages_startup_and_restarts_after_power_off():
    rows = trace("power_sink", mode="safe", mode_power_w={"safe": 4.0},
                 enabled_profile=[True, True, False, True, True],
                 startup_power_w=20.0, startup_duration_s=1.5)
    assert [row["eps.power_sink.demand_w"] for row in rows] == [20, 20, 12, 0, 20, 12]


def test_payload_warmup_and_duration_limit_accumulate_partial_observations():
    rows = trace("payload", data_rate_bps=100.0, warmup_s=1.5, observation_limit_s=1.25)
    assert [row["payload.instrument.generated_bits"] for row in rows] == [0, 0, 50, 75, 0, 0]
    assert rows[2]["payload.instrument.power_w"] == approx(10.5)
    assert rows[-1]["payload.instrument.cumulative_data_bits"] == approx(125)


def test_payload_mode_change_waits_before_observation():
    rows = trace("payload", mode_profile=["standby", "observation"], mode_transition_s=1.5,
                 data_rate_bps=100.0)
    assert [row["payload.instrument.generated_bits"] for row in rows] == [0, 0, 0, 50, 100, 100]


def test_pdu_caps_a_branch_before_bus_shedding():
    row = trace("pdu", bus_max_w=100, loads_w={"adcs": 35, "payload": 55},
                branch_power_limits_w={"payload": 20})[0]
    assert row["eps.pdu.requested_power_w"] == 90
    assert row["eps.pdu.delivered_power_w"] == 55
    assert row["eps.pdu.branch_limited_power_w"] == 35
    assert row["eps.pdu.shed_count"] == 0


def test_pdu_restores_in_order_without_overloading_the_bus():
    rows = trace("pdu", loads_w={"comm": 25, "payload": 55}, bus_max_w=60,
                 pdu_initial_off_branches=["comm", "payload"], pdu_restore_order=["comm", "payload"],
                 pdu_restore_delay_s=2)
    assert [row["eps.pdu.comm_enabled"] for row in rows] == [0, 0, 1, 1, 1, 1]
    assert all(not row["eps.pdu.payload_enabled"] for row in rows)


def test_pdu_recovery_delay_starts_when_supply_is_again_eligible():
    from components.pdu.recovery import BranchRecovery, recovery_policy

    recovery = BranchRecovery(recovery_policy({
        "pdu_initial_off_branches": ["comm"], "pdu_restore_delay_s": 2,
    }))
    for time in range(5):
        recovery.update(time, (), lambda _: time >= 3)
        assert "comm" in recovery.off
    recovery.update(5, (), lambda _: True)
    assert "comm" not in recovery.off


def test_pdu_recovery_delay_restarts_when_the_eligible_branch_changes():
    from components.pdu.recovery import BranchRecovery, recovery_policy

    recovery = BranchRecovery(recovery_policy({
        "pdu_initial_off_branches": ["payload", "comm"],
        "pdu_restore_order": ["payload", "comm"], "pdu_restore_delay_s": 2,
    }))
    for time in range(3):
        recovery.update(time, (), lambda branch: branch == ("payload" if time < 1 else "comm"))
        assert recovery.off == {"payload", "comm"}
    recovery.update(3, (), lambda branch: branch == "comm")
    assert recovery.off == {"payload"}


def test_packet_queue_records_whole_packets_and_does_not_bank_idle_bandwidth():
    rows = trace("data_queue", generated_bps=60, downlink_bps=50, packet_size_bits=100)
    sent = "comm.data_queue.downlinked_bits"
    assert [r[sent] for r in rows] == [0, 0, 0, 100, 100, 200]
    assert rows[2]["comm.data_queue.transmit_progress_bits"] == 50
    assert rows[3]["comm.data_queue.transmit_progress_bits"] == 0
    assert rows[4]["comm.data_queue.assembly_bits"] == 40


def test_imu_waits_for_delayed_measurements_and_holds_last_acquisition():
    rows = trace("imu", measurement_period_s=2.0, measurement_delay_s=0.5,
                 imu_gyro_white_noise_std_rad_s=0.01)
    assert rows[0]["adcs.imu.measurement_valid"] is False
    key = "adcs.imu.gyro_x_rad_s"
    assert key not in rows[0]
    assert rows[1][key] == rows[2][key]
    assert rows[3][key] == rows[4][key] != rows[2][key]
    assert [r["adcs.imu.measurement_age_s"] for r in rows[1:]] == [1, 2, 1, 2, 1]


def test_payload_sensor_releases_whole_frames_when_exposure_finishes():
    rows = trace("payload_sensor", frame_rate_hz=0.5, bits_per_frame=200, integration_time_s=1.5)
    assert [row["payload.sensor.generated_bits"] for row in rows] == [0, 0, 200, 0, 200, 0]
    assert rows[-1]["payload.sensor.cumulative_generated_bits"] == 400


def test_payload_sensor_discards_an_exposure_when_target_leaves_view():
    rows = trace("payload_sensor", frame_rate_hz=0.5, bits_per_frame=200, integration_time_s=1.5,
                 field_of_view_half_angle_deg=0.1,
                 pointing_error_profile_deg=[0., 1., 0., 0., 0.])
    assert [row["payload.sensor.generated_bits"] for row in rows] == [0, 0, 0, 0, 200, 0]
    assert rows[-1]["payload.sensor.cumulative_frames"] == 1


def test_star_tracker_rejects_an_exposure_overlapping_a_short_blackout():
    rows = trace("star_tracker", frame_period_s=2.0, exposure_time_s=2.0, output_delay_s=0.5,
                 faults=[{"fault_type": "blinding", "start_s": 1.2, "end_s": 1.4}])
    assert [r["adcs.star_tracker.valid"] for r in rows] == [False, False, False, False, False, True]
    assert rows[3]["label.fault_active"]
    assert rows[5]["adcs.star_tracker.measurement_age_s"] == approx(1)


def test_star_tracker_sun_exclusion_has_a_separate_status():
    clear = trace("star_tracker", sun_separation_deg=25, sun_exclusion_angle_deg=20)[0]
    excluded = trace("star_tracker", sun_separation_deg=15, sun_exclusion_angle_deg=20)[0]
    assert clear["adcs.star_tracker.valid"]
    assert excluded["adcs.star_tracker.sun_excluded"]
    assert not excluded["adcs.star_tracker.valid"]


def test_payload_sensor_field_of_view_gates_frame_delivery():
    settings = dict(boresight_b=[0, 0, 2], target_direction_b=[1, 0, 1],
                    max_pointing_error_deg=120, frame_rate_hz=1, bits_per_frame=200)
    wide = trace("payload_sensor", field_of_view_half_angle_deg=50, **settings)[1]
    narrow = trace("payload_sensor", field_of_view_half_angle_deg=40, **settings)[1]
    assert wide["payload.sensor.pointing_error_deg"] == approx(45)
    assert wide["payload.sensor.target_in_fov"] and not narrow["payload.sensor.target_in_fov"]
    assert wide["payload.sensor.generated_bits"] == 200
    assert narrow["payload.sensor.generated_bits"] == 0


def test_thruster_short_pulse_integrates_rise_and_shutdown_tail():
    from components.thruster.model import G0

    adapter = get_adapter_for_capability("component.thruster.v1")
    spec = {
        "capability_id": "component.thruster.v1", "task_type": "component",
        "target": {"level": "component", "name": "thruster", "mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.02},
        "parameters": {"thrust_n": 1.0, "isp_s": 280.0, "on_time_profile_s": [0.02, 0.02, 0]},
    }
    baseline = adapter.run(spec).trace_rows
    spec["parameters"].update(valve_open_delay_s=0.01, valve_close_delay_s=0.01,
                              thrust_rise_time_s=0.06, thrust_fall_time_s=0.08)
    trial = adapter.run(spec).trace_rows
    impulse = "propulsion.thruster.cumulative_impulse_ns"
    actual = "propulsion.thruster.actual_thrust_n"
    assert baseline[-1][impulse] == approx(0.04)
    assert trial[2][actual] == approx(0.5)
    assert trial[3][actual] > 0
    assert trial[6][actual] == 0
    assert trial[-1][impulse] == approx((0.04 + 0.08 * 2 / 3) / 3)
    assert trial[-1]["propulsion.thruster.cumulative_propellant_kg"] == approx(trial[-1][impulse] / (280 * G0))


def test_thruster_opening_is_cancelled_by_a_narrower_command():
    rows = trace("thruster", on_time_profile_s=[0.01, 0], valve_open_delay_s=0.02)
    assert all(row["propulsion.thruster.actual_thrust_n"] == 0 for row in rows)
    assert rows[-1]["propulsion.thruster.cumulative_impulse_ns"] == 0


def test_antenna_interpolates_measured_cut_and_applies_polarization_and_band():
    settings = dict(measured_pattern=[[0, 8], [10, 6], [20, 2]], off_boresight_deg=15,
                    transmit_band_hz=[2e9, 2.4e9], polarization="linear",
                    peer_polarization="linear", polarization_offset_deg=45)
    row = trace("antenna", operating_frequency_hz=2.2e9, **settings)[0]
    assert row["comm.antenna.rf_usable"]
    assert row["comm.antenna.gain_dbi"] == approx(4)
    assert row["comm.antenna.polarization_loss_db"] == approx(3.01029995664)
    assert row["comm.antenna.matched_gain_dbi"] == approx(0.98970004336)
    blocked = trace("antenna", operating_frequency_hz=2.5e9, **settings)[0]
    assert not blocked["comm.antenna.rf_usable"]
    assert "comm.antenna.matched_gain_dbi" not in blocked
