"""Short accelerated real-Basilisk soak for the continuous whole-spacecraft session.

This is a regression gate, NOT evidence of 24-hour wall-clock reliability.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import psutil
import pytest

from sat_sim.bsk_engine.unified_native import WHOLE_UNIFIED_CAPABILITY_ID
from sat_sim.interactive.manager import InteractiveSession
from sat_sim.interactive.models import (
    ActorRole, CommandState, InteractiveSessionSpec, SessionState, Telecommand,
)
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.interactive.workspace import SessionWorkspace
from sat_sim.interactive import telemetry_segments


def _current_rss_kib() -> int:
    return psutil.Process().memory_info().rss // 1024


def _peak_rss_kib() -> int:
    memory = psutil.Process().memory_info()
    if hasattr(memory, "peak_wset"):
        # Windows exposes the OS-recorded peak working set in bytes. Do not
        # replace the peak with a single current-RSS observation.
        return memory.peak_wset // 1024
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def test_accelerated_continuous_180_seconds_tc_tm_beyond_initial_horizon(tmp_path) -> None:
    pytest.importorskip("Basilisk")
    target_s = float(os.environ.get("SAT_SIM_CONTINUOUS_SOAK_TARGET_S", "180"))
    assert 180.0 <= target_s <= 7200.0
    spec = InteractiveSessionSpec(
        session_id="native-continuous-180s-soak",
        capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        continuous=True,
        quantum_s=0.5,
        paced=False,
        max_sim_time_s=1.0,  # Deliberately far shorter than target.
        max_wall_time_s=1.0,
        idle_timeout_s=0.5,
        telemetry_segment_max_bytes=int(
            os.environ.get("SAT_SIM_CONTINUOUS_SEGMENT_BYTES", "67108864")
        ),
        task_spec={
            "simulation": {
                "duration_s": 1.0,
                "sample_s": 0.5,
                "solver": {"step_s": 0.1},
            },
            "parameters": {"values": {}},
            "outputs": {"telemetry_streams": [
                {
                    "stream_id": "whole.soak",
                    "sample_s": 1.0,
                    "fields": ["orbit.radius_m", "adcs.pointing_error_deg", "eps.battery_soc"],
                },
            ]},
        },
    )
    runtime, end_time = build_persistent_runtime(spec)
    assert end_time is None
    workspace = SessionWorkspace(tmp_path, spec)
    session = InteractiveSession(spec, runtime, end_time_s=end_time, workspace=workspace)
    initial_rss = _peak_rss_kib()
    initial_current_rss = _current_rss_kib()
    try:
        session.prepare()
        command = Telecommand(
            command_id="set-target-at-t30",
            session_id=spec.session_id,
            session_revision=session.revision,
            operation="adcs.target.set",
            target="subsystem.adcs",
            parameters={"sigma_rn": [0.25, 0.0, 0.0]},
            actor_id="test-operator",
            actor_role=ActorRole.OPERATOR,
            execute_at_sim_time_s=30.0,
        )
        assert session.submit_command(command).state is CommandState.QUEUED
        session.start()
        started = time.monotonic()
        deadline = started + max(90.0, target_s / 20.0)
        while session.current_time_s < target_s:
            if session.state is SessionState.FAILED:
                raise AssertionError(f"native continuous session failed: {session.terminal_error}")
            if time.monotonic() > deadline:
                raise AssertionError(
                        f"continuous native simulation failed {target_s}s accelerated deadline; "
                        f"progress_s={session.current_time_s:.1f}, "
                        f"elapsed_s={time.monotonic()-started:.1f}, "
                        f"rss_kib={_current_rss_kib()}, state={session.state}"
                    )
            time.sleep(0.02)
        elapsed_s = time.monotonic() - started
        print(f"CONTINUOUS_SOAK_TIMING elapsed_s={elapsed_s:.3f} sim_time_s={session.current_time_s:.1f}")
        session.pause()
        assert session.state is SessionState.PAUSED
        assert session.current_time_s >= target_s
        frames = session.telemetry.read_after("whole.soak").frames
        assert len(frames) >= int(target_s) - 5, len(frames)
        assert all(frame.quality == "GOOD" for frame in frames)
        assert all(left.sim_time_s < right.sim_time_s for left, right in zip(frames, frames[1:]))
        assert all(set(frame.values) == {"orbit.radius_m", "adcs.pointing_error_deg", "eps.battery_soc"} for frame in frames)
        assert session.command_acks(command.command_id)[-1].state is CommandState.ACKED
        assert frames[-1].sim_time_s >= target_s
        before_archive_rss = _current_rss_kib()
        before_archive_peak = _peak_rss_kib()
        summary = session.stop()
        assert summary["summary"]["execution_segment_count"] >= int(2 * target_s)
        assert len(summary["summary"]["execution_stops_s"]) == 1
        assert session.state is SessionState.COMPLETED
        archive_timeout_s = max(120.0, target_s / 10.0)
        assert session.wait(archive_timeout_s), (
            "continuous session worker did not finish archive sealing within "
            f"{archive_timeout_s:.1f}s; snapshot={session.snapshot().model_dump()}"
        )
        assert session.snapshot().archive_status == "SEALED", (
            "completed simulation did not seal its Run Bundle; "
            f"snapshot={session.snapshot().model_dump()}"
        )
        manifest = json.loads(workspace.telemetry_manifest_path.read_text(encoding="utf-8"))
        assert manifest["frame_count"] >= len(frames)
        assert manifest["streams"]["whole.soak"] == len(frames)
        assert SessionWorkspace.inspect(workspace.path).valid is True
        if os.environ.get("SAT_SIM_CONTINUOUS_SEGMENT_BYTES"):
            assert telemetry_segments.segments_metadata(workspace.path)
            assert len(telemetry_segments.files(workspace.path)) > 1
            assert manifest["source_segments"]
            assembled = workspace.path / "run_bundle" / "interactive" / "telemetry.jsonl"
            assert assembled.exists()
            import hashlib
            assert hashlib.sha256(assembled.read_bytes()).hexdigest() == manifest["telemetry_sha256"]
            # Compression is offline, after final seal: it must not alter the
            # immutable Run Bundle nor any logical native telemetry bytes.
            from sat_sim.run_bundle import verify_run_bundle
            before_logical_bytes = telemetry_segments.total_logical_bytes(workspace.path)
            archived = telemetry_segments.compress_closed(workspace.path)
            assert archived["compressed"] >= 1
            assert archived["bytes_after"] < archived["bytes_before"]
            assert telemetry_segments.total_logical_bytes(workspace.path) == before_logical_bytes
            assert telemetry_segments.logical_sha256(workspace.path) == manifest["telemetry_sha256"]
            assert SessionWorkspace.inspect(workspace.path).valid
            assert verify_run_bundle(workspace.path / "run_bundle")["ok"]
        after_archive_rss = _current_rss_kib()
        peak_rss = _peak_rss_kib()
        # Both platform readings use KiB; preserve the existing 1 GiB bound.
        assert peak_rss - initial_rss < 1024 * 1024
        print(
            f"CONTINUOUS_SOAK_OK sim_time_s={session.current_time_s:.1f} "
            f"tm_frames={len(frames)} native_segments={summary['summary']['execution_segment_count']} "
            f"rss_growth_kib={peak_rss-initial_rss} "
            f"rss_live_growth_kib={before_archive_rss-initial_current_rss} "
            f"rss_before_archive_kib={before_archive_rss} "
            f"rss_after_archive_kib={after_archive_rss} "
            f"peak_before_archive_kib={before_archive_peak}"
        )
    finally:
        if session.state not in {SessionState.COMPLETED, SessionState.ABORTED, SessionState.FAILED}:
            session.abort()
        session.wait(15.0)
