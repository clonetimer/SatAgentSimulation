import math

import pytest

from sat_sim.orbit.medium import EARTH_MU_M3_S2, EARTH_RADIUS_M
from sat_sim.orbit.osculating import osculating_orbit_fields


def _orbit_at_periapsis(radius_m, speed_m_s, inclination_deg=0):
    angle = math.radians(inclination_deg)
    return osculating_orbit_fields(
        (radius_m, 0, 0), (0, speed_m_s * math.cos(angle), speed_m_s * math.sin(angle)),
        mu_m3_s2=EARTH_MU_M3_S2, reference_radius_m=EARTH_RADIUS_M,
    )


def test_recovers_a_retrograde_ellipse_from_one_perigee_frame():
    a, e, inclination = 7.8e6, .1, 120.
    r = a * (1 - e)
    speed = math.sqrt(EARTH_MU_M3_S2 * (2 / r - 1 / a))
    fields = _orbit_at_periapsis(r, speed, inclination)
    assert fields["orbit.speed_m_s"] == pytest.approx(speed)
    assert fields["orbit.semi_major_axis_m"] == pytest.approx(a)
    assert fields["orbit.eccentricity"] == pytest.approx(e)
    assert fields["orbit.perigee_altitude_m"] == pytest.approx(r - EARTH_RADIUS_M)
    assert fields["orbit.apogee_altitude_m"] == pytest.approx(a * (1 + e) - EARTH_RADIUS_M)
    assert fields["orbit.inclination_deg"] == pytest.approx(inclination)


def test_circular_equatorial_orbit_keeps_defined_fields():
    r = 7e6
    fields = _orbit_at_periapsis(r, math.sqrt(EARTH_MU_M3_S2 / r))
    assert fields["orbit.semi_major_axis_m"] == pytest.approx(r)
    assert fields["orbit.eccentricity"] == pytest.approx(0.0, abs=1e-14)
    assert fields["orbit.perigee_altitude_m"] == pytest.approx(r - EARTH_RADIUS_M)
    assert fields["orbit.apogee_altitude_m"] == pytest.approx(r - EARTH_RADIUS_M)
    assert fields["orbit.inclination_deg"] == 0


@pytest.mark.parametrize("escape_factor", [2, 3])
def test_unbounded_orbits_mark_apogee_undefined(escape_factor):
    radius = 7e6
    fields = _orbit_at_periapsis(radius, math.sqrt(escape_factor * EARTH_MU_M3_S2 / radius))
    assert fields["orbit.eccentricity"] == pytest.approx(escape_factor - 1)
    assert fields["orbit.perigee_altitude_m"] == pytest.approx(radius - EARTH_RADIUS_M)
    assert fields["orbit.apogee_altitude_m"] is None
    if escape_factor == 2:
        assert fields["orbit.semi_major_axis_m"] is None
    else:
        assert fields["orbit.semi_major_axis_m"] == pytest.approx(-radius)


def test_radial_motion_has_inertial_speed_but_no_orbital_plane():
    fields = osculating_orbit_fields(
        (7e6, 0, 0), (10, 0, 0), mu_m3_s2=EARTH_MU_M3_S2, reference_radius_m=EARTH_RADIUS_M,
    )
    assert fields["orbit.speed_m_s"] == 10
    assert all(value is None for key, value in fields.items() if key != "orbit.speed_m_s")
