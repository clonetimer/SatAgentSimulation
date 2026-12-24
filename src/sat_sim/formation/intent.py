"""Body-axis MAPPO. Intent is held on the same lossy timestamped edges as navigation."""

import numpy as np
from .geometry import LEFT, RIGHT, coast, gravity, response
from .minfuel import VALVE, WEEK_G, frames
from .mappo import SIGMA


def penalize(current, previous, fallback):
    # Proxy for wasted impulse: cancellation on the same nozzle pair in adjacent slots.
    cancelled = float(
        np.where(
            current * previous < 0, np.minimum(abs(current), abs(previous)), 0
        ).sum()
    )
    repeat = int(((abs(current).sum(1) > 1e-8) & (abs(previous).sum(1) > 1e-8)).sum())
    return cancelled, repeat, 2 * cancelled + 0.025 * repeat + 0.15 * bool(fallback)


def settle(policy, log, actual, t):
    wasted, repeats, cost = penalize(actual, policy.last_body, log.get("fallback"))
    policy.last_body = actual.copy()
    policy.extra += cost
    log.update(
        cancel_ns=wasted,
        repeated=repeats,
        action_cost=cost,
        net_score=policy.score - policy.extra,
    )
    policy.tx = (t, np.array(log.get("requested_body_ns", np.zeros((3, 3)))))


def features(policy, t, r, v, rot, steps):
    link = policy.links
    rows = []
    inbox = np.zeros((3, 3, 3))
    stamp, msg = policy.tx
    for j in range(3):
        i = j + 1
        mask = (LEFT == i) | (RIGHT == i)
        sign = np.where(LEFT[mask] == i, -1.0, 1.0)[:, None]
        lag = (t - link.last[mask])[:, None]
        dr = sign * link.dr[mask]
        dv = sign * link.dv[mask]
        acc = gravity(r[i] + dr) - gravity(r[i : i + 1])
        pos = np.vstack((r[i], r[i] + dr + lag * dv + 0.5 * lag**2 * acc))
        vel = np.vstack((v[i], v[i] + dv + lag * acc))
        future, _ = coast(pos, vel, steps)
        basis = frames(pos, vel, future)
        delta = future[:, 0, None] - future[:, 1:]
        dist = np.linalg.norm(delta, axis=2)
        err = dist / policy.target[mask] - 1
        h, k = np.unravel_index(abs(err).argmax(), err.shape)
        sensitivity = (
            basis[h + 1].T
            @ response(np.array([(h + 1) * 60.0 - 2.5]))[0]
            @ basis[0]
            @ rot[j]
        )
        direction = -np.sign(err[h, k]) * delta[h, k] @ sensitivity
        direction /= max(1.0, np.linalg.norm(direction))
        for edge in np.flatnonzero(mask):
            peer = int(LEFT[edge] + RIGHT[edge] - i)
            if peer and stamp >= 0 and link.last[edge] >= stamp:
                inbox[j, peer - 1] = msg[peer - 1]
        pressure = np.clip((abs(err[h, k]) - 0.044) / 0.005, 0, 2)
        busy = np.linalg.norm(inbox[j]) / 0.08
        rows.append(
            np.stack(
                [
                    direction * pressure,
                    direction * min(pressure, 1),
                    direction * pressure * busy,
                    direction * pressure * policy.used[j] / WEEK_G,
                    policy.last_body[j] / 0.08,
                ],
                axis=1,
            )
        )
    return np.array(rows), inbox


def decode(z, limit, cap):
    q = np.zeros_like(z)
    for j, row in enumerate(z):
        axis = int(abs(row).argmax())
        bit = limit[j] * VALVE.min_pulse_s * 1.00001
        if abs(row[axis]) > 0.95 and cap[j] >= bit:
            q[j, axis] = np.sign(row[axis]) * min(
                cap[j], bit + 0.06 * np.tanh(abs(row[axis]) - 0.95)
            )
    return q


def command(policy, info, t, r, v, mass, rot, isp, limit, fuel, window, steps):
    info.update(request_ns=[0.0] * 3, local_action=None)
    if policy.links.stale:
        return None
    x, inbox = features(policy, t, r, v, rot, min(95, steps))
    state = np.r_[1.0, x.ravel()]
    if policy.training:
        policy.settle_batch(info, state)
    mu = x @ policy.actor
    z = np.array([rng.normal(m, SIGMA) for rng, m in zip(policy.streams, mu)])
    if policy.training:
        policy.previous_action = (
            x,
            state,
            z,
            mu,
            policy.score - policy.extra,
            policy.slot,
        )
    cap = np.minimum(
        limit * 4.4,
        np.maximum(0, np.minimum(fuel, (WEEK_G - window) / 1000)) * isp * 9.80665,
    )
    q = decode(z, limit, cap)
    policy.decisions += 1
    info.update(
        state=x.tolist(),
        neighbor_ns=inbox.tolist(),
        axis_action=z.tolist(),
        local_mean=mu.tolist(),
        local_action=np.max(abs(z), axis=1).tolist(),
        requested_body_ns=q.tolist(),
        request_ns=abs(q).sum(1).tolist(),
    )
    out = np.zeros_like(r)
    out[1:] = np.einsum("sij,sj->si", rot, q) / mass[:, None]
    return out
