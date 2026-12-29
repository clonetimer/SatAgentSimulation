"""Native magnetic momentum management for continuous V5 attitude missions.

The rod controller is scheduled in the dynamics task. Its command at t acts
during [t,t+dt]. The power node charges the preceding interval, just like
the native battery. All feedback uses the measured field and wheel tachometers.
"""

import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.fswAlgorithms import (
    dipoleMapping,
    mtbFeedforward,
    mtbMomentumManagementSimple,
    tamComm,
    torque2Dipole,
)
from Basilisk.simulation import MtbEffector, magneticFieldCenteredDipole, magnetometer
from Basilisk.utilities import simSetPlanetEnvironment

if __package__:
    from . import learning_attitude_robust as slew
    from . import learning_momentum_core as cfg
else:
    import learning_attitude_robust as slew
    import learning_momentum_core as cfg


def set_orbit_attitude_integrator(sc):
    """Use DOP853's eighth-order weights at the original fixed control cadence.

    The CMG servo exchanges angular momentum fast enough for a single RK4
    step to move the handover by a sample. Basilisk advances all coupled
    states, including the wheel-only comparison, at the same stage times.
    The last stage refreshes effector telemetry at the accepted endpoint.
    Its zero weight leaves the 12-stage eighth-order solution unchanged.
    """
    from Basilisk.simulation import svIntegrators
    from scipy.integrate import DOP853

    a = np.zeros((13, 13))
    a[:12, :12] = DOP853.A
    a[-1, :12] = DOP853.B
    b = a[-1].copy()
    c = np.r_[DOP853.C, 1.0]
    sc.setIntegrator(svIntegrators.svIntegratorRungeKutta(sc, a, b, c))


class WheelWork(sysModel.SysModel):
    """Supply completed-interval work to the three native RW power meters.

    A wheel reports the *next* command at the same instant that its speed
    reflects the previous one. Only the electrical meters get an equivalent
    speed. Dynamics, tachometers, control and archives use the actual speed.
    """

    def __init__(self, dynamics):
        super().__init__()
        self.wheels = list(dynamics.rwStateEffector.rwOutMsgs)
        self.ports = []
        self.previous = [None] * len(self.wheels)
        for meter in dynamics.rwPowerList:
            if meter.mechToElecEfficiency != 0.0:
                raise ValueError("The interval meter assumes no regenerative braking")
            port = messaging.RWConfigLogMsg()
            meter.rwStateInMsg.subscribeTo(port)
            self.ports.append(port)

    def UpdateState(self, CurrentSimNanos):
        for i, (wheel, port) in enumerate(zip(self.wheels, self.ports, strict=True)):
            now = wheel.read()
            p = messaging.RWConfigLogMsgPayload()
            if self.previous[i] is not None:
                u, v0 = self.previous[i]
                v1 = now.Omega
                p.u_current = u
                p.Omega = (
                    cfg.positive_work_rate(u * v0, u * v1) / u
                    if u and v0 * v1 < 0
                    else 0.5 * (v0 + v1)
                )
            port.write(p, CurrentSimNanos, self.moduleID)
            self.previous[i] = (now.u_current, now.Omega)


class RodCommand(sysModel.SysModel):
    """Shared authority envelope upstream of native rod allocation."""

    def __init__(self, sat):
        super().__init__()
        self.ModelTag = "RodEnvelope"
        self.request = sat.project.dipoleRequestOutMsg
        self.tam = sat.tam_body.tamOutMsg
        self.speed = sat.dynamics.rwStateEffector.rwSpeedOutMsg
        self.dipole = messaging.DipoleRequestBodyMsg()
        self.power = messaging.PowerNodeUsageMsg()
        self.power.write(messaging.PowerNodeUsageMsgPayload())
        self.earth = sat.earth if sat.record_command else None
        self.earth_history = []
        self.in_use = False
        self.throttle = 0.0
        self.next_power = 0.0
        self.active_power = 0.0
        self.field = np.zeros(3)
        self.allowed = 0.0

    def UpdateState(self, CurrentSimNanos):
        if self.earth is not None:
            fixed = np.array(self.earth.read().J20002Pfix)
            self.earth_history.append(
                (fixed.T @ np.array([-2318e-9, 5817e-9, -30926e-9])).tolist()
            )
        field = np.asarray(self.tam.read().tam_B)
        self.field = field
        ratio = max(map(abs, self.speed.read().wheelSpeeds[:3])) / cfg.OMEGA_MAX
        self.in_use = ratio > cfg.STOP if self.in_use else ratio >= cfg.START
        request = np.array(self.request.read().dipole_B)
        self.allowed = (
            self.throttle if self.in_use and np.linalg.norm(field) > 1.0e-9 else 0.0
        )
        norm = np.linalg.norm(request)
        m = request * (self.allowed * min(1.0, cfg.M_MAX / max(norm, 1.0e-30)))
        cmd = messaging.DipoleRequestBodyMsgPayload()
        cmd.dipole_B = m.tolist()
        self.dipole.write(cmd, CurrentSimNanos, self.moduleID)
        self.active_power = self.next_power
        self.next_power = float(m @ m) * cfg.OHM / cfg.AM2_PER_A**2
        node = messaging.PowerNodeUsageMsgPayload()
        node.netPower = -self.active_power
        self.power.write(node, CurrentSimNanos, self.moduleID)


class SlewGovernor:
    """Limit the reference rate demanded by the proportional term.

    At high wheel momentum a small transverse rate can require more torque
    than one motor can develop. Limit that rate before native feedback.
    """

    def __init__(self, sat):
        self.control = sat.fsw.mrpFeedbackControl
        self.gain = self.control.K
        self.target = np.eye(3)
        self.enabled = sat.governed
        self.brake_wheels = sat.brake_wheels
        self.hybrid = None
        self.history = [] if sat.record_command else None
        self.inertia = np.diag(np.asarray(sat.dynamics.I_mat).reshape(3, 3))

    def update(self, sigma, omega, speed):
        scale = 1.0
        if self.hybrid is not None:
            scale = self.hybrid.gain_scale(sigma, omega, speed)
        elif self.enabled:
            error = slew.rbk.C2MRP(slew.rbk.MRP2C(sigma) @ self.target.T)
            target_rate = -error * (self.gain / self.control.P)
            h = self.inertia * omega + (speed + omega) * cfg.JS
            coupling = np.cross(target_rate, h)
            scale = min(
                1.0,
                cfg.ac.MOTOR_LIMIT
                * cfg.TORQUE_RESERVE
                / max(1e-20, max(abs(coupling))),
            )
            if self.brake_wheels:
                scale = min(
                    scale, cfg.wheel_brake_scale(error, target_rate, h, self.inertia)
                )
        self.control.K = self.gain * scale
        if self.history is not None:
            self.history.append(float(scale))


class MomentumSatellite(slew.RobustSatellite):
    def reset_during_sim_init(self):
        super().reset_during_sim_init()
        self.interface.governor = SlewGovernor(self)
        if self.with_cmg:
            if __package__:
                from .learning_cmg_native import Cluster
            else:
                from learning_cmg_native import Cluster
            allocator_type = getattr(self, "allocator_type", Cluster)
            self.interface.allocator = allocator_type(self, self.interface.governor)
            self.interface.governor.hybrid = self.interface.allocator
        dyn = self.dynamics
        sc = dyn.scObject
        set_orbit_attitude_integrator(sc)

        def add(component, priority, tag):
            component.ModelTag = tag
            self.simulator.AddModelToTask(
                dyn.task_name, component, ModelPriority=priority
            )

        self.wheel_work = WheelWork(dyn)
        # BSK-RL schedules the wheels at 997, the power meters at 987..985
        # and the battery at 799. Account for the same interval on every bus.
        add(self.wheel_work, 990, "WheelMotorWork")
        self.dipole_field = magneticFieldCenteredDipole.MagneticFieldCenteredDipole()
        simSetPlanetEnvironment.centeredDipoleMagField(self.dipole_field, "earth")
        self.earth = dyn.world.gravFactory.spiceObject.planetStateOutMsgs[
            dyn.world.body_index
        ]
        self.dipole_field.planetPosInMsg.subscribeTo(self.earth)
        self.dipole_field.addSpacecraftToModel(sc.scStateOutMsg)
        add(self.dipole_field, 1360, "EarthDipole")
        self.mag = magnetometer.Magnetometer()
        self.mag.stateInMsg.subscribeTo(sc.scStateOutMsg)
        self.mag.magInMsg.subscribeTo(self.dipole_field.envOutMsgs[0])
        self.mag.setBodyToSensorDCM(0.0, 0.0, 0.0)
        add(self.mag, 1350, "TAM")
        self.tam_body = tamComm.tamComm()
        self.tam_body.dcm_BS = np.eye(3).ravel().tolist()
        self.tam_body.tamInMsg.subscribeTo(self.mag.tamDataOutMsg)
        add(self.tam_body, 1340, "TAMToBody")
        self.dump = mtbMomentumManagementSimple.mtbMomentumManagementSimple()
        self.dump.Kp = cfg.GAIN
        self.dump.rwParamsInMsg.subscribeTo(self.fsw.fswRwConfigMsg)
        self.dump.rwSpeedsInMsg.subscribeTo(dyn.rwStateEffector.rwSpeedOutMsg)
        add(self.dump, 1330, "DumpWheelMomentum")
        self.project = torque2Dipole.torque2Dipole()
        self.project.tamSensorBodyInMsg.subscribeTo(self.tam_body.tamOutMsg)
        self.project.tauRequestInMsg.subscribeTo(self.dump.tauMtbRequestOutMsg)
        add(self.project, 1320, "TorqueToDipole")
        layout = messaging.MTBArrayConfigMsgPayload()
        layout.numMTB = 3
        layout.GtMatrix_B = np.eye(3).ravel().tolist()
        layout.maxMtbDipoles = [cfg.M_MAX] * 3
        self.rods = messaging.MTBArrayConfigMsg().write(layout)
        self.command = RodCommand(self)
        add(self.command, 1310, "RodEnvelope")
        dyn.powerMonitor.addPowerNodeToModel(self.command.power)
        self.map_rods = dipoleMapping.dipoleMapping()
        self.map_rods.steeringMatrix = np.eye(3).ravel().tolist()
        self.map_rods.mtbArrayConfigParamsInMsg.subscribeTo(self.rods)
        self.map_rods.dipoleRequestBodyInMsg.subscribeTo(self.command.dipole)
        add(self.map_rods, 1300, "RodMap")
        self.zero_body = messaging.CmdTorqueBodyMsg().write(
            messaging.CmdTorqueBodyMsgPayload()
        )
        self.cancel = mtbFeedforward.mtbFeedforward()
        self.cancel.vehControlInMsg.subscribeTo(self.zero_body)
        self.cancel.tamSensorBodyInMsg.subscribeTo(self.tam_body.tamOutMsg)
        self.cancel.dipoleRequestMtbInMsg.subscribeTo(
            self.map_rods.dipoleRequestMtbOutMsg
        )
        self.cancel.mtbArrayConfigParamsInMsg.subscribeTo(self.rods)
        add(self.cancel, 1290, "RodFeedforward")
        self.interface.extra_body_torque = self.cancel.vehControlOutMsg
        self.bars = MtbEffector.MtbEffector()
        self.bars.magInMsg.subscribeTo(self.dipole_field.envOutMsgs[0])
        self.bars.mtbParamsInMsg.subscribeTo(self.rods)
        self.bars.mtbCmdInMsg.subscribeTo(self.map_rods.dipoleRequestMtbOutMsg)
        sc.addDynamicEffector(self.bars)
        # Publish the torque just applied, before preparing the next command.
        add(self.bars, 1700, "MagneticActuation")
        for key, msg in dict(
            field=self.dipole_field.envOutMsgs[0],
            field_body=self.tam_body.tamOutMsg,
            applied=self.bars.mtbOutMsg,
            dipole=self.map_rods.dipoleRequestMtbOutMsg,
            coil=self.command.power,
            counter=self.cancel.vehControlOutMsg,
        ).items():
            self.logs[key] = msg.recorder()
            add(self.logs[key], 2, "MTBLog" + key)


class MomentumEnv(slew.RobustEnv):
    satellite_type = MomentumSatellite
    record_loss = True
    held_motors = True

    def __init__(
        self,
        targets,
        leg_steps,
        repeats,
        seed,
        config,
        profile,
        inner=None,
        rest_s=0,
        joint=False,
        switching=False,
    ):
        from Basilisk.utilities import RigidBodyKinematics as rbk
        from gymnasium.spaces import Box, Discrete

        self.timeline = cfg.timeline(targets, leg_steps, repeats, rest_s)
        super().__init__(targets[0], self.timeline[-1]["end"], seed, config, profile)
        self.governed = True
        self.brake_wheels = False
        if switching and (joint or inner):
            raise ValueError("The selector may only change the primary actuator")
        self.with_cmg = self.switching = switching
        self.joint = joint
        self.features = cfg.JOINT_FEATURES if joint else cfg.FEATURES
        self.schema = cfg.JOINT_FORMAT if joint else cfg.FORMAT
        if switching:
            self.features, self.schema = cfg.SWITCH_FEATURES, cfg.SWITCH_FORMAT
        self.mixed_platforms = False
        self.adaptive_slew = False
        self.steering_reserve = False
        self.cruise_steering = False
        self.training_origin = seed
        self.handover_cost = 0.0
        self.training_handovers = []
        self.dynamic_contract = None
        self.training_events = []
        self.stage = 0
        self.goals = []
        for target in targets:
            sigma = rbk.euler3212MRP(np.deg2rad(target[::-1]))
            if np.linalg.norm(sigma) > 1:
                sigma = -sigma / (sigma @ sigma)
            self.goals.append(sigma)
        self.inner = slew.base.frozen_actor(inner) if inner else None
        self.observation_space = Box(
            -np.inf, np.inf, shape=(len(self.features),), dtype=np.float32
        )
        self.selector_space = Discrete(2) if switching else None
        self.action_space = (
            self.selector_space
            if switching
            else Box(-1.0, 1.0, shape=(2 if joint else 1,), dtype=np.float32)
        )

    def make_initial(self, seed):
        initial = super().make_initial(seed)
        if not self.record and not self.switching:
            # Include both heavily loaded and intermediate momentum so that
            # an episode can expose a meaningful coil/authority tradeoff.
            episode = seed - self.training_origin
            # Cover both installations. The second joint action can only
            # affect a hybrid platform, so train three of four with CMGs.
            self.with_cmg = self.mixed_platforms and (
                episode % 4 != 1 if self.joint else episode % 2 == 0
            )
            initial["wheelSpeeds"] = slew.base.initial_conditions(seed)["wheelSpeeds"]
            rng = np.random.default_rng([seed, 0xA1B])
            if rng.random() < 0.7:
                initial["wheelSpeeds"][0] = -rng.uniform(5700.0, 5960.0)
            else:
                axis = rng.integers(0, 3)
                initial["wheelSpeeds"][axis] = rng.choice([-1, 1]) * rng.uniform(
                    1500.0, 5000.0
                )
        sat = self.sim.satellite
        sat.record_command = self.record
        sat.selector_trace = self.switching
        sat.governed = self.governed
        sat.brake_wheels = self.brake_wheels and not self.with_cmg
        sat.with_cmg = self.with_cmg
        sat.adaptive_slew = self.adaptive_slew
        sat.steering_reserve = self.steering_reserve
        sat.cruise_steering = self.cruise_steering
        return initial

    def observe(self, raw):
        self.raw = raw
        state = super().observe(raw)
        leg = self.timeline[self.stage]
        state[-1] = (leg["end"] - self.step_id) / (leg["end"] - leg["start"])
        return state

    def outer(self):
        cmd = self.sim.satellite.command
        self.input = cfg.observation(self.current, cmd.field, self.raw[-1], cmd.in_use)
        if self.switching:
            self.selector_input = cfg.switch_observation(
                self.current,
                self.sim.satellite.interface.allocator,
                self.step_id * cfg.ac.PERIOD,
            )
            return self.selector_input
        if self.joint:
            cluster = self.sim.satellite.interface.allocator if self.with_cmg else None
            self.input = cfg.allocation_observation(self.input, self.current, cluster)
        return self.input

    def reset(self, *, seed=None, options=None):
        self.stage = 0
        self.goal = self.goals[0]
        self.last_event = self.grant = None
        self.events = []
        self.coil_wh = self.impulse = 0.0
        self.cmg_wh = 0.0
        super().reset(seed=seed, options=options)
        return self.outer(), {}

    def step(self, action):
        if self.switching:
            if action is not None and not self.selector_space.contains(action):
                raise ValueError("Unknown actuator choice")
            if action is None and not self.record:
                raise ValueError("Training requires an actuator choice")
            cluster = self.sim.satellite.interface.allocator
            self.previous_handovers = cluster.handover_count
            cluster.request_cmg = None if action is None else bool(action)
            throttle = cfg.analytic(self.input)
        else:
            throttle = float(np.clip((float(action[0]) + 1) / 2, 0, 1))
        self.sim.satellite.command.throttle = throttle
        share = None
        if self.joint and self.with_cmg:
            share = float(np.clip((float(action[1]) + 1) / 2, 0, 1))
            self.sim.satellite.interface.allocator.wheel_share = share
        residual = self.inner(self.current) if self.inner else np.zeros(2)
        governor = self.sim.satellite.interface.governor
        governor.target = slew.rbk.MRP2C(self.goal)
        governor.gain = cfg.ac.gains(slew.robust.gain_command(self.current, residual))[
            0
        ]
        _, score, last, _, _ = super().step(residual)
        if self.handover_cost and not self.record and last:
            self.training_handovers.append(cluster.handover_count)
            if self.dynamic_contract:
                self.training_events.append(self.events)
        if self.record:
            self.actions[-1].update(
                unload_input=self.input.tolist(),
                throttle=throttle,
                stage=self.stage,
            )
            if self.grant is not None:
                self.actions[-1]["handover"] = self.grant
            if self.switching and action is not None:
                self.actions[-1].update(
                    selector_input=self.selector_input.tolist(),
                    request_cmg=bool(action),
                )
            if share is not None:
                self.actions[-1]["wheel_share"] = share
        if not last and self.step_id == self.timeline[self.stage]["end"]:
            # Only the reference and its dwell clock change. Carry the hub,
            # wheels, command bus, battery, noise streams and orbit forward.
            self.stage += 1
            next_goal = self.goals[self.timeline[self.stage]["target"]]
            if self.dynamic_contract and not cfg.same_reference(self.goal, next_goal):
                self.last_event = None
            self.goal = next_goal
            # A hold has no reference change, so the previous dwell counts.
            # A new scheduled slew always starts its own qualification window.
            if self.timeline[self.stage]["kind"] != "rest":
                self.inside_since = None
            self.current = self.observe(self.raw)
        return self.outer(), score, last, False, {}

    def consume(self, raw, initial=False):
        sat = self.sim.satellite
        logs = sat.logs
        # SWIG recorders are reused by the base slew. Snapshot these first.
        power = -logs["coil"].netPower.copy()
        applied = logs["applied"].mtbNetTorque_B.copy()
        spin = np.column_stack([logs[f"rw{i}"].Omega for i in range(3)])
        extra, projected = cfg.rewards(spin, applied, power)
        if self.record:
            r = logs["body"].r_BN_N.copy()
            field = logs["field"].magField_N.copy()
            measured = logs["field_body"].tam_B.copy()
            dipole = logs["dipole"].mtbDipoleCmds[:, :3].copy()
            counter = logs["counter"].torqueRequestBody.copy()
            earth = sat.command.earth_history
        terms = super().consume(raw, initial)
        if not initial:
            terms.update(extra)
            if self.with_cmg:
                # Apply the same marginal cost as RW electricity to CMG draw.
                terms["cmg"] = -0.012 * sat.interface.allocator.cost_wh * 3600
                sat.interface.allocator.cost_wh = 0.0
                if self.handover_cost:
                    # Charge transitions in (t0, t1], including a grant mid-action.
                    # A blocked request and the initial RW selection both cost zero.
                    count = (
                        sat.interface.allocator.handover_count - self.previous_handovers
                    )
                    self.grant = None
                    if self.dynamic_contract and count:
                        if count != 1:
                            raise RuntimeError("Multiple grants in one selector step")
                        self.grant = cfg.charge_handover(
                            self.dynamic_contract,
                            self.last_event,
                            self.stage,
                            *sat.interface.allocator.last_grant,
                        )
                        self.last_event = self.grant
                        self.events.append(self.grant)
                        terms["handover"] = -self.grant["penalty"]
                    else:
                        terms["handover"] = -self.handover_cost * count
            if self.end_reason:
                terms["terminal"] = -4.0
            elif self.step_id == self.timeline[self.stage]["end"]:
                passed = (
                    self.inside_since is not None
                    and self.step_id * 4 - self.inside_since >= cfg.ac.LOCK_SECONDS
                )
                terms["terminal"] = 4.0 if passed else -4.0
        if self.record:
            if len(power) != len(earth):
                raise RuntimeError("Earth rotation and actuator clocks diverged")
            for i, f in enumerate(self.frames[-len(power) :]):
                if not initial:
                    self.coil_wh += float(power[i]) * self.dt / 3600
                    self.impulse += float(projected[i]) * self.dt
                f.update(
                    stage=self.stage,
                    rate_scale=sat.interface.governor.history[i],
                    position_m=r[i].tolist(),
                    earth_dipole_t=earth[i],
                    field_n_t=field[i].tolist(),
                    field_b_t=measured[i].tolist(),
                    dipole_am2=dipole[i].tolist(),
                    magnetic_nm=applied[i].tolist(),
                    feedforward_nm=counter[i].tolist(),
                    coil_w=float(power[i]),
                    coil_wh=self.coil_wh,
                    momentum_nms=float(np.linalg.norm(spin[i]) * cfg.JS),
                    impulse_nms=self.impulse,
                )
            if self.with_cmg:
                cmg = sat.interface.allocator
                if len(cmg.history) != len(power):
                    raise RuntimeError("CMG telemetry out of step")
                for f, row in zip(self.frames[-len(power) :], cmg.history, strict=True):
                    self.cmg_wh += row["cmg_w"] * self.dt / 3600
                    f.update(**row, cmg_wh=self.cmg_wh)
                    if self.joint:
                        f["cmg_wheel_share"] = cmg.wheel_share
                cmg.history.clear()
            earth.clear()
            sat.interface.governor.history.clear()
        return terms

    def run(self, number, branch, mission, actor):
        if branch not in cfg.branches(
            True, self.joint, self.switching, self.handover_cost, self.dynamic_contract
        ):
            raise ValueError("Unknown momentum strategy")
        self.with_cmg = branch not in cfg.BRANCHES
        strategy = branch
        if self.with_cmg:
            branch = branch.removeprefix("cmg_")
        state, _ = self.reset(options=dict(record=True, case_seed=number))
        for _ in range(self.n_steps):
            if self.switching:
                # Keep the original native-rate reference for legacy archives.
                # In a cost comparison all requests use the same clock.
                probability = (
                    actor(state) if branch in ("rla", "cost", "dynamic") else None
                )
                choice = int(probability > 0.5) if probability is not None else None
                if branch == "cadence":
                    choice = int(cfg.cadence_request(state, self.current))
                state, _, done, _, _ = self.step(choice)
                if probability is not None:
                    self.actions[-1]["cmg_probability"] = probability
                if done:
                    break
                continue
            share = 1.0
            if branch == "baseline":
                action = -1.0
            elif branch == "fixed":
                action = 1.0
            elif branch == "projected":
                action = 2 * cfg.analytic(state) - 1
            else:
                if self.joint:
                    action, predicted_share = actor(state)
                    if branch == "eco":
                        share = -1.0
                    elif branch == "joint":
                        share = predicted_share
                else:
                    action = actor(state)
            state, _, done, _, _ = self.step(
                [action, share] if self.joint else [action]
            )
            if done:
                break
        result = cfg.summarize(self.frames, self.actions, mission, self.end_reason)
        return result, dict(
            seed=number, strategy=strategy, frames=self.frames, actions=self.actions
        )
