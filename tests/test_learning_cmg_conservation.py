"""Numerical checks with analytic motion independent of any V5 export."""

import numpy as np
import pytest

from scripts import validate_v5_cmg_conservation as ref
from scripts import validate_v5_momentum_dynamics as dyn


def raw(t=0.0):
    return dict(
        seconds=t,
        sigma_bn=[0, 0, 0],
        omega_rad_s=[0, 0, 0],
        wheel_rad_s=[0, 0, 0],
        motor_nm=[0, 0, 0],
        field_n_t=[0, 0, 0.00005],
        dipole_am2=[0, 0, 0],
        disturbance_nm=[0, 0, 0],
        cmg_angle_rad=[0.0] * 4,
        cmg_rate_rad_s=[0.0] * 4,
        cmg_spin_rad_s=[10.0] * 4,
        cmg_total_h_nms=[0.0] * 3,
        cmg_us_nm=[0.0] * 4,
        cmg_ug_nm=[0.0] * 4,
    )


def test_wheel_impulse_and_disturbance_use_opposite_interval_boundaries():
    left, right = raw(), raw(ref.DT)
    left["motor_nm"][0] = 0.16
    # The port for an external disturbance logs the interval just completed.
    right["disturbance_nm"][0] = 0.001
    acceleration = (0.001 - 0.16) / ref.HUB[0, 0]
    w = acceleration * ref.DT
    right["omega_rad_s"][0] = w
    right["wheel_rad_s"][0] = 0.16 * ref.DT / ref.JW - w
    right["sigma_bn"][0] = np.tan(w * ref.DT / 8)
    good = ref.diagnose([left, right], False, speed_peaks=True)
    assert good["wheel_rpm_peak"] == pytest.approx(right["wheel_rad_s"][0] * 30 / np.pi)
    assert good["wheel_rpm_frame_peak"] == good["wheel_rpm_peak"]
    assert good["wheel_rpm_at_s"] == ref.DT
    assert good["wheel_rpm_unit"] == 1 and good["wheel_rpm_hidden_intervals"] == 0
    assert "gimbal_rad_s_peak" not in good
    assert good["balance_end_nms"] < 1e-15
    assert good["angle_deg"] < 1e-12 and good["rate_dps"] < 1e-12
    right["disturbance_nm"][0] = 0
    bad = ref.diagnose([left, right], False)
    assert bad["balance_end_nms"] == pytest.approx(0.001 * ref.DT)
    assert bad["rate_dps"] > 0.0001


def test_inertial_momentum_only_changes_under_external_torque():
    frames = [raw(), raw(ref.DT)]

    def field(k):
        return np.array([r[k] for r in frames], dtype=float)

    y = ref.canonical(field, True)[:1]
    commands = ref.commands(field, True)
    commands[0, 1] = 0.2
    commands[0, 12:16] = [0.1, 0.0, 0.15, 0.0]
    commands[0, 16:20] = [-0.4, 0.2, 0.3, -0.4]
    out = ref.propagate(y, commands, True, 32)
    np.testing.assert_allclose(out[:, 4:7], y[:, 4:7], atol=1e-14)
    np.testing.assert_allclose(
        out[:, 10:14] - y[:, 10:14], commands[:, 12:16] * ref.DT, atol=1e-14
    )
    assert max(abs(out[0, 18:])) > 0.05
    assert np.linalg.norm(ref.rates(out, True)[1]) > 0
    coarse = ref.propagate(y, commands, True, 2)
    fine = ref.propagate(y, commands, True, 4)
    assert (
        ref.differences(out, fine, True)["rate_dps"][0]
        < ref.differences(out, coarse, True)["rate_dps"][0] / 8
    )
    commands[0, 6] = 10.0
    external = ref.propagate(y, commands, True, 32)
    assert external[0, 5] == pytest.approx(-0.00025, rel=1e-5)


def test_positive_motor_work_across_zero_with_integer_samples():
    # A steady motor, a brake and two crossings in opposite directions.
    np.testing.assert_allclose(
        dyn.positive_average([2, -3, 0, -3, 1], [2, -1, 0, 1, -3]),
        [2, 0, 0, 0.125, 0.125],
    )


def test_speed_monitor_distinguishes_internal_peaks_from_reported_limit_samples():
    # Unit 2 has an interior excursion in interval 0. Unit 1 reaches the
    # threshold exactly at the final raw sample of interval 1.
    samples = [[0, 0], [0, 0], [1, 0]]
    fine, coarse = (ref.SpeedPeaks(samples, [0, 0.5, 1]) for _ in range(2))
    for probe in (fine, coarse):
        probe.observe(0.25, [[0, -0.75], [0.5, 0]])
    fine.observe(0.125, [[0, -1.25], [0.4, 0]])
    summary = fine.report("test", 1.0, 2.0, coarse)
    assert summary["test_limit_intervals"] == 2
    assert summary["test_hidden_intervals"] == 1
    assert summary["test_frame_peak"] == 2
    assert summary["test_peak"] == 2.5 and summary["test_margin"] == -0.5
    assert summary["test_refinement"] == 1
    assert summary["test_unit"] == 2 and summary["test_at_s"] == 0.125


def test_reversing_wheel_positive_work_and_rotational_energy():
    # Constant torque takes the tachometer from -v to +v in half a second.
    # The wheel does no net work. Acceleration after zero speed draws energy.
    a, b = raw(), raw(ref.DT)
    u = 0.18
    v = u * (1 / ref.JW + 1 / ref.HUB[0, 0]) * ref.DT / 2
    a["wheel_rad_s"][0], b["wheel_rad_s"][0] = -v, v
    a["motor_nm"][0] = u
    b["motor_nm"][0] = -0.2  # This command must not enter the completed interval.
    b["omega_rad_s"][0] = -u * ref.DT / ref.HUB[0, 0]
    b["sigma_bn"][0] = np.tan(b["omega_rad_s"][0] * ref.DT / 8)
    a["energy_wh"] = 0
    b["energy_wh"] = ref.DT * (1.2 + 2 * u * v / 4) / 3600
    result = ref.diagnose([a, b], False, motor_work=True)
    assert abs(result["motor_bias_mwh"]) < 1e-12
    assert result["work_balance_j"] < 1e-12
    assert result["reference_balance_j"] < 1e-12
    b["energy_wh"] = ref.DT * 1.2 / 3600
    assert ref.diagnose([a, b], False, motor_work=True)["motor_bias_mwh"] < 0


def test_stationary_cluster_and_quaternion_sign():
    left, right = raw(), raw(ref.DT)
    left["sigma_bn"], right["sigma_bn"] = [1, 0, 0], [-1, 0, 0]
    result = ref.diagnose([left, right], True, speed_peaks=True)
    assert result["gimbal_rad_s_limit_intervals"] == 0
    assert result["gimbal_rad_s_margin"] == pytest.approx(1.0)
    for k in (
        "angle_deg",
        "rate_dps",
        "balance_peak_nms",
        "gimbal_rad",
        "gimbal_rad_s",
    ):
        assert result[k] == pytest.approx(0, abs=1e-14)
    right["cmg_total_h_nms"][1] = 0.001
    with pytest.raises(ValueError, match="total momentum reconstruction"):
        ref.diagnose([left, right], True)


@pytest.mark.parametrize("method", [None, "bsk-dop853-fixed-v1"])
def test_known_rate_and_method_validation(method):
    first, last = raw(), raw(ref.DT)
    initial = 0.1
    for row in (first, last):
        row["omega_rad_s"][2] = initial
        row["magnetic_nm"] = [0, 0, 0]
    last["sigma_bn"][2] = np.tan(initial * ref.DT / 4)

    def field(k):
        return np.asarray([row[k] for row in (first, last)], dtype=float)

    assert dyn.integrate(field, False, method) < 1e-12
    assert ref.diagnose([first, last], False)["angle_deg"] < 1e-11
    with pytest.raises(ValueError, match="unknown attitude integrator"):
        dyn.integrate(field, False, "bad-version")
