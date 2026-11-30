from __future__ import annotations

import pytest

from sat_sim.bsk_engine.unified_native import WHOLE_UNIFIED_CAPABILITY_ID, UnifiedRuntimeConfig
from sat_sim.interactive.manager import InteractiveSession, InteractiveSessionManager
from sat_sim.interactive.models import ActorRole, CommandState, InteractiveSessionSpec, SessionState, Telecommand
from sat_sim.interactive.unified_runtime import UnifiedPersistentRuntime
from sat_sim.interactive.workspace import SessionWorkspace


def _config(duration_s: float = 2.0) -> UnifiedRuntimeConfig:
    return UnifiedRuntimeConfig(
        capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        duration_s=duration_s,
        step_s=0.1,
        sample_s=0.5,
        adcs_only=False,
        values={},
        events=(),
    )


def _command(operation: str, target: str, parameters: dict, command_id: str = "command") -> Telecommand:
    return Telecommand(
        command_id=command_id, session_id="adapter-session", session_revision=2,
        operation=operation, target=target, parameters=parameters,
        actor_id="operator-1", actor_role="operator", execute_at_sim_time_s=0.5,
    )


def _fault(operation: str, target: str, fault_id: str, severity: float = 1.0) -> Telecommand:
    return _command(operation, target, {"fault_id": fault_id, "severity": severity}, f"fault-{fault_id}").model_copy(
        update={"actor_role": ActorRole.FAULT_OPERATOR}
    )


def test_unconfigured_power_limiter_fails_only_its_command_and_archives_telemetry(tmp_path):
    from dataclasses import replace

    config = replace(_config(2.0), values={"pdu_branch_power_limits_w": {"adcs": 50.0}})
    spec = InteractiveSessionSpec(
        session_id="adapter-session", capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        task_spec={}, quantum_s=0.5, paced=False, max_sim_time_s=2.0,
    )
    manager = InteractiveSessionManager(enabled=True, workspace_root=tmp_path)
    session = manager.create(spec, UnifiedPersistentRuntime(config), end_time_s=2.0)
    session.prepare()
    missing = _command(
        "eps.branch.limit.set", "whole_spacecraft", {"branch": "payload", "limit_w": 2.0}, "missing-limiter",
    )
    valid = _command(
        "eps.branch.limit.set", "whole_spacecraft", {"branch": "adcs", "limit_w": 4.0}, "existing-limiter",
    )
    for command in (missing, valid):
        assert session.submit_command(command).state is CommandState.QUEUED
    session.start()
    assert session.wait(10.0)
    assert session.state is SessionState.COMPLETED
    failed = session.command_acks(missing.command_id)[-1]
    assert failed.state is CommandState.FAILED
    assert failed.reason_code == "COMMAND_APPLY_FAILED"
    assert "payload 支路未配置可遥控的功率限制器" in failed.detail
    assert session.command_acks(valid.command_id)[-1].state is CommandState.ACKED
    workspace = tmp_path / spec.session_id
    assert SessionWorkspace.inspect(workspace).valid
    acks = SessionWorkspace.inspect_hash_chain(workspace / "command_events.jsonl")
    assert failed.model_dump(mode="json") in [row["ack"] for row in acks]
    frames = SessionWorkspace.inspect_hash_chain(workspace / "telemetry.jsonl")
    last = [row["frame"] for row in frames if row["frame"]["stream"] == "runtime.trace"][-1]
    assert last["sim_time_s"] == 2.0
    assert last["values"]["eps.pdu.adcs_limit_w"] == 4.0


def test_registered_adcs_eps_and_comm_commands_change_real_unified_runtime_inputs() -> None:
    runtime = UnifiedPersistentRuntime(_config(2.5))
    runtime.prepare()
    baseline = runtime.advance_to(0.5)[-1]
    runtime.apply_command(_command("adcs.target.set", "subsystem.adcs", {"sigma_rn": [0.2, 0.0, 0.0]}, "adcs"))
    adcs = runtime.advance_to(1.0)[-1]
    assert adcs["adcs.pointing_error_deg"] > baseline["adcs.pointing_error_deg"]

    runtime.apply_command(_command("eps.load.set", "subsystem.eps", {"load_id": "payload", "enabled": False}, "eps"))
    eps = runtime.advance_to(1.5)[-1]
    assert eps["eps.pdu.payload_enabled"] == 0
    assert eps["payload.active"] == 0

    runtime.apply_command(_command("comm_data.downlink.set", "subsystem.comm_data", {"enabled": False, "rate_bps": 0.0}, "comm"))
    comm = runtime.advance_to(2.0)[-1]
    assert comm["eps.pdu.comm_enabled"] == 0
    assert comm["comm.command_permitted"] == 0

    runtime.apply_command(_command(
        "eps.load.set", "subsystem.eps", {"load_id": "adcs", "enabled": False}, "eps-adcs",
    ))
    adcs_power = runtime.advance_to(2.5)[-1]
    assert adcs_power["eps.pdu.adcs_enabled"] == 0
    assert adcs_power["eps.loads.adcs_power_w"] == pytest.approx(0.0, abs=1e-9)
    metadata = runtime.finalize()
    assert metadata["summary"]["execution_status"] == "PASS"


def test_eps_branch_limit_command_changes_native_power_delivery_and_can_restore_it() -> None:
    from dataclasses import replace

    config = replace(_config(2.5), values={
        "mission_mode": "observation",
        "initial_soc": 0.9,
        "pdu_branch_power_limits_w": {"adcs": 50.0},
    })
    runtime = UnifiedPersistentRuntime(config)
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["eps.pdu.adcs_enabled"] == 1
        assert baseline["eps.pdu.adcs_limit_w"] == pytest.approx(50.0)
        requested = baseline["eps.pdu.adcs_requested_power_w"]
        assert requested > 0.0
        assert baseline["eps.pdu.adcs_delivered_power_w"] == pytest.approx(requested)

        runtime.apply_command(_command(
            "eps.branch.limit.set", "whole_spacecraft",
            {"branch": "adcs", "limit_w": 0.0}, "adcs-limit-zero",
        ))
        limited = runtime.advance_to(1.0)[-1]
        assert limited["eps.pdu.adcs_enabled"] == 1
        assert limited["eps.pdu.adcs_limit_w"] == pytest.approx(0.0)
        assert limited["eps.pdu.adcs_requested_power_w"] > 0.0
        assert limited["eps.pdu.adcs_delivered_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert limited["eps.pdu.adcs_limited_power_w"] == pytest.approx(
            limited["eps.pdu.adcs_requested_power_w"]
        )

        runtime.apply_command(_command(
            "eps.branch.limit.set", "whole_spacecraft",
            {"branch": "adcs", "limit_w": 50.0}, "adcs-limit-restore",
        ))
        restored = runtime.advance_to(1.5)[-1]
        assert restored["eps.pdu.adcs_limit_w"] == pytest.approx(50.0)
        assert restored["eps.pdu.adcs_delivered_power_w"] == pytest.approx(
            restored["eps.pdu.adcs_requested_power_w"]
        )
        assert restored["eps.pdu.adcs_limited_power_w"] == pytest.approx(0.0, abs=1e-9)
    finally:
        runtime.finalize()


def test_data_generation_command_is_a_single_segment_request() -> None:
    runtime = UnifiedPersistentRuntime(_config(1.5))
    runtime.prepare()
    runtime.advance_to(0.5)
    runtime.apply_command(_command("comm_data.generate", "subsystem.comm_data", {"bits": 1000}, "generate"))
    generated = runtime.advance_to(1.0)[-1]
    resumed = runtime.advance_to(1.5)[-1]
    assert generated["payload.generated_bps"] == pytest.approx(2000.0)
    assert resumed["payload.generated_bps"] == pytest.approx(2_500_000.0)
    runtime.finalize()


def test_payload_observation_and_persistent_rate_commands() -> None:
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(3.0), values={"mission_mode": "standby"}))
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["payload.generated_bps"] == 0
        runtime.apply_command(_command("payload.data_rate.set", "whole_spacecraft", {"rate_bps": 350000}))
        runtime.apply_command(_command("payload.observation.set", "whole_spacecraft", {"enabled": True}, "observe"))
        observed = runtime.advance_to(1.5)[-1]
        assert observed["mission.payload_requested"] == observed["payload.active"] == 1
        assert observed["payload.generated_bps"] == pytest.approx(350000)
        assert observed["payload.generated_data_bits"] > 0
        assert observed["data.cumulative_admitted_bits"] > baseline["data.cumulative_admitted_bits"]
        assert observed["data.storage_bits"] > baseline["data.storage_bits"]
        runtime.apply_command(_command("comm_data.generate", "subsystem.comm_data", {"bits": 1000}, "one-shot"))
        runtime.advance_to(2.0)
        before_stop = runtime.advance_to(2.5)[-1]
        assert before_stop["payload.generated_bps"] == pytest.approx(350000)
        runtime.apply_command(_command("payload.observation.set", "whole_spacecraft", {"enabled": False}, "stop"))
        stopped = runtime.advance_to(3.0)[-1]
        assert stopped["mission.payload_requested"] == stopped["payload.active"] == stopped["payload.generated_bps"] == 0
        assert stopped["data.cumulative_admitted_bits"] == pytest.approx(before_stop["data.cumulative_admitted_bits"])
        assert stopped["data.storage_bits"] == pytest.approx(before_stop["data.storage_bits"])
    finally:
        runtime.finalize()


def test_adcs_strategy_and_loop_enable_commands_change_native_controller_state() -> None:
    runtime = UnifiedPersistentRuntime(_config(3.0))
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["adcs.control.strategy_code"] == 0
        assert baseline["adcs.control.loop_enabled"] == 1
        assert baseline["adcs.control.active"] == 1

        runtime.apply_command(_command(
            "adcs.target.set", "subsystem.adcs", {"sigma_rn": [0.1, 0.0, 0.0]}, "adcs-target",
        ))
        runtime.apply_command(_command(
            "adcs.strategy.set", "subsystem.adcs", {"strategy": "coast"}, "adcs-coast",
        ))
        coast = runtime.advance_to(1.0)[-1]
        assert coast["adcs.control.strategy_code"] == 1
        assert coast["adcs.control.loop_enabled"] == 1
        assert coast["adcs.control.active"] == 0
        assert coast["adcs.rw.command_torque_nm_0"] == pytest.approx(0.0, abs=1e-12)

        runtime.apply_command(_command(
            "adcs.control.set", "subsystem.adcs", {"enabled": False}, "adcs-loop-off",
        ))
        disabled = runtime.advance_to(1.5)[-1]
        assert disabled["adcs.control.strategy_code"] == 1
        assert disabled["adcs.control.loop_enabled"] == 0
        assert disabled["adcs.control.active"] == 0

        runtime.apply_command(_command(
            "adcs.strategy.set", "subsystem.adcs",
            {"strategy": "inertial_pointing"}, "adcs-inertial",
        ))
        inertial_disabled = runtime.advance_to(2.0)[-1]
        assert inertial_disabled["adcs.control.strategy_code"] == 0
        assert inertial_disabled["adcs.control.loop_enabled"] == 0
        assert inertial_disabled["adcs.control.active"] == 0

        runtime.apply_command(_command(
            "adcs.control.set", "subsystem.adcs", {"enabled": True}, "adcs-loop-on",
        ))
        enabled = runtime.advance_to(2.5)[-1]
        assert enabled["adcs.control.strategy_code"] == 0
        assert enabled["adcs.control.loop_enabled"] == 1
        assert enabled["adcs.control.active"] == 1
        assert abs(enabled["adcs.rw.command_torque_nm_0"]) > 1e-9
    finally:
        runtime.finalize()


def _propulsion_config(duration_s: float = 4.0, *, mission_mode: str = "standby") -> UnifiedRuntimeConfig:
    from dataclasses import replace

    return replace(_config(duration_s), values={
        "mission_mode": mission_mode,
        "propulsion_enabled": True,
        "propulsion_thruster_count": 2,
        "propulsion_burn_start_s": duration_s - 0.1,
        "propulsion_burn_on_time_s": 0.5,
        "propulsion_min_pulse_s": 0.05,
        "propulsion_initial_propellant_kg": 1.0,
        "propulsion_tank_capacity_kg": 2.0,
        "initial_soc": 0.9,
    })


def test_normal_propulsion_burn_command_drives_native_thruster_and_stop_cancels_it() -> None:
    runtime = UnifiedPersistentRuntime(_propulsion_config())
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["propulsion.enabled"] == 1
        assert baseline["propulsion.thruster_count"] == 2
        assert baseline["propulsion.burn_permitted"] == 1
        assert baseline["propulsion.total_thrust_n"] == pytest.approx(0.0, abs=1e-12)

        runtime.apply_command(_command(
            "propulsion.burn.set", "whole_spacecraft",
            {"action": "start", "thruster_index": 0, "duration_s": 0.5}, "propulsion-start",
        ))
        firing = runtime.advance_to(1.0)[-1]
        assert firing["propulsion.burn_request_status"] == 2
        assert firing["propulsion.burn_command_on_time_s"] == pytest.approx(0.5)
        assert firing["propulsion.burn_active"] == 1
        assert firing["propulsion.total_thrust_n"] > 0.0
        assert firing["propulsion.fuel_mass_kg"] < baseline["propulsion.fuel_mass_kg"]

        completed = runtime.advance_to(1.5)[-1]
        assert completed["propulsion.burn_active"] == 0
        assert completed["propulsion.burn_request_status"] == 5

        runtime.apply_command(_command(
            "propulsion.burn.set", "whole_spacecraft",
            {"action": "start", "thruster_index": 1, "duration_s": 2.0}, "propulsion-second-start",
        ))
        second_firing = runtime.advance_to(2.0)[-1]
        assert second_firing["propulsion.burn_active"] == 1
        assert second_firing["propulsion.total_thrust_n"] > 0.0

        runtime.apply_command(_command(
            "propulsion.burn.set", "whole_spacecraft",
            {"action": "stop", "thruster_index": 1, "duration_s": 0.0}, "propulsion-stop",
        ))
        stopped = runtime.advance_to(2.5)[-1]
        assert stopped["propulsion.burn_request_status"] == 4
        assert stopped["propulsion.burn_active"] == 0
        assert stopped["propulsion.burn_command_on_time_s"] == pytest.approx(0.0)
        assert stopped["propulsion.total_thrust_n"] == pytest.approx(0.0, abs=1e-12)
    finally:
        runtime.finalize()


def test_safe_mode_consumes_manual_propulsion_request_without_delayed_ignition() -> None:
    runtime = UnifiedPersistentRuntime(_propulsion_config(3.0, mission_mode="safe"))
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["propulsion.burn_permitted"] == 0
        runtime.apply_command(_command(
            "propulsion.burn.set", "whole_spacecraft",
            {"action": "start", "thruster_index": 0, "duration_s": 0.5}, "propulsion-safe-mode",
        ))
        denied = runtime.advance_to(1.0)[-1]
        assert denied["propulsion.burn_request_status"] == 3
        assert denied["propulsion.burn_command_on_time_s"] == pytest.approx(0.0)
        assert denied["propulsion.total_thrust_n"] == pytest.approx(0.0, abs=1e-12)

        runtime.apply_command(_command(
            "session.mode.set", "whole_spacecraft", {"mode": "observation"}, "propulsion-safe-exit",
        ))
        after_safe_mode = runtime.advance_to(1.5)[-1]
        assert after_safe_mode["propulsion.burn_permitted"] == 1
        assert after_safe_mode["propulsion.burn_request_status"] == 3
        assert after_safe_mode["propulsion.burn_command_on_time_s"] == pytest.approx(0.0)
        assert after_safe_mode["propulsion.total_thrust_n"] == pytest.approx(0.0, abs=1e-12)
    finally:
        runtime.finalize()


def test_repeated_timeline_pause_returns_two_receipts_and_archives_later_frames(tmp_path):
    spec = InteractiveSessionSpec(
        session_id="adapter-session", capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        task_spec={}, quantum_s=0.5, paced=False, max_sim_time_s=4.0,
    )
    manager = InteractiveSessionManager(enabled=True, workspace_root=tmp_path)
    session = manager.create(spec, UnifiedPersistentRuntime(_config(4.0)), end_time_s=4.0)
    session.prepare()
    load = _command(
        "mission.timeline.load", "whole_spacecraft", {"schedule": [[2.0, 1], [3.0, 2]]}, "load-repeated-pause",
    )
    assert session.submit_command(load).state is CommandState.QUEUED
    actions = [
        ("start", "start-timeline", 1.0),
        ("pause", "first-pause", 1.5),
        ("pause", "second-pause", 1.5),
        ("resume", "resume-timeline", 2.5),
    ]
    for action, command_id, time_s in actions:
        command = _command("mission.timeline.control.set", "whole_spacecraft", {"action": action}, command_id)
        command = command.model_copy(update={"execute_at_sim_time_s": time_s})
        assert session.submit_command(command).state is CommandState.QUEUED
    session.start()
    assert session.wait(10.0)
    assert session.state is SessionState.COMPLETED
    first = session.command_acks("first-pause")[-1]
    second = session.command_acks("second-pause")[-1]
    assert first.state is CommandState.ACKED
    assert second.state is CommandState.FAILED
    assert first.sim_time_s == second.sim_time_s == 1.5
    assert second.reason_code == "COMMAND_APPLY_FAILED"
    assert "只有运行中的任务时间线可以暂停" in second.detail
    assert session.command_acks("resume-timeline")[-1].state is CommandState.ACKED
    workspace = tmp_path / spec.session_id
    assert SessionWorkspace.inspect(workspace).valid
    receipts = [row["ack"] for row in SessionWorkspace.inspect_hash_chain(workspace / "command_events.jsonl")]
    assert first.model_dump(mode="json") in receipts
    assert second.model_dump(mode="json") in receipts
    frames = {
        row["frame"]["sim_time_s"]: row["frame"]["values"]
        for row in SessionWorkspace.inspect_hash_chain(workspace / "telemetry.jsonl")
        if row["frame"]["stream"] == "runtime.trace"
    }
    assert frames[1.5]["mission.timeline.status"] == 3
    assert frames[4.0]["mission.timeline.status"] == 4
    assert frames[4.0]["mission.mode_code"] == 2


def test_mission_timeline_load_start_pause_resume_and_cancel_changes_native_mode_schedule() -> None:
    runtime = UnifiedPersistentRuntime(_config(5.0))
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["mission.timeline.status"] == 0
        assert baseline["mission.timeline.total_steps"] == 0
        runtime.apply_command(_command(
            "mission.timeline.control.set", "whole_spacecraft", {"action": "pause"},
            "timeline-pause-empty",
        ))
        runtime.apply_command(_command(
            "mission.timeline.load", "whole_spacecraft",
            {"schedule": [[1.05, 1]]}, "timeline-invalid-grid",
        ))

        runtime.apply_command(_command(
            "mission.timeline.load", "whole_spacecraft",
            {"schedule": [[1.0, 1], [2.0, 2], [3.0, 3]]}, "timeline-load",
        ))
        loaded = runtime.advance_to(1.0)[-1]
        rejected = runtime.take_command_rejections()
        assert "只有运行中的任务时间线可以暂停" in rejected["timeline-pause-empty"]
        assert "积分步" in rejected["timeline-invalid-grid"]
        assert loaded["mission.timeline.status"] == 1
        assert loaded["mission.timeline.total_steps"] == 3
        assert loaded["mission.timeline.remaining_steps"] == 3
        assert loaded["mission.mode_code"] == 4

        runtime.apply_command(_command(
            "mission.timeline.control.set", "whole_spacecraft", {"action": "start"}, "timeline-start",
        ))
        first = runtime.advance_to(1.5)[-1]
        assert first["mission.timeline.status"] == 2
        assert first["mission.timeline.completed_steps"] == 1
        assert first["mission.timeline.remaining_steps"] == 2
        runtime.apply_command(_command(
            "mission.timeline.load", "whole_spacecraft",
            {"schedule": [[1.0, 2]]}, "timeline-load-while-running",
        ))

        runtime.apply_command(_command(
            "mission.timeline.control.set", "whole_spacecraft", {"action": "pause"}, "timeline-pause",
        ))
        paused = runtime.advance_to(2.5)[-1]
        assert "暂停或取消" in runtime.take_command_rejections()["timeline-load-while-running"]
        assert paused["mission.timeline.status"] == 3
        assert paused["mission.timeline.completed_steps"] == 1
        assert paused["mission.mode_code"] == 1

        runtime.apply_command(_command(
            "mission.timeline.control.set", "whole_spacecraft", {"action": "resume"}, "timeline-resume",
        ))
        second = runtime.advance_to(3.5)[-1]
        assert second["mission.timeline.status"] == 2
        assert second["mission.timeline.completed_steps"] == 2
        assert second["mission.timeline.remaining_steps"] == 1

        runtime.apply_command(_command(
            "mission.timeline.control.set", "whole_spacecraft", {"action": "cancel"}, "timeline-cancel",
        ))
        cancelled = runtime.advance_to(4.5)[-1]
        assert cancelled["mission.timeline.status"] == 5
        assert cancelled["mission.timeline.total_steps"] == 3
        assert cancelled["mission.timeline.remaining_steps"] == 0
        assert cancelled["mission.mode_code"] == 2
    finally:
        runtime.finalize()


def test_thermal_heater_commands_change_native_model_and_report_actual_telemetry() -> None:
    from dataclasses import replace

    config = replace(_config(3.0), values={
        "mission_mode": "standby",
        "battery_heater_setpoint_k": 286.0,
        "battery_heater_power_w": 12.0,
    })
    runtime = UnifiedPersistentRuntime(config)
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["thermal.heater.max_power_w"] == pytest.approx(12.0)
        assert baseline["thermal.heater.setpoint_k"] == pytest.approx(286.0)

        runtime.apply_command(_command(
            "thermal.heater.control.set", "whole_spacecraft", {"mode": "on"}, "heater-on",
        ))
        enabled = runtime.advance_to(1.0)[-1]
        assert enabled["thermal.heater.heater_on"] is True
        assert enabled["thermal.heater.power_w"] > 0.0
        assert enabled["thermal.heater.delivered_heat_w"] > 0.0

        runtime.apply_command(_command(
            "thermal.heater.parameters.set", "whole_spacecraft",
            {"setpoint_k": 300.0, "hysteresis_k": 4.0, "power_w": 6.0}, "heater-config",
        ))
        configured = runtime.advance_to(1.5)[-1]
        assert configured["thermal.heater.setpoint_k"] == pytest.approx(300.0)
        assert configured["thermal.heater.hysteresis_k"] == pytest.approx(4.0)
        assert configured["thermal.heater.max_power_w"] == pytest.approx(6.0)
        assert configured["thermal.heater.power_w"] == pytest.approx(6.0)
        assert configured["thermal.heater.delivered_heat_w"] == pytest.approx(5.7)

        runtime.apply_command(_command(
            "thermal.heater.control.set", "whole_spacecraft", {"mode": "off"}, "heater-off",
        ))
        disabled = runtime.advance_to(2.0)[-1]
        assert disabled["thermal.heater.heater_on"] is False
        assert disabled["thermal.heater.power_w"] == pytest.approx(0.0)

        runtime.apply_command(_command(
            "thermal.heater.control.set", "whole_spacecraft", {"mode": "auto"}, "heater-auto",
        ))
        runtime.advance_to(2.5)
        assert runtime.config.values["battery_heater_control_mode"] == "auto"
    finally:
        runtime.finalize()


@pytest.mark.parametrize("initial,alternate", [("wheels", "cmg_pyramid"), ("cmg_pyramid", "wheels")])
def test_coinstalled_attitude_actuators_handover_without_reset(initial, alternate) -> None:
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(3.0), values={
        "adcs_actuator_installation": "wheels_and_cmg",
        "active_attitude_actuator": initial,
    }))
    try:
        runtime.prepare()
        before = runtime.advance_to(0.5)[-1]
        runtime.apply_command(_command("adcs.actuator.set", "subsystem.adcs", {"actuator": alternate}))
        after = runtime.advance_to(2.0)[-1]
        codes = {"wheels": 1, "cmg_pyramid": 2}
        assert before["adcs.actuator.cmg_installed"] and after["adcs.actuator.cmg_installed"]
        assert before["adcs.actuator.primary_code"] == codes[initial]
        assert after["adcs.actuator.primary_code"] == codes[alternate]
        assert after["adcs.pointing_error_deg"] != pytest.approx(before["adcs.pointing_error_deg"])
        wheel_torque = after["adcs.rw.body_motor_torque_norm_nm"]
        cmg_torque = after["adcs.cmg.body_torque_norm_nm"]
        if alternate == "cmg_pyramid":
            assert cmg_torque > 1e-5
            assert wheel_torque == pytest.approx(0.0, abs=1e-10)
        else:
            assert wheel_torque > 1e-5
            settled_angle = after["adcs.cmg.gimbal_angle_rad_0"]
            assert abs(settled_angle) > 1e-5
            settled = runtime.advance_to(2.5)[-1]
            assert settled["adcs.cmg.gimbal_angle_rad_0"] == pytest.approx(settled_angle)
    finally:
        runtime.finalize()


def test_actuator_policy_hysteresis_hold_and_manual_override() -> None:
    import math

    from Basilisk.architecture import messaging
    from sat_sim.bsk_engine.project_native_modules import PrimaryActuatorRouter

    guidance = messaging.AttGuidMsg()
    request = messaging.CmdTorqueBodyMsg().write(messaging.CmdTorqueBodyMsgPayload())
    router = PrimaryActuatorRouter(request, "wheels", guidance, (25, 5, 5_000_000_000))

    def update(time_s, error_deg, primary, reason, automatic=True):
        payload = messaging.AttGuidMsgPayload()
        payload.sigma_BR = [math.tan(math.radians(error_deg) / 4), 0, 0]
        guidance.write(payload)
        router.UpdateState(round(time_s * 1e9))
        assert router.primary == primary
        assert router.reason.read().deviceStatus == reason
        assert router.automatic is automatic

    update(0, 30, "wheels", 0)
    update(4.9, 30, "wheels", 0)
    update(5, 30, "cmg_pyramid", 2)
    update(9.9, 4, "cmg_pyramid", 2)
    update(10, 15, "cmg_pyramid", 2)
    update(11, 4, "wheels", 3)
    update(16, 15, "wheels", 3)
    router.pending_selection = "cmg_pyramid"
    update(17, 3, "cmg_pyramid", 1, automatic=False)
    update(24, 3, "cmg_pyramid", 1, automatic=False)
    router.pending_selection = "auto"
    update(25, 3, "cmg_pyramid", 1)
    update(25.1, 3, "wheels", 3)


def test_session_ack_is_emitted_after_real_effect_quantum() -> None:
    runtime = UnifiedPersistentRuntime(_config(1.0))
    spec = InteractiveSessionSpec(
        session_id="adapter-session", capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        task_spec={}, quantum_s=0.5, paced=False, max_sim_time_s=1.0,
    )
    session = InteractiveSession(spec, runtime, end_time_s=1.0)
    session.prepare()
    command = _command("eps.load.set", "subsystem.eps", {"load_id": "payload", "enabled": False}, "session-eps")
    assert session.submit_command(command).state is CommandState.QUEUED
    session.start()
    assert session.wait(2.0)
    ack = session.command_acks(command.command_id)[-1]
    assert ack.state is CommandState.ACKED
    assert ack.sim_time_s == pytest.approx(0.5)
    frames = session.telemetry.read_after("runtime.trace").frames
    effect = next(frame for frame in frames if frame.sim_time_s >= ack.sim_time_s)
    assert effect.values["eps.pdu.payload_enabled"] == 0


@pytest.mark.parametrize(
    ("command", "field", "expected"),
    [
        (_fault("adcs.fault.inject", "subsystem.adcs", "rw_jam"), "adcs.rw.effective_max_torque_nm_0", 0.0),
        (_fault("eps.fault.inject", "subsystem.eps", "battery_capacity_loss", 0.5), "eps.battery_capacity_ratio", 0.5),
        (_fault("comm_data.fault.inject", "subsystem.comm_data", "transmitter_loss"), "comm.command_permitted", 0),
    ],
)
def test_approved_runtime_fault_commands_use_existing_event_modules(command: Telecommand, field: str, expected: float) -> None:
    runtime = UnifiedPersistentRuntime(_config(1.0))
    runtime.prepare()
    runtime.advance_to(0.5)
    runtime.apply_command(command)
    row = runtime.advance_to(1.0)[-1]
    metadata = runtime.finalize()
    assert row["label.fault_active"] is True
    assert row[field] == pytest.approx(expected)
    assert metadata["summary"]["runtime_event_count"] == 1
    assert metadata["metadata"]["fault_environment"]["episode_count"] == 1


def test_whole_mode_and_adcs_control_commands_use_registered_model_inputs() -> None:
    runtime = UnifiedPersistentRuntime(_config(1.5))
    runtime.prepare()
    runtime.advance_to(0.5)
    runtime.apply_command(_command("session.mode.set", "whole_spacecraft", {"mode": "safe"}, "safe-mode"))
    safe = runtime.advance_to(1.0)[-1]
    assert safe["eps.pdu.payload_enabled"] == 0
    assert safe["eps.pdu.comm_enabled"] == 0
    assert safe["eps.pdu.heater_enabled"] == 1
    assert safe["mission.mode_code"] == 3
    assert safe["label.power_safe_mode_engaged"]
    runtime.apply_command(_command("adcs.control.set", "subsystem.adcs", {"enabled": False}, "adcs-off"))
    disabled = runtime.advance_to(1.5)[-1]
    assert disabled["adcs.rw.command_torque_nm_0"] == pytest.approx(0.0, abs=1e-12)
    runtime.finalize()


def test_safe_mode_blocks_due_burn_and_does_not_replay_it_on_exit() -> None:
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(4), values={
        "mission_mode": "observation", "mission_downlink_request": "on_request",
        "initial_soc": .9, "propulsion_enabled": True, "propulsion_burn_start_s": 1.0,
    }))
    runtime.prepare()
    first = runtime.advance_to(.5)[-1]
    assert first["mission.mode_code"] == 1
    assert first["mission.payload_requested"] == first["mission.downlink_requested"] == 1
    runtime.apply_command(_command("session.mode.set", "whole_spacecraft", {"mode": "safe"}))
    runtime.apply_command(_command("eps.load.set", "subsystem.eps", {"load_id": "payload", "enabled": True}))
    safe = runtime.advance_to(2)
    assert all(row["mission.mode_code"] == 3 and not row["mission.payload_requested"]
               and not row["propulsion.burn_permitted"] and not row["propulsion.total_thrust_n"] for row in safe)
    runtime.apply_command(_command("session.mode.set", "whole_spacecraft", {"mode": "downlink"}))
    resumed = runtime.advance_to(4)
    assert resumed[-1]["mission.downlink_requested"] == 1
    assert resumed[-1]["mission.payload_requested"] == 0
    assert resumed[-1]["propulsion.burn_permitted"] == 1
    assert all(row["propulsion.total_thrust_n"] == 0 for row in resumed)
    runtime.finalize()


def test_eps_protection_command_changes_safe_mode_threshold_not_postprocessed_output() -> None:
    config = _config(1.0)
    config = UnifiedRuntimeConfig(**{**config.__dict__, "values": {"initial_soc": 0.1, "min_operational_soc": 0.2}})
    runtime = UnifiedPersistentRuntime(config)
    runtime.prepare()
    baseline = runtime.advance_to(0.5)[-1]
    assert baseline["label.power_safe_mode_engaged"] is True
    runtime.apply_command(_command("eps.protection.set", "subsystem.eps", {"enabled": False}, "protection-off"))
    changed = runtime.advance_to(1.0)[-1]
    assert changed["label.power_safe_mode_engaged"] is False
    runtime.finalize()
