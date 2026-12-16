"""Two fixed-inertial-direction burns with variable mass and a free coast."""

from __future__ import annotations

from dataclasses import replace
import math

import numpy as np
from scipy.integrate import solve_ivp
from scipy.optimize import root

from components.fuel_tank.model import (
    initialize_fuel_tank,
    installed_tank_config,
    step_fuel_tank,
)
from components.thruster.model import G0
from subsystems.propulsion.builder import installed_thruster_geometry
from .transfer_engine import Engine
from .medium import EARTH_MU_M3_S2, EARTH_RADIUS_M
from .transfer import _frame, _surface_crossing


def integrate(state, start, end, force, flow, samples, *, j2=False):
    """Integrate inertial position, velocity and total mass through one constant-force arc."""

    def rhs(t, y):
        x, y1, z, vx, vy, vz, mass = y
        k = -EARTH_MU_M3_S2 / math.hypot(x, y1, z) ** 3
        radial = axial = k
        if j2:
            r2 = x * x + y1 * y1 + z * z
            q = 5 * z * z / r2
            # Normalized GGM03S C20, matching the native spherical harmonic model.
            j = -1.5 * k * math.sqrt(5) * 4.84169263833e-4 * 6378136.3**2 / r2
            radial += j * (q - 1)
            axial += j * (q - 3)
        return (
            vx,
            vy,
            vz,
            radial * x + force[0] / mass,
            radial * y1 + force[1] / mass,
            axial * z + force[2] / mass,
            -flow,
        )

    def periapsis(t, y):
        return float(y[:3] @ y[3:6])

    periapsis.direction = 1
    sol = solve_ivp(
        rhs,
        (start, end),
        state,
        method="DOP853",
        t_eval=samples,
        events=(_surface_crossing, periapsis),
        rtol=2e-12,
        atol=1e-11,
        max_step=min(180.0, (end - start) / 4),
    )
    if sol.t_events[0].size:
        raise ValueError("有限推力轨道与地球参考面相交")
    if not sol.success or not np.isfinite(sol.y).all():
        raise ValueError("有限推力轨道积分失败")
    minimum = min(np.linalg.norm(sol.y[:3], axis=0))
    if sol.t_events[1].size:
        minimum = min(minimum, min(np.linalg.norm(sol.y_events[1][:, :3], axis=1)))
    if minimum <= EARTH_RADIUS_M:
        raise ValueError("有限推力轨道与地球参考面相交")
    return sol.y.T, float(minimum - EARTH_RADIUS_M)


def finite_transfer(ideal, engine: Engine, *, preview=False, command_step=None):
    if command_step is not None and (not preview or command_step <= 0):
        raise ValueError("离散指令计划需要正步长并由整星执行")
    plan = ideal["plan"]
    config = engine.model_dump()
    geometry = installed_thruster_geometry(config)
    thrust = sum(geometry.thrust_n)
    flow = sum(
        f / (isp * G0) for f, isp in zip(geometry.thrust_n, geometry.isp_s, strict=True)
    )
    exhaust = thrust / flow
    dry, fuel = engine.spacecraft_mass_kg, engine.propulsion_initial_propellant_kg
    tank = replace(
        installed_tank_config(config, engine.propulsion_tank_capacity_kg),
        initial_mass_kg=fuel,
    )
    mass = dry + fuel
    available = exhaust * math.log(mass / (dry + tank.unusable_residual_kg))
    tof = plan["flight_time_s"]
    initial = np.r_[plan["initial_position_m"], plan["initial_velocity_m_s"], mass]
    target = np.r_[plan["target_position_m"], plan["target_velocity_m_s"]]
    reference = plan["total_delta_v_m_s"]
    if reference < 1e-9:
        raise ValueError("当前轨道无需点火，请选择理想脉冲查看滑行轨迹")
    if reference > available:
        raise ValueError(
            f"推进剂不足，理想方案需 {reference:.3f} m/s，当前最多 {available:.3f} m/s"
        )

    from functools import partial

    corrected = plan.get("compensate_j2", False)
    propagate = partial(integrate, j2=corrected)
    if corrected and not (plan.get("from_navigation") or plan.get("live_departure")):
        from .transfer import kepler_state
        from .whole_transfer import LEAD_S

        r, v, _ = kepler_state(
            plan["initial_semi_major_axis_m"],
            plan["initial_eccentricity"],
            np.asarray(plan["initial_basis"]),
            plan["initial_true_anomaly_deg"],
            -LEAD_S,
        )
        initial = propagate(np.r_[r, v, mass], -LEAD_S, 0.0, np.zeros(3), 0.0, [0.0])[
            0
        ][-1]
        plan = dict(plan, predicted_departure_state=initial[:6].tolist())

    fixed_start = None

    def arcs(x):
        vectors = np.asarray(x).reshape(2, 3)
        dvs = np.linalg.norm(vectors, axis=1)
        if min(dvs) < 1e-10:
            raise ValueError("存在零时长点火，请检查转移方案")
        forces = vectors / dvs[:, None] * thrust
        consumed = -mass * np.expm1(-np.cumsum(dvs) / exhaust)
        d1, d2 = np.diff(np.r_[0.0, consumed]) / flow
        if d1 + d2 >= tof:
            raise ValueError("两次点火占用时间超过飞行时间，请提高推力或延长飞行时间")
        second = tof - d2 if fixed_start is None else fixed_start
        if d1 >= second:
            raise ValueError("离散点火窗口重叠")
        return [
            (0.0, d1, forces[0], flow, 1),
            (d1, second, np.zeros(3), 0.0, 0),
            (second, second + d2, forces[1], flow, 2),
        ]

    def mismatch(x):
        y = initial
        segments = arcs(x)
        if fixed_start is None:
            for a, b, force, rate, _ in segments:
                y = propagate(y, a, b, force, rate, [b])[0][-1]
        else:
            # NativePulseInterval spreads the last fractional pulse over one
            # integration interval. Preserve its impulse and its time centroid.
            t = 0.0
            for a, b, force, rate, _ in segments[::2]:
                if a > t:
                    y = propagate(y, t, a, np.zeros(3), 0.0, [a])[0][-1]
                t = a + math.floor((b - a) / command_step) * command_step
                if t > a:
                    y = propagate(y, a, t, force, rate, [t])[0][-1]
                if b > t:
                    fraction = (b - t) / command_step
                    end = t + command_step
                    y = propagate(y, t, end, force * fraction, rate * fraction, [end])[
                        0
                    ][-1]
                    t = end
            if t < tof:
                y = propagate(y, t, tof, np.zeros(3), 0.0, [tof])[0][-1]
            elif t > tof:
                # Compare at the first complete frame after cutoff.
                from .transfer import kepler_state

                r, v, _ = kepler_state(
                    plan["earth_radius_m"] + plan["target_altitude_m"],
                    plan.get("target_eccentricity", 0.0),
                    np.asarray(plan["target_basis"]),
                    plan["target_arrival_phase_deg"],
                    t - tof,
                )
                diff = y[:6] - np.r_[r, v]
                return np.r_[diff[:3] / tof, diff[3:6]]
        diff = y[:6] - target
        return np.r_[diff[:3] / tof, diff[3:6]]

    guess = np.array([burn["delta_v_m_s"] for burn in plan["burns"]]).ravel()
    # Differential correction changes the commands only. Execution always starts at the unburned state.
    solution = root(mismatch, guess, options={"xtol": 1e-10, "maxfev": 60})
    if not np.isfinite(solution.fun).all() or np.linalg.norm(solution.fun) > 1e-7:
        raise ValueError("有限推力方案未收敛，请检查点火能力和飞行时间")
    if command_step is not None:
        continuous_start = arcs(solution.x)[2][0]
        fixed_start = math.floor(continuous_start / command_step) * command_step
        solution = root(mismatch, solution.x, options={"xtol": 1e-10, "maxfev": 60})
        if not np.isfinite(solution.fun).all() or np.linalg.norm(solution.fun) > 1e-7:
            raise ValueError("离散点火修正未收敛")
        plan = dict(
            plan,
            correction_evaluations=int(solution.nfev),
            correction_residual_m=float(np.linalg.norm(solution.fun[:3]) * tof),
            continuous_second_start_s=float(continuous_start),
            command_step_s=command_step,
        )
    segments = arcs(solution.x)
    # Store the commanded arcs before execution, independent of recorded states.
    planned = []
    planned_times = []
    state = initial
    for a, b, force, rate, index in segments:
        samples = np.linspace(a, b, 33 if index else 241)
        states, _ = propagate(state, a, b, force, rate, samples)
        planned.extend(states[:-1, :3].tolist())
        planned_times.extend(samples[:-1].tolist())
        state = states[-1]
    planned.append(state[:3].tolist())
    budget = sum((b - a) * q for a, b, _, q, _ in segments)
    if budget > fuel - tank.unusable_residual_kg + 1e-10:
        raise ValueError(f"有限点火需要 {budget:.6f} kg，超出可用推进剂")
    burns = []
    for a, b, force, rate, index in segments:
        if not index:
            continue
        if not engine.propulsion_min_pulse_s <= b - a <= 120:
            label = f"第 {index} 次点火"
            if plan.get("from_navigation"):
                label = "中途修正" if index == 1 else "修正后入轨点火"
            raise ValueError(
                f"{label}需 {b - a:.4g} s，允许范围为 {engine.propulsion_min_pulse_s} 至 120 s"
            )
        dv = float(np.linalg.norm(solution.x.reshape(2, 3)[index - 1]))
        burns.append(
            dict(
                time_s=float(a),
                end_s=float(b),
                duration_s=float(b - a),
                delta_v_m_s=(dv * force / thrust).tolist(),
                magnitude_m_s=dv,
                propellant_kg=float((b - a) * rate),
            )
        )
    plan = dict(
        plan,
        engine=config,
        planned_positions_m=planned,
        planned_times_s=planned_times + [segments[-1][1]],
        ideal_burns=plan["burns"],
        ideal_delta_v_m_s=reference,
        available_delta_v_m_s=available,
        burns=burns,
        total_delta_v_m_s=sum(b["magnitude_m_s"] for b in burns),
        propellant_used_kg=float(budget),
        remaining_kg=float(fuel - budget),
    )
    if preview:
        return {"plan": plan}
    segments.append((tof, tof + plan["post_arrival_coast_s"], np.zeros(3), 0.0, 0))
    frames = []
    y = initial
    tank_state = initialize_fuel_tank(tank)
    minimum = math.inf
    for j, (a, b, force, rate, index) in enumerate(segments):
        times = np.linspace(a, b, (32, 240, 32, 32)[j] + 1)
        states, altitude = propagate(y, a, b, force, rate, times)
        if j < 3:
            minimum = min(minimum, altitude)
        if j == 2:
            before, arrived = y[3:6].copy(), states[-1].copy()
            arrival_index = len(frames) + len(times) - 1
        last = a
        for t, state in zip(times, states, strict=True):
            tank_state = step_fuel_tank(tank_state, tank, rate, float(t - last))
            last = t
            if abs(state[6] - dry - tank_state.propellant_mass_kg) > 1e-8:
                raise ValueError("贮箱耗量与轨道积分质量不一致")
            # Transitions are right-continuous. Record each boundary exactly once.
            if t == b and j < 3:
                continue
            frame = _frame(len(frames), float(t), state[:6], index)
            frame["values"].update(
                {
                    "propulsion.total_thrust_n": thrust if index else 0.0,
                    "propulsion.fuel_mass_kg": tank_state.propellant_mass_kg,
                    "propulsion.fuel_tank.pressure_pa": tank_state.pressure_pa,
                    "propulsion.propellant_used_kg": fuel
                    - tank_state.propellant_mass_kg,
                    "propulsion.mass.total_kg": float(state[6]),
                    "propulsion.mass_flow_kg_s": rate,
                    "propulsion.delta_v.cumulative_m_s": exhaust
                    * math.log(mass / state[6]),
                    **{
                        f"propulsion.force_n_{axis}": float(force[k])
                        for k, axis in enumerate("xyz")
                    },
                }
            )
            frames.append(frame)
        y = states[-1]
    return dict(
        plan=plan,
        frames=frames,
        arrival=dict(
            sequence=arrival_index,
            time_s=tof,
            position_m=arrived[:3].tolist(),
            velocity_m_s=arrived[3:6].tolist(),
            velocity_before_burn_m_s=before.tolist(),
            minimum_transfer_altitude_m=minimum,
            position_error_m=math.dist(arrived[:3], target[:3]),
            velocity_error_m_s=math.dist(arrived[3:6], target[3:]),
            altitude_error_m=math.hypot(*arrived[:3]) - math.hypot(*target[:3]),
        ),
    )
