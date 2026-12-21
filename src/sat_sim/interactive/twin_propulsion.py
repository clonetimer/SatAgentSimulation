"""Short two-pulse V3 benchmark with an independent impulsive target."""
import math
from dataclasses import asdict

BURNS = (15., 40.)
ARRIVAL = 60.
RATING = 2.
ISP = 200.
WIDTH = 5.
OPEN, CLOSE, RISE, FALL = .6, .3, 1.2, .8


def installation(domain):
    inc = math.radians(domain.inclination_deg)
    values = dict(propulsion_thrust_n=RATING, propulsion_isp_s=ISP,
                  propulsion_valve_open_delay_s=OPEN, propulsion_valve_close_delay_s=CLOSE,
                  propulsion_thrust_rise_time_s=RISE, propulsion_thrust_fall_time_s=FALL,
                  initial_body_rate_x_rad_s=.0001, initial_body_rate_y_rad_s=0.,
                  initial_body_rate_z_rad_s=0.)
    for i in range(2):
        for axis, direction in zip("xyz", (0., math.cos(inc), math.sin(inc))):
            values[f"propulsion_thruster_{i}_direction_b_{axis}"] = direction
            values[f"propulsion_thruster_{i}_location_b_{axis}_m"] = (-1)**i*.5 if axis == "x" else 0.
    return values


def plan(domain):
    import numpy as np
    from components.thruster.model import G0
    from sat_sim.orbit.transfer import EARTH_MU_M3_S2 as mu, _propagate, orbit_basis
    from sat_sim.orbit.whole_transfer import departure_elements
    radius = 6378137. + 1000 * domain.altitude_km
    basis = orbit_basis(domain.inclination_deg, 0.)
    state = np.r_[radius*basis[0], math.sqrt(mu/radius)*basis[1]]
    mass = domain.spacecraft_mass_kg + domain.propellant_kg
    width = WIDTH + CLOSE - OPEN + (FALL - RISE)/2
    used = 2*RATING*width/(ISP*G0)
    t = 0.
    path, burns = [], []
    for start in BURNS:
        center = start + OPEN + RISE/2 + width/2
        arc, _ = _propagate(state, np.linspace(t, center, 40))
        path.extend(arc[:, :3].tolist())
        state = arc[-1].copy()
        dv = ISP*G0*math.log(mass/(mass-used))
        state[3:] += dv*basis[1]
        mass -= used
        t = center
        burns.append(dict(time_s=start, duration_s=WIDTH, end_s=start+WIDTH+CLOSE+FALL,
                          reference_mrp=[0., 0., 0.], magnitude_m_s=dv, propellant_kg=used))
    arc, _ = _propagate(state, np.linspace(t, ARRIVAL, 40))
    path.extend(arc[:, :3].tolist())
    axis, elements = departure_elements(arc[-1,:3], arc[-1,3:], mu)
    angle = math.radians(elements["initial_arg_perigee_deg"])
    a, b = math.cos(angle), math.sin(angle)
    target = np.array([[a,b],[-b,a]]) @ basis
    return dict(recovery_target=arc[-1].tolist(), recovery_axis=basis[1].tolist(), earth_mu_m3_s2=mu, burns=burns, departure_s=BURNS[0],
                flight_time_s=ARRIVAL-BURNS[0], target_semi_major_axis_m=axis,
                target_altitude_m=axis-6378137., target_basis=target.tolist(),
                target_eccentricity=elements["initial_eccentricity"],
                target_arrival_phase_deg=elements["initial_true_anomaly_deg"],
                engine=dict(spacecraft_mass_kg=domain.spacecraft_mass_kg,
                            propulsion_initial_propellant_kg=domain.propellant_kg, propulsion_isp_s=ISP),
                planned_positions_m=path, tolerance_deg=1., rate_deg_s=.1, settle_s=1.)


RETRY_FIELDS = ("transfer.retry_ready", "transfer.retry_start", "transfer.retry_status",
                "transfer.retry_attempt", "transfer.retry_interrupted", "transfer.retry_reason")
FIELDS = (
    "propulsion.fuel_mass_kg", "propulsion.propellant_used_kg", "propulsion.burn_active",
    "propulsion.burn_permitted", "propulsion.total_thrust_n", "propulsion.burn_command_on_time_s",
    "propulsion.fuel_mass_dot_kg_s", "propulsion.electrical_power_w", "propulsion.impulse_ns",
    "transfer.phase", "transfer.arrival_s", "transfer.position_error_m", "transfer.velocity_error_m_s",
    "transfer.remaining_delta_v_m_s", "transfer.first_start_s", "transfer.second_start_s",
    *(f"orbit.{kind}_{axis}" for kind in ("position_m", "velocity_m_s") for axis in "xyz"),
)


def impulse(used):
    # Both installed units use the same constant Isp. Use the native integrated
    # mass, not a rectangular approximation from 0.5-second telemetry.
    from components.thruster.model import G0
    return used * ISP * G0


CONTROL = ("_issued", "_issued_at_s", "_issued_duration_s", "ends", "feed_open",
           "mission_inhibit", "thruster_authorized", "manual_request_status")
STATUS = ("permissionStatusOutMsg", "burnStatusOutMsg", "inhibitOutMsg")


def components(modules):
    return tuple(modules[k] for k in ("propulsion_controller", "propulsion_thruster_valve",
        "propulsion_interval", "propulsion_fuel_tank", "transfer_guidance"))


def capture(sc, modules):
    c, valve, interval, tank, g = components(modules)
    mass = sc.dynManager.getStateObject(tank.getNameOfMassState()).getState()[0][0]
    def command(msg):
        return [msg.timeWritten(), list(msg().OnTimeRequest)[:len(c.on_time_s)]]
    return dict(
        **({"retry": dict(g.retry)} if hasattr(g,"retry") and (g.profile.policy != "stop" or g.profile.repeated) else {}),
        mass=mass, impulse=modules["prop_events"].impulse if "prop_events" in modules else impulse(g.plan["engine"]["propulsion_initial_propellant_kg"]-mass),
        control={k:getattr(c,k) for k in CONTROL}, widths=list(c.on_time_s),
        start=c.burn_start_s if math.isfinite(c.burn_start_s) else None,
        status=[getattr(c,k).read().deviceStatus for k in STATUS],
        command=command(valve.input), output=command(interval.effector.cmdsInMsg),
        windows=[asdict(w) for w in valve.windows], last_input=valve.last_input,
        previous=interval.previous, last_command=interval.last_command,
        ends=interval.ends, fractions=interval.fractions, ramps=[asdict(t) for t in interval.ramps],
        phase=g.phase, index=g.index, settled=g.settled, reference=list(g.reference.sigma_R0N),
        burns=g.plan["burns"], arrival=g.plan["departure_s"]+g.plan["flight_time_s"])


def restore(clock, state, sc, modules):
    from components.thruster.model import ThrusterTransient
    from components.thruster.native_valve import ValveWindow
    c, valve, interval, tank, g = components(modules)
    if "retry" in state:
        g.retry = dict(state["retry"])
        if g.retry["start"] >= 0 or g.retry.get("attempt", 0) > 1:
            g.plan = dict(g.plan, burns=state["burns"])
    if state["previous"] != clock or g.plan["burns"] != state["burns"]:
        raise ValueError("变轨时钟或点火计划与快照不一致")
    sc.dynManager.getStateObject(tank.getNameOfMassState()).setState([[state["mass"]]])
    payload = tank.fuelTankOutMsg.read()
    payload.fuelMass = state["mass"]
    tank.fuelTankOutMsg.write(payload, clock)
    for k in CONTROL:
        setattr(c, k, state["control"][k])
    c.on_time_s = tuple(state["widths"])
    c.burn_start_s = math.inf if state["start"] is None else state["start"]
    for k, value in zip(STATUS, state["status"], strict=True):
        msg = getattr(c,k)
        payload = msg.read()
        payload.deviceStatus = value
        msg.write(payload, clock)
    for msg, (stamp, widths) in ((c.commandOutMsg,state["command"]), (valve.output,state["output"])):
        payload = msg.read()
        values = list(payload.OnTimeRequest)
        values[:len(widths)] = widths
        payload.OnTimeRequest = values
        msg.write(payload, stamp)
    valve.windows = [ValveWindow(**w) for w in state["windows"]]
    valve.last_input = state["last_input"]
    for key in ("previous","last_command","ends","fractions"):
        setattr(interval,key,state[key])
    interval.ramps = [ThrusterTransient(**t) for t in state["ramps"]]
    g.phase, g.index, g.settled = state["phase"], state["index"], state["settled"]
    g.reference.sigma_R0N = state["reference"]
    # Guidance executes before the spacecraft on the first resumed tick.
    payload = sc.scStateOutMsg.read()
    for key, name in (("sigma_BN", sc.hub.nameOfHubSigma), ("omega_BN_B", sc.hub.nameOfHubOmega)):
        setattr(payload, key, [v[0] for v in sc.dynManager.getStateObject(name).getState()])
    sc.scStateOutMsg.write(payload, clock)
    if capture(sc, modules) != state:
        raise ValueError("变轨快照回读不一致")
