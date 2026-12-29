"""Four native single-gimbal rotors with speed servos and an RW handover.

Only the motor ports of VSCMGStateEffector are driven. The rotor speeds,
gimbals and vehicle attitude are integrated by Basilisk's coupled RK stages.
"""

import numpy as np
from Basilisk.architecture import messaging
from Basilisk.simulation import vscmgStateEffector
from Basilisk.utilities import RigidBodyKinematics as rbk

if __package__:
    from . import learning_momentum_core as cfg, learning_cmg_steering as steering
else:
    import learning_momentum_core as cfg
    import learning_cmg_steering as steering

# Match the whole-satellite pyramid and its 25/5 deg automatic handover.
# Transverse rotor inertia assumes a thin disk. Each rotor and gimbal are
# centred at the hub. Existing mass is inclusive (balanced, zero-offset).
JS, JT, IG = cfg.CMG_JS, cfg.CMG_JT, cfg.CMG_IG
JG = JT + IG
SPIN = cfg.CMG_SPIN
LIMIT = 0.4
MAX_RATE = cfg.CMG_MAX_RATE
ENTER, LEAVE, HOLD = cfg.CMG_ENTER, cfg.CMG_LEAVE, cfg.CMG_HOLD
S0, G = cfg.CMG_S0, cfg.CMG_G
T0 = np.cross(G, S0)
IDLE_W = 0.4
EFF = 0.5
RATE = 0.029
AGILE_RATE = 0.052
GYRO_FRACTION = 0.85
DAMPING_SQ = 0.70


def axes(a):
    c = np.cos(a[:, None])
    s = np.sin(a[:, None])
    return S0 * c + T0 * s, T0 * c - S0 * s


def specification(adaptive=False, reserve=False, *, training_mode=None, cruise=False):
    return dict(
        native="Basilisk.VSCMGStateEffector",
        spin_inertia=JS,
        transverse_inertia=JT,
        gimbal_inertia=IG,
        spin_rad_s=SPIN,
        spin_axes=S0.tolist(),
        gimbal_axes=G.tolist(),
        max_motor_nm=LIMIT,
        max_rate_rad_s=MAX_RATE,
        enter_deg=ENTER,
        leave_deg=LEAVE,
        hold_s=HOLD,
        base_power_w=IDLE_W,
        efficiency=EFF,
        slew_rate_rad_s=RATE,
        centred_inclusive_inertia=True,
        **({"cruise": steering.CRUISE.copy()} if cruise else {}),
        **({"steering": steering.specification(mode=training_mode)} if reserve else {}),
        **(
            dict(
                rate_law="adaptive-v1",
                max_slew_rate_rad_s=AGILE_RATE,
                gyro_fraction=GYRO_FRACTION,
                damping_sq=DAMPING_SQ,
            )
            if adaptive
            else {}
        ),
    )


def make_effector():
    from components.cmg.builder import _vscmg_payload_from_spec, VscmgSpec

    eff = vscmgStateEffector.VSCMGStateEffector()
    eff.ModelTag = "PyramidCMG"
    for s, t in zip(S0, T0):
        spec = VscmgSpec(
            sg_hat_b=tuple(s),
            gt_hat_b=tuple(t),
            w_b=SPIN,
            Js=JS,
            Jt=JT,
            Jg=IG,
            max_torque_nm=LIMIT,
            max_gimbal_rate_rad_s=MAX_RATE,
        )
        unit = _vscmg_payload_from_spec(spec)
        unit.VSCMGModel = 0
        # Register both effector state and native per-unit output ports.
        eff.AddVSCMG(unit)
    return eff


def share_work(preferred, h_rw, h_cluster, share, restore):
    h0 = cfg.ALLOCATION["full_authority_nms"]
    h1 = cfg.ALLOCATION["reserve_nms"]
    authority = np.clip((h1 - np.linalg.norm(h_cluster)) / (h1 - h0), 0, 1)
    # The two safeguards bound the same discount. Report only the
    # additional support beyond the existing angular momentum taper.
    extra = authority * (1 - share) * restore
    share += (1 - share) * restore
    applied = 1.0 - authority * (1 - share)
    return (
        np.where(preferred * h_rw > 0, preferred * applied, preferred),
        applied,
        extra,
    )


class Cluster:
    def __init__(self, sat, governor):
        self.governor = governor
        self.adaptive = sat.adaptive_slew
        self.reserve = sat.steering_reserve
        self.cruise = sat.cruise_steering
        self.extra_nm = 0.0
        self.dt = sat.sample_dt
        self.I = governor.inertia
        self.history = [] if sat.record_command else None
        self.cost_wh = 0.0
        self.last_inertial = None
        self.active = False
        self.last_switch = 0.0
        self.handover_count = 0
        self.last_grant = None
        self.selector_trace = getattr(sat, "selector_trace", False)
        self.request_cmg = None  # None delegates to the legacy hysteresis.
        self.wheel_share = 1.0
        self.prev = None
        d = sat.dynamics
        self.sc = d.scObject
        self.cm = make_effector()
        # Keep the original total inertia at the centred installation.
        self.I0 = np.diag(self.I) - ((JS - JT) * S0.T @ S0 + 4 * JG * np.eye(3))
        self.sc.hub.IHubPntBc_B = self.I0.tolist()
        self.sc.addStateEffector(self.cm)
        self.out = messaging.VSCMGArrayTorqueMsg().write(
            messaging.VSCMGArrayTorqueMsgPayload()
        )
        self.cm.cmdsInMsg.subscribeTo(self.out)
        sat.simulator.AddModelToTask(d.task_name, self.cm, ModelPriority=1100)
        self.power = messaging.PowerNodeUsageMsg().write(
            messaging.PowerNodeUsageMsgPayload()
        )
        d.powerMonitor.addPowerNodeToModel(self.power)
        self.states = None

    def read_state(self):
        if self.states is None:
            self.states = [
                self.sc.dynManager.getStateObject(name)
                for name in (
                    self.cm.nameOfVSCMGGammasState,
                    self.cm.nameOfVSCMGGammaDotsState,
                    self.cm.nameOfVSCMGOmegasState,
                )
            ]
        return [np.asarray(var.getState()).reshape(4) for var in self.states]

    def gain_scale(self, sigma, w, speed):
        if not self.governor.enabled:
            return 1.0
        err = rbk.C2MRP(rbk.MRP2C(sigma) @ self.governor.target.T)
        rate = -err * self.governor.gain / self.governor.control.P
        if self.active:
            # Predict the local change of body-frame angular momentum
            # along the measured great-circle error. Leave capacity to brake.
            h_total = self.I * w + cfg.JS * speed + self.h
            mag = np.linalg.norm(self.h)
            scale = min(
                9.0 / self.governor.gain, RATE / max(1e-20, np.linalg.norm(rate))
            )
            growth = -np.cross(rate, h_total)
            if mag > 1:
                normal = self.h / mag
                radial = float(growth @ normal)
                if radial > 0.0:
                    budget = (
                        np.clip((24.0 - mag) / 8, -0.16, 3.0) + self.preferred @ normal
                    )
                    scale = min(scale, max(0.0, budget) / radial)
            if self.reserve and mag > steering.HIGH_LOAD:
                # The FSW consumes the gain in the next control interval.
                a, v, o = self.read_state()
                spin, tangent = axes(a + self.dt * v)
                matrix = (JS * o[:, None] * tangent).T
                reduced = steering.limit_scale(
                    matrix, spin, JS * o, growth, self.preferred, scale
                )
                if self.history is not None:
                    self.history[-1]["cmg_scale_cut"] = float(scale - reduced)
                scale = reduced
            return self.agile_scale(rate, speed, scale) if self.adaptive else scale
        coupling = np.cross(rate, self.I * w + cfg.JS * (speed + w) + self.h)
        return min(
            1.0,
            cfg.ac.MOTOR_LIMIT * cfg.TORQUE_RESERVE / max(1.0e-20, max(abs(coupling))),
        )

    def agile_scale(self, rate, speed, fallback):
        """Exploit gimbal headroom for lightly loaded slews only.

        Transverse gyro coupling is approximately Js * Omega * (t dot w).
        Reserve 15% for tracking, or at least 5% with optional fast steering.
        Blend back to the original braking envelope as momentum builds.
        """
        n = np.linalg.norm(rate)
        if n < 1e-10:
            return 1.0
        weight = float(
            np.clip((22.0 - np.linalg.norm(self.h + cfg.JS * speed)) / 10.0, 0.0, 1.0)
        )
        if weight == 0.0 or np.linalg.norm(self.h) > 9.0:
            return fallback
        axis = rate / n
        a, v, spin = self.read_state()
        tangent = axes(a + self.dt * v)[1]
        leverage = max(abs(JS * spin * (tangent @ axis)))
        budget = LIMIT * GYRO_FRACTION + self.extra_nm
        available = min(AGILE_RATE, budget / max(1e-12, leverage))
        cap = RATE + weight * (available - RATE)
        # Linearized MRP dynamics: I * sigma'' + P * sigma' + K/4 * sigma = 0.
        inertia = float(self.I @ (axis * axis))
        gain = np.clip(self.governor.control.P**2 / (inertia * DAMPING_SQ), 9.0, 13.0)
        return min((9.0 + weight * (gain - 9.0)) / self.governor.gain, cap / n)

    def operating_preference(self, preferred):
        """The nominal installation has all three wheel motors available."""
        return preferred

    def command(self, nanos, request, sigma, w, speed):
        now = nanos / 1e9
        dt = self.dt
        a, v, o = self.read_state()
        s, t = axes(a)
        self.h = JS * o @ s + JG * v @ G
        c = rbk.MRP2C(sigma)
        err = rbk.C2MRP(c @ self.governor.target.T)
        angle = 4 * np.rad2deg(np.arctan(np.linalg.norm(err)))
        reason = None
        requested = self.request_cmg
        if requested is None:
            requested = bool(angle > LEAVE if self.active else angle >= ENTER)
        # The interlock is enforced in the native loop, including after
        # reset and across target changes. An outdated request never queues.
        if requested != self.active and now - self.last_switch >= HOLD:
            self.active = requested
            self.last_switch = now
            self.handover_count += 1
            # The hardware hold exceeds one selector step. A grant can occur
            # between decisions, so latch the noisy sample here, at 2 Hz.
            self.last_grant = (
                now,
                requested,
                float(angle),
                float(np.rad2deg(np.linalg.norm(w))),
            )
            reason = "slew" if requested else "fine"
        # Momentum steering with the gimbal-rate derivative left to the
        # motor servo. Flywheels absorb residuals and trim the transfer.
        desired = request - np.cross(w, self.h)
        h_rw = cfg.JS * speed
        matrix = (JS * o[:, None] * t).T
        null_rate = guard_rate = None
        cruise_rate = None
        self.extra_nm = 0.0
        applied_share = None
        extra_share = 0.0
        if self.active:
            target_h = self.governor.target @ c.T @ (self.I * w + h_rw + self.h)
            reserve = cfg.ac.MOTOR_LIMIT * 0.955
            preferred = np.clip((target_h - h_rw) / 50.0, -reserve, reserve)
            # A supervisory policy may reduce the positive motor-work part
            # of the nominal sharing command only where the cluster has
            # margin. Never attenuate wheel braking or the radial reserve.
            applied_share = 1.0
            if self.wheel_share < 1:
                restore = (
                    steering.restore_fraction(matrix, s, JS * o, v)
                    if self.reserve
                    else 0.0
                )
                preferred, applied_share, extra_share = share_work(
                    preferred, h_rw, self.h, self.wheel_share, restore
                )
            # Near the edge, move momentum onto the wheels wherever
            # possible to keep the steering matrix away from singularity.
            mag = np.linalg.norm(self.h)
            if mag > 17:
                normal = self.h / mag
                reserve_radial = np.clip((mag - 17.0) / 6, 0.0, 1.0) * reserve
                # Meet the outward braking requirement with as little
                # additional wheel torque as the component limits permit.
                for _ in range(3):
                    diff = reserve_radial - normal @ preferred
                    if diff < 1e-9:
                        break
                    free = normal * (np.sign(normal) * preferred < reserve - 1e-9)
                    preferred = np.clip(
                        preferred + diff * free / max(1e-10, free @ free),
                        -reserve,
                        reserve,
                    )
            self.preferred = self.operating_preference(preferred)
            residual = desired - self.preferred
            rates = matrix.T @ np.linalg.solve(
                matrix @ matrix.T + steering.RATE_DAMPING_SQ * np.eye(3), residual
            )
            if self.reserve:
                null_rate = steering.null_correction(matrix, s, JS * o, v, rates, dt)
                rates += null_rate
                guard_rate = steering.margin_correction(matrix, s, JS * o, v, rates, dt)
                rates += guard_rate
            if self.cruise:
                cruise_rate, self.extra_nm = steering.cruise_adjustment(
                    err,
                    now - self.last_switch,
                    a,
                    v,
                    s,
                    t,
                    JS * o,
                    self.h,
                    h_rw,
                    rates,
                    dt=dt,
                    gimbal_inertia=JG,
                )
                rates += cruise_rate
            rates = np.clip(rates, -steering.STEER_CAP, steering.STEER_CAP)
        else:
            rates = np.zeros(4)
        # At constant acceleration, the mean gimbal velocity over the
        # coming interval is halfway between measured and commanded speed.
        accel = (rates - v) / dt
        predicted = desired if self.active else np.clip(desired, -0.2, 0.2)
        body_acc = -(predicted + np.cross(w, self.I * w + h_rw + self.h)) / self.I
        mid = w + body_acc * dt / 2
        s_mid, t_mid = axes(a + (3 * v + rates) * dt / 8)
        couple = (JS * o + (JS - JT) * (s_mid @ mid)) * (t_mid @ mid)
        ug = np.clip(JG * (accel + G @ body_acc) - couple, -LIMIT, LIMIT)
        actual_acc = (ug + couple) / JG - G @ body_acc
        mean_rate = v + 0.5 * actual_acc * dt
        us = np.clip(
            JS * ((SPIN - o) / dt + s_mid @ body_acc + mean_rate * (t_mid @ mid)),
            -LIMIT,
            LIMIT,
        )
        rotor = (
            JS * (SPIN - o) @ s_mid / dt
            + JG * actual_acc @ G
            + (JS * o * mean_rate) @ t_mid
        )
        motor = desired - rotor
        cmd = messaging.VSCMGArrayTorqueMsgPayload()
        cmd.wheelTorque = us.tolist()
        cmd.gimbalTorque = ug.tolist()
        self.out.write(cmd, nanos, self.cm.moduleID)
        # Only the completed native interval is charged. No regenerative
        # credit for decelerating a rotor or a gimbal.
        power = np.zeros(4)
        if self.prev is not None:
            old_a, old_v, old_o, prev_us, prev_ug = self.prev
            for j in range(4):
                spin_w = cfg.positive_work_rate(
                    prev_us[j] * old_o[j], prev_us[j] * o[j]
                )
                frame_w = cfg.gimbal_work_rate(
                    prev_ug[j], old_v[j], v[j], a[j] - old_a[j], dt
                )
                power[j] = IDLE_W + (spin_w + frame_w) / EFF
        self.prev = a, v, o, us, ug
        node = messaging.PowerNodeUsageMsgPayload()
        node.netPower = -float(sum(power))
        self.power.write(node, nanos, self.cm.moduleID)
        self.cost_wh += -node.netPower * dt / 3600
        if self.history is not None:
            # The estimator only sees the measurement bus. Post-step truth is
            # used here exclusively for the inertial angular impulse audit.
            sc = self.sc.scStateOutMsg.read()
            truth = rbk.MRP2C(sc.sigma_BN)
            total = self.h + (4 * JG * np.eye(3) + (JS - JT) * s.T @ s) @ sc.omega_BN_B
            inertial = truth.T @ total
            torque = (
                np.zeros(3)
                if self.last_inertial is None
                else truth @ (self.last_inertial - inertial) / dt
            )
            self.last_inertial = inertial
            self.history.append(
                dict(
                    cmg_torque_nm=torque.tolist(),
                    cmg_total_h_nms=total.tolist(),
                    cmg_steering_margin=float(
                        np.linalg.svd(matrix, compute_uv=False)[-1]
                    ),
                    cmg_active=self.active,
                    cmg_switch=reason,
                    **(
                        dict(
                            cmg_requested=requested,
                            cmg_hold_remaining_s=max(
                                0.0, self.last_switch + HOLD - now
                            ),
                        )
                        if self.selector_trace
                        else {}
                    ),
                    cmg_angle_rad=a.tolist(),
                    cmg_rate_rad_s=v.tolist(),
                    cmg_spin_rad_s=o.tolist(),
                    cmg_ug_nm=ug.tolist(),
                    cmg_us_nm=us.tolist(),
                    cmg_w=-node.netPower,
                    cmg_unit_w=power.tolist(),
                    cmg_h_nms=self.h.tolist(),
                    cmg_rate_command=rates.tolist(),
                    cmg_request_nm=request.tolist(),
                )
            )
            if self.reserve:
                self.history[-1].update(
                    cmg_null_rad_s=null_rate.tolist()
                    if null_rate is not None
                    else [0.0] * 4,
                    cmg_guard_rad_s=guard_rate.tolist()
                    if guard_rate is not None
                    else [0.0] * 4,
                    cmg_scale_cut=0.0,
                    cmg_applied_share=applied_share,
                    cmg_share_relief=extra_share,
                )
            if self.cruise:
                self.history[-1].update(
                    cmg_cruise_rad_s=cruise_rate.tolist()
                    if cruise_rate is not None
                    else [0.0] * 4,
                    cmg_extra_nm=self.extra_nm,
                )
        return motor
