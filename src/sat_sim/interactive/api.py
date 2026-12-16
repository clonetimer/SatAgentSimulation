"""Opt-in REST and WebSocket surface for interactive simulation sessions."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import Any, Literal
import sys

from pydantic import BaseModel, ConfigDict, Field

from sat_sim.nominal_schedule import schedule_rows
from sat_sim.security import AuditLogger, AuthManager, AuthPrincipal

from .manager import InteractiveSessionManager
from .sealed_session import SealedSession
from .command_catalog import CommandCatalog
from .models import ActorRole, InteractiveSessionSpec, StreamGap, Telecommand
from .runtime_factory import WHOLE_UNIFIED_CAPABILITY_ID, _simulation_number, _values, build_persistent_runtime
from .continuous_initial_config import ContinuousInitialConfiguration, initial_configuration_catalog

MAX_WEBSOCKET_MESSAGE_BYTES = 65_536
MAX_WEBSOCKET_MESSAGES_PER_SECOND = 20


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContinuousCreateBody(_Strict):
    """Restricted operator-friendly continuous simulation form, not arbitrary code."""
    session_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    quantum_s: Literal[0.1, 0.2, 0.5, 1.0] = 0.5
    rate: Literal[0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0] = 1.0
    paced: bool = True
    initial_horizon_s: float = Field(default=60.0, ge=1.0, le=86400.0)
    initial_configuration: ContinuousInitialConfiguration = Field(default_factory=ContinuousInitialConfiguration)


class OfflineNativePreviewBody(_Strict):
    form_data: dict[str, Any]


class EnduranceStartBody(_Strict):
    sample_interval_s: Literal[1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 300.0] = 5.0


class SessionControlBody(_Strict):
    action: Literal["start", "pause", "resume", "step", "rate", "stop", "abort", "heartbeat"]
    quanta: int = Field(default=1, ge=1, le=10_000)
    rate: float | None = None


def _principal_role(principal: AuthPrincipal, requested: ActorRole) -> ActorRole:
    if not principal.has_any_role({requested.value}):
        raise PermissionError("COMMAND_ROLE_DENIED")
    if "admin" in principal.roles:
        return ActorRole.ADMIN
    if requested is ActorRole.FAULT_OPERATOR and "fault_operator" in principal.roles:
        return ActorRole.FAULT_OPERATOR
    return ActorRole.OPERATOR


def _audit(audit: AuditLogger, event: str, principal: AuthPrincipal, **details: Any) -> None:
    audit.log({
        "event": event,
        "principal_id": principal.principal_id,
        **details,
    })


def _propulsion_plan(spec: InteractiveSessionSpec) -> dict[str, Any] | None:
    """Initial requested windows, independent of command receipts and actual thrust."""
    if spec.capability_id != WHOLE_UNIFIED_CAPABILITY_ID:
        return None
    values = _values(spec.task_spec)
    if not values.get("propulsion_enabled", values.get("enable_propulsion", False)):
        return None
    count = values.get("propulsion_thruster_count", 2)
    try:
        duration = min(
            max(_simulation_number(spec.task_spec, "duration_s", spec.max_sim_time_s), spec.quantum_s),
            spec.max_sim_time_s,
        )
        default_step = 0.1 if spec.quantum_s == 0.5 else min(spec.quantum_s, 0.2)
        step = _simulation_number(spec.task_spec, "step_s", default_step)
        if not math.isfinite(duration) or not math.isfinite(step) or step <= 0.0:
            return None
        rows = schedule_rows(values, "pulse_schedule", duration, step)
        if not rows:
            start = float(values.get("propulsion_burn_start_s", 30.0))
            width = float(values.get("propulsion_burn_on_time_s", 0.5))
            if not all(math.isfinite(number) for number in (start, width, start + width)):
                return None
            if start >= 0 and width > 0 and (spec.continuous or start < duration):
                rows = ((start, *(width,) * count),)
    except (TypeError, ValueError, OverflowError):
        # A recovered legacy session may have incomplete or unrecognized parameters.
        return None
    windows = [
        {"thruster_index": index, "start_s": start, "end_s": start + width}
        for start, *widths in rows
        for index, width in enumerate(widths) if width > 0
    ]
    return {"source": "initial_configuration", "thruster_count": count, "windows": windows}


def create_interactive_router(
    manager: InteractiveSessionManager,
    auth_manager: AuthManager,
    audit_logger: AuditLogger,
):
    try:
        from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
        globals()["Request"] = Request
        globals()["WebSocket"] = WebSocket
    except ImportError as exc:  # pragma: no cover - optional API dependency
        raise RuntimeError("FastAPI is required for the interactive API") from exc

    router = APIRouter(prefix="/interactive", tags=["interactive"])
    command_catalog = CommandCatalog.default()
    from .continuous_endurance import EnduranceRegistry, EVIDENCE_FILE, SUMMARY_FILE
    endurance_registry = EnduranceRegistry()
    command_rate_windows: dict[tuple[str, str], deque[float]] = {}
    command_rate_lock = threading.Lock()

    def admit_command(principal: AuthPrincipal, session_id: str) -> bool:
        now = time.monotonic()
        key = (principal.principal_id, session_id)
        with command_rate_lock:
            window = command_rate_windows.setdefault(key, deque())
            while window and now - window[0] >= 1.0:
                window.popleft()
            if len(window) >= MAX_WEBSOCKET_MESSAGES_PER_SECOND:
                return False
            window.append(now)
            return True

    def get_session(session_id: str, *, allow_archive: bool = False):
        try:
            return manager.get(session_id)
        except KeyError as exc:
            archive = manager.archive(session_id)
            if archive is not None:
                if allow_archive:
                    return archive
                raise HTTPException(409, detail={"reason_code": "ARCHIVE_READ_ONLY"}) from exc
            raise HTTPException(404, detail={"reason_code": "INTERACTIVE_SESSION_NOT_FOUND"}) from exc

    def orbit_visualization_metadata(session) -> dict[str, str | None]:
        from sat_sim.bsk_engine.orbital_environment import DEFAULT_EPOCH
        from .runtime_factory import ADCS_UNIFIED_CAPABILITY_ID, WHOLE_UNIFIED_CAPABILITY_ID

        task_spec = session.spec.task_spec if isinstance(session.spec.task_spec, dict) else {}
        simulation = task_spec.get("simulation") if isinstance(task_spec.get("simulation"), dict) else {}
        parameters = task_spec.get("parameters") if isinstance(task_spec.get("parameters"), dict) else {}
        values = parameters.get("values") if isinstance(parameters.get("values"), dict) else {}
        orbit_environment = task_spec.get("orbit_environment") if isinstance(task_spec.get("orbit_environment"), dict) else {}
        epoch = (
            values.get("epoch_utc")
            or simulation.get("epoch_utc")
            or orbit_environment.get("epoch_utc")
            or DEFAULT_EPOCH
        )
        time_system = str(simulation.get("time_system") or "UTC")
        supports_native_orbit = session.spec.capability_id in {
            WHOLE_UNIFIED_CAPABILITY_ID, ADCS_UNIFIED_CAPABILITY_ID,
        }
        return {
            "orbit_epoch_utc": str(epoch),
            "orbit_time_system": time_system,
            "orbit_frame": "N_INERTIAL" if supports_native_orbit and time_system == "UTC" else None,
        }

    def session_metadata(session):
        raw = session.spec.task_spec.get("parameters") or {}
        values = raw.get("values", raw)
        # A resumed monitor must use the original installation, not the latest draft.
        installation = {k: values[k] for k in (
            "num_wheels", "rw_configuration", "active_attitude_actuator", "adcs_actuator_installation",
            "installed_imus", "installed_star_trackers", "magnetic_unloading_installed", "panel_count",
            "propulsion_enabled", "propulsion_thruster_count", "thruster_count", "loads_w",
            "adcs_power_w", "heater_power_w", "comm_power_w", "payload_power_w", "power_sink_branch",
        ) if k in values}
        return {
            "event_installation": installation,
            **session.snapshot().model_dump(mode="json"),
            **orbit_visualization_metadata(session),
            "propulsion_plan": _propulsion_plan(session.spec),
            "continuous": session.spec.continuous,
            "telemetry_streams": session.allowed_telemetry_streams,
            "telemetry_catalog": session.telemetry_catalog,
            "payload_telecommands_supported": session.spec.capability_id == "whole_spacecraft.unified_native.v1",
            "runtime_mode": ("ARCHIVE" if isinstance(session, SealedSession) else
                             "SUPERVISED_NATIVE_CHILD" if
                             session.runtime.__class__.__name__ == "SupervisedContinuousNativeRuntime"
                             else "IN_PROCESS_NATIVE"),
        }

    @router.get("/capabilities")
    def interactive_capabilities():
        from .runtime_factory import runtime_capability_catalog
        return {**runtime_capability_catalog(), "enabled": manager.enabled, "configuration_preview_supported": True}

    @router.post("/sessions", status_code=201)
    def create_session(spec: InteractiveSessionSpec, request: Request):
        principal = request.state.principal
        try:
            runtime, end_time_s = build_persistent_runtime(spec)
            session = manager.create(spec, runtime, end_time_s=end_time_s)
            session.prepare()
        except ValueError as exc:
            raise HTTPException(422, detail={"reason_code": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(409, detail={"reason_code": str(exc)}) from exc
        _audit(audit_logger, "interactive_session_created", principal, session_id=spec.session_id)
        return session.snapshot()

    @router.get("/sessions")
    def list_sessions():
        return {"sessions": [session_metadata(session) for session in manager.readable_sessions()]}

    @router.get("/continuous/overview")
    def continuous_overview():
        """Only capability and bounded status metadata; no SQLite secrets."""
        sessions = tuple(
            session for session in manager.snapshots()
            if manager.get(session.session_id).spec.continuous
        )
        blocked = tuple({
            "session_id": row.session_id,
            "state": row.state.value,
            "valid": row.valid,
            "reason_code": row.reason_code,
        } for row in manager.interrupted_workspaces)
        return {
            "schema_version": "sat-continuous-console.v1",
            "enabled": manager.enabled,
            "capability_id": "whole_spacecraft.unified_native.v1",
            "mode": ("SUPERVISED_NATIVE_CHILD" if os.getenv("SAT_SIM_SUPERVISED_NATIVE_RUNTIME") == "1"
                     else "IN_PROCESS_NATIVE"),
            "platform": sys.platform,
            "linux_parent_death_guard_possible": sys.platform == "linux",
            "supported_operations": ["start", "pause", "resume", "step", "rate", "stop", "heartbeat"],
            "native_resume_supported": False,
            "automatic_tc_replay_allowed": False,
            "sessions": sessions,
            "interrupted_workspaces": blocked,
        }

    @router.get("/continuous/configuration/catalog")
    def continuous_configuration_catalog():
        return initial_configuration_catalog()

    @router.post("/continuous/configuration/preview-from-finite")
    def preview_offline_native_configuration(body: OfflineNativePreviewBody):
        """Compare edited finite native configuration without creating a session."""
        from .offline_config_bridge import preview_finite_config_for_live
        try:
            return preview_finite_config_for_live(body.form_data)
        except ValueError as exc:
            raise HTTPException(422, detail={"reason_code": str(exc)}) from exc

    @router.post("/continuous/sessions", status_code=201)
    def create_continuous_session(body: ContinuousCreateBody, request: Request):
        """Begin a new Basilisk graph, never revive an old crashed session."""
        principal = request.state.principal
        if not principal.has_any_role({"operator", "fault_operator", "admin"}):
            raise HTTPException(403, detail={"reason_code": "CONTINUOUS_CREATE_ROLE_DENIED"})
        from .runtime_factory import WHOLE_UNIFIED_CAPABILITY_ID
        # Advertise only native outputs supported by the selected RW topology.
        # A three-wheel session must not claim a fabricated fourth actuator.
        native_values = body.initial_configuration.native_values()
        telemetry_fields = [
            "orbit.radius_m",
            "adcs.pointing_error_deg", "eps.battery_soc",
            "adcs.rw.speed_rad_s_0", "adcs.rw.speed_rad_s_1",
            "adcs.rw.speed_rad_s_2", "adcs.rw.effective_max_torque_nm_0",
        ]
        if native_values.get("rw_configuration") == "pyramid_4":
            telemetry_fields.extend([
                "adcs.rw.speed_rad_s_3",
                "adcs.rw.effective_max_torque_nm_3",
            ])
        eps_telemetry_fields = [
            # Stable native whole-spacecraft EPS fields already consumed by
            # the live/archive power scene; keep this quality domain minimal.
            "eps.battery_soc",
            "eps.solar_array_power_w",
            "eps.net_power_w",
            "eps.battery_energy_j",
            "eps.battery_capacity_j",
            "eps.branch.total_power_w",
            "eps.branch.bus_power_w",
            "eps.branch.adcs_power_w",
            "eps.branch.payload_power_w",
            "eps.branch.comm_power_w",
            "eps.branch.heater_power_w",
        ]
        comm_telemetry_fields = [
            # Native communications and onboard-data measurements.
            "comm.active",
            "comm.tx_enabled",
            "comm.downlink_bps",
            "comm.cumulative_delivered_bits",
            "data.storage_bits",
            "data.cumulative_admitted_bits",
        ]
        thermal_telemetry_fields = [
            # Native thermal node response and heat-transfer measurements.
            "thermal.payload_temp_k",
            "thermal.node_heat_input_battery_w",
            "thermal.node_heat_input_adcs_w",
            "thermal.node_heat_input_payload_w",
            "thermal.node_heat_input_comm_w",
            "thermal.node_heat_input_structure_w",
            "thermal.node_heat_input_solar_panel_w",
        ]
        adcs_telemetry_fields = [
            # Reaction-wheel state, measured speed and control authority.
            *[f"adcs.rw.speed_rad_s_{i}" for i in range(3)],
            *[f"adcs.rw.measured_speed_rad_s_{i}" for i in range(3)],
            *[f"adcs.rw.command_torque_nm_{i}" for i in range(3)],
            *[f"adcs.control.applied_torque_nm_{i}" for i in range(3)],
            *[f"adcs.rw.effective_max_torque_nm_{i}" for i in range(3)],
            # Native IMU measurements (not configured bias/noise parameters).
            *[f"adcs.sensor.gyro_measured_rad_s_{axis}" for axis in "xyz"],
            *[f"adcs.sensor.accel_measured_m_s2_{axis}" for axis in "xyz"],
            # Native star-tracker, magnetometer and coarse-sun-sensor outputs.
            *[f"adcs.star_tracker.q{i}" for i in range(4)],
            "adcs.star_tracker.valid",
            *[f"adcs.magnetometer.tesla_{axis}" for axis in "xyz"],
            "adcs.sun_sensor.cosine_output",
            *[f"adcs.sun_sensor.direction_b_{axis}" for axis in "xyz"],
            "adcs.sun_sensor.valid",
        ]
        if native_values.get("rw_configuration") == "pyramid_4":
            adcs_telemetry_fields.extend([
                "adcs.rw.speed_rad_s_3",
                "adcs.rw.measured_speed_rad_s_3",
                "adcs.rw.command_torque_nm_3",
                "adcs.control.applied_torque_nm_3",
                "adcs.rw.effective_max_torque_nm_3",
            ])
        spec = InteractiveSessionSpec(
            session_id=body.session_id,
            capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
            continuous=True,
            quantum_s=body.quantum_s,
            rate=body.rate,
            paced=body.paced,
            task_spec={
                "simulation": {
                    "duration_s": body.initial_horizon_s,
                    "sample_s": body.quantum_s,
                    # Recorders execute on dynamics ticks. A 0.5 s period must
                    # use 0.1 s ticks; 0.2 s ticks silently record every 0.6 s.
                    "solver": {"step_s": 0.1 if body.quantum_s == 0.5 else min(body.quantum_s, 0.2)},
                },
                "parameters": {"values": native_values},
                "outputs": {"telemetry_streams": [
                    {
                        "stream_id": "whole.continuous",
                        "sample_s": body.quantum_s,
                        "fields": telemetry_fields,
                    },
                    {
                        # ADCS has an independent quality contract and only
                        # declares fields emitted by the native whole-spacecraft runtime.
                        "stream_id": "whole.adcs",
                        "sample_s": body.quantum_s,
                        "fields": adcs_telemetry_fields,
                    },
                    {
                        # EPS owns an independent quality domain; do not mix
                        # it into whole.continuous, whose other subsystem fields
                        # can be absent in valid operating configurations.
                        "stream_id": "whole.eps",
                        "sample_s": body.quantum_s,
                        "fields": eps_telemetry_fields,
                    },
                    {
                        # Communications/data is isolated from EPS and ADCS
                        # so unrelated missing channels cannot poison quality.
                        "stream_id": "whole.comm",
                        "sample_s": body.quantum_s,
                        "fields": comm_telemetry_fields,
                    },
                    {
                        # Thermal response is its own physical quality domain.
                        "stream_id": "whole.thermal",
                        "sample_s": body.quantum_s,
                        "fields": thermal_telemetry_fields,
                    },
                    {
                        # Spatial state quality domain for the real 3D scene.
                        # Position and rigid-body attitude are emitted atomically
                        # from the same Basilisk spacecraft state recorder.
                        # Unrelated subsystem/sensor outputs cannot invalidate it.
                        "stream_id": "whole.orbit",
                        "sample_s": body.quantum_s,
                        "fields": [
                            "orbit.position_m_x",
                            "orbit.position_m_y",
                            "orbit.position_m_z",
                            "attitude.truth.mrp_BN_x",
                            "attitude.truth.mrp_BN_y",
                            "attitude.truth.mrp_BN_z",
                            "attitude.truth.quaternion_BN_q0",
                            "attitude.truth.quaternion_BN_q1",
                            "attitude.truth.quaternion_BN_q2",
                            "attitude.truth.quaternion_BN_q3",
                            "attitude.truth.valid",
                        ],
                    },
                ]},
            },
        )
        try:
            runtime, end_time = build_persistent_runtime(spec)
            session = manager.create(spec, runtime, end_time_s=end_time)
            session.prepare()
        except ValueError as exc:
            raise HTTPException(422, detail={"reason_code": str(exc)}) from exc
        except RuntimeError as exc:
            raise HTTPException(409, detail={"reason_code": str(exc)}) from exc
        _audit(audit_logger, "continuous_simulation_created", principal, session_id=spec.session_id)
        return session.snapshot()

    @router.get("/continuous/sessions/{session_id}/configuration")
    def continuous_saved_initial_configuration(session_id: str):
        session = get_session(session_id, allow_archive=True)
        if not session.spec.continuous:
            raise HTTPException(404, detail={"reason_code": "NOT_A_CONTINUOUS_SESSION"})
        return {
            "schema_version": "sat-continuous-initial-config-readonly.v1",
            "session_id": session_id,
            "capability_id": session.spec.capability_id,
            "native_initial_values": dict(session.spec.task_spec.get("parameters", {}).get("values", {})),
            "editable_after_prepare": False,
            "full_native_resume_supported": False,
        }

    @router.get("/continuous/sessions/{session_id}/status")
    def continuous_session_status(session_id: str):
        session = get_session(session_id)
        if not session.spec.continuous:
            raise HTTPException(404, detail={"reason_code": "NOT_A_CONTINUOUS_SESSION"})
        runtime = session.runtime
        return {
            "schema_version": "sat-continuous-status.v1",
            "session": session.snapshot(),
            **orbit_visualization_metadata(session),
            "telemetry_streams": session.allowed_telemetry_streams,
            "telemetry_catalog": session.telemetry_catalog,
            "runtime_mode": ("SUPERVISED_NATIVE_CHILD" if
                             runtime.__class__.__name__ == "SupervisedContinuousNativeRuntime"
                             else "IN_PROCESS_NATIVE"),
            "native_child_pid": getattr(runtime, "child_pid", None),
            "native_cpu_scheduling": getattr(runtime, "cpu_scheduling", None),
            "parent_death_fence": getattr(runtime, "parent_death_fence", None),
            "last_reap": getattr(runtime, "last_reap", None),
            "writer_epoch": session._command_mailbox.writer_epoch,
            "native_resume_supported": False,
            "automatic_tc_replay_allowed": False,
            "activate_native_queue_allowed": False,
        }

    @router.get("/continuous/sessions/{session_id}/observability")
    def continuous_session_observability(session_id: str):
        """Real host/ledger observations; no native side effects or TC replay."""
        session = get_session(session_id)
        if not session.spec.continuous:
            raise HTTPException(404, detail={"reason_code": "NOT_A_CONTINUOUS_SESSION"})
        from .continuous_observability import observe_continuous_session
        return observe_continuous_session(session)

    @router.post("/continuous/sessions/{session_id}/endurance/start", status_code=201)
    def start_endurance(session_id: str, body: EnduranceStartBody, request: Request):
        principal = request.state.principal
        if not principal.has_any_role({"operator", "fault_operator", "admin"}):
            raise HTTPException(403, detail={"reason_code": "ENDURANCE_START_ROLE_DENIED"})
        session = get_session(session_id)
        try:
            status = endurance_registry.start(session, body.sample_interval_s)
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(409, detail={"reason_code": str(exc)}) from exc
        _audit(audit_logger, "endurance_evidence_started", principal, session_id=session_id)
        return status

    @router.post("/continuous/sessions/{session_id}/endurance/stop")
    def stop_endurance(session_id: str, request: Request):
        principal = request.state.principal
        if not principal.has_any_role({"operator", "fault_operator", "admin"}):
            raise HTTPException(403, detail={"reason_code": "ENDURANCE_STOP_ROLE_DENIED"})
        get_session(session_id)
        recorder = endurance_registry.get(session_id)
        if recorder is None:
            raise HTTPException(404, detail={"reason_code": "ENDURANCE_NOT_STARTED"})
        try:
            status = recorder.stop()
        except RuntimeError as exc:
            raise HTTPException(409, detail={"reason_code": str(exc)}) from exc
        _audit(audit_logger, "endurance_evidence_stopped", principal, session_id=session_id)
        return status

    @router.get("/continuous/sessions/{session_id}/endurance/status")
    def endurance_status(session_id: str):
        get_session(session_id)
        recorder = endurance_registry.get(session_id)
        if recorder is None:
            return {"schema_version": "sat-endurance-status.v1", "session_id": session_id,
                    "recording_status": "NOT_STARTED", "sample_count": 0,
                    "native_resume_supported": False,
                    "automatic_tc_replay_allowed": False}
        return recorder.status()

    @router.get("/continuous/sessions/{session_id}/endurance/audit")
    def endurance_external_audit(session_id: str):
        """Read-only forensic verification (also executable off-server via CLI).

        Bound to the registered workspace, never a user-supplied path. This
        can run after recorder finalization without reactivating native state.
        """
        session = get_session(session_id)
        if not session.spec.continuous or session._workspace is None:
            raise HTTPException(404, detail={"reason_code": "ENDURANCE_WORKSPACE_NOT_FOUND"})
        from .continuous_endurance_audit import audit_endurance_workspace
        recorder = endurance_registry.get(session_id)
        stale_s = max(30., recorder.interval_s * 3.) if recorder else 30.
        return audit_endurance_workspace(
            session._workspace.path, max_stale_s=stale_s,
        )

    @router.get("/continuous/sessions/{session_id}/endurance/evidence")
    def endurance_evidence_download(session_id: str):
        from fastapi.responses import FileResponse
        get_session(session_id)
        recorder = endurance_registry.get(session_id)
        if recorder is None or not recorder.path.is_file():
            raise HTTPException(404, detail={"reason_code": "ENDURANCE_EVIDENCE_NOT_FOUND"})
        return FileResponse(
            recorder.path, media_type="application/x-ndjson",
            filename=session_id + "-" + EVIDENCE_FILE,
        )

    @router.get("/continuous/sessions/{session_id}/endurance/summary")
    def endurance_summary_download(session_id: str):
        from fastapi.responses import FileResponse
        get_session(session_id)
        recorder = endurance_registry.get(session_id)
        if recorder is None or not recorder.summary_path.is_file():
            raise HTTPException(404, detail={"reason_code": "ENDURANCE_SUMMARY_NOT_FINAL"})
        return FileResponse(recorder.summary_path, media_type="application/json",
                            filename=session_id + "-" + SUMMARY_FILE)

    @router.get("/commands/catalog")
    def read_command_catalog():
        return {"schema_version": "interactive-command-catalog.v1", "commands": command_catalog.public_contracts()}

    @router.get("/sessions/{session_id}")
    def read_session(session_id: str):
        return session_metadata(get_session(session_id, allow_archive=True))

    @router.post("/sessions/{session_id}/control")
    def control_session(session_id: str, body: SessionControlBody, request: Request):
        session = get_session(session_id)
        principal = request.state.principal
        if body.action == "abort" and not principal.has_any_role({"admin"}):
            raise HTTPException(403, detail={"reason_code": "SESSION_ABORT_ROLE_DENIED"})
        try:
            if body.action == "start":
                session.start()
            elif body.action == "pause":
                session.pause()
            elif body.action == "resume":
                session.resume()
            elif body.action == "step":
                session.step(body.quanta)
            elif body.action == "rate":
                if body.rate is None:
                    raise ValueError("rate is required for rate action")
                session.set_rate(body.rate)
            elif body.action == "stop":
                session.stop()
            elif body.action == "abort":
                session.abort()
            else:
                session.heartbeat()
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, detail={"reason_code": str(exc)}) from exc
        _audit(
            audit_logger, "interactive_session_control", principal,
            session_id=session_id, action=body.action,
        )
        return session.snapshot()

    @router.get("/sessions/{session_id}/runtime-result")
    def runtime_result(session_id: str):
        session = get_session(session_id, allow_archive=True)
        workspace = session._workspace
        if workspace is None:
            raise HTTPException(404, detail={"reason_code":"RUNTIME_RESULT_NOT_AVAILABLE"})
        bundle = workspace.path/'run_bundle'
        path = bundle/'interactive'/'runtime_result.json'
        if not path.is_file() or not (bundle/'SEALED.json').is_file():
            raise HTTPException(404, detail={"reason_code":"RUNTIME_RESULT_NOT_AVAILABLE"})
        try:
            seal = json.loads((bundle/'SEALED.json').read_text(encoding='utf-8'))
            manifest_bytes = (bundle/'bundle_manifest.json').read_bytes()
            if hashlib.sha256(manifest_bytes).hexdigest()!=seal['bundle_manifest_sha256']:
                raise ValueError('MANIFEST_HASH_MISMATCH')
            expected = json.loads(manifest_bytes)['files']['interactive/runtime_result.json']
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=expected['sha256'] or len(raw)!=expected['size_bytes']:
                raise ValueError('RUNTIME_RESULT_HASH_MISMATCH')
            return json.loads(raw)
        except (OSError,ValueError,KeyError,TypeError) as exc:
            raise HTTPException(409,detail={"reason_code":"RUNTIME_RESULT_INTEGRITY_FAILED","message":str(exc)}) from exc

    @router.get("/sessions/{session_id}/checkpoint/coverage")
    def checkpoint_coverage(session_id: str, request: Request):
        """Read native module audit at a paused boundary; never promise restore."""
        principal = request.state.principal
        if not principal.has_any_role({"operator", "fault_operator", "admin"}):
            raise HTTPException(403, detail={"reason_code": "NATIVE_CHECKPOINT_AUDIT_ROLE_DENIED"})
        session = get_session(session_id)
        try:
            report = session.checkpoint_coverage()
        except (RuntimeError, ValueError, TimeoutError) as exc:
            raise HTTPException(409, detail={"reason_code": str(exc)}) from exc
        _audit(
            audit_logger, "interactive_native_checkpoint_coverage_read", principal,
            session_id=session_id,
            sim_time_s=report["sim_time_s"],
            resume_supported=False,
        )
        return report

    @router.get("/continuous/sessions/{session_id}/recovery/readiness")
    def native_recovery_readiness(session_id: str, request: Request):
        """Real, paused Basilisk coverage only; no checkpoint import/restart.

        Reuses the original single-owner worker's safe checkpoint audit
        operation.  Its output is a fail-closed owner matrix, NOT a file
        pretending to be a restorable physical snapshot.
        """
        principal = request.state.principal
        if not principal.has_any_role({"operator", "fault_operator", "admin"}):
            raise HTTPException(403, detail={"reason_code": "NATIVE_RECOVERY_PREFLIGHT_ROLE_DENIED"})
        session = get_session(session_id)
        if not session.spec.continuous:
            raise HTTPException(404, detail={"reason_code": "NOT_A_CONTINUOUS_SESSION"})
        try:
            from .native_recovery_readiness import build_recovery_readiness
            coverage = session.checkpoint_coverage()
            result = build_recovery_readiness(
                coverage, capability_id=session.spec.capability_id,
            )
        except (RuntimeError, ValueError, TimeoutError) as exc:
            raise HTTPException(409, detail={"reason_code": str(exc)}) from exc
        _audit(audit_logger, "interactive_recovery_readiness_audit", principal,
               session_id=session_id, sim_time_s=result["sim_time_s"],
               automatic_resume_allowed=False)
        return result

    @router.post("/sessions/{session_id}/commands", status_code=202)
    def submit_command(session_id: str, command: Telecommand, request: Request):
        session = get_session(session_id)
        if session.snapshot().archive_status in {"SEALING", "SEALED"}:
            raise HTTPException(409, detail={"reason_code": "ARCHIVE_READ_ONLY"})
        principal = request.state.principal
        if not admit_command(principal, session_id):
            _audit(
                audit_logger, "interactive_command_denied", principal,
                session_id=session_id, command_id=command.command_id,
                reason_code="COMMAND_RATE_EXCEEDED",
            )
            raise HTTPException(429, detail={"reason_code": "COMMAND_RATE_EXCEEDED"})
        if command.session_id != session_id:
            raise HTTPException(422, detail={"reason_code": "SESSION_MISMATCH"})
        if command.target.startswith("component.") and not session.spec.capability_id.startswith(command.target + "."):
            raise HTTPException(422, detail={"reason_code": "COMPONENT_SESSION_MISMATCH"})
        try:
            actor_role = _principal_role(principal, command.actor_role)
        except PermissionError as exc:
            _audit(
                audit_logger, "interactive_command_denied", principal,
                session_id=session_id, command_id=command.command_id, reason_code=str(exc),
            )
            raise HTTPException(403, detail={"reason_code": str(exc)}) from exc
        trusted_command = command.model_copy(update={
            "actor_id": principal.principal_id,
            "actor_role": actor_role,
        })
        ack = session.submit_command(trusted_command)
        _audit(
            audit_logger, "interactive_command_received", principal,
            session_id=session_id, command_id=command.command_id, ack_state=ack.state,
            reason_code=ack.reason_code,
        )
        return ack

    @router.get("/sessions/{session_id}/commands")
    def read_commands(session_id: str, command_id: str | None = None):
        return {"acks": get_session(session_id, allow_archive=True).command_acks(command_id)}

    @router.get("/sessions/{session_id}/events")
    def read_session_events(session_id: str, after_sequence: int = -1):
        return {"events": get_session(session_id, allow_archive=True).session_events(after_sequence)}

    @router.get("/sessions/{session_id}/configuration-preview")
    def read_archived_configuration_preview(session_id: str):
        session = get_session(session_id, allow_archive=True)
        if session.snapshot().archive_status != "SEALED":
            raise HTTPException(409, detail={"reason_code": "ARCHIVE_NOT_SEALED"})
        from sat_sim.bsk_engine.event_manager import parse_bsk_events
        from sat_sim.form_schema import EFFECT_LABELS_ZH, capability_form_schema
        from .workspace import SessionWorkspace
        catalog = capability_form_schema(session.spec.capability_id)["event_catalog"]
        templates = {row["effect"]: row for key in ("faults", "degradations", "constraints")
                     for row in catalog[key]}

        def sampled_reading(field, value, owner):
            name = field["name"]
            if name == "wheel_index" and type(value) is int:
                return f"{value + 1} 号反作用轮"
            if name == "axis_index" and type(value) is int and 0 <= value < 3:
                return f"目标磁棒 {value + 1} 号" if owner == "mtb" else f"目标轴 {'XYZ'[value]} 轴"
            if name == "branch":
                value = {"bus": "平台", "adcs": "姿控", "payload": "载荷",
                         "comm": "数传", "heater": "加热器"}.get(value, value)
            if name == "position":
                value = {"on": "接通", "off": "断开"}.get(value, value)
            unit = field.get("unit") or ""
            unit = {"ratio": "", "none": "", "1": "", "deg": "°", "deg/s": "°/s"}.get(unit, unit)
            unit = unit.replace("*", "·").replace("^2", "²").replace("m2", "m²")
            return f"{field['label']} {value}" + (f" {unit}" if unit else "")

        def event_summary(effect, start_s, end_s, parameters, *, kind, event_id, command_id=None):
            wheel = parameters.get("wheel_index")
            template = templates.get(effect)
            fields = {field["name"]: field for field in template["parameter_fields"]} if template else {}
            fault_parameters = {**parameters, **parameters.get("fault_parameters", {})}
            return {
                "effect": effect,
                "kind": kind,
                "label": template["label"] if template else EFFECT_LABELS_ZH.get(effect, (effect, ""))[0],
                "start_s": start_s,
                "end_s": end_s,
                "event_id": event_id,
                "command_id": command_id,
                "readings": [
                    text for key, text in (
                        ("wheel_index", f"{wheel + 1 if type(wheel) is int else wheel} 号反作用轮"),
                        ("brake_torque_nm", f"制动力矩 {parameters.get('brake_torque_nm')} N·m"),
                        ("bias_step_deg_s", f"三轴偏置 {parameters.get('bias_step_deg_s')} °/s"),
                        ("remaining_capacity_ratio", f"剩余容量比例 {parameters.get('remaining_capacity_ratio')}"),
                        ("magnitude", ("退化幅值" if kind == "degradation" else "故障幅值") + f" {parameters.get('magnitude')}"),
                    ) if key in parameters and key not in fields
                ] + [
                    sampled_reading(field, fault_parameters[field["name"]], template["owner"])
                    for field in fields.values()
                    if field["name"] in fault_parameters
                ],
            }

        groups = session.spec.task_spec.get("events", {})
        magnitudes = {row["id"]: row["magnitude"] for group in ("faults", "degradations")
                      for row in groups.get(group, ()) if isinstance(row, Mapping)
                      and "id" in row and row.get("magnitude") is not None}
        events = [
            event_summary(event.effect, event.start_s, event.end_s, {
                **event.parameters, **({"magnitude": magnitudes[event.event_id]} if event.event_id in magnitudes else {}),
            }, kind=event.category, event_id=event.event_id)
            for event in parse_bsk_events(session.spec.task_spec)
        ]
        if session._workspace is not None:
            execution_times = {}
            for row in SessionWorkspace.iter_hash_chain(session._workspace.commands_path):
                operation = row["operation"]
                if operation not in {"session.event.inject", "session.fault.inject", "wheel.fault.inject"} and not operation.endswith(".temporary.fault.inject"):
                    continue
                if row["ack"]["state"] == "EXECUTING":
                    execution_times[row["command_id"]] = row["ack"]["sim_time_s"]
                if row["ack"]["state"] != "ACKED":
                    continue
                parameters = row["command"]["parameters"]
                start = row["ack"]["sim_time_s"]
                unified = session.spec.capability_id in {
                    "whole_spacecraft.unified_native.v1", "subsystem.adcs_unified_native.v1"}
                if not unified:
                    start = execution_times.get(row["command_id"], start)
                effect = parameters["effect"]
                kind = parameters.get("kind", "fault")
                if operation == "session.event.inject":
                    defaults = templates.get(effect, {}).get("default_event", {})
                    parameters = {**defaults.get("parameters", {}), **parameters, **parameters.get("parameters", {})}
                    if "magnitude" in defaults:
                        parameters.setdefault("magnitude", defaults["magnitude"])
                item = event_summary(effect, start, round(start + parameters["duration_s"], 9),
                                     parameters, kind=kind, command_id=row["command_id"],
                                     event_id="interactive:" + row["command_id"])
                events.append({**item, "ack_state": row["ack"]["state"], "ack_time_s": row["ack"]["sim_time_s"]})
        events.sort(key=lambda item: item["start_s"])
        return {"session_id": session_id, "rows": session.spec.configuration_preview,
                "continuous": session.spec.continuous, "events": events,
                "faults": [{k: v for k, v in item.items() if k != "kind"} for item in events if item["kind"] == "fault"],
                "propulsion_plan": _propulsion_plan(session.spec)}

    @router.get("/sessions/{session_id}/telemetry-history/{stream}")
    def read_verified_telemetry_history(
        session_id: str, stream: str, start_s: float, end_s: float,
        fields: str, max_rows: int = 3000, maneuver: bool = False,
    ) -> dict[str, Any]:
        """Exact time-window only when no writer is advancing Basilisk."""
        from .telemetry_history import exact_telemetry_window
        from .models import SessionState

        session = get_session(session_id, allow_archive=True)
        if stream not in session.allowed_telemetry_streams:
            raise HTTPException(404, detail={"reason_code": "TELEMETRY_STREAM_NOT_ALLOWED"})
        if session.state not in {
            SessionState.PAUSED, SessionState.COMPLETED,
            SessionState.FAILED, SessionState.ABORTED, SessionState.READY,
        }:
            raise HTTPException(409, detail={
                "reason_code": "HISTORY_REQUIRES_PAUSED_OR_TERMINAL_SESSION",
                "message": "Pause the live session before verifying the durable journal.",
            })
        workspace = session._workspace
        if workspace is None:
            raise HTTPException(409, detail={"reason_code": "HISTORY_DURABLE_WORKSPACE_NOT_CONFIGURED"})
        names = tuple(key.strip() for key in fields.split(",") if key.strip())
        if maneuver:
            if session.snapshot().archive_status != "SEALED":
                raise HTTPException(409, detail={"reason_code": "HISTORY_REQUIRES_SEALED_SESSION"})
            recorded = next(
                (row["fields"] for row in session.telemetry_catalog if row["stream_id"] == stream), ()
            )
            if not set(names).issubset(recorded):
                raise HTTPException(422, detail={"reason_code": "HISTORY_INVALID_FIELDS"})
        if not names or (not maneuver and len(names) > 6):
            raise HTTPException(422, detail={"reason_code": "HISTORY_INVALID_FIELDS"})
        try:
            return exact_telemetry_window(
                workspace.path, session_id=session_id, stream=stream,
                start_s=start_s, end_s=end_s, fields=names,
                max_rows=max_rows, maneuver=maneuver,
                expected_tail=workspace.telemetry_tail if isinstance(session, SealedSession) else None,
            )
        except ValueError as exc:
            code = str(exc).split(":", 1)[0]
            if code == "HISTORY_TOO_MANY_SAMPLES_NARROW_WINDOW":
                raise HTTPException(413, detail={"reason_code": code}) from exc
            if code.startswith("TELEMETRY_") or code.startswith("HASH_CHAIN_"):
                raise HTTPException(409, detail={"reason_code": "HISTORY_JOURNAL_INTEGRITY_FAILURE"}) from exc
            raise HTTPException(422, detail={"reason_code": code}) from exc
        except (OSError, KeyError, TypeError, UnicodeError) as exc:
            raise HTTPException(409, detail={"reason_code": "HISTORY_JOURNAL_READ_FAILED"}) from exc

    @router.get("/sessions/{session_id}/component-telemetry")
    def read_component_telemetry(session_id: str):
        session = get_session(session_id)
        if not session.spec.capability_id.startswith("component."):
            raise HTTPException(422, detail={"reason_code": "COMPONENT_SESSION_REQUIRED"})
        frame = session.telemetry.latest_frame("runtime.trace")
        if frame is None:
            return {"frame": None}
        values = {key: value for key, value in frame.values.items()
                  if key not in {"time_s", "sample_index"} and (value is None or isinstance(value, (int, float)) and math.isfinite(value))}
        return {"frame": {"sequence": frame.sequence, "sim_time_s": frame.sim_time_s,
                          "quality": frame.quality, "values": values}}

    @router.get("/sessions/{session_id}/telemetry/{stream}")
    def read_telemetry(session_id: str, stream: str, after_sequence: int = -1):
        session = get_session(session_id)
        if stream not in session.allowed_telemetry_streams:
            raise HTTPException(404, detail={"reason_code": "TELEMETRY_STREAM_NOT_ALLOWED"})
        replay = session.telemetry.read_after(stream, after_sequence)
        gap = None
        if replay.gap and replay.oldest_sequence is not None:
            gap = StreamGap(
                session_id=session_id,
                stream=stream,
                after_sequence=after_sequence,
                next_sequence=replay.oldest_sequence,
                dropped_count=replay.oldest_sequence - after_sequence - 1,
                reason_code="BUFFER_EVICTED",
            )
        return {
            "frames": replay.frames,
            "gap": gap,
            "oldest_sequence": replay.oldest_sequence,
            "latest_sequence": replay.latest_sequence,
        }

    def authenticate_websocket(websocket: WebSocket) -> tuple[AuthPrincipal | None, str | None]:
        principal = auth_manager.authenticate_header(websocket.headers.get("authorization"))
        selected_protocol = None
        raw_protocols = websocket.headers.get("sec-websocket-protocol", "")
        protocols = [item.strip() for item in raw_protocols.split(",") if item.strip()]
        if "sat-sim-v1" in protocols:
            selected_protocol = "sat-sim-v1"
        if principal is None and auth_manager.enabled:
            encoded = next((item.removeprefix("sat-auth.") for item in protocols if item.startswith("sat-auth.")), None)
            if encoded and len(encoded) <= 8192:
                try:
                    padding = "=" * (-len(encoded) % 4)
                    token = base64.urlsafe_b64decode(encoded + padding).decode("utf-8")
                    principal = auth_manager.authenticate_header(f"Bearer {token}")
                except (ValueError, UnicodeDecodeError):
                    principal = None
        if principal is None or not principal.has_any_role({"viewer", "operator", "admin"}):
            return None, selected_protocol
        configured = os.getenv("SAT_SIM_INTERACTIVE_ALLOWED_ORIGINS", "").strip()
        origin = websocket.headers.get("origin")
        if configured and origin:
            allowed = {item.strip() for item in configured.split(",") if item.strip()}
            if origin not in allowed:
                return None, selected_protocol
        return principal, selected_protocol

    async def receive_payload(websocket: WebSocket, timeout_s: float | None = None) -> dict[str, Any] | None:
        try:
            text = await asyncio.wait_for(websocket.receive_text(), timeout_s) if timeout_s else await websocket.receive_text()
        except TimeoutError:
            return None
        if len(text.encode("utf-8")) > MAX_WEBSOCKET_MESSAGE_BYTES:
            await websocket.close(code=1009, reason="MESSAGE_TOO_LARGE")
            raise WebSocketDisconnect(code=1009)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            await websocket.close(code=1003, reason="INVALID_JSON")
            raise WebSocketDisconnect(code=1003) from None
        if not isinstance(payload, dict):
            await websocket.close(code=1003, reason="MESSAGE_MUST_BE_OBJECT")
            raise WebSocketDisconnect(code=1003)
        return payload

    @router.websocket("/sessions/{session_id}/telemetry")
    async def telemetry_websocket(websocket: WebSocket, session_id: str):
        principal, selected_protocol = authenticate_websocket(websocket)
        if principal is None:
            await websocket.close(code=4401, reason="AUTHENTICATION_OR_ORIGIN_DENIED")
            return
        try:
            session = manager.get(session_id)
        except KeyError:
            await websocket.close(code=4404, reason="INTERACTIVE_SESSION_NOT_FOUND")
            return
        await websocket.accept(subprotocol=selected_protocol)
        subscription = None
        message_times: deque[float] = deque()
        try:
            first = await receive_payload(websocket)
            if first is None or first.get("action") != "subscribe":
                await websocket.close(code=1008, reason="SUBSCRIBE_REQUIRED")
                return

            async def replace_subscription(payload: dict[str, Any]) -> None:
                nonlocal subscription
                streams = tuple(str(item) for item in payload.get("streams", ()))
                if not streams or any(stream not in session.allowed_telemetry_streams for stream in streams):
                    await websocket.close(code=1008, reason="TELEMETRY_STREAM_NOT_ALLOWED")
                    raise WebSocketDisconnect(code=1008)
                after_raw = payload.get("after_sequences") or {}
                if not isinstance(after_raw, dict):
                    await websocket.close(code=1008, reason="INVALID_AFTER_SEQUENCES")
                    raise WebSocketDisconnect(code=1008)
                if subscription is not None:
                    session.telemetry.unsubscribe(subscription.subscription_id)
                subscription = session.telemetry.subscribe(
                    streams,
                    capacity=min(max(int(payload.get("capacity", 256)), 1), 4096),
                    overflow_policy=str(payload.get("overflow_policy", "drop_oldest")),
                    after_sequences={str(key): int(value) for key, value in after_raw.items()},
                )
                await websocket.send_json({
                    "type": "subscription_ack",
                    "subscription_id": subscription.subscription_id,
                    "streams": sorted(subscription.streams),
                })

            await replace_subscription(first)
            _audit(audit_logger, "interactive_telemetry_subscribed", principal, session_id=session_id)
            event_sequence = int(first.get("after_event_sequence", -1))
            heartbeat_at = time.monotonic() + session.spec.heartbeat_interval_s
            while subscription is not None:
                for event in session.session_events(event_sequence):
                    await websocket.send_json({"type": "session_event", "payload": event.model_dump(mode="json")})
                    event_sequence = event.sequence
                for item in subscription.poll(max_items=100):
                    message_type = "gap" if isinstance(item, StreamGap) else "telemetry"
                    await websocket.send_json({"type": message_type, "payload": item.model_dump(mode="json")})
                if subscription.closed:
                    await websocket.close(code=1013, reason=subscription.close_reason or "SUBSCRIBER_CLOSED")
                    return
                now = time.monotonic()
                if now >= heartbeat_at:
                    await websocket.send_json({"type": "heartbeat", "payload": session.snapshot().model_dump(mode="json")})
                    heartbeat_at = now + session.spec.heartbeat_interval_s
                payload = await receive_payload(websocket, 0.05)
                if payload is None:
                    continue
                message_times.append(now)
                while message_times and now - message_times[0] >= 1.0:
                    message_times.popleft()
                if len(message_times) > MAX_WEBSOCKET_MESSAGES_PER_SECOND:
                    await websocket.close(code=1008, reason="MESSAGE_RATE_EXCEEDED")
                    return
                action = payload.get("action")
                if action == "heartbeat":
                    await websocket.send_json({"type": "heartbeat_ack", "payload": session.heartbeat().model_dump(mode="json")})
                elif action == "subscribe":
                    await replace_subscription(payload)
                elif action == "unsubscribe":
                    await websocket.send_json({"type": "unsubscribe_ack"})
                    return
                else:
                    await websocket.close(code=1008, reason="UNSUPPORTED_ACTION")
                    return
        except (WebSocketDisconnect, ValueError):
            return
        finally:
            if subscription is not None:
                session.telemetry.unsubscribe(subscription.subscription_id)

    return router


__all__ = ["create_interactive_router"]
