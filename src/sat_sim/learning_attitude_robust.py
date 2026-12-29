"""V5 robust slew trials in the same BSK-RL dynamics as the ideal experiment."""

import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.utilities import RigidBodyKinematics as rbk

if __package__:
    from . import learning_attitude as base
    from . import learning_attitude_core as core
    from . import learning_attitude_robust_core as robust
else:
    import learning_attitude as base
    import learning_attitude_core as core
    import learning_attitude_robust_core as robust


class BodyLoad(sysModel.SysModel):
    """Apply an exogenous body torque before the spacecraft integrates each interval."""

    def __init__(self, effector, torques):
        super().__init__()
        self.ModelTag = "BodyLoad"
        self.effector = effector
        self.torques = torques.tolist()
        self.tick = 0

    def UpdateState(self, CurrentSimNanos):
        self.effector.extTorquePntB_B = self.torques[self.tick]
        self.tick += 1


class SensorAndMotorInterface(sysModel.SysModel):
    """Native-rate measurement bus and outbound momentum protection."""

    def __init__(self, sat):
        super().__init__()
        self.ModelTag = "SensorAndMotorInterface"
        d = sat.dynamics
        self.nav = d.simpleNavObject.attOutMsg
        self.rw_speed = d.rwStateEffector.rwSpeedOutMsg
        self.request = messaging.ArrayMotorTorqueMsgReader()
        self.request.subscribeTo(sat.fsw.rwMotorTorque.rwMotorTorqueOutMsg)
        self.measured = messaging.NavAttMsg()
        self.protected = messaging.ArrayMotorTorqueMsg()
        self.effector = d.extForceTorqueObject
        self.inertia = np.array([rw.Js for rw in d.rwFactory.rwList.values()])
        self.dt = sat.sample_dt
        self.limit = d.maxWheelSpeed / robust.RPM
        rotation, self.gyro, self.torques = sat.streams
        self.delta = np.array(
            [rbk.PRV2MRP(v) if v.any() else np.zeros(3) for v in rotation]
        )
        self.tick = 0
        self.trace = []
        self.extra_body_torque = None
        self.allocator = None
        self.governor = None

    def UpdateState(self, CurrentSimNanos):
        i = self.tick
        nav = self.nav.read()
        sigma = rbk.addMRP(nav.sigma_BN, self.delta[i])
        omega = nav.omega_BN_B + self.gyro[i]
        data = messaging.NavAttMsgPayload()
        data.sigma_BN = sigma
        data.omega_BN_B = omega
        self.measured.write(data, CurrentSimNanos, self.moduleID)
        speed = np.asarray(self.rw_speed.read().wheelSpeeds[:3])
        request = (
            np.asarray(self.request().motorTorque[:3])
            if self.request.isWritten()
            else np.zeros(3)
        )
        if self.extra_body_torque is not None:
            # Wheels react on the hub with the opposite sign of motor torque.
            request = request - self.extra_body_torque.read().torqueRequestBody
        if self.allocator is not None:
            request = self.allocator.command(
                CurrentSimNanos, request, sigma, omega, speed
            )
        safe, active = robust.protect(request, speed, self.inertia, self.dt, self.limit)
        # An open drive cannot apply the guard's braking torque, even if
        # body coupling carries the free rotor across the speed margin.
        if (axis := getattr(self.allocator, "unpowered_axis", None)) is not None:
            safe[axis], active[axis] = 0.0, False
        output = messaging.ArrayMotorTorqueMsgPayload()
        output.motorTorque = safe.tolist()
        self.protected.write(output, CurrentSimNanos, self.moduleID)
        self.last = sigma, omega
        if self.governor is not None:
            self.governor.update(sigma, omega, speed)
        external = np.asarray(self.effector.torqueExternalPntB_B).reshape(-1)
        self.trace.append(
            (
                CurrentSimNanos / 1_000_000_000,
                sigma,
                omega,
                request,
                safe,
                active,
                external,
                self.request.timeWritten() / 1_000_000_000
                if self.request.isWritten()
                else None,
            )
        )
        self.tick += 1


class RobustSatellite(base.PointingSatellite):
    def reset_during_sim_init(self):
        super().reset_during_sim_init()
        d = self.dynamics
        if self.compensated:
            control = self.fsw.mrpFeedbackControl
            control.rwParamsInMsg.subscribeTo(self.fsw.fswRwConfigMsg)
            control.rwSpeedsInMsg.subscribeTo(d.rwStateEffector.rwSpeedOutMsg)
            control.controlLawType = 1
        self.body_load = BodyLoad(d.extForceTorqueObject, self.streams[2])
        self.interface = SensorAndMotorInterface(self)
        self.fsw.trackingError.attNavInMsg.subscribeTo(self.interface.measured)
        d.rwStateEffector.rwMotorCmdInMsg.subscribeTo(self.interface.protected)
        self.simulator.AddModelToTask(d.task_name, self.body_load, ModelPriority=2100)
        self.simulator.AddModelToTask(d.task_name, self.interface, ModelPriority=1200)


class RobustEnv(base.SlewEnv):
    satellite_type = RobustSatellite

    def __init__(self, target, steps, train_seed, config, profile="normal"):
        super().__init__(target, steps, train_seed)
        self.config = config
        self.profile = profile
        self.compensated = True

    def make_initial(self, seed):
        initial = base.initial_conditions(seed)
        rng = np.random.default_rng([seed, 0xB517])
        stressed = self.profile == "preloaded" if self.record else rng.random() < 0.25
        if stressed:
            initial["wheelSpeeds"][0] = core.preload_rpm(rng)
        params = (
            self.config
            if self.record
            else {
                name: value * rng.uniform(0.5, 1.5)
                for name, value in self.config.items()
            }
        )
        sat = self.sim.satellite
        sat.sample_dt = self.dt
        sat.compensated = self.compensated
        sat.streams = robust.environment(
            seed, 1 + round(core.PERIOD * self.n_steps / self.dt), self.dt, params
        )
        return initial

    def observe(self, raw):
        # The policy sees the same noisy sample as the native tracking controller.
        sigma, omega = self.sim.satellite.interface.last
        return super().observe(np.r_[sigma, omega, raw[6:]])

    def step(self, action):
        selected = (
            robust.gain_command(self.current, action) if self.compensated else action
        )
        result = super().step(selected)
        if self.record:
            self.actions[-1]["actor_action"] = np.asarray(action).tolist()
        return result

    def consume(self, raw, initial=False):
        bus = self.sim.satellite.interface
        terms = super().consume(raw, initial)
        samples = bus.trace
        expected = 1 if initial else round(core.PERIOD / self.dt)
        if not (
            0 < len(samples) <= expected
            if self.end_reason
            else len(samples) == expected
        ):
            raise RuntimeError("Missing sensor updates")
        if not initial:
            # Limit sensitivity to transient high electrical draw at high preload.
            # The telemetry and electricity integral always retain the full power.
            terms["energy"] = terms["energy"] / (1 - terms["energy"] / 1.5)
            terms["headroom"] = (
                -0.35 * sum(int(x[5].any()) for x in samples) * self.dt / core.PERIOD
            )
        if self.record:
            measured = core.errors(
                [s[1] for s in samples], [s[2] for s in samples], self.goal
            )
            for j, (f, sample) in enumerate(
                zip(self.frames[-len(samples) :], samples, strict=True)
            ):
                (
                    seconds,
                    sigma,
                    omega,
                    requested,
                    safe,
                    limited,
                    disturbance,
                    request_s,
                ) = sample
                if abs(f["seconds"] - seconds) > 1e-8:
                    raise RuntimeError("Sensor and native telemetry are out of sync")
                f.update(
                    measured_error_deg=float(measured[0][j]),
                    measured_rate_dps=float(measured[1][j]),
                    measured_sigma_bn=sigma.tolist(),
                    measured_omega_rad_s=omega.tolist(),
                    request_nm=requested.tolist(),
                    safe_nm=safe.tolist(),
                    speed_limited=limited.tolist(),
                    disturbance_nm=disturbance.tolist(),
                    request_s=request_s,
                )
        samples.clear()
        return terms

    def rollout(self, seed, actor=None, *, compensated=False):
        self.compensated = compensated
        result = super().rollout(seed, actor)
        bus = self.sim.satellite.interface
        series = self.frames
        if not np.allclose(
            [f["disturbance_nm"] for f in series], bus.torques, rtol=0, atol=1e-12
        ) or not np.allclose(
            [f["safe_nm"] for f in series],
            [f["motor_nm"] for f in series],
            rtol=0,
            atol=1e-12,
        ):
            raise RuntimeError(
                "Body load or protected motor torque did not reach native dynamics"
            )
        result.update(robust.wheel_metrics(self.frames, bus.limit, self.dt))
        return result


def reference_policy(seed, steps, episodes, target, nominal):
    """Reuse the exact ideal actor when available, or run that original training once."""
    if nominal is not None:
        return nominal
    env = base.SlewEnv(target, steps, seed)
    env.report_progress = False
    try:
        mission = base.mission_definition(env, target, steps)
        actor = base.train(env, seed, episodes, mission)
        return dict(id=None, policy=actor, scores=env.training)
    finally:
        env.close()


def robust_experiment(
    seed,
    episodes,
    steps,
    *,
    target=core.GOAL,
    frozen=None,
    samples=None,
    nominal=None,
    config=None,
    profile="normal",
):
    if frozen is not None:
        if episodes or frozen["format"] != robust.FORMAT or nominal is not None:
            raise ValueError("Frozen attitude policies cannot be retrained or swapped")
        target = frozen["mission"]["target_deg"]
        config = frozen["mission"]["uncertainty"]
    if steps not in (30, 45, 60) or profile not in robust.PROFILES:
        raise ValueError("Unknown robustness scenario")
    config = dict(robust.DEFAULTS if config is None else config)
    numbers = (
        (samples or [seed, *range(seed + 31, seed + 40)])
        if frozen is not None
        else [seed, *range(seed + 1001, seed + 1010)]
    )
    origin = seed if frozen is None else frozen["training_seed"]
    rounds = episodes if frozen is None else frozen["episodes"]
    if (
        len(set(numbers)) != len(numbers)
        or numbers[0] != seed
        or any(
            origin < n <= origin + rounds
            or (
                frozen is not None
                and (
                    43 <= n <= 54 or n == origin or origin + 1001 <= n <= origin + 1009
                )
            )
            for n in numbers
        )
    ):
        raise ValueError("Reused training, tuning or initial evaluation seeds")

    reference = (
        reference_policy(seed, steps, episodes, target, nominal)
        if frozen is None
        else frozen["reference"]
    )
    original = reference["policy"]
    env = RobustEnv(target, steps, seed, config, profile)
    try:
        ideal = base.mission_definition(env, target, steps)
        if (
            original["mission"] != ideal
            or original["training_seed"] != origin
            or original["episodes"] != rounds
        ):
            raise ValueError(
                "The original PPO mission or training budget does not match"
            )
        mission = dict(
            ideal,
            reward=robust.FORMAT,
            uncertainty=config,
            retuned_gains=list(core.gains(robust.RETUNED)),
            guard_rpm=robust.GUARD_RPM,
            training_preload_fraction=0.25,
            preload_x_rpm=[-5960, -5700],
            training_scale=[0.5, 1.5],
        )
        if frozen is None:
            actor = base.train(env, seed, episodes, mission)
            policy = dict(
                format=robust.FORMAT,
                mission=mission,
                training_seed=seed,
                episodes=episodes,
                actor=actor,
                reference=reference,
            )
        else:
            policy = frozen
            if policy["mission"] != mission or policy["actor"]["mission"] != mission:
                raise ValueError("Frozen robust mission changed")

        def conventional(state):
            return robust.RETUNED

        previous = base.frozen_actor(original)
        learned = base.frozen_actor(policy["actor"])
        pairs = []
        for number in numbers:
            pair = dict(
                seed=number,
                baseline=env.rollout(number, conventional),
                nominal=env.rollout(number, previous),
                compensated=env.rollout(number, compensated=True),
                learned=env.rollout(number, learned, compensated=True),
                case=env.initial,
            )
            if any(
                pair[b]["frames"][0] != pair["baseline"]["frames"][0]
                for b in robust.BRANCHES[1:]
            ):
                raise RuntimeError("Unpaired initial state or disturbance")
            pairs.append(pair)
        return dict(
            **pairs[0],
            task=robust.TASK,
            steps=steps,
            mission=mission,
            version=base.version("bsk-rl"),
            wheel_profile=profile,
            wheel_inertia=env.sim.satellite.interface.inertia.tolist(),
            packages={
                p: base.version(p)
                for p in (
                    "bsk",
                    "bsk-rl",
                    "gymnasium",
                    "stable-baselines3",
                    "numpy",
                    "torch",
                )
            },
            training=env.training,
            policy=policy,
            evaluation=robust.aggregate(pairs),
            holdouts=pairs[1:],
        )
    finally:
        env.close()
