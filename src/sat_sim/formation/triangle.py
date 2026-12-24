"""Three independent Basilisk hubs on one task. All baselines use chief RTN."""

from copy import copy
from itertools import combinations
from math import sqrt
from typing import Literal

import numpy as np
from pydantic import Field

from .dynamics import (
    Supply,
    Hold,
    Settings,
    Satellite,
    FormationEnv,
    axes,
    limited,
    body_matrix,
)
from .triangle_navigation import Receiver, TriangleNavigation
from .valves import Jet, area, segments, truncate
from types import SimpleNamespace

NOZZLES = np.vstack((np.eye(3), -np.eye(3)))
VALVE = SimpleNamespace(
    max_thrust_n=1.0,
    pulsed=True,
    compensate=True,
    min_pulse_s=0.1,
    open_s=0.04,
    close_s=0.03,
    rise_s=0.08,
    fall_s=0.06,
)


def centered_schedule(jet, t, dt, request):
    # Preview without advancing the real valve or spending its impulse carry.
    points, width = copy(jet).profile(t, dt, request, VALVE)
    delay = 0.0
    if width and jet.until < t and not jet.level and not points[-1][1]:
        first = sum(
            (b - a) * ((a - t) * (2 * u + v) + (b - t) * (u + 2 * v)) / 6
            for (a, u), (b, v) in zip(points, points[1:])
        )
        delay = max(
            0.0,
            min(
                dt / 2 - first / area(points), dt - width - VALVE.close_s - VALVE.fall_s
            ),
        )
    return width, delay


def centered_profile(jet, t, dt, request):
    return jet.profile(
        t, dt, request, VALVE, schedule=centered_schedule(jet, t, dt, request)
    )


class JetScatter(Settings):
    thrust_pct: float = Field(1.0, ge=0, le=20)
    axis_deg: float = Field(0.1, ge=0, le=10)
    open_ms: float = Field(2.0, ge=0, le=10)
    close_ms: float = Field(2.0, ge=0, le=9)
    rise_ms: float = Field(4.0, ge=0, le=20)
    fall_ms: float = Field(4.0, ge=0, le=18)
    seed: int = Field(17, ge=0, le=2147483647)


class JetBank:
    """Fixed nozzle errors, independent valve timing draws per firing."""

    def __init__(self, c, stream):
        self.c = c
        self.rng = np.random.default_rng(stream)
        self.plant = [Jet() for _ in NOZZLES]
        draw = np.clip(self.rng.normal(size=(6, 3)), -3, 3)
        self.gain = 1 + draw[:, 0] * c.thrust_pct / 100
        tangent = np.tan(np.radians(draw[:, 1:] * c.axis_deg))
        axes = (
            NOZZLES
            + tangent[:, 0, None] * np.roll(NOZZLES, 1, axis=1)
            + tangent[:, 1, None] * np.roll(NOZZLES, 2, axis=1)
        )
        self.axes = axes / np.linalg.norm(axes, axis=1)[:, None]
        self.valves = [VALVE] * 6

    def fire(self, k, t, dt, width, delay, nominal):
        if width:
            timing = np.array(
                [self.c.open_ms, self.c.close_ms, self.c.rise_ms, self.c.fall_ms]
            )
            values = (
                np.array([VALVE.open_s, VALVE.close_s, VALVE.rise_s, VALVE.fall_s])
                + np.clip(self.rng.normal(size=4), -3, 3) * timing * 0.001
            )
            values[0] = min(values[0], width + values[1])
            self.valves[k] = SimpleNamespace(
                **(
                    vars(VALVE)
                    | dict(
                        zip(("open_s", "close_s", "rise_s", "fall_s"), values.tolist())
                    )
                )
            )
        valve = self.valves[k]
        jet = self.plant[k]
        points, _ = jet.profile(t, dt, 0.0, valve, schedule=(width, delay))
        record = {}
        if width or area(points) or area(nominal):
            record = dict(
                gain=float(self.gain[k]),
                axis_b=self.axes[k].tolist(),
                delay_s=delay,
                timing_s=[valve.open_s, valve.close_s, valve.rise_s, valve.fall_s],
                nominal_profile=nominal,
            )
        return [[a, float(u * self.gain[k])] for a, u in points], record


def joint_correction(edges):
    """Additional RTN accelerations from a common pre-actuation snapshot."""
    # Blend in after acquisition. Keep large manoeuvres on the original law.
    weight = min(
        1.0, max(0.0, (0.12 - max(e["error_m"] for e in edges.values())) / 0.08)
    )
    result = {key: np.zeros(3) for key in ("deputy", "third")}
    if not weight:
        return result
    for key, edge in edges.items():
        origin, end = key.split("-")
        # Project the tracking residual, not the rotating baseline itself.
        dv = np.subtract(edge["v_rtn_m_s"], edge["target_v_rtn_m_s"])
        predicted = np.asarray(edge["error_rtn_m"]) + 16.0 * dv
        norm = float(np.linalg.norm(predicted))
        # Soft guard inside the 30 mm envelope leaves room for impulse quantization.
        guard = max(0.0, 1.0 - 0.012 / max(norm, 1e-12))
        gain = 0.002 * guard
        if origin != "chief":
            # Share the differential command equally without moving the centroid.
            gain = 0.00075 + gain / 2
            result[origin] += weight * gain * predicted
        result[end] -= weight * gain * predicted
    return result


def fuel_plan(frame, basis, feeds, masses, dt, reserve=0.0):
    """One pulse or coast per deputy, receding 16 s local RTN forecast."""
    names = ("deputy", "third")
    edges = frame["relative"]["edges"]
    horizon = 16.0
    # Just above the existing modulator threshold, including time roundoff.
    impulse = VALVE.max_thrust_n / 2 * VALVE.min_pulse_s + 1e-8
    choices = np.vstack((np.zeros(3), NOZZLES)) * impulse
    candidates = []
    for name in names:
        edge = edges["chief-" + name]
        velocity = np.subtract(edge["v_rtn_m_s"], edge["target_v_rtn_m_s"])
        # Unpowered relative acceleration near reference is minus feedforward.
        coast = -basis @ feeds[name]
        axes_n = choices @ body_matrix(frame[name]["sigma_bn"]).T
        dv = axes_n @ basis.T / masses[name]
        pos = (
            edge["error_rtn_m"]
            + velocity * horizon
            + 0.5 * coast * horizon**2
            + dv * (horizon - dt / 2)
        )
        candidates.append((pos, velocity + coast * horizon + dv, axes_n))

    def score(pos, vel):
        r2 = np.sum(pos * pos, axis=-1)
        return (
            np.maximum(np.sqrt(r2) - (0.015 - reserve), 0) ** 2
            + 0.004 * r2
            + 7.0**2 * np.sum(vel * vel, axis=-1)
        )

    p, v, a = candidates[0]
    q, w, b = candidates[1]
    # Penalize commanded impulse (propellant proportional at common Isp).
    price = 0.004**2 * np.linalg.norm(choices, axis=1) / impulse
    cost = (
        (score(p, v) + price)[:, None]
        + (score(q, w) + price)[None, :]
        + score(q[None, :, :] - p[:, None, :], w[None, :, :] - v[:, None, :])
    )
    i, j = np.unravel_index(cost.argmin(), cost.shape)
    return {"deputy": a[i] / dt, "third": b[j] / dt}


class Triangle(Settings):
    scenario: Literal["triangle"]
    step_s: Literal[2] = 2
    duration_s: Literal[6000, 18000, 36000, 86400, 604800] = 18000
    side_m: float = Field(1000, ge=100, le=3000)
    j2: bool = False
    drive: Literal["ideal", "jets", "events"] = "ideal"
    geometry: Literal["fixed", "periodic"] = "fixed"
    coordinated: bool = False
    fuel_predictive: bool = False
    jet_scatter: JetScatter | None = None
    triangle_nav: TriangleNavigation | None = None
    schedule_service: bool = False
    supplies: tuple[Supply, Supply, Supply] = Field(
        strict=False, default_factory=lambda: (Supply(), Supply(), Supply())
    )
    wheel_mode: Literal["equivalent", "wheels", "unload", "adaptive"] = "equivalent"
    compensate_events: bool = False
    offset_mm: float = Field(5, ge=0, le=50)
    maintain: bool = True
    altitude_km: float = Field(500, ge=300, le=900)
    force_limit_n: Literal[0.5] = 0.5
    initial_error_m: float = Field(5, ge=0, le=10)


class TriangleEnv(FormationEnv):
    def reset(self):
        c = self.config
        members = {
            name: Satellite(altitude_km=c.altitude_km, mass_kg=mass)
            for name, mass in zip(("chief", "deputy", "third"), (100, 80, 80))
        }
        self.mass = {name: spec.mass_kg for name, spec in members.items()}
        self.targets = {
            "chief": np.zeros(3),
            "deputy": np.array([0, c.side_m, 0]),
            "third": np.array([0, c.side_m / 2, sqrt(3) * c.side_m / 2]),
        }
        self.j2 = c.j2
        self.jets = {k: [Jet() for _ in NOZZLES] for k in ("deputy", "third")}
        self.scatter = {}
        if c.jet_scatter:
            if c.drive != "events":
                raise ValueError("三星推力器离散需要喷口事件积分")
            self.scatter = {
                name: JetBank(c.jet_scatter, stream)
                for name, stream in zip(
                    self.jets, np.random.SeedSequence(c.jet_scatter.seed).spawn(2)
                )
            }
        self.logs = {}
        self.predicting = False
        self.receiver = (
            Receiver(c.triangle_nav, c.step_s, self.accel) if c.triangle_nav else None
        )
        self._create_fleet(members)
        self.banks = {}
        if c.wheel_mode != "equivalent":
            if c.drive != "events":
                raise ValueError("三星轮控需要喷口事件积分")
            from .wheels import WheelSet

            cfg = Hold(
                wheels=True, unload=c.wheel_mode in ("unload", "adaptive"), viscous=1e-6
            )
            for name in self.jets:
                bank = self.banks[name] = WheelSet(self.bodies[name], cfg, c.step_s)
                bank.native.ModelTag = name + "_wheels"
                self.sim.AddModelToTask("dynamics", bank.native, None, 110)
        self.supplies = dict(zip(members, c.supplies, strict=True))
        self.sim.InitializeSimulation()
        self.frame = self._advance()
        self.update_power(None)
        self.update_navigation()
        return self.frame

    def update_power(self, previous):
        dt = self.config.step_s if previous else 0
        for name, supply in self.supplies.items():
            now = self.frame[name]
            old = previous[name] if previous else {}
            if name in self.banks:
                bank = self.banks[name]
                c = bank.cfg
                rw = now["wheels"]
                last = old.get("wheels", {})
                power = np.full(3, c.idle_w)
                heat = power.copy()
                coil = (
                    float(bank.dipole @ bank.dipole) * c.coil_ohm / c.coil_am2_per_a**2
                )
                temp = np.array(
                    [
                        *last.get("wheel_c", [c.sink_c] * 3),
                        last.get("plate_c", c.sink_c),
                    ]
                )
                if dt:
                    ev = np.asarray(now["wheel_events"])
                    speeds = np.vstack([ev[:, :3], rw["speed_rad_s"]])
                    times = [old["time_ns"]] + [s[0] for s in now["samples"]]
                    durations = np.diff(times)[:, None] * 1e-9
                    work = ev[:, 3:6] * durations * (speeds[:-1] + speeds[1:]) / 2
                    power += np.maximum(work, 0).sum(0) / (dt * c.efficiency)
                    heat = power + (rw["loss_j"] - work.sum(0)) / dt
                    temp = bank.thermal_inverse @ (
                        bank.capacity_rate * temp
                        + np.array([*heat, coil + 0.6 * c.sink_c])
                    )
                rw.update(
                    power_w=power.tolist(),
                    heat_w=heat.tolist(),
                    wheel_c=temp[:3].tolist(),
                    plate_c=float(temp[3]),
                    coil_w=coil,
                    coil_wh=last.get("coil_wh", 0) + coil * dt / 3600,
                    energy_wh=(
                        np.asarray(last.get("energy_wh", [0.0] * 3)) + power * dt / 3600
                    ).tolist(),
                    load_w=float(power.sum() + coil),
                )
            prior = old.get("power", {})
            defer = False
            reserve = 0.0
            if (
                self.config.schedule_service
                and prior.get("shadow")
                and supply.service_w
            ):
                # Use only the previous frame to forecast time left in the umbra.
                r, v, h, basis = axes(old)
                radius = np.linalg.norm(r)
                phase = np.arctan2(basis[1, 0], -basis[0, 0])
                half = np.arccos(
                    min(
                        1.0,
                        np.sqrt(1 - (self.radius / radius) ** 2)
                        / np.hypot(basis[0, 0], basis[1, 0]),
                    )
                )
                left = max(0.0, (half - phase) * radius**2 / np.linalg.norm(h))
                # Guarantee the essential load through exit before spending on service.
                essential = supply.base_w + prior["adcs_w"]
                target = max(0.75, supply.release) * supply.capacity_wh
                reserve = target + (essential * left + supply.service_w * dt) / (
                    0.95 * 3600
                )
                defer = bool(
                    not prior["protected"]
                    and (
                        prior.get("deferred", False) or prior["remaining_wh"] < reserve
                    )
                )
            model = supply.model_copy(update={"service_w": 0.0}) if defer else supply
            power = now["power"] = model.advance(prior, now, self.radius, dt)
            power.update(
                deferred=defer,
                reserve_wh=float(reserve),
                scheduled_loss_s=prior.get("scheduled_loss_s", 0) + dt * int(defer),
                protection_loss_s=prior.get("protection_loss_s", 0)
                + dt * int(power["interval_protected"]),
            )

    def reference(self, role, t):
        if self.config.geometry == "fixed" or role == "chief":
            return self.targets[role], np.zeros(3), np.zeros(3), [0.0] * 6
        # Circular chief, first-order quasi-nonsingular ROE in chief RTN.
        # Equal a and mean longitude. Each projected circle has radius L.
        a = self.radius + 1000 * self.config.altitude_km
        n = sqrt(self.mu / a**3)
        phase = {"deputy": -np.pi / 2, "third": -np.pi / 6}[role]
        e = self.config.side_m / (2 * a)
        ex, ey = -e * np.cos(phase), e * np.sin(phase)
        ix, iy = -sqrt(3) * ey, sqrt(3) * ex
        c, s = np.cos(n * t), np.sin(n * t)

        def project(c, s):
            return a * np.array(
                [-ex * c - ey * s, 2 * (ex * s - ey * c), ix * s - iy * c]
            )

        target = project(c, s)
        return target, n * project(-s, c), -n * n * target, [0.0, 0.0, ex, ey, ix, iy]

    def initial_state(self, role, spec):
        r, v = spec.initial(self.radius, self.mu)
        _, _, h, basis = axes(dict(r_n_m=r, v_n_m_s=v))
        target, velocity, _, _ = self.reference(role, 0)
        offset = target.copy()
        offset[0] += {"chief": 0, "deputy": 1, "third": -1}[
            role
        ] * self.config.initial_error_m
        dr = basis.T @ offset
        omega = h / (r @ r)
        if self.config.geometry == "periodic":
            omega = self.rotation_rate(r, v, h, basis)
        return r + dr, v + np.cross(omega, dr) + basis.T @ velocity

    def accel(self, x):
        d = np.linalg.norm(x)
        a = -self.mu * x / d**3
        if self.j2:
            a += (
                1.5
                * self.mu
                * self.j2_coeff
                * self.radius**2
                / d**5
                * x
                * (5 * (x[2] / d) ** 2 - np.array([1, 1, 3]))
            )
        return a

    def rotation_rate(self, r, v, h, basis):
        return h / (r @ r) + basis[0] * ((self.accel(r) @ basis[2]) / (basis[1] @ v))

    def actuate(self, name, eff, force):
        from Basilisk.utilities.RigidBodyKinematics import C2MRP

        state = self.frame[name]
        b = body_matrix(state["sigma_bn"])
        r, v, h, q = axes(state)
        err = C2MRP(b.T @ q.T)
        rate = state["omega_bn_b_rad_s"] - b.T @ self.rotation_rate(r, v, h, q)
        torque = limited(-0.48 * err - 1.45 * rate, 0.06)
        eff.extTorquePntB_B = torque[:, None].tolist()
        dt = self.config.step_s
        t = self.index * dt
        if self.mass[name] <= 78:
            force = np.zeros(3)
        bank = self.scatter.get(name)
        directions = bank.axes if bank else NOZZLES
        records = []
        impulse = np.linalg.norm(force) * dt
        if self.config.drive != "ideal":
            for jet, request in zip(
                self.jets[name], np.maximum(NOZZLES @ b.T @ force, 0)
            ):
                hardware = {}
                if bank:
                    delay = 0.0
                    schedule = None
                    if self.config.compensate_events:
                        schedule = centered_schedule(jet, t, dt, float(request))
                        delay = schedule[1]
                    nominal, width = jet.profile(
                        t, dt, float(request), VALVE, schedule=schedule
                    )
                    points, hardware = bank.fire(
                        len(records), t, dt, width, delay, nominal
                    )
                elif self.config.drive == "events" and self.config.compensate_events:
                    points, width = centered_profile(jet, t, dt, float(request))
                else:
                    points, width = jet.profile(t, dt, float(request), VALVE)
                records.append(
                    dict(
                        width_s=width,
                        impulse_ns=area(points),
                        profile=points,
                        **hardware,
                    )
                )
            pulses = np.array([rec["impulse_ns"] for rec in records])
            impulse = pulses.sum()
            force = b @ directions.T @ pulses / dt
        dm = float(impulse) / (220 * 9.80665)
        if self.mass[name] - dm < 78:
            # The common tank cuts all jets off at the same physical time.
            available = (self.mass[name] - 78) * 220 * 9.80665
            if records:
                lo, hi = t, t + dt
                for _ in range(55):
                    mid = (lo + hi) / 2
                    if (
                        sum(area(truncate(j["profile"], mid)) for j in records)
                        > available
                    ):
                        hi = mid
                    else:
                        lo = mid
                for k, (jet, j) in enumerate(zip(self.jets[name], records)):
                    j["profile"] = truncate(j["profile"], lo) + [
                        [lo, 0.0],
                        [t + dt, 0.0],
                    ]
                    j["impulse_ns"] = area(j["profile"])
                    j["cutoff_s"] = lo
                    if bank:
                        bank.plant[k] = Jet()
                    jet.level = jet.carry = 0.0
                    jet.until = -1.0
                pulses = np.array([j["impulse_ns"] for j in records])
                impulse = pulses.sum()
                force = b @ directions.T @ pulses / dt
            else:
                force *= available / impulse
                impulse = available
            dm = self.mass[name] - 78
        self.bodies[name].hub.mHub = self.mass[name] - dm / 2
        self.mass[name] -= dm
        self.logs[name] = dict(
            jets=records, torque_nm=torque.tolist(), impulse_ns=float(impulse)
        )
        return force

    def observe(self):
        stamp, states = self._read_fleet()
        r, v, h, basis = axes(states["chief"])
        omega = self.rotation_rate(r, v, h, basis)
        refs = {name: self.reference(name, stamp * 1e-9) for name in states}
        edges = {}
        for origin, end in combinations(states, 2):
            dr = np.subtract(states[end]["r_n_m"], states[origin]["r_n_m"])
            dv = np.subtract(states[end]["v_n_m_s"], states[origin]["v_n_m_s"])
            pos = basis @ dr
            target = refs[end][0] - refs[origin][0]
            velocity = refs[end][1] - refs[origin][1]
            distance = float(np.linalg.norm(dr))
            edges[origin + "-" + end] = dict(
                range_m=distance,
                range_rate_m_s=float(dr @ dv) / distance if distance else None,
                r_rtn_m=pos.tolist(),
                v_rtn_m_s=(basis @ (dv - np.cross(omega, dr))).tolist(),
                target_rtn_m=target.tolist(),
                target_v_rtn_m_s=velocity.tolist(),
                length_error_m=distance - self.config.side_m,
                error_rtn_m=(pos - target).tolist(),
                error_m=float(np.linalg.norm(pos - target)),
            )
        rel = dict(edges=edges, max_error_m=max(e["error_m"] for e in edges.values()))
        for name, state in states.items():
            if self.config.geometry == "periodic":
                state["target_roe"] = refs[name][3]
            state["mass_kg"] = self.mass[name]
            if name in self.jets:
                if name in self.banks and not self.index:
                    state["wheels"] = self.banks[name].read(
                        np.array(state["omega_bn_b_rad_s"]), self.config.step_s
                    )
                q = axes(state)[3]
                cosine = (np.trace(body_matrix(state["sigma_bn"]).T @ q.T) - 1) / 2
                state.update(
                    self.logs.get(
                        name, dict(jets=[], torque_nm=[0.0] * 3, impulse_ns=0.0)
                    )
                )
                state.update(
                    pointing_deg=float(np.degrees(np.arccos(np.clip(cosine, -1, 1)))),
                    fuel_empty=self.mass[name] <= 78,
                    fuel_used_kg=80 - self.mass[name],
                )
        return dict(seq=self.index, time_ns=stamp, relative=rel, **states)

    def update_navigation(self):
        self.guidance = (
            self.receiver.sample(self.frame, self.rotation_rate)
            if self.receiver
            else self.frame["relative"]
        )

    def step(self):
        previous = self.frame
        self._step()
        self.update_power(previous)
        self.update_navigation()
        return self.frame

    def _step(self):
        if self.index * self.config.step_s >= self.config.duration_s:
            raise RuntimeError("本次仿真已结束")
        r, v, h, basis = axes(self.frame["chief"])
        omega = self.rotation_rate(r, v, h, basis)

        gravity = self.accel
        corrections = (
            joint_correction(self.guidance["edges"])
            if (self.config.coordinated or self.config.fuel_predictive)
            and self.config.maintain
            else {}
        )

        commands, feeds, nominal = {}, {}, {}
        for name in self.forces:
            force = np.zeros(3)
            if name != "chief" and self.config.maintain:
                edge = self.guidance["edges"]["chief-" + name]
                target = basis.T @ edge["target_rtn_m"]
                # Constant rotating offset: supply centripetal acceleration
                # minus differential gravity, plus damped relative feedback.
                feed = (
                    np.cross(omega, np.cross(omega, target))
                    - gravity(r + target)
                    + gravity(r)
                )
                velocity = np.array(edge["target_v_rtn_m_s"])
                if self.config.geometry == "periodic":
                    # Transport theorem including angular acceleration of the J2 RTN frame.
                    def spin(t):
                        pos = r + t * v
                        vel = v + t * gravity(r)
                        return self.rotation_rate(*axes(dict(r_n_m=pos, v_n_m_s=vel)))

                    alpha = (spin(0.05) - spin(-0.05)) / 0.1
                    acc = self.reference(name, self.index * self.config.step_s)[2]
                    feed += (
                        basis.T @ acc
                        + 2 * np.cross(omega, basis.T @ velocity)
                        + np.cross(alpha, target)
                    )
                feeds[name] = feed
                feedback = basis.T @ (
                    -0.0004 * np.array(edge["error_rtn_m"])
                    - 0.04 * (np.array(edge["v_rtn_m_s"]) - velocity)
                )
                nominal[name] = feed + feedback
                if corrections:
                    feedback += basis.T @ corrections[name]
                force = limited(
                    self.mass[name] * (feed + feedback), self.config.force_limit_n
                )
            commands[name] = force
        plan = {}
        if self.config.fuel_predictive and corrections:
            error = self.guidance["max_error_m"]
            # Hysteresis keeps acquisition and emergency recovery on the full controller.
            active = error < (0.027 if self.predicting else 0.018)
            if active and self.predicting:
                plan = fuel_plan(
                    dict(self.frame, relative=self.guidance),
                    basis,
                    feeds,
                    self.mass,
                    self.config.step_s,
                    self.frame["relative"]
                    .get("triangle_nav", {})
                    .get("links", {})
                    .get("guard", {})
                    .get("reserve_m", 0.0),
                )
                commands.update(plan)
            elif active:
                # Coast for one tick to settle any previous PWM request.
                commands.update({key: np.zeros(3) for key in feeds})
            self.predicting = active
        if self.predicting:
            for name in feeds:
                corrections[name] = basis @ (
                    commands[name] / self.mass[name] - nominal[name]
                )
        for name, eff in self.forces.items():
            force = commands[name]
            if name in self.jets and (self.config.j2 or self.config.drive != "ideal"):
                force = self.actuate(name, eff, force)
            if name in corrections and name in self.logs:
                if self.config.fuel_predictive:
                    self.logs[name]["predictive_phase"] = (
                        "predict"
                        if plan
                        else ("settle" if self.predicting else "capture")
                    )
                self.logs[name]["joint_accel_rtn_m_s2"] = corrections[name].tolist()
            self.applied[name] = force.tolist()
            eff.extForce_N = force.reshape(3, 1).tolist()
        if self.config.drive == "events":
            return self.integrate_events()
        self.index += 1
        self.frame = self._advance()
        return self.frame

    def unload_budget(self, name, state, bank, log):
        if self.config.wheel_mode != "adaptive":
            return 1.0
        # Circular osculating forecast, fixed +X Sun as in Supply.advance.
        r, v, h, basis = axes(state)
        radius = np.linalg.norm(r)
        rate = np.linalg.norm(h) / radius**2
        amplitude = np.hypot(basis[0, 0], basis[1, 0])
        limit = np.sqrt(max(0.0, 1 - (self.radius / radius) ** 2))
        wait = None
        duration = 0.0
        if amplitude > limit:
            half = np.arccos(limit / amplitude)
            phase = np.arctan2(basis[1, 0], basis[0, 0])
            wait = float((phase + np.pi - half) % (2 * np.pi) / rate)
            duration = float(2 * half / rate)
        p = state["power"]
        supply = self.supplies[name]
        # Keep estimated eclipse demand in reserve. Do not shed service loads.
        base = p["load_w"] - state["wheels"]["coil_w"]
        reserve = supply.trip + base * duration / (3600 * 0.95 * supply.capacity_wh)
        available = float(np.clip((p["soc"] - reserve) / 0.25, 0, 1))
        sun = float(
            np.clip((p["solar_w"] - base) / max(supply.array_w - base, 1e-6), 0, 1)
        )
        urgency = 0.0 if wait is None else max(0.0, 1 - wait / 600.0)
        ratio = float(max(abs(bank.speeds())) / bank.cfg.wheel_speed)
        # Keep the existing 20/10% latch and increase authority near saturation.
        budget = 0.06 + available * sun * (0.22 + 0.18 * urgency)
        budget = max(budget, float(np.clip((ratio - 0.45) / 0.30, 0, 1)))
        log["unload_plan"] = dict(
            shadow_in_s=wait, reserve_soc=reserve, speed_fraction=ratio, budget=budget
        )
        return budget

    def integrate_events(self):
        # Independent hubs. Only the shared final tick goes through the scheduler.
        start = self.index * self.dt_ns
        end = start + self.dt_ns
        arms = self.config.offset_mm * 0.001 * np.roll(NOZZLES, 1, axis=1)
        nominal_moments = np.cross(arms, NOZZLES)
        directions = {
            name: self.scatter[name].axes if self.scatter else NOZZLES
            for name in self.logs
        }
        moments = {name: np.cross(arms, axes_b) for name, axes_b in directions.items()}
        grids = {}
        for name, log in self.logs.items():
            sc, eff, msg = self.bodies[name], self.forces[name], self.readers[name]
            eff.extForce_N = [[0.0]] * 3
            mass = self.mass[name] + log["impulse_ns"] / (220 * 9.80665)
            log["samples"] = []
            if self.config.compensate_events:
                log["segment_control_nm"] = []
            grids[name] = list(segments(log["jets"], subdivisions=4))
            bank = self.banks.get(name)
            if bank:
                old = self.frame[name]
                magnetic = bank.unload(
                    old["r_n_m"],
                    body_matrix(old["sigma_bn"]),
                    self.radius,
                    budget=self.unload_budget(name, old, bank, log),
                )
                log["wheel_events"] = []
                stamp = start
            for ns, dt, forces, _ in grids[name]:
                dm = sum(forces) * dt / (220 * 9.80665)
                sc.hub.mHub = mass - dm / 2
                mass -= dm
                thrust = forces @ directions[name]
                moment = forces @ moments[name]
                eff.extForce_B = thrust[:, None].tolist()
                control = log["torque_nm"]
                if self.config.compensate_events:
                    # Predict from scheduled valve profiles, never from measured state after the burn.
                    predicted = moment
                    if self.scatter:
                        predicted = np.zeros(3)
                        for k, rec in enumerate(log["jets"]):
                            curve = rec.get("nominal_profile")
                            if curve:
                                end_s = ns / 1e9
                                cmd = (
                                    area(truncate(curve, end_s))
                                    - area(truncate(curve, end_s - dt))
                                ) / dt
                                predicted += cmd * nominal_moments[k]
                    control = limited(control - predicted, 0.06)
                    log["segment_control_nm"].append(control.tolist())
                if bank:
                    omega = np.array(msg().omega_BN_B)
                    gyro = np.cross(omega, bank.cfg.wheel_js * bank.speeds())
                    request = limited(control - magnetic + gyro, 0.06)
                    drag = bank.cfg.viscous * bank.speeds()
                    request = drag - limited(drag - request, 0.06)
                    bank.drive(request, dt, stamp, omega)
                    log["wheel_events"].append(
                        [
                            *bank.speeds(),
                            *[d.u_current for d in bank.devices],
                            *bank.clipped.tolist(),
                        ]
                    )
                    control = magnetic
                    stamp = ns
                eff.extTorquePntB_B = (moment + control)[:, None].tolist()
                if ns != end:
                    sc.UpdateState(ns)
                    if msg.timeWritten() != ns:
                        raise RuntimeError("从星点火事件时钟不一致")
                    raw = msg()
                    log["samples"].append([ns, *raw.sigma_BN, *raw.omega_BN_B])
        self.index += 1
        result = self._advance()
        for name, log in self.logs.items():
            prev = self.frame[name]
            now = result[name]
            samples = log["samples"]
            samples.append([end, *now["sigma_bn"], *now["omega_bn_b_rad_s"]])
            if name in self.banks:
                bank = self.banks[name]
                rw = now["wheels"] = bank.read(
                    np.array(now["omega_bn_b_rad_s"]), grids[name][-1][1]
                )
                events = np.asarray(log["wheel_events"])
                speeds = np.vstack([events[:, :3], rw["speed_rad_s"]])
                rates = np.vstack([prev["omega_bn_b_rad_s"], np.array(samples)[:, 4:]])
                durations = np.array([g[1] for g in grids[name]])[:, None]
                net = bank.cfg.wheel_js * np.diff(speeds + rates, axis=0)
                motor = events[:, 3:6] * durations
                loss = (
                    bank.cfg.viscous
                    * durations
                    * (speeds[1:] ** 2 + speeds[:-1] ** 2)
                    / 2
                )
                rw.update(
                    mean_motor_nm=(motor.sum(0) / self.config.step_s).tolist(),
                    actual_nm=(-net.sum(0) / self.config.step_s).tolist(),
                    mean_friction_nm=(
                        (net - motor).sum(0) / self.config.step_s
                    ).tolist(),
                    loss_j=loss.sum(0).tolist(),
                    speed_limited=events[:, 6:].any(0).tolist(),
                    peak_speed_rad_s=np.abs(speeds).max(0).tolist(),
                )
                for key in ("energy_wh", "power_w"):
                    rw.pop(key, None)
            initial = np.array(prev["omega_bn_b_rad_s"])
            delta = now["omega_bn_b_rad_s"] - initial
            b = body_matrix(prev["sigma_bn"])
            total = np.zeros(3)
            shift = np.zeros(3)
            peak = 0.0
            for row, (_, dt, forces, _) in zip(samples, grids[name], strict=True):
                nxt = body_matrix(row[1:4])
                impulse = (b + nxt) @ (forces @ directions[name]) * (dt / 2)
                total += impulse
                shift += impulse * (
                    (end - row[0]) * 1e-9 + dt / 2 - self.config.step_s / 2
                )
                b = nxt
                peak = max(
                    peak,
                    float(
                        np.linalg.norm(
                            row[4:] - initial - delta * ((row[0] - start) / self.dt_ns)
                        )
                    ),
                )
            if (
                self.receiver
                and self.receiver.c.links
                and (
                    self.receiver.c.links.resilient
                    or self.receiver.c.links.filtered_feedback
                )
            ):
                now["pulse_shift_n_m"] = (shift / self.mass[name]).tolist()
            now["force_n"] = (total / self.config.step_s).tolist()
            now["rate_ripple_rad_s"] = peak
            now["offset_impulse_nms"] = (
                np.array([j["impulse_ns"] for j in log["jets"]]) @ moments[name]
            ).tolist()
        self.frame = result
        return result
