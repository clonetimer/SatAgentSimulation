import math

import pytest

from sat_sim.orbit.transfer_lambert import lambert_velocity_pair


pytest.importorskip("Basilisk.fswAlgorithms.lambertSolver")

MU_EARTH = 3.986004418e14


@pytest.mark.parametrize("fraction", [.25, .75])
def test_basilisk_lambert_returns_prograde_circular_velocities(fraction):
    radius = 7_000_000.0
    rate = math.sqrt(MU_EARTH / radius**3)
    speed = radius * rate
    angle = fraction * math.tau
    departure, arrival = lambert_velocity_pair(
        (radius, 0, 0), (radius * math.cos(angle), radius * math.sin(angle), 0),
        angle / rate, MU_EARTH,
    )
    assert departure == pytest.approx((0, speed, 0), abs=1e-6)
    assert arrival == pytest.approx((-speed * math.sin(angle), speed * math.cos(angle), 0), abs=1e-6)


def test_basilisk_lambert_meets_the_independently_propagated_moving_target():
    # Kepler's closed form gives the time and velocity of a known elliptic transfer.
    a = 8_000_000.0
    e = .125
    E = 1.2
    n = math.sqrt(MU_EARTH / a**3)
    minor = a * math.sqrt(1 - e * e)
    t = (E - e * math.sin(E)) / n
    rate = n / (1 - e * math.cos(E))
    expected_arrival = (-a * math.sin(E) * rate, minor * math.cos(E) * rate, 0)
    target_radius = a * (1 - e * math.cos(E))
    target_rate = math.sqrt(MU_EARTH / target_radius**3)
    target_arrival_angle = math.atan2(minor * math.sin(E), a * (math.cos(E) - e))
    target_initial_angle = target_arrival_angle - target_rate * t
    start = (a * (1 - e), 0, 0)
    def target_position(angle):
        return target_radius * math.cos(angle), target_radius * math.sin(angle), 0

    target_arrival = target_position(target_initial_angle + target_rate * t)
    assert math.dist(target_position(target_initial_angle), target_arrival) > 1_000_000
    v1, v2 = lambert_velocity_pair(start, target_arrival, t, MU_EARTH)
    assert v1 == pytest.approx((0, minor * n / (1 - e), 0), abs=1e-6)
    assert v2 == pytest.approx(expected_arrival, abs=1e-6)


@pytest.mark.parametrize(("endpoint", "flight_time", "prograde", "message"), [
    ((0, 7e6, 0), 2000, False, "顺行转移"),
    ((0, 7e6, 0), 0, True, "有限正数"),
    ((0, 7e6, 0), math.inf, True, "有限正数"),
    ((-7e6, 0, 0), 2000, True, "近共线"),
    ((0, 0, 7e6), 2000, True, "极轨"),
    ((0, 0, 0), 2000, True, "非零"),
    ((0, 7e6), 2000, True, "三维位置"),
])
def test_lambert_rejects_ambiguous_or_invalid_conditions(endpoint, flight_time, prograde, message):
    with pytest.raises(ValueError, match=message):
        lambert_velocity_pair((7e6, 0, 0), endpoint, flight_time, MU_EARTH, prograde=prograde)
