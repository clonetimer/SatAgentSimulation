import numpy as np
import pytest
from Basilisk.utilities import RigidBodyKinematics as kin

from sat_sim.capability_registry import get_adapter_for_capability
from test_unified_native_migration import ADCS_ID, WHOLE_ID, _short_spec


def exercise(capability, mode, faults=(), **values):
    spec = _short_spec(capability, duration_s=3., values={
        "attitude_sensor_combination": mode, "gyro_base_noise_std_rad_s": 0., **values,
    })
    spec["simulation"].update(step_s=.1, sample_s=.1)
    spec["events"] = {"faults": list(faults)}
    return get_adapter_for_capability(capability).run(spec).trace_rows


def estimate(row):
    return kin.MRP2C([row["adcs.fusion.estimated_mrp_BN_"+axis] for axis in "xyz"])


@pytest.mark.parametrize("capability", [ADCS_ID, WHOLE_ID])
def test_pure_imu_uses_operator_seed_and_body_frame_rate(capability):
    angles = [32., -11., 78.]
    rows = exercise(capability, "imu_only", installed_star_trackers=0, imu_mount_yaw_deg=56,
                    navigation_initial_yaw_deg=angles[0], navigation_initial_pitch_deg=angles[1],
                    navigation_initial_roll_deg=angles[2])
    predicted = kin.euler3212C(np.radians(angles))
    np.testing.assert_allclose(estimate(rows[0]), predicted, atol=1e-12)
    assert rows[0]["adcs.fusion.source_mode"] == 6
    for previous, row in zip(rows, rows[1:]):
        assert row["adcs.fusion.source_mode"] == 4
        rate = np.array([row["adcs.fusion.estimated_omega_BN_B_"+axis] for axis in "xyz"])
        predicted = kin.PRV2C(rate*(row["time_s"]-previous["time_s"])) @ predicted
        np.testing.assert_allclose(estimate(row), predicted, atol=1e-11)


@pytest.mark.parametrize("capability", [ADCS_ID, WHOLE_ID])
def test_star_loss_coast_hold_and_reacquisition(capability):
    rows = exercise(capability, "star_imu", [
        dict(effect="adcs_star_tracker_fov_obstruction", start_s=1., end_s=2.),
        dict(effect="adcs_imu_signal_loss", start_s=1.5, end_s=1.6),
    ], star_tracker_mount_roll_deg=120, navigation_initial_yaw_deg=25)
    for previous, row in zip(rows, rows[1:]):
        t = round(row["time_s"], 2)
        expected = 6 if 1.5 <= t <= 1.6 else 5 if 1. <= t <= 2. else 2
        assert row["adcs.fusion.source_mode"] == expected
        if expected == 6:
            np.testing.assert_allclose(estimate(row), estimate(previous), atol=1e-12)
        elif expected == 5:
            rate = np.array([row["adcs.fusion.estimated_omega_BN_B_"+axis] for axis in "xyz"])
            np.testing.assert_allclose(estimate(row), kin.PRV2C(.1*rate) @ estimate(previous), atol=1e-11)
        else:
            truth = kin.MRP2C([row["attitude.truth.mrp_BN_"+axis] for axis in "xyz"])
            np.testing.assert_allclose(estimate(row), truth, atol=1e-11)
