"""Check the orbit-transfer command, native state and raw telemetry together."""

import math
from types import SimpleNamespace

import numpy as np
import pytest

from sat_sim.interactive.command_catalog import CommandCatalog, CommandValidationError
from sat_sim.interactive.models import Telecommand
from sat_sim.orbit.medium import EARTH_MU_M3_S2
from sat_sim.orbit.transfer import kepler_state, orbit_basis, perifocal
from sat_sim.orbit.whole_transfer import (
    departure_elements,
    live_plan,
    prepare_navigation,
)


def command(action, **settings):
    return Telecommand(
        command_id="transfer-" + action,
        session_id="test",
        session_revision=1,
        operation="propulsion.transfer.set",
        target="whole_spacecraft",
        parameters=dict(action=action, **settings),
        actor_id="operator",
        actor_role="operator",
        execute_at_sim_time_s=0.5,
    )


ELEMENTS = dict(
    method="lambert",
    flight_time_s=2000.0,
    elements_mode=True,
    target_semi_major_axis_km=7278.137,
    target_eccentricity=0.002,
    target_inclination_deg=0.1,
    target_raan_deg=0.0,
    target_arg_perigee_deg=0.0,
    target_true_anomaly_deg=40.4,
    midcourse=True,
)


@pytest.mark.parametrize(
    "ecc,inc", [(0, 0), (0, 37), (0.014, 0), (0.013, 28), (0.02, 143)]
)
def test_live_departure_elements_preserve_inertial_state(ecc, inc):
    basis = perifocal(orbit_basis(inc, 340), 54)
    r, v, _ = kepler_state(6878137.0, ecc, basis, 249)
    axis, initial = departure_elements(r, v, EARTH_MU_M3_S2)
    apses = perifocal(
        orbit_basis(initial["initial_inclination_deg"], initial["initial_raan_deg"]),
        initial["initial_arg_perigee_deg"],
    )
    p, u, _ = kepler_state(
        axis,
        initial["initial_eccentricity"],
        apses,
        initial["initial_true_anomaly_deg"],
    )
    assert math.dist(p, r) < 1e-6 and math.dist(u, v) < 1e-8


def test_live_contract_and_clock_limits():
    catalog = CommandCatalog.default()
    catalog.validate(command("plan", **ELEMENTS, compensate_j2=True))
    with pytest.raises(CommandValidationError):
        catalog.validate(command("plan", **dict(ELEMENTS, target_eccentricity=1.0)))
    cfg = SimpleNamespace(values={}, step_s=0.5)
    with pytest.raises(ValueError, match="J2"):
        live_plan(
            dict(ELEMENTS, compensate_j2=True), 0.0, cfg, None, None, EARTH_MU_M3_S2
        )
    with pytest.raises(ValueError, match="定轨和两次调姿"):
        prepare_navigation(
            dict(
                departure_s=500.0,
                step_s=0.5,
                midcourse=True,
                flight_time_s=1100.0,
                burns=[dict(end_s=510.0), dict(time_s=1550.0)],
            )
        )


def test_live_elliptical_j2_navigation_and_arrival():
    pytest.importorskip("Basilisk")
    from sat_sim.bsk_engine.unified_native import (
        UnifiedRuntimeConfig,
        WHOLE_UNIFIED_CAPABILITY_ID,
    )
    from sat_sim.interactive.unified_runtime import UnifiedPersistentRuntime

    values = dict(
        propulsion_enabled=True,
        propulsion_transfer_j2=True,
        propulsion_burn_on_time_s=0.0,
        orbit_radius_m=6878137.0,
        eccentricity=0.0,
        inclination_deg=0.0,
        spacecraft_mass_kg=20.0,
        propulsion_initial_propellant_kg=5.0,
        propulsion_tank_capacity_kg=6.0,
        propulsion_thrust_n=50.0,
        propulsion_isp_s=350.0,
        solar_panel_structure_conductance_w_k=4.0,
    )
    rt = UnifiedPersistentRuntime(
        UnifiedRuntimeConfig(
            capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
            step_s=0.5,
            sample_s=0.5,
            duration_s=4000.0,
            adcs_only=False,
            events=(),
            values=values,
        ),
        timeout_s=120.0,
    )
    rt.prepare()
    try:
        assert rt.advance_to(0.5)[-1]["transfer.phase"] == 0
        rt.apply_command(command("plan", **ELEMENTS, compensate_j2=True))
        planned = rt.advance_to(1.0)[-1]
        assert not rt.take_command_rejections()
        assert planned["transfer.phase"] == 8 and planned["transfer.compensate_j2"] == 1
        assert planned["transfer.target_orbit"][:2] == [7278137.0, 0.002]
        assert planned["propulsion.total_thrust_n"] == 0
        # A fresh plan replaces the preview. No pre-compensation forces a
        # measurable midcourse correction in this otherwise nominal case.
        rt.apply_command(command("plan", **ELEMENTS))
        planned = rt.advance_to(1.5)[-1]
        rt.apply_command(command("execute"))
        start = rt.advance_to(2.0)[-1]
        assert not rt.take_command_rejections()
        assert (
            start["transfer.first_start_s"] == planned["transfer.first_start_s"] + 0.5
        )
        assert start["transfer.phase"] == 1 and start["transfer.j2"] == 1
        assert start["transfer.navigation_status"] == 1
        assert start["transfer.reference_m"] != planned["transfer.reference_m"]
        estimate, arrival = start["transfer.estimate_s"], start["transfer.arrival_s"]
        previous = rt.advance_to(estimate)[-1]
        assert previous["transfer.navigation_status"] == 1
        assert previous["transfer.correction_start_s"] == -1
        rows = rt.advance_to(arrival)
        updated, final = rows[0], rows[-1]
        assert updated["transfer.navigation_status"] == 2
        assert 0 <= updated["transfer.navigation_rms_m"] < 1
        assert updated["transfer.reference_m"] != previous["transfer.reference_m"]
        assert any(
            r["propulsion.total_thrust_n"] > 0
            for r in rows
            if updated["transfer.correction_start_s"]
            < r["time_s"]
            < updated["transfer.second_start_s"]
        )
        assert final["transfer.phase"] == 5
        assert final["transfer.position_error_m"] < 2
        assert final["transfer.velocity_error_m_s"] < 0.01
        assert final["transfer.remaining_delta_v_m_s"] < 1e-6
        assert final["propulsion.fuel_mass_kg"] == pytest.approx(
            5 - final["transfer.planned_fuel_kg"], abs=1e-8
        )
        axis, e, *basis = final["transfer.target_orbit"]
        target, _, _ = kepler_state(axis, e, np.reshape(basis, (2, 3)), 40.4, 2000.0)
        r = [final["orbit.position_m_" + k] for k in "xyz"]
        assert math.dist(r, target) == pytest.approx(
            final["transfer.position_error_m"], abs=1e-6
        )
    finally:
        rt.abort()
