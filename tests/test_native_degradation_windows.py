"""Native telemetry must follow the inclusive event window, independent of step size."""
from __future__ import annotations

import math

import pytest

from sat_sim.adapters.subsystem_comm_data_unified_native import (
    CommDataUnifiedNativeAdapter, comm_data_configuration, comm_data_degradation_specs,
)
from sat_sim.adapters.subsystem_eps_unified_native import (
    EpsUnifiedNativeAdapter, eps_configuration, eps_degradation_specs,
)
from sat_sim.adapters.subsystem_propulsion_unified_native import (
    PropulsionUnifiedNativeAdapter, propulsion_degradation_specs,
)
from sat_sim.interactive.models import ActorRole, Telecommand
from sat_sim.interactive.subsystem_runtimes import (
    CommDataPersistentRuntime, EpsPersistentRuntime, PropulsionPersistentRuntime,
)


CASES = (
    (EpsUnifiedNativeAdapter, "eps.battery_capacity_j", 0.30, 0.001),
    (CommDataUnifiedNativeAdapter, "comm_data.transmitter_storage_node_baud_bps", 0.60, 0.001),
    (PropulsionUnifiedNativeAdapter, "propulsion.thrust_force_n", 0.20, 0.0007),
)


def _spec(adapter, step, start=4.0, end=10.0):
    return {
        "model": {"capability_id": adapter.capability_id},
        "simulation": {"duration_s": 14.0, "step_s": step},
        "parameters": {"values": {"burn_on_time_s": 12.0} if adapter is PropulsionUnifiedNativeAdapter else {}},
        "events": {"degradations": [{
            "id": "aging", "degradation_type": adapter.degradation_effects[0],
            "start_s": start, "end_s": end, "magnitude": 0.2,
        }]},
    }


def _rows(result):
    return {round(row["time_s"], 9): row for row in result.trace_rows}


@pytest.mark.parametrize("adapter,field,loss,rate", CASES)
@pytest.mark.parametrize("step", [0.2, 0.1, 0.05])
def test_native_window_uses_absolute_age_and_restores_only_parameters(adapter, field, loss, rate, step):
    spec = _spec(adapter, step)
    baseline = _rows(adapter().run({**spec, "events": {}}))
    result = adapter().run(spec)
    rows = _rows(result)
    for t, row in rows.items():
        active = 4.0 <= t <= 10.0
        assert row["label.degradation_active"] is active
        assert row["event.active_degradation_ids"] == (["aging"] if active else [])
        assert row["label.health_state"] == ("degraded" if active else "nominal")
        coefficient = 0.2 * (1 - math.exp(-rate * (t - 4))) if active else 0.0
        assert row[field] == pytest.approx(baseline[t][field] * (1 - loss * coefficient), rel=1e-10)
        if adapter is EpsUnifiedNativeAdapter:
            assert row["eps.solar_power_w"] == pytest.approx(
                baseline[t]["eps.solar_power_w"] * (1 - 0.25 * coefficient), rel=1e-10,
            )
        if adapter is PropulsionUnifiedNativeAdapter and not active:
            assert row["propulsion.fuel_mass_dot_kg_s"] == pytest.approx(baseline[t]["propulsion.fuel_mass_dot_kg_s"])

    evidence = result.summary["runtime_injection"]
    assert not evidence["failed_direct_application_count"]
    records = evidence["runtime_injection_records"]
    assert {round(rec["time_s"], 9) for rec in records if rec["phase"] == "end"} == {10 + step}
    assert all(rec["time_s"] <= 10 + step + 1e-9 for rec in records)
    # Historical flows remain integrated after returning to nominal performance.
    if adapter is EpsUnifiedNativeAdapter:
        assert rows[14]["eps.battery_storage_j"] < baseline[14]["eps.battery_storage_j"]
    elif adapter is CommDataUnifiedNativeAdapter:
        assert rows[14]["comm_data.storage_level_bits"] > baseline[14]["comm_data.storage_level_bits"]
    else:
        assert rows[14]["propulsion.fuel_mass_kg"] > baseline[14]["propulsion.fuel_mass_kg"]
        assert rows[14]["propulsion.thrust_force_n"] == 0


@pytest.mark.parametrize("adapter,field,loss,rate", CASES)
def test_fractional_window_matches_persistent_raw_frames(adapter, field, loss, rate):
    spec = _spec(adapter, 0.2, start=4.05, end=10.07)
    events = spec["events"]["degradations"]
    if adapter is EpsUnifiedNativeAdapter:
        runtime = EpsPersistentRuntime(eps_configuration({}, 14, 0.2), continuous=True,
                                       degradation_specs=eps_degradation_specs(events, 0.2))
    elif adapter is CommDataUnifiedNativeAdapter:
        runtime = CommDataPersistentRuntime(comm_data_configuration({}, 14, 0.2), continuous=True,
                                            degradation_specs=comm_data_degradation_specs(events, 0.2))
    else:
        runtime = PropulsionPersistentRuntime(spec, continuous=True,
                                              degradation_specs=propulsion_degradation_specs(events, 0.2))
    expected = _rows(adapter().run(spec))
    runtime.prepare()
    rows = {round(row["time_s"], 9): row for stop in (4.0, 6.0, 10.0, 12.0, 14.0)
            for row in runtime.advance_to(stop)}
    runtime.finalize()
    assert rows.keys() == expected.keys()
    for t, row in rows.items():
        assert row[field] == pytest.approx(expected[t][field], rel=1e-10)
        assert row["event.active_degradation_ids"] == (["aging"] if 4.05 <= t <= 10.07 else [])
        assert row["label.degradation_active"] == expected[t]["label.degradation_active"]
    assert abs(rows[4.2][field]) < abs(rows[4.0][field])
    assert abs(rows[10.0][field]) < abs(rows[4.2][field])
    assert rows[10.2][field] == pytest.approx(rows[4.0][field], rel=1e-10)


def test_overlapping_degradations_restore_remaining_open_window():
    adapter = CommDataUnifiedNativeAdapter
    spec = _spec(adapter, 0.2)
    events = spec["events"]["degradations"]
    events[0].pop("end_s")
    events.append({**events[0], "id": "short", "start_s": 5, "duration_s": 2})
    rows = _rows(adapter().run(spec))
    field = "comm_data.transmitter_storage_node_baud_bps"
    assert rows[7]["event.active_degradation_ids"] == ["aging", "short"]
    assert rows[7.2]["event.active_degradation_ids"] == ["aging"]
    for t in (7, 7.2, 14):
        scale = 1 - 0.12 * (1 - math.exp(-0.001 * (t - 4)))
        if t <= 7:
            scale *= 1 - 0.12 * (1 - math.exp(-0.001 * (t - 5)))
        assert rows[t][field] == pytest.approx(rows[4][field] * scale, rel=1e-10)


@pytest.mark.parametrize("dynamic", [True, False])
def test_legacy_solar_command_halves_measured_array_power(dynamic):
    runtime = EpsPersistentRuntime(eps_configuration({"use_simple_solar_panel": dynamic}, 6, 0.1))
    runtime.prepare()
    baseline = runtime.advance_to(4)[-1]
    runtime.apply_command(Telecommand(
        command_id="solar-loss", session_id="eps", session_revision=0,
        operation="eps.fault.inject", target="subsystem.eps",
        parameters={"fault_id": "solar_array_degradation", "severity": 0.5},
        actor_id="operator", actor_role=ActorRole.FAULT_OPERATOR, execute_at_sim_time_s=4.0,
    ))
    rows = runtime.advance_to(6)
    runtime.finalize()
    assert baseline["eps.solar_power_w"] > 0
    assert rows[0]["time_s"] == pytest.approx(4.1)
    for row in rows:
        assert row["label.fault_active"]
        assert row["eps.solar_power_w"] == pytest.approx(baseline["eps.solar_power_w"] / 2)
        assert row["eps.net_power_w"] == pytest.approx(baseline["eps.net_power_w"] - baseline["eps.solar_power_w"] / 2)
