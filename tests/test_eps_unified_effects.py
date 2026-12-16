from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import yaml
import pytest

from sat_sim.adapters.subsystem_eps_unified_native import EpsUnifiedNativeAdapter
from sat_sim.capability_registry import get_capability


def _spec(mode: str, kind: str | None = None, effect: str | None = None) -> dict:
    spec = yaml.safe_load(Path("examples/subsystem_eps_unified_native_nominal.yaml").read_text(encoding="utf-8"))
    spec["simulation"]["duration_s"] = 30.0
    spec["outputs"]["telemetry_streams"] = []
    spec["model"]["target"]["mode"] = mode
    if kind and effect:
        spec["events"] = {
            kind: [{
                "modifier_type": effect,
                "start_s": 10.0,
                "duration_s": 9.5,
                "magnitude": 0.8,
            }]
        }
    return spec


def _at(result, time_s: float) -> dict:
    return min(result.trace_rows, key=lambda row: abs(float(row["time_s"]) - time_s))


def _trip_spec(branch, **settings):
    spec = _spec("fault")
    spec["simulation"]["duration_s"] = 10.
    spec["parameters"]["values"].update(
        {"initial_soc": .85, "heater_power_w": 6., "solar_power_w": 0., "use_simple_solar_panel": False, **settings}
    )
    spec["events"] = {"faults": [{
        "effect": "eps_branch_trip", "event_type": "fault", "id": "trip", "target": "unified_native_eps",
        "parameters": {"branch": branch}, "start_s": 2., "end_s": 5.,
    }]}
    return spec


@pytest.mark.parametrize("branch", ["payload", "adcs", "comm", "heater"])
def test_branch_trip_isolates_connected_load_and_preserves_energy(branch):
    spec = _trip_spec(branch)
    adapter = EpsUnifiedNativeAdapter()
    assert not adapter.validate(spec)
    result = adapter.run(spec)
    spec.pop("events")
    spec["model"]["target"]["mode"] = "nominal"
    nominal = adapter.run(spec)
    assert result.summary["runtime_injection"]["actual_basilisk_application_count"] == 2
    saved = 0.
    for row, baseline in zip(result.trace_rows, nominal.trace_rows, strict=True):
        active = 2 < row["time_s"] <= 5
        assert row["label.fault_active"] is active
        assert row["eps.pdu_shed_reason"] == (f"{branch}_channel_trip" if active else "none")
        for other in ("payload", "comm", "adcs", "heater"):
            enabled = other != branch or not active
            assert row[f"eps.pdu.{other}_enabled"] == int(enabled)
            key = f"eps.pdu.{other}_delivered_power_w"
            assert baseline[key] > 0
            assert row[key] == (baseline[key] if enabled else 0)
        delta = baseline[f"eps.pdu.{branch}_delivered_power_w"] if active else 0.
        saved += delta
        assert row["eps.net_power_w"] == pytest.approx(baseline["eps.net_power_w"] + delta)
        assert row["eps.battery_storage_j"] == pytest.approx(baseline["eps.battery_storage_j"] + saved)
        for field in ("eps.battery_capacity_j", "eps.solar_power_w", "eps.bus_load_w"):
            assert row[field] == baseline[field]


@pytest.mark.parametrize("branch", ["bus", "heater", "missing", None])
def test_branch_trip_rejects_invalid_or_uninstalled_target(branch):
    spec = _trip_spec(branch, heater_power_w=0.)
    adapter = EpsUnifiedNativeAdapter()
    assert any(issue.path.endswith("parameters.branch") for issue in adapter.validate(spec))
    with pytest.raises(ValueError, match="支路"):
        adapter.run(spec)


def test_branch_trip_interrupts_installed_load_with_power_limit_and_delayed_recovery():
    from sat_sim.adapters.subsystem_eps_unified_native import eps_configuration, eps_fault_specs
    from sat_sim.interactive.subsystem_runtimes import EpsPersistentRuntime

    spec = _trip_spec("heater", heater_power_w=0., power_sink_branch="heater", power_sink_base_w=10.,
                      pdu_branch_power_limits_w={"heater": 6.}, pdu_restore_delay_s=2.)
    adapter = EpsUnifiedNativeAdapter()
    assert not adapter.validate(spec)
    offline = adapter.run(spec).trace_rows
    runtime = EpsPersistentRuntime(eps_configuration(spec["parameters"]["values"], 10., 1.),
                                   fault_specs=eps_fault_specs(spec["events"]["faults"], None))
    runtime.prepare()
    try:
        live = [row for t in (2, 5, 6, 10) for row in runtime.advance_to(t)]
    finally:
        runtime.finalize()
    for row, live_row in zip(offline, live, strict=True):
        t = row["time_s"]
        unpowered = 2 < t <= 7
        assert row["eps.power_sink.demand_w"] == (0 if unpowered else 10)
        assert row["eps.pdu.heater_delivered_power_w"] == (0 if unpowered else 6)
        assert row["eps.net_power_w"] == (-88 if unpowered else -94)
        if 5 < t <= 7:
            assert row["eps.pdu_shed_reason"] == "heater_waiting_recovery"
        assert live_row["event.active_fault_ids"] == (["trip"] if 2 < t <= 5 else [])
        for key in ("time_s", "eps.pdu.heater_enabled", "eps.pdu.heater_delivered_power_w", "eps.battery_storage_j",
                    "eps.pdu_shed_reason", "eps.net_power_w", "label.fault_active"):
            assert live_row[key] == row[key]


def test_eps_unified_fault_and_degradation_use_direct_basilisk_injection(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "matplotlib"))
    adapter = EpsUnifiedNativeAdapter()
    contract = get_capability(adapter.capability_id)
    nominal = adapter.run(_spec("nominal"), contract.data)
    fault_spec = _spec("fault", "faults", "generation_storage_distribution_failure")
    degradation_spec = _spec("degradation", "degradations", "energy_margin_degradation")
    assert not [issue for issue in adapter.validate(fault_spec, contract.data) if issue.severity == "error"]
    assert not [issue for issue in adapter.validate(degradation_spec, contract.data) if issue.severity == "error"]

    fault = adapter.run(fault_spec, contract.data)
    degradation = adapter.run(degradation_spec, contract.data)
    baseline = _at(nominal, 15.0)
    fault_active = _at(fault, 15.0)
    degradation_active = _at(degradation, 15.0)
    assert fault_active["label.fault_active"] is True
    assert degradation_active["label.degradation_active"] is True
    assert fault_active["eps.battery_capacity_j"] < baseline["eps.battery_capacity_j"]
    assert fault_active["eps.solar_power_w"] < baseline["eps.solar_power_w"]
    assert baseline["eps.payload_load_enabled_w"] > 0.0
    assert fault_active["eps.payload_load_enabled_w"] == pytest.approx(0.0, abs=1e-9)
    assert fault_active["eps.pdu_payload_channel_enabled"] is False
    assert "payload_channel_trip" in fault_active["eps.pdu_shed_reason"]
    assert degradation_active["eps.battery_capacity_j"] < baseline["eps.battery_capacity_j"]
    assert degradation_active["eps.solar_power_w"] < baseline["eps.solar_power_w"]
    assert degradation_active["eps.net_power_w"] < baseline["eps.net_power_w"]
    assert _at(fault, 25.0)["label.health_state"] == "nominal"
    for result in (fault, degradation):
        injection = result.summary["runtime_injection"]
        assert injection["actual_basilisk_application_count"] > 0
        assert injection["failed_direct_application_count"] == 0
        assert injection["unsupported_runtime_injection_count"] == 0


def test_eps_unified_rejects_unknown_effect() -> None:
    adapter = EpsUnifiedNativeAdapter()
    spec = deepcopy(_spec("fault", "faults", "invented_eps_fault"))
    issues = adapter.validate(spec, get_capability(adapter.capability_id).data)
    assert any(issue.severity == "error" and "unsupported" in issue.message for issue in issues)



def test_eps_rejects_invalid_event_severity() -> None:
    adapter = EpsUnifiedNativeAdapter()
    spec = _spec("fault", "faults", "generation_storage_distribution_failure")
    spec["events"]["faults"][0]["magnitude"] = -0.1
    issues = adapter.validate(spec, get_capability(adapter.capability_id).data)
    assert any(issue.severity == "error" and issue.code == "range" for issue in issues)
