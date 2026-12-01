"""Realtime ticks must keep the same component state and profile ordering as offline runs."""
import pytest

from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import InteractiveSessionSpec, Telecommand
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.interactive.sampled_component_runtime import (
    SAMPLED_ADAPTERS, SampledComponentRuntime, sampled_fault_target, sampled_fault_templates,
)


@pytest.mark.parametrize("capability_id", sorted(SAMPLED_ADAPTERS))
@pytest.mark.parametrize("continuous", [False, True])
def test_component_ticks_match_offline_rows(capability_id, continuous):
    params = {
        "component.battery.v1": {"capacity_wh": 160, "initial_soc": 0.6},
        "component.solar_panel.v1": {"max_power_w": 100},
        "component.data_queue.v1": {"generated_profile_bps": [400, 800, 200]},
    }.get(capability_id, {})
    runtime = SampledComponentRuntime(capability_id, {}, params, 2, 0.25, continuous)
    expected = runtime.adapter.run(runtime.spec).trace_rows
    runtime.prepare()
    try:
        rows = []
        for end_time in (0.5, 1.0, 1.5, 2.0):
            runtime.advance_to(end_time)
            rows.extend(runtime.read_delta())
            assert not runtime.read_delta()
        assert all(row.pop("event.active_fault_ids") == [] for row in rows)
        assert tuple(rows) == expected
        if continuous:
            assert runtime.advance_to(2.5)[-1]["time_s"] == 2.5
        else:
            with pytest.raises(ValueError):
                runtime.advance_to(2.5)
    finally:
        runtime.abort()


@pytest.mark.parametrize("capability_id,effect,field,on_value", [
    ("component.reaction_wheel.v1", "rw_jamming", "adcs.reaction_wheel.speed_rad_s_0", 0),
    ("component.heater.v1", "stuck_off", "thermal.heater.power_w", 0),
    ("subsystem.thermal.basic_lumped.v1", "heating_or_rejection_failure", "thermal.radiator.heat_reject_w", 0),
    ("subsystem.payload.source_native.v1", "instrument_failure", "payload.source_native.generated_bps", 0),
])
@pytest.mark.parametrize("continuous", [False, True])
def test_preset_fault_reaches_the_same_physical_adapter(capability_id, effect, field, on_value, continuous):
    runtime, deadline = _fault_runtime(capability_id, effect, continuous, start=0.5, end=1.0)
    assert deadline == (None if continuous else 2)
    runtime.prepare()
    try:
        onset = runtime.advance_to(0.5)[-1]
        restored = runtime.advance_to(1.5)[-1]
        assert onset["label.fault_active"] and onset[field] == on_value
        assert onset["event.active_fault_ids"] == [effect + "_1"]
        assert not restored["label.fault_active"]
        assert not restored["event.active_fault_ids"]
    finally:
        runtime.abort()


def _fault_runtime(capability_id, effect, continuous, *, start, end, parameters=None, temporary=False):
    schema = capability_form_schema(capability_id)
    setup = schema["default_form"]
    setup.pop("capability_id")
    setup["schema_version"] = "1.0.0"
    setup["simulation"].update(duration_s=2.0, sample_s=0.5, step_s=0.1, solver={"step_s": 0.1})
    if not temporary:
        setup["model"]["target"]["mode"] = "fault"
        event = next(row["default_event"] for row in schema["event_catalog"]["faults"] if row["effect"] == effect)
        setup["events"]["faults"] = [{**event, "start_s": start, "end_s": end}]
    setup["parameters"]["values"].update(parameters or {})
    return build_persistent_runtime(InteractiveSessionSpec(
        session_id="preset-test", capability_id=capability_id, task_spec=setup, continuous=continuous,
    ), supervised=False)


@pytest.mark.parametrize("system,effect,field,ratio", [
    ("eps", "generation_storage_distribution_failure", "eps.solar_power_w", .55),
    ("comm_data", "transmitter_rate_loss", "comm_data.transmitter_storage_node_baud_bps", .35),
    ("propulsion", "thrust_or_feed_failure", "propulsion.thrust_force_n", 0),
])
@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("temporary", [False, True])
def test_native_fault_tracks_affected_recorded_frames(system, effect, field, ratio, continuous, temporary):
    pytest.importorskip("Basilisk")
    runtime, _ = _fault_runtime(f"subsystem.{system}.unified_native.v1", effect, continuous,
                                start=.5, end=1.5, temporary=temporary,
                                parameters={"burn_on_time_s": 2} if system == "propulsion" else None)
    runtime.prepare()
    try:
        boundary = runtime.advance_to(.5)[-1]
        if temporary:
            params = {"effect": effect, "duration_s": 1}
            if system != "propulsion":
                params["magnitude"] = 1
            command = Telecommand(
                command_id="native-fault", session_id="preset-test", session_revision=1,
                operation=f"{system}.temporary.fault.inject", target=f"subsystem.{system}",
                actor_id="test", actor_role="fault_operator", execute_at_sim_time_s=.5, parameters=params,
            )
            runtime.apply_command(command)
            with pytest.raises(ValueError, match="上一条临时故障"):
                runtime.apply_command(command)
        onset = runtime.advance_to(1)[0]
        end = runtime.advance_to(1.5)[-1]
        restored = runtime.advance_to(2)[-1]
        assert not boundary["label.fault_active"] and boundary[field] != 0
        assert onset["time_s"] == pytest.approx(.6) and onset["label.fault_active"]
        assert end["label.fault_active"]
        assert onset[field] == pytest.approx(boundary[field] * ratio)
        assert not restored["label.fault_active"] and restored[field] == pytest.approx(boundary[field])
        assert onset["event.active_fault_ids"] == (["interactive:native-fault"] if temporary else [effect + "_1"])
        assert not restored["event.active_fault_ids"]
    finally:
        runtime.abort()


@pytest.mark.parametrize("effect", ["rw_jamming", "rw_motor_failure"])
@pytest.mark.parametrize("continuous", [False, True])
def test_wheel_runtime_injection_preserves_state_and_expires(effect, continuous):
    capability = "component.reaction_wheel.v1"
    runtime, _ = build_persistent_runtime(InteractiveSessionSpec(
        session_id="wheel-fault", capability_id=capability, continuous=continuous,
        task_spec={"simulation": {"duration_s": 4, "sample_s": .5},
                   "parameters": {"values": {"num_wheels": 2, "command_torque_nm": .01}}},
    ), supervised=False)
    command = Telecommand(
        command_id="fault-test", session_id="wheel-fault", session_revision=1,
        operation="wheel.fault.inject", target="component.reaction_wheel",
        actor_id="test", actor_role="fault_operator", execute_at_sim_time_s=.5,
        parameters={"effect": effect, "wheel_index": 0, "duration_s": 1.5},
    )
    runtime.prepare()
    try:
        before = runtime.advance_to(.5)[-1]
        runtime.apply_command(command)
        during = runtime.advance_to(1)[-1]
        after = runtime.advance_to(2.5)[-1]
        speed = "adcs.reaction_wheel.speed_rad_s_0"
        assert before[speed] != 0
        if effect == "rw_jamming":
            assert during[speed] == 0
        else:
            assert during[speed] != 0
        assert during["adcs.reaction_wheel.applied_torque_nm_0"] == 0
        assert during["adcs.reaction_wheel.applied_torque_nm_1"] != 0
        assert during["event.active_fault_ids"] == ["interactive:fault-test"]
        assert after["adcs.reaction_wheel.applied_torque_nm_0"] != 0
        assert not after["event.active_fault_ids"]
        assert not runtime.temporary_faults
    finally:
        runtime.abort()


@pytest.mark.parametrize("capability,effect", [
    (capability, effect)
    for capability in SAMPLED_ADAPTERS
    for effect in sampled_fault_templates(capability)
])
def test_each_sampled_fault_is_consumed_by_a_running_model(capability, effect):
    runtime, _ = _fault_runtime(capability, effect, True, start=.5, end=1.5, temporary=True)
    target = sampled_fault_target(capability)
    command = Telecommand(
        command_id="sampled-fault", session_id="preset-test", session_revision=1,
        operation=target + ".temporary.fault.inject", target=target,
        actor_id="test", actor_role="fault_operator", execute_at_sim_time_s=.5,
        parameters={"effect": effect, "duration_s": 1},
    )
    runtime.prepare()
    try:
        assert not runtime.advance_to(.5)[-1]["event.active_fault_ids"]
        runtime.apply_command(command)
        frames = [row for stop in (1, 1.5, 2, 2.5) for row in runtime.advance_to(stop)]
        assert any(row["label.fault_active"] and row["event.active_fault_ids"] == ["interactive:sampled-fault"]
                   for row in frames)
        assert not frames[-1]["label.fault_active"]
        assert not frames[-1]["event.active_fault_ids"]
    finally:
        runtime.abort()
