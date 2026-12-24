"""Frozen MAPPO residual on three independent one-orbit pulse searches."""

import numpy as np
from .geometry import LEFT, RIGHT, coast, response, gravity
from .minfuel import frames, VALVE, WEEK_G
from .mappo import SIGMA


def search(r, v, relative, rate, target, mass, rotation, limit, cap, action, steps):
    # The first row is this deputy. All peers are reconstructed from received packets.
    pos = np.vstack((r, r + relative))
    vel = np.vstack((v, v + rate))
    future, _ = coast(pos, vel, steps)
    basis = frames(pos, vel, future)
    delta = future[:, 0, None] - future[:, 1:]
    dist = np.linalg.norm(delta, axis=2)
    error = dist / target - 1
    deadband = 0.045 - 0.001 * action
    peak = float(abs(error).max())
    bit = limit * VALVE.min_pulse_s * 1.00001
    if peak <= deadband or cap < bit:
        return np.zeros(3), peak
    # Linearized edge response to each body-axis impulse. Minimize the worst
    # predicted excursion with a small impulse cost and a no-fire alternative.
    shift = (
        np.einsum(
            "tji,tjk,kl->til",
            basis[1:],
            response(np.arange(1, steps + 1) * 60.0 - 2.5),
            basis[0] @ rotation,
        )
        / mass
    )
    gradient = (
        np.einsum("tki,tij->tkj", delta / dist[:, :, None], shift)
        / target[None, :, None]
    )
    sizes = np.geomspace(bit, min(cap, max(bit, 0.08)), 16)
    impulses = np.r_[0.0, sizes, -sizes]
    pred = error[:, :, None, None] + gradient[:, :, :, None] * impulses
    loss = np.max(np.abs(pred), axis=(0, 1)) + 0.004 * np.abs(impulses)
    axis, k = np.unravel_index(loss.argmin(), loss.shape)
    q = np.zeros(3)
    q[axis] = impulses[k]
    return q, peak


def command(policy, info, t, r, v, mass, rot, isp, limit, fuel, window, steps):
    link = policy.links
    info.update(request_ns=[0.0] * 3, local_action=None)
    if link.stale:
        return None
    obs = link.observe(t, policy.target, policy.used)
    mu = obs @ policy.actor
    action = np.tanh([rng.normal(m, SIGMA) for m, rng in zip(mu, policy.streams)])
    q = np.zeros((3, 3))
    peaks = []
    for j in range(3):
        i = j + 1
        mask = (LEFT == i) | (RIGHT == i)
        sign = np.where(LEFT[mask] == i, -1.0, 1.0)[:, None]
        lag = (t - link.last[mask])[:, None]
        dr = sign * link.dr[mask]
        dv = sign * link.dv[mask]
        acceleration = gravity(r[i] + dr) - gravity(r[i : i + 1])
        cap = min(
            limit[j] * 4.4,
            max(0, min(fuel[j], (WEEK_G - window[j]) / 1000)) * isp[j] * 9.80665,
        )
        q[j], peak = search(
            r[i],
            v[i],
            dr + lag * dv + 0.5 * lag**2 * acceleration,
            dv + lag * acceleration,
            policy.target[mask],
            mass[j],
            rot[j],
            limit[j],
            cap,
            action[j],
            min(95, steps),
        )
        peaks.append(100 * peak)
    policy.decisions += 1
    info.update(
        state=obs.tolist(),
        local_action=action.tolist(),
        local_mean=mu.tolist(),
        requested_body_ns=q.tolist(),
        request_ns=np.abs(q).sum(1).tolist(),
        local_peak_pct=peaks,
    )
    out = np.zeros_like(r)
    out[1:] = np.einsum("sij,sj->si", rot, q) / mass[:, None]
    return out
