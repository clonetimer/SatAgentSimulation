"""Parameter identification uses the native virtual test article, without a running HTTP server."""
import pytest

from sat_sim.interactive import twin
from sat_sim.interactive.twin_fit import GROUPS, PARAMS, OnlineFit, SOC, ENERGY


@pytest.mark.parametrize("group", GROUPS)
def test_native_parameter_fit(group):
    pytest.importorskip("Basilisk")
    physical = dict(battery_capacity_wh=130, solar_efficiency=.23, payload_specific_heat_j_kg_k=800,
                    solar_panel_structure_conductance_w_k=4, rw_viscous_friction_nms=.00005, controller_k=4.5)
    expected = {PARAMS[k][0]: physical[PARAMS[k][0]] for k in GROUPS[group]}
    cfg = twin.Design(name=group, duration=6, physical=expected, simulation={}, fit_group=group)
    fit = OnlineFit(cfg, lambda c: twin.engine("candidate", c, 6))
    left = twin.engine("physical", cfg.physical, 6)
    right = twin.engine("nominal", cfg.simulation, 6)
    try:
        for i in range(1, 12):
            for p, b in zip(left.advance_to(i*.5), right.advance_to(i*.5), strict=True):
                t = p["time_s"]
                pair = dict(t=t, physical=twin.project(p), baseline=twin.project(b), simulation=twin.project(b))
                fit.update(pair, rollback=i == 11)
                report = pair["calibration"]
                if t < 4:
                    assert pair["simulation"] == pair["baseline"]
                elif i < 11:
                    assert report["confirmed_s"] == 4
                    assert report["validation_frames"] == 3
                    assert report["confidence"] > .99
                    assert report["applied"] == pytest.approx(expected, rel=.0001)
                    assert fit.score(pair["simulation"], p) < fit.score(b, p)*1.e-6
                else:
                    assert report["phase"] == "manual"
                    assert report["rollback_s"] == 5.5
                    assert pair["simulation"] == pair["baseline"]
    finally:
        fit.close()
        left.abort()
        right.abort()


class Battery:
    def __init__(self, cfg):
        self.capacity = cfg.battery_capacity_wh

    def advance_to(self, t):
        return [dict(time_s=t, **{SOC: .5+t/self.capacity})]

    def abort(self):
        pass


@pytest.mark.parametrize("case,phase", [("flat","unavailable"),("poor","rejected"),("drift","automatic")])
def test_no_excitation_validation_and_rollback(case, phase):
    cfg = twin.Design(name=case, duration=7, physical={}, simulation={}, fit_group="capacity")
    fit = OnlineFit(cfg, Battery)
    for i in range(13):
        t = i*.5
        baseline = {SOC: .5+t/160}
        obs = {SOC: .5+t/120, ENERGY: 60+t}
        if case == "flat":
            obs = {SOC: .5, ENERGY: 60}
        elif (case == "poor" and t > 2) or (case == "drift" and t >= 5):
            obs = baseline.copy()
        pair = dict(t=t, physical=obs, baseline=baseline, simulation=baseline)
        fit.update(pair)
        if case == "drift" and t == 5.5:
            assert pair["calibration"]["phase"] == "active"
    assert pair["calibration"]["phase"] == phase
    assert pair["simulation"] == baseline
    assert fit.trial is None
