"""Execute a corrected transfer in the native spacecraft with closed-loop attitude control."""

import math
import numpy as np
from .transfer import _frame

LEAD_S = 480.0


def schedule(plan, departure, step, basis=None):
    """Keep both pulses on the native command clock and keep their physical widths."""
    engine = plan["engine"]
    if plan.get("command_step_s") != step:
        from .finite_transfer import finite_transfer
        from .transfer_engine import Engine

        ideal = dict(
            plan, burns=plan["ideal_burns"], total_delta_v_m_s=plan["ideal_delta_v_m_s"]
        )
        plan = finite_transfer(
            {"plan": ideal}, Engine(**engine), preview=True, command_step=step
        )["plan"]
    if engine["propulsion_thruster_count"] != 2:
        raise ValueError("整星联合变轨需要两台对称安装的推力器")
    burns = []
    for b in plan["burns"]:
        vector = b["delta_v_m_s"]
        if basis is not None:
            vector = (basis @ vector).tolist()
        x, y, z = vector
        yaw = math.atan2(y, x)
        pitch = math.atan2(-z, math.hypot(x, y))
        from Basilisk.utilities import RigidBodyKinematics as rbk

        ref = rbk.euler3212MRP([yaw, pitch, 0.0])
        start = departure + b["time_s"]
        burns.append(
            dict(
                b,
                delta_v_m_s=vector,
                time_s=start,
                end_s=start + b["duration_s"],
                reference_mrp=list(map(float, ref)),
            )
        )
    return dict(
        plan,
        burns=burns,
        departure_s=departure,
        step_s=step,
        tolerance_deg=0.05,
        rate_deg_s=0.005,
        settle_s=3.0,
        execution="whole",
    )


def prepare_navigation(plan):
    """Use the same absolute burn and observation clock in both execution modes."""
    lead, step = plan["departure_s"], plan["step_s"]
    if plan["flight_time_s"] > 10000:
        raise ValueError("整星联合变轨飞行时间上限为 10000 s")
    if plan.get("midcourse"):
        if not math.isclose(5 / step, round(5 / step), abs_tol=1e-8):
            raise ValueError("五帧定轨要求积分步长能整除 5 秒")
        plan["estimate_s"] = (
            lead + math.floor(plan["flight_time_s"] * 0.25 / step) * step
        )
        plan["correction_s"] = (
            lead + math.floor(plan["flight_time_s"] * 0.55 / step) * step
        )
        if (
            plan["estimate_s"] - 20 <= plan["burns"][0]["end_s"]
            or plan["correction_s"] - plan["estimate_s"] < LEAD_S + step
            or plan["burns"][1]["time_s"] - plan["correction_s"] < LEAD_S
        ):
            raise ValueError("飞行时间不足以完成定轨和两次调姿")


def departure_elements(r, v, mu):
    """Osculating inertial elements, with a defined origin for circular/equatorial states."""
    from .transfer import orbit_basis

    radius = np.linalg.norm(r)
    h = np.cross(r, v)
    if radius <= 0 or np.linalg.norm(h) < 1:
        raise ValueError("当前轨道无法确定轨道平面")
    n = h / np.linalg.norm(h)
    ecc = np.cross(v, h) / mu - r / radius
    e = float(np.linalg.norm(ecc))
    if e >= 1:
        raise ValueError("实时变轨需要闭合轨道")
    axis = float(1 / (2 / radius - np.dot(v, v) / mu))
    inc = math.degrees(math.atan2(math.hypot(*n[:2]), n[2]))
    node = (
        math.degrees(math.atan2(n[0], -n[1])) % 360
        if math.hypot(*n[:2]) > 1e-12
        else 0.0
    )
    basis = orbit_basis(inc, node)

    def angle(vector):
        x, y = basis @ vector
        return math.degrees(math.atan2(y, x)) % 360

    omega = angle(ecc) if e > 1e-12 else 0.0
    return axis, dict(
        initial_inclination_deg=inc,
        initial_raan_deg=node,
        initial_eccentricity=e,
        initial_arg_perigee_deg=omega,
        initial_true_anomaly_deg=(angle(r) - omega) % 360,
    )


def live_plan(params, now, cfg, state, engine, mu):
    """Predict the measured state once, then solve and execute in the inertial frame."""
    from .transfer import run_transfer
    from .finite_transfer import finite_transfer, integrate
    from .medium import EARTH_RADIUS_M

    step = cfg.step_s
    lead = math.ceil(LEAD_S / step) * step
    j2 = bool(
        cfg.values.get("propulsion_transfer_j2")
        or cfg.values.get("environment_profile") == "spice_wmm"
    )
    compensate = params.get("compensate_j2", False)
    if compensate and not j2:
        raise ValueError("请在整星模型配置中启用地球 J2 摄动后重新创建会话")
    if params.get("midcourse") and cfg.events:
        raise ValueError("中途定轨修正仅支持无注入工况")
    start = np.r_[
        state.r_BN_N,
        state.v_BN_N,
        engine.spacecraft_mass_kg + engine.propulsion_initial_propellant_kg,
    ]
    future = integrate(start, 0.0, lead, np.zeros(3), 0.0, [lead], j2=j2)[0][-1]
    r, v = future[:3], future[3:6]
    axis, initial = departure_elements(r, v, mu)
    method = params.get("method")
    elements = params.get("elements_mode", False)
    flight = params.get("flight_time_s") if method == "lambert" else None
    if elements:
        keys = (
            "target_semi_major_axis_km",
            "target_eccentricity",
            "target_inclination_deg",
            "target_raan_deg",
            "target_arg_perigee_deg",
            "target_true_anomaly_deg",
        )
        if method != "lambert" or any(key not in params for key in keys):
            raise ValueError("六根数模式请选兰伯特并填写完整的目标轨道")
        altitude = params[keys[0]] * 1000 - EARTH_RADIUS_M
        ideal = run_transfer(
            method,
            axis - EARTH_RADIUS_M,
            altitude,
            flight,
            params[keys[-1]],
            **initial,
            **{k: params[k] for k in keys[1:-1]},
        )
        plan = ideal["plan"]
    else:
        if method not in ("hohmann", "lambert") or "target_altitude_km" not in params:
            raise ValueError("请指定变轨方法和目标高度")
        if method == "hohmann" and initial["initial_eccentricity"] > 0.01:
            raise ValueError("霍曼模式需近圆轨道，椭圆轨道请选择兰伯特")
        radial = r / np.linalg.norm(r)
        normal = np.cross(r, v)
        normal /= np.linalg.norm(normal)
        basis = np.column_stack((radial, np.cross(normal, radial), normal))
        ideal = run_transfer(
            method,
            float(np.linalg.norm(r) - EARTH_RADIUS_M),
            params["target_altitude_km"] * 1000,
            flight,
            params.get("target_phase_deg", 0.0),
        )
        plan = ideal["plan"]
        # Convert the local circular solution before the finite-burn correction.
        # J2 is axisymmetric about inertial Z, not the orbit normal.
        for key in ("target_position_m", "target_velocity_m_s"):
            plan[key] = (basis @ plan[key]).tolist()
        plan["target_basis"] = basis.T[:2].tolist()
        for burn in plan["burns"]:
            burn["delta_v_m_s"] = (basis @ burn["delta_v_m_s"]).tolist()
        first = plan["burns"][0]
        dv = np.asarray(first["delta_v_m_s"]) + basis @ plan["initial_velocity_m_s"] - v
        first.update(delta_v_m_s=dv.tolist(), magnitude_m_s=float(np.linalg.norm(dv)))
        plan.update(
            total_delta_v_m_s=sum(b["magnitude_m_s"] for b in plan["burns"]),
            target_inclination_deg=initial["initial_inclination_deg"],
            target_raan_deg=initial["initial_raan_deg"],
        )
    from .transfer import orbit_basis, perifocal

    apses = perifocal(
        orbit_basis(initial["initial_inclination_deg"], initial["initial_raan_deg"]),
        initial["initial_arg_perigee_deg"],
    )
    plan.update(
        **initial,
        initial_basis=apses.tolist(),
        initial_semi_major_axis_m=axis,
        initial_altitude_m=axis - EARTH_RADIUS_M,
        initial_position_m=r.tolist(),
        initial_velocity_m_s=v.tolist(),
        live_departure=True,
        elements_mode=elements,
        midcourse=params.get("midcourse", False),
        j2=j2,
        compensate_j2=compensate,
    )
    departure = round(now / step) * step + lead
    if (
        not cfg.interactive_unbounded
        and departure + plan["flight_time_s"] + step > cfg.duration_s
    ):
        raise ValueError("剩余会话时长不足，请使用持续实时或延长运行时长")
    prepared = finite_transfer(ideal, engine, preview=True, command_step=step)
    plan = schedule(prepared["plan"], departure, step)
    prepare_navigation(plan)
    return plan


def transfer_readings(plan, row, *, geometry=False):
    """Evaluate the changing target at this frame, including command clock rounding."""
    from .transfer import kepler_state
    from components.thruster.model import G0

    t = row["time_s"]
    nav = plan.get("navigation", {})
    revised = bool(nav.get("applied") and t > nav["epoch_s"] + 1e-8)
    failed = t > plan.get("navigation_warning_s", math.inf) + 1e-8
    burns = plan["burns"]
    if not revised and "original_insertion" in plan:
        burns = [burns[0], plan["original_insertion"]]
    engine = plan["engine"]
    dry = engine["spacecraft_mass_kg"]
    fuel = row["propulsion.fuel_mass_kg"]
    used = max(0.0, engine["propulsion_initial_propellant_kg"] - fuel)
    dv = engine["propulsion_isp_s"] * G0 * math.log1p(used / (dry + fuel))
    eta = plan["departure_s"] + plan["flight_time_s"]
    axis = plan["target_semi_major_axis_m"]
    ecc = plan["target_eccentricity"]
    basis = np.asarray(plan["target_basis"])
    r, v, _ = kepler_state(axis, ecc, basis, plan["target_arrival_phase_deg"], t - eta)
    position = [row["orbit.position_m_" + k] for k in "xyz"]
    velocity = [row["orbit.velocity_m_s_" + k] for k in "xyz"]
    metrics = {
        "first_start_s": burns[0]["time_s"],
        "second_start_s": burns[-1]["time_s"],
        "target_altitude_m": plan["target_altitude_m"],
        "planned_fuel_kg": sum(b["propellant_kg"] for b in burns),
        "remaining_delta_v_m_s": max(0.0, sum(b["magnitude_m_s"] for b in burns) - dv),
        "arrival_s": eta,
        "position_error_m": math.dist(position, r),
        "velocity_error_m_s": math.dist(velocity, v),
        "navigation_status": -1
        if failed
        else 2
        if revised
        else int(plan.get("midcourse", False)),
        "navigation_rms_m": nav.get("position_rms_m", -1.0)
        if revised or failed
        else -1.0,
        "correction_start_s": burns[1]["time_s"] if revised else -1.0,
        "estimate_s": plan.get("estimate_s", -1.0),
        "compensate_j2": int(plan.get("compensate_j2", False)),
        "elements_mode": int(plan.get("elements_mode", False)),
    }
    if geometry:
        # A bounded set of positions from the finite-burn solver, not propagated
        # from the observed trail. Keep each archive window independently readable.
        path = plan["revised_positions_m" if revised else "planned_positions_m"]
        cache = plan.setdefault("_live_references", {})
        if revised not in cache:
            indices = np.linspace(0, len(path) - 1, 81).round().astype(int)
            cache[revised] = [[round(x, 2) for x in path[i]] for i in indices]
        metrics["navigation_warning"] = plan["navigation_warning"] if failed else ""
        metrics["reference_m"] = cache[revised]
        metrics["target_orbit"] = [axis, ecc, *basis.ravel().tolist()]
    return {"transfer." + key: value for key, value in metrics.items()}


def overlay_live_transfer(rows, plan, j2):
    for row in rows:
        row["transfer.j2"] = int(j2)
        if plan:
            row.update(transfer_readings(plan, row, geometry=True))
        else:
            for name in (
                "first_start_s",
                "second_start_s",
                "target_altitude_m",
                "planned_fuel_kg",
                "remaining_delta_v_m_s",
                "arrival_s",
                "position_error_m",
                "velocity_error_m_s",
                "navigation_rms_m",
                "correction_start_s",
                "estimate_s",
            ):
                row["transfer." + name] = -1.0
            for name in ("navigation_status", "compensate_j2", "elements_mode"):
                row["transfer." + name] = 0
            row["transfer.navigation_warning"] = ""
            row["transfer.reference_m"] = []
            row["transfer.target_orbit"] = []


def run_whole(standalone, preview=False, conductance=2.0, step=0.5):
    from sat_sim.bsk_engine.unified_native import (
        UnifiedNativeRuntime,
        UnifiedRuntimeConfig,
        WHOLE_UNIFIED_CAPABILITY_ID,
    )

    lead = LEAD_S
    if step not in (0.25, 0.5, 1.0):
        raise ValueError("整星变轨步长可选 0.25、0.5 或 1 秒")
    plan = schedule(standalone["plan"], lead, step)
    prepare_navigation(plan)
    events = ()
    if event := plan.get("event"):
        from sat_sim.bsk_engine.installed_thrusters import VALVE_CLOSED, THRUST_LOSS
        from sat_sim.bsk_engine.types import BSKEventSpec

        burn = plan["burns"][event["burn"] - 1]
        closed = event["kind"] == "closed"
        params = {"unit": event["unit"]}
        if not closed:
            params["loss_fraction"] = event["loss_fraction"]
        # The native effector acts on the interval ending at each recorder tick.
        start = burn["time_s"] + step
        end = math.ceil(burn["end_s"] / step) * step
        events = (
            BSKEventSpec(
                "transfer-unit",
                "fault" if closed else "degradation",
                VALVE_CLOSED if closed else THRUST_LOSS,
                "propulsion",
                start,
                end,
                params,
            ),
        )
        plan["event"] = dict(event, first_frame_s=start, last_frame_s=end)
    from subsystems.thermal.network_config import build_nominal_thermal_network_config

    panel = build_nominal_thermal_network_config().nodes["solar_panel"]
    plan.update(
        solar_panel_structure_conductance_w_k=conductance,
        solar_panel_min_k=panel.min_temp_k,
        solar_panel_max_k=panel.max_temp_k,
    )
    if preview:
        return {"plan": plan}
    engine = plan["engine"]
    radius = plan["earth_radius_m"] + plan["initial_altitude_m"]
    from .transfer import kepler_state

    _, _, anomaly = kepler_state(
        radius,
        plan.get("initial_eccentricity", 0.0),
        np.asarray(plan["initial_basis"]),
        plan.get("initial_true_anomaly_deg", 0.0),
        -lead,
    )
    values = dict(
        engine,
        solar_panel_structure_conductance_w_k=conductance,
        propulsion_enabled=True,
        orbit_radius_m=radius,
        inclination_deg=plan["initial_inclination_deg"],
        raan_deg=plan["initial_raan_deg"],
        eccentricity=plan.get("initial_eccentricity", 0.0),
        arg_perigee_deg=plan.get("initial_arg_perigee_deg", 0.0),
        initial_true_anomaly_rad=math.radians(anomaly),
        initial_pointing_error_deg=0.0,
        initial_body_rate_x_rad_s=0.0,
        initial_body_rate_y_rad_s=0.0,
        initial_body_rate_z_rad_s=0.0,
    )
    arrival_tick = math.ceil(
        max(lead + plan["flight_time_s"], plan["burns"][1]["end_s"]) / step
    )
    duration = (arrival_tick + 20) * step
    cfg = UnifiedRuntimeConfig(
        capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
        duration_s=duration,
        step_s=step,
        sample_s=step,
        adcs_only=False,
        values=values,
        events=events,
        transfer_plan=plan,
    )
    rows = UnifiedNativeRuntime(cfg).run().trace_rows
    if len(plan["burns"]) == 3:
        arrival_tick = math.ceil(
            max(lead + plan["flight_time_s"], plan["burns"][-1]["end_s"]) / step
        )
    return summarize(plan, rows, arrival_tick)


def summarize(plan, rows, arrival_tick):
    e = plan["engine"]
    dry = e["spacecraft_mass_kg"]
    frames = []
    burns = plan["burns"]
    for b in burns:
        b.update(actual_duration_s=0.0, actual_impulse_ns=0.0, actual_propellant_kg=0.0)
    for i, r in enumerate(rows):
        t = r["time_s"]
        y = np.array(
            [
                r["orbit." + key + "_" + a]
                for key in ("position_m", "velocity_m_s")
                for a in "xyz"
            ]
        )
        f = r["propulsion.total_thrust_n"]
        index = 0
        if f > 0.0 and i:
            start = rows[i - 1]["time_s"]
            index = sum(start >= b["time_s"] - 1e-8 for b in burns)
            b = burns[index - 1]
            b.setdefault("actual_start_s", start)
            b.setdefault(
                "pointing_error_deg", rows[i - 1]["attitude.truth.pointing_error_deg"]
            )
            b["actual_impulse_ns"] += f * (t - start)
            b["actual_duration_s"] += (
                max(r["propulsion.thrust_force_n_0"], r["propulsion.thrust_force_n_1"])
                * (t - start)
                / e["propulsion_thrust_n"]
            )
            b["actual_propellant_kg"] += (
                rows[i - 1]["propulsion.fuel_mass_kg"] - r["propulsion.fuel_mass_kg"]
            )
        frame = _frame(i, t, y, index)
        if event := plan.get("event"):
            frame["values"]["transfer.event_active"] = int(
                event["first_frame_s"] <= t <= event["last_frame_s"]
            )
        frame["values"].update(
            {
                k: v
                for k, v in r.items()
                if k.startswith(
                    (
                        "attitude.truth.",
                        "propulsion.",
                        "transfer.",
                        "eps.loads.",
                        "eps.battery_",
                        "eps.pdu.",
                        "thermal.node_conduction_net_solar_panel",
                    )
                )
                or k
                in (
                    "eps.solar_array_power_w",
                    "eps.net_power_w",
                    "mission.mode_code",
                    "mission.safe_reasons",
                    "label.power_safe_mode_engaged",
                    "thermal.safe",
                    "orbit.eclipse_factor",
                )
                or (k.startswith("thermal.") and k.endswith(("_temp_k", "_safe")))
            }
        )
        frame["values"]["propulsion.mass.total_kg"] = dry + r["propulsion.fuel_mass_kg"]
        frame["values"].update(transfer_readings(plan, r))
        frame["values"]["transfer.j2"] = int(plan.get("j2", False))
        if plan.get("midcourse"):
            frame["values"]["transfer.correction_active"] = int(
                index == 2 and len(burns) == 3
            )
        frames.append(frame)
    arrival = frames[arrival_tick]
    vals = arrival["values"]
    t = arrival["time_s"]
    # Compare both states at the same physical epoch, including clock rounding.
    dt = t - plan["departure_s"] - plan["flight_time_s"]
    radius = plan["earth_radius_m"] + plan["target_altitude_m"]
    from .transfer import kepler_state

    p, v, _ = kepler_state(
        radius,
        plan.get("target_eccentricity", 0.0),
        np.asarray(plan["target_basis"]),
        plan["target_arrival_phase_deg"],
        dt,
    )
    pos = [vals["orbit.position_m_" + a] for a in "xyz"]
    vel = [vals["orbit.velocity_m_s_" + a] for a in "xyz"]
    return dict(
        plan=plan,
        frames=frames,
        arrival=dict(
            sequence=arrival_tick,
            time_s=t,
            target_position_m=p.tolist(),
            target_velocity_m_s=v.tolist(),
            position_m=pos,
            velocity_m_s=vel,
            position_error_m=math.dist(pos, p),
            velocity_error_m_s=math.dist(vel, v),
            altitude_error_m=math.hypot(*pos) - math.hypot(*p),
            phase=frames[-1]["values"]["transfer.phase"],
            used_kg=vals["propulsion.propellant_used_kg"],
            remaining_kg=vals["propulsion.fuel_mass_kg"],
        ),
    )
