"""Isolate one installed thruster during a burn and verify the native recorders."""
from copy import deepcopy

import pytest
import yaml
from pathlib import Path

from sat_sim.bsk_engine.installed_thrusters import THRUST_LOSS, VALVE_CLOSED
from sat_sim.capability_registry import get_adapter_for_capability, get_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.subsystem_runtimes import PropulsionPersistentRuntime


SUBSYSTEM = "subsystem.propulsion.unified_native.v1"
WHOLE = "whole_spacecraft.unified_native.v1"


def _case(capability, kind, effect, unit):
    if capability == WHOLE:
        spec = yaml.safe_load(Path("examples/whole_spacecraft_unified_native_propulsion.yaml").read_text(encoding="utf-8"))
        spec["parameters"]["values"].update(propulsion_burn_start_s=2, propulsion_burn_on_time_s=7, initial_soc=0.9)
    else:
        spec = {"capability_id": capability, "simulation": {}, "parameters": {"values": {"burn_on_time_s": 9}}}
    spec["simulation"].update(duration_s=12, step_s=0.2, sample_s=0.2)
    catalog = capability_form_schema(capability)["event_catalog"]
    event = deepcopy(next(x["default_event"] for x in catalog[kind + "s"] if x["effect"] == effect))
    event.update(start_s=4.0, end_s=6.0)
    event["parameters"]["unit"] = unit
    if kind == "degradation":
        event["parameters"]["loss_fraction"] = 0.4
    spec["events"] = {kind + "s": [event]}
    return spec


def _run(capability, spec):
    adapter = get_adapter_for_capability(capability)
    contract = get_capability(capability)
    assert not [i for i in adapter.validate(spec, contract.data) if i.severity == "error"]
    return {round(row["time_s"], 9): row for row in adapter.run(spec, contract.data).trace_rows}


@pytest.mark.parametrize("capability", [SUBSYSTEM, WHOLE])
@pytest.mark.parametrize(("kind", "effect", "unit", "ratio"), [
    ("fault", VALVE_CLOSED, 1, 0.0), ("degradation", THRUST_LOSS, 2, 0.6),
])
def test_installed_unit_window_matches_native_force_and_fuel_flow(capability, kind, effect, unit, ratio):
    spec = _case(capability, kind, effect, unit)
    rows = _run(capability, spec)
    baseline = _run(capability, {**spec, "events": {}})
    target = unit - 1
    for t in (3.8, 4.0, 5.0, 6.0, 6.2, 7.0):
        active = 4 <= t <= 6
        row = rows[t]
        scale = ratio if active else 1
        ids = [spec["events"][kind + "s"][0]["id"]] if active else []
        assert row[f"event.active_{kind}_ids"] == ids
        assert row[f"propulsion.thruster_available_ratio_{target}"] == pytest.approx(scale)
        assert row[f"propulsion.thrust_force_n_{target}"] == pytest.approx(scale)
        assert row[f"propulsion.thrust_force_n_{1 - target}"] == pytest.approx(1)
        rate = "propulsion.fuel_mass_dot_kg_s"
        assert row[rate] == pytest.approx(baseline[t][rate] * ((1 + scale) / 2))
        if capability == WHOLE:
            assert row["propulsion.electrical_power_w"] == pytest.approx(20 if not scale else 40)
    assert rows[12]["propulsion.fuel_mass_kg"] > baseline[12]["propulsion.fuel_mass_kg"]
    if capability == SUBSYSTEM:
        runtime = PropulsionPersistentRuntime(spec, continuous=True)
        runtime.prepare()
        streamed = {round(r["time_s"], 9): r for t in (4, 6, 8, 12) for r in runtime.advance_to(t)}
        runtime.finalize()
        for t, row in rows.items():
            for key in ("propulsion.thrust_force_n_0", "propulsion.thrust_force_n_1",
                        "propulsion.fuel_mass_kg", f"event.active_{kind}_ids"):
                assert streamed[t][key] == row[key]


@pytest.mark.parametrize("capability", [SUBSYSTEM, WHOLE])
@pytest.mark.parametrize("unit", [0, 2, True, 1.5])
def test_uninstalled_thruster_rejected(capability, unit):
    spec = _case(capability, "fault", VALVE_CLOSED, unit)
    spec["parameters"]["values"]["propulsion_thruster_count"] = 1
    adapter = get_adapter_for_capability(capability)
    assert any(issue.code == "installed_thruster" for issue in adapter.validate(spec))


def test_whole_event_never_enables_absent_propulsion():
    spec = _case(WHOLE, "degradation", THRUST_LOSS, 1)
    spec["parameters"]["values"]["propulsion_enabled"] = False
    assert any(issue.code == "installed_thruster" for issue in get_adapter_for_capability(WHOLE).validate(spec))


def test_closure_does_not_replay_an_expired_pulse_and_preserves_concurrent_limits():
    spec = _case(SUBSYSTEM, "fault", VALVE_CLOSED, 2)
    spec["parameters"]["values"]["burn_on_time_s"] = 5
    spec["events"]["degradations"] = [{
        "id": "slow", "effect": THRUST_LOSS, "start_s": 2.0, "end_s": 7.0,
        "parameters": {"unit": 2}, "magnitude": 0.25,
    }]
    rows = _run(SUBSYSTEM, spec)
    assert rows[3]["propulsion.thrust_force_n_1"] == pytest.approx(0.75)
    assert rows[4]["propulsion.thrust_force_n_1"] == 0
    assert rows[6.2]["propulsion.thruster_available_ratio_1"] == pytest.approx(0.75)
    assert rows[7.2]["propulsion.thruster_available_ratio_1"] == pytest.approx(1)
    assert all(not row["propulsion.thrust_force_n_1"] for t, row in rows.items() if t >= 4)
