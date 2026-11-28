from __future__ import annotations

import pytest


def test_native_star_tracker_probe_uses_official_sensor_and_records_truth_response():
    pytest.importorskip("Basilisk")
    from sat_sim.bsk_engine.native_sensor_component import run_native_star_tracker_probe

    result = run_native_star_tracker_probe(
        duration_s=1.0,
        sample_s=0.1,
        truth_sigma_bn=(0.04, -0.01, 0.02),
        truth_omega_bn_b_rad_s=(0.01, 0.0, -0.005),
        noise_std_rad=0.0,
        random_walk_std_rad_s=0.0,
    )

    assert result.model_source == "Basilisk.simulation.starTracker.StarTracker"
    assert result.input_source == "explicit_SCStatesMsg_truth_fixture"
    assert result.claim_scope.endswith("without_optical_star_catalog")
    assert len(result.times_s) == len(result.q_inrtl_to_case)
    assert len(result.times_s) >= 2
    assert result.times_s[0] >= 0.0
    assert result.times_s[-1] >= 1.0
    assert all(abs(sum(value * value for value in q) - 1.0) < 0.02 for q in result.q_inrtl_to_case)
    from Basilisk.utilities import RigidBodyKinematics as rbk
    for quaternion in result.q_inrtl_to_case:
        assert tuple(float(value) for value in rbk.EP2MRP(quaternion)) == pytest.approx(result.truth_sigma_bn, abs=1e-6)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"duration_s": 0.0}, "DURATION"),
        ({"sample_s": 0.0}, "SAMPLE"),
        ({"truth_sigma_bn": (0.0, 1.0)}, "TRUTH_SIGMA"),
        ({"truth_omega_bn_b_rad_s": (0.0, float("nan"), 0.0)}, "TRUTH_OMEGA"),
        ({"seed": -1}, "SEED"),
        ({"noise_std_rad": float("inf")}, "NOISE"),
    ],
)
def test_native_star_tracker_probe_rejects_invalid_inputs_before_basilisk_import(kwargs, reason):
    from sat_sim.bsk_engine.native_sensor_component import run_native_star_tracker_probe

    with pytest.raises(ValueError, match=reason):
        run_native_star_tracker_probe(**kwargs)


def test_native_imu_probe_records_official_gyro_against_prescribed_truth():
    pytest.importorskip("Basilisk")
    from sat_sim.bsk_engine.native_sensor_component import run_native_imu_probe

    result = run_native_imu_probe(
        duration_s=1.0,
        sample_s=0.1,
        truth_sigma_bn=(0.0, 0.0, 0.0),
        truth_omega_bn_b_rad_s=(0.012, -0.004, 0.003),
    )
    assert result.model_source == "Basilisk.simulation.imuSensor.ImuSensor"
    assert result.input_source == "explicit_SCStatesMsg_truth_fixture"
    assert result.claim_scope.endswith("without_navigation_or_closed_loop")
    assert len(result.times_s) == len(result.angular_velocity_platform_rad_s) == len(result.acceleration_platform_m_s2)
    assert len(result.times_s) >= 2
    for measured in result.angular_velocity_platform_rad_s:
        assert measured == pytest.approx(result.truth_omega_bn_b_rad_s, abs=1e-6)
    for measured in result.acceleration_platform_m_s2:
        assert measured == pytest.approx(result.truth_specific_force_b_m_s2, abs=1e-6)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"duration_s": -1.0}, "DURATION"),
        ({"sample_s": 2.0}, "SAMPLE"),
        ({"truth_omega_bn_b_rad_s": (0.0, 0.0)}, "TRUTH_OMEGA"),
        ({"sensor_pos_b_m": (0.1, 0.0, 0.0)}, "NONZERO_SENSOR_OFFSET"),
    ],
)
def test_native_imu_probe_rejects_unsupported_inputs(kwargs, reason):
    from sat_sim.bsk_engine.native_sensor_component import run_native_imu_probe

    with pytest.raises(ValueError, match=reason):
        run_native_imu_probe(**kwargs)


def test_native_magnetometer_probe_records_official_sensor_frame_vector():
    pytest.importorskip("Basilisk")
    from sat_sim.bsk_engine.native_sensor_component import run_native_magnetometer_probe

    result = run_native_magnetometer_probe(
        duration_s=1.0,
        sample_s=0.1,
        truth_magnetic_field_n_t=(2.0e-5, -1.0e-5, 3.0e-5),
        bias_tesla=(1.0e-7, 0.0, -1.0e-7),
        scale_factor=1.0,
    )
    assert result.model_source == "Basilisk.simulation.magnetometer.Magnetometer"
    assert result.input_source == "explicit_MagneticFieldMsg_and_SCStatesMsg_fixtures"
    assert len(result.times_s) == len(result.magnetic_field_sensor_t)
    assert len(result.times_s) >= 2
    expected = (2.01e-5, -1.0e-5, 2.99e-5)
    for measured in result.magnetic_field_sensor_t:
        assert measured == pytest.approx(expected, abs=1e-10)


def test_native_coarse_sun_sensor_probe_uses_official_sun_and_eclipse_inputs():
    pytest.importorskip("Basilisk")
    from sat_sim.bsk_engine.native_sensor_component import run_native_coarse_sun_sensor_probe

    illuminated = run_native_coarse_sun_sensor_probe(duration_s=1.0, sample_s=0.1, illumination_factor=1.0)
    eclipsed = run_native_coarse_sun_sensor_probe(duration_s=1.0, sample_s=0.1, illumination_factor=0.0)
    assert illuminated.model_source == "Basilisk.simulation.coarseSunSensor.CoarseSunSensor"
    assert illuminated.input_source == "explicit_SpicePlanetStateMsg_EclipseMsg_and_SCStatesMsg_fixtures"
    assert len(illuminated.times_s) == len(illuminated.output_intensity)
    assert max(illuminated.output_intensity) > 0.9
    assert max(abs(value) for value in eclipsed.output_intensity) < 1e-9


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"truth_magnetic_field_n_t": (1.0e-5, 2.0e-5)}, "FIELD"),
        ({"scale_factor": 0.0}, "SCALE"),
        ({"illumination_factor": 1.1}, "ILLUMINATION"),
        ({"n_hat_b": (2.0, 0.0, 0.0)}, "NOT_UNIT"),
        ({"fov_rad": 0.0}, "FOV"),
    ],
)
def test_native_environment_sensor_probes_reject_invalid_inputs(kwargs, reason):
    from sat_sim.bsk_engine.native_sensor_component import (
        run_native_coarse_sun_sensor_probe,
        run_native_magnetometer_probe,
    )

    function = run_native_magnetometer_probe if "truth_magnetic_field_n_t" in kwargs or "scale_factor" in kwargs else run_native_coarse_sun_sensor_probe
    with pytest.raises(ValueError, match=reason):
        function(**kwargs)


def test_imu_component_adapter_routes_explicit_native_backend_into_run_result():
    pytest.importorskip("Basilisk")
    from sat_sim.adapters.component_source_native_misc import ImuAdapter

    spec = {
        "task_id": "p9n2-native-imu-adapter",
        "capability_id": "component.imu.v1",
        "task_type": "component",
        "target": {"level": "component", "name": "imu", "mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.1},
        "parameters": {
            "physics_backend": "basilisk_native",
            "true_gyro_rad_s": [0.012, -0.004, 0.003],
            "true_accel_m_s2": [0.2, -0.1, 0.05],
            "gyro_scale": [1.0, 1.0, 1.0],
            "accel_scale": [1.0, 1.0, 1.0],
            "gyro_bias_rad_s": [0.0, 0.0, 0.0],
            "accel_bias_m_s2": [0.0, 0.0, 0.0],
        },
    }
    result = ImuAdapter().run(spec)
    assert result.metadata["physics_backend"] == "basilisk_native"
    assert result.metadata["native_provenance"] == "Basilisk.simulation.imuSensor.ImuSensor"
    assert result.summary["capability_id"] == "component.imu.v1"
    assert result.trace_rows
    assert result.trace_rows[-1]["adcs.imu.gyro_x_rad_s"] == pytest.approx(0.012, abs=1e-6)
    assert result.trace_rows[-1]["adcs.imu.accel_x_m_s2"] == pytest.approx(0.2, abs=1e-6)


def test_imu_component_adapter_fails_closed_for_native_fault_mode():
    from sat_sim.adapters.component_source_native_misc import ImuAdapter

    spec = {
        "capability_id": "component.imu.v1",
        "task_type": "component",
        "target": {"level": "component", "name": "imu", "mode": "fault"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.1},
        "parameters": {"physics_backend": "basilisk_native"},
        "faults": [{"fault_type": "bias_step", "start_s": 0.0}],
    }
    with pytest.raises(ValueError, match="ONLY_SUPPORTS_NOMINAL"):
        ImuAdapter().run(spec)


def test_native_imu_acquires_faster_than_replay_and_reports_waiting_samples():
    pytest.importorskip("Basilisk")
    from sat_sim.adapters.component_source_native_misc import ImuAdapter

    spec = {
        "capability_id": "component.imu.v1",
        "task_type": "component",
        "target": {"level": "component", "name": "imu", "mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.25},
        "parameters": {"physics_backend": "basilisk_native", "measurement_period_s": 0.1,
                       "measurement_delay_s": 0.35, "true_gyro_rad_s": [.012, -.004, .003]},
    }
    result = ImuAdapter().run(spec)
    rows = result.trace_rows
    assert [row["time_s"] for row in rows] == [.25, .5, .75, 1.]
    assert rows[0]["adcs.imu.measurement_valid"] is False
    assert rows[0]["adcs.imu.gyro_x_rad_s"] is None
    assert rows[1]["adcs.imu.measurement_time_s"] == pytest.approx(.1)
    assert rows[2]["adcs.imu.measurement_time_s"] == pytest.approx(.4)
    assert rows[2]["adcs.imu.measurement_age_s"] == pytest.approx(.35)
    assert rows[2]["adcs.imu.gyro_x_rad_s"] == pytest.approx(.012)

    spec["parameters"]["measurement_delay_s"] = 2.
    waiting = ImuAdapter().run(spec)
    assert not any(row["adcs.imu.measurement_valid"] for row in waiting.trace_rows)
    assert waiting.summary["qoi"]["adcs.imu.gyro_error_norm_rad_s"] is None


def test_magnetometer_component_adapter_routes_explicit_native_backend_into_run_result():
    pytest.importorskip("Basilisk")
    from sat_sim.adapters.component_source_native_misc import MagnetometerAdapter

    spec = {
        "task_id": "p9n2-native-magnetometer-adapter",
        "capability_id": "component.magnetometer.v1",
        "task_type": "component",
        "target": {"level": "component", "name": "magnetometer", "mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.1},
        "parameters": {
            "physics_backend": "basilisk_native",
            "magnetic_field_t": [2.0e-5, -1.0e-5, 3.0e-5],
            "axis_scale": [1.0, 1.0, 1.0],
            "bias_t": [1.0e-7, 0.0, -1.0e-7],
        },
    }
    result = MagnetometerAdapter().run(spec)
    assert result.metadata["physics_backend"] == "basilisk_native"
    assert result.metadata["native_provenance"] == "Basilisk.simulation.magnetometer.Magnetometer"
    assert result.trace_rows
    assert result.trace_rows[-1]["adcs.magnetometer.field_x_t"] == pytest.approx(2.01e-5, abs=1e-10)


def test_native_magnetometer_applies_shared_readout_to_calibrated_sensor_vector():
    pytest.importorskip("Basilisk")
    from sat_sim.adapters.component_source_native_misc import MagnetometerAdapter

    spec = {
        "target": {"mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.25},
        "parameters": {
            "physics_backend": "basilisk_native", "magnetic_field_t": [2e-5, -9e-6, 2e-6],
            "bias_t": [1e-5, 0.0, 0.0], "measurement_range_t": 1.1e-5, "resolution_t": 4e-6,
        },
    }
    fields = tuple(f"adcs.magnetometer.field_{axis}_t" for axis in "xyz")
    adapter = MagnetometerAdapter()
    result = adapter.run(spec)
    assert tuple(result.trace_rows[0][field] for field in fields) == pytest.approx((1.1e-5, -8e-6, 0.0))
    assert result.summary["qoi"]["adcs.magnetometer.field_norm_t"] == pytest.approx(
        (1.1e-5 ** 2 + 8e-6 ** 2) ** 0.5
    )


def test_magnetometer_component_adapter_rejects_nonuniform_scale_for_native_backend():
    from sat_sim.adapters.component_source_native_misc import MagnetometerAdapter

    spec = {
        "capability_id": "component.magnetometer.v1",
        "task_type": "component",
        "target": {"level": "component", "name": "magnetometer", "mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.1},
        "parameters": {"physics_backend": "basilisk_native", "axis_scale": [1.0, 0.9, 1.0]},
    }
    with pytest.raises(ValueError, match="UNIFORM_AXIS_SCALE"):
        MagnetometerAdapter().run(spec)


def test_star_tracker_component_adapter_routes_native_quaternion_into_mrp_run_trace():
    pytest.importorskip("Basilisk")
    from sat_sim.adapters.component_source_native_misc import StarTrackerAdapter

    spec = {
        "task_id": "p9n2-native-star-tracker-adapter",
        "capability_id": "component.star_tracker.v1",
        "task_type": "component",
        "target": {"level": "component", "name": "star_tracker", "mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.1},
        "parameters": {
            "physics_backend": "basilisk_native",
            "true_sigma_bn": [0.04, -0.01, 0.02],
            "drift_rate_mrp_s": [0.0, 0.0, 0.0],
        },
    }
    result = StarTrackerAdapter().run(spec)
    assert result.metadata["physics_backend"] == "basilisk_native"
    assert result.metadata["native_provenance"] == "Basilisk.simulation.starTracker.StarTracker"
    assert "not_optical_star_visibility" in result.metadata["validity_semantics"]
    assert result.trace_rows
    assert result.trace_rows[-1]["adcs.star_tracker.sigma_x"] == pytest.approx(0.04, abs=1e-6)


def test_native_star_tracker_delivers_completed_frames_after_delay_at_recording_cadence():
    pytest.importorskip("Basilisk")
    from sat_sim.adapters.component_source_native_misc import StarTrackerAdapter

    spec = {
        "target": {"mode": "nominal"},
        "simulation": {"duration_s": 1.03, "sample_s": 0.25},
        "parameters": {
            "physics_backend": "basilisk_native", "true_sigma_bn": [0.04, 0.0, 0.0],
            "frame_period_s": 0.1, "exposure_time_s": 0.03, "output_delay_s": 0.12,
            "sun_exclusion_angle_deg": 30, "sun_separation_deg": 31,
        },
    }
    result = StarTrackerAdapter().run(spec)
    rows = result.trace_rows
    assert [row["time_s"] for row in rows] == [0, 0.25, 0.5, 0.75, 1]
    assert not rows[0]["adcs.star_tracker.valid"]
    assert rows[0].get("adcs.star_tracker.sigma_x") is None
    assert rows[1]["adcs.star_tracker.measurement_age_s"] == pytest.approx(0.12)
    assert rows[2]["adcs.star_tracker.measurement_age_s"] == pytest.approx(0.17)
    assert rows[2]["adcs.star_tracker.sigma_x"] == pytest.approx(0.04)

    spec["parameters"]["sun_separation_deg"] = 30
    excluded = StarTrackerAdapter().run(spec)
    assert all(row["adcs.star_tracker.sun_excluded"] for row in excluded.trace_rows)
    assert all(not row["adcs.star_tracker.valid"] for row in excluded.trace_rows)
    assert all(row.get("adcs.star_tracker.sigma_x") is None for row in excluded.trace_rows)


def test_star_tracker_component_adapter_fails_closed_for_native_drift_modifier():
    from sat_sim.adapters.component_source_native_misc import StarTrackerAdapter

    spec = {
        "capability_id": "component.star_tracker.v1",
        "task_type": "component",
        "target": {"level": "component", "name": "star_tracker", "mode": "nominal"},
        "simulation": {"duration_s": 1.0, "sample_s": 0.1},
        "parameters": {"physics_backend": "basilisk_native", "drift_rate_mrp_s": [0.01, 0.0, 0.0]},
    }
    with pytest.raises(ValueError, match="DRIFT_RATE_NOT_SUPPORTED"):
        StarTrackerAdapter().run(spec)


def test_native_imu_and_magnetometer_execute_through_sealed_run_bundle(tmp_path):
    pytest.importorskip("Basilisk")
    from sat_sim.run_bundle import execute_prepared_run, prepare_run, verify_run_bundle

    cases = [
        {
            "task_id": "p9n2_native_imu_run_bundle",
            "capability_id": "component.imu.v1",
            "target": {"level": "component", "name": "imu", "mode": "nominal"},
            "parameters": {
                "physics_backend": "basilisk_native",
                "true_gyro_rad_s": [0.012, -0.004, 0.003],
                "true_accel_m_s2": [0.2, -0.1, 0.05],
                "gyro_scale": [1.0, 1.0, 1.0],
                "accel_scale": [1.0, 1.0, 1.0],
                "gyro_bias_rad_s": [0.0, 0.0, 0.0],
                "accel_bias_m_s2": [0.0, 0.0, 0.0],
            },
            "expected_fields": ["adcs.imu.gyro_x_rad_s", "adcs.imu.accel_x_m_s2"],
        },
        {
            "task_id": "p9n2_native_star_tracker_run_bundle",
            "capability_id": "component.star_tracker.v1",
            "target": {"level": "component", "name": "star_tracker", "mode": "nominal"},
            "parameters": {
                "physics_backend": "basilisk_native",
                "true_sigma_bn": [0.04, -0.01, 0.02],
                "drift_rate_mrp_s": [0.0, 0.0, 0.0],
            },
            "expected_fields": ["adcs.star_tracker.sigma_x", "adcs.star_tracker.valid"],
        },
        {
            "task_id": "p9n2_native_magnetometer_run_bundle",
            "capability_id": "component.magnetometer.v1",
            "target": {"level": "component", "name": "magnetometer", "mode": "nominal"},
            "parameters": {
                "physics_backend": "basilisk_native",
                "magnetic_field_t": [2.0e-5, -1.0e-5, 3.0e-5],
                "axis_scale": [1.0, 1.0, 1.0],
                "bias_t": [0.0, 0.0, 0.0],
            },
            "expected_fields": ["adcs.magnetometer.field_x_t", "adcs.magnetometer.field_y_t"],
        },
    ]
    for case in cases:
        spec = {
            "schema_version": "0.1.0",
            "task_id": case["task_id"],
            "task_type": "component",
            "description": "P9-N2 official Basilisk sensor Run Bundle acceptance",
            "capability_id": case["capability_id"],
            "simulation": {"duration_s": 1.0, "sample_s": 0.1},
            "target": case["target"],
            "parameters": case["parameters"],
            "faults": [],
            "modifiers": {"faults": [], "degradations": []},
            "outputs": {
                "include_summary": True,
                "include_trace": True,
                "include_labels": True,
                "include_manifest": True,
            },
        }
        prepared = prepare_run(
            spec,
            output_root=tmp_path / case["task_id"],
            run_id=case["task_id"],
        )
        executed = execute_prepared_run(
            prepared.bundle_root,
            expected_plan_sha256=prepared.execution_plan_sha256,
            max_attempts=1,
        )
        assert executed.run_record.status.value == "SUCCEEDED"
        assert executed.run_record.sealed is True
        assert executed.validation.result.value == "PASS"
        assert executed.summary["physics_backend"] == "basilisk_native"
        assert executed.summary["adapter_metadata"]["physics_backend"] == "basilisk_native"
        assert executed.summary["adapter_metadata"]["native_provenance"]
        assert executed.trace_rows
        for field in case["expected_fields"]:
            assert field in executed.trace_rows[-1]
        integrity = verify_run_bundle(prepared.bundle_root)
        assert integrity["ok"] is True, integrity
