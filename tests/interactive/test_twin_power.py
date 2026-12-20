import pytest

from sat_sim.interactive import twin
from sat_sim.interactive.twin_power import CAP, EFF, SOC, ENERGY, SUN, PowerFit, PowerProfile


def design(mode):
    return twin.Design(name="电源跟踪", duration=12, physical={"battery_capacity_wh":150,"solar_efficiency":.26},
                       simulation={}, power_tracking=mode,
                       ramp=dict(start_s=4, end_s=10, capacity_wh=135, efficiency=.23))


def test_observations_do_not_read_physical_setpoints():
    fit = PowerFit(design("continuous"), None)
    for i in range(4):
        fit.observe(i*.5, {ENERGY:(155-i)*.6, SOC:.6, SUN:250-i, CAP:999, EFF:.99}, {SUN:280})
    assert fit.proposal == pytest.approx({"battery_capacity_wh":151, "solar_efficiency":.246})
    fit.observe(2, {SOC:0, SUN:0}, {SUN:0})
    assert all(not w for w in fit.windows)
    assert fit.proposal["solar_efficiency"] == pytest.approx(.246)


@pytest.mark.parametrize("mode", ["off", "once", "continuous"])
def test_power_native_tracking(mode):
    pytest.importorskip("Basilisk")
    cfg = design(mode)
    def runtime(domain, profile):
        return twin.engine("candidate", domain, cfg.duration, profile)
    fit = PowerFit(cfg, runtime)
    source = twin.engine("source", cfg.physical, cfg.duration, PowerProfile(cfg.physical, cfg.ramp))
    nominal = twin.engine("nominal", cfg.simulation, cfg.duration, PowerProfile(cfg.simulation))
    try:
        for i in range(1,25):
            for l,r in zip(source.advance_to(i*.5), nominal.advance_to(i*.5), strict=True):
                t = l["time_s"]
                elapsed = min(6, max(0, t-4))
                assert l[CAP] == pytest.approx(150-2.5*elapsed)
                assert l[EFF] == pytest.approx(.26-.005*elapsed)
                assert l[ENERGY] == pytest.approx(l[CAP]*l[SOC])
                assert l[SUN]/r[SUN] == pytest.approx(l[EFF]/.28, rel=1e-4)
                pair = dict(t=t, baseline=twin.project(r), simulation=twin.project(r), physical=twin.project(l))
                fit.update(pair, rollback=t==12 and mode=="continuous")
                out = pair["simulation"]
                log = pair["calibration"]
                assert log["error_wh"] == pytest.approx(out[CAP]-l[CAP])
                if mode=="off" or t<4 or t==12 and mode=="continuous":
                    assert out==pair["baseline"]
                elif mode=="once":
                    assert out[CAP]==pytest.approx(150)
                    assert out[EFF]==pytest.approx(.26)
                elif 6<=t<=10:
                    assert out[CAP]==pytest.approx(l[CAP])
                    assert out[EFF]==pytest.approx(l[EFF])
                    assert out[SUN]==pytest.approx(l[SUN], rel=1e-4)
                    assert log["confidence"]>.7
                elif t==4.5:
                    assert out[CAP]==pytest.approx(150)  # no look-ahead
        if mode=="continuous":
            assert log["phase"]=="manual"
    finally:
        fit.close()
        source.abort()
        nominal.abort()
