import pytest
from fastapi import HTTPException

from sat_sim.interactive import twin
from sat_sim.interactive.twin_attitude import SPEED, DRAG, REQUEST, SIGMA, ZERO
from sat_sim.interactive.twin_wheels import (
    CHANNELS, EARLY, KEYS, RATE, WheelFit, WheelProfile, measured,
)

START = (.00005, .0004, .00004, .0006, .00003, .0002, 4.5, 32.)
END = (.00014, .0016, .0001, .0014, .00006, .0006, 6., 36.)


def design(mode):
    return twin.Design(
        name="逐轮辨识", duration=12, wheel_tracking=mode,
        physical=dict(zip(KEYS, START)), simulation={},
        wheel_ramp=dict(start_s=4, end_s=10, **dict(zip(KEYS, END))),
    )


def test_independent_measurements_without_parameter_truth():
    row = dict(zip(SIGMA, (.01, 0, 0)))
    row.update(zip(RATE, (0, .01, 0)))
    row.update(zip(ZERO, (.1, .2, .3)))
    row.update(zip(REQUEST, (.055, -.12, .3)))
    for i, sign in enumerate((1,-1,1)):
        c, f = START[2*i:2*i+2]
        row[EARLY[2*i]] = 2*sign
        row[EARLY[2*i+1]] = -(2*c+f)*sign
        row[SPEED[i]] = 3*sign
        row[DRAG[i]] = -(3*c+f)*sign
    assert measured(row) == pytest.approx(START)
    fit = WheelFit(design("continuous"), None)
    for i in range(4):
        fit.observe(i*.5, row, {})
    fit.phase = "active"
    row[SPEED[0]] = 2
    row[SPEED[2]] = -3
    row.update(zip(RATE, (.02, 0, 0)))
    assert measured(row)[:2] == [None,None]
    assert measured(row)[2:4] == pytest.approx(START[2:4])
    assert measured(row)[4:] == [None]*4
    fit.observe(2., row, {})
    assert fit.proposal == pytest.approx(dict(zip(KEYS,START)))
    assert [len(w) for w in fit.windows] == [0,0,4,4,0,0,0,0]


@pytest.mark.parametrize("mode", ["off","once","continuous","auto"])
def test_native_wheels(mode):
    pytest.importorskip("Basilisk")
    cfg = design("once" if mode=="auto" else mode)
    if mode=="auto":
        cfg.simulation = twin.Domain(**dict(zip(KEYS,[(x+y)/2 for x,y in zip(START, END)])))

    def runtime(domain, profile):
        return twin.engine("wheeltrial", domain, cfg.duration, profile)

    fit = WheelFit(cfg, runtime)
    physical = runtime(cfg.physical, WheelProfile(cfg.physical, cfg.wheel_ramp))
    baseline = runtime(cfg.simulation, WheelProfile(cfg.simulation))
    try:
        for i in range(1,25):
            for p,b in zip(physical.advance_to(i*.5),baseline.advance_to(i*.5),strict=True):
                t = p["time_s"]
                pair = dict(t=t, baseline=twin.project(b), simulation=twin.project(b), physical=twin.project(p))
                fit.update(pair, rollback=mode=="continuous" and t==12)
                out, log = pair["simulation"], pair["calibration"]
                w = min(1,max(0,(t-4)/6))
                expected = [x+(y-x)*w for x,y in zip(START,END)]
                assert [p[c] for c in CHANNELS] == pytest.approx(expected)
                if t:
                    assert measured(p) == pytest.approx(expected,abs=1e-8)
                if mode=="off" or t<4 or log["rollback_s"] is not None:
                    assert out==pair["baseline"]
                elif mode=="once":
                    assert [out[c] for c in CHANNELS] == pytest.approx(START)
                elif mode=="continuous":
                    assert [out[c] for c in CHANNELS] == pytest.approx([prev[k] for k in KEYS])
                    if 6<=t<=10:
                        assert [out[c] for c in CHANNELS] == pytest.approx(expected)
                        assert log["confidence"]>.85
                prev = log["estimate"]
        if mode=="auto":
            assert log["phase"]=="automatic" and log["bad_frames"]==3
        if mode=="continuous":
            assert log["phase"]=="manual"
    finally:
        fit.close()
        physical.abort()
        baseline.abort()


def test_invalid_design(tmp_path):
    store = twin.TwinStore(tmp_path)
    for patch in (dict(wheel_ramp=None),dict(attitude_tracking="once"),dict(duration=8),
                  dict(fit_group="joint"),dict(power_tracking="off"),dict(calibrate_heater=True)):
        with pytest.raises(HTTPException) as err:
            store.save(design("continuous").model_copy(update=patch))
        assert err.value.status_code==422
    assert not store.tasks()


def test_first_handoff_preserves_published_wheel_history():
    pytest.importorskip("Basilisk")
    cfg = design("continuous")
    cfg.on_demand = cfg.continuous_handoff = True

    def start(domain, profile):
        return twin.engine("handoff", domain, cfg.duration, profile)

    fit = WheelFit(cfg, start)
    physical = start(cfg.physical, WheelProfile(cfg.physical, cfg.wheel_ramp))
    baseline = start(cfg.simulation, WheelProfile(cfg.simulation))
    profile = WheelProfile(cfg.simulation)
    reference = start(cfg.simulation, profile)
    try:
        for i in range(1, 11):
            for p, b in zip(physical.advance_to(i*.5), baseline.advance_to(i*.5), strict=True):
                t = p["time_s"]
                pair = dict(t=t, baseline=twin.project(b), simulation=twin.project(b), physical=twin.project(p))
                fit.update(pair)
                if not t:
                    continue
                if fit.confirmed is not None:
                    profile.values = tuple(previous[k] for k in KEYS)
                expected = list(reference.advance_to(t))[-1]
                for key in (*SPEED, *DRAG, *SIGMA, *CHANNELS):
                    assert pair["simulation"][key] == pytest.approx(expected[key], abs=1e-12)
                previous = pair["calibration"]["estimate"]
        assert fit.confirmed == 4
    finally:
        fit.close()
        for runtime in (physical, baseline, reference):
            runtime.abort()


def test_transfer_with_radio_fault_requires_radio_pass(tmp_path):
    cfg = design("continuous")
    cfg.on_demand = True
    cfg.duration = 65
    for domain in (cfg.physical, cfg.simulation):
        domain.short_transfer = True
        domain.propellant_kg = 1
        domain.dual_queue = domain.ack_queue = domain.radio_pass = True
        domain.comm_events = twin.Domain(comm_events=[dict(kind="outage", start=9, duration=4)]).comm_events
    store = twin.TwinStore(tmp_path)
    store.save(cfg)
    cfg.simulation.radio_pass = False
    with pytest.raises(HTTPException) as exc:
        store.save(cfg)
    assert exc.value.status_code == 422
