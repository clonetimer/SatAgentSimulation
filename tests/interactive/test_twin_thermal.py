import pytest

from sat_sim.interactive import twin
from sat_sim.interactive.twin_thermal import (
    CAPACITY, LINK, NET, FLOW, TEMP, PANEL, STRUCTURE, DELTA, DT,
    ThermalFit, ThermalProfile,
)


def design(mode):
    return twin.Design(name="热控时变", duration=12,
        physical=dict(payload_specific_heat_j_kg_k=800, solar_panel_structure_conductance_w_k=3),
        simulation={}, thermal_tracking=mode,
        thermal_ramp=dict(start_s=4, end_s=10, capacity_j_k=3000, conductance_w_k=4.5))


def test_observations_exclude_truth_and_hold_when_unexcited():
    fit = ThermalFit(design("continuous"), None)
    for i in range(4):
        fit.observe(i*.5, {CAPACITY: 999, LINK: 11, NET: 20, DT: .1, DELTA: 2/(2100+20*i),
                           FLOW: 10*(2+.1*i), PANEL: 300, STRUCTURE: 290}, {})
    expected = {"capacity_j_k":2180, "conductance_w_k":2.4}
    assert fit.proposal == pytest.approx(expected)
    fit.observe(2, {DELTA:0, PANEL:295, STRUCTURE:295}, {})
    assert all(not w for w in fit.windows)
    assert fit.proposal == pytest.approx(expected)


@pytest.mark.parametrize("mode", ["off", "once", "continuous", "auto"])
def test_native_thermal_calibration_and_rollback(mode):
    pytest.importorskip("Basilisk")
    cfg = design("once" if mode=="auto" else mode)
    if mode=="auto":
        cfg.physical.payload_specific_heat_j_kg_k = 600
        cfg.physical.solar_panel_structure_conductance_w_k = 1
        cfg.thermal_ramp.capacity_j_k = 1800
        cfg.thermal_ramp.conductance_w_k = 5
    def runtime(domain, profile):
        return twin.engine("thermaltrial", domain, cfg.duration, profile)
    fit = ThermalFit(cfg, runtime)
    physical = runtime(cfg.physical, ThermalProfile(cfg.physical, cfg.thermal_ramp))
    baseline = runtime(cfg.simulation, ThermalProfile(cfg.simulation))
    previous = None
    try:
        for i in range(1,25):
            for p,b in zip(physical.advance_to(i*.5), baseline.advance_to(i*.5), strict=True):
                t = p["time_s"]
                pair = dict(t=t, baseline=twin.project(b), simulation=twin.project(b), physical=twin.project(p))
                fit.update(pair, rollback=mode=="continuous" and t==12)
                out, log = pair["simulation"], pair["calibration"]
                for r in (p, b, out):
                    assert r[NET]*r[DT] == pytest.approx(r[CAPACITY]*r[DELTA], abs=1e-8)
                    assert r[FLOW] == pytest.approx(r[LINK]*(r[PANEL]-r[STRUCTURE]), abs=1e-8)
                assert log["error_temp_c"] == pytest.approx(out[TEMP]-p[TEMP])
                if mode!="auto":
                    span = min(6,max(t-4,0))
                    assert p[CAPACITY]==pytest.approx(2400+100*span)
                    assert p[LINK]==pytest.approx(3+.25*span)
                if mode=="off" or t<4 or log["rollback_s"] is not None:
                    assert out==pair["baseline"]
                elif mode=="once":
                    assert out[CAPACITY]==pytest.approx(2400)
                    assert out[LINK]==pytest.approx(3)
                elif mode=="continuous":
                    assert out[CAPACITY]==pytest.approx(previous["estimate"]["capacity_j_k"])
                    assert out[LINK]==pytest.approx(previous["estimate"]["conductance_w_k"])
                    if 6<=t<=10:
                        assert out[CAPACITY]==pytest.approx(p[CAPACITY])
                        assert out[LINK]==pytest.approx(p[LINK])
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
    for patch in (dict(thermal_ramp=None), dict(power_tracking="once"),
                  dict(duration=8), dict(fit_group="thermal"), dict(calibrate_heater=True)):
        cfg = design("continuous").model_copy(update=patch)
        with pytest.raises(HTTPException) as err:
            store.save(cfg)
        assert err.value.status_code == 422
    assert not store.tasks()


def test_profile_free_runtime_does_not_schedule_tracking():
    pytest.importorskip("Basilisk")
    runtime = twin.engine("unmodified", twin.Domain(), 6)
    try:
        assert runtime.config.twin_thermal_profile is None
        for row in runtime.advance_to(.5):
            assert CAPACITY not in row and LINK not in row and FLOW not in row
    finally:
        runtime.abort()
