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


def live_plan(params, now, cfg, state, engine, mu):
    """Propagate to departure and solve in the instantaneous orbital plane."""
    from .transfer import run_transfer
    from .finite_transfer import finite_transfer, integrate
    from .medium import EARTH_RADIUS_M

    step = cfg.step_s
    lead = math.ceil(480 / step) * step
    start = np.r_[
        state.r_BN_N,
        state.v_BN_N,
        engine.spacecraft_mass_kg + engine.propulsion_initial_propellant_kg,
    ]
    future = integrate(start, 0.0, lead, np.zeros(3), 0.0, [lead])[0][-1]
    r, v = future[:3], future[3:6]
    radial = r / np.linalg.norm(r)
    normal = np.cross(r, v)
    if (
        np.linalg.norm(normal) < 1
        or np.linalg.norm(np.cross(v, normal) / mu - radial) > 0.01
    ):
        raise ValueError("实时变轨只支持近圆轨道，偏心率须不超过 0.01")
    normal /= np.linalg.norm(normal)
    basis = np.column_stack((radial, np.cross(normal, radial), normal))
    method = params.get("method")
    if method not in ("hohmann", "lambert") or "target_altitude_km" not in params:
        raise ValueError("请指定变轨方法和目标高度")
    flight = params.get("flight_time_s") if method == "lambert" else None
    ideal = run_transfer(
        method,
        float(np.linalg.norm(r) - EARTH_RADIUS_M),
        params["target_altitude_km"] * 1000,
        flight,
        params.get("target_phase_deg", 0.0),
    )
    ideal["plan"]["initial_velocity_m_s"] = (basis.T @ v).tolist()
    prepared = finite_transfer(ideal, engine, preview=True, command_step=step)
    departure = round(now / step) * step + lead
    plan = schedule(prepared["plan"], departure, step, basis)
    if (
        not cfg.interactive_unbounded
        and departure + plan["flight_time_s"] + step > cfg.duration_s
    ):
        raise ValueError("剩余会话时长不足，请使用持续实时或延长运行时长")
    return plan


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
    if plan.get("midcourse"):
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
    if plan["flight_time_s"] > 10000:
        raise ValueError("整星联合变轨飞行时间上限为 10000 s")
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
        if plan.get("midcourse"):
            nav = plan.get("navigation", {})
            if nav.get("applied") and t <= nav["epoch_s"]:
                frame["values"]["transfer.second_start_s"] = plan["original_insertion"][
                    "time_s"
                ]
                frame["values"]["transfer.planned_fuel_kg"] = (
                    burns[0]["propellant_kg"]
                    + plan["original_insertion"]["propellant_kg"]
                )
            if t >= nav.get("epoch_s", math.inf):
                frame["values"]["transfer.navigation_rms_m"] = nav["position_rms_m"]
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
