"""Six body-fixed nozzles sharing a single thrust budget on each deputy."""

from types import SimpleNamespace
import numpy as np
from .triangle import NOZZLES, VALVE
from .valves import Jet, area, segments
from .dynamics import body_matrix

MOMENTS = np.cross(0.005 * np.roll(NOZZLES, 1, axis=1), NOZZLES)


def schedule(t, dt, demand, peak, available):
    if not peak or available <= 0:
        return []
    cfg = SimpleNamespace(**(vars(VALVE) | dict(max_thrust_n=peak * 2)))
    loss = cfg.open_s - cfg.close_s + (cfg.rise_s - cfg.fall_s) / 2
    widths = np.abs(demand) / peak
    widths[widths < cfg.min_pulse_s] = 0
    cost = loss + cfg.close_s + cfg.fall_s
    widths *= min(
        1.0,
        min(available / peak, dt - cost * np.count_nonzero(widths))
        / max(1e-16, widths.sum()),
    )
    widths[widths < cfg.min_pulse_s] = 0
    offset = (dt - widths.sum() - cost * np.count_nonzero(widths)) / 2
    result = []
    for i, w in enumerate(widths):
        if not w:
            continue
        nozzle = i if demand[i] > 0 else i + 3
        points, width = Jet().profile(t, dt, 0.0, cfg, schedule=(w + loss, offset))
        result.append(
            dict(
                nozzle=nozzle,
                profile=points,
                impulse_ns=area(points),
                open_s=t + offset + cfg.open_s,
                stop_s=t + offset + width + cfg.close_s + cfg.fall_s,
            )
        )
        offset += w + cost
    return result


def steer(env, key, slot, rotation, state, omega, t):
    """Use a fixed signed body axis for each leg. Do not chase correction noise."""
    plan = env.plan
    axis = None
    if plan.start <= t < plan.end - 180:
        desired = env.command_axes @ plan.feed[env.index, slot]
        length = np.linalg.norm(desired)
        if length > 1e-8:
            target = rotation.T @ desired / length
            tracking = env.config.switch.tracking == "single"
            choice = int(np.argmax(NOZZLES @ target))
            if tracking:
                # Select a nozzle transverse to both the home normal and hinge.
                side = 1 if env.config.switch.hinge == "Z" else 2
                choice = side if target[side] >= 0 else side + 3
            axis = env.primary.setdefault((env.stage, key), choice)
            direction = NOZZLES[axis]
            cross = np.cross(direction, target)
            sine = np.linalg.norm(cross)
            error = cross * (np.arctan2(sine, direction @ target) / max(sine, 1e-12))
            if tracking:
                # Rotate about the thrust axis without changing the thrust direction.
                sun = rotation[0]
                tangent = np.cross(direction, [1.0, 0.0, 0.0])
                twist = np.arctan2(tangent @ sun, sun[0])
                error += (
                    direction
                    * np.clip(twist, -0.35, 0.35)
                    * min(1.0, np.hypot(tangent @ sun, sun[0]) * 5)
                )
    if axis is None:
        mrp = np.array(state.sigma_BN)
        length = np.linalg.norm(mrp)
        error = -mrp * (4 * np.arctan(length) / max(length, 1e-12))
    inertia = env.specs[key].mass_kg * np.array([0.1, 0.08, 0.06])
    ceiling = 0.036
    if axis is None and env.config.switch.predictive and plan.end - 180 <= t < plan.end:
        # Exchange with the body while keeping 7.5% nominal wheel headroom.
        bank = env.buses[key].bank
        cfg = bank.cfg
        total = bank.speeds() * cfg.wheel_js + inertia * omega
        direction = error / max(np.linalg.norm(error), 1e-12)
        room = 0.925 * cfg.wheel_speed * cfg.wheel_js + np.sign(direction) * total
        ceiling = float(
            np.clip(
                np.min(room / np.maximum(1e-12, abs(inertia * direction))), 0.0, ceiling
            )
        )
    gain = min(0.05, ceiling / max(np.linalg.norm(error), 1e-12))
    cmd = inertia * min(0.18, 1 / env.config.step_s) * (
        gain * error - omega
    ) + np.cross(omega, inertia * omega)
    return cmd, axis, float(np.degrees(np.linalg.norm(error)))


def holding_impulse(position, velocity, mass, peak, tolerance, speed, dt):
    """Compare coast and the smallest useful centered pulse in each body axis."""
    bit = peak * VALVE.min_pulse_s
    horizon = max(45.0, 4 * dt)
    coast = position + horizon * velocity
    # A pulse delivered halfway through the current interval only acts over
    # the remaining horizon. Penalize residual speed as well as displacement.
    span = horizon - dt / 2
    weight = (horizon / 2) ** 2
    correction = -(span * coast + weight * velocity) / (span**2 + weight)
    trial = np.sign(correction) * np.maximum(abs(correction) * mass, bit)
    after = coast + span * trial / mass
    score = after**2 + weight * (velocity + trial / mass) ** 2
    safe = (
        (abs(position) < 0.30 * tolerance)
        & (abs(velocity) < 0.18 * speed)
        & (abs(position + velocity * (horizon * 2 / 3)) < 0.34 * tolerance)
    )
    return np.where(safe | (score >= coast**2 + weight * velocity**2), 0.0, trial)


def propagate(env, key, force, mass, exhaust, slot):
    dt = env.config.step_s
    t = env.index * dt
    sc, eff, reader = env.bodies[key], env.forces[key], env.readers[key]
    state = reader()
    rotation = body_matrix(state.sigma_BN)
    spec = env.specs[key]
    omega = np.array(state.omega_BN_B)
    # Hold initial inertial attitude. Control is sampled at the guidance tick.
    control = (
        -spec.mass_kg
        * np.array([0.1, 0.08, 0.06])
        * (0.18 * omega + 0.04 * np.array(state.sigma_BN))
    )
    geometric = env.config.geometry_hold
    firing = geometric or env.config.switch.pulsed
    economy = not geometric and env.config.switch.economy
    info = {}
    if economy:
        control, axis, error = steer(env, key, slot, rotation, state, omega, t)
        info = dict(primary=axis, command_error_deg=error)
    bus = env.buses.get(key)
    if bus:
        bus.begin(state, slot, info.get("primary"))
        if bus.power["protected"]:
            force = np.zeros(3)
            env.carry.pop(key, None)
    req = env.config.switch
    guard = (
        not geometric
        and req.pulse_guard
        and env.stage + 1 == len(env.route)
        and env.plan.captured is not None
        and t >= env.plan.end + 90
        and env.plan.since is not None
        and (not bus or not bus.power["protected"])
    )
    pulses = []
    if firing:
        demand = force * dt + env.carry.get(key, 0.0)
        body = rotation.T @ demand
        if guard and req.roe_hold:
            body = env.roe_state[key].impulse(
                rotation, mass, spec.thrust_limit_n, req.tolerance_m, req.speed_m_s, dt
            )
            info["predictive_hold"] = True
        elif guard:
            # Feedback already measures previous missed bits. Do not integrate
            # them a second time. Correct the backward difference to end velocity.
            error, rate = env.feedback[key]
            transform = rotation.T @ env.command_axes
            velocity = transform @ rate + rotation.T @ np.asarray(env.applied[key]) * (
                dt / (2 * mass)
            )
            body = holding_impulse(
                transform @ error,
                velocity,
                mass,
                spec.thrust_limit_n,
                req.tolerance_m,
                req.speed_m_s,
                dt,
            )
            info["predictive_hold"] = True
        elif economy:
            # Coalesce signed residuals until the next useful correction. Tighten
            # before capture to protect the relative-speed qualification window.
            threshold = min(0.04, 0.0004 * mass, 0.2 * spec.thrust_limit_n)
            link = env.config.switch.link
            if link and link.lifetime and t > env.plan.end + 90:
                # Limit quantization-driven reversals while station keeping.
                threshold = min(
                    threshold, 1.01 * VALVE.min_pulse_s * spec.thrust_limit_n
                )
            if abs(env.plan.end - t) < 90:
                threshold *= 0.55
            body[np.abs(body) < threshold] = 0.0
        pulses = schedule(t, dt, body, spec.thrust_limit_n, env.fuel[key] * exhaust)
        eff.extForce_N = [[0.0]] * 3
    else:
        eff.extForce_N = force[:, None].tolist()
    end = (t + dt) * 1000000000
    grid = segments(pulses, subdivisions=2) if pulses else [(end, dt, [], True)]
    vector = np.zeros(3)
    total = 0.0
    peak = 0.0
    indices = [p["nozzle"] for p in pulses]
    stamp = env.index * env.dt_ns
    for ns, span, levels, _ in grid:
        fb = np.array(levels) @ NOZZLES[indices] if levels else np.zeros(3)
        moment = np.array(levels) @ MOMENTS[indices] if levels else np.zeros(3)
        torque = control - moment
        torque *= min(1.0, 0.06 / max(1e-20, np.linalg.norm(torque)))
        peak = max(peak, float(np.linalg.norm(torque)))
        eff.extForce_B = fb[:, None].tolist()
        if bus:
            bus.drive(torque, moment, stamp, ns, np.asarray(reader().omega_BN_B))
            stamp = ns
        else:
            eff.extTorquePntB_B = (torque + moment)[:, None].tolist()
        amount = (sum(levels) if firing else np.linalg.norm(force)) * span
        sc.hub.mHub = mass - (total + amount / 2) / exhaust
        total += amount
        if levels:
            vector += body_matrix(reader().sigma_BN) @ fb * span
        if ns != end:
            sc.UpdateState(ns)
            if reader.timeWritten() != ns:
                raise RuntimeError("多星点火时钟不同步")
    if firing:
        cap = (0.35 if economy else 0.15) * spec.thrust_limit_n
        if guard or geometric:
            env.carry.pop(key, None)
        else:
            env.carry[key] = np.clip(demand - vector, -cap, cap)
    env.logs[key] = dict(
        **info, pulses=pulses, step_impulse_ns=float(total), peak_torque_nm=peak
    )
    return vector / dt if firing else force, float(total)
