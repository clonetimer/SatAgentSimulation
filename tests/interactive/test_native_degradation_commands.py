"""Exercise timed events against the *running* native integration task."""
from copy import deepcopy

import pytest

from sat_sim.bsk_engine.installed_thrusters import THRUST_LOSS, VALVE_CLOSED
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import ActorRole, InteractiveSessionSpec, Telecommand
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.unified_agent import normalize_form_task_spec


def _runtime(name, continuous, preset=None):
    cap = f"subsystem.{name}.unified_native.v1"
    catalog = capability_form_schema(cap)
    form = deepcopy(catalog["default_form"])
    form["simulation"].update(duration_s=12., sample_s=.2, step_s=.2, solver={"step_s": .2})
    if name == "propulsion":
        form["parameters"]["values"]["burn_on_time_s"] = 10.
    if preset:
        event = next(x["default_event"] for x in catalog["event_catalog"]["degradations"] if x["effect"] == preset)
        form["model"]["target"]["mode"] = "degradation"
        form["events"]["degradations"] = [{**event, "id": "preset", "start_s": 1., "end_s": 7.}]
    spec = InteractiveSessionSpec(
        session_id="live-native", capability_id=cap, task_spec=normalize_form_task_spec(form),
        continuous=continuous, quantum_s=.2,
    )
    return build_persistent_runtime(spec, supervised=False)[0]


def _command(effect, command_id="test", **params):
    kind = "fault" if effect == VALVE_CLOSED else "degradation"
    return Telecommand(
        command_id=command_id, session_id="live-native", session_revision=1,
        operation="session.event.inject", target="session", actor_id="operator",
        actor_role=ActorRole.FAULT_OPERATOR, execute_at_sim_time_s=2.,
        parameters={"kind": kind, "effect": effect, "duration_s": 2., "parameters": params},
    )


@pytest.mark.parametrize("name,effect,field", [
    ("eps", "energy_margin_degradation", "eps.battery_capacity_j"),
    ("comm_data", "transmitter_rate_degradation", "comm_data.transmitter_storage_node_baud_bps"),
    ("propulsion", "performance_degradation", "propulsion.thrust_force_n"),
])
@pytest.mark.parametrize("continuous", [True, False])
def test_live_degradation_and_recovery(name, effect, field, continuous):
    runtime = _runtime(name, continuous)
    runtime.prepare()
    baseline = runtime.advance_to(2.)[-1]
    runtime.apply_command(_command(effect))
    rows = runtime.advance_to(4.)
    assert all(r["event.active_degradation_ids"] == ["interactive:test"] for r in rows)
    assert 0 < abs(rows[-1][field]) < abs(rows[0][field]) < abs(baseline[field])
    recovered = runtime.advance_to(5.)[0]
    assert recovered["time_s"] == pytest.approx(4.2)
    assert recovered[field] == pytest.approx(baseline[field], rel=1e-10)
    assert not recovered["event.active_degradation_ids"]
    assert not runtime._faults.degradation_specs
    runtime.apply_command(_command(effect, "again"))
    assert runtime.advance_to(7.)[-1][field] == pytest.approx(rows[-1][field], rel=1e-10)
    runtime.finalize()


def test_preset_and_live_recover_independently():
    effect = "energy_margin_degradation"
    runtime = _runtime("eps", True, preset=effect)
    runtime.prepare()
    field = "eps.battery_capacity_j"
    baseline = runtime.advance_to(2.)[0][field]
    runtime.apply_command(_command(effect))
    both = runtime.advance_to(4.)[-1]
    assert both["event.active_degradation_ids"] == ["preset", "interactive:test"]
    one = runtime.advance_to(7.)[0]
    assert one["event.active_degradation_ids"] == ["preset"]
    assert both[field] < one[field] < baseline
    final = runtime.advance_to(8.)[0]
    assert not final["event.active_degradation_ids"]
    assert final[field] == baseline
    runtime.finalize()


def test_targeted_thruster_live_fault_and_degradation_use_independent_windows():
    runtime = _runtime("propulsion", True)
    runtime.prepare()
    runtime.advance_to(2.)
    with pytest.raises(ValueError):
        runtime.apply_command(_command(VALVE_CLOSED, "bad", unit=3))
    runtime.apply_command(_command(VALVE_CLOSED, "closed", unit=1))
    runtime.advance_to(3.)
    runtime.apply_command(_command(THRUST_LOSS, "loss", unit=2, loss_fraction=.25))
    combined, separate, recovered = [runtime.advance_to(t)[-1] for t in (4., 5., 6.)]
    assert combined["event.active_fault_ids"] == ["interactive:closed"]
    assert combined["event.active_degradation_ids"] == ["interactive:loss"]
    assert combined["propulsion.thrust_force_n_0"] == 0.
    assert combined["propulsion.thrust_force_n_1"] == pytest.approx(.75)
    assert not separate["event.active_fault_ids"]
    assert separate["propulsion.thrust_force_n_0"] == pytest.approx(1.)
    assert separate["propulsion.thrust_force_n_1"] == pytest.approx(.75)
    assert not recovered["event.active_degradation_ids"]
    assert recovered["propulsion.thrust_force_n_1"] == pytest.approx(1.)
    assert not runtime.ctx.modules["thruster_effects"].events
    assert not runtime.ctx.base_parameters["runtime_injection_records"]
    runtime.finalize()
