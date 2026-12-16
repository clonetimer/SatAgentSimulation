"""Check the PDU switch and the actual coupled effects on the same raw frames."""
import pytest

from sat_sim.bsk_engine.unified_native import WholeSpacecraftUnifiedNativeAdapter


def _spec(branch=None, **settings):
    return {
        "model": {"capability_id": WholeSpacecraftUnifiedNativeAdapter.capability_id,
                  "target": {"mode": "fault" if branch else "nominal"}},
        "simulation": {"duration_s": 6., "step_s": .2, "sample_s": .2},
        "parameters": {"values": {"initial_soc": .85, "initial_battery_temp_k": 275.,
                                   "payload_max_pointing_error_deg": 180., **settings}},
        "events": {"faults": [{
            "effect": "eps_branch_trip", "id": "trip", "parameters": {"branch": branch}, "start_s": 2., "end_s": 4.,
        }] if branch else []},
    }


def _run(branch=None, **settings):
    adapter = WholeSpacecraftUnifiedNativeAdapter()
    spec = _spec(branch, **settings)
    assert not adapter.validate(spec)
    return {round(row["time_s"], 3): row for row in adapter.run(spec).trace_rows}


@pytest.fixture(scope="module")
def nominal():
    return _run()


@pytest.mark.parametrize(("branch", "output"), [
    ("comm", "comm.downlink_bps"), ("payload", "payload.generated_bps"),
    ("heater", "eps.loads.heater_power_w"), ("adcs", "adcs.control.applied_torque_nm_0"),
])
def test_whole_branch_trip_and_coupled_response(nominal, branch, output):
    rows = _run(branch)
    for time_s, row in rows.items():
        active = 2. <= time_s <= 4.
        assert row["label.fault_active"] is active
        assert row["event.active_fault_ids"] == (["trip"] if active else [])
        assert row["eps.pdu_shed_reason"] == (f"{branch}_channel_trip" if active else "none")
        for channel in ("adcs", "payload", "heater", "comm"):
            assert row[f"eps.pdu.{channel}_enabled"] == int(not active or branch != channel)
        delivered = f"eps.pdu.{branch}_delivered_power_w"
        if active:
            assert row[delivered] == row[output] == 0.
            assert nominal[time_s][delivered] > 0.
        elif time_s in (1.8, 4.4):
            assert row[delivered] > 0. and abs(row[output]) > 0.
    assert rows[4.]["eps.battery_energy_j"] > nominal[4.]["eps.battery_energy_j"]
    if branch == "adcs":
        # Native rotor dynamics record the drive applied in the last step.
        torque = "adcs.rw.body_motor_torque_norm_nm"
        assert rows[2.2][torque] == rows[4.2][torque] == 0.
        assert rows[4.4][torque] > 0.
        assert rows[4.]["adcs.pointing_error_deg"] > nominal[4.]["adcs.pointing_error_deg"]
    elif branch == "heater":
        assert rows[4.]["thermal.battery_temp_k"] < nominal[4.]["thermal.battery_temp_k"]
    elif branch == "comm":
        assert rows[3.]["data.storage_bits"] > nominal[3.]["data.storage_bits"]
    else:
        assert rows[3.]["data.storage_bits"] < nominal[3.]["data.storage_bits"]


@pytest.mark.parametrize(("actuator", "field"), [
    ("cmg_pyramid", "adcs.cmg.drive_limit_rad_s_0"),
    ("magnetic_bars", "adcs.magnetic_bars.drive_limit_am2_0"),
])
def test_adcs_trip_also_gates_installed_alternate_drives(actuator, field):
    rows = _run("adcs", active_attitude_actuator=actuator)
    assert rows[1.8][field] > 0. and rows[2.][field] == 0. and rows[4.2][field] > 0.
    if actuator == "cmg_pyramid":
        assert all(rows[3.][f"adcs.cmg.gimbal_rate_rad_s_{i}"] == 0. for i in range(4))
    else:
        assert all(rows[3.][f"adcs.magnetic_bars.torque_nm_{axis}"] == 0. for axis in "xyz")


def test_cannot_trip_always_on_platform_bus():
    adapter = WholeSpacecraftUnifiedNativeAdapter()
    spec = _spec("bus")
    assert any(issue.code == "installed_branch" for issue in adapter.validate(spec))
    with pytest.raises(ValueError, match="跳闸支路"):
        adapter.run(spec)
