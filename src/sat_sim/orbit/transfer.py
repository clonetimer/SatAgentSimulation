"""Plan impulsive transfers between Earth orbits and independently propagate them."""

from __future__ import annotations

import math

import numpy as np
from scipy.integrate import solve_ivp

from .medium import EARTH_MU_M3_S2, EARTH_RADIUS_M
from .osculating import osculating_orbit_fields


def _finite(value: float, label: str) -> float:
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(f"{label}须为有限数值")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label}须为有限数值") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label}须为有限数值")
    return number


def _cartesian_derivative(_time_s: float, state: np.ndarray) -> np.ndarray:
    position, velocity = state[:3], state[3:]
    radius = math.hypot(*position)
    return np.r_[velocity, -(EARTH_MU_M3_S2 / radius**2) * (position / radius)]


def _surface_crossing(_time_s: float, state: np.ndarray) -> float:
    return math.hypot(*state[:3]) - EARTH_RADIUS_M


_surface_crossing.terminal = True
_surface_crossing.direction = -1


def _periapsis_passage(_time_s: float, state: np.ndarray) -> float:
    return float(np.dot(state[:3], state[3:]))


_periapsis_passage.direction = 1


def _propagate(state: np.ndarray, times: np.ndarray) -> tuple[np.ndarray, float]:
    start, end = float(times[0]), float(times[-1])
    if end <= start:
        raise ValueError("积分时段须为正")
    if math.hypot(*state[:3]) <= EARTH_RADIUS_M:
        raise ValueError("转移轨道与地球参考面相交")
    result = solve_ivp(
        _cartesian_derivative,
        (start, end),
        state,
        method="DOP853",
        t_eval=times,
        events=(_surface_crossing, _periapsis_passage),
        rtol=2e-12,
        atol=(1e-5, 1e-5, 1e-5, 1e-8, 1e-8, 1e-8),
        max_step=(end - start) / 64,
    )
    if result.t_events[0].size:
        raise ValueError("转移轨道与地球参考面相交")
    if (
        not result.success
        or len(result.t) != len(times)
        or not np.isfinite(result.y).all()
    ):
        raise ValueError("独立轨道积分无法到达预定时刻")
    radii = np.linalg.norm(result.y[:3], axis=0)
    minimum_radius = float(np.min(radii))
    if result.y_events[1].size:
        minimum_radius = min(
            minimum_radius,
            float(np.min(np.linalg.norm(result.y_events[1][:, :3], axis=1))),
        )
    if minimum_radius <= EARTH_RADIUS_M:
        raise ValueError("转移轨道与地球参考面相交")
    return result.y.T, minimum_radius - EARTH_RADIUS_M


def _frame(sequence: int, time_s: float, state: np.ndarray, burn_index: int) -> dict:
    position, velocity = state[:3], state[3:]
    radius = math.hypot(*position)
    values = {
        "time_s": time_s,
        "orbit.radius_m": radius,
        "orbit.altitude_m": radius - EARTH_RADIUS_M,
        "orbit.phase_rad": math.atan2(position[1], position[0]),
        "transfer.burn_index": burn_index,
        **{
            f"orbit.position_m_{axis}": float(position[i])
            for i, axis in enumerate("xyz")
        },
        **{
            f"orbit.velocity_m_s_{axis}": float(velocity[i])
            for i, axis in enumerate("xyz")
        },
        **osculating_orbit_fields(
            position,
            velocity,
            mu_m3_s2=EARTH_MU_M3_S2,
            reference_radius_m=EARTH_RADIUS_M,
        ),
    }
    momentum = np.cross(position, velocity)
    norm = np.linalg.norm(momentum)
    if norm > 0:
        normal = momentum / norm
        node = np.array([-normal[1], normal[0], 0.0])
        evec = np.cross(velocity, momentum) / EARTH_MU_M3_S2 - position / radius

        def angle(u, v):
            return (
                math.degrees(math.atan2(np.dot(normal, np.cross(u, v)), np.dot(u, v)))
                % 360
            )

        if np.linalg.norm(node) > 1e-10:
            values["orbit.raan_deg"] = math.degrees(math.atan2(node[1], node[0])) % 360
            if np.linalg.norm(evec) > 1e-9:
                values["orbit.arg_perigee_deg"] = angle(node, evec)
        if np.linalg.norm(evec) > 1e-9:
            values["orbit.true_anomaly_deg"] = angle(evec, position)
    return {"sequence": sequence, "time_s": time_s, "values": values}


def orbit_basis(inclination_deg, raan_deg):
    i, node = map(math.radians, (inclination_deg, raan_deg))
    c, s = math.cos(node), math.sin(node)
    return np.array([[c, s, 0.0], [-s * math.cos(i), c * math.cos(i), math.sin(i)]])


def perifocal(basis, angle_deg):
    w = math.radians(angle_deg)
    c, s = math.cos(w), math.sin(w)
    return np.array([[c, s], [-s, c]]) @ basis


def kepler_state(axis, e, basis, anomaly_deg, elapsed=0.0):
    """Propagate from departure true anomaly. Basis rows point along periapsis and quadrature."""
    if not 0 <= e < 1 or axis * (1 - e) <= EARTH_RADIUS_M:
        raise ValueError("偏心率须在 [0, 1) 内，近地点高度须大于零")
    f = math.radians(anomaly_deg)
    beta = math.sqrt(1 - e * e)
    E = math.atan2(beta * math.sin(f), e + math.cos(f))
    n = math.sqrt(EARTH_MU_M3_S2 / axis**3)
    M = math.remainder(E - e * math.sin(E) + n * elapsed, math.tau)
    from scipy.optimize import brentq

    E = brentq(lambda u: u - e * math.sin(u) - M, -math.pi - 1, math.pi + 1, xtol=1e-14)
    c, s = math.cos(E), math.sin(E)
    r = axis * (np.array([c - e, beta * s]) @ basis)
    v = axis * n / (1 - e * c) * (np.array([-s, beta * c]) @ basis)
    return r, v, math.degrees(math.atan2(beta * s, c - e)) % 360


def run_transfer(
    method: str,
    initial_altitude_m: float,
    target_altitude_m: float,
    flight_time_s: float | None = None,
    target_phase_deg: float = 0,
    *,
    initial_inclination_deg=0.0,
    target_inclination_deg=0.0,
    initial_raan_deg=0.0,
    target_raan_deg=0.0,
    initial_eccentricity=0.0,
    target_eccentricity=0.0,
    initial_arg_perigee_deg=0.0,
    target_arg_perigee_deg=0.0,
    initial_true_anomaly_deg=0.0,
) -> dict:
    """Plan two impulses and integrate the executed Cartesian state without correcting residuals."""
    if method not in {"hohmann", "lambert"}:
        raise ValueError("未知转移方法")
    initial_altitude = _finite(initial_altitude_m, "初始轨道高度")
    target_altitude = _finite(target_altitude_m, "目标轨道高度")
    r1 = EARTH_RADIUS_M + initial_altitude
    r2 = EARTH_RADIUS_M + target_altitude
    if min(r1, r2) <= EARTH_RADIUS_M:
        raise ValueError("圆轨道高度须大于零")

    mu = EARTH_MU_M3_S2
    initial_basis = orbit_basis(initial_inclination_deg, initial_raan_deg)
    target_basis = orbit_basis(target_inclination_deg, target_raan_deg)
    if method == "hohmann" and any(
        (
            initial_eccentricity,
            target_eccentricity,
            initial_arg_perigee_deg,
            target_arg_perigee_deg,
            initial_true_anomaly_deg,
        )
    ):
        raise ValueError("霍曼模式限共同节点出发的圆轨道，指定六根数请选兰伯特")
    initial_basis = perifocal(initial_basis, initial_arg_perigee_deg)
    target_basis = perifocal(target_basis, target_arg_perigee_deg)
    initial_position, initial_velocity, _ = kepler_state(
        r1, initial_eccentricity, initial_basis, initial_true_anomaly_deg
    )
    circular_speed_2 = math.sqrt(mu / r2)
    target_rate = circular_speed_2 / r2
    if target_rate == 0:
        raise ValueError("目标轨道高度超出可计算范围")
    target_phase_at_departure = None

    if method == "hohmann":
        if initial_raan_deg != target_raan_deg:
            raise ValueError("霍曼转移在共同节点变轨，请设置相同升交点赤经或选择兰伯特")
        if flight_time_s is not None:
            raise ValueError("霍曼转移飞行时间由两条圆轨道的半径确定")
        transfer_axis = r1 / 2 + r2 / 2
        flight_time = math.pi * transfer_axis * math.sqrt(transfer_axis / mu)
        target_position = -r2 * target_basis[0]
        target_velocity = -circular_speed_2 * target_basis[1]
        transfer_v1 = initial_velocity * math.sqrt(2 - r1 / transfer_axis)
        transfer_v2 = (
            -initial_basis[1] * circular_speed_2 * math.sqrt(2 - r2 / transfer_axis)
        )
        target_arrival_phase = 180.0
    else:
        if flight_time_s is None:
            raise ValueError("兰伯特转移须指定飞行时间")
        flight_time = _finite(flight_time_s, "飞行时间")
        if flight_time <= 0:
            raise ValueError("飞行时间须大于零")
        target_phase_at_departure = _finite(target_phase_deg, "目标初相角") % 360
        target_position, target_velocity, target_arrival_phase = kepler_state(
            r2,
            target_eccentricity,
            target_basis,
            target_phase_at_departure,
            flight_time,
        )
        from .transfer_lambert import lambert_velocity_pair

        departure, arrival = lambert_velocity_pair(
            initial_position, target_position, flight_time, mu
        )
        transfer_v1, transfer_v2 = np.asarray(departure), np.asarray(arrival)

    # Keep the sampled post-insertion coast short and separate from the maneuver time of flight.
    post_arrival_coast_s = (math.tau / 16) / target_rate
    if not math.isfinite(flight_time + post_arrival_coast_s) or flight_time <= 0:
        raise ValueError("飞行时间或转移后积分时段超出有效范围")
    delta_v_1 = transfer_v1 - initial_velocity
    delta_v_2 = target_velocity - transfer_v2
    times = np.linspace(0.0, flight_time, 241)
    coast_times = np.linspace(flight_time, flight_time + post_arrival_coast_s, 33)
    if np.any(np.diff(times) <= 0) or np.any(np.diff(coast_times) <= 0):
        raise ValueError("飞行时间超出积分时间轴的可分辨范围")
    states, minimum_altitude = _propagate(
        np.r_[initial_position, initial_velocity + delta_v_1], times
    )
    arrival_position = states[-1, :3].copy()
    before_insertion = states[-1, 3:].copy()
    arrival_velocity = before_insertion + delta_v_2
    states[-1, 3:] = arrival_velocity

    coast_states, _ = _propagate(states[-1], coast_times)
    sample_times = np.r_[times, coast_times[1:]]
    sample_states = np.concatenate((states, coast_states[1:]))
    frames = [
        _frame(
            index,
            float(time_s),
            state,
            1 if index == 0 else 2 if index == len(times) - 1 else 0,
        )
        for index, (time_s, state) in enumerate(
            zip(sample_times, sample_states, strict=True)
        )
    ]

    burns = [
        {
            "time_s": time_s,
            "delta_v_m_s": impulse.tolist(),
            "magnitude_m_s": math.hypot(*impulse),
        }
        for time_s, impulse in ((0.0, delta_v_1), (flight_time, delta_v_2))
    ]
    return {
        "plan": {
            "method": method,
            "initial_semi_major_axis_m": r1,
            "target_semi_major_axis_m": r2,
            "target_true_anomaly_deg": target_phase_at_departure,
            "initial_eccentricity": initial_eccentricity,
            "target_eccentricity": target_eccentricity,
            "initial_arg_perigee_deg": initial_arg_perigee_deg,
            "target_arg_perigee_deg": target_arg_perigee_deg,
            "initial_true_anomaly_deg": initial_true_anomaly_deg,
            "initial_basis": initial_basis.tolist(),
            "target_basis": target_basis.tolist(),
            "initial_inclination_deg": initial_inclination_deg,
            "target_inclination_deg": target_inclination_deg,
            "initial_raan_deg": initial_raan_deg,
            "target_raan_deg": target_raan_deg,
            "initial_altitude_m": initial_altitude,
            "target_altitude_m": target_altitude,
            "flight_time_s": flight_time,
            "post_arrival_coast_s": post_arrival_coast_s,
            "earth_radius_m": EARTH_RADIUS_M,
            "earth_mu_m3_s2": mu,
            "target_phase_deg": target_phase_at_departure,
            "target_arrival_phase_deg": target_arrival_phase,
            "initial_position_m": initial_position.tolist(),
            "initial_velocity_m_s": initial_velocity.tolist(),
            "target_position_m": target_position.tolist(),
            "target_velocity_m_s": target_velocity.tolist(),
            "planned_positions_m": states[:, :3].tolist(),
            "burns": burns,
            "total_delta_v_m_s": sum(burn["magnitude_m_s"] for burn in burns),
        },
        "arrival": {
            "time_s": flight_time,
            "position_m": arrival_position.tolist(),
            "velocity_m_s": arrival_velocity.tolist(),
            "velocity_before_burn_m_s": before_insertion.tolist(),
            "position_error_m": math.hypot(*(arrival_position - target_position)),
            "velocity_error_m_s": math.hypot(*(arrival_velocity - target_velocity)),
            "altitude_error_m": math.hypot(*arrival_position)
            - math.hypot(*target_position),
            "minimum_transfer_altitude_m": minimum_altitude,
        },
        "frames": frames,
    }
