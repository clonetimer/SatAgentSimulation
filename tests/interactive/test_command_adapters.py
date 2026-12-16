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


def test_modcod_manual_request_preserves_link_gate_and_adaptive_ceiling():
    from components.link_budget.margin import LinkMargin
    from components.transmitter.modcod import ModcodController, ModcodSettings

    controller = ModcodController(ModcodSettings("adaptive", 2, 100_000, (0, 4, 8), 1), LinkMargin(None, 0))
    assert controller.evaluate(200_000, lambda _: 20).profile == 2
    controller.request_profile(3)
    assert controller.evaluate(200_000, lambda _: 6).profile == 0
    assert controller.requested_profile == 3
    assert controller.evaluate(200_000, lambda _: 20).rate_bps == 150_000
    controller.request_profile(0)
    assert controller.evaluate(200_000, lambda _: 20).profile == 2
    assert controller.evaluate(200_000, lambda _: 2).profile == 1


def test_ground_station_selection_keeps_window_gate_when_manually_overridden():
    from types import SimpleNamespace

    from Basilisk.architecture import messaging
    from subsystems.comm_data.installed_radio import GroundStationSelector

    grounds = []
    for elevation in (0.7, 0.4):
        access = messaging.AccessMsgPayload()
        access.hasAccess = 1
        access.elevation = elevation
        message = messaging.AccessMsg()
        message.write(access)
        grounds.append(SimpleNamespace(
            accessOutMsgs=[message],
            currentGroundStateOutMsg=messaging.GroundStateMsg(),
        ))
    selector = GroundStationSelector(grounds, windows=((), ((1.0, 3.0),)))
    selector.UpdateState(0)
    assert selector.selected_station == 1
    selector.request_station(2.0)
    selector.UpdateState(0)
    assert selector.requested_station == 2
    assert selector.selected_station == selector.accessOutMsgs[0].read().hasAccess == 0
    selector.UpdateState(1_000_000_000)
    assert selector.selected_station == 2
    assert selector.accessOutMsgs[0].read().hasAccess
    with pytest.raises(ValueError, match="地面站未安装"):
        selector.request_station(3)
    assert selector.requested_station == 2
    selector.request_station(0)
    selector.UpdateState(1_000_000_000)
    assert selector.selected_station == 1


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
        actual_baseline = baseline["eps.branch.adcs_power_w"]
        assert actual_baseline > 0.0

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
        assert limited["eps.branch.adcs_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert limited["eps.branch.adcs_power_w"] < actual_baseline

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
        assert restored["eps.branch.adcs_power_w"] > 0.0
        assert restored["eps.branch.adcs_power_w"] == pytest.approx(actual_baseline, rel=0.25)
    finally:
        runtime.finalize()



@pytest.mark.parametrize("branch", ("payload",))
def test_r13_native_payload_and_comm_power_branch_unload_restore(branch: str) -> None:
    """A/B/A actual Basilisk power-node evidence, not only PDU command ACK."""
    from dataclasses import replace

    values = {
        "mission_mode": "observation",
        "initial_soc": 0.9,
        "pdu_branch_power_limits_w": {branch: 100.0},
    }
    if branch == "comm":
        values.update({
            "mission_payload_request": "on_request",
            "mission_downlink_request": "on_request",
            "comm_max_pointing_error_deg": 180,
            "inclination_deg": 0,
            "rf_station_network": [[0, 0, 0, 5, 1_500_000]],
        })
    runtime = UnifiedPersistentRuntime(replace(_config(2.5), sample_s=0.1, values=values))
    runtime.prepare()
    try:
        if branch == "comm":
            runtime.apply_command(_command(
                "comm_data.station.set", "subsystem.comm_data", {"station": 1}, "comm-station",
            ))
        baseline = runtime.advance_to(1.0 if branch == "comm" else 0.5)[-1]
        key = f"eps.branch.{branch}_power_w"
        requested_key = f"eps.pdu.{branch}_requested_power_w"
        delivered_key = f"eps.pdu.{branch}_delivered_power_w"
        assert baseline[requested_key] > 0.0, (branch, baseline[requested_key])
        assert baseline[key] > 0.0
        assert baseline[delivered_key] == pytest.approx(baseline[requested_key])
        if branch == "comm":
            assert baseline["comm.downlink_rate_bps"] > 0.0
            assert baseline["comm.transmitter.actual_rf_power_w"] > 0.0

        runtime.apply_command(_command(
            "eps.branch.limit.set", "whole_spacecraft",
            {"branch": branch, "limit_w": 0.0}, f"{branch}-limit-zero",
        ))
        limited = runtime.advance_to(1.0)[-1]
        assert limited[f"eps.pdu.{branch}_limit_w"] == pytest.approx(0.0)
        assert limited[requested_key] > 0.0
        assert limited[delivered_key] == pytest.approx(0.0, abs=1e-9)
        assert limited[key] == pytest.approx(0.0, abs=1e-9)
        if branch == "comm":
            assert limited["comm.downlink_rate_bps"] == pytest.approx(0.0, abs=1e-9)
            assert limited["comm.transmitter.actual_rf_power_w"] == pytest.approx(0.0, abs=1e-9)

        runtime.apply_command(_command(
            "eps.branch.limit.set", "whole_spacecraft",
            {"branch": branch, "limit_w": 100.0}, f"{branch}-limit-restore",
        ))
        restored = runtime.advance_to(2.0 if branch == "comm" else 1.5)[-1]
        assert restored[f"eps.pdu.{branch}_limit_w"] == pytest.approx(100.0)
        assert restored[delivered_key] == pytest.approx(restored[requested_key])
        assert restored[key] > 0.0
        assert restored[key] == pytest.approx(baseline[key], rel=0.25)
        if branch == "comm":
            assert restored["comm.downlink_rate_bps"] > 0.0
            assert restored["comm.transmitter.actual_rf_power_w"] > 0.0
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

    runtime = UnifiedPersistentRuntime(replace(_config(4.0), values={"mission_mode": "standby"}))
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
        assert observed["eps.branch.payload_power_w"] > 0.0

        runtime.apply_command(_command(
            "eps.load.set", "subsystem.eps", {"load_id": "payload", "enabled": False}, "payload-unload",
        ))
        unloaded = runtime.advance_to(2.0)[-1]
        assert unloaded["eps.pdu.payload_enabled"] == 0
        assert unloaded["eps.branch.payload_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["payload.active"] == 0
        assert unloaded["payload.generated_bps"] == 0

        runtime.apply_command(_command(
            "eps.load.set", "subsystem.eps", {"load_id": "payload", "enabled": True}, "payload-restore",
        ))
        restored = runtime.advance_to(2.5)[-1]
        assert restored["eps.pdu.payload_enabled"] == 1
        assert restored["eps.branch.payload_power_w"] > 0.0
        assert restored["payload.active"] == 1
        assert restored["payload.generated_bps"] == pytest.approx(350000)
        assert restored["data.storage_bits"] > unloaded["data.storage_bits"]

        runtime.apply_command(_command("comm_data.generate", "subsystem.comm_data", {"bits": 1000}, "one-shot"))
        runtime.advance_to(3.0)
        before_stop = runtime.advance_to(3.5)[-1]
        assert before_stop["payload.generated_bps"] == pytest.approx(350000)
        runtime.apply_command(_command("payload.observation.set", "whole_spacecraft", {"enabled": False}, "stop"))
        stopped = runtime.advance_to(4.0)[-1]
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
        assert baseline["transfer.phase"] == 0
        for key in ("first_start_s","second_start_s","target_altitude_m","planned_fuel_kg"):
            assert baseline["transfer."+key] == -1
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


def test_propulsion_overlapping_request_is_rejected_without_losing_active_status() -> None:
    runtime = UnifiedPersistentRuntime(_propulsion_config())
    runtime.prepare()
    try:
        runtime.advance_to(.5)
        runtime.apply_command(_command("propulsion.burn.set", "whole_spacecraft",
                                       {"action": "start", "thruster_index": 0, "duration_s": 2.0}, "first-pulse"))
        assert runtime.advance_to(1.0)[-1]["propulsion.burn_request_status"] == 2
        runtime.apply_command(_command("propulsion.burn.set", "whole_spacecraft",
                                       {"action": "start", "thruster_index": 1, "duration_s": 1.0}, "overlap"))
        firing = runtime.advance_to(1.5)[-1]
        assert "正在" in runtime.take_command_rejections()["overlap"]
        assert firing["propulsion.burn_request_status"] == 2
        assert firing["propulsion.thrust_force_n_0"] > 0
        assert firing["propulsion.thrust_force_n_1"] == 0
        assert runtime.advance_to(3.0)[-1]["propulsion.burn_request_status"] == 5
        runtime.apply_command(_command("propulsion.burn.set", "whole_spacecraft",
                                       {"action": "start", "thruster_index": 0, "duration_s": .01}, "too-short"))
        after_rejection = runtime.advance_to(3.5)[-1]
        assert "最短脉宽" in runtime.take_command_rejections()["too-short"]
        assert after_rejection["propulsion.total_thrust_n"] == 0
        assert after_rejection["propulsion.burn_request_status"] == 5
    finally:
        runtime.finalize()


def test_propulsion_manual_request_conflicting_with_plan_is_rejected_without_aborting() -> None:
    from dataclasses import replace

    config = _propulsion_config()
    config = replace(config, values={**config.values, "pulse_schedule": [[1.0, .7, 0.0]]})
    runtime = UnifiedPersistentRuntime(config)
    runtime.prepare()
    try:
        runtime.advance_to(.5)
        runtime.apply_command(_command("propulsion.burn.set", "whole_spacecraft",
                                       {"action": "start", "thruster_index": 1, "duration_s": .5}, "plan-conflict"))
        firing = runtime.advance_to(1.5)[-1]
        assert "逐台点火计划" in runtime.take_command_rejections()["plan-conflict"]
        assert firing["propulsion.thrust_force_n_0"] > 0
        assert firing["propulsion.thrust_force_n_1"] == 0
        assert runtime.advance_to(2.0)[-1]["propulsion.total_thrust_n"] == 0
    finally:
        runtime.finalize()


def test_propellant_used_carries_across_realtime_batches_and_archive(tmp_path) -> None:
    import json
    from dataclasses import replace

    config = _propulsion_config()
    installed_fuel_kg = .8
    config = replace(config, values={
        **config.values, "propulsion_initial_propellant_kg": installed_fuel_kg,
        "propulsion_burn_on_time_s": 0.,
    })
    spec = InteractiveSessionSpec(
        session_id="adapter-session", capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        task_spec={}, quantum_s=.5, paced=False, max_sim_time_s=config.duration_s,
    )
    manager = InteractiveSessionManager(enabled=True, workspace_root=tmp_path)
    session = manager.create(spec, UnifiedPersistentRuntime(config), end_time_s=config.duration_s)
    session.prepare()
    start = _command("propulsion.burn.set", "whole_spacecraft",
                     {"action": "start", "thruster_index": 0, "duration_s": 1.5}, "fuel-pulse")
    assert session.submit_command(start).state is CommandState.QUEUED
    session.start()
    assert session.wait(10.)
    assert session.state is SessionState.COMPLETED
    assert session.command_acks("fuel-pulse")[-1].state is CommandState.ACKED
    workspace = tmp_path / spec.session_id
    assert SessionWorkspace.inspect(workspace).valid

    archived = [entry["frame"] for entry in SessionWorkspace.inspect_hash_chain(workspace / "telemetry.jsonl")
                if entry["frame"]["stream"] == "runtime.trace"]
    assert archived == [frame.model_dump(mode="json") for frame in session.telemetry.read_after("runtime.trace").frames]
    values = [frame["values"] for frame in archived]
    assert sum(row["propulsion.burn_active"] for row in values) >= 2
    used = [row["propulsion.propellant_used_kg"] for row in values]
    assert used[0] == pytest.approx(0.)
    assert used[-1] > 0.
    assert used == sorted(used)
    for row in values:
        assert row["propulsion.initial_propellant_kg"] == pytest.approx(installed_fuel_kg)
        assert row["propulsion.propellant_used_kg"] == pytest.approx(
            installed_fuel_kg - row["propulsion.fuel_mass_kg"], abs=1e-12,
        )
    payload = json.loads((workspace / "runtime_result.json").read_text(encoding="utf-8"))
    summary = payload["result"]["summary"]
    assert summary["initial_propellant_kg"] == pytest.approx(installed_fuel_kg)
    assert summary["propellant_used_kg"] == pytest.approx(used[-1], abs=1e-12)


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
        "battery_heater_control_mode": "off",
        "heater_initial_on": False,
    })
    runtime = UnifiedPersistentRuntime(config)
    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["thermal.heater.max_power_w"] == pytest.approx(12.0)
        assert baseline["thermal.heater.setpoint_k"] == pytest.approx(286.0)
        assert baseline["eps.branch.heater_power_w"] == pytest.approx(0.0, abs=1e-9)

        runtime.apply_command(_command(
            "thermal.heater.control.set", "whole_spacecraft", {"mode": "on"}, "heater-on",
        ))
        enabled = runtime.advance_to(1.0)[-1]
        assert enabled["thermal.heater.heater_on"] is True
        assert enabled["thermal.heater.power_w"] > 0.0
        assert enabled["thermal.heater.delivered_heat_w"] > 0.0
        assert enabled["eps.loads.heater_power_w"] > 0.0
        assert enabled["eps.branch.heater_power_w"] > 0.0
        assert enabled["thermal.battery.heater_heat_w"] > 0.0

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
        assert configured["eps.branch.heater_power_w"] == pytest.approx(6.0)
        assert configured["thermal.battery.heater_heat_w"] > 0.0

        runtime.apply_command(_command(
            "thermal.heater.control.set", "whole_spacecraft", {"mode": "off"}, "heater-off",
        ))
        disabled = runtime.advance_to(2.0)[-1]
        assert disabled["thermal.heater.heater_on"] is False
        assert disabled["thermal.heater.power_w"] == pytest.approx(0.0)
        assert disabled["eps.branch.heater_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert disabled["thermal.battery.heater_heat_w"] == pytest.approx(0.0, abs=1e-9)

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


def test_installed_actuator_drive_commands_limit_only_selected_unit():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(4.0), values={
        "adcs_actuator_installation": "wheels_and_cmg",
        "active_attitude_actuator": "cmg_pyramid",
        "cmg_gimbal_rate_limit_rad_s": 1,
    }))
    try:
        runtime.prepare()
        before = runtime.advance_to(0.5)[-1]
        runtime.apply_command(_command("adcs.cmg.drive.set", "subsystem.adcs",
                                       {"unit": 1, "mode": "limit", "limit": 0.001}))
        runtime.apply_command(_command("adcs.wheel.drive.set", "subsystem.adcs",
                                       {"unit": 2, "mode": "disable", "limit": 0.0}))
        after = runtime.advance_to(1.5)[-1]
        assert after["adcs.cmg.drive_limit_rad_s_0"] == 0.001
        assert abs(after["adcs.cmg.gimbal_rate_rad_s_0"]) <= 0.001
        assert after["adcs.cmg.drive_limit_rad_s_1"] == before["adcs.cmg.drive_limit_rad_s_1"]
        assert after["adcs.rw.effective_max_torque_nm_1"] == 0.0
        assert after["adcs.rw.effective_max_torque_nm_0"] == before["adcs.rw.effective_max_torque_nm_0"]
        runtime.apply_command(_command("adcs.wheel.drive.set", "subsystem.adcs",
                                       {"unit": 2, "mode": "restore", "limit": 0.0}))
        runtime.apply_command(_command("adcs.cmg.drive.set", "subsystem.adcs",
                                       {"unit": 1, "mode": "restore", "limit": 0.0}))
        restored = runtime.advance_to(2.5)[-1]
        assert restored["adcs.cmg.drive_limit_rad_s_0"] == before["adcs.cmg.drive_limit_rad_s_0"]
        assert restored["adcs.rw.effective_max_torque_nm_1"] == before["adcs.rw.effective_max_torque_nm_1"]
    finally:
        runtime.finalize()


def test_wheel_operating_limit_blocks_acceleration_at_either_signed_bound():
    from types import SimpleNamespace

    from Basilisk.architecture import messaging
    from sat_sim.bsk_engine.project_native_modules import ReactionWheelCommandFaultManager

    drive = ReactionWheelCommandFaultManager((), wheel_count=3)
    drive.configure_operating_limits(
        [SimpleNamespace(Js=0.5, Omega_max=100)] * 3, step_s=0.1,
    )
    speeds = messaging.RWSpeedMsg().write(
        messaging.RWSpeedMsgPayload(wheelSpeeds=[10.0, -10.0, 10.0] + [0.0] * 33),
    )
    request = messaging.ArrayMotorTorqueMsg()
    drive.speedInMsg.subscribeTo(speeds)
    drive.commandInMsg.subscribeTo(request)
    drive.set_operating_limit(0, "speed", 10.0)
    drive.set_operating_limit(1, "momentum", 5.0)
    request.write(messaging.ArrayMotorTorqueMsgPayload(motorTorque=[0.1, -0.1, 0.1] + [0.0] * 33))
    drive.UpdateState(0)
    assert list(drive.commandOutMsg.read().motorTorque)[:3] == [0.0, 0.0, 0.1]
    assert list(drive.operatingLimitOutMsg.read().wheelSpeeds)[:3] == [10.0, 10.0, 100.0]
    assert list(drive.operatingMomentumOutMsg.read().wheelSpeeds)[:3] == [5.0, -5.0, 5.0]
    drive.set_operating_limit(0, "restore", 0.0)
    request.write(messaging.ArrayMotorTorqueMsgPayload(motorTorque=[0.1, 0.1, 0.1] + [0.0] * 33))
    drive.UpdateState(100_000_000)
    assert list(drive.commandOutMsg.read().motorTorque)[:3] == [0.1, 0.1, 0.1]


def test_installed_cmg_home_uses_native_drive_and_reports_completion():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(12.0), values={
        "adcs_actuator_installation": "wheels_and_cmg",
        "active_attitude_actuator": "wheels",
        "cmg_0_initial_gimbal_angle_rad": 0.3,
        "cmg_1_initial_gimbal_angle_rad": -0.25,
        "cmg_gimbal_rate_limit_rad_s": 0.15,
        "cmg_gimbal_accel_limit_rad_s2": 0.2,
        "cmg_gimbal_travel_limit_rad": 0.5,
    }))
    try:
        runtime.prepare()
        baseline = runtime.advance_to(0.5)[-1]
        command = lambda action: _command("adcs.cmg.home.set", "subsystem.adcs", {"unit": 1, "action": action})
        runtime.apply_command(command("start"))
        moving = runtime.advance_to(1.0)[-1]
        angle, rate, state = ("adcs.cmg.gimbal_angle_rad_0", "adcs.cmg.gimbal_rate_rad_s_0", "adcs.cmg.home_status_0")
        assert 0 < moving[angle] < baseline[angle]
        assert abs(moving[rate]) <= 0.15
        assert moving[state] == 1
        assert moving["adcs.cmg.body_torque_norm_nm"] > 1e-3
        runtime.apply_command(command("cancel"))
        stopped = runtime.advance_to(2.0)[-1]
        assert stopped[state] == 3 and abs(stopped[rate]) < 1e-10
        runtime.apply_command(command("start"))
        home = runtime.advance_to(9.0)[-1]
        assert home[state] == 2
        assert abs(home[angle]) <= 0.001
        assert abs(home[rate]) <= 0.001
        assert home["adcs.cmg.gimbal_angle_rad_1"] == baseline["adcs.cmg.gimbal_angle_rad_1"]
        runtime.apply_command(_command("adcs.cmg.home.set", "subsystem.adcs", {"unit": 2, "action": "start"}))
        runtime.advance_to(9.5)
        runtime.apply_command(_command("adcs.actuator.set", "subsystem.adcs", {"actuator": "cmg_pyramid"}))
        interrupted = runtime.advance_to(10.0)[-1]
        assert interrupted["adcs.cmg.home_status_1"] == 4
    finally:
        runtime.finalize()


def test_magnetic_bar_operating_limit_preserves_lag_and_other_bars():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(8.0), values={
        "active_attitude_actuator": "magnetic_bars",
        "magnetic_bar_lag_s": 0.2,
        "initial_pointing_error_deg": 20,
        "magnetic_bar_limit_am2": 0.2,
    }))
    try:
        runtime.prepare()
        before = runtime.advance_to(1.0)[-1]
        signals = ["adcs.magnetic_bars.dipole_am2_" + axis for axis in "xyz"]
        index = max(range(3), key=lambda i: abs(before[signals[i]]))
        assert abs(before[signals[index]]) > 0.1
        limit = f"adcs.magnetic_bars.drive_limit_am2_{index}"

        def send(mode, bound):
            runtime.apply_command(_command("adcs.magnetic_bar.drive.set", "subsystem.adcs", {
                "unit": index + 1, "mode": mode, "limit": bound,
            }))

        send("disable", 0.0)
        samples = runtime.advance_to(3.5)
        assert samples[0][limit] == 0
        assert 0 < abs(samples[0][signals[index]]) < abs(before[signals[index]])
        assert abs(samples[-1][signals[index]]) < 1e-4
        send("limit", 0.05)
        limited = runtime.advance_to(5.5)[-1]
        assert limited[limit] == 0.05
        assert 0.04 < abs(limited[signals[index]]) <= 0.05
        send("restore", 0.0)
        restored = runtime.advance_to(7.5)[-1]
        assert restored[limit] == 0.2 and abs(restored[signals[index]]) > 0.1
        assert all(restored[f"adcs.magnetic_bars.drive_limit_am2_{i}"] == 0.2 for i in range(3))
        assert any(abs(restored[f"adcs.magnetic_bars.torque_nm_{axis}"]) > 0 for axis in "xyz")
    finally:
        runtime.finalize()


def test_magnetic_unloading_changes_wheel_momentum_while_wheels_hold_attitude():
    from dataclasses import replace

    rows = {}
    values = {
        "active_attitude_actuator": "wheels",
        "magnetic_unloading_installed": True,
        "magnetic_bar_limit_am2": 40.0,
        "initial_pointing_error_deg": 0.0,
        **{f"initial_body_rate_{axis}_rad_s": 0.0 for axis in "xyz"},
    }
    for enabled in (False, True):
        runtime = UnifiedPersistentRuntime(replace(_config(13.0), values=values.copy()))
        try:
            runtime.prepare()
            baseline = runtime.advance_to(0.5)[-1]
            if enabled:
                runtime.apply_command(_command("adcs.magnetic_unloading.set", "subsystem.adcs", {"enabled": True}))
            during = runtime.advance_to(10.0)
            if enabled:
                runtime.apply_command(_command("adcs.magnetic_unloading.set", "subsystem.adcs", {"enabled": False}))
            stopped = runtime.advance_to(12.0)[-1]
            rows[enabled] = baseline, during, stopped
        finally:
            runtime.finalize()

    norm = "adcs.magnetic_unloading.momentum_norm_nms"
    active = "adcs.magnetic_unloading.active"
    request = "adcs.magnetic_unloading.enabled"
    baseline, during, stopped = rows[True]
    assert during[-1][norm] < baseline[norm] - 0.001
    assert during[-1][norm] < rows[False][1][-1][norm] - 0.001
    assert during[-1][request] == during[-1][active] == 1
    assert max(row["adcs.pointing_error_deg"] for row in during) < 0.1
    assert stopped[request] == stopped[active] == 0
    assert all(abs(stopped[f"adcs.magnetic_bars.dipole_am2_{axis}"]) < 1e-8 for axis in "xyz")


def test_installed_inertial_and_star_sensor_routes_use_actual_samples():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(6.0), values={
        "installed_imus": 2, "installed_star_trackers": 2,
        "fusion_imu_units": "first", "fusion_star_units": "first",
        "second_imu_gyro_bias_rad_s_x": 0.04,
        "second_star_tracker_mount_yaw_deg": 50.0,
        "gyro_base_noise_std_rad_s": 0.0,
    }))
    try:
        runtime.prepare()
        baseline = runtime.advance_to(1.0)[-1]
        def send(sensor, action, unit=2):
            runtime.apply_command(_command("adcs.sensor.route.set", "subsystem.adcs", {
                "sensor": sensor, "unit": unit, "action": action,
            }))

        gyro = "adcs.sensor.gyro_measured_body_rad_s_x"
        imu = "adcs.sensor_route.imu."
        star = "adcs.sensor_route.star."
        assert baseline[imu + "used_mask"] == baseline[star + "used_mask"] == 1
        for sensor in ("imu", "star"):
            send(sensor, "prefer")
        preferred = runtime.advance_to(2.0)[-1]
        assert preferred[imu + "used_mask"] == preferred[star + "used_mask"] == 2
        assert preferred[gyro] > baseline[gyro] + 0.02
        assert preferred["adcs.pointing_error_deg"] < 25
        for sensor in ("imu", "star"):
            send(sensor, "disable")
        fallback = runtime.advance_to(3.0)[-1]
        assert fallback[imu + "used_mask"] == fallback[star + "used_mask"] == 1
        assert fallback[imu + "enabled_mask"] == fallback[star + "enabled_mask"] == 1
        assert preferred[gyro] > fallback[gyro] + 0.02
        for sensor in ("imu", "star"):
            send(sensor, "disable", 1)
        unavailable = runtime.advance_to(4.0)[-1]
        assert unavailable[imu + "used_mask"] == unavailable[star + "used_mask"] == 0
        assert unavailable["adcs.sensor.imu_sample_valid"] == unavailable["adcs.star_tracker.valid"] == 0
        for sensor in ("imu", "star"):
            send(sensor, "restore")
        restored = runtime.advance_to(5.0)[-1]
        assert restored[imu + "used_mask"] == restored[star + "used_mask"] == 1
        assert restored[imu + "enabled_mask"] == restored[star + "enabled_mask"] == 3
    finally:
        runtime.finalize()


def test_vector_sensor_routes_change_real_fusion_and_hold_when_required_input_is_disabled():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(8.0), values={
        "attitude_sensor_combination": "earth_magnetic",
        "installed_magnetometers": 2, "installed_sun_sensors": 2,
        "fusion_mag_units": "first", "fusion_css_units": "first",
        "second_magnetometer_bias_tesla_z": 3e-6,
        "sun_sensor_normal_b_x": 0.8, "sun_sensor_normal_b_y": 0.6, "sun_sensor_normal_b_z": 0,
        "second_sun_sensor_normal_b_x": 0.6, "second_sun_sensor_normal_b_y": 0, "second_sun_sensor_normal_b_z": 0.8,
    }))
    mag = "adcs.sensor_route.mag."
    css = "adcs.sensor_route.css."
    try:
        runtime.prepare()
        baseline = runtime.advance_to(1.0)[-1]

        def send(sensor, action, unit):
            runtime.apply_command(_command("adcs.sensor.route.set", "subsystem.adcs", {
                "sensor": sensor, "unit": unit, "action": action,
            }))

        assert baseline[mag + "used_mask"] == baseline[css + "used_mask"] == 1
        send("mag", "prefer", 2)
        send("css", "prefer", 2)
        switched = runtime.advance_to(2.0)[-1]
        assert switched[mag + "used_mask"] == switched[css + "used_mask"] == 2
        assert switched["adcs.fusion.css_used_mask"] == 2
        assert abs(switched[mag + "field_body_tesla_z"] - baseline[mag + "field_body_tesla_z"]) > 1e-6
        send("css", "disable", 2)
        send("mag", "disable", 2)
        fallback = runtime.advance_to(3.0)[-1]
        assert fallback[mag + "used_mask"] == fallback[css + "used_mask"] == 1
        send("mag", "disable", 1)
        hold = runtime.advance_to(4.0)
        assert all(row["adcs.fusion.source_mode"] == 8 and row[mag + "used_mask"] == 0 for row in hold)
        assert len({row["adcs.fusion.estimated_mrp_BN_x"] for row in hold}) == 1
        send("mag", "restore", 1)
        send("css", "restore", 1)
        restored = runtime.advance_to(5.0)[-1]
        assert restored[mag + "used_mask"] == restored[css + "used_mask"] == 1
        assert restored[mag + "enabled_mask"] == restored[css + "enabled_mask"] == 3
    finally:
        runtime.finalize()


def test_installed_imu_and_star_output_period_and_readout_reset():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(8.0), sample_s=0.1, values={
        "installed_imus": 2, "installed_star_trackers": 2,
        "imu_measurement_period_s": 0.2, "imu_measurement_delay_s": 0.3,
        "star_tracker_frame_period_s": 0.4, "star_tracker_exposure_time_s": 0.2,
        "star_tracker_output_delay_s": 0.3,
    }))
    try:
        runtime.prepare()
        runtime.advance_to(1.0)

        def send(sensor, action, period=0):
            runtime.apply_command(_command("adcs.sensor.timing.set", "subsystem.adcs", {
                "sensor": sensor, "unit": 1, "action": action, "period_s": period,
            }))

        send("imu", "period", 0.5)
        send("star", "period", 0.7)
        samples = runtime.advance_to(4.0)
        for sensor, period, backup in (("imu", 0.5, 0.2), ("star", 0.7, 0.4)):
            prefix = f"adcs.sensor_timing.{sensor}.1."
            assert [row[prefix+"period_s"] for row in samples] == pytest.approx([period]*len(samples))
            assert samples[-1][f"adcs.sensor_timing.{sensor}.2.period_s"] == pytest.approx(backup)
            delivered = sorted({row[prefix+"last_output_s"] for row in samples if row["time_s"]>=2})
            assert len(delivered) >= 3
            assert [b-a for a,b in zip(delivered, delivered[1:])] == pytest.approx([period]*(len(delivered)-1))

        for sensor in ("imu", "star"):
            send(sensor, "reset")
        after = runtime.advance_to(5.5)
        for sensor in ("imu", "star"):
            prefix = f"adcs.sensor_timing.{sensor}.1."
            assert after[0][prefix+"valid"] == 0
            assert after[0][prefix+"last_output_s"] == -1
            assert after[0][f"adcs.sensor_route.{sensor}.used_mask"] == 2
            assert after[-1][prefix+"valid"] == 1
            assert after[-1][prefix+"last_output_s"] > 4
            assert after[-1][prefix+"reset_count"] == 1
            assert after[-1][f"adcs.sensor_timing.{sensor}.2.reset_count"] == 0
    finally:
        runtime.finalize()


def test_vector_sensor_output_cadence_and_reset_use_fresh_device_samples():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(8.0), sample_s=0.1, values={
        "attitude_sensor_combination": "earth_magnetic",
        "installed_magnetometers": 2, "installed_sun_sensors": 2,
        "fusion_mag_units": "first", "fusion_css_units": "first",
        "sun_sensor_normal_b_x": 0.8, "sun_sensor_normal_b_y": 0.6, "sun_sensor_normal_b_z": 0,
        "second_sun_sensor_normal_b_x": 0.6, "second_sun_sensor_normal_b_y": 0, "second_sun_sensor_normal_b_z": 0.8,
    }))
    try:
        runtime.prepare()
        runtime.advance_to(1.0)

        def send(sensor, action, period=0):
            runtime.apply_command(_command("adcs.sensor.timing.set", "subsystem.adcs", {
                "sensor": sensor, "unit": 1, "action": action, "period_s": period,
            }))

        send("mag", "period", 0.5)
        send("css", "period", 0.7)
        samples = runtime.advance_to(4.0)
        for sensor, period in (("mag", 0.5), ("css", 0.7)):
            prefix = f"adcs.sensor_timing.{sensor}.1."
            assert samples[-1][prefix+"period_s"] == pytest.approx(period)
            assert samples[-1][f"adcs.sensor_timing.{sensor}.2.period_s"] == pytest.approx(0.1)
            delivered = sorted({row[prefix+"last_output_s"] for row in samples if row["time_s"] >= 2})
            assert len(delivered) >= 3
            assert [b-a for a,b in zip(delivered, delivered[1:])] == pytest.approx([period]*(len(delivered)-1))
            send(sensor, "reset")

        after = runtime.advance_to(5.5)
        for sensor in ("mag", "css"):
            prefix = f"adcs.sensor_timing.{sensor}.1."
            assert after[0][prefix+"valid"] == 0
            assert after[0][prefix+"last_output_s"] == -1
            assert after[0][f"adcs.sensor_route.{sensor}.used_mask"] == 2
            assert after[-1][prefix+"valid"] == 1
            assert after[-1][prefix+"last_output_s"] >= 4.5
            assert after[-1][f"adcs.sensor_route.{sensor}.used_mask"] == 1
            assert after[-1][prefix+"reset_count"] == 1
            assert after[-1][f"adcs.sensor_timing.{sensor}.2.reset_count"] == 0
    finally:
        runtime.finalize()


def test_online_sensor_calibration_preserves_acquisition_and_native_measurements():
    from Basilisk.architecture import messaging
    from sat_sim.bsk_engine.imu_measurement_timing import ImuMeasurementTiming, MeasurementOutputTiming

    message = messaging.IMUSensorMsg()
    stage = ImuMeasurementTiming(message, 0.1, 0.2)
    sensor_sample = messaging.IMUSensorMsgPayload()
    sensor_sample.AngVelPlatform = [1, 2, 3]
    sensor_sample.DRFramePlatform = [0.1, 0.2, 0.3]
    sensor_sample.AccelPlatform = [4, 5, 6]
    sensor_sample.DVFramePlatform = [0.4, 0.5, 0.6]

    def produce(index):
        tick = index * 100_000_000
        message.write(sensor_sample, tick)
        stage.UpdateState(tick)

    produce(0)
    produce(1)
    stage.set_calibration("AngVelPlatform", [0.5, 0, 0])
    stage.set_calibration("AccelPlatform", [0, -1.25, 0])
    produce(2)
    produce(3)
    output = stage.output.addSubscriber()
    assert output().AngVelPlatform == pytest.approx([1, 2, 3])
    assert stage.applied_calibration.tolist() == [0] * 6
    produce(4)
    assert output().AngVelPlatform == pytest.approx([1.5, 2, 3])
    assert output().DRFramePlatform == pytest.approx([0.15, 0.2, 0.3])
    assert output().AccelPlatform == pytest.approx([4, 3.75, 6])
    assert output().DVFramePlatform == pytest.approx([0.4, 0.375, 0.6])
    assert message.addSubscriber()().AngVelPlatform == pytest.approx([1, 2, 3])

    css = messaging.CSSRawDataMsg()
    readout = MeasurementOutputTiming(css, 0.1, 0.0, messaging.CSSRawDataMsg,
                                     messaging.CSSRawDataMsgPayload, calibration_fields=("OutputData",))
    readout.set_calibration("OutputData", [0.2, 0, 0])
    css_sample = messaging.CSSRawDataMsgPayload()
    css.write(css_sample, 0)
    readout.UpdateState(0)
    assert readout.output.addSubscriber()().OutputData == 0
    css_sample.OutputData = 0.3
    css.write(css_sample, 100_000_000)
    readout.UpdateState(100_000_000)
    assert readout.output.addSubscriber()().OutputData == pytest.approx(0.5)


def test_calibrate_installed_sensors_and_restore_only_the_addressed_channel():
    from dataclasses import replace

    values = {"installed_imus": 2, "installed_magnetometers": 2, "installed_sun_sensors": 2}
    runtime = UnifiedPersistentRuntime(replace(_config(4.0), sample_s=0.1, values=values))
    try:
        runtime.prepare()
        runtime.advance_to(0.5)
        changes = {
            "imu_gyro": [0.015, -0.003, 0.007],
            "imu_accel": [0.08, 0.05, 0.01],
            "mag": [5, -2, 1],
            "css": [0.13, 0, 0],
        }

        def send(channel, action):
            runtime.apply_command(_command("adcs.sensor.calibration.set", "subsystem.adcs", {
                "channel": channel, "unit": 1, "action": action, "correction": changes[channel],
            }))

        for channel in changes:
            send(channel, "apply")
        applied = runtime.advance_to(1.5)[-1]
        for channel, correction in changes.items():
            axes = "x" if channel == "css" else "xyz"
            assert [applied[f"adcs.sensor_calibration.{channel}.1.{axis}"] for axis in axes] == pytest.approx(
                correction[:len(axes)])
            assert all(applied[f"adcs.sensor_calibration.{channel}.2.{axis}"] == 0 for axis in axes)

        send("imu_gyro", "restore")
        restored = runtime.advance_to(2.5)[-1]
        assert restored["adcs.sensor_calibration.imu_gyro.1.x"] == 0
        assert restored["adcs.sensor_calibration.imu_accel.1.x"] == pytest.approx(0.08)
        assert restored["adcs.sensor_calibration.mag.1.x"] == pytest.approx(5)
    finally:
        runtime.finalize()


def test_star_tracker_alignment_rotates_only_future_exposures_in_tracker_axes():
    import numpy as np
    from Basilisk.architecture import messaging
    from Basilisk.utilities import RigidBodyKinematics as rbk
    from sat_sim.bsk_engine.star_tracker_exposure import StarTrackerExposure

    source = messaging.STSensorMsg()
    stage = StarTrackerExposure((0.4, 0.2, 0.2, None), source, messaging.SCStatesMsg(),
                                messaging.SpicePlanetStateMsg(), np.array([0, 0, 1]), lambda _: False)
    raw_dcm = rbk.PRV2C([0.15, 0, 0])
    raw_quaternion = rbk.C2EP(raw_dcm).tolist()
    output = stage.output.addSubscriber()

    def tick(index):
        payload = messaging.STSensorMsgPayload()
        payload.qInrtl2Case = raw_quaternion
        payload.timeTag = index
        now = index * 100_000_000
        source.write(payload, now)
        stage.UpdateState(now)

    tick(0)
    tick(1)
    stage.set_alignment([0, 0, 10])
    with pytest.raises(ValueError, match="180"):
        stage.set_alignment([180, 180, 0])
    for index in range(2, 5):
        tick(index)
    assert output().timeTag == 2
    np.testing.assert_allclose(rbk.EP2C(output().qInrtl2Case), raw_dcm, atol=1e-12)
    stage.set_alignment([0, 0, 0])
    for index in range(5, 9):
        tick(index)
    assert output().timeTag == 6
    np.testing.assert_allclose(rbk.EP2C(output().qInrtl2Case),
                               rbk.PRV2C([0, 0, np.radians(10)]) @ raw_dcm, atol=1e-12)
    assert stage.applied_alignment_deg.tolist() == [0, 0, 10]
    assert source.addSubscriber()().qInrtl2Case == pytest.approx(raw_quaternion)
    for index in range(9, 13):
        tick(index)
    assert stage.applied_alignment_deg.tolist() == [0, 0, 0]


def test_installed_star_alignment_is_per_unit_and_reaches_attitude_fusion():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(4.0), sample_s=0.1, values={
        "installed_star_trackers": 2,
        "attitude_sensor_combination": "star_imu",
        "fusion_star_units": "first",
    }))
    try:
        runtime.prepare()
        runtime.advance_to(0.5)
        prefix = "adcs.sensor_calibration.star."

        def send(action):
            runtime.apply_command(_command("adcs.sensor.calibration.set", "subsystem.adcs", {
                "channel": "star", "unit": 1, "action": action, "correction": [0, 0, 2],
            }))

        send("apply")
        sample = runtime.advance_to(1.5)[-1]
        assert sample["adcs.sensor_route.star.used_mask"] == 1
        assert sample[prefix+"1.z"] == pytest.approx(2)
        assert sample[prefix+"2.z"] == 0
        assert abs(sample["adcs.star_tracker.q3"] - sample["adcs.star_tracker.raw_q3"]) > 0.01
        send("restore")
        sample = runtime.advance_to(2.5)[-1]
        assert sample[prefix+"1.z"] == 0
        assert abs(sample["adcs.star_tracker.q3"] - sample["adcs.star_tracker.raw_q3"]) < 0.01
    finally:
        runtime.finalize()


def test_thruster_authorization_blocks_future_scheduled_pulses_per_device():
    from dataclasses import replace

    config = _propulsion_config()
    config = replace(config, sample_s=0.1, values={
        **config.values,
        "pulse_schedule": [[1.0, 0.8, 0.8], [2.5, 0.7, 0.7]],
    })
    runtime = UnifiedPersistentRuntime(config)
    try:
        runtime.prepare()
        runtime.advance_to(0.5)

        def authorize(index, enabled):
            runtime.apply_command(_command("propulsion.thruster.authorization.set", "whole_spacecraft", {
                "thruster_index": index, "enabled": enabled,
            }))

        authorize(0, False)
        firing = runtime.advance_to(1.3)[-1]
        assert firing["propulsion.burn_permitted"] == 1
        assert firing["propulsion.thruster_authorized_0"] == 0
        assert firing["propulsion.thruster_authorized_1"] == 1
        assert firing["propulsion.thruster_command_on_time_s_0"] == 0
        assert firing["propulsion.thrust_force_n_0"] == 0
        assert firing["propulsion.thrust_force_n_1"] > 0
        authorize(1, False)
        ongoing = runtime.advance_to(1.5)[-1]
        assert ongoing["propulsion.thruster_authorized_1"] == 0
        assert ongoing["propulsion.thrust_force_n_1"] > 0
        authorize(0, True)
        second = runtime.advance_to(2.8)[-1]
        assert second["propulsion.thruster_authorized_0"] == 1
        assert second["propulsion.thrust_force_n_0"] > 0
        assert second["propulsion.thrust_force_n_1"] == 0
        assert second["propulsion.fuel_mass_kg"] < firing["propulsion.fuel_mass_kg"]
    finally:
        runtime.finalize()


def test_thruster_authorization_rejects_manual_burn_without_replaying_it_on_restore():
    runtime = UnifiedPersistentRuntime(_propulsion_config())
    try:
        runtime.prepare()
        runtime.advance_to(0.5)

        def authorize(enabled, index=0):
            runtime.apply_command(_command("propulsion.thruster.authorization.set", "whole_spacecraft", {
                "thruster_index": index, "enabled": enabled,
            }, f"authorization-{index}"))

        authorize(True, 2)
        authorize(False)
        start = _command("propulsion.burn.set", "whole_spacecraft",
                         {"action": "start", "thruster_index": 0, "duration_s": 0.5}, "start")
        runtime.apply_command(start)
        assert runtime.advance_to(1.0)[-1]["propulsion.total_thrust_n"] == 0
        rejections = runtime.take_command_rejections()
        assert "未装载" in rejections["authorization-2"]
        assert "禁止点火" in rejections["start"]
        authorize(True)
        assert runtime.advance_to(1.5)[-1]["propulsion.total_thrust_n"] == 0
        runtime.apply_command(start)
        sample = runtime.advance_to(2.0)[-1]
        assert sample["propulsion.thrust_force_n_0"] > 0
        assert sample["propulsion.thrust_force_n_1"] == 0
    finally:
        runtime.finalize()


def test_solar_array_tracking_hold_preserves_body_normal_and_resume_changes_actual_power():
    from dataclasses import replace

    config = replace(_config(9.0), sample_s=0.1, values={
        "initial_pointing_error_deg": 0.0,
        "solar_normal_b_x": -1.0, "solar_normal_b_y": 0.0, "solar_normal_b_z": 0.0,
        "solar_tracking_enabled": True, "solar_tracking_max_slew_rad_s": 0.8,
    })
    runtime = UnifiedPersistentRuntime(config)
    try:
        runtime.prepare()
        prefix = "eps.solar_tracker."

        def normal(row):
            return tuple(row[prefix + f"normal_b_{axis}"] for axis in "xyz")

        def request(tracking):
            runtime.apply_command(_command("eps.solar_array.tracking.set", "whole_spacecraft",
                                           {"tracking": tracking}))

        tracking = runtime.advance_to(0.5)[-1]
        assert tracking[prefix + "tracking"] == 1
        assert tracking[prefix + "slew_rate_rad_s"] > 0.0
        request(False)
        held = runtime.advance_to(2.0)
        assert all(row[prefix + "tracking"] == 0 and row[prefix + "slew_rate_rad_s"] == 0.0 for row in held)
        assert all(normal(row) == pytest.approx(normal(tracking)) for row in held)
        assert max(row["eps.solar_array_power_w"] for row in held) < 1e-6
        request(True)
        resumed = runtime.advance_to(6.0)
        assert all(row[prefix + "tracking"] == 1 for row in resumed)
        assert max(row[prefix + "slew_rate_rad_s"] for row in resumed) <= 0.800001
        assert normal(resumed[-1]) != pytest.approx(normal(held[-1]))
        assert resumed[-1]["eps.solar_array_power_w"] > 20.0
    finally:
        runtime.finalize()


def test_solar_array_tracking_command_requires_installed_tracker():
    runtime = UnifiedPersistentRuntime(_config())
    try:
        runtime.prepare()
        runtime.apply_command(_command("eps.solar_array.tracking.set", "whole_spacecraft", {"tracking": True}))
        assert "eps.solar_tracker.tracking" not in runtime.advance_to(0.5)[-1]
        assert "未启用" in runtime.take_command_rejections()["command"]
    finally:
        runtime.finalize()


@pytest.mark.parametrize("direction, normal_x, installed, commanded, power_sign, unused", [
    ("charge", 1.0, 30.0, 7.0, 1, "rejected_charge_w"),
    ("discharge", -1.0, 15.0, 5.0, -1, "unserved_demand_w"),
])
def test_installed_battery_remote_power_limits_and_restore(direction, normal_x, installed, commanded, power_sign, unused):
    from dataclasses import replace

    config = replace(_config(6.0), sample_s=0.1, values={
        "initial_pointing_error_deg": 0.0,
        "solar_normal_b_x": normal_x, "solar_normal_b_y": 0.0, "solar_normal_b_z": 0.0,
        f"battery_max_{direction}_power_w": installed,
    })
    runtime = UnifiedPersistentRuntime(config)
    try:
        runtime.prepare()
        prefix = "eps.battery."

        def send(action, limit):
            runtime.apply_command(_command("eps.battery.power_limit.set", "whole_spacecraft", {
                "direction": direction, "action": action, "limit_w": limit,
            }))

        def verify(sample, limit):
            assert sample[prefix + direction + "_limit_w"] == limit
            assert sample[prefix + "terminal_power_w"] == pytest.approx(power_sign * limit, abs=1e-7)
            assert sample[prefix + unused] > 0

        base = runtime.advance_to(1.0)[-1]
        verify(base, installed)
        send("set", commanded)
        limited = runtime.advance_to(2.0)[-1]
        verify(limited, commanded)
        send("set", 0)
        held = runtime.advance_to(3.0)[-1]
        verify(held, 0)
        assert held["eps.battery_energy_j"] == pytest.approx(limited["eps.battery_energy_j"], abs=1e-7)
        send("restore", 0)
        restored = runtime.advance_to(4.0)[-1]
        verify(restored, installed)
        assert power_sign * (restored["eps.battery_energy_j"] - held["eps.battery_energy_j"]) > 0
        other = "charge" if direction == "discharge" else "discharge"
        assert restored[prefix + other + "_limit_w"] is None
    finally:
        runtime.finalize()


def test_battery_power_limit_fails_cleanly_without_limit_capable_model():
    runtime = UnifiedPersistentRuntime(_config())
    try:
        runtime.prepare()
        runtime.apply_command(_command("eps.battery.power_limit.set", "whole_spacecraft", {
            "direction": "charge", "action": "set", "limit_w": 7,
        }))
        assert "eps.battery.terminal_power_w" not in runtime.advance_to(0.5)[-1]
        assert "基础蓄电池模型" in runtime.take_command_rejections()["command"]
    finally:
        runtime.finalize()


def test_pdu_recovery_policy_changes_order_and_delay_without_reconnecting_early():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(5.0), sample_s=0.1, values={
        "initial_soc": 0.85,
        "pdu_initial_off_branches": ["adcs", "heater"],
        "pdu_restore_order": ["adcs", "heater"], "pdu_restore_delay_s": 5,
    }))
    try:
        runtime.prepare()
        ready = runtime.advance_to(0.5)[-1]
        assert ready["eps.pdu.recovery_off_mask"] == 3
        assert ready["eps.pdu.recovery_order_code"] == 1234
        runtime.apply_command(_command("eps.pdu.recovery.set", "whole_spacecraft", {
            "action": "set", "order": [2, 1, 3, 4], "delay_s": 1,
        }))
        frames = runtime.advance_to(3.0)
        assert frames[0]["eps.pdu.recovery_order_code"] == 2134
        assert frames[0]["eps.pdu.recovery_off_mask"] == 3
        assert frames[0]["eps.pdu.recovery_waiting_code"] == 2
        first = next(frame for frame in frames if frame["eps.pdu.heater_enabled"])
        second = next(frame for frame in frames if frame["eps.pdu.adcs_enabled"])
        assert not first["eps.pdu.adcs_enabled"]
        assert first["time_s"] - frames[0]["time_s"] == pytest.approx(1.0)
        assert second["time_s"] - first["time_s"] == pytest.approx(1.0)
        runtime.apply_command(_command("eps.pdu.recovery.set", "whole_spacecraft", {
            "action": "restore", "order": [1, 2, 3, 4], "delay_s": 0,
        }))
        restored = runtime.advance_to(3.5)[-1]
        assert restored["eps.pdu.recovery_order_code"] == 1234
        assert restored["eps.pdu.recovery_delay_s"] == 5
        assert restored["eps.pdu.recovery_off_mask"] == 0
        assert restored["eps.pdu.adcs_enabled"] == restored["eps.pdu.heater_enabled"] == 1
    finally:
        runtime.finalize()


def test_installed_load_remote_switch_respects_pdu_and_reapplies_startup_power():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(5.0), sample_s=0.1, values={
        "initial_soc": 0.85, "power_sink_branch": "adcs",
        "power_sink_nominal_power_w": 7, "power_sink_startup_power_w": 30,
        "power_sink_startup_duration_s": 0.3,
    }))
    try:
        runtime.prepare()

        def switch(enabled):
            runtime.apply_command(_command("eps.power_sink.set", "whole_spacecraft", {"enabled": enabled}))

        expected = runtime.advance_to(0.6)[-1]
        assert expected["eps.power_sink.demand_w"] == pytest.approx(7)
        switch(False)
        disabled = runtime.advance_to(1.0)[-1]
        assert disabled["eps.power_sink.requested"] == disabled["eps.power_sink.enabled"] == 0
        assert disabled["eps.power_sink.demand_w"] == 0 and disabled["eps.pdu.adcs_enabled"] == 1
        switch(True)
        starting = runtime.advance_to(1.1)[-1]
        assert starting["eps.power_sink.requested"] == starting["eps.power_sink.enabled"] == 1
        assert starting["eps.power_sink.demand_w"] == pytest.approx(30)
        runtime.apply_command(_command("eps.load.set", "subsystem.eps", {"load_id": "adcs", "enabled": False}))
        unavailable = runtime.advance_to(1.5)[-1]
        assert unavailable["eps.power_sink.requested"] == 1
        assert unavailable["eps.power_sink.enabled"] == unavailable["eps.power_sink.demand_w"] == 0
    finally:
        result = runtime.finalize()
    assert result["summary"]["resource_closure_evidence"]["status"] == "PASS"
    inventory = result["summary"]["power_authority_inventory"]
    assert any(row["role"] == "installed_load" and "installed_power_load" in row["recorder_names"]
               for row in inventory["authorities"])


def test_electronics_heater_controls_and_sensor_switch_do_not_change_battery_loop():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(5.0), sample_s=0.1, values={
        "initial_battery_temp_k": 270.0,
    }))
    battery, electronics = ("thermal.heater_loop." + circuit + "." for circuit in ("battery", "electronics"))
    try:
        runtime.prepare()

        def send(operation, **parameters):
            runtime.apply_command(_command("thermal.heater."+operation+".set", "whole_spacecraft",
                                           {"circuit": "electronics", **parameters}))

        base = runtime.advance_to(0.5)[-1]
        assert base[battery+"power_w"] == 12
        assert base[electronics+"power_w"] == 0
        send("control", mode="on")
        forced = runtime.advance_to(1.0)[-1]
        assert forced[electronics+"mode_code"] == 1
        assert forced[electronics+"power_w"] == 8
        send("parameters", setpoint_k=285, hysteresis_k=3, power_w=6)
        adjusted = runtime.advance_to(1.5)[-1]
        assert adjusted[electronics+"power_w"] == 6
        assert adjusted[electronics+"setpoint_k"] == 285
        assert adjusted[battery+"setpoint_k"] == base[battery+"setpoint_k"]
        send("control", mode="auto")
        original_sensor = runtime.advance_to(2.0)[-1]
        assert original_sensor[electronics+"power_w"] == 0
        send("sensor", sensor="battery")
        selected = runtime.advance_to(2.5)[-1]
        assert selected[electronics+"sensor_code"] == 1 and selected[electronics+"target_code"] == 2
        assert selected[electronics+"node_temp_k"] == pytest.approx(selected["thermal.battery_temp_k"])
        assert selected[electronics+"power_w"] == 6 and selected[electronics+"delivered_heat_w"] == pytest.approx(5.7)
        assert selected[battery+"power_w"] == 12
        send("sensor", sensor="electronics")
        restored = runtime.advance_to(3.0)[-1]
        assert restored[electronics+"sensor_code"] == restored[electronics+"target_code"] == 2
        assert restored[electronics+"power_w"] == 0
    finally:
        runtime.finalize()


def test_deployable_radiator_command_controls_heat_rejection_and_restores_automatic():
    runtime = UnifiedPersistentRuntime(_config(4.0))
    try:
        runtime.prepare()

        def set_mode(node, mode):
            runtime.apply_command(_command("thermal.radiator.control.set", "whole_spacecraft",
                                           {"radiator": node, "mode": mode}))

        start = runtime.advance_to(0.5)[-1]
        assert start["thermal.radiator.electronics.deployable"] == 1
        assert start["thermal.electronics_radiator_rejected_w"] == 0
        set_mode("electronics", "deploy")
        opened = runtime.advance_to(1.0)[-1]
        assert opened["thermal.radiator.electronics.mode_code"] == 1
        assert opened["thermal.electronics_radiator_on"] == 1
        assert opened["thermal.electronics_radiator_rejected_w"] > 50
        assert opened["thermal.payload_radiator_rejected_w"] == 0
        set_mode("electronics", "auto")
        automatic = runtime.advance_to(1.5)[-1]
        assert automatic["thermal.radiator.electronics.mode_code"] == 0
        assert automatic["thermal.electronics_radiator_rejected_w"] == 0
        set_mode("payload", "deploy")
        assert runtime.advance_to(2.0)[-1]["thermal.payload_radiator_rejected_w"] > 50
        set_mode("payload", "stow")
        stowed = runtime.advance_to(2.5)[-1]
        assert stowed["thermal.radiator.payload.mode_code"] == 2
        assert stowed["thermal.payload_radiator_on"] == stowed["thermal.payload_radiator_rejected_w"] == 0
    finally:
        runtime.finalize()


def test_fixed_radiator_rejects_command_without_changing_heat_rejection():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(), values={"radiator_normal_b": [0, 0, -1]}))
    try:
        runtime.prepare()
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline["thermal.radiator.payload.deployable"] == 0
        assert baseline["thermal.payload_radiator_rejected_w"] > 0
        runtime.apply_command(_command("thermal.radiator.control.set", "whole_spacecraft",
                                       {"radiator": "payload", "mode": "stow"}))
        still_rejects = runtime.advance_to(1.0)[-1]
        assert "固定散热器" in runtime.take_command_rejections()["command"]
        assert still_rejects["thermal.radiator.payload.mode_code"] == 0
        assert still_rejects["thermal.payload_radiator_rejected_w"] > 0
    finally:
        runtime.finalize()


def test_payload_standby_prewarms_and_exposure_command_changes_actual_frame_stream():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(7.0), sample_s=0.1, values={
        "mission_mode": "observation", "mission_payload_request": "on_request",
        "payload_warmup_s": 1.0, "payload_standby_power_w": 5.0,
        "payload_sensor_frame_rate_hz": 2.0, "payload_sensor_integration_time_s": 0.5,
        "payload_sensor_bits_per_frame": 1000,
    }))
    frames_key = "payload.sensor.cumulative_frames"
    data_key = "payload.cumulative_observation_data_bits"
    try:
        runtime.prepare()

        def mode(name):
            runtime.apply_command(_command("payload.instrument.mode.set", "whole_spacecraft", {"mode": name}))

        mode("off")
        off = runtime.advance_to(1.0)[-1]
        assert off["payload.instrument.control_mode_code"] == 1
        assert off["mission.payload_requested"] == 1 and off["payload.active"] == 0
        assert off["payload.observation_expected_power_w"] == 0 and off[frames_key] == 0
        mode("standby")
        standby = runtime.advance_to(2.5)
        assert standby[0]["payload.observation_phase"] == 1
        assert standby[-1]["payload.observation_phase"] == 0
        assert all(row["payload.active"] == 0 and row[frames_key] == 0 for row in standby)
        assert standby[-1]["payload.observation_expected_power_w"] == 5
        mode("inherit")
        started = runtime.advance_to(3.5)
        assert started[0]["payload.active"] == 1, "The preceding standby interval must prewarm the instrument"
        existing = started[-1][frames_key]
        assert existing == 2

        def exposure(rate, interval, identifier):
            runtime.apply_command(_command("payload.sensor.exposure.set", "whole_spacecraft",
                                           {"frame_rate_hz": rate, "integration_time_s": interval}, identifier))

        exposure(8.0, 0.25, "invalid-exposure")
        exposure(4.0, 0.2, "updated-exposure")
        faster = runtime.advance_to(4.5)
        assert "不得超过帧周期" in runtime.take_command_rejections()["invalid-exposure"]
        assert faster[0][frames_key] == existing
        assert faster[-1][frames_key] == existing + 4
        assert faster[-1][data_key] == 1000 * (existing + 4)
        assert faster[-1]["payload.sensor.frame_rate_hz"] == 4
        assert faster[-1]["payload.sensor.integration_time_s"] == pytest.approx(0.2)
        mode("off")
        stopped = runtime.advance_to(5.5)[-1]
        assert stopped[frames_key] == faster[-1][frames_key]
        assert stopped["payload.generated_bps"] == 0
    finally:
        runtime.finalize()


def test_transmitter_remote_shutdown_preserves_downlink_request_and_restarts_startup_clock():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(8.0), sample_s=0.1, values={
        "mission_payload_request": "on_request", "mission_downlink_request": "on_request",
        "comm_max_pointing_error_deg": 180, "inclination_deg": 0,
        "rf_station_network": [[0, 0, 0, 5, 1_500_000], [0, 1, 0, 5, 1_500_000]],
        "rf_transmitter_startup_delay_s": 1.0,
    }))
    try:
        runtime.prepare()

        def mode(value):
            runtime.apply_command(_command("comm_data.transmitter.mode.set", "whole_spacecraft", {"mode": value}))

        prefix = "comm.transmitter."
        baseline = runtime.advance_to(2.0)[-1]
        assert baseline[prefix+"startup_ready"] and baseline["comm.downlink_rate_bps"] > 0
        mode("off")
        stopped = runtime.advance_to(3.0)
        assert all(row["mission.downlink_requested"] == 1 and row["eps.pdu.comm_enabled"] == 1 for row in stopped)
        assert all(row[prefix+"mode_code"] == 2 and not row[prefix+"startup_powered"]
                   and row["comm.downlink_rate_bps"] == 0 for row in stopped)
        assert stopped[-1]["comm.cumulative_delivered_bits"] == pytest.approx(baseline["comm.cumulative_delivered_bits"])
        mode("on")
        restarted = runtime.advance_to(4.5)
        first = restarted[0]
        assert first[prefix+"startup_requested"] and first[prefix+"startup_powered"]
        assert first[prefix+"startup_elapsed_s"] == 0 and first["comm.downlink_rate_bps"] == 0
        ready = next(row for row in restarted if row[prefix+"startup_ready"])
        assert ready["time_s"] - first["time_s"] == pytest.approx(1.0)
        assert restarted[-1]["comm.downlink_rate_bps"] > 0
        assert restarted[-1]["comm.cumulative_delivered_bits"] > stopped[-1]["comm.cumulative_delivered_bits"]
        mode("auto")
        following = runtime.advance_to(5.0)[-1]
        assert following[prefix+"mode_code"] == 0
        assert following[prefix+"startup_ready"] and following["comm.downlink_rate_bps"] > 0
        runtime.apply_command(_command("eps.load.set", "subsystem.eps", {"load_id": "downlink", "enabled": False}))
        mode("on")
        denied = runtime.advance_to(5.5)[-1]
        assert denied[prefix+"startup_requested"] and not denied[prefix+"startup_powered"]
        assert denied["comm.downlink_rate_bps"] == 0
    finally:
        runtime.finalize()


def test_realtime_transmitter_uses_zero_delay_when_none_is_configured():
    runtime = UnifiedPersistentRuntime(_config())
    try:
        runtime.prepare()
        row = runtime.advance_to(0.5)[-1]
        assert row["comm.transmitter.mode_code"] == 0
        if row["comm.transmitter.startup_powered"]:
            assert row["comm.transmitter.startup_ready"]
    finally:
        runtime.finalize()


def test_remote_carrier_retunes_all_transmit_paths_and_keeps_fixed_station_frequency():
    import math
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(7.0), sample_s=0.1, values={
        "mission_payload_request": "on_request", "mission_downlink_request": "on_request",
        "comm_max_pointing_error_deg": 180, "inclination_deg": 0,
        "rf_station_network": [[0, 0, 0, 5, 1_500_000], [0, 1, 0, 5, 1_500_000]],
        "rf_station_receivers": {"2": {"frequency_hz": 2.2e9}},
        "rf_freq_hz": 2.2e9,
    }))
    freq = "comm.link_budget.carrier_frequency_hz"
    loss = "comm.link_budget.free_space_path_loss_db"
    rate = "comm.downlink_rate_bps"
    ebn0 = "comm.link_budget.predicted_ebn0_db"
    try:
        runtime.prepare()

        def station(unit):
            runtime.apply_command(_command("comm_data.station.set", "subsystem.comm_data", {"station": unit}))

        def frequency(action, value):
            runtime.apply_command(_command("comm_data.transmitter.frequency.set", "whole_spacecraft", {
                "action": action, "frequency_hz": value,
            }))

        station(1)
        first = runtime.advance_to(1.0)[-1]
        assert first[freq] == 2.2e9 and first[rate] > 0
        station(2)
        fixed = runtime.advance_to(1.5)[-1]
        assert fixed[rate] > 0
        station(1)
        frequency("set", 2.5e9)
        raised = runtime.advance_to(2.0)[-1]
        assert raised[freq] == 2.5e9 and raised[rate] > 0
        diff = 20 * math.log10(2.5 / 2.2)
        assert raised[loss] - first[loss] == pytest.approx(diff, abs=0.01)
        assert raised[ebn0] == pytest.approx(first[ebn0] - diff, abs=0.1)
        station(2)
        detuned = runtime.advance_to(2.5)[-1]
        assert detuned[freq] == 2.5e9 and detuned["comm.radio.selected_station"] == 2
        assert detuned[rate] == 0
        assert detuned["comm.native_cnr"] < fixed["comm.native_cnr"] * 0.01
        frequency("restore", 2.2e9)
        restored = runtime.advance_to(3.0)[-1]
        assert restored[freq] == 2.2e9 and restored[rate] > 0
    finally:
        runtime.finalize()


def test_transmitter_rf_power_changes_both_station_paths_and_bus_load():
    import math
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(7.0), sample_s=0.1, values={
        "mission_payload_request": "on_request", "mission_downlink_request": "on_request",
        "comm_max_pointing_error_deg": 180, "inclination_deg": 0,
        "rf_station_network": [[0, 0, 0, 5, 1_500_000], [0, 1, 0, 5, 1_500_000]],
    }))
    configured = "comm.transmitter.configured_rf_power_w"
    actual = "comm.transmitter.actual_rf_power_w"
    load = "eps.loads.comm_power_w"
    ebn0 = "comm.link_budget.predicted_ebn0_db"
    rate = "comm.downlink_rate_bps"
    try:
        runtime.prepare()

        def station(unit):
            runtime.apply_command(_command("comm_data.station.set", "subsystem.comm_data", {"station": unit}))

        def power(parameters, command_id="power"):
            runtime.apply_command(_command(
                "comm_data.transmitter.power.set", "whole_spacecraft", parameters, command_id=command_id,
            ))

        station(1)
        first = runtime.advance_to(1.0)[-1]
        station(2)
        second = runtime.advance_to(1.5)[-1]
        assert first[rate] > 0 and second[rate] > 0
        power({"action": "set", "power_w": 1.0})
        reduced_second = runtime.advance_to(2.0)[-1]
        station(1)
        reduced_first = runtime.advance_to(2.5)[-1]
        for original, reduced in ((first, reduced_first), (second, reduced_second)):
            assert original[configured] == original[actual] == 5.0
            assert reduced[configured] == reduced[actual] == 1.0
            assert reduced[load] == pytest.approx(original[load] - 4.0)
            # Remove the geometric CNR change between the two observed frames.
            geometry_delta_db = 10 * math.log10(reduced["comm.native_cnr"] / original["comm.native_cnr"])
            assert reduced[ebn0] - geometry_delta_db == pytest.approx(original[ebn0] - 6.99, abs=0.01)
            assert reduced[rate] > 0
        power({"action": "set", "power_w": 6.0}, "over-installed-power")
        assert runtime.advance_to(3.0)[-1][configured] == 1.0
        assert "5 W" in runtime.take_command_rejections()["over-installed-power"]
        power({"action": "restore"})
        restored = runtime.advance_to(3.5)[-1]
        assert restored[configured] == restored[actual] == 5.0
        assert restored[load] == pytest.approx(first[load])
        assert restored["eps.branch.comm_power_w"] > 0.0
        assert restored["comm.downlink_rate_bps"] > 0.0

        runtime.apply_command(_command(
            "comm_data.downlink.set", "subsystem.comm_data",
            {"enabled": False, "rate_bps": 0.0}, "comm-power-unload",
        ))
        unloaded = runtime.advance_to(4.0)[-1]
        assert unloaded["eps.pdu.comm_enabled"] == 0
        assert unloaded["eps.branch.comm_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["comm.transmitter.actual_rf_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["comm.downlink_rate_bps"] == pytest.approx(0.0, abs=1e-9)

        runtime.apply_command(_command(
            "comm_data.downlink.set", "subsystem.comm_data",
            {"enabled": True, "rate_bps": 1_000_000.0}, "comm-power-restore",
        ))
        comm_restored = runtime.advance_to(4.5)[-1]
        assert comm_restored["eps.pdu.comm_enabled"] == 1
        assert comm_restored["eps.branch.comm_power_w"] > 0.0
        assert comm_restored["comm.transmitter.actual_rf_power_w"] > 0.0
        assert comm_restored["comm.downlink_rate_bps"] > 0.0

        runtime.apply_command(_command("comm_data.transmitter.mode.set", "whole_spacecraft", {"mode": "off"}))
        stopped = runtime.advance_to(5.0)[-1]
        assert stopped[configured] == 5.0 and stopped[actual] == stopped[rate] == 0.0
    finally:
        runtime.finalize()


@pytest.mark.parametrize("modcod_mode", ["legacy", "fixed", "adaptive"])
def test_link_threshold_remote_blocks_and_restores_downlink_with_visible_station(modcod_mode):
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(6.0), sample_s=0.1, values={
        "mission_payload_request": "on_request", "mission_downlink_request": "on_request",
        "comm_max_pointing_error_deg": 180, "inclination_deg": 0,
        "rf_min_elevation_deg": 5, "rf_max_range_m": 1_500_000,
        "rf_required_ebn0_db": 3.0, "rf_required_margin_db": 2.0,
        "rf_modcod_mode": modcod_mode,
    }))
    prefix = "comm.link_budget."
    delivery = "comm.cumulative_delivered_bits"
    rate = "comm.downlink_rate_bps"

    def apply(parameters, command_id):
        runtime.apply_command(_command(
            "comm_data.link_budget.threshold.set", "whole_spacecraft", parameters, command_id,
        ))

    try:
        runtime.prepare()
        baseline = runtime.advance_to(1.0)[-1]
        assert baseline["ground_station.station_1.reception_mode_code"] == 0
        assert baseline[prefix + "required_ebn0_db"] == 3.0
        assert baseline[prefix + "minimum_margin_db"] == 2.0
        assert baseline[prefix + "margin_ok"] and baseline[rate] > 0

        apply({"action": "set", "required_ebn0_db": 20.0, "minimum_margin_db": 30.0}, "raise-threshold")
        stopped = runtime.advance_to(2.0)[-1]
        assert stopped[prefix + "threshold_override"]
        assert stopped[prefix + "required_ebn0_db"] == 20.0
        assert stopped[prefix + "minimum_margin_db"] == 30.0
        assert stopped["comm.geometric_access"] and stopped["mission.downlink_requested"]
        assert stopped[prefix + "margin_db"] < 30 and not stopped[prefix + "margin_ok"]
        assert stopped[rate] == 0 and stopped[delivery] == pytest.approx(baseline[delivery])
        assert stopped["data.storage_bits"] > baseline["data.storage_bits"]

        apply({"action": "set", "required_ebn0_db": 3.0}, "missing-margin")
        rejected = runtime.advance_to(2.5)[-1]
        assert "请同时填写" in runtime.take_command_rejections()["missing-margin"]
        assert rejected[prefix + "required_ebn0_db"] == 20.0 and rejected[rate] == 0

        apply({"action": "restore"}, "restore-threshold")
        restored = runtime.advance_to(3.0)[-1]
        assert not restored[prefix + "threshold_override"] and restored[prefix + "margin_ok"]
        assert restored[prefix + "required_ebn0_db"] == 3.0
        assert restored[prefix + "minimum_margin_db"] == 2.0
        assert restored[rate] > 0 and restored[delivery] > stopped[delivery]
    finally:
        runtime.finalize()


@pytest.mark.parametrize("multi_site", [False, True])
def test_remote_ground_reception_respects_geometry_and_restores_station_windows(multi_site):
    from dataclasses import replace

    settings = {
        "mission_payload_request": "on_request", "mission_downlink_request": "on_request",
        "comm_max_pointing_error_deg": 180, "inclination_deg": 0,
        "rf_station_windows": [[1, 0.0, 4.0]],
    }
    if multi_site:
        settings["rf_station_network"] = [[0, 0, 0, 5, 1_500_000], [0, 1, 0, 5, 1_500_000]]
    runtime = UnifiedPersistentRuntime(replace(_config(6.0), sample_s=0.1, values=settings))
    site = "ground_station.station_1."
    actual_station = "comm.radio.selected_station"
    rate = "comm.downlink_rate_bps"
    delivered = "comm.cumulative_delivered_bits"
    fallback = 2 if multi_site else 0

    def apply(mode, **parameters):
        runtime.apply_command(_command("comm_data.station.reception.set", "whole_spacecraft", {
            "station": 1, "mode": mode, **parameters,
        }, mode))

    runtime.prepare()
    try:
        baseline = runtime.advance_to(1.0)[-1]
        assert baseline[actual_station] == 1 and baseline[rate] > 0
        assert baseline[site + "reception_mode_code"] == 0 and baseline[site + "available"]

        apply("hold")
        held = runtime.advance_to(2.0)[-1]
        assert held[site + "reception_mode_code"] == 1 and held[site + "has_access"]
        assert not held[site + "available"] and held[actual_station] == fallback
        if multi_site:
            assert held["ground_station.station_2.available"] and held[delivered] > baseline[delivered]
        else:
            assert held[rate] == 0 and held[delivered] == pytest.approx(baseline[delivered])

        apply("window", start_s=2.5, end_s=3.0)
        interval = runtime.advance_to(3.2)
        open_frame = next(row for row in interval if row[site + "available"])
        assert open_frame["time_s"] == pytest.approx(2.5)
        assert open_frame[site + "reception_mode_code"] == 2 and open_frame[actual_station] == 1
        assert open_frame[site + "reception_start_s"] == 2.5 and open_frame[site + "reception_end_s"] == 3.0
        closed = next(row for row in interval if row["time_s"] >= 3.0)
        assert not closed[site + "available"] and closed[actual_station] == fallback

        apply("window", start_s=0.0, end_s=1.0)
        assert runtime.advance_to(3.4)[-1][site + "reception_start_s"] == 2.5
        assert "结束时间须晚于" in runtime.take_command_rejections()["window"]

        apply("plan")
        planned = runtime.advance_to(4.2)
        assert planned[0][site + "reception_mode_code"] == 0 and planned[0][actual_station] == 1
        assert planned[0][site + "reception_start_s"] is None
        assert planned[-1][site + "has_access"] and not planned[-1][site + "available"]
        assert planned[-1][actual_station] == fallback
    finally:
        runtime.finalize()


def test_tank_feed_isolation_blocks_scheduled_and_manual_pulses_without_replay():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(7.0), sample_s=0.1, values={
        "propulsion_enabled": True,
        "propulsion_min_burn_soc": 0,
        "pulse_schedule": [[1.5, 0.5, 0.5], [4.0, 1.0, 1.0]],
    }))
    opened = "propulsion.fuel_tank.feed_open"
    permitted = "propulsion.burn_permitted"
    thrust = "propulsion.total_thrust_n"
    mass = "propulsion.fuel_mass_kg"

    def feed(value, command_id):
        runtime.apply_command(_command("propulsion.tank.feed.set", "whole_spacecraft", {
            "open": value,
        }, command_id))

    runtime.prepare()
    try:
        baseline = runtime.advance_to(0.5)[-1]
        assert baseline[opened] and baseline[permitted]
        feed(False, "isolate")
        isolated = runtime.advance_to(1.0)[-1]
        assert not isolated[opened] and not isolated[permitted]
        runtime.apply_command(_command("propulsion.burn.set", "whole_spacecraft", {
            "action": "start", "thruster_index": 0, "duration_s": 0.5,
        }, "manual-while-isolated"))
        skipped = runtime.advance_to(2.5)
        assert all(row[thrust] == 0 and row[mass] == baseline[mass] for row in skipped)
        assert "贮箱供给已隔离" in runtime.take_command_rejections()["manual-while-isolated"]

        feed(True, "reopen")
        restored = runtime.advance_to(3.5)
        assert all(row[opened] and row[permitted] for row in restored)
        assert all(row[thrust] == 0 and row[mass] == baseline[mass] for row in restored)
        burning = runtime.advance_to(4.3)[-1]
        assert burning[thrust] > 0 and burning[mass] < baseline[mass]
        feed(False, "isolate-during-pulse")
        ongoing = runtime.advance_to(4.6)[-1]
        assert ongoing[opened] and ongoing[mass] < burning[mass]
        assert "脉冲仍在执行" in runtime.take_command_rejections()["isolate-during-pulse"]
    finally:
        runtime.finalize()


def test_steerable_antenna_tracks_within_limits_and_changes_live_link_budget():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(10.0), sample_s=0.1, values={
        "mission_payload_request": "on_request", "mission_downlink_request": "on_request",
        "comm_max_pointing_error_deg": 180, "inclination_deg": 0,
        "spacecraft_antenna_orientation_b": [0, -0.1763269807, 0],
        "spacecraft_antenna_mount_enabled": True,
        "spacecraft_antenna_mount_rate_deg_s": 20.0,
        "spacecraft_antenna_mount_travel_deg": 35.0,
    }))
    prefix = "comm.antenna.mount."
    ebn0 = "comm.link_budget.predicted_ebn0_db"
    rate = "comm.downlink_rate_bps"

    def point(tracking):
        runtime.apply_command(_command("comm_data.antenna.pointing.set", "whole_spacecraft", {
            "tracking": tracking,
        }))

    runtime.prepare()
    try:
        baseline = runtime.advance_to(1.0)[-1]
        assert not baseline[prefix + "tracking"] and baseline[prefix + "travel_deg"] == pytest.approx(0, abs=1e-8)
        assert baseline[rate] > 0 and baseline[prefix + "off_boresight_deg"] > 40
        point(True)
        tracking = runtime.advance_to(4.0)
        assert all(row[prefix + "tracking"] for row in tracking)
        assert max(row[prefix + "slew_rate_deg_s"] for row in tracking) <= 20.0 + 1e-6
        assert max(row[prefix + "travel_deg"] for row in tracking) == pytest.approx(35.0)
        assert tracking[-1][prefix + "off_boresight_deg"] < baseline[prefix + "off_boresight_deg"] - 25
        assert tracking[-1][ebn0] > baseline[ebn0] + 5 and tracking[-1][rate] > 0
        point(False)
        stowing = runtime.advance_to(7.0)
        assert all(not row[prefix + "tracking"] for row in stowing)
        assert max(row[prefix + "slew_rate_deg_s"] for row in stowing) <= 20.0 + 1e-6
        assert stowing[-1][prefix + "travel_deg"] == pytest.approx(0, abs=1e-6)
        assert stowing[-1][ebn0] < tracking[-1][ebn0] - 5
    finally:
        runtime.finalize()


def test_payload_sequence_starts_from_standby_caps_generation_and_cancels():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(6), sample_s=0.1, values={
        "mission_payload_request": "off_request", "mission_downlink_request": "off_request",
        "payload_sensor_frame_rate_hz": 20,
        "payload_sensor_bits_per_frame": 1000, "payload_sensor_integration_time_s": 0.03,
        "payload_sensor_field_of_view_half_angle_deg": 180, "payload_max_pointing_error_deg": 180,
    }))
    prefix = "payload.sensor.sequence."
    cumulative = "payload.cumulative_observation_data_bits"

    def control(action, **parameters):
        runtime.apply_command(_command("payload.sensor.sequence.set", "whole_spacecraft", {
            "action": action, **parameters,
        }))

    runtime.prepare()
    try:
        standby = runtime.advance_to(0.5)[-1]
        assert standby[cumulative] == 0 and not standby["mission.payload_requested"]
        control("start", frames=3)
        done = runtime.advance_to(1.5)[-1]
        assert done[prefix + "status_code"] == 2
        assert done[prefix + "acquired_frames"] == done[prefix + "target_frames"] == 3
        assert done[cumulative] == 3000 and done["data.storage_bits"] == 3000
        assert done["payload.generated_bps"] == 0 and not done["mission.payload_requested"]
        control("start", frames=100)
        active = runtime.advance_to(2.0)[-1]
        assert active[prefix + "status_code"] == 1 and 0 < active[prefix + "acquired_frames"] < 100
        control("cancel")
        stopped = runtime.advance_to(3.0)[-1]
        assert stopped[prefix + "status_code"] == 3 and stopped[prefix + "stopped_s"] == pytest.approx(2.0)
        assert stopped[prefix + "acquired_frames"] == active[prefix + "acquired_frames"]
        assert stopped[cumulative] == active[cumulative] and stopped["payload.generated_bps"] == 0
        control("inherit")
        inherited = runtime.advance_to(3.5)[-1]
        assert inherited[prefix + "status_code"] == 0 and inherited[cumulative] == stopped[cumulative]
    finally:
        runtime.finalize()


def test_remote_shedding_order_changes_branch_permits_with_the_installed_soc_ladder():
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(4.0), sample_s=0.1, values={
        "initial_soc": 0.52, "payload_min_soc": 0.55, "comm_min_soc": 0.5,
        "heater_min_soc": 0.3, "adcs_min_soc": 0.2,
        "mission_downlink_request": "on_request", "mission_payload_request": "on_request",
        "power_sink_branch": "comm", "power_sink_nominal_power_w": 7,
    }))
    prefix = "eps.pdu."
    runtime.prepare()
    try:
        before = runtime.advance_to(0.5)[-1]
        assert before[prefix + "shed_order_code"] == 4321
        assert before[prefix + "comm_enabled"] and not before[prefix + "payload_enabled"]
        assert before["eps.power_sink.demand_w"] == 7
        runtime.apply_command(_command("eps.pdu.shedding.set", "whole_spacecraft", {
            "action": "set", "order": [3, 4, 2, 1],
        }))
        changed = runtime.advance_to(1.5)[-1]
        assert changed[prefix + "shed_order_code"] == 3421 and changed[prefix + "shed_order_override"]
        assert changed[prefix + "comm_min_soc"] == 0.55 and changed[prefix + "payload_min_soc"] == 0.5
        assert changed[prefix + "payload_enabled"] and not changed[prefix + "comm_enabled"]
        assert changed["eps.power_sink.requested"] and changed["eps.power_sink.demand_w"] == 0
        assert changed[prefix + "recovery_order_code"] == before[prefix + "recovery_order_code"]
        runtime.apply_command(_command("eps.pdu.shedding.set", "whole_spacecraft", {"action": "restore"}))
        restored = runtime.advance_to(2.5)[-1]
        assert restored[prefix + "shed_order_code"] == 4321 and not restored[prefix + "shed_order_override"]
        assert restored[prefix + "comm_enabled"] and not restored[prefix + "payload_enabled"]
        assert restored["eps.power_sink.demand_w"] == 7
    finally:
        runtime.finalize()



def test_r13_battery_heater_has_measurable_long_horizon_temperature_response() -> None:
    """Compare matched native runs; heater power must change the battery's real temperature."""
    from dataclasses import replace

    def run_case(*, heater_enabled: bool):
        config = replace(_config(600.0), sample_s=0.5, values={
            "mission_mode": "standby",
            "initial_soc": 0.9,
            "initial_battery_temp_k": 270.0,
            "battery_heater_setpoint_k": 286.0,
            "battery_heater_power_w": 12.0,
            "battery_heater_control_mode": "off",
            "heater_initial_on": False,
        })
        runtime = UnifiedPersistentRuntime(config)
        runtime.prepare()
        try:
            baseline = runtime.advance_to(0.5)[-1]
            runtime.apply_command(_command(
                "thermal.heater.control.set", "whole_spacecraft",
                {"mode": "on" if heater_enabled else "off"},
                "long-horizon-heater-on" if heater_enabled else "long-horizon-heater-off",
            ))
            rows = runtime.advance_to(600.0)
            final = rows[-1]
            # The source is the native battery-node heat bridge. Integrate its
            # measured thermal power over the native 0.5 s telemetry cadence.
            deposited_energy_j = sum(
                max(0.0, float(row.get("thermal.battery.heater_heat_w", 0.0))) * 0.5
                for row in rows
            )
            return baseline, final, deposited_energy_j
        finally:
            if runtime.current_time_s > 0.0:
                runtime.finalize()
            else:
                runtime.abort()

    off_baseline, off_final, off_energy_j = run_case(heater_enabled=False)
    on_baseline, on_final, on_energy_j = run_case(heater_enabled=True)

    temperature = "thermal.battery_temp_k"
    assert off_baseline[temperature] == pytest.approx(on_baseline[temperature], abs=1e-6)
    assert off_final["eps.branch.heater_power_w"] == pytest.approx(0.0, abs=1e-9)
    assert off_final["thermal.battery.heater_heat_w"] == pytest.approx(0.0, abs=1e-9)
    assert off_energy_j == pytest.approx(0.0, abs=1e-6)

    assert on_final["eps.branch.heater_power_w"] > 0.0
    assert on_final["thermal.battery.heater_heat_w"] > 0.0
    assert on_energy_j > 5_000.0
    # Matched initial state and same native model/environment isolate the
    # heater contribution; a positive instantaneous input alone is insufficient.
    assert on_final[temperature] > off_final[temperature] + 0.25


def test_r13_whole_spacecraft_cross_subsystem_power_data_thermal_ab_a() -> None:
    """One native session correlates EPS, ADCS, payload, comm and thermal A/B/A."""
    from dataclasses import replace

    runtime = UnifiedPersistentRuntime(replace(_config(7.0), sample_s=0.1, values={
        "mission_mode": "observation",
        "initial_soc": 0.9,
        "mission_payload_request": "on_request",
        "mission_downlink_request": "on_request",
        "comm_max_pointing_error_deg": 180,
        "inclination_deg": 0,
        "rf_station_network": [[0, 0, 0, 5, 1_500_000], [0, 1, 0, 5, 1_500_000]],
        "pdu_branch_power_limits_w": {"adcs": 50.0},
        "battery_heater_setpoint_k": 286.0,
        "battery_heater_control_mode": "off",
        "heater_initial_on": False,
        "battery_heater_power_w": 12.0,
    }))
    def command(operation, target, parameters, command_id):
        runtime.apply_command(_command(operation, target, parameters, command_id))

    runtime.prepare()
    try:
        command("comm_data.station.set", "subsystem.comm_data", {"station": 1}, "r13-station")
        command("payload.data_rate.set", "whole_spacecraft", {"rate_bps": 350000}, "r13-payload-rate")
        command("payload.observation.set", "whole_spacecraft", {"enabled": True}, "r13-payload-start")
        baseline = runtime.advance_to(1.0)[-1]

        assert baseline["eps.branch.adcs_power_w"] > 0.0
        assert baseline["eps.branch.payload_power_w"] > 0.0
        assert baseline["payload.active"] == 1
        assert baseline["payload.generated_bps"] == pytest.approx(350000)
        assert baseline["eps.branch.comm_power_w"] > 0.0
        assert baseline["comm.transmitter.actual_rf_power_w"] > 0.0
        assert baseline["comm.downlink_rate_bps"] > 0.0
        assert baseline["eps.branch.heater_power_w"] == pytest.approx(0.0, abs=1e-9)

        command("eps.branch.limit.set", "whole_spacecraft",
                {"branch": "adcs", "limit_w": 0.0}, "r13-adcs-unload")
        command("eps.load.set", "subsystem.eps",
                {"load_id": "payload", "enabled": False}, "r13-payload-unload")
        command("comm_data.downlink.set", "subsystem.comm_data",
                {"enabled": False, "rate_bps": 0.0}, "r13-comm-unload")
        command("thermal.heater.control.set", "whole_spacecraft",
                {"mode": "on"}, "r13-heater-on")
        unloaded = runtime.advance_to(2.0)[-1]

        assert unloaded["eps.branch.adcs_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["eps.branch.payload_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["payload.active"] == 0 and unloaded["payload.generated_bps"] == 0
        assert unloaded["eps.branch.comm_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["comm.transmitter.actual_rf_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["comm.downlink_rate_bps"] == pytest.approx(0.0, abs=1e-9)
        assert unloaded["eps.branch.heater_power_w"] > 0.0
        assert unloaded["thermal.battery.heater_heat_w"] > 0.0

        command("eps.branch.limit.set", "whole_spacecraft",
                {"branch": "adcs", "limit_w": 50.0}, "r13-adcs-restore")
        command("eps.load.set", "subsystem.eps",
                {"load_id": "payload", "enabled": True}, "r13-payload-restore")
        command("comm_data.downlink.set", "subsystem.comm_data",
                {"enabled": True, "rate_bps": 1_000_000.0}, "r13-comm-restore")
        command("thermal.heater.control.set", "whole_spacecraft",
                {"mode": "off"}, "r13-heater-off")
        restored = runtime.advance_to(3.0)[-1]

        assert restored["eps.branch.adcs_power_w"] > 0.0
        assert restored["eps.branch.payload_power_w"] > 0.0
        assert restored["payload.active"] == 1
        assert restored["payload.generated_bps"] == pytest.approx(350000)
        assert restored["eps.branch.comm_power_w"] > 0.0
        assert restored["comm.transmitter.actual_rf_power_w"] > 0.0
        assert restored["comm.downlink_rate_bps"] > 0.0
        assert restored["eps.branch.heater_power_w"] == pytest.approx(0.0, abs=1e-9)
        assert restored["thermal.battery.heater_heat_w"] == pytest.approx(0.0, abs=1e-9)

        # The A/B/A comparison is made against native measurements in one
        # Basilisk session; command acknowledgements are not accepted as effects.
        for field in ("eps.branch.adcs_power_w", "eps.branch.payload_power_w",
                      "eps.branch.comm_power_w"):
            assert restored[field] == pytest.approx(baseline[field], rel=0.25), field
        assert restored["payload.generated_bps"] == baseline["payload.generated_bps"]
        assert restored["comm.downlink_rate_bps"] > 0.0
        assert unloaded["eps.branch.heater_power_w"] > unloaded["eps.branch.adcs_power_w"]
    finally:
        runtime.finalize()
