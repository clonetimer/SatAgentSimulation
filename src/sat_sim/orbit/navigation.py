"""Fit a coast arc to native position samples and retarget the remaining burns."""

import math
import numpy as np
from scipy.optimize import least_squares
from .finite_transfer import integrate, finite_transfer
from .transfer_engine import Engine
from .whole_transfer import schedule, LEAD_S


def fit_arc(samples, j2):
    times = np.array([t for t, _ in samples])
    positions = np.array([r for _, r in samples])
    if len(times) != 5 or min(np.diff(times)) <= 0:
        raise ValueError("定轨需要五个连续采样时刻")
    seed = np.r_[positions[0], (positions[1] - positions[0]) / (times[1] - times[0])]

    def arc(state):
        return integrate(
            np.r_[state, 1.0], times[0], times[-1], np.zeros(3), 0.0, times, j2=j2
        )[0]

    def residual(state):
        return (arc(state)[:, :3] - positions).ravel()

    solution = least_squares(residual, seed, x_scale="jac", xtol=1e-13, max_nfev=20)
    rms = float(np.linalg.norm(solution.fun) / math.sqrt(len(times)))
    if not solution.success or rms > 1:
        raise ValueError("滑行段定轨残差超限")
    return arc(solution.x)[-1, :6], rms


def retarget(plan, samples, fuel):
    state, rms = fit_arc(samples, plan["j2"])
    now = samples[-1][0]
    plan["navigation"] = dict(
        samples=samples,
        epoch_s=now,
        state=state.tolist(),
        position_rms_m=rms,
        fuel_kg=fuel,
    )
    step = plan["step_s"]
    start = plan["correction_s"]
    tof = plan["departure_s"] + plan["flight_time_s"] - start
    engine = Engine(**dict(plan["engine"], propulsion_initial_propellant_kg=fuel))
    coast = integrate(
        np.r_[state, engine.spacecraft_mass_kg + fuel],
        now,
        start,
        np.zeros(3),
        0.0,
        [start],
        j2=plan["j2"],
    )[0][-1]
    # Seed only. The differential corrector solves all six endpoint components.
    last = plan["burns"][-1]
    seed = [dict(delta_v_m_s=[1.0, 0.0, 0.0]), last]
    request = dict(
        plan,
        initial_position_m=coast[:3],
        initial_velocity_m_s=coast[3:6],
        flight_time_s=tof,
        burns=seed,
        total_delta_v_m_s=last["magnitude_m_s"],
        compensate_j2=plan["j2"],
        from_navigation=True,
    )
    result = finite_transfer(
        {"plan": request}, engine, preview=True, command_step=step
    )["plan"]
    revised = schedule(result, start, step)["burns"]
    if revised[1]["time_s"] - revised[0]["end_s"] < LEAD_S:
        raise ValueError("入轨调姿时间不足")
    plan["original_insertion"] = last
    # Preserve the original coast up to the correction epoch. Both viewers
    # consume exactly this path only once the estimator has produced its fix.
    cut = np.searchsorted(plan["planned_times_s"], start - plan["departure_s"])
    plan["revised_positions_m"] = plan["planned_positions_m"][:cut] + result["planned_positions_m"]
    plan["burns"][1:] = revised
    plan["total_delta_v_m_s"] = sum(b["magnitude_m_s"] for b in plan["burns"])
    plan["propellant_used_kg"] = sum(b["propellant_kg"] for b in plan["burns"])
    plan["remaining_kg"] = result["remaining_kg"]
    plan["navigation"]["applied"] = True
