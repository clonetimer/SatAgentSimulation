import pytest

from sat_sim.interactive import twin
from sat_sim.interactive.twin_attitude import (
    C, K, ANGLE, SPEED, MOTOR, DRAG, SIGMA, REQUEST, ZERO, measured,
    AttitudeFit, AttitudeProfile,
)


def design(mode):
    return twin.Design(name="姿控时变", duration=12,
        physical=dict(rw_viscous_friction_nms=.00005, controller_k=4.5),
        simulation={}, attitude_tracking=mode,
        attitude_ramp=dict(start_s=4, end_s=10, rw_viscous_friction_nms=.00014, controller_k=6))


def test_observations_exclude_truth_and_hold_when_unexcited():
    fit = AttitudeFit(design("continuous"), None)
    row = dict.fromkeys(SPEED+DRAG+SIGMA+REQUEST+ZERO, 0.)
    for i in range(4):
        row[SPEED[1]], row[DRAG[1]] = -10., .001+i*.0001
        row[SIGMA[2]], row[ZERO[2]], row[REQUEST[2]] = .01, .3, .3-.01*(2+i)
        fit.observe(i*.5, row, {})
    expected = {"rw_viscous_friction_nms":.00014, "controller_k":6}
    assert fit.proposal == pytest.approx(expected)
    row[SPEED[1]] = row[SIGMA[2]] = 0.
    fit.observe(2, row, {})
    assert all(not w for w in fit.windows)
    assert fit.proposal == pytest.approx(expected)


@pytest.mark.parametrize("mode", ["off", "once", "continuous", "auto"])
def test_native_attitude_calibration_and_rollback(mode):
    pytest.importorskip("Basilisk")
    cfg = design("once" if mode=="auto" else mode)
    if mode=="auto":
        cfg.simulation.rw_viscous_friction_nms = .00009
        cfg.physical.controller_k = cfg.attitude_ramp.controller_k = 3.5

    def runtime(domain, profile):
        return twin.engine("attitudetrial", domain, cfg.duration, profile)
    fit = AttitudeFit(cfg, runtime)
    physical = runtime(cfg.physical, AttitudeProfile(cfg.physical, cfg.attitude_ramp))
    baseline = runtime(cfg.simulation, AttitudeProfile(cfg.simulation))
    previous = None
    try:
        for i in range(1,25):
            for p,b in zip(physical.advance_to(i*.5), baseline.advance_to(i*.5), strict=True):
                t = p["time_s"]
                pair = dict(t=t, baseline=twin.project(b), simulation=twin.project(b), physical=twin.project(p))
                fit.update(pair, rollback=mode=="continuous" and t==12)
                out, log = pair["simulation"], pair["calibration"]
                for r in (p, b, out):
                    assert measured(r) == pytest.approx((r[C],r[K]),abs=1e-9)
                    assert all(k in r for k in MOTOR)
                assert log["error_deg"] == pytest.approx(out[ANGLE]-p[ANGLE])
                span = min(6,max(t-4,0))
                assert p[C] == pytest.approx(.00005+.000015*span)
                if mode!="auto":
                    assert p[K] == pytest.approx(4.5+.25*span)
                if mode=="off" or t<4 or log["rollback_s"] is not None:
                    assert out==pair["baseline"]
                elif mode=="once":
                    assert out[C]==pytest.approx(.00005)
                    assert out[K]==pytest.approx(4.5)
                elif mode=="continuous":
                    assert out[C]==pytest.approx(previous["estimate"]["rw_viscous_friction_nms"])
                    assert out[K]==pytest.approx(previous["estimate"]["controller_k"])
                    if 6<=t<=10:
                        assert out[C]==pytest.approx(p[C])
                        assert out[K]==pytest.approx(p[K])
                        assert log["confidence"]>.9
                previous = log
        if mode=="auto":
            assert log["phase"]=="automatic" and log["bad_frames"]==3
        if mode=="continuous":
            assert log["phase"]=="manual" and log["rollback_s"]==12
    finally:
        fit.close()
        physical.abort()
        baseline.abort()


def test_profile_and_mode_validation(tmp_path):
    from fastapi import HTTPException

    store = twin.TwinStore(tmp_path)
    for patch in (dict(attitude_ramp=None), dict(power_tracking="once"),
                  dict(duration=8), dict(fit_group="attitude"), dict(calibrate_heater=True)):
        cfg = design("continuous").model_copy(update=patch)
        with pytest.raises(HTTPException) as err:
            store.save(cfg)
        assert err.value.status_code == 422
    assert not store.tasks()


def test_profile_free_runtime_does_not_schedule_tracking():
    pytest.importorskip("Basilisk")
    runtime = twin.engine("unmodified", twin.Domain(), 6)
    try:
        assert runtime.config.twin_attitude_profile is None
        for row in runtime.advance_to(.5):
            assert C not in row and K not in row and ZERO[0] not in row
    finally:
        runtime.abort()
