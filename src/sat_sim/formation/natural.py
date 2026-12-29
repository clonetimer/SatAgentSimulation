"""V4 four-spacecraft comparison. Initial design only, only F applies thrust."""

import math
import numpy as np

from .fleet import Fleet, Layout, Member
from .reshape import Switch

R = 6378136.6
MU = 398600436000000.0
J2 = math.sqrt(5) * 4.841692638330e-4
A = R + 500000.0
N = math.sqrt(MU / A**3)


def rhs(t, x):
    r = x[:3]
    d2 = r @ r
    g = (
        -MU
        * r
        / d2**1.5
        * (1 + 1.5 * J2 * R**2 / d2 * (np.array([1, 1, 3]) - 5 * r[2] ** 2 / d2))
    )
    return np.r_[x[3:], g]


def shifted(chief, distance):
    # Same J2 solution evaluated slightly earlier/later. Keep a nonsingular
    # mean argument of latitude when converting the shifted state to elements.
    from scipy.integrate import solve_ivp

    x = solve_ivp(
        rhs,
        (0, distance / (A * N)),
        np.concatenate(chief.initial(R, MU)),
        method="DOP853",
        rtol=2e-13,
        atol=1e-10,
    ).y[:, -1]
    return elements(x)


def elements(x):
    r, v = x[:3], x[3:]
    h = np.cross(r, v)
    node = np.cross([0, 0, 1], h)
    p = node / np.linalg.norm(node)
    q = np.cross(h / np.linalg.norm(h), p)
    evec = np.cross(v, h) / MU - r / np.linalg.norm(r)
    e = np.linalg.norm(evec)
    w = math.atan2(evec @ q, evec @ p)
    nu = math.atan2(r @ q, r @ p) - w
    E = math.atan2(math.sqrt(1 - e * e) * math.sin(nu), e + math.cos(nu))
    return dict(
        altitude_km=(1 / (2 / np.linalg.norm(r) - (v @ v) / MU) - R) / 1000,
        inclination_deg=math.degrees(math.acos(h[2] / np.linalg.norm(h))),
        phase_deg=math.degrees(w + E - e * math.sin(E)) % 360,
        raan_deg=math.degrees(math.atan2(p[1], p[0])) % 360 % 360,
        eccentricity=float(e),
        periapsis_deg=math.degrees(w),
    )


def longitude_rate(spec):
    # Fit longitude drift together with periodic terms to suppress short period
    # biases. Only the initial semi-major axes are tuned, never the propagated states.
    from scipy.integrate import solve_ivp

    u = np.linspace(0, 6 * math.pi, 241)
    t = u / N
    r = solve_ivp(
        rhs,
        (0, t[-1]),
        np.concatenate(spec.initial(R, MU)),
        t_eval=t,
        method="DOP853",
        rtol=1e-12,
        atol=1e-8,
    ).y[:3]
    angle = np.unwrap(
        np.arctan2(
            r[1] * math.cos(math.radians(51.6)) + r[2] * math.sin(math.radians(51.6)),
            r[0],
        )
    )
    X = np.stack(
        [u, np.ones_like(u)]
        + [fn(k * u) for k in range(1, 5) for fn in (np.sin, np.cos)],
        axis=1,
    )
    return np.linalg.lstsq(X, angle, rcond=None)[0][0]


def secular_rates(states):
    """Fit nodal and mean-latitude rates in rad/s, removing orbital harmonics."""
    from scipy.integrate import solve_ivp

    t = np.linspace(0, 12 * math.pi / N, 481)

    def dynamics(_, y):
        s = y.reshape(-1, 6)
        r = s[:, :3]
        d2 = np.sum(r * r, axis=1, keepdims=True)
        acc = (
            -MU
            * r
            / d2**1.5
            * (
                1
                + 1.5 * J2 * R**2 / d2 * (np.array([1, 1, 3]) - 5 * r[:, 2:] ** 2 / d2)
            )
        )
        return np.concatenate((s[:, 3:], acc), axis=1).ravel()

    sol = solve_ivp(
        dynamics,
        (0, t[-1]),
        np.asarray(states).ravel(),
        t_eval=t,
        method="DOP853",
        rtol=2e-13,
        atol=1e-10,
    )
    if not sol.success:
        raise ValueError("J₂ 初态设计积分失败")
    s = sol.y.T.reshape(len(t), -1, 6)
    r, v = s[:, :, :3], s[:, :, 3:]
    h = np.cross(r, v)
    h /= np.linalg.norm(h, axis=2, keepdims=True)
    node = np.unwrap(np.arctan2(h[:, :, 0], -h[:, :, 1]), axis=0)
    u = np.unwrap(np.arctan2(r[:, :, 2], np.cross(h, r)[:, :, 2]), axis=0)
    e = np.cross(v, np.cross(r, v)) / MU - r / np.linalg.norm(r, axis=2, keepdims=True)
    nu = np.arctan2(np.sum(h * np.cross(e, r), axis=2), np.sum(e * r, axis=2))
    ecc = np.linalg.norm(e, axis=2)
    E = np.arctan2(np.sqrt(1 - ecc**2) * np.sin(nu), ecc + np.cos(nu))
    mean = u + E - nu - ecc * np.sin(E)
    # Use a common fitted phase, avoiding a time-dependent frame rotation.
    freq = N
    for _ in range(3):
        design = np.column_stack(
            [t, np.ones_like(t)]
            + [fn(k * freq * t) for k in range(1, 7) for fn in (np.sin, np.cos)]
        )
        rates = np.linalg.lstsq(
            design, np.stack([mean, node], axis=2).reshape(len(t), -1), rcond=None
        )[0][0].reshape(-1, 2)
        freq = rates[0, 0]
    return rates


def invariant(members):
    """Match two secular rates at fixed initial positions and radial speeds."""
    states = np.array([np.concatenate(m.initial(R, MU)) for m in members])
    r, v = states[1:, :3], states[1:, 3:]
    normal = np.cross(r, v)
    normal /= np.linalg.norm(normal, axis=1, keepdims=True)
    tangent = np.cross(normal, r / np.linalg.norm(r, axis=1, keepdims=True))
    step = 0.001
    for _ in range(5):
        trials = np.tile(states[1:], (2, 1))
        trials[:3, 3:] += step * tangent
        trials[3:, 3:] += step * normal
        rates = secular_rates(np.vstack((states, trials)))
        residual = rates[1:4] - rates[0]
        if np.max(abs(residual)) < 1e-15:
            return [members[0]] + [
                m.model_copy(update=elements(s))
                for m, s in zip(members[1:], states[1:], strict=True)
            ]
        jac = np.stack([rates[4:7] - rates[1:4], rates[7:] - rates[1:4]], axis=2) / step
        delta = np.linalg.solve(jac, -residual[..., None])[..., 0]
        v += delta[:, 0:1] * tangent + delta[:, 1:] * normal
    raise ValueError("J₂ 长期变化率匹配未收敛")


def preset(case, duration):
    from .fleet import FOCUS_END_S, QUARTER_S

    long_study = duration in (FOCUS_END_S, QUARTER_S)
    kind = {"D": "triangle", "E": "ring", "G": "triangle", "H": "ring"}.get(
        case, "train"
    )
    layout = Layout(
        count=4, kind=kind, scale_km=1, altitude_km=500, inclination_deg=51.6
    )
    params = list(layout.generate())
    if kind == "train":
        for x, d in zip(params, [0, -2000, -1000, 1000]):
            x.update(phase_deg=math.degrees(d / A) % 360)
    members = [
        Member(name=f"卫星 {i + 1}", mass_kg=mass, spin_deg_s=0.01 * i, **x)
        for i, (mass, x) in enumerate(zip([105, 91, 92, 93], params))
    ]
    if case == "C":
        for i, d in enumerate([-2000, -1000, 1000], 1):
            members[i] = members[i].model_copy(update=shifted(members[0], d))
    elif case in ("G", "H"):
        members = invariant(members)
    elif kind != "train":
        rate = longitude_rate(members[0])
        for i in range(1, 4):
            for _ in range(2):
                da = (longitude_rate(members[i]) - rate) * 2 * A / 3
                members[i] = members[i].model_copy(
                    update=dict(altitude_km=members[i].altitude_km + da / 1000)
                )
    active = case == "F"
    control = (
        Switch(
            kind="train",
            scale_km=1,
            earliest_s=0,
            clearance_m=100,
            pulsed=True,
            economy=True,
            pulse_guard=True,
            roe_hold=True,
            wheel_power=True,
            adaptive_unload=True,
            predictive=True,
            tracking="single",
            drive_w=2,
            schedule_service=True,
        )
        if active
        else None
    )
    return Fleet(
        scenario="fleet",
        natural_case=case,
        j2=case != "A",
        maintain=active or duration == 2592000 or long_study,
        geometry_hold=duration == 2592000 or long_study,
        geometry_fuel=duration == 2592000 or long_study,
        weekly_budget=long_study,
        adaptive_burns=long_study,
        safety_first=duration == FOCUS_END_S,
        switch=control,
        layout=layout,
        satellites=members,
        duration_s=duration,
        step_s=5,
    )
