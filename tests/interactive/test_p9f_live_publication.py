"""P9-F: verify real Basilisk position publication in both live session modes.

These tests deliberately require the public Basilisk runtime. They do not use
runtime doubles, Python orbital approximations, or hand-authored position rows.
"""
from __future__ import annotations

import math
import time

import pytest
from fastapi.testclient import TestClient

from sat_sim.api import create_app

POSITION_FIELDS = tuple(f"orbit.position_m_{axis}" for axis in "xyz")
ATTITUDE_FIELDS = (
    "attitude.truth.mrp_BN_x", "attitude.truth.mrp_BN_y", "attitude.truth.mrp_BN_z",
    "attitude.truth.quaternion_BN_q0", "attitude.truth.quaternion_BN_q1",
    "attitude.truth.quaternion_BN_q2", "attitude.truth.quaternion_BN_q3",
    "attitude.truth.valid",
)
WHOLE_CAPABILITY = "whole_spacecraft.unified_native.v1"


@pytest.fixture
def native_client(tmp_path, monkeypatch):
    pytest.importorskip("Basilisk")
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    monkeypatch.delenv("SAT_SIM_SUPERVISED_NATIVE_RUNTIME", raising=False)
    app = create_app(
        runs_root=tmp_path / "runs",
        artifacts_root=tmp_path / "api",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client:
        yield client


def _wait_for_position_frames(client: TestClient, session_id: str, stream_id: str, minimum_time_s: float):
    endpoint = f"/interactive/sessions/{session_id}/telemetry/{stream_id}?after_sequence=-1"
    deadline = time.monotonic() + 20
    last_payload = None
    while time.monotonic() < deadline:
        response = client.get(endpoint)
        assert response.status_code == 200, response.text
        last_payload = response.json()
        frames = last_payload.get("frames", [])
        if frames and frames[-1]["sim_time_s"] >= minimum_time_s:
            return frames
        time.sleep(0.05)
    pytest.fail(f"NATIVE_POSITION_FRAME_TIMEOUT: {last_payload}")


def _assert_real_position_frame(frame: dict, session_id: str, stream_id: str) -> None:
    assert frame["session_id"] == session_id
    assert frame["stream"] == stream_id
    assert frame["quality"] == "GOOD"
    assert isinstance(frame["sequence"], int)
    values = frame["values"]
    position = [values[name] for name in POSITION_FIELDS]
    assert all(isinstance(value, (int, float)) and math.isfinite(value) for value in position)
    radius = math.sqrt(sum(value * value for value in position))
    assert 6_378_137 < radius < 100_000_000
    assert set(ATTITUDE_FIELDS) <= set(values)
    assert values["attitude.truth.valid"] == 1
    quaternion = [values[f"attitude.truth.quaternion_BN_q{i}"] for i in range(4)]
    assert all(math.isfinite(value) for value in quaternion)
    assert math.sqrt(sum(value * value for value in quaternion)) == pytest.approx(1.0, abs=1e-6)


def test_default_continuous_creation_publishes_actual_basilisk_position(native_client):
    session_id = "p9f-native-continuous"
    response = native_client.post("/interactive/continuous/sessions", json={
        "session_id": session_id,
        "quantum_s": 0.2,
        "rate": 1.0,
        "paced": True,
        "initial_horizon_s": 60.0,
    })
    assert response.status_code == 201, response.text

    detail = native_client.get(f"/interactive/sessions/{session_id}").json()
    assert detail["orbit_time_system"] == "UTC"
    assert detail["orbit_frame"] == "N_INERTIAL"
    assert detail["orbit_epoch_utc"]
    stream = next(
        (row for row in detail["telemetry_catalog"] if row["stream_id"] == "whole.orbit"),
        None,
    )
    assert stream is not None, "P9F_DEFAULT_CONTINUOUS_POSITION_NOT_PUBLISHED"
    assert set(POSITION_FIELDS) <= set(stream["fields"])
    assert set(ATTITUDE_FIELDS) <= set(stream["fields"])
    primary_stream = next(row for row in detail["telemetry_catalog"] if row["stream_id"] == "whole.continuous")
    assert not (set(POSITION_FIELDS) & set(primary_stream["fields"]))

    status = native_client.get(f"/interactive/continuous/sessions/{session_id}/status").json()
    assert status["orbit_epoch_utc"] == detail["orbit_epoch_utc"]
    assert status["orbit_time_system"] == detail["orbit_time_system"]
    assert status["orbit_frame"] == detail["orbit_frame"]

    started = native_client.post(f"/interactive/sessions/{session_id}/control", json={"action": "start"})
    assert started.status_code == 200, started.text
    try:
        frames = _wait_for_position_frames(native_client, session_id, stream["stream_id"], 0.4)
        _assert_real_position_frame(frames[-1], session_id, stream["stream_id"])
        assert frames[-1]["sim_time_s"] >= 0.4
    finally:
        native_client.post(f"/interactive/sessions/{session_id}/control", json={"action": "stop"})


def test_bounded_whole_spacecraft_creation_publishes_actual_basilisk_position(native_client):
    session_id = "p9f-native-bounded"
    stream_id = "whole.orbit"
    response = native_client.post("/interactive/sessions", json={
        "session_id": session_id,
        "capability_id": WHOLE_CAPABILITY,
        "task_spec": {
            "simulation": {
                "duration_s": 2.0,
                "sample_s": 0.2,
                "solver": {"step_s": 0.1},
            },
            "parameters": {"values": {"epoch_utc": "2026-01-01T00:00:00Z"}},
            "outputs": {"telemetry_streams": [{
                "stream_id": stream_id,
                "sample_s": 0.2,
                "fields": [*POSITION_FIELDS, *ATTITUDE_FIELDS],
            }]},
        },
        "quantum_s": 0.2,
        "rate": 1.0,
        "paced": False,
        "continuous": False,
        "max_sim_time_s": 2.0,
    })
    assert response.status_code == 201, response.text

    detail = native_client.get(f"/interactive/sessions/{session_id}").json()
    assert detail["orbit_epoch_utc"] == "2026-01-01T00:00:00Z"
    assert detail["orbit_time_system"] == "UTC"
    assert detail["orbit_frame"] == "N_INERTIAL"
    stream = next(
        (row for row in detail["telemetry_catalog"] if row["stream_id"] == stream_id),
        None,
    )
    assert stream is not None
    assert set(stream["fields"]) == set(POSITION_FIELDS) | set(ATTITUDE_FIELDS)

    started = native_client.post(f"/interactive/sessions/{session_id}/control", json={"action": "start"})
    assert started.status_code == 200, started.text
    frames = _wait_for_position_frames(native_client, session_id, stream_id, 0.4)
    _assert_real_position_frame(frames[-1], session_id, stream_id)
    assert frames[-1]["sim_time_s"] >= 0.4

def test_default_continuous_adcs_stream_is_independent_and_time_aligned(native_client):
    session_id = "p9k-native-adcs"
    response = native_client.post("/interactive/continuous/sessions", json={
        "session_id": session_id, "quantum_s": 0.2, "rate": 1.0,
        "paced": True, "initial_horizon_s": 60.0,
    })
    assert response.status_code == 201, response.text
    detail = native_client.get(f"/interactive/sessions/{session_id}").json()
    catalog = {row["stream_id"]: row for row in detail["telemetry_catalog"]}
    assert "whole.orbit" in catalog and "whole.adcs" in catalog
    assert catalog["whole.orbit"]["sample_s"] == catalog["whole.adcs"]["sample_s"] == 0.2
    assert set(POSITION_FIELDS) <= set(catalog["whole.orbit"]["fields"])
    assert set(ATTITUDE_FIELDS) <= set(catalog["whole.orbit"]["fields"])
    wheel_fields = {f"adcs.rw.speed_rad_s_{index}" for index in range(3)}
    native_sensor_fields = {
        *[f"adcs.sensor.gyro_measured_rad_s_{axis}" for axis in "xyz"],
        *[f"adcs.sensor.accel_measured_m_s2_{axis}" for axis in "xyz"],
        *[f"adcs.star_tracker.q{index}" for index in range(4)],
        "adcs.star_tracker.valid",
        *[f"adcs.magnetometer.tesla_{axis}" for axis in "xyz"],
        "adcs.sun_sensor.cosine_output", "adcs.sun_sensor.valid",
        *[f"adcs.sun_sensor.direction_b_{axis}" for axis in "xyz"],
    }
    assert wheel_fields | native_sensor_fields <= set(catalog["whole.adcs"]["fields"])
    assert not ((wheel_fields | native_sensor_fields) & set(catalog["whole.orbit"]["fields"]))
    started = native_client.post(f"/interactive/sessions/{session_id}/control", json={"action": "start"})
    assert started.status_code == 200, started.text
    try:
        orbit = _wait_for_position_frames(native_client, session_id, "whole.orbit", 0.4)
        adcs = _wait_for_position_frames(native_client, session_id, "whole.adcs", 0.4)
        by_time = {frame["sim_time_s"]: frame for frame in adcs if frame["quality"] == "GOOD"}
        pairs = [(frame, by_time[frame["sim_time_s"]]) for frame in orbit
                 if frame["quality"] == "GOOD" and frame["sim_time_s"] in by_time]
        assert pairs, "P9K_NO_EXACT_SIM_TIME_PAIRS"
        for orbit_frame, adcs_frame in pairs:
            assert orbit_frame["session_id"] == adcs_frame["session_id"] == session_id
            assert orbit_frame["sim_time_s"] == adcs_frame["sim_time_s"]
            assert wheel_fields | native_sensor_fields <= set(adcs_frame["values"])
            assert all(math.isfinite(adcs_frame["values"][field])
                       for field in wheel_fields | native_sensor_fields
                       if field != "adcs.star_tracker.valid")
            assert adcs_frame["values"]["adcs.star_tracker.valid"] in (0, 1)
            assert adcs_frame["values"]["adcs.sun_sensor.valid"] in (0, 1)
    finally:
        native_client.post(f"/interactive/sessions/{session_id}/control", json={"action": "stop"})


def test_four_wheel_continuous_session_declares_fourth_speed_in_dedicated_adcs_stream(native_client):
    session_id = "p9f-native-continuous-four-wheel"
    response = native_client.post("/interactive/continuous/sessions", json={
        "session_id": session_id,
        "quantum_s": 0.2,
        "rate": 1.0,
        "paced": True,
        "initial_horizon_s": 10.0,
        "initial_configuration": {"adcs": {"rw_configuration": "pyramid_4"}},
    })
    assert response.status_code == 201, response.text
    try:
        detail = native_client.get(f"/interactive/sessions/{session_id}").json()
        adcs = next(row for row in detail["telemetry_catalog"] if row["stream_id"] == "whole.adcs")
        assert {
            "adcs.rw.speed_rad_s_0", "adcs.rw.speed_rad_s_1",
            "adcs.rw.speed_rad_s_2", "adcs.rw.speed_rad_s_3",
            "adcs.rw.measured_speed_rad_s_3",
            "adcs.control.applied_torque_nm_3",
        } <= set(adcs["fields"])
    finally:
        native_client.post(f"/interactive/sessions/{session_id}/control", json={"action": "stop"})


def test_default_continuous_eps_stream_publishes_native_device_and_power_link_measurements(native_client):
    session_id = "r13-native-eps"
    response = native_client.post("/interactive/continuous/sessions", json={
        "session_id": session_id, "quantum_s": 0.2, "rate": 1.0,
        "paced": True, "initial_horizon_s": 60.0,
    })
    assert response.status_code == 201, response.text
    detail = native_client.get(f"/interactive/sessions/{session_id}").json()
    catalog = {row["stream_id"]: row for row in detail["telemetry_catalog"]}
    assert "whole.eps" in catalog
    assert catalog["whole.eps"]["sample_s"] == 0.2
    eps_fields = {
        "eps.battery_soc", "eps.solar_array_power_w", "eps.net_power_w",
        "eps.battery_energy_j", "eps.battery_capacity_j",
        "eps.pdu.bus_delivered_power_w", "eps.pdu.adcs_delivered_power_w",
        "eps.pdu.payload_delivered_power_w", "eps.pdu.comm_delivered_power_w",
        "eps.pdu.heater_delivered_power_w",
    }
    assert eps_fields <= set(catalog["whole.eps"]["fields"])
    assert not (eps_fields & set(catalog["whole.orbit"]["fields"]))
    assert not (eps_fields & set(catalog["whole.adcs"]["fields"]))

    started = native_client.post(
        f"/interactive/sessions/{session_id}/control", json={"action": "start"},
    )
    assert started.status_code == 200, started.text
    try:
        frames = _wait_for_position_frames(native_client, session_id, "whole.eps", 0.4)
        frame = frames[-1]
        assert frame["session_id"] == session_id
        assert frame["stream"] == "whole.eps"
        assert frame["quality"] == "GOOD"
        values = frame["values"]
        for key in eps_fields:
            assert isinstance(values[key], (int, float)) and math.isfinite(values[key]), key
        assert 0.0 <= values["eps.battery_soc"] <= 1.0
    finally:
        native_client.post(
            f"/interactive/sessions/{session_id}/control", json={"action": "stop"},
        )


def test_default_continuous_comm_and_thermal_streams_publish_native_measurements(native_client):
    session_id = "r13-native-cross-subsystems"
    response = native_client.post("/interactive/continuous/sessions", json={
        "session_id": session_id, "quantum_s": 0.2, "rate": 1.0,
        "paced": True, "initial_horizon_s": 60.0,
    })
    assert response.status_code == 201, response.text
    detail = native_client.get(f"/interactive/sessions/{session_id}").json()
    catalog = {row["stream_id"]: row for row in detail["telemetry_catalog"]}
    assert {"whole.comm", "whole.thermal"} <= set(catalog)
    comm_fields = {
        "comm.active", "comm.tx_enabled", "comm.downlink_bps",
        "comm.cumulative_delivered_bits", "data.storage_bits",
        "data.cumulative_admitted_bits",
    }
    thermal_fields = {
        "thermal.payload_temp_k", "thermal.node_heat_input_battery_w",
        "thermal.node_heat_input_adcs_w", "thermal.node_heat_input_payload_w",
        "thermal.node_heat_input_comm_w", "thermal.node_heat_input_structure_w",
        "thermal.node_heat_input_solar_panel_w",
    }
    assert comm_fields <= set(catalog["whole.comm"]["fields"])
    assert thermal_fields <= set(catalog["whole.thermal"]["fields"])
    assert catalog["whole.comm"]["sample_s"] == catalog["whole.thermal"]["sample_s"] == 0.2
    started = native_client.post(
        f"/interactive/sessions/{session_id}/control", json={"action": "start"},
    )
    assert started.status_code == 200, started.text
    try:
        comm_frames = _wait_for_position_frames(native_client, session_id, "whole.comm", 0.4)
        thermal_frames = _wait_for_position_frames(native_client, session_id, "whole.thermal", 0.4)
        for stream, frame, fields in (
            ("whole.comm", comm_frames[-1], comm_fields),
            ("whole.thermal", thermal_frames[-1], thermal_fields),
        ):
            assert frame["session_id"] == session_id
            assert frame["stream"] == stream
            assert frame["quality"] == "GOOD"
            assert all(key in frame["values"] for key in fields)
            for key in fields:
                value = frame["values"][key]
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    assert math.isfinite(value), key
    finally:
        native_client.post(
            f"/interactive/sessions/{session_id}/control", json={"action": "stop"},
        )