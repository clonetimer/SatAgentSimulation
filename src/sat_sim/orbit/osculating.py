"""Osculating orbit diagnostics derived from one inertial position and velocity sample."""

from __future__ import annotations

import math
from collections.abc import Iterable


ORBIT_DIAGNOSTIC_FIELDS = (
    "orbit.speed_m_s",
    "orbit.semi_major_axis_m",
    "orbit.eccentricity",
    "orbit.perigee_altitude_m",
    "orbit.apogee_altitude_m",
    "orbit.inclination_deg",
)


def osculating_orbit_fields(
    position_m: Iterable[float], velocity_m_s: Iterable[float],
    *, mu_m3_s2: float, reference_radius_m: float,
) -> dict[str, float | None]:
    """Return two-body diagnostics in SI units, with null for undefined elements."""
    rx, ry, rz = map(float, position_m)
    vx, vy, vz = map(float, velocity_m_s)
    radius = math.hypot(rx, ry, rz)
    speed = math.hypot(vx, vy, vz)
    fields: dict[str, float | None] = dict.fromkeys(ORBIT_DIAGNOSTIC_FIELDS)
    if math.isfinite(speed):
        fields["orbit.speed_m_s"] = speed
    if (not math.isfinite(speed) or not math.isfinite(radius) or radius <= 0
            or not math.isfinite(mu_m3_s2) or mu_m3_s2 <= 0
            or not math.isfinite(reference_radius_m) or reference_radius_m <= 0):
        return fields

    hx = ry * vz - rz * vy
    hy = rz * vx - rx * vz
    hz = rx * vy - ry * vx
    momentum = math.hypot(hx, hy, hz)
    if not math.isfinite(momentum) or momentum <= 8 * math.ulp(radius * speed):
        return fields

    eccentricity = math.hypot(
        (vy * hz - vz * hy) / mu_m3_s2 - rx / radius,
        (vz * hx - vx * hz) / mu_m3_s2 - ry / radius,
        (vx * hy - vy * hx) / mu_m3_s2 - rz / radius,
    )
    semilatus_rectum = (momentum / mu_m3_s2) * momentum
    perigee_radius = semilatus_rectum / (1 + eccentricity)
    if not math.isfinite(eccentricity) or not math.isfinite(perigee_radius):
        return fields

    fields.update({
        "orbit.eccentricity": eccentricity,
        "orbit.perigee_altitude_m": perigee_radius - reference_radius_m,
        "orbit.inclination_deg": math.degrees(math.atan2(math.hypot(hx, hy), hz)),
    })

    kinetic = speed * speed / 2
    gravity_term = mu_m3_s2 / radius
    energy = kinetic - gravity_term
    # Near the parabolic limit the reciprocal energy cannot resolve a finite semimajor axis.
    if abs(energy) > 8 * math.ulp(max(kinetic, gravity_term)):
        semimajor_axis = -mu_m3_s2 / (2 * energy)
        if math.isfinite(semimajor_axis):
            fields["orbit.semi_major_axis_m"] = semimajor_axis
            if energy < 0 and eccentricity < 1:
                apogee_altitude = (semimajor_axis - perigee_radius) + semimajor_axis - reference_radius_m
                if math.isfinite(apogee_altitude):
                    fields["orbit.apogee_altitude_m"] = apogee_altitude

    return fields
