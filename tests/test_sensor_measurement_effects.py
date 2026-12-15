"""Sample timing, stochastic response and independent readout validity."""
import math

import numpy as np
import pytest

from sat_sim.adapters.component_source_native_misc import (
    ImuAdapter, MagnetometerAdapter, StarTrackerAdapter, SunSensorAdapter,
)
from sat_sim.interactive.models import Telecommand
from sat_sim.interactive.sampled_component_runtime import SampledComponentRuntime, sampled_fault_target


def spec(adapter, *, seed=9, duration=8., sample=.5, faults=(), degradations=(), **params):
    return {
        "task_type": "component", "capability_id": adapter.capability_id,
        "target": {"level": "component", "name": adapter.target_name,
                   "mode": "fault" if faults else "degradation" if degradations else "nominal"},
        "parameters": params,
        "simulation": {"seed": seed, "duration_s": duration, "sample_s": sample},
        "modifiers": {"faults": list(faults), "degradations": list(degradations)},
    }


def effect(name, start=1., duration=2., **parameters):
    return dict(modifier_type=name, id=name, start_s=start, duration_s=duration, parameters=parameters)


@pytest.mark.parametrize("model,name,field,bias,sigma,settings", [
    (ImuAdapter(), "noise_density_growth", "adcs.imu.gyro_x_rad_s", "adcs.imu.effective_gyro_bias_x_rad_s",
     .1, {"measurement_period_s": .5}),
    (StarTrackerAdapter(), "centroid_noise_growth", "adcs.star_tracker.sigma_x", "adcs.star_tracker.drift_norm",
     math.radians(15./3600.) * 1.01 / 4., {"star_tracker_noise_std_arcsec": 10.}),
])
def test_zero_mean_spectral_and_seed_checks(model, name, field, bias, sigma, settings):
    def run(seed, degraded=True):
        window = effect(name, .5, 2047.5, loss_fraction=.5)
        rows = model.run(spec(model, seed=seed, duration=2048.5, **settings,
                              degradations=[window] if degraded else [])).trace_rows
        assert all(row[bias] == 0. for row in rows)
        assert not rows[-1]["event.active_degradation_ids"]
        return np.array([r[field] - .1 for r in rows])

    samples = []
    for seed in (4, 28, 731):
        values = run(seed)
        assert np.array_equal(values, run(seed))
        baseline = run(seed, False)
        assert np.array_equal(values[[0, -1]], baseline[[0, -1]])
        x = values[1:-1] / sigma
        assert np.std(x) == pytest.approx(1., abs=.06)
        assert np.std(x) > np.std(baseline / sigma)
        assert abs(np.mean(x)) < .06
        assert abs(np.corrcoef(x[:-1], x[1:])[0, 1]) < .07
        spectrum = abs(np.fft.rfft(x)[1:])**2
        low, high = np.array_split(spectrum, 2)
        assert .8 < low.mean() / high.mean() < 1.2
        samples.append(x)
    assert np.max(abs(np.corrcoef(samples) - np.eye(3))) < .07


@pytest.mark.parametrize("model,name,field,params", [
    (ImuAdapter(), "noise_density_growth", "adcs.imu.gyro_x_rad_s",
     dict(measurement_period_s=.25, measurement_delay_s=.5)),
    (StarTrackerAdapter(), "centroid_noise_growth", "adcs.star_tracker.sigma_x",
     dict(frame_period_s=.25, exposure_time_s=.1, output_delay_s=.25)),
    (MagnetometerAdapter(), "bias_drift", "adcs.magnetometer.field_x_t", dict(noise_std_t=1.e-7)),
    (SunSensorAdapter(), "bias_drift", "adcs.sun_sensor.direction_y", {}),
])
@pytest.mark.parametrize("continuous", [False, True])
def test_seeded_samples_and_event_times_match_persistent_runtime(model, name, field, params, continuous):
    task = spec(model, **params, degradations=[effect(name, loss_fraction=.25)])
    expected = model.run(task).trace_rows
    rt = SampledComponentRuntime(model.capability_id, task, params, 8., .5, continuous)
    rt.prepare()
    try:
        rows = [r for i in range(1, 9) for r in rt.advance_to(i)]
        for row, offline in zip(rows, expected, strict=True):
            assert row.get(field) == offline.get(field)
            time = row.get(f"adcs.{model.target_name}.measurement_time_s", row["time_s"])
            active = time is not None and 1. <= time <= 3.
            assert row["event.active_degradation_ids"] == offline["event.active_degradation_ids"] == ([name] if active else [])
    finally:
        rt.abort()


@pytest.mark.parametrize("model,name,params,valid", [
    (ImuAdapter(), "axis_dropout", dict(measurement_period_s=1., measurement_delay_s=1.), "adcs.imu.gyro_x_valid"),
    (StarTrackerAdapter(), "dropout", dict(frame_period_s=1., output_delay_s=1.), "adcs.star_tracker.valid"),
])
def test_fault_after_capture_does_not_change_in_flight_sample_or_miss_next(model, name, params, valid):
    rt = SampledComponentRuntime(model.capability_id, {}, params, 8., .5, False)
    rt.prepare()
    try:
        rt.advance_to(1.)
        target = sampled_fault_target(model.capability_id)
        rt.apply_command(Telecommand(command_id="check", session_id="sensor", session_revision=1,
                                     operation=target + ".temporary.fault.inject", target=target,
                                     actor_id="test", actor_role="fault_operator", execute_at_sim_time_s=1.,
                                     parameters={"effect": name, "duration_s": 1.25}))
        assert rt.advance_to(2.)[-1][valid]
        during = rt.advance_to(3.)[-1]
        assert not during[valid]
        assert during["event.active_fault_ids"] == ["interactive:check"]
        assert rt.advance_to(4.)[-1][valid]
    finally:
        rt.abort()


def test_star_exposure_blinding_is_different_from_output_dropout_and_drift():
    model = StarTrackerAdapter()
    task = spec(model, frame_period_s=1., exposure_time_s=.5, output_delay_s=.5,
                faults=[effect("blinding", .1, .2), effect("dropout", 1.1, .2), effect("dropout", 2.4, .2)],
                degradations=[effect("boresight_drift", .65, .5, loss_fraction=.5)])
    rows = model.run(task).trace_rows
    assert rows[2]["event.active_fault_ids"] == ["blinding"]
    assert rows[2]["adcs.star_tracker.blinded"] and not rows[2]["adcs.star_tracker.dropped"]
    assert rows[4]["adcs.star_tracker.valid"]
    assert rows[6]["adcs.star_tracker.dropped"] and rows[6]["adcs.star_tracker.sigma_x"] is None
    assert rows[8]["adcs.star_tracker.valid"]
    assert rows[2]["adcs.star_tracker.drift_norm"] == 0.
    assert rows[4]["adcs.star_tracker.drift_norm"] == rows[-1]["adcs.star_tracker.drift_norm"] == pytest.approx(.0025)


def test_magnetometer_axis_dropout_is_distinct_from_saturation_and_real_zero():
    model = MagnetometerAdapter()
    rows = model.run(spec(model, faults=[
        effect("axis_dropout", axis_index=1), effect("saturation", 3., 1.)])).trace_rows
    assert rows[0]["adcs.magnetometer.field_y_t"] == rows[2]["adcs.magnetometer.field_y_t"] == 0.
    assert rows[0]["adcs.magnetometer.field_y_valid"]
    assert not rows[2]["adcs.magnetometer.field_y_valid"]
    assert rows[6]["adcs.magnetometer.field_y_valid"] and rows[6]["adcs.magnetometer.field_x_at_limit"]
    assert not rows[8]["adcs.magnetometer.field_x_at_limit"]


def test_sun_bias_cannot_create_light_and_does_not_change_intensity():
    model = SunSensorAdapter()
    for sun in ([1., .5, 0.], [0., 0., 0.]):
        rows = model.run(spec(model, sun_direction_b=sun,
                              degradations=[effect("bias_drift", loss_fraction=.5)])).trace_rows
        assert rows[2]["adcs.sun_sensor.intensity"] == rows[0]["adcs.sun_sensor.intensity"]
        if not sun[0]:
            assert not rows[2]["adcs.sun_sensor.valid"]
            continue
        assert rows[2]["adcs.sun_sensor.direction_y"] > rows[0]["adcs.sun_sensor.direction_y"]
        assert rows[-1]["adcs.sun_sensor.direction_y"] == rows[0]["adcs.sun_sensor.direction_y"]
