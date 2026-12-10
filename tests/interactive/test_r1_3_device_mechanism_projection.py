from __future__ import annotations

import pytest

from sat_sim.interactive.device_mechanism_projection import (
    SCHEMA_VERSION, project_eps_device_mechanism_frame,
)


def make_frame(**patch):
    frame = {
        "session_id": "session-a", "stream": "eps.fast", "sequence": 7,
        "sim_time_s": 2.0, "quality": "GOOD",
        "values": {
            "eps.battery_soc": 0.61,
            "eps.solar_array_power_w": 82.5,
            "eps.pdu.bus_delivered_power_w": 77.0,
            "eps.pdu.adcs_delivered_power_w": 18.0,
            "eps.pdu.payload_delivered_power_w": 30.0,
            "eps.pdu.comm_delivered_power_w": 9.0,
            "eps.pdu.heater_delivered_power_w": 4.0,
            "eps.net_power_w": -12.0,
        },
    }
    frame.update(patch)
    return frame


def test_projects_native_eps_devices_and_measured_power_links():
    result = project_eps_device_mechanism_frame(
        make_frame(), session_id="session-a", sim_time_s=2.0,
    )
    assert result["schema_version"] == SCHEMA_VERSION
    assert result["source"] == "native_eps_telemetry"
    assert result["devices"][0]["value"] == 0.61
    assert result["links"][0]["value"] == 82.5
    assert result["links"][1]["value"] == -12.0
    expected = {"bus_to_adcs": 18.0, "bus_to_payload": 30.0, "bus_to_comm": 9.0,
                "bus_to_heater": 4.0, "bus_delivered": 77.0}
    assert {item["link_id"]: item["value"] for item in result["links"] if item["link_id"] in expected} == expected
    assert all(item["source"]["sequence"] == 7 for item in result["devices"] + result["links"])


def test_missing_signal_is_unavailable_not_zero_or_configuration_fallback():
    frame = make_frame()
    del frame["values"]["eps.net_power_w"]
    result = project_eps_device_mechanism_frame(
        frame, session_id="session-a", sim_time_s=2.0,
    )
    balance = next(item for item in result["links"] if item["link_id"] == "bus_net_balance")
    assert balance["status"] == "unavailable"
    assert balance["value"] is None


@pytest.mark.parametrize("patch", [
    {"quality": "INVALID"},
    {"quality": "SUSPECT"},
    {"session_id": "other"},
    {"sim_time_s": 2.000000001},
    {"sim_time_s": float("nan")},
])
def test_rejects_non_good_or_misaligned_frames(patch):
    with pytest.raises(ValueError, match="EXACT_GOOD_SESSION_FRAME"):
        project_eps_device_mechanism_frame(
            make_frame(**patch), session_id="session-a", sim_time_s=2.0,
        )


def test_zero_is_a_valid_observed_measurement():
    frame = make_frame()
    frame["values"]["eps.net_power_w"] = 0.0
    result = project_eps_device_mechanism_frame(
        frame, session_id="session-a", sim_time_s=2.0,
    )
    balance = next(item for item in result["links"] if item["link_id"] == "bus_net_balance")
    assert balance["status"] == "observed"
    assert balance["value"] == 0.0
