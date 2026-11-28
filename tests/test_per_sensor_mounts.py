"""Exercise installed sensor frames through the native spacecraft dynamics task."""
from pathlib import Path

import numpy as np
import pytest
import yaml

from sat_sim.capability_registry import get_adapter_for_capability, get_capability


def simulate(example="subsystem_adcs", **mounts):
    file = Path("examples", f"{example}_unified_native_nominal.yaml")
    spec = yaml.safe_load(file.read_text(encoding="utf8"))
    values = spec["parameters"].get("values", spec["parameters"])
    values.update(installed_imus=2, installed_star_trackers=2, installed_magnetometers=2,
                  installed_sun_sensors=2, gyro_base_noise_std_rad_s=0,
                  imu_mount_roll_deg=-15, star_tracker_mount_yaw_deg=27)
    values.update(mounts)
    spec["simulation"].update(duration_s=2., step_s=.1, sample_s=.1)
    cap = spec["capability_id"]
    adapter = get_adapter_for_capability(cap)
    contract = get_capability(cap).data
    assert not [issue for issue in adapter.validate(spec, contract) if issue.severity == "error"]
    return adapter.run(spec, contract).trace_rows


@pytest.mark.parametrize("example", ["subsystem_adcs", "whole_spacecraft"])
def test_second_sensor_calibration_reaches_the_numbered_native_recorder(example):
    settings = dict(fusion_imu_units="first", fusion_mag_units="first", fusion_css_units="off")
    nominal = simulate(example, **settings)
    changed = simulate(example, **settings, second_magnetometer_scale_factor=.6,
                       second_imu_gyro_white_noise_std_rad_s=.01)
    def samples(rows, key):
        return np.array([row[key] for row in rows[1:]])
    field = "adcs.magnetometer_2.field_sensor_t_x"
    np.testing.assert_allclose(samples(changed, field), .6 * samples(nominal, field), atol=1e-13)
    gyro = "adcs.imu_2.gyro_rad_s_x"
    assert max(abs(samples(changed, gyro) - samples(nominal, gyro))) > .001
    np.testing.assert_allclose(samples(changed, "adcs.fusion.estimated_omega_BN_B_x"),
                               samples(nominal, "adcs.fusion.estimated_omega_BN_B_x"), atol=1e-12)


def test_magnetic_bars_inherit_limits_and_respond_from_their_own_initial_moment():
    rows = simulate(active_attitude_actuator="magnetic_bars", magnetic_bar_lag_s=10.,
                    magnetic_bar_initial_am2_y=.07, magnetic_bar_limit_am2_x=0.)
    assert rows[0]["adcs.magnetic_bars.dipole_am2_y"] == pytest.approx(.07)
    assert all(row["adcs.magnetic_bars.dipole_am2_x"] == 0 for row in rows)
    assert 0 < abs(rows[1]["adcs.magnetic_bars.dipole_am2_y"] - .07) < .003


@pytest.mark.parametrize("example", ["subsystem_adcs", "whole_spacecraft"])
def test_rotated_measurements_preserve_body_frame_fusion(example):
    baseline = simulate(example)
    rotated = simulate(example, second_imu_mount_roll_deg=123, second_imu_mount_yaw_deg=-75,
                       second_star_tracker_mount_roll_deg=158, second_star_tracker_mount_yaw_deg=-34,
                       second_magnetometer_mount_yaw_deg=15)
    for field in ("estimated_mrp_BN", "estimated_omega_BN_B"):
        for axis in "xyz":
            key = f"adcs.fusion.{field}_{axis}"
            np.testing.assert_allclose([row[key] for row in rotated],
                                       [row[key] for row in baseline], atol=1e-11, rtol=0)
    for key in ("adcs.imu_2.gyro_rad_s_x", "adcs.star_tracker_2.q0", "adcs.magnetometer_2.field_sensor_t_x"):
        assert not np.allclose([row[key] for row in rotated], [row[key] for row in baseline], atol=1e-10)


@pytest.mark.parametrize("primary,secondary,combination,expected", [
    (-85, 85, "star", 2), (85, -85, "star", 2), (-85, -85, "automatic", 1),
])
def test_tracker_occlusion_is_evaluated_along_each_boresight(primary, secondary, combination, expected):
    rows = simulate(star_tracker_mount_yaw_deg=0, star_tracker_mount_pitch_deg=primary,
                    second_star_tracker_mount_pitch_deg=secondary, attitude_sensor_combination=combination,
                    star_tracker_earth_occlusion_half_fov_deg=5)
    assert all(row["adcs.fusion.source_mode"] == expected for row in rows[1:])


@pytest.mark.parametrize("example", ["subsystem_adcs", "whole_spacecraft"])
def test_numbered_sources_use_their_own_installation(example):
    geometry = dict(second_magnetometer_mount_roll_deg=123, second_imu_mount_pitch_deg=60,
                    second_star_tracker_mount_roll_deg=140)
    baseline = simulate(example, **geometry, fusion_mag_units="first", fusion_star_units="first",
                        fusion_imu_units="first")
    for units in ("second", "both"):
        rotated = simulate(example, **geometry, fusion_mag_units=units, fusion_star_units=units,
                           fusion_imu_units=units)
        for field in ("estimated_mrp_BN", "estimated_omega_BN_B"):
            for axis in "xyz":
                key = f"adcs.fusion.{field}_{axis}"
                np.testing.assert_allclose([r[key] for r in rotated[1:]],
                                           [r[key] for r in baseline[1:]], atol=1e-10, rtol=0)


def test_second_magnetometer_bias_only_affects_selected_measurements():
    options = dict(attitude_sensor_combination="earth_magnetic", second_magnetometer_mount_pitch_deg=-45)
    results = {}
    for units in ("first", "second", "both"):
        for bias in (0., 3e-6):
            row = simulate(**options, fusion_mag_units=units, second_magnetometer_bias_tesla_z=bias)[1]
            results[units, bias] = np.array([row["adcs.fusion.estimated_mrp_BN_"+a] for a in "xyz"])
    differences = [np.linalg.norm(results[u, 0.] - results[u, 3e-6]) for u in ("first","both","second")]
    assert differences[0] == 0 < differences[1] < differences[2]


@pytest.mark.parametrize("example", ["subsystem_adcs", "whole_spacecraft"])
def test_css_scalar_aiding_uses_only_lit_selected_units(example):
    from Basilisk.utilities import RigidBodyKinematics as kin
    geometry = dict(sun_sensor_normal_b_x=.8, sun_sensor_normal_b_y=.6, sun_sensor_normal_b_z=0,
                    second_sun_sensor_normal_b_x=.6, second_sun_sensor_normal_b_y=0, second_sun_sensor_normal_b_z=.8)
    def measure(selection):
        rows = simulate(example, **geometry, fusion_css_units=selection, attitude_sensor_combination="star",
                        star_tracker_noise_std_arcsec=500, fusion_star_units="first")[1:]
        errors = []
        for row in rows:
            est = kin.MRP2C([row["adcs.fusion.estimated_mrp_BN_"+a] for a in "xyz"])
            truth = kin.MRP2C([row["attitude.truth.mrp_BN_"+a] for a in "xyz"])
            errors.append(np.arccos(np.clip((np.trace(est @ truth.T)-1)/2, -1, 1)))
            direction = [row["adcs.fusion.css_sun_direction_b_" + axis] for axis in "xyz"]
            if row["adcs.fusion.css_used_mask"]:
                assert np.linalg.norm(direction) == pytest.approx(1)
            else:
                assert direction == [None, None, None]
        return np.mean(errors), {r["adcs.fusion.css_used_mask"] for r in rows}
    baseline, _ = measure("off")
    for units, mask in (("first", 1), ("second", 2), ("both", 3)):
        error, used = measure(units)
        assert error < baseline and used == {mask}
    geometry.update(second_sun_sensor_normal_b_x=-.6)
    assert measure("both")[1] == {1}
