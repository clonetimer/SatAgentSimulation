"""Check true parameter transitions, not just event annotations."""
from copy import deepcopy

import pytest

from sat_sim.capability_registry import get_adapter_for_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import InteractiveSessionSpec
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec

CASES = [
    ("battery", "capacity_loss_pct", "eps.battery.effective_capacity_wh", 0.7),
    ("battery", "internal_resistance_increase_pct", "eps.battery.effective_discharge_efficiency", 0.925),
    ("solar_panel", "efficiency_loss_pct", "eps.solar.array_power_w", 0.8),
    ("solar_panel", "radiation_damage_factor", "eps.solar.array_power_w", 0.8),
    ("reaction_wheel", "friction_increase_pct", "adcs.reaction_wheel.damping_nms_0", 1.2),
    ("reaction_wheel", "bearing_wear_factor", "adcs.reaction_wheel.effective_max_torque_nm_0", 0.9),
]


def make_task(name, effect, step=.1, sample=.5, start=4., end=10.):
    capability = f"component.{name}.v1"
    schema = capability_form_schema(capability)
    form = deepcopy(schema["default_form"])
    form["simulation"].update(duration_s=14., sample_s=sample, step_s=step, solver={"step_s": step})
    form["model"]["target"]["mode"] = "degradation"
    event = next(x["default_event"] for x in schema["event_catalog"]["degradations"] if x["effect"] == effect)
    form["events"]["degradations"] = [dict(event, start_s=start, end_s=end)]
    return capability, normalize_form_task_spec(form)


@pytest.mark.parametrize("name,effect,field,ratio", CASES)
@pytest.mark.parametrize("step,sample", [(.2, 1.), (.1, .5), (.05, .25)])
@pytest.mark.parametrize("start,end", [(4., 10.), (4.15, 10.15)])
def test_offline_and_persistent_window(name, effect, field, ratio, step, sample, start, end):
    capability, task = make_task(name, effect, step, sample, start, end)
    spec = to_runtime_task_spec(task)
    adapter = get_adapter_for_capability(capability)
    expected = adapter.run(spec).trace_rows
    baseline = adapter.run({**spec, "modifiers": {}, "events": {}, "target": {**spec["target"], "mode": "nominal"}}).trace_rows
    assert expected[0][field] > 0
    for before, row in zip(baseline, expected, strict=True):
        active = start <= row["time_s"] <= end
        assert row["label.degradation_active"] == active
        assert row["event.active_degradation_ids"] == ([effect + "_1"] if active else [])
        assert row[field] == pytest.approx(before[field] * (ratio if active else 1.))
    for continuous in (False, True):
        runtime, _ = build_persistent_runtime(InteractiveSessionSpec(
            session_id="clock", capability_id=capability, task_spec=task, continuous=continuous,
            quantum_s=1.,
        ), supervised=False)
        runtime.prepare()
        try:
            live = [row for t in range(1, 15) for row in runtime.advance_to(t)]
            for row, stored in zip(live, expected, strict=True):
                for key in ("time_s", field, "label.degradation_active", "event.active_degradation_ids"):
                    assert row[key] == stored[key]
        finally:
            runtime.abort()


def test_solar_energy_short_window_between_samples():
    cap, task = make_task("solar_panel", "efficiency_loss_pct", sample=1., start=1.2, end=1.6)
    spec = to_runtime_task_spec(task)
    rows = get_adapter_for_capability(cap).run(spec).trace_rows
    assert not any(r["label.degradation_active"] for r in rows)
    assert rows[2]["eps.solar.energy_generated_wh"] == pytest.approx(
        rows[0]["eps.solar.array_power_w"] * (2 - .4 * .2) / 3600)


def test_restored_capacity_cannot_create_energy_below_soc_floor():
    cap, task = make_task("battery", "capacity_loss_pct")
    spec = to_runtime_task_spec(task)
    spec["parameters"].update(capacity_wh=100., initial_soc=.9, min_soc=.3, net_power_w=0.)
    spec["modifiers"]["degradations"][0]["parameters"]["value_pct"] = 80.
    rows = get_adapter_for_capability(cap).run(spec).trace_rows
    assert rows[-1]["eps.battery.effective_capacity_wh"] == 100.
    assert rows[-1]["eps.battery.capacity_loss_energy_wh"] == pytest.approx(70.)
    assert rows[-1]["eps.battery.storage_wh"] == pytest.approx(20.)
    assert rows[-1]["eps.battery.soc"] == pytest.approx(.2)
