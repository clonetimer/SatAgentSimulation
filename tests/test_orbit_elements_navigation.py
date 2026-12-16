"""Regression checks independent of the browser and the native dynamics clock."""

import math

import numpy as np
import pytest
from scipy.integrate import solve_ivp

from sat_sim.orbit.transfer import (
    kepler_state,
    orbit_basis,
    perifocal,
    EARTH_MU_M3_S2,
    EARTH_RADIUS_M,
)
from sat_sim.orbit.navigation import fit_arc
from sat_sim.orbit.finite_transfer import integrate, finite_transfer
from sat_sim.orbit.transfer import run_transfer
from sat_sim.orbit.transfer_engine import Engine


def test_ellipse_epoch_and_reverse_coast():
    a = 7100000.0
    basis = perifocal(orbit_basis(63.0, 125.0), 50.0)
    r, v, _ = kepler_state(a, 0.045, basis, 342.0)

    def rhs(t, y):
        return np.r_[y[3:], -EARTH_MU_M3_S2 * y[:3] / np.linalg.norm(y[:3]) ** 3]

    for t in [-480.0, 2000.0]:
        expected = solve_ivp(
            rhs, (0, t), np.r_[r, v], method="DOP853", rtol=1e-12, atol=1e-12
        ).y[:, -1]
        p, w, _ = kepler_state(a, 0.045, basis, 342.0, t)
        assert math.dist(expected[:3], p) < 0.001
        assert math.dist(expected[3:], w) < 1e-6
    with pytest.raises(ValueError, match="近地点"):
        kepler_state(EARTH_RADIUS_M + 500000.0, 0.1, basis, 0.0)


@pytest.mark.parametrize("j2", [False, True])
def test_position_only_fit_uses_last_observation_epoch(j2):
    times = np.arange(960.0, 981.0, 5.0)
    y = np.array([6900000.0, 300000.0, 100000.0, -500.0, 7200.0, 1820.0, 25.0])
    truth, _ = integrate(y, times[0], times[-1], np.zeros(3), 0.0, times, j2=j2)
    samples = list(zip(times, truth[:, :3]))
    state, rms = fit_arc(samples, j2)
    assert rms < 1e-4
    assert math.dist(state[3:], truth[-1, 3:6]) < 1e-5
    with pytest.raises(ValueError):
        fit_arc(samples[:-1], j2)


def test_corrector_accounts_for_preburn_coast():
    engine = Engine(
        spacecraft_mass_kg=20.0,
        propulsion_thrust_n=50.0,
        propulsion_isp_s=350.0,
        propulsion_initial_propellant_kg=5.0,
        propulsion_tank_capacity_kg=6.0,
    )
    ideal = run_transfer("hohmann", 500000.0, 900000.0)
    ideal["plan"].update(j2=True, compensate_j2=True)
    p = finite_transfer(ideal, engine, preview=True, command_step=1.0)["plan"]
    assert math.dist(p["initial_position_m"], p["predicted_departure_state"][:3]) > 100
    assert p["correction_residual_m"] < 0.001
    assert 1.50 < p["propellant_used_kg"] < 1.51
