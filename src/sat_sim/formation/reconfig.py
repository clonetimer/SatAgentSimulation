"""One-orbit Basilisk spacecraftReconfig scheduling on the V4 fixed-jet plant."""

import numpy as np
from Basilisk.architecture import messaging
from Basilisk.fswAlgorithms import spacecraftReconfig
from Basilisk.utilities import orbitalMotion as om

from Basilisk.utilities import RigidBodyKinematics as rbk
from .dynamics import FormationEnv, body_matrix, limited, braking_slew, axes
from .valves import fire


INITIAL = [3300.0, -0.0002, 0.0001, 0.0004, -0.0001, 0.0002]
TARGET = [0.0, 0.0001, 0.0002, -0.0001, -0.0002, -0.0003]
LEAD = 400.0


def orbit(mu, delta, t=0.0):
    da, de, di, dO, dw, dm = delta
    oe = om.ClassicElements()
    oe.a, oe.e = 11e6 + da, 0.4 + de
    oe.i, oe.Omega, oe.omega = np.deg2rad([60, 90, 60]) + [di, dO, dw]
    M = np.deg2rad(40) + dm + np.sqrt(mu / oe.a**3) * t
    oe.f = om.E2f(om.M2E(M % (2 * np.pi), oe.e), oe.e)
    return om.elem2rv(mu, oe)


def plan(mu, mass, hold):
    m = spacecraftReconfig.spacecraftReconfig()
    m.ModelTag = "spacecraftReconfig"
    m.mu = mu
    m.attControlTime = LEAD
    m.targetClassicOED = TARGET
    inputs = []
    for port, delta in [(m.chiefTransInMsg, [0] * 6), (m.deputyTransInMsg, INITIAL)]:
        msg = messaging.NavTransMsgPayload()
        r, v = orbit(mu, delta)
        msg.r_BN_N = r.tolist()
        msg.v_BN_N = v.tolist()
        inputs.append(messaging.NavTransMsg().write(msg))
        port.subscribeTo(inputs[-1])
    config = messaging.THRArrayConfigMsgPayload()
    config.numThrusters = 2
    for index, side in enumerate((1, -1)):
        jet = messaging.THRConfigMsgPayload()
        jet.rThrust_B = [0.0, side * hold.arm_m, 0.0]
        jet.tHatThrust_B = [1.0, 0.0, 0.0]
        jet.maxThrust = hold.max_thrust_n / 2
        messaging.ThrustConfigArray_setitem(config.thrusters, index, jet)
    jets = messaging.THRArrayConfigMsg().write(config)
    m.thrustConfigInMsg.subscribeTo(jets)
    veh = messaging.VehicleConfigMsg().write(
        messaging.VehicleConfigMsgPayload(massSC=mass)
    )
    m.vehicleConfigInMsg.subscribeTo(veh)
    ref = messaging.AttRefMsg().write(messaging.AttRefMsgPayload())
    m.attRefInMsg.subscribeTo(ref)
    m.SelfInit()
    m.Reset(0)
    m.UpdateState(0)
    data = m.burnArrayInfoOutMsg.read()
    # At most three burns. Flag 3 denotes a merged or sub-minimum impulse.
    burns = [messaging.ReconfigBurnArray_getitem(data.burnArray, i) for i in range(3)]
    return [
        dict(
            center_s=b.t,
            width_s=b.thrustOnTime / config.numThrusters,
            sigma_rn=list(b.sigma_RN),
        )
        for b in burns
        if b.flag == 1
    ]


class OblateReference:
    """Independent free target with the same zonal gravity as both spacecraft."""

    def __init__(self, mu, radius, coeff, duration):
        from scipy.integrate import solve_ivp

        from scipy.integrate import DOP853

        class CompensatedDOP853(DOP853):
            """Carry lost low bits across accepted steps, including velocity."""

            def _step_impl(self):
                ok, message = super()._step_impl()
                if ok:
                    # Recover the increment before it was rounded against the
                    # much larger Cartesian state. Keep the embedded error test.
                    change = self.h_previous * (self.K[:-1].T @ self.B)
                    delta = change - getattr(self, "_lost", 0.0)
                    self.y = self.y_old + delta
                    self._lost = (self.y - self.y_old) - delta
                    self.f = self.fun(self.t, self.y)
                    self.K[-1] = self.f
                return ok, message

        self.mu = mu
        self.k = 1.5 * coeff * radius**2

        def rhs(_, y):
            r = y[:3]
            rr = r @ r
            return np.r_[y[3:], -mu * r / rr**1.5 + self.perturbation(r)]

        sol = solve_ivp(
            rhs,
            (0, duration + 650),
            np.concatenate(orbit(mu, TARGET)),
            method=CompensatedDOP853,
            max_step=15,
            rtol=3e-14,
            atol=1e-11,
            dense_output=True,
        )
        if not sol.success:
            raise RuntimeError(sol.message)
        self.state = sol.sol
        # Successive 30 s checks share most epochs of the 640 s prediction.
        from functools import lru_cache

        self.at_epoch = lru_cache(maxsize=256)(self._gradient_at)

    def _gradient_at(self, epoch):
        r = self.state(epoch)[:3]
        rr = r @ r
        central = self.mu / rr**1.5 * (3 * np.outer(r, r) / rr - np.eye(3))
        return central + self.gradient(r)

    def perturbation(self, r):
        rr = r @ r
        return (
            (self.mu * self.k / rr**2.5)
            * r
            * (5 * r[2] ** 2 / rr - np.array([1, 1, 3]))
        )

    def gradient(self, r):
        # Only the small J2 contribution needs numerical differentiation.
        return np.column_stack(
            [
                (self.perturbation(r + d) - self.perturbation(r - d)) / 2
                for d in np.eye(3)
            ]
        )

    def spin(self, r, h, basis):
        # The RTN plane rotates about R under normal acceleration.
        normal_acc = self.perturbation(r) @ basis[2]
        return h / (r @ r) + r * (normal_acc / np.linalg.norm(h))


def transition(mu, t, seconds, ref=None):
    """Linearized error dynamics along the eccentric target orbit."""
    phi = np.eye(6)
    steps = max(1, int(np.ceil(seconds / 10)))
    dt = seconds / steps

    def derivative(epoch, state):
        if ref:
            gradient = ref.at_epoch(epoch)
        else:
            r = orbit(mu, TARGET, epoch)[0]
            rr = r @ r
            gradient = mu / rr**1.5 * (3 * np.outer(r, r) / rr - np.eye(3))
        return np.vstack((state[3:], gradient @ state[:3]))

    for _ in range(steps):
        a = derivative(t, phi)
        b = derivative(t + dt / 2, phi + a * dt / 2)
        c = derivative(t + dt / 2, phi + b * dt / 2)
        d = derivative(t + dt, phi + c * dt)
        phi += dt / 6 * (a + 2 * b + 2 * c + d)
        t += dt
    return phi


def correction(mu, frame, cfg, brake_epoch=None, ref=None, *, decision=None):
    """Convert measured rotating RTN residuals to inertial errors for targeting."""
    rel = frame["relative"]
    r, _, h, basis = axes(frame["chief"])
    dr = basis.T @ rel["error_rtn_m"]
    spin = ref.spin(r, h, basis) if ref else h / (r @ r)
    dv = basis.T @ rel["error_v_rtn_m_s"] + np.cross(spin, dr)
    t = frame["time_ns"] * 1.0e-9
    epoch = brake_epoch or t + 240
    future = transition(mu, t, epoch - t, ref) @ np.r_[dr, dv]
    if brake_epoch is None:
        # Check for impending departure even when inside the position deadband.
        drift = transition(mu, epoch, 400, ref)
        distances = [
            float(np.linalg.norm(v)) for v in (dr, future[:3], (drift @ future)[:3])
        ]
        speed = float(np.linalg.norm(dv))
        if decision is not None:
            decision.update(
                distance_m=distances, inertial_speed_error_m_s=speed, action="coast"
            )
        if max(distances) < 0.65 and speed < 0.001:
            return None
        impulse = -np.linalg.solve(drift[:3, 3:], (drift @ future)[:3])
    else:
        # Recompute from actual post-burn measurements, not the nominal impulse.
        impulse = -future[3:]
    magnitude = np.linalg.norm(impulse)
    ve = cfg.isp_s * 9.80665
    required = -frame["deputy"]["mass_kg"] * ve * np.expm1(-magnitude / ve)
    rise = cfg.open_s + cfg.rise_s / 2
    tail = cfg.close_s + cfg.fall_s / 2
    width = required / cfg.max_thrust_n + rise - tail
    if decision is not None:
        decision.update(
            requested_width_s=float(width),
            action="brake" if brake_epoch else "intercept",
        )
    if width < cfg.min_pulse_s or required > rel["fuel_left_kg"] * ve:
        if decision is not None:
            decision["action"] = (
                "below_minimum" if width < cfg.min_pulse_s else "insufficient_fuel"
            )
        return None
    direction = impulse / magnitude
    # Shortest rotation taking the two fixed +X jets to the requested delta-v.
    cross = np.cross([1.0, 0.0, 0.0], direction)
    norm = np.linalg.norm(cross)
    axis = cross / norm if norm > 1.0e-12 else np.array([0.0, 0.0, 1.0])
    sigma = axis * np.tan(np.arctan2(norm, direction[0]) / 4)
    center = epoch - (rise + tail) / 2
    # Avoid splitting an opening shorter than the minimum pulse across frames.
    start = center - width / 2
    if np.ceil(start) - start < cfg.min_pulse_s:
        center += np.ceil(start) - start
    return dict(
        center_s=float(center),
        width_s=float(width),
        sigma_rn=sigma.tolist(),
        kind="brake" if brake_epoch else "intercept",
        reference_s=int(round(t)) + 1,
        planned_at_s=int(round(t)),
        delta_v_n_m_s=impulse.tolist(),
    )


class ReconfigEnv(FormationEnv):
    def __init__(self, config, *, terminal=False, j2=False):
        super().__init__(config)
        self.terminal = terminal
        self.j2 = j2

    def step(self):
        frame = super().step()
        if not self.terminal or self.index < self.next_check or self.done:
            return frame
        m = frame["relative"]["maneuver"]
        if m["stage"] != "coast":
            return frame
        decision = {}
        burn = correction(
            self.mu,
            frame,
            self.config.hold,
            self.brake_epoch,
            self.ref,
            decision=decision,
        )
        frame["relative"]["hold_check"] = decision
        self.brake_epoch = None
        self.next_check = self.index + 30
        if burn:
            self.burns.append(burn)
            self.next_check = int(np.ceil(burn["center_s"] + burn["width_s"] / 2 + 2))
            if burn["kind"] == "intercept":
                self.brake_epoch = burn["planned_at_s"] + 640
        return frame

    def initial_state(self, role, spec):
        return orbit(self.mu, INITIAL if role == "deputy" else [0] * 6)

    def reset(self):
        self.burns = []
        self.brake_epoch = None
        super().reset()
        cfg = self.config.hold
        self.ref = (
            OblateReference(self.mu, self.radius, self.j2_coeff, self.config.duration_s)
            if self.j2
            else None
        )
        self.burns = plan(self.mu, self.config.deputy.mass_kg, cfg)
        if (
            not self.burns
            or sum(b["width_s"] for b in self.burns) * cfg.max_thrust_n
            > cfg.propellant_kg * cfg.isp_s * 9.80665
        ):
            raise ValueError("重构点火计划不可执行")
        self.next_check = int(
            np.ceil(self.burns[-1]["center_s"] + self.burns[-1]["width_s"] / 2 + 2)
        )
        return self.observe()

    def metadata(self):
        return dict(
            scenario="reconfig",
            terminal=self.terminal,
            j2=self.j2,
            j2_coeff=self.j2_coeff if self.j2 else 0.0,
            controller="spacecraftReconfig",
            duration_s=self.config.duration_s,
            step_s=self.config.step_s,
            hold=self.config.hold.model_dump(),
            chief=dict(
                mass_kg=self.config.chief.mass_kg,
                classic_m_rad=[
                    11e6,
                    0.4,
                    *np.deg2rad([60.0, 90.0, 60.0, 40.0]).tolist(),
                ],
            ),
            deputy=dict(mass_kg=self.config.deputy.mass_kg, initial_difference=INITIAL),
            target_difference=TARGET,
            lead_s=LEAD,
            burns=self.burns,
        )

    def reference(self, t):
        for i, b in enumerate(self.burns, 1):
            start = b["center_s"] - b["width_s"] / 2
            end = start + b["width_s"]
            # Each frame reports the preceding interval. Preserve the inertial
            # burn reference through the last frame containing valve tail-off.
            cutoff = end + self.config.hold.close_s + self.config.hold.fall_s
            if (
                b.get("reference_s", b["center_s"] - LEAD)
                <= t
                < cutoff + self.config.step_s
            ):
                return i, np.array(b["sigma_rn"]), start, end
        return 0, np.zeros(3), 0.0, 0.0

    def observe(self):
        frame = super().observe()
        if not self.burns:
            return frame
        rel = frame["relative"]
        t = frame["time_ns"] / 1e9
        r, v, h, basis = axes(frame["chief"])
        if self.ref:
            target_state = self.ref.state(t)
            goal, velocity = target_state[:3], target_state[3:]
            spin = self.ref.spin(r, h, basis)
            rel["v_rtn_m_s"] = (
                basis @ (rel["dv_n_m_s"] - np.cross(spin, rel["dr_n_m"]))
            ).tolist()
        else:
            goal, velocity = orbit(self.mu, TARGET, t)
            spin = h / (r @ r)
        target = basis @ (goal - r)
        target_v = basis @ (velocity - v - np.cross(spin, goal - r))
        err_v = rel["v_rtn_m_s"] - target_v
        err = rel["r_rtn_m"] - target
        rel.update(
            target_rtn_m=target.tolist(),
            target_v_rtn_m_s=target_v.tolist(),
            error_v_rtn_m_s=err_v.tolist(),
            speed_error_m_s=float(np.linalg.norm(err_v)),
            error_rtn_m=err.tolist(),
            error_m=float(np.linalg.norm(err)),
        )
        state = frame["deputy"]
        i, sigma, start, end = self.reference(t)
        matrix = body_matrix(sigma)
        q = np.asarray(rbk.C2EP(body_matrix(state["sigma_bn"]).T @ matrix))
        if q[0] < 0:
            q = -q
        n = np.linalg.norm(q[1:])
        rotation = q[1:] * (2 * np.arctan2(n, q[0]) / n if n else 2.0)
        angle = float(np.degrees(np.linalg.norm(rotation)))
        direction = matrix[:, 0]
        pointing = float(
            np.degrees(
                np.arccos(
                    np.clip(body_matrix(state["sigma_bn"])[:, 0] @ direction, -1, 1)
                )
            )
        )
        speed = float(np.degrees(np.linalg.norm(state["omega_bn_b_rad_s"])))
        ready = angle <= 1 and speed <= 0.01
        stage = (
            "burn"
            if rel["thrust_n"]
            else "blocked"
            if i and start <= t < end and not ready
            else "aligned"
            if i and ready
            else "slew"
            if i
            else "restore"
            if not ready
            else "coast"
        )
        rel.update(
            direction_n=direction.tolist(),
            pointing_deg=pointing,
            maneuver=dict(
                number=i,
                stage=stage,
                sigma_rn=sigma.tolist(),
                error_deg=angle,
                speed_deg_s=speed,
                ready=bool(ready),
                rotation_rad=rotation.tolist(),
            ),
        )
        return frame

    def _hold(self):
        f = self.observe()
        state = f["deputy"]
        man = f["relative"]["maneuver"]
        cfg = self.config.hold
        dt = self.config.step_s
        t = self.index * dt
        omega = np.array(state["omega_bn_b_rad_s"])
        inertia = self.config.deputy.mass_kg * np.array([0.1, 0.08, 0.06])
        total = inertia * omega + self.wheels.speeds() * cfg.wheel_js
        slew = limited(
            braking_slew(np.array(man["rotation_rad"]), total, inertia, cfg.torque_nm),
            0.075,
        )
        cmd = limited(
            inertia * 0.25 * (slew - omega) + np.cross(omega, total), cfg.torque_nm
        )
        self.wheels.drive(cmd, dt, self.index * self.dt_ns, omega)
        i, _, start, end = self.reference(t)
        offset = max(start - t, 0.0)
        width = (
            max(0.0, min(t + dt, end) - max(t, start)) if i and man["ready"] else 0.0
        )
        if width < cfg.min_pulse_s and self.pair[0].until < t:
            width = 0.0
        ve = cfg.isp_s * 9.80665
        records = fire(
            self.pair,
            t,
            dt,
            [width * cfg.max_thrust_n / 2 / dt] * 2,
            cfg,
            (cfg.propellant_kg - self.used) * ve,
            timing=[(width, offset)] * 2,
        )
        jets = [r["impulse_ns"] / dt for r in records]
        self.command = dict(
            valves=records,
            direction_n=f["relative"]["direction_n"],
            jets=jets,
            torque=[0.0] * 3,
            moment=[0.0] * 3,
        )
        self.applied["deputy"] = [sum(jets), 0.0, 0.0]
        self.used += sum(jets) * dt / ve
