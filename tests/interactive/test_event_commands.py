from copy import deepcopy

import pytest

from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.command_catalog import CommandCatalog, CommandValidationError
from sat_sim.interactive.event_commands import compile_event, event_support
from sat_sim.interactive.models import ActorRole, InteractiveSessionSpec, Telecommand
from sat_sim.interactive.runtime_factory import APPROVED_CAPABILITY_IDS, build_persistent_runtime
from sat_sim.unified_agent import normalize_form_task_spec

WHOLE = "whole_spacecraft.unified_native.v1"
ADCS = "subsystem.adcs_unified_native.v1"


def command(kind, effect, **params):
    return Telecommand(
        command_id="test-" + effect, session_id="adapter-session", session_revision=2,
        operation="session.event.inject", target="session",
        parameters={"kind": kind, "effect": effect, "duration_s": 2., "parameters": params},
        actor_id="operator-1", actor_role=ActorRole.FAULT_OPERATOR, execute_at_sim_time_s=.5,
    )


def test_catalog_default_events_and_authority():
    contracts = CommandCatalog.default()
    for cap in APPROVED_CAPABILITY_IDS:
        support = event_support(cap)
        for kind in ("fault", "degradation"):
            for effect in support["temporary_" + kind + "s"]:
                cmd = command(kind, effect)
                contracts.validate(cmd)
                event = compile_event(cap, cmd, .5, .1, 5.)
                assert event["start_s"] == .5 and event["end_s"] == 2.5
                assert event["id"] == "interactive:" + cmd.command_id
    with pytest.raises(CommandValidationError):
        contracts.validate(cmd.model_copy(update={"actor_role": ActorRole.OPERATOR}))


@pytest.mark.parametrize("params", [{"unit": 0}, {"unit": True}, {"unit": 5},
                                     {"remaining_ratio": float("nan")}, {"branch": "bus"}])
def test_reject_bad_parameters_before_injection(params):
    with pytest.raises(ValueError):
        compile_event(WHOLE, command("degradation", "adcs_cmg_rate_loss", **params), 1., .1, 6.)


def build(cap, continuous=False, values=None, duration=5., planned=None):
    form = deepcopy(capability_form_schema(cap)["default_form"])
    form["simulation"].update(duration_s=duration, sample_s=.5, step_s=.1, solver={"step_s": .1})
    form["parameters"]["values"].update(values or {})
    if planned:
        form["model"]["target"]["mode"] = planned["event_type"]
        form["events"][planned["event_type"] + "s"] = [planned]
    return build_persistent_runtime(InteractiveSessionSpec(
        session_id="adapter-session", capability_id=cap, task_spec=normalize_form_task_spec(form),
        continuous=continuous, quantum_s=.5,
    ), supervised=False)[0]


@pytest.mark.parametrize("cap", [ADCS, WHOLE])
@pytest.mark.parametrize("continuous", [False, True])
def test_same_frame_targeted_effect_and_recovery(cap, continuous):
    runtime = build(cap, continuous, {"active_attitude_actuator": "cmg_pyramid"})
    cmd = command("degradation", "adcs_cmg_rate_loss", unit=2, remaining_ratio=.25)
    invalid = command("fault", "adcs_mtb_coil_open", unit=1)
    try:
        runtime.prepare()
        base = runtime.advance_to(.5)[-1]
        runtime.apply_command(invalid)
        runtime.apply_command(cmd)
        rows = [runtime.advance_to(1.)[-1]]
        assert invalid.command_id in runtime.take_command_rejections()
        rows.extend(runtime.advance_to(4.))
        for row in rows:
            active = 1. <= row["time_s"] <= 3.
            assert row["event.active_degradation_ids"] == (["interactive:" + cmd.command_id] if active else [])
            assert not row["event.active_fault_ids"]
            field = "adcs.cmg.drive_limit_rad_s_1"
            assert row[field] == pytest.approx(base[field] * (.25 if active else 1.))
            assert row["adcs.cmg.drive_limit_rad_s_0"] == base["adcs.cmg.drive_limit_rad_s_0"]
        runtime.finalize()
    finally:
        runtime.abort()
