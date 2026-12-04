"""Zero-revolution two-body Lambert boundary conditions from Basilisk."""

from __future__ import annotations

from collections.abc import Iterable
import math


_ALIGNMENT_THRESHOLD_DEG = 1e-4
_POLAR_THRESHOLD = 1e-12
Vector3 = tuple[float, float, float]


def _vector3(values: Iterable[float]) -> Vector3:
    x, y, z = map(float, values)
    return x, y, z


def lambert_velocity_pair(
    r1: Iterable[float],
    r2: Iterable[float],
    flight_time_s: float,
    mu_m3_s2: float,
    *,
    prograde: bool = True,
) -> tuple[Vector3, Vector3]:
    """Return the departure and arrival transfer velocities in m/s.

    Positions are in meters in the same inertial frame. The installed Basilisk
    solver selects the zero-revolution arc with positive angular momentum about
    that frame's +Z, including the long arc when the endpoints require it.
    This is a two-body boundary solution. Path and operational constraints are
    evaluated separately by the maneuver planner.
    """
    if not prograde:
        raise ValueError("当前 Lambert 求解只支持顺行转移")
    if not all(math.isfinite(value) and value > 0 for value in (flight_time_s, mu_m3_s2)):
        raise ValueError("飞行时间和中心天体引力参数须为有限正数")

    try:
        departure = _vector3(r1)
        arrival = _vector3(r2)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("起点和终点须为有限、非零的三维位置") from error
    departure_radius = math.hypot(*departure)
    arrival_radius = math.hypot(*arrival)
    if not all(math.isfinite(radius) and radius > 0 for radius in (departure_radius, arrival_radius)):
        raise ValueError("起点和终点须为有限、非零的三维位置")
    ax, ay, az = (value / departure_radius for value in departure)
    bx, by, bz = (value / arrival_radius for value in arrival)
    normal_z = ax * by - ay * bx
    normal_magnitude = math.hypot(ay * bz - az * by, az * bx - ax * bz, normal_z)
    if normal_magnitude <= math.sin(math.radians(_ALIGNMENT_THRESHOLD_DEG)):
        raise ValueError("Lambert 起点和终点近共线，无法确定转移平面")
    if abs(normal_z) <= _POLAR_THRESHOLD * normal_magnitude:
        raise ValueError("转移平面接近极轨，无法按惯性系 Z 轴确定顺行方向")

    from Basilisk.architecture import messaging
    from Basilisk.fswAlgorithms import lambertSolver

    payload = messaging.LambertProblemMsgPayload()
    payload.solverMethod = messaging.IZZO
    payload.r1_N = departure
    payload.r2_N = arrival
    payload.transferTime = flight_time_s
    payload.mu = mu_m3_s2
    payload.numRevolutions = 0
    message = messaging.LambertProblemMsg().write(payload)
    solver = lambertSolver.LambertSolver()
    solver.setAlignmentThreshold(_ALIGNMENT_THRESHOLD_DEG)
    solver.lambertProblemInMsg.subscribeTo(message)
    solver.Reset(0)
    solver.UpdateState(0)
    solution = solver.lambertSolutionOutMsg.read()
    v1 = _vector3(solution.v1_N)
    v2 = _vector3(solution.v2_N)
    if solution.valid != 1 or not all(math.isfinite(value) for value in (*v1, *v2)):
        raise ValueError("Basilisk 未返回有效的 Lambert 速度解")
    if ax * v1[1] - ay * v1[0] <= 0 or bx * v2[1] - by * v2[0] <= 0:
        raise ValueError("Basilisk 返回的 Lambert 速度解与请求的顺行方向不一致")
    return v1, v2
