"""Temporary degradation must change the same model state as a scheduled loss."""
from copy import deepcopy

import pytest

from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import InteractiveSessionSpec, Telecommand
from sat_sim.interactive.runtime_factory import SAMPLED_PRESET_FAULT_CAPABILITIES, build_persistent_runtime
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec


def task_for(capability, event=None):
    form = deepcopy(capability_form_schema(capability)["default_form"])
    form["simulation"].update(duration_s=5., sample_s=.5, step_s=.1, solver={"step_s": .1}, seed=976)
    if capability == "component.data_queue.v1":
        form["parameters"]["values"].update(initial_queue_bits=10000., downlink_bps=500.)
    if capability == "component.imu.v1":
        form["parameters"]["values"].update(measurement_period_s=.25, measurement_delay_s=.5)
    if capability == "component.star_tracker.v1":
        form["parameters"]["values"].update(frame_period_s=.25, exposure_time_s=.1, output_delay_s=.25)
    if event:
        form["model"]["target"]["mode"] = "degradation"
        form["events"]["degradations"] = [dict(event, start_s=.6, end_s=3.1)]
    return normalize_form_task_spec(form)


def command(effect, duration_s=2.5):
    return Telecommand(
        command_id="lower", session_id="sampled", session_revision=1,
        operation="session.event.inject", target="session", actor_id="test", actor_role="fault_operator",
        execute_at_sim_time_s=.6, parameters={"kind": "degradation", "effect": effect, "duration_s": duration_s},
    )


def run_live(capability, effect, continuous=False):
    runtime, _ = build_persistent_runtime(InteractiveSessionSpec(
        session_id="sampled", capability_id=capability, task_spec=task_for(capability),
        quantum_s=.5, continuous=continuous,
    ), supervised=False)
    runtime.prepare()
    try:
        live = list(runtime.advance_to(.6))
        runtime.apply_command(command(effect))
        for t in (1., 1.5, 2., 2.5, 3., 3.5, 4., 4.5, 5.):
            live.extend(runtime.advance_to(t))
        assert runtime.live_degradations == {"raw": [], "parsed": []}
        return runtime.adapter, live
    finally:
        runtime.abort()


def measurements(row):
    return {k: v for k, v in row.items() if not k.startswith(("label.", "event.")) and k not in ("task_id", "mode")}


@pytest.mark.parametrize("capability", sorted(SAMPLED_PRESET_FAULT_CAPABILITIES))
def test_all_live_degradations_match_offline_physics(capability):
    templates = capability_form_schema(capability)["event_catalog"]["degradations"]
    assert templates
    for item in templates:
        effect = item["effect"]
        for continuous in (False, True):
            adapter, live = run_live(capability, effect, continuous)
            expected = adapter.run(to_runtime_task_spec(task_for(capability, item["default_event"]))).trace_rows
            nominal = adapter.run(to_runtime_task_spec(task_for(capability))).trace_rows
            assert any(measurements(a) != measurements(b) for a, b in zip(expected, nominal, strict=True)), effect
            assert any(row["label.degradation_active"] for row in live), effect
            assert not live[-1]["label.degradation_active"]
            for row, reference in zip(live, expected, strict=True):
                active = reference["label.degradation_active"]
                assert row["event.active_degradation_ids"] == (["interactive:lower"] if active else [])
                assert row["label.degradation_active"] == active
                assert measurements(row) == measurements(reference), effect


def test_live_and_preset_capacity_loss_use_strongest_value_and_expire_independently():
    capability = "component.battery.v1"
    event = next(i["default_event"] for i in capability_form_schema(capability)["event_catalog"]["degradations"]
                 if i["effect"] == "capacity_loss_pct")
    task = task_for(capability, event)
    runtime, _ = build_persistent_runtime(InteractiveSessionSpec(
        session_id="sampled", capability_id=capability, task_spec=task, quantum_s=.5,
    ), supervised=False)
    runtime.prepare()
    field = "eps.battery.effective_capacity_wh"
    try:
        nominal = runtime.advance_to(.5)[-1][field]
        assert runtime.advance_to(1.)[-1][field] == pytest.approx(.7 * nominal)
        request = command("capacity_loss_pct", 1.)
        request.parameters["parameters"] = {"value_pct": 50.}
        runtime.apply_command(request)
        both = runtime.advance_to(2.)[-1]
        assert both[field] == pytest.approx(.5 * nominal)
        assert both["event.active_degradation_ids"] == [event["id"], "interactive:lower"]
        assert runtime.advance_to(2.5)[-1][field] == pytest.approx(.7 * nominal)
        assert runtime.advance_to(3.5)[-1][field] == nominal
        with pytest.raises(ValueError, match="超过"):
            runtime.apply_command(command("capacity_loss_pct", 2.))
        assert runtime.advance_to(5.)[-1][field] == nominal
    finally:
        runtime.abort()
