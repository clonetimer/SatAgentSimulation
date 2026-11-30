from __future__ import annotations

import time

import pytest

from sat_sim.bsk_engine.unified_native import (
    ADCS_UNIFIED_CAPABILITY_ID,
    WHOLE_UNIFIED_CAPABILITY_ID,
    UnifiedNativeRuntime,
    UnifiedRuntimeConfig,
)
from sat_sim.interactive.unified_runtime import UnifiedPersistentRuntime
from sat_sim.interactive.manager import InteractiveSession
from sat_sim.interactive.models import InteractiveSessionSpec, SessionState


def _run(stops: tuple[float, ...]):
    return UnifiedNativeRuntime(UnifiedRuntimeConfig(
        capability_id=ADCS_UNIFIED_CAPABILITY_ID,
        duration_s=2.0,
        step_s=0.1,
        sample_s=0.5,
        adcs_only=True,
        values={"initial_pointing_error_deg": 8.0},
        events=(),
        execution_stops_s=stops,
    )).run()


def test_unified_adcs_presegmented_execution_matches_legacy_single_segment() -> None:
    single = _run(())
    segmented = _run((0.5, 1.0, 1.5, 2.0))
    assert single.summary["execution_segment_count"] == 1
    assert segmented.summary["execution_segment_count"] == 4
    assert [row['time_s'] for row in single.trace_rows] == pytest.approx([0., .5, 1., 1.5, 2.])
    assert [row["time_s"] for row in segmented.trace_rows] == [row["time_s"] for row in single.trace_rows]
    for left, right in zip(segmented.trace_rows, single.trace_rows, strict=True):
        assert left.keys() == right.keys()
        for key in left:
            if isinstance(left[key], float):
                assert left[key] == pytest.approx(right[key], rel=1e-11, abs=1e-11)
            else:
                assert left[key] == right[key]


def test_unified_segment_stops_fail_closed_when_non_monotonic_or_out_of_range() -> None:
    with pytest.raises(ValueError, match="increase strictly"):
        _run((1.0, 0.5))
    with pytest.raises(ValueError, match="within"):
        _run((3.0,))


def test_unified_whole_spacecraft_segmented_execution_matches_single_segment() -> None:
    def run(stops: tuple[float, ...]):
        return UnifiedNativeRuntime(UnifiedRuntimeConfig(
            capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
            duration_s=2.0,
            step_s=0.1,
            sample_s=0.5,
            adcs_only=False,
            values={},
            events=(),
            execution_stops_s=stops,
        )).run()

    single = run(())
    segmented = run((0.5, 1.0, 1.5, 2.0))
    assert single.summary["overall_status"] == segmented.summary["overall_status"]
    assert [row['time_s'] for row in single.trace_rows] == pytest.approx([0., .5, 1., 1.5, 2.])
    assert [row["time_s"] for row in segmented.trace_rows] == [row["time_s"] for row in single.trace_rows]
    for left, right in zip(segmented.trace_rows, single.trace_rows, strict=True):
        assert left.keys() == right.keys()
        for field in ("status", "completed_steps", "remaining_steps", "total_steps"):
            assert left[f"mission.timeline.{field}"] == right[f"mission.timeline.{field}"] == 0
        for key in left:
            if isinstance(left[key], float):
                assert left[key] == pytest.approx(right[key], rel=1e-10, abs=1e-10)
            else:
                assert left[key] == right[key]


@pytest.mark.parametrize('environment_profile', ['simplified', 'spice_wmm'])
def test_default_whole_spacecraft_context_remains_persistent_between_external_advances(environment_profile) -> None:
    config = UnifiedRuntimeConfig(
        capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        duration_s=2.0,
        step_s=0.1,
        sample_s=0.5,
        adcs_only=False,
        values={'environment_profile':environment_profile, 'epoch_utc':'2026-01-01T00:00:00Z'},
        events=(),
    )
    runtime = UnifiedPersistentRuntime(config)
    runtime.prepare()
    worker_ident = runtime.worker_ident
    deltas = [runtime.advance_to(stop) for stop in (0.5, 1.0, 1.5, 2.0)]
    rows = tuple(row for delta in deltas for row in delta)
    assert runtime.worker_ident == worker_ident
    assert [row["time_s"] for row in rows] == sorted({row["time_s"] for row in rows})
    metadata = runtime.finalize()
    assert metadata["persistent_instance"] is True
    assert metadata["summary"]["execution_segment_count"] == 4

    single = UnifiedNativeRuntime(config).run()
    assert [row["time_s"] for row in rows] == [row["time_s"] for row in single.trace_rows]
    # The realtime graph records the readiness and command state of installed devices.
    live_device_fields = {
        "adcs.imu_1.sample_age_s", "adcs.imu_1.sample_time_s",
        "comm.radio.eligible_station_count", "comm.radio.visible_station_count",
        "comm.transmitter.mode_code",
    }
    for prefix, fields in (
        ("adcs.star_tracker_1", "sample_age_s sample_time_s sun_excluded sun_separation_deg valid"),
        ("comm.transmitter", "startup_elapsed_s startup_powered startup_ready startup_requested"),
        ("eps.pdu", "adcs_min_soc comm_min_soc heater_min_soc payload_min_soc recovery_delay_s "
         "recovery_off_mask recovery_order_code recovery_waiting_code shed_order_code shed_order_override"),
        ("ground_station.station_1", "available has_access reception_end_s reception_mode_code reception_start_s"),
    ):
        live_device_fields.update(f"{prefix}.{field}" for field in fields.split())
    for kind in ("imu", "mag", "css", "star"):
        live_device_fields.update(f"adcs.sensor_timing.{kind}.1.{field}" for field in (
            "last_output_s", "period_s", "reset_count", "sample_time_s", "valid",
        ))
    for kind in ("imu_accel", "imu_gyro", "mag", "css", "star"):
        live_device_fields.update(f"adcs.sensor_calibration.{kind}.1.{axis}"
                                  for axis in ("x" if kind == "css" else "xyz"))
    for node in ("electronics", "payload"):
        live_device_fields.update(f"thermal.radiator.{node}.{field}" for field in ("deployable", "mode_code"))
    for left, right in zip(rows, single.trace_rows, strict=True):
        assert left.keys() == right.keys() | live_device_fields
        for field in ("status", "completed_steps", "remaining_steps", "total_steps"):
            assert left[f"mission.timeline.{field}"] == right[f"mission.timeline.{field}"] == 0
        for key in right:
            if isinstance(left[key], float):
                assert left[key] == pytest.approx(right[key], rel=1e-10, abs=1e-10)
            else:
                assert left[key] == right[key]


def test_unified_persistent_runtime_abort_releases_waiting_worker() -> None:
    runtime = UnifiedPersistentRuntime(UnifiedRuntimeConfig(
        capability_id=ADCS_UNIFIED_CAPABILITY_ID, duration_s=2.0, step_s=0.1,
        sample_s=0.5, adcs_only=True, values={}, events=(),
    ))
    runtime.prepare()
    runtime.abort()
    assert runtime._thread is not None
    assert runtime._thread.is_alive() is False


def test_default_whole_spacecraft_runtime_supports_session_pause_and_step() -> None:
    config = UnifiedRuntimeConfig(
        capability_id=WHOLE_UNIFIED_CAPABILITY_ID, duration_s=2.0, step_s=0.1,
        sample_s=0.5, adcs_only=False, values={}, events=(),
    )
    runtime = UnifiedPersistentRuntime(config)
    session = InteractiveSession(
        InteractiveSessionSpec(
            session_id="whole-unified-session", capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
            task_spec={}, quantum_s=0.5, rate=10.0, paced=True, max_sim_time_s=2.0,
        ),
        runtime,
        end_time_s=2.0,
    )
    session.prepare()
    session.start()
    session.pause()
    assert session.state is SessionState.PAUSED
    paused_at = session.current_time_s
    time.sleep(0.15)
    assert session.current_time_s == pytest.approx(paused_at)
    session.set_rate(5.0)
    assert session.snapshot().rate == 5.0
    session.step()
    assert session.current_time_s == pytest.approx(paused_at + 0.5)
    assert session.state is SessionState.PAUSED
    stepped_at = session.current_time_s
    session.resume()
    session.pause()
    assert session.state is SessionState.PAUSED
    assert session.current_time_s > stepped_at
    session.stop()
    assert session.state is SessionState.COMPLETED
