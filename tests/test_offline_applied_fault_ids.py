"""Published identifiers follow actual adapter and native write clocks."""
from copy import deepcopy

import pytest

from sat_sim.capability_registry import get_adapter_for_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import InteractiveSessionSpec
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.interactive.sampled_component_runtime import SAMPLED_ADAPTERS
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec


def _task(capability, events):
    schema = capability_form_schema(capability)
    form = deepcopy(schema["default_form"])
    form["simulation"].update(duration_s=4., step_s=.1, sample_s=.5, solver={"step_s": .1})
    form["model"]["target"]["mode"] = "fault"
    if capability.startswith("subsystem.propulsion"):
        form["parameters"]["values"]["burn_on_time_s"] = 4.
    template = next(t["default_event"] for t in schema["event_catalog"]["faults"] if not t.get("persistent"))
    form["events"]["faults"] = [{**template, "id": name, "start_s": start, "end_s": end}
                                for name, start, end in events]
    return normalize_form_task_spec(form)


def test_wheel_motor_default_event_removes_drive_without_jamming():
    cap = "component.reaction_wheel.v1"
    schema = capability_form_schema(cap)
    form = deepcopy(schema["default_form"])
    form["simulation"].update(duration_s=4., step_s=.1, sample_s=.5, solver={"step_s": .1})
    form["model"]["target"]["mode"] = "fault"
    form["parameters"]["values"]["command_torque_nm"] = 0.01
    motor = next(t["default_event"] for t in schema["event_catalog"]["faults"] if t["effect"] == "rw_motor_failure")
    form["events"]["faults"] = [{**motor, "start_s": 1., "end_s": 2.}]
    task = to_runtime_task_spec(normalize_form_task_spec(form))
    rows = get_adapter_for_capability(cap).run(task).trace_rows
    active = [r for r in rows if r["label.fault_active"]]
    assert active and all(r["adcs.reaction_wheel.applied_torque_nm_0"] == 0 for r in active)
    assert active[0]["adcs.reaction_wheel.speed_rad_s_0"] != 0
    assert rows[-1]["adcs.reaction_wheel.applied_torque_nm_0"] > 0


@pytest.mark.parametrize("capability", [
    *sorted(SAMPLED_ADAPTERS),
    "subsystem.eps.unified_native.v1", "subsystem.comm_data.unified_native.v1",
    "subsystem.propulsion.unified_native.v1",
])
def test_fault_ids_compare_offline_and_running_preset_frames(capability):
    task = _task(capability, [("example-event", 1., 2.)])
    rows = get_adapter_for_capability(capability).run(to_runtime_task_spec(task)).trace_rows
    runtime, _ = build_persistent_runtime(InteractiveSessionSpec(
        session_id="check-fault-ids", capability_id=capability, task_spec=task,
        continuous=True, quantum_s=.5,
    ), supervised=False)
    runtime.prepare()
    try:
        live = [row for t in (1., 1.5, 2., 3., 4.) for row in runtime.advance_to(t)]
    finally:
        runtime.abort()
    assert any(row["label.fault_active"] for row in rows)
    for row, realtime in zip(rows, live, strict=True):
        assert row["time_s"] == pytest.approx(realtime["time_s"])
        active = row["label.fault_active"]
        assert row["event.active_fault_ids"] == realtime["event.active_fault_ids"] == (
            ["example-event"] if active else []
        )
        assert active == realtime["label.fault_active"]
        if capability.endswith("unified_native.v1"):
            assert active == (1. < round(row["time_s"], 9) <= 2.)


def test_overlapping_sampled_faults_keep_separate_ids_through_end_frames():
    capability = "component.antenna.v1"
    task = _task(capability, [("a", 1., 2.), ("b", 1.5, 2.5)])
    rows = get_adapter_for_capability(capability).run(to_runtime_task_spec(task)).trace_rows
    assert [row["event.active_fault_ids"] for row in rows if 1 <= row["time_s"] <= 2.5] == [
        ["a"], ["a", "b"], ["b"], [],
    ]
