from __future__ import annotations

from importlib.resources import files
import json
from pathlib import Path

import pytest

from sat_sim.interactive.command_catalog import CommandCatalog, CommandValidationError
from sat_sim.interactive.models import Telecommand


def test_packaged_default_matrix_matches_source_contract_bytes() -> None:
    resource = files("sat_sim.interactive").joinpath("realtime_capability_matrix.json")
    source = Path(__file__).resolve().parents[2] / "configs/interactive/realtime_capability_matrix.json"
    assert resource.read_bytes() == source.read_bytes()


def test_explicit_matrix_path_remains_supported(tmp_path: Path) -> None:
    payload = json.loads(files("sat_sim.interactive").joinpath("realtime_capability_matrix.json").read_text(encoding="utf-8"))
    payload["initial_release_capabilities"][0]["commands"][0]["operation"] = "session.custom.set"
    path = tmp_path / "custom-matrix.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert "session.custom.set" in CommandCatalog.from_matrix(path).operations()
    assert "session.mode.set" not in CommandCatalog.from_matrix(path).operations()
    assert "session.mode.set" in CommandCatalog.default().operations()
    assert "session.custom.set" not in CommandCatalog.default().operations()


def test_missing_default_packaged_matrix_fails_closed(tmp_path: Path, monkeypatch) -> None:
    import sat_sim.interactive.command_catalog as module

    monkeypatch.setattr(module, "files", lambda package: tmp_path)
    with pytest.raises(FileNotFoundError, match="realtime_capability_matrix.json"):
        CommandCatalog.default()


def _command(operation: str, target: str, parameters: dict, role: str = "operator") -> Telecommand:
    return Telecommand(
        command_id="catalog-command", session_id="session-1", session_revision=2,
        operation=operation, target=target, parameters=parameters,
        actor_id="actor-1", actor_role=role, execute_at_sim_time_s=0.5,
    )


def test_catalog_loads_all_registered_operations() -> None:
    catalog = CommandCatalog.default()
    from sat_sim.interactive.sampled_component_runtime import SAMPLED_ADAPTERS, sampled_fault_target

    sampled = {sampled_fault_target(capability) + ".temporary.fault.inject" for capability in SAMPLED_ADAPTERS}
    assert len(catalog.operations()) == 62 + len(sampled)
    for action in ("plan","execute","pause","resume","cancel"):
        params = {"action":action}
        if action=="plan":
            params.update(method="hohmann",target_altitude_km=505.)
        contract = catalog.validate(_command("propulsion.transfer.set","whole_spacecraft",params))
        assert "transfer.phase" in contract.effect_fields
    event = catalog.get("session.event.inject")
    assert event.target == "session" and event.required_role.value == "fault_operator"
    assert set(event.effect_fields) == {"event.active_fault_ids", "event.active_degradation_ids"}
    assert sampled <= set(catalog.operations())
    switch = catalog.validate(_command("adcs.actuator.set", "subsystem.adcs", {"actuator": "cmg_pyramid"}))
    assert "adcs.actuator.primary_code" in switch.effect_fields
    assert {
        "session.mode.set", "adcs.target.set", "eps.load.set", "comm_data.downlink.set", "comm_data.station.set",
        "thermal.heater.control.set", "thermal.heater.parameters.set", "propulsion.burn.set",
        "adcs.strategy.set", "eps.branch.limit.set", "mission.timeline.load", "mission.timeline.control.set",
        "wheel.fault.inject", "adcs.temporary.fault.inject",
        "eps.temporary.fault.inject", "comm_data.temporary.fault.inject", "propulsion.temporary.fault.inject",
    } <= set(catalog.operations())


def test_temporary_fault_command_requires_fault_operator_and_positive_duration() -> None:
    catalog = CommandCatalog.default()
    params = {"effect": "gyro_bias_step", "duration_s": 1.5, "bias_step_deg_s": [0.2, 0, 0]}
    contract = catalog.validate(_command("session.fault.inject", "whole_spacecraft", params, role="fault_operator"))
    assert "event.active_fault_ids" in contract.effect_fields
    with pytest.raises(CommandValidationError, match="cannot execute"):
        catalog.validate(_command("session.fault.inject", "whole_spacecraft", params))
    with pytest.raises(CommandValidationError) as captured:
        catalog.validate(_command("session.fault.inject", "whole_spacecraft", {**params, "duration_s": 0}, role="fault_operator"))
    assert captured.value.reason_code == "PARAMETER_VALIDATION_FAILED"


def test_mission_timeline_commands_are_operator_scoped_and_validate_schedule_shape() -> None:
    catalog = CommandCatalog.default()
    load = catalog.validate(_command(
        "mission.timeline.load", "whole_spacecraft",
        {"schedule": [[1.0, 1], [5.0, 2], [9.0, 3]]},
    ))
    assert load.required_role.value == "operator"
    assert load.units == {"schedule": "s,mode_code"}
    assert {"mission.timeline.status", "mission.timeline.total_steps"} <= set(load.effect_fields)
    control = catalog.validate(_command(
        "mission.timeline.control.set", "whole_spacecraft", {"action": "pause"},
    ))
    assert control.effect_fields == (
        "mission.timeline.status", "mission.timeline.completed_steps", "mission.timeline.remaining_steps",
    )
    for parameters in ({"schedule": [[1.0]]}, {"schedule": []}):
        with pytest.raises(CommandValidationError) as captured:
            catalog.validate(_command("mission.timeline.load", "whole_spacecraft", parameters))
        assert captured.value.reason_code == "PARAMETER_VALIDATION_FAILED"
    with pytest.raises(CommandValidationError) as captured:
        catalog.validate(_command(
            "mission.timeline.control.set", "whole_spacecraft", {"action": "hold"},
        ))
    assert captured.value.reason_code == "PARAMETER_VALIDATION_FAILED"


def test_eps_load_command_accepts_the_native_adcs_power_branch() -> None:
    contract = CommandCatalog.default().validate(_command(
        "eps.load.set", "subsystem.eps", {"load_id": "adcs", "enabled": False},
    ))
    assert contract.required_role.value == "operator"
    assert contract.target == "subsystem.eps"
    assert {"eps.pdu.adcs_enabled", "eps.loads.adcs_power_w"} <= set(contract.effect_fields)


def test_eps_branch_limit_command_is_operator_scoped_and_range_checked() -> None:
    catalog = CommandCatalog.default()
    contract = catalog.validate(_command(
        "eps.branch.limit.set", "whole_spacecraft",
        {"branch": "adcs", "limit_w": 25.0},
    ))
    assert contract.required_role.value == "operator"
    assert contract.units == {"limit_w": "W"}
    assert {"eps.pdu.adcs_limit_w", "eps.pdu.adcs_requested_power_w",
            "eps.pdu.adcs_delivered_power_w", "eps.pdu.adcs_limited_power_w"} <= set(contract.effect_fields)
    cases = [
        (_command("eps.branch.limit.set", "whole_spacecraft",
                  {"branch": "unknown", "limit_w": 25.0}), "PARAMETER_VALIDATION_FAILED"),
        (_command("eps.branch.limit.set", "whole_spacecraft",
                  {"branch": "adcs", "limit_w": 501.0}), "PARAMETER_VALIDATION_FAILED"),
        (_command("eps.branch.limit.set", "subsystem.eps",
                  {"branch": "adcs", "limit_w": 25.0}), "TARGET_MISMATCH"),
    ]
    for command, reason in cases:
        with pytest.raises(CommandValidationError) as captured:
            catalog.validate(command)
        assert captured.value.reason_code == reason


def test_thermal_heater_commands_are_operator_scoped_and_range_checked() -> None:
    catalog = CommandCatalog.default()
    control = catalog.validate(_command(
        "thermal.heater.control.set", "whole_spacecraft", {"mode": "auto"},
    ))
    assert {"thermal.heater.heater_on", "thermal.heater.power_w",
            "thermal.heater_loop.electronics.power_w"}.issubset(control.effect_fields)
    assert "circuit" not in control.parameter_schema["required"]
    catalog.validate(_command("thermal.heater.sensor.set", "whole_spacecraft",
                              {"circuit": "electronics", "sensor": "battery"}))
    parameters = catalog.validate(_command(
        "thermal.heater.parameters.set", "whole_spacecraft",
        {"setpoint_k": 300.0, "hysteresis_k": 4.0, "power_w": 20.0},
    ))
    assert parameters.units == {"setpoint_k": "K", "hysteresis_k": "K", "power_w": "W"}
    cases = [
        (_command("thermal.heater.control.set", "whole_spacecraft", {"mode": "manual"}), "PARAMETER_VALIDATION_FAILED"),
        (_command("thermal.heater.parameters.set", "whole_spacecraft",
                  {"setpoint_k": 311.0, "hysteresis_k": 4.0, "power_w": 20.0}), "PARAMETER_VALIDATION_FAILED"),
        (_command("thermal.heater.parameters.set", "subsystem.thermal",
                  {"setpoint_k": 300.0, "hysteresis_k": 4.0, "power_w": 20.0}), "TARGET_MISMATCH"),
    ]
    for command, reason in cases:
        with pytest.raises(CommandValidationError) as captured:
            catalog.validate(command)
        assert captured.value.reason_code == reason


def test_adcs_strategy_command_exposes_supported_runtime_modes() -> None:
    catalog = CommandCatalog.default()
    control = catalog.validate(_command(
        "adcs.control.set", "subsystem.adcs", {"enabled": False},
    ))
    assert control.effect_fields == (
        "adcs.control.loop_enabled", "adcs.control.active", "adcs.rw.command_torque_nm_0",
    )
    contract = catalog.validate(_command(
        "adcs.strategy.set", "subsystem.adcs", {"strategy": "coast"},
    ))
    assert contract.effect_fields == (
        "adcs.control.strategy_code", "adcs.control.loop_enabled",
        "adcs.control.active", "adcs.rw.command_torque_nm_0",
    )
    with pytest.raises(CommandValidationError) as captured:
        catalog.validate(_command(
            "adcs.strategy.set", "subsystem.adcs", {"strategy": "sun_pointing"},
        ))
    assert captured.value.reason_code == "PARAMETER_VALIDATION_FAILED"


def test_propulsion_burn_command_is_operator_scoped_and_bounded() -> None:
    catalog = CommandCatalog.default()
    contract = catalog.validate(_command(
        "propulsion.burn.set", "whole_spacecraft",
        {"action": "start", "thruster_index": 1, "duration_s": 0.5},
    ))
    assert contract.units == {"thruster_index": "index", "duration_s": "s"}
    assert {
        "propulsion.burn_request_status", "propulsion.burn_permitted",
        "propulsion.burn_active", "propulsion.burn_command_on_time_s",
        "propulsion.total_thrust_n", "propulsion.fuel_mass_kg",
    } <= set(contract.effect_fields)
    cases = [
        (_command("propulsion.burn.set", "whole_spacecraft",
                  {"action": "ignite", "thruster_index": 1, "duration_s": 0.5}), "PARAMETER_VALIDATION_FAILED"),
        (_command("propulsion.burn.set", "whole_spacecraft",
                  {"action": "start", "thruster_index": 4, "duration_s": 0.5}), "PARAMETER_VALIDATION_FAILED"),
        (_command("propulsion.burn.set", "whole_spacecraft",
                  {"action": "start", "thruster_index": 0, "duration_s": 11.0}), "PARAMETER_VALIDATION_FAILED"),
        (_command("propulsion.burn.set", "subsystem.propulsion",
                  {"action": "stop", "thruster_index": 0, "duration_s": 0.0}), "TARGET_MISMATCH"),
    ]
    for command, reason in cases:
        with pytest.raises(CommandValidationError) as captured:
            catalog.validate(command)
        assert captured.value.reason_code == reason


def test_catalog_validates_target_parameters_and_role_fail_closed() -> None:
    catalog = CommandCatalog.default()
    contract = catalog.validate(_command("adcs.target.set", "subsystem.adcs", {"sigma_rn": [0.1, 0.0, 0.0]}))
    assert contract.effect_fields == ("adcs.pointing_error_deg", "adcs.sigma_br_norm")
    cases = [
        (_command("unknown.operation", "subsystem.adcs", {}), "UNKNOWN_OPERATION"),
        (_command("adcs.target.set", "subsystem.eps", {"sigma_rn": [0.1, 0.0, 0.0]}), "TARGET_MISMATCH"),
        (_command("adcs.target.set", "subsystem.adcs", {"sigma_rn": [2.0, 0.0, 0.0]}), "PARAMETER_VALIDATION_FAILED"),
        (_command("adcs.target.set", "subsystem.adcs", {"sigma_rn": [0.1, 0.0, 0.0], "code": "x"}), "PARAMETER_VALIDATION_FAILED"),
        (_command("adcs.fault.inject", "subsystem.adcs", {"fault_id": "rw_jam", "severity": 1.0}), "AUTHORIZATION_DENIED"),
    ]
    for command, reason in cases:
        with pytest.raises(CommandValidationError) as captured:
            catalog.validate(command)
        assert captured.value.reason_code == reason


def test_fault_operator_and_admin_can_use_registered_fault_contract() -> None:
    catalog = CommandCatalog.default()
    for role in ("fault_operator", "admin"):
        command = _command(
            "adcs.fault.inject", "subsystem.adcs",
            {"fault_id": "rw_jam", "severity": 0.5}, role,
        )
        assert catalog.validate(command).required_role.value == "fault_operator"


def test_wheel_remote_override_preserves_other_wheels_and_restores_profile():
    from types import SimpleNamespace

    from sat_sim.interactive.wheel_runtime import WheelPersistentRuntime

    runtime = WheelPersistentRuntime({}, {
        "num_wheels": 3, "command_torque_nm": 0.005, "max_motor_torque_nm": 0.02,
    }, 3, 0.25, False)
    runtime.prepare()

    def send(mode, torque):
        runtime.apply_command(SimpleNamespace(
            operation="wheel.torque.set", parameters={"wheel": 2, "mode": mode, "torque_nm": torque},
        ))

    key = "adcs.reaction_wheel.applied_torque_nm_1"
    assert runtime.advance_to(0.5)[-1][key] == 0.005
    send("manual", -0.03)
    manual = runtime.advance_to(1)[-1]
    assert manual[key] == -0.02
    assert manual["adcs.reaction_wheel.applied_torque_nm_0"] == 0.005
    send("profile", 0)
    assert runtime.advance_to(1.5)[-1][key] == 0.005
    runtime.finalize()
