"""Isolated V5 attitude experiment using a real BSK-RL task and its native RW loop.

The policy schedules positive gains. Neither learner nor baseline can write the
spacecraft state, change the setpoint, bypass motor limits or access future data.
"""

import os
from importlib.metadata import version
from pathlib import Path

import gymnasium as gym
import numpy as np
from Basilisk.utilities import RigidBodyKinematics as rbk
from Basilisk.utilities import orbitalMotion
from bsk_rl import SatelliteTasking, act, obs, sats
from bsk_rl.sim import dyn, fsw

if __package__:
    from . import learning_attitude_core as core
else:
    import learning_attitude_core as core

EPOCH = "2024 MAR 20 12:00:00.000 (UTC)"
CAPACITY = 80.0 * 3600
NATIVE_ARGS = dict(
    mass=330.0,
    width=1.38,
    depth=1.04,
    height=1.58,
    K=core.FIXED[0],
    P=core.FIXED[1],
    Ki=-1.0,
    u_max=core.MOTOR_LIMIT,
    maxWheelSpeed=6000.0,
    rwBasePower=core.BASE_W,
    rwElecToMechEfficiency=core.EFFICIENCY,
    rwMechToElecEfficiency=0.0,
    basePowerDraw=-22.0,
    storedCharge_Init=58.0 * 3600,
    batteryStorageCapacity=CAPACITY,
)


def initial_conditions(seed):
    """Deterministic initial conditions independent of SB3 and reset ordering."""
    phase, attitude = core.attitude_sample(seed)
    inc = np.deg2rad(51.6)
    r = (orbitalMotion.REQ_EARTH + 550) * 1000.0
    speed = np.sqrt(orbitalMotion.MU_EARTH * 1e9 / r)
    c, s = np.cos(phase), np.sin(phase)
    plane = np.array([[1, 0, 0], [0, np.cos(inc), np.sin(inc)]])
    return dict(
        **attitude,
        oe=None,
        rN=(r * np.array([c, s]) @ plane).tolist(),
        vN=(speed * np.array([-s, c]) @ plane).tolist(),
    )


class PointingSatellite(sats.Satellite):
    dyn_type = dyn.BasicDynamicsModel
    fsw_type = fsw.BasicFSWModel
    action_spec = [act.AttitudeSetpoint(control_period=core.PERIOD)]
    observation_spec = [
        obs.SatProperties(
            *[
                dict(prop=p)
                for p in (
                    "sigma_BN",
                    "omega_BN_B",
                    "wheel_speeds",
                    "battery_charge_fraction",
                )
            ]
        )
    ]

    def reset_during_sim_init(self):
        super().reset_during_sim_init()
        d = self.dynamics
        messages = dict(
            body=d.scObject.scStateOutMsg,
            battery=d.powerMonitor.batPowerOutMsg,
            solar=d.solarPanel.nodePowerOutMsg,
        )
        for i in range(3):
            messages[f"rw{i}"] = d.rwStateEffector.rwOutMsgs[i]
            messages[f"bus{i}"] = d.rwPowerList[i].nodePowerOutMsg
        self.logs = {name: msg.recorder() for name, msg in messages.items()}
        for rec in self.logs.values():
            self.simulator.AddModelToTask(d.task_name, rec, ModelPriority=1)


class SlewEnv(gym.Env):
    """Expose a scheduled feedback action every 4 s and integrate costs at native rate."""

    satellite_type = PointingSatellite
    record_loss = False
    held_motors = False
    end_reason = None
    report_progress = True
    make_initial = staticmethod(initial_conditions)

    def __init__(self, target, steps, train_seed, dt=core.SAMPLE):
        super().__init__()
        self.goal = rbk.euler3212MRP(np.deg2rad(target[::-1]))
        if np.linalg.norm(self.goal) > 1:
            self.goal = -self.goal / (self.goal @ self.goal)
        self.n_steps, self.dt = steps, dt
        self.episode = train_seed
        self.training = []
        self.action_space = gym.spaces.Box(-1, 1, shape=(2,), dtype=np.float32)
        self.observation_space = gym.spaces.Box(
            -np.inf, np.inf, shape=(len(core.FEATURES),), dtype=np.float32
        )
        self.sim = SatelliteTasking(
            satellite=self.satellite_type("Pointing", sat_args=NATIVE_ARGS.copy()),
            time_limit=core.PERIOD * steps,
            max_step_duration=core.PERIOD,
            sim_rate=dt,
            world_args=dict(utc_init=EPOCH),
            sat_arg_randomizer=lambda satellites: {satellites[0]: self.initial},
        )

    def close(self):
        self.sim.close()

    def observe(self, raw):
        # Principal relative attitude including the MRP shadow set at 180 degrees.
        e = rbk.C2MRP(rbk.MRP2C(raw[:3]) @ rbk.MRP2C(self.goal).T)
        return core.features(e, raw[3:6], raw[6:9], 1 - self.step_id / self.n_steps)

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self.record = bool(options and options.get("record"))
        if self.record:
            self.case_seed = options["case_seed"]
        else:
            self.episode += 1
            self.case_seed = self.episode
        self.initial = self.make_initial(self.case_seed)
        raw, _ = self.sim.reset(seed=self.case_seed)
        self.step_id = 0
        self.end_reason = None
        self.score = self.energy_wh = 0.0
        self.inside_since = None
        self.frames, self.actions = [], []
        self.current = self.observe(raw)
        self.consume(raw, initial=True)
        return self.current, {}

    def consume(self, raw, initial=False):
        rec = self.sim.satellite.logs
        t = rec["body"].times()
        seconds = t / 1_000_000_000
        expected = 1 if initial else round(core.PERIOD / self.dt)
        if self.end_reason and 0 < len(t) <= expected:
            expected = len(t)
        end = 0.0 if initial else (self.step_id - 1) * core.PERIOD + expected * self.dt
        if len(t) != expected or seconds[-1] != end:
            raise RuntimeError(
                f"Missing native integration samples at step {self.step_id}: {t}"
            )
        sigma = rec["body"].sigma_BN
        omega = rec["body"].omega_BN_B
        motors = np.column_stack([rec[f"rw{i}"].u_current for i in range(3)])
        speeds = np.column_stack([rec[f"rw{i}"].Omega for i in range(3)])
        draw = -np.column_stack([rec[f"bus{i}"].netPower for i in range(3)])
        soc = rec["battery"].storageLevel / CAPACITY
        solar = rec["solar"].netPower
        theta, rate = core.errors(sigma, omega, self.goal)
        inside = (theta <= core.ANGLE_DEG) & (rate <= core.RATE_DPS)
        if not inside[-1]:
            self.inside_since = None
        elif not inside.all():
            self.inside_since = float(seconds[np.flatnonzero(~inside)[-1] + 1])
        elif self.inside_since is None:
            self.inside_since = float(seconds[0])
        last = self.step_id == self.n_steps
        locked = (
            self.inside_since is not None
            and seconds[-1] - self.inside_since >= core.LOCK_SECONDS
        )
        amounts = None
        effort = motors
        if self.held_motors:
            # Charge exactly the commands that drove these integration
            # intervals. Keep the original telemetry at its issue time.
            if not initial:
                effort = np.vstack((self.previous_motor, motors[:-1]))
            self.previous_motor = motors[-1].copy()
        if not initial:
            amounts, _ = core.reward_terms(
                theta, rate, effort, draw, self.dt, last, locked
            )
        energies = self.energy_wh + np.cumsum(draw.sum(axis=1)) * (
            0 if initial else self.dt / 3600
        )
        self.energy_wh = float(energies[-1])
        if self.record:
            if any(not np.array_equal(t, x.times()) for x in rec.values()):
                raise RuntimeError("Asynchronous native telemetry")
            if not np.allclose(
                np.r_[sigma[-1], omega[-1], speeds[-1], soc[-1]],
                raw,
                atol=1e-10,
                rtol=1e-10,
            ):
                raise RuntimeError("Observation and raw state diverged")
            for i, second in enumerate(seconds):
                self.frames.append(
                    dict(
                        seconds=float(second),
                        decision=None if initial else self.step_id - 1,
                        sigma_bn=sigma[i].tolist(),
                        omega_rad_s=omega[i].tolist(),
                        wheel_rad_s=speeds[i].tolist(),
                        motor_nm=motors[i].tolist(),
                        torque_nm=(-motors[i]).tolist(),
                        wheel_w=draw[i].tolist(),
                        soc=float(soc[i]),
                        solar_w=float(solar[i]),
                        energy_wh=float(energies[i]),
                        error_deg=float(theta[i]),
                        rate_dps=float(rate[i]),
                        inside=bool(inside[i]),
                    )
                )
        for x in rec.values():
            x.clear()
        return amounts

    def step(self, action):
        if self.step_id >= self.n_steps:
            raise RuntimeError("Reset before the next task")
        command = np.asarray(action, dtype=float)
        k, p = core.gains(command)
        control = self.sim.satellite.fsw.mrpFeedbackControl
        control.K, control.P = k, p
        raw, _, done, truncated, _ = self.sim.step(self.goal.copy())
        self.step_id += 1
        last = self.step_id == self.n_steps
        if (
            self.record_loss
            and self.record
            and (done or truncated)
            and not self.sim.satellite.is_alive()
        ):
            if raw[-1] <= 0:
                self.end_reason = "battery"
            elif max(abs(raw[6:9])) >= NATIVE_ARGS["maxWheelSpeed"] * np.pi / 30:
                self.end_reason = "wheel"
            else:
                raise RuntimeError("Unidentified native termination")
            last = True
        elif (done or truncated) and not last:
            raise RuntimeError("Spacecraft unavailable before end of attitude maneuver")
        terms = self.consume(raw)
        score = sum(terms.values())
        self.score += score
        if self.record:
            self.actions.append(
                dict(
                    seconds=(self.step_id - 1) * core.PERIOD,
                    input=self.current.tolist(),
                    action=command.tolist(),
                    k=k,
                    p=p,
                    terms=terms,
                    reward=score,
                    cumulative=self.score,
                )
            )
        elif last:
            self.training.append(self.score)
            if self.report_progress and (path := os.getenv("SAT_SIM_PPO_PROGRESS")):
                Path(path).write_text(str(len(self.training)), encoding="ascii")
        self.current = self.observe(raw)
        return self.current, score, last, False, {}

    def rollout(self, seed, actor=None):
        state, _ = self.reset(options=dict(case_seed=seed, record=True))
        for _ in range(self.n_steps):
            state, *_ = self.step(actor(state) if actor is not None else np.zeros(2))
        return dict(
            **core.summarize(self.frames),
            score=self.score,
            frames=self.frames,
            actions=self.actions,
        )


def frozen_actor(
    policy, *, features=core.FEATURES, schema=core.FORMAT, outputs=2, logits=False
):
    """Read deterministic actor weights only. Never deserialize Python objects."""
    if (
        policy.get("format") != schema
        or policy.get("features") != list(features)
        or len(policy["layers"]) != 3
    ):
        raise ValueError("Incompatible attitude policy")
    params = []
    width = len(features)
    for item, out in zip(policy["layers"], (32, 32, outputs), strict=True):
        w, b = (np.asarray(item[k], dtype=np.float32) for k in ("weights", "bias"))
        if (
            w.shape != (out, width)
            or b.shape != (out,)
            or not (np.isfinite(w).all() and np.isfinite(b).all())
        ):
            raise ValueError("Invalid attitude actor parameters")
        params.append((w, b))
        width = out

    def evaluate(state):
        x = np.asarray(state, dtype=np.float32)
        for w, b in params[:-1]:
            x = np.tanh(w @ x + b)
        w, b = params[-1]
        raw = w @ x + b
        return raw if logits else np.clip(raw, -1.0, 1.0)

    return evaluate


def train(env, seed, episodes, mission, *, features=core.FEATURES, schema=core.FORMAT):
    import torch
    from stable_baselines3 import PPO

    torch.set_num_threads(1)
    rollout = 2 if episodes == 4 else 6
    if episodes % rollout:
        raise ValueError("PPO requires complete trajectory batches")
    args = dict(
        n_steps=env.n_steps * rollout,
        batch_size=env.n_steps * 2,
        n_epochs=8,
        learning_rate=0.002,
        gamma=0.98,
        gae_lambda=0.95,
        policy_kwargs=dict(net_arch=[32, 32], log_std_init=-0.9),
    )
    model = PPO("MlpPolicy", env, seed=seed, device="cpu", **args)
    model.learn(total_timesteps=env.n_steps * episodes)
    if len(env.training) != episodes or model.num_timesteps != env.n_steps * episodes:
        raise RuntimeError("PPO training run overran requested episode count")
    layers = [
        m
        for m in model.policy.mlp_extractor.policy_net
        if isinstance(m, torch.nn.Linear)
    ]
    layers.append(model.policy.action_net)
    policy = dict(
        format=schema,
        mission=mission,
        features=list(features),
        training_seed=seed,
        episodes=episodes,
        algorithm="PPO",
        hyperparameters=args,
        activation="tanh",
        layers=[
            dict(weights=m.weight.detach().tolist(), bias=m.bias.detach().tolist())
            for m in layers
        ],
    )
    actor = frozen_actor(
        policy, features=features, schema=schema, outputs=env.action_space.shape[0]
    )
    # No holdout outputs are used to choose checkpoints. Check the exported actor
    # against SB3's deterministic path on a sample from the last training batch.
    for state in model.rollout_buffer.observations[:: env.n_steps]:
        sb3, _ = model.predict(state.ravel(), deterministic=True)
        if not np.allclose(actor(state.ravel()), sb3, atol=2e-6, rtol=2e-6):
            raise RuntimeError("Saved PPO actor differs from the original")
    return policy


def mission_definition(env, target, steps):
    return dict(
        target_deg=list(target),
        target_mrp=env.goal.tolist(),
        sample_s=core.SAMPLE,
        steps=steps,
        period_s=core.PERIOD,
        duration_s=steps * core.PERIOD,
        angle_deg=core.ANGLE_DEG,
        rate_dps=core.RATE_DPS,
        hold_s=core.LOCK_SECONDS,
        epoch=EPOCH,
        spacecraft=NATIVE_ARGS.copy(),
        reward=core.FORMAT,
    )


def attitude_experiment(
    seed, episodes, steps, *, target=core.GOAL, frozen=None, samples=None
):
    if frozen is not None:
        if episodes:
            raise ValueError("Cannot retrain during independent evaluation")
        target = frozen["mission"]["target_deg"]
    if (
        steps not in (30, 45, 60)
        or len(target) != 3
        or any(
            not -bound <= v <= bound
            for v, bound in zip(target, (180, 90, 180), strict=True)
        )
    ):
        raise ValueError("Invalid attitude scenario")
    env = SlewEnv(target, steps, seed)
    try:
        mission = mission_definition(env, target, steps)
        policy = train(env, seed, episodes, mission) if frozen is None else frozen
        if policy["mission"] != mission:
            raise ValueError("Frozen mission changed")
        actor = frozen_actor(policy)
        numbers = (
            samples or [seed, *range(seed + 31, seed + 40)]
            if frozen is not None
            else [seed, *range(seed + 1001, seed + 1010)]
        )
        origin = policy["training_seed"]
        if (
            len(set(numbers)) != len(numbers)
            or numbers[0] != seed
            or any(
                origin < n <= origin + policy["episodes"]
                or (
                    frozen is not None
                    and (n == origin or origin + 1001 <= n <= origin + 1009)
                )
                for n in numbers
            )
        ):
            raise ValueError("Reused training or validation seeds")
        pairs = []
        for number in numbers:
            baseline = env.rollout(number)
            learned = env.rollout(number, actor)
            if baseline["frames"][0] != learned["frames"][0]:
                raise RuntimeError("Unpaired initial conditions")
            pairs.append(
                dict(seed=number, case=env.initial, baseline=baseline, learned=learned)
            )
        return dict(
            **pairs[0],
            task=core.TASK,
            steps=steps,
            mission=mission,
            version=version("bsk-rl"),
            packages={
                p: version(p)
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
            evaluation=core.aggregate(pairs),
            holdouts=pairs[1:],
        )
    finally:
        env.close()
