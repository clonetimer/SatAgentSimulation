"""RL-A through RL-D on V5's native, guarded RW / VSCMG / MTB platform."""

import math
import numpy as np
from gymnasium.spaces import Box, MultiDiscrete

if __package__:
    from . import learning_autonomy as task, learning_cmg_native as cmg
    from .learning_momentum_native import MomentumEnv, MomentumSatellite, cfg, slew
else:
    import learning_autonomy as task
    import learning_cmg_native as cmg
    from learning_momentum_native import MomentumEnv, MomentumSatellite, cfg, slew


class ManagedCluster(cmg.Cluster):
    """A decision changes a reference or allocation, never a simulated state."""

    def __init__(self, sat, governor):
        super().__init__(sat, governor)
        self.fault = sat.motor_outage
        self.failed = None
        self.plan = None
        self.repair = 0.0
        self.phase_limit = None

    def gain_scale(self, sigma, w, speed):
        # Preserve the existing slew, coupling, braking and singularity bounds.
        ceiling = super().gain_scale(sigma, w, speed)
        self.phase_limit = ceiling
        if self.plan is None or self.plan == "accelerate":
            return ceiling
        if self.plan == "brake":
            # Suppress proportional drive. The native rate damper is still on.
            return 0.0
        if self.plan == "fine":
            return min(ceiling, 0.88)
        if self.plan != "coast":
            raise ValueError("Unknown attitude phase")
        # Match the projected angular rate, leaving transverse damping active.
        e = slew.rbk.C2MRP(slew.rbk.MRP2C(sigma) @ self.governor.target.T)
        aligned = -float(e @ w) / max(1e-15, float(e @ e))
        return min(
            ceiling, max(0.0, aligned * self.governor.control.P / self.governor.gain)
        )

    @property
    def unpowered_axis(self):
        return self.failed

    def operating_preference(self, preferred):
        if self.failed is None:
            return preferred
        # 'preferred' is the desired RW part of the motor request. Send the
        # missing axis to the native CMG steering solver, *before* rate limits.
        i = self.failed
        self.redirect = float(preferred[i]) * self.repair
        adjusted = preferred.copy()
        adjusted[i] -= self.redirect
        return adjusted

    def command(self, nanos, request, sigma, w, speed):
        t = nanos / 1e9
        self.redirect = 0.0
        self.failed = None
        fault = self.fault
        if fault and fault["start_s"] <= t < fault["end_s"]:
            self.failed = fault["wheel"] - 1
        motor = super().command(nanos, request, sigma, w, speed)
        lost = 0.0
        if self.failed is not None:
            # Open motor drive. The rotor itself still spins and exchanges
            # momentum with the hub. Its baseline electronics remain powered.
            lost = float(motor[self.failed])
            motor[self.failed] = 0.0
        if self.history is not None:
            self.history[-1].update(
                offline_wheel=0 if self.failed is None else self.failed + 1,
                unavailable_nm=lost,
                redirect_nm=self.redirect,
                phase=self.plan,
                repair_request=self.repair,
                share_request=self.wheel_share,
            )
        return motor


class ManagedSatellite(MomentumSatellite):
    allocator_type = ManagedCluster


class AttitudeTask(MomentumEnv):
    satellite_type = ManagedSatellite
    report_progress = False

    def __init__(self, settings, seed, curriculum=None):
        self.settings = settings
        self.mode = settings["stage"]
        task.require(
            curriculum is None
            or (self.mode in ("B", "C") and curriculum == task.PHASE_CURRICULUM),
            "Unknown training curriculum",
        )
        self.curriculum = curriculum
        super().__init__(
            settings["targets_deg"],
            settings["window_s"] // 4,
            1,
            seed,
            task.NOISE,
            settings["profile"],
            switching=True,
        )
        self.adaptive_slew = True
        self.steering_reserve = True
        self.handover_cost = 2.0
        self.dynamic_contract = cfg.dynamic_contract(2.0, self.config)
        self.observation_space = Box(
            -np.inf, np.inf, shape=(len(task.ATT_OBS),), dtype=np.float32
        )
        self.action_space = MultiDiscrete([len(v) for v in task.HEADS[self.mode]])
        self.contract = slew.base.mission_definition(
            self, settings["targets_deg"][0], self.n_steps
        )
        self.contract.update(
            stage=self.mode,
            timeline=self.timeline,
            targets_deg=settings["targets_deg"],
            targets_mrp=[r.tolist() for r in self.goals],
            wheel_inertia=cfg.JS,
            cmg=cmg.specification(True, True),
            uncertainty=self.config,
            motor_work=cfg.MOTOR_WORK,
            integrator=cfg.INTEGRATOR,
            handover_cost=self.dynamic_contract,
            magnetic_limit_am2=cfg.M_MAX,
            switching=cfg.SWITCHING,
            fault=settings.get("fault"),
            initial_soc=settings.get("initial_soc", 0.725),
        )
        if curriculum:
            self.contract["curriculum"] = curriculum
        self.contract["spacecraft"]["storedCharge_Init"] = (
            self.contract["initial_soc"] * slew.base.CAPACITY
        )

    def make_initial(self, seed):
        initial = super().make_initial(seed)
        sat = self.sim.satellite
        sat.motor_outage = None
        if self.mode == "D":
            fault = self.settings["fault"].copy()
            if not self.record:
                rng = np.random.default_rng([seed, 0xAF02])
                fault["wheel"] = int(rng.integers(1, 4))
                offset = int(rng.integers(-3, 4)) * 4
                offset = min(
                    self.n_steps * 4 - 4 - fault["end_s"],
                    max(4 - fault["start_s"], offset),
                )
                fault["start_s"] += offset
                fault["end_s"] += offset
            sat.motor_outage = fault
        if self.mode == "C":
            charge = self.settings["initial_soc"]
            if not self.record:
                charge = float(np.random.default_rng([seed, 0xAC]).uniform(0.4, 0.85))
            initial["storedCharge_Init"] = charge * slew.base.CAPACITY
        return initial

    def reset(self, *, seed=None, options=None):
        self.load_w = 0.0
        return super().reset(seed=seed, options=options)

    def outer(self):
        v = super().outer()
        sat = self.sim.satellite
        failure = sat.interface.allocator.failed
        a = 0 if failure is None else failure + 1
        sun = float(sat.dynamics.solarPanel.nodePowerOutMsg.read().netPower)
        soc = float(self.raw[-1])
        meas = list(v) + [
            min(2.0, self.load_w / 100.0),
            (soc - 0.6) * 4.0,
            sun / 100.0,
            float(self.current[11]),
            float(bool(a)),
            a / 3.0,
            float(self.current[5 + a]) / 8 if a else 0.0,
        ]
        return np.asarray(meas, dtype=np.float32)

    def nominal(self, obs):
        use = cfg.cadence_request(obs, self.current)
        if self.mode == "D":
            return [int(use or obs[12] > 0), 2 if obs[12] > 0 else 0]
        return [int(use)] + [0] * (len(self.action_space.nvec) - 1)

    def step(self, action):
        selection = list(map(int, action))
        labels = task.decision(self.mode, selection)
        cluster = self.sim.satellite.interface.allocator
        cluster.plan = labels[1] if self.mode in ("B", "C") else None
        cluster.wheel_share = 1.0 - selection[2] * 0.5 if self.mode == "C" else 1.0
        cluster.repair = selection[1] * 0.5 if self.mode == "D" else 0.0
        result = super().step(selection[0])
        if self.record:
            self.actions[-1].update(
                wheel_work_wh=self.draw_wh, cut_fraction=self.fraction
            )
        return result

    def consume(self, raw, initial=False):
        before = self.energy_wh
        amounts = super().consume(raw, initial)
        if self.record:
            rows = self.frames[-(1 if initial else round(4 / self.dt)) :]
            for f in rows:
                f["attitude_w"] = sum(f["wheel_w"]) + f["coil_w"] + f["cmg_w"]
                f["total_wh"] = f["energy_wh"] + f["coil_wh"] + f["cmg_wh"]
        previous_soc = None if initial else self.last_soc
        self.last_soc = float(raw[-1])
        if initial:
            return amounts
        self.draw_wh = self.energy_wh - before
        self.load_w = self.draw_wh * 900
        self.fraction = 0.0
        fault = self.sim.satellite.motor_outage
        if fault:
            end = self.step_id * 4
            self.fraction = (
                max(0, min(fault["end_s"], end) - max(fault["start_s"], end - 4)) / 4
            )
        return task.stage_reward(
            self.mode,
            amounts,
            self.draw_wh,
            self.last_soc,
            self.fraction,
            previous_soc=previous_soc if self.curriculum else None,
        )

    def metrics(self):
        return attitude_metrics(
            self.contract, self.frames, self.actions, self.end_reason
        )


def attitude_metrics(contract, frames, actions, reason):
    d = cfg.summarize(frames, actions, contract, reason)
    dt = cfg.ac.SAMPLE
    watts = [sum(f["wheel_w"]) for f in frames[1:]]
    d.update(
        peak_wheel_w=max(watts),
        high_work_wh=sum(x for x in watts if x > 40) * dt / 3600,
        final_soc=frames[-1]["soc"],
        phase_s={
            k: sum(f["phase"] == k for f in frames[:-1]) * dt for k in task.PHASES
        },
    )
    fault = contract["fault"]
    if fault:
        affected = [b for a, b in zip(frames, frames[1:]) if a["offline_wheel"]]
        after = [f for f in frames if f["seconds"] >= fault["end_s"]]
        current = next(
            (
                leg
                for leg in contract["timeline"]
                if leg["start"] * 4 <= fault["end_s"] < leg["end"] * 4
            ),
            None,
        )
        ends = current["end"] * 4 if current else 0
        recovery = None
        for i, f in enumerate(after):
            if f["seconds"] + cfg.ac.LOCK_SECONDS > ends:
                break
            tail = after[i : i + 41]
            if len(tail) == 41 and all(r["inside"] for r in tail):
                recovery = f["seconds"] - fault["end_s"]
                break
        d.update(
            failed_rms_deg=math.sqrt(
                sum(f["error_deg"] ** 2 for f in affected) / len(affected)
            )
            if affected
            else None,
            reassigned_nms=dt * sum(abs(f["redirect_nm"]) for f in frames[:-1]),
            unavailable_nms=dt * sum(abs(f["unavailable_nm"]) for f in frames[:-1]),
            fault_s=len(affected) * dt,
            recovery_s=recovery,
            post_fault_s=sum(f["inside"] for f in after[1:] if f["seconds"] <= ends)
            * dt,
        )
    return d
