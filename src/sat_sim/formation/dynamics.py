"""V4 two-spacecraft dynamics. SI, inertial N and chief-centred rotating RTN."""

from math import acos, atan2, degrees, hypot, cos, radians, sin, sqrt
from typing import ClassVar, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, frozen=True
    )


class Supply(Settings):
    tracking: Literal["ideal", "fixed", "single"] = "ideal"
    hinge: Literal["Y", "Z"] = "Z"
    mount_deg: float = Field(0, ge=-180, le=180)
    travel_deg: float = Field(160, ge=0, le=180)
    slew_deg_s: float = Field(2, gt=0, le=180)
    body_radius_m: float = Field(0.4, gt=0, le=10)
    wing_span_m: float = Field(1.2, gt=0, le=50)
    array_w: float = Field(26.0, ge=0, le=10000)
    base_w: float = Field(10.0, ge=0, le=10000)
    service_w: float = Field(5.0, ge=0, le=10000)
    capacity_wh: float = Field(40.0, ge=1, le=10000)
    initial_soc: float = Field(0.9, ge=0, le=1)
    trip: float = Field(0.30, ge=0, le=0.99)
    release: float = Field(0.35, gt=0, le=1)
    protect: bool = True

    @model_validator(mode="after")
    def thresholds(self):
        if self.release <= self.trip:
            raise ValueError("恢复门限须高于保护门限")
        return self

    def illumination(self, old, state, dt):
        if self.tracking == "ideal":
            return 0.0, 0.0, 0.0, 1.0
        # First row gives inertial +X expressed in body axes.
        x, y, z = body_matrix(state["sigma_bn"])[0]
        across = y if self.hinge == "Z" else -z
        projection = hypot(x, across)
        angle = 0.0
        if self.tracking == "single":
            last = old.get("drive_deg", 0.0)
            target = degrees(atan2(across, x)) - self.mount_deg
            # Choose nearest reachable equivalent, otherwise best mechanical stop.
            candidates = [target + turn for turn in (-360, 0, 360)]
            valid = [v for v in candidates if abs(v) <= self.travel_deg]
            if projection < 1e-12:
                goal = last
            elif valid:
                goal = min(valid, key=lambda v: abs(v - last))
            else:
                goal = max(
                    (-self.travel_deg, self.travel_deg),
                    key=lambda v: (round(cos(radians(v - target)), 12), -abs(v - last)),
                )
            step = self.slew_deg_s * dt
            angle = last + max(-step, min(step, goal - last))
        theta = radians(self.mount_deg + angle)
        dot = max(-1.0, min(1.0, float(x * cos(theta) + across * sin(theta))))
        # Parallel rays from the far wing, uniform linear cells along the hinge.
        blocked = 0.5 * min(
            1.0,
            max(
                0.0,
                self.body_radius_m
                * (1 / max(projection, 1e-12) - 1)
                / self.wing_span_m,
            ),
        )
        return angle, degrees(acos(dot)), blocked, max(0.0, dot) * (1 - blocked)

    def advance(self, previous, state, radius, dt):
        # Tracking array, fixed +X Sun, cylindrical umbra, left endpoint sampling.
        x, y, z = state["r_n_m"]
        shadow = bool(x < 0 and y * y + z * z < radius**2)
        old = previous or {}
        drive, incidence, blocked, factor = self.illumination(old, state, dt)
        solar = 0.0 if shadow else self.array_w * factor
        protected = old.get("protected", self.protect and self.initial_soc <= self.trip)
        pv = old.get("solar_w", solar)
        service = 0.0 if protected else self.service_w
        adcs = state.get("wheels", {}).get("load_w", 0.0)
        load = self.base_w + service + adcs
        net = pv - load
        rate = net * 0.95 if net >= 0 else net / 0.95
        start = old.get("remaining_wh", self.capacity_wh * self.initial_soc)
        end = max(0.0, min(self.capacity_wh, start + rate * dt / 3600))
        soc = end / self.capacity_wh
        active = self.protect and (
            soc < self.release if protected else soc <= self.trip
        )
        actual = (end - start) * 3600 / dt if dt else 0.0
        return dict(
            drive_deg=drive,
            incidence_deg=incidence,
            blocked_fraction=blocked,
            shadow=shadow,
            solar_w=solar,
            interval_solar_w=pv,
            load_w=load,
            service_w=service,
            adcs_w=adcs,
            remaining_wh=end,
            soc=soc,
            battery_w=actual,
            curtailed_w=max(0.0, net - actual / 0.95) if dt else 0.0,
            unmet_w=max(0.0, actual * 0.95 - net) if dt else 0.0,
            protected=active,
            interval_protected=protected,
        )


class Satellite(Settings):
    supply: Supply | None = None
    altitude_km: float = Field(500, ge=200, le=36000)
    inclination_deg: float = Field(51.6, ge=0, le=180)
    raan_deg: float = Field(0, ge=0, lt=360)
    phase_deg: float = Field(0, ge=-360, le=360)
    mass_kg: float = Field(100, ge=10, le=10000)
    spin_deg_s: float = Field(0, ge=-1, le=1)

    def initial(self, radius, mu):
        a = radius + self.altitude_km * 1000
        i, node, u = map(radians, (self.inclination_deg, self.raan_deg, self.phase_deg))
        p = np.array([cos(node), sin(node), 0])
        q = np.array([-sin(node) * cos(i), cos(node) * cos(i), sin(i)])
        return a * (cos(u) * p + sin(u) * q), sqrt(mu / a) * (-sin(u) * p + cos(u) * q)


class Hold(Settings):
    extended: bool = False
    degrade: bool = False
    hard: bool = False
    proactive: bool = False
    compensate: bool = False
    scatter: bool = False
    thrust_pct: float = Field(1.0, ge=0, le=20)
    axis_deg: float = Field(0.1, ge=0, le=10)
    open_ms: float = Field(2.0, ge=0, le=100)
    close_ms: float = Field(2.0, ge=0, le=100)
    rise_ms: float = Field(4.0, ge=0, le=100)
    jet_seed: int = Field(17, ge=0, le=2147483647)
    navigation: bool = False
    range_sigma_m: float = Field(0.05, ge=0, le=100)
    position_sigma_m: float = Field(0.1, ge=0, le=100)
    velocity_sigma_m_s: float = Field(0.001, ge=0, le=1)
    nav_delay_s: int = Field(2, ge=0, le=60)
    nav_seed: int = Field(42, ge=0, le=2147483647)
    safety: bool = False
    max_error_m: float = Field(500.0, gt=0, le=1e8)
    min_range_m: float = Field(11850.0, gt=0, le=1e8)
    preposition: bool = False
    rolling: bool = False
    recovery: bool = False
    energy_aware: bool = False
    battery_wh: float = Field(40.0, ge=1, le=10000)
    initial_soc: float = Field(0.9, ge=0, le=1)
    coil_am2_per_a: float = Field(10.0, ge=1, le=1000)
    coil_ohm: float = Field(2.0, ge=0.01, le=100)
    wheel_capacity: float = Field(180.0, ge=1, le=10000)
    wheel_conductance: float = Field(0.18, ge=0.001, le=100)
    sink_c: float = Field(20.0, ge=-100, le=100)
    viscous: float = Field(0.0, ge=0, le=0.00001)
    idle_w: float = Field(0.4, ge=0, le=100)
    efficiency: float = Field(0.8, ge=0.01, le=1)
    unload: bool = False
    dipole_am2: float = Field(10.0, gt=0, le=100)
    start_fraction: float = Field(0.20, gt=0, le=1)
    stop_fraction: float = Field(0.10, ge=0, lt=1)
    wheels: bool = False
    wheel_js: float = Field(0.002, ge=0.0001, le=0.05)
    wheel_speed: float = Field(400.0, ge=10, le=1500)
    wheel_limit_nm: float = Field(0.06, ge=0.00001, le=1)
    event_integration: bool = False
    pulsed: bool = False
    open_s: float = Field(0.04, ge=0, le=0.5)
    close_s: float = Field(0.03, ge=0, le=0.5)
    min_pulse_s: float = Field(0.1, gt=0, le=1)
    rise_s: float = Field(0.08, gt=0, le=1)
    fall_s: float = Field(0.06, gt=0, le=1)
    layout: Literal["ideal", "fixed"] = "ideal"
    arm_m: float = Field(0.25, gt=0, le=2)
    torque_nm: float = Field(0.06, gt=0, le=1)
    enabled: bool = False
    target_rtn_m: list[float] | None = Field(None, min_length=3, max_length=3)
    max_thrust_n: float = Field(1, ge=0.001, le=1)
    isp_s: float = Field(220, ge=1, le=10000)
    propellant_kg: float = Field(2, ge=0, le=1000)


class Formation(Settings):
    max_steps: ClassVar[int] = 12000
    hold: Hold = Hold()
    chief: Satellite = Satellite()
    deputy: Satellite = Satellite(phase_deg=-0.1, mass_kg=80)
    step_s: Literal[1, 2, 5, 10] = 2
    duration_s: int = Field(6000, ge=1, le=86400)

    @model_validator(mode="after")
    def grid(self):
        if self.hold.extended and not self.hold.degrade:
            raise ValueError("长时域规划需要自主降级")
        if self.hold.degrade and not self.hold.hard:
            raise ValueError("安全降级需要硬约束控制")
        if self.hold.hard and not self.hold.proactive:
            raise ValueError("硬约束需要预测卸载")
        if self.hold.proactive and not (
            self.hold.compensate
            and self.hold.unload
            and self.hold.energy_aware
            and self.hold.min_pulse_s
            + self.hold.close_s
            + 0.003 * self.hold.close_ms
            + 1e-6
            < self.step_s
        ):
            raise ValueError(
                "主动卸载需要联合补偿、磁卸载、能源控制及足够的阀门时序余量"
            )
        if self.hold.compensate and not self.hold.scatter:
            raise ValueError("联合补偿需要启用推力器离散性")
        if self.hold.scatter and not (self.hold.safety and self.hold.event_integration):
            raise ValueError("推力器离散性需要安全预调整和脉冲事件积分")
        if self.hold.navigation and (
            not self.hold.safety or self.hold.nav_delay_s % self.step_s
        ):
            raise ValueError("含噪导航需要安全预调整，延迟必须为步长的整数倍")
        if self.hold.safety and not self.hold.preposition:
            raise ValueError("安全预调整需要入影预调整")
        if self.hold.preposition and not self.hold.rolling:
            raise ValueError("入影预调整需要滚动追赶")
        if self.hold.rolling and not self.hold.recovery:
            raise ValueError("滚动规划需要节油追赶")
        if self.hold.recovery and not self.hold.energy_aware:
            raise ValueError("追赶规划须先开启能源自主控制")
        if self.hold.energy_aware:
            panel = self.deputy.supply
            if not (
                self.hold.enabled
                and self.hold.layout == "fixed"
                and panel
                and panel.protect
                and panel.tracking == "single"
                and abs(panel.mount_deg) <= panel.travel_deg
            ):
                raise ValueError(
                    "能源自主控制需要双机保持、从星低电保护和可转至 +X 的单轴太阳阵"
                )
        if self.hold.unload and (
            not self.hold.wheels or self.hold.stop_fraction >= self.hold.start_fraction
        ):
            raise ValueError("磁卸载需启用三轮，退出门限须低于启动门限")
        if (
            self.hold.wheels
            and self.hold.viscous * self.step_s > self.hold.wheel_js * 0.5
        ):
            raise ValueError("请缩短积分步长或降低摩擦")
        if self.hold.wheels and (not self.hold.enabled or self.hold.layout != "fixed"):
            raise ValueError("反作用轮须配合双机固定方向保持")
        if self.hold.event_integration and not (self.hold.pulsed and self.hold.enabled):
            raise ValueError("事件积分需要启用脉冲编队保持")
        if self.hold.pulsed and (
            self.hold.layout != "fixed"
            or self.hold.open_s >= self.hold.min_pulse_s + self.hold.close_s
        ):
            raise ValueError(
                "脉冲模式须选双机固定方向，开阀延迟须小于最小脉宽与关阀延迟之和"
            )
        if self.hold.propellant_kg >= self.deputy.mass_kg:
            raise ValueError("推进剂须小于从星初始总质量")
        if self.hold.target_rtn_m and max(map(abs, self.hold.target_rtn_m)) > 1e8:
            raise ValueError("目标分量超出范围")
        if (
            self.duration_s % self.step_s
            or self.duration_s // self.step_s > self.max_steps
        ):
            raise ValueError(f"时长须为步长的整数倍，且不超过 {self.max_steps} 步")
        return self


ROLES = ("chief", "deputy")


def axes(chief):
    r, v = (np.array(chief[k]) for k in ("r_n_m", "v_n_m_s"))

    h = np.cross(r, v)
    radial = r / np.linalg.norm(r)
    normal = h / np.linalg.norm(h)
    basis = np.stack((radial, np.cross(normal, radial), normal))
    return r, v, h, basis


def relative(chief, deputy):
    r, v, h, basis = axes(chief)
    dr, dv = deputy["r_n_m"] - r, deputy["v_n_m_s"] - v
    # The derivative of relative position in rotating coordinates includes transport.
    rotating = dv - np.cross(h / (r @ r), dr)
    distance = float(np.linalg.norm(dr))
    return dict(
        range_m=distance,
        range_rate_m_s=float(dr @ dv) / distance if distance else None,
        dr_n_m=dr.tolist(),
        dv_n_m_s=dv.tolist(),
        r_rtn_m=(basis @ dr).tolist(),
        v_rtn_m_s=(basis @ rotating).tolist(),
    )


def body_matrix(sigma):
    # Body to inertial, using Basilisk's modified Rodrigues parameters.
    s = np.asarray(sigma)
    a = s @ s
    x, y, z = 2 * s / (1 + a)
    k = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    return np.eye(3) + 2 * ((1 - a) / (1 + a) * k + k @ k)


def limited(v, cap):
    return v * min(1.0, cap / max(float(np.linalg.norm(v)), 1e-20))


class ReconfigPlant(Formation):
    max_steps: ClassVar[int] = 604800
    duration_s: int = Field(12000, ge=1, le=604800)


class Reconfiguration(Settings):
    j2: bool = False
    duration_s: Literal[12000, 48000, 172800, 604800] = 12000
    scenario: Literal["reconfig"]
    terminal: bool = False

    def plant(self):
        return ReconfigPlant(
            duration_s=self.duration_s,
            step_s=1,
            hold=Hold(
                enabled=True,
                layout="fixed",
                pulsed=True,
                event_integration=True,
                wheels=True,
            ),
        )


class MeanStudy(Settings):
    scenario: Literal["mean"]
    controller: Literal["official", "v4"]

    def plant(self):
        angle = radians(-0.1)
        radius = 6878136.3
        return Formation(
            duration_s=12000,
            deputy=Satellite(altitude_km=501, phase_deg=-0.1, mass_kg=80),
            hold=Hold(
                enabled=True,
                target_rtn_m=[radius * (cos(angle) - 1), radius * sin(angle), 0],
            ),
        )


class Tutorial(Settings):
    matched: bool = False
    scenario: Literal["basic", "pointing"]
    controller: Literal["official", "v4", "braking"]
    duration_s: Literal[600, 1500] = 600
    step_s: Literal[0.1] = 0.1


def braking_slew(rot, total, inertia, limit):
    """Reserve 35% of braking acceleration and 10% of torque for tracking.
    Spin parallel to total angular momentum needs no gyroscopic torque.
    """
    angle = np.linalg.norm(rot)
    speed = np.sqrt(2 * 0.65 * limit * angle / inertia.max())
    slew = limited(-0.04 * rot, speed)
    h = np.linalg.norm(total)
    if h > 1e-9:
        axis = total / h
        spin = (slew @ axis) * axis
        slew = spin + limited(slew - spin, 0.9 * limit / h)
    return slew


def attitude_command(inertia, gain, rate, omega):
    return inertia * gain * 2 * (rate - omega) + np.cross(omega, inertia * omega)


class FormationEnv:
    """Local reset/observe/apply_action/step boundary for a future BSK-RL adapter."""

    def __init__(self, config: Formation, study=None):
        self.study = study
        self.j2 = False
        self.config = config
        self.sim = None

    def _create_fleet(self, members, wheels=False):
        from Basilisk.simulation import spacecraft, extForceTorque
        from Basilisk.utilities import SimulationBaseClass, simIncludeGravBody

        self.close()
        self.sim = sim = SimulationBaseClass.SimBaseClass()
        sim.SetProgressBar(False)
        self.dt_ns = self.config.step_s * 10**9
        process = sim.CreateNewProcess("formation")
        process.addTask(sim.CreateNewTask("dynamics", self.dt_ns))
        for role, spec in members.items():
            sc = self.bodies[role] = spacecraft.Spacecraft()
            sc.ModelTag = role
            gravity = self.gravity[role] = simIncludeGravBody.gravBodyFactory()
            earth = gravity.createEarth()
            earth.isCentralBody = True
            if self.study or self.j2:
                from pathlib import Path

                earth.useSphericalHarmonicsGravityModel(
                    str(Path(__file__).resolve().parents[1] / "orbit" / "earth-j2.txt"),
                    2,
                )
                if self.j2:
                    # Match the point-mass run exactly in GM and equatorial radius.
                    model = earth.gravityModel
                    model.muBody = earth.mu
                    model.radEquator = earth.radEquator
                    self.j2_coeff = -sqrt(5) * model.cBar[2][0]
            gravity.addBodiesTo(sc)
            self.radius, self.mu = earth.radEquator, earth.mu
            r, v = self.initial_state(role, spec)
            sc.hub.mHub = spec.mass_kg
            sc.hub.IHubPntBc_B = (np.diag([0.1, 0.08, 0.06]) * spec.mass_kg).tolist()
            sc.hub.r_CN_NInit = r.reshape(3, 1).tolist()
            sc.hub.v_CN_NInit = v.reshape(3, 1).tolist()
            sc.hub.omega_BN_BInit = [[0.0], [0.0], [radians(spec.spin_deg_s)]]
            force = self.forces[role] = extForceTorque.ExtForceTorque()
            force.ModelTag = role + "_force"
            sc.addDynamicEffector(force)
            if role == "deputy" and wheels:
                from .wheels import WheelSet

                self.wheels = WheelSet(sc, self.config.hold, self.config.step_s)
                sim.AddModelToTask("dynamics", self.wheels.native, None, 110)
            sim.AddModelToTask("dynamics", sc)
        self.readers = {
            role: sc.scStateOutMsg.addSubscriber() for role, sc in self.bodies.items()
        }
        self.index = 0
        self.pending = {}
        self.applied = {}

    def reset(self):
        self._create_fleet(
            {role: getattr(self.config, role) for role in ROLES},
            self.config.hold.wheels,
        )
        sim = self.sim
        from .valves import Jet

        from .valves import Scatter

        self.scatter = Scatter(self.config.hold) if self.config.hold.scatter else None
        self.pair = [Jet(), Jet()]
        self.command = None
        self.used = 0.0
        self.route = None
        self.gap = None
        from .navigation import Navigation

        self.navigator = (
            Navigation(self.config, self.mu) if self.config.hold.navigation else None
        )
        self.fix = None
        self.guard = None
        self.settled_since = None
        self.stage = "hold"
        self.since = 0
        self.cause = ""
        self.was_protected = False
        if self.study:
            from .mean import Feedback

            self.feedback = Feedback(self.study.controller == "official")
        self.target = self.config.hold.target_rtn_m
        sim.InitializeSimulation()
        self.power = {}
        return self._power_step(self._advance(), 0.0)

    def initial_state(self, role, spec):
        return spec.initial(self.radius, self.mu)

    def _power_step(self, frame, dt):
        for role in ROLES:
            supply = getattr(self.config, role).supply
            if supply:
                state = frame[role]
                self.power[role] = supply.advance(
                    self.power.get(role), state, self.radius, dt
                )
                self._attach_power(role, state)
        if self.navigator:
            self.fix = self.navigator.sample(
                frame, body_matrix(frame["deputy"]["sigma_bn"])[:, 0]
            )
            frame["relative"]["navigation"] = self.fix
        return frame

    def _attach_power(self, role, state):
        if role in self.power:
            power = state["power"] = self.power[role].copy()
            if "wheels" in state:
                rw = state["wheels"]
                rw.update(soc=power["soc"], battery_left_wh=power["remaining_wh"])
                rw.pop("unserved_wh", None)

    @property
    def done(self):
        return (
            self.sim is None
            or self.index * self.config.step_s >= self.config.duration_s
        )

    def apply_action(self, role, force_n):
        """One-step inertial force in N. Omitted spacecraft coast."""
        if self.done:
            raise RuntimeError("请先重置或开始新回合")
        if self.config.hold.enabled:
            raise ValueError("编队保持期间不接受外部施力")
        if role not in ROLES:
            raise ValueError("未知航天器")
        value = np.asarray(force_n, dtype=float)
        if (
            value.shape != (3,)
            or not np.isfinite(value).all()
            or np.linalg.norm(value) > 1
        ):
            raise ValueError("输入须为模长不超过 1 N 的三维力")
        self.pending[role] = value.tolist()

    def _advance(self):
        self.sim.ConfigureStopTime(self.index * self.dt_ns)
        self.sim.ExecuteSimulation()
        return self.observe()

    def _read_fleet(self):
        if self.sim is None:
            raise RuntimeError("请先 reset")
        stamp = int(self.sim.TotalSim.CurrentNanos)
        states = {}
        for role, msg in self.readers.items():
            if (
                not msg.isWritten()
                or msg.timeWritten() != stamp
                or stamp != self.index * self.dt_ns
            ):
                raise RuntimeError("编队原生遥测时钟不一致")
            raw = msg()
            states[role] = dict(
                time_ns=int(msg.timeWritten()),
                r_n_m=list(raw.r_BN_N),
                v_n_m_s=list(raw.v_BN_N),
                sigma_bn=list(raw.sigma_BN),
                omega_bn_b_rad_s=list(raw.omega_BN_B),
                force_n=list(self.applied.get(role, (0.0, 0.0, 0.0))),
            )
        return stamp, states

    def observe(self):
        stamp, states = self._read_fleet()
        rel = relative(**states)
        if self.target is None:
            self.target = rel["r_rtn_m"].copy()
        error = np.subtract(rel["r_rtn_m"], self.target)
        rel.update(
            target_rtn_m=list(self.target),
            error_rtn_m=error.tolist(),
            error_m=float(np.linalg.norm(error)),
            thrust_n=float(np.linalg.norm(states["deputy"]["force_n"])),
            fuel_used_kg=self.used,
            fuel_left_kg=self.config.hold.propellant_kg - self.used,
        )
        hold = self.config.hold
        if hold.enabled:
            from math import log

            m0 = self.config.deputy.mass_kg
            if hold.safety:
                rel["safety"] = dict(
                    range_alert=rel["range_m"] < hold.min_range_m,
                    error_alert=rel["error_m"] > hold.max_error_m,
                    forecast=self.guard,
                )
            rel["delta_v_m_s"] = hold.isp_s * 9.80665 * log(m0 / (m0 - self.used))
            if self.command and "recovery" in self.command:
                rel["recovery"] = self.command["recovery"]
            matrix = body_matrix(states["deputy"]["sigma_bn"])
            fixed = self.config.hold.layout == "fixed"
            cmd = self.command
            target = cmd["direction_n"] if cmd else None
            angle = (
                None
                if target is None
                else float(np.degrees(np.arccos(np.clip(matrix[:, 0] @ target, -1, 1))))
            )
            if fixed:
                rel["valves"] = cmd["valves"] if cmd else []
            if cmd and "events" in cmd:
                rel["events"] = cmd["events"]
                rel["peak_ripple_rad_s"] = cmd["peak"]
            if cmd and "energy" in cmd:
                e = rel["energy"] = cmd["energy"].copy()
                e["formation_deg"] = (
                    float(
                        np.degrees(
                            np.arccos(np.clip(matrix[:, 0] @ e["formation_n"], -1, 1))
                        )
                    )
                    if e["formation_n"] is not None
                    else None
                )
            if fixed and cmd:
                states["deputy"]["force_n"] = (matrix[:, 0] * rel["thrust_n"]).tolist()
                if self.scatter:
                    if "prediction" in cmd:
                        rel["prediction"] = cmd["prediction"]
                    rel["planned_yaw_nm"] = cmd["planned_yaw"]
                    rel["force_b_n"] = cmd["force_b_n"]
                    states["deputy"]["force_n"] = (matrix @ cmd["force_b_n"]).tolist()
            rel.update(
                pointing_deg=angle,
                direction_n=target,
                jets_n=cmd["jets"] if cmd else ([0.0, 0.0] if fixed else []),
                actuator_nm=cmd["torque"] if cmd else [0.0] * 3,
                jet_torque_nm=cmd["moment"] if cmd else [0.0] * 3,
            )
        if self.wheels:
            rw = states["deputy"]["wheels"] = self.wheels.read(
                states["deputy"]["omega_bn_b_rad_s"], self.config.step_s
            )
            rw.update(self.wheels.resources)
            rel["actuator_nm"] = [
                -u - f for u, f in zip(rw["motor_nm"], rw["mean_friction_nm"])
            ]
            if self.command and "events" in self.command:
                rw["event_speed_rad_s"] = self.command["wheel_samples"]
        states["deputy"]["mass_kg"] = self.config.deputy.mass_kg - self.used
        for role in ROLES:
            self._attach_power(role, states[role])
        if self.fix:
            rel["navigation"] = self.fix
        if self.study:
            rel["mean_error_m_pq_deg"] = self.feedback.error(states, stamp)
            rel["request_n"] = self.feedback.request
        return dict(seq=self.index, time_ns=stamp, **states, relative=rel)

    def _hold(self):
        # Circular unforced chief. Cancel differential gravity and rotating-frame
        # terms, then critically damp the residual at 0.015 rad/s.
        f = self.observe()
        if self.fix:
            for role, estimate in zip(ROLES, self.fix["estimate"]):
                f[role].update(r_n_m=estimate[:3], v_n_m_s=estimate[3:])
            estimated = relative(f["chief"], f["deputy"])
            error = np.subtract(estimated["r_rtn_m"], self.target)
            f["relative"].update(
                estimated,
                error_rtn_m=error.tolist(),
                error_m=float(np.linalg.norm(error)),
            )
        r, _, h, q = axes(f["chief"])
        d = np.asarray(f["deputy"]["r_n_m"])
        rel = f["relative"]
        x = np.asarray(rel["r_rtn_m"])
        v = np.asarray(rel["v_rtn_m_s"])
        w = np.array([0.0, 0.0, np.linalg.norm(h) / (r @ r)])
        dg = self.mu * (r / np.linalg.norm(r) ** 3 - d / np.linalg.norm(d) ** 3)
        a = 2 * np.cross(w, v) + np.cross(w, np.cross(w, x)) - q @ dg
        a -= 0.015**2 * np.asarray(rel["error_rtn_m"]) + 0.03 * v
        dt = self.config.step_s
        cfg = self.config.hold
        ve = cfg.isp_s * 9.80665
        mass = f["deputy"]["mass_kg"]
        recovery = None
        if cfg.recovery:
            from math import log
            from .recovery import plan, transition

            t = self.index * dt
            reserve = 0.05 * cfg.propellant_kg
            dv = ve * log(mass / (mass - max(0.0, rel["fuel_left_kg"] - reserve)))
            protected = self.power["deputy"]["protected"]
            if protected:
                self.route = None
            elif self.was_protected or (
                cfg.rolling
                and self.route
                and t - self.route["start"] >= 120
                and self.route["start"] + self.route["end"] - t >= 180
                and dv > 1e-8
            ):
                forecast_data = {}
                bounds = None
                seconds = self.config.duration_s - t
                if cfg.rolling:
                    from .recovery import forecast

                    old = self.route
                    if old:
                        seconds = min(seconds, old["start"] + old["end"] - t)
                    bounds, forecast_data = forecast(
                        f["deputy"],
                        self.config.deputy.supply,
                        cfg,
                        self.pair,
                        self.radius,
                        w[2],
                        dt,
                        min(seconds, 3600),
                        q @ body_matrix(f["deputy"]["sigma_bn"])[:, 0],
                        t,
                    )
                    forecast_data.update(
                        origin_s=old["forecast"]["origin_s"] if old else t,
                        revision=old["forecast"]["revision"] + 1 if old else 0,
                    )

                mode, cost, end, profile = plan(
                    w[2],
                    x,
                    v,
                    np.asarray(self.target),
                    seconds,
                    dt,
                    cfg.max_thrust_n / mass,
                    dv,
                    bounds,
                    (cfg.max_error_m, cfg.min_range_m) if cfg.hard else None,
                )
                self.route = dict(
                    mode=mode,
                    cost=cost,
                    end=end,
                    start=t,
                    forecast=forecast_data,
                    profile=profile,
                    ref=np.r_[x, v],
                )
            if self.was_protected and not protected:
                self.gap = None
            self.was_protected = protected
            recovery = dict(
                mode="protected" if protected else "hold",
                available_m_s=dv,
                reserve_kg=reserve,
            )
            if self.route:
                route = self.route
                elapsed = t - route["start"]
                end = route["end"]
                recovery.update(
                    mode=route["mode"],
                    start_s=route["start"],
                    duration_s=end,
                    planned_m_s=route["cost"],
                    **route["forecast"],
                )
                if route["mode"] == "infeasible":
                    # No admissible reference: retain the bounded feedback capture law.
                    recovery["constraint_failure"] = True
                elif elapsed < end:
                    ref = route["ref"]
                    profile = route["profile"]
                    # Integrate the reference over each actual control interval.
                    first = elapsed * len(profile) / end
                    last = (elapsed + dt) * len(profile) / end
                    feed = sum(
                        profile[j] * (min(j + 1, last) - max(j, first))
                        for j in range(int(first), min(len(profile), int(last) + 1))
                    ) / (last - first)
                    a = feed - 0.0001 * (x - ref[:3]) - 0.02 * (v - ref[3:])
                    route["ref"] = transition(w[2], dt) @ ref + transition(
                        w[2], dt / 2
                    )[:, 3:] @ (feed * dt)
                else:
                    recovery["mode"] = "capture" if rel["error_m"] >= 1 else "hold"
            if cfg.preposition:
                from .recovery import predict_gap, coast_target

                if not protected and recovery["mode"] == "hold" and t % 60 == 0:
                    gap = predict_gap(
                        f["deputy"],
                        self.config.deputy.supply,
                        self.radius,
                        w[2],
                        dt,
                        t,
                        1500 if cfg.extended else 420,
                    )
                    if gap and cfg.extended and gap["entry_s"] - t > 420:
                        from .recovery import constrained_goal

                        _, preview = constrained_goal(
                            w[2],
                            x,
                            v,
                            self.target,
                            gap["trip_s"] - t,
                            gap["release_s"] - gap["trip_s"],
                            cfg.max_error_m,
                            cfg.min_range_m,
                            True,
                            True,
                        )
                        recovery["lookahead"] = preview
                        if not self.gap and (
                            not preview["conflict"] or gap["entry_s"] - t > 540
                        ):
                            gap = None
                    if gap:
                        if self.gap and self.gap["exit_s"] > t:
                            gap["entry_s"] = self.gap["entry_s"]
                        self.gap = gap
                        self.route = None
                    else:
                        self.gap = None
                if self.gap and not protected and t >= self.gap["exit_s"]:
                    self.gap = None
                if self.gap and (protected or recovery["mode"] == "hold"):
                    recovery["gap"] = self.gap
                    if not protected and t < self.gap["exit_s"]:
                        span = self.gap["release_s"] - self.gap["trip_s"]
                        goal = coast_target(w[2], self.target, span)
                        remain = max(1, self.gap["trip_s"] - t)
                        if cfg.safety:
                            from .recovery import screen

                            if (
                                self.guard is None
                                or self.guard["exit_s"] != self.gap["exit_s"]
                                or t % 60 == 0
                            ):
                                prior = (
                                    self.guard["candidate"]
                                    if self.guard
                                    and self.guard["entry_s"] == self.gap["entry_s"]
                                    else None
                                )
                                if cfg.hard:
                                    from .recovery import constrained_goal

                                    previous_offset = (
                                        self.guard["offset"]
                                        if prior is not None
                                        else None
                                    )
                                    alt, self.guard = constrained_goal(
                                        w[2],
                                        x,
                                        v,
                                        self.target,
                                        remain,
                                        span,
                                        cfg.max_error_m,
                                        cfg.min_range_m,
                                        cfg.degrade,
                                        cfg.extended,
                                    )
                                    if (
                                        self.guard["conflict"]
                                        and prior is not None
                                        and not cfg.degrade
                                    ):
                                        alt = goal + previous_offset
                                else:
                                    alt, self.guard = screen(
                                        w[2],
                                        x,
                                        v,
                                        self.target,
                                        goal,
                                        remain,
                                        span,
                                        cfg.max_error_m,
                                        cfg.min_range_m,
                                        prior,
                                    )
                                self.guard.update(
                                    entry_s=self.gap["entry_s"],
                                    exit_s=self.gap["exit_s"],
                                    offset=(alt - goal).tolist(),
                                    epoch_s=t,
                                )
                            goal = goal + self.guard["offset"]
                        # Cubic rendezvous at the coast boundary, with current gravity compensation.
                        a += 0.015**2 * np.asarray(rel["error_rtn_m"]) + 0.03 * v
                        if remain > 180:
                            a += (
                                6 * (goal[:3] - x) / remain**2
                                - (4 * v + 2 * goal[3:]) / remain
                            )
                        else:
                            a += (goal[3:] - v) / max(24, remain)
                        recovery["mode"] = "prepare"
            if dv <= 1e-9:
                recovery["mode"] = "reserve"
        if cfg.degrade:
            stage = self.stage
            distance = float(np.linalg.norm(x))
            radial = x / max(distance, 1e-9)
            closing = max(0.0, -float(v @ radial))
            margin = distance - cfg.min_range_m
            if (
                recovery["mode"] in ("hold", "infeasible", "capture")
                and rel["error_m"] > 20
            ):
                # Slow large corrections to avoid thrust reversals during wheel-limited slews.
                gain = max(0.0035, 0.015 * (20 / rel["error_m"]) ** 0.65)
                a += (0.015**2 - gain**2) * np.asarray(rel["error_rtn_m"]) + (
                    0.03 - 2 * gain
                ) * v
            braking = closing * closing * mass / cfg.max_thrust_n + 120 * closing
            conflict = (
                recovery["mode"] == "prepare" and self.guard and self.guard["conflict"]
            )
            if protected or dv <= 1e-9:
                if stage != "hold" or margin < braking + 20 or dv <= 1e-9:
                    stage = "drift"
                    if self.stage == "hold":
                        self.cause = "power" if protected else "reserve"
            elif margin < braking + 20 and (closing > 0.01 or margin < 20):
                stage = "release"
                self.cause = "distance"
                a += radial * max(
                    0.0,
                    min(cfg.max_thrust_n / mass, 0.00004 * (braking + 30 - margin))
                    - float(a @ radial),
                )
            elif conflict or (stage == "release" and recovery["mode"] == "prepare"):
                stage = "release"
                self.cause = "forecast"
            elif stage != "hold":
                stage = "reform"
                if self.stage != "reform" or rel["error_m"] >= 1:
                    self.settled_since = None
                elif self.settled_since is None:
                    self.settled_since = t
                if (
                    self.settled_since is not None
                    and rel["error_m"] < 1
                    and t - self.settled_since >= 60
                ):
                    stage = "hold"
                    self.cause = ""
            if stage != self.stage:
                self.since = t
                self.stage = stage
            recovery["degradation"] = dict(
                stage=stage, since_s=self.since, reason=self.cause
            )
        official = self.study and self.feedback.official
        if official:
            requested = self.feedback.force(f)
            a = q @ requested / mass
        acc = float(np.linalg.norm(a))
        # Midpoint mass and direction for one inertial zero-order hold.
        thrust = min(
            acc * mass if official else acc * mass / (1 + acc * dt / (2 * ve)),
            cfg.max_thrust_n,
            rel["fuel_left_kg"] * ve / dt,
        )

        theta = 0 if official else w[2] * dt / 2
        a[:2] = [
            cos(theta) * a[0] - sin(theta) * a[1],
            sin(theta) * a[0] + cos(theta) * a[1],
        ]
        if self.study:
            raw = requested if official else q.T @ a * mass / (1 + acc * dt / (2 * ve))
            if not np.isfinite(raw).all():
                raise ValueError("反馈推力无效")
            self.feedback.request = raw.tolist()
        direction = q.T @ a / acc if acc else None
        if cfg.energy_aware:
            panel = self.config.deputy.supply
            ps = self.power["deputy"]
            charging = ps["protected"]
            # Preserve nominal demand and limit the requested pulse impulse before allocation.
            cap = (
                0.0
                if charging
                else cfg.max_thrust_n
                * (0.4 + 0.6 * min(1.0, max(0.0, (ps["soc"] - panel.trip) / 0.05)))
            )
            budget = dict(
                sun_hold=charging,
                limit_n=cap,
                demand_n=thrust,
                formation_n=direction.tolist() if acc else None,
            )
            thrust = min(thrust, cap)
            if charging:
                direction = np.array([1.0, 0.0, 0.0])
        self.command = dict(
            direction_n=direction.tolist() if direction is not None else None,
            jets=[],
            torque=[0.0] * 3,
            moment=[0.0] * 3,
        )
        if recovery:
            self.command["recovery"] = recovery
            thrust = min(thrust, max(0.0, rel["fuel_left_kg"] - reserve) * ve / dt)
        if cfg.energy_aware:
            self.command["energy"] = budget
        if self.power.get("deputy", {}).get("protected"):
            thrust = 0.0
        if cfg.layout == "fixed":
            thrust = self._allocate(f["deputy"], direction, thrust)
        else:
            self.applied["deputy"] = (q.T @ a * (thrust / acc if acc else 0)).tolist()
        burn = thrust * dt / ve
        self.used = min(cfg.propellant_kg, self.used + burn)
        self.bodies["deputy"].hub.mHub = mass - burn / 2

    def _allocate(self, state, direction, thrust):
        cfg = self.config.hold
        local = (
            body_matrix(state["sigma_bn"]).T @ direction
            if direction is not None
            else np.array([1.0, 0.0, 0.0])
        )
        if cfg.compensate and thrust > 0:
            local = (
                local - np.mean([j.axis for j in self.pair], axis=0) + [1.0, 0.0, 0.0]
            )
            local /= np.linalg.norm(local)
        axis = np.cross([1.0, 0.0, 0.0], local)
        length = np.linalg.norm(axis)
        angle = np.arctan2(length, local[0])
        axis = axis / length if length > 1e-12 else np.array([0.0, 0.0, 1.0])
        # Rate-limited slew with a bounded body torque actuator.
        gain = min(0.14, 0.42 / self.config.step_s)
        rate = limited(axis * angle * gain, 0.075)
        if cfg.energy_aware and not self.command["energy"]["sun_hold"]:
            # Roll about the thrust axis to put the Sun in the array sweep plane.
            panel = self.config.deputy.supply
            _, y, z = body_matrix(state["sigma_bn"])[0]
            side = 1 if panel.mount_deg >= 0 else -1
            roll = (
                atan2(side * z, side * y)
                if panel.hinge == "Z"
                else atan2(side * y, -side * z)
            )
            rate[0] = np.clip(roll * 0.04, -0.02, 0.02) * min(1.0, hypot(y, z) * 4)
            rate = limited(rate, 0.075)
        omega = np.asarray(state["omega_bn_b_rad_s"])
        inertia = self.config.deputy.mass_kg * np.array([0.1, 0.08, 0.06])
        requested = attitude_command(inertia, gain, rate, omega)
        # Two parallel +X jets at +/-Y. Differential thrust supplies yaw.
        total = float(thrust * max(0.0, local[0]))
        if cfg.compensate:
            total = min(total, cfg.max_thrust_n * min(j.estimate for j in self.pair))
        margin = min(total, cfg.max_thrust_n - total)
        diff = float(np.clip(requested[2] / cfg.arm_m, -margin, margin))
        if cfg.proactive:
            h = self.wheels.speeds() * cfg.wheel_js
            # Use the jets for secular yaw momentum, leave fast slews to the wheels.
            diff = float(np.clip(-h[2] / (60 * cfg.arm_m), -margin, margin))
        jets = [(total - diff) / 2, (total + diff) / 2]
        from .valves import fire

        dt = self.config.step_s
        if cfg.proactive:
            from .valves import synchronize

            plan = synchronize(self.pair, dt, jets, cfg)
            loss = cfg.open_s - cfg.close_s + (cfg.rise_s - cfg.fall_s) / 2
            expected = [
                max(0, width - loss) * cfg.max_thrust_n * j.estimate / (2 * dt)
                if width
                else 0.0
                for j, (width, _) in zip(self.pair, plan)
            ]
            diff = expected[1] - expected[0]
        torque = limited(
            requested - np.array([0.0, 0.0, cfg.arm_m * diff]), cfg.torque_nm
        )
        budget = 1.0
        if cfg.compensate:
            torque[0] -= cfg.arm_m * (
                jets[0] * self.pair[0].axis[2] - jets[1] * self.pair[1].axis[2]
            )
            torque = limited(torque, cfg.torque_nm)
            ps = self.power["deputy"]
            budget = 0.30 if ps["shadow"] or ps["soc"] < 0.4 else 0.40
        risk = False
        if cfg.proactive:
            # Extrapolate angular momentum, excluding transient body slew momentum.
            momentum = h + inertia * omega
            prev = getattr(self.wheels, "previous_h", momentum)
            trend = (
                0.98 * getattr(self.wheels, "trend", np.zeros(3))
                + 0.02 * (momentum - prev) / dt
            )
            self.wheels.previous_h = momentum
            self.wheels.trend = trend
            capacity = cfg.wheel_js * cfg.wheel_speed
            eta = [
                max(0.0, (capacity - np.sign(v) * u) / abs(v))
                if abs(v) > 1e-9
                else None
                for u, v in zip(momentum, trend)
            ]
            horizon = 600
            risk = any(t is not None and t < horizon for t in eta)
            surplus = (
                not ps["shadow"] and ps["soc"] >= 0.4 and ps["solar_w"] > ps["load_w"]
            )
            if surplus:
                budget = 0.85 if risk else 0.5
            elif risk:
                budget = 0.45
            self.command["prediction"] = dict(
                eta_s=eta, early=bool(risk), surplus=bool(surplus), budget=budget
            )
        self.command["planned_yaw"] = cfg.arm_m * diff
        if self.wheels:
            magnetic = self.wheels.unload(
                state["r_n_m"],
                body_matrix(state["sigma_bn"]),
                self.radius,
                budget,
                risk,
            )
            self.wheels.drive(torque - magnetic, dt, self.index * self.dt_ns, omega)
            torque = magnetic
        records = fire(
            self.pair,
            self.index * dt,
            dt,
            jets,
            cfg,
            max(
                0.0,
                cfg.propellant_kg
                - self.used
                - (cfg.propellant_kg * 0.05 if cfg.recovery else 0.0),
            )
            * cfg.isp_s
            * 9.80665,
            scatter=self.scatter,
        )
        self.command["valves"] = records
        jets = [rec["impulse_ns"] / dt for rec in records]
        total = sum(jets)
        moment = np.array([0.0, 0.0, cfg.arm_m * (jets[1] - jets[0])])
        eff = self.forces["deputy"]
        force = np.array([total, 0.0, 0.0])
        if self.scatter:
            from .valves import wrench

            force, moment = wrench(records, jets, cfg.arm_m)
            self.command["force_b_n"] = force.tolist()
        eff.extForce_B = force.reshape(3, 1).tolist()
        eff.extTorquePntB_B = (moment + torque).reshape(3, 1).tolist()
        self.command.update(jets=jets, torque=torque.tolist(), moment=moment.tolist())
        self.applied["deputy"] = [total, 0.0, 0.0]
        return total

    def _propagate_events(self):
        # Only the deputy needs intermediate states in this uncoupled gravity model.
        # The regular scheduler advances both to the final boundary exactly once.
        from .valves import segments

        cfg = self.config.hold
        sc = self.bodies["deputy"]
        eff = self.forces["deputy"]
        msg = self.readers["deputy"]
        cmd = self.command
        ve = cfg.isp_s * 9.80665
        mass = (
            self.config.deputy.mass_kg
            - self.used
            + sum(r["impulse_ns"] for r in cmd["valves"]) / ve
        )
        start = self.index * self.dt_ns
        events = []
        if self.wheels:
            cmd["wheel_samples"] = []

        def sample(ns):
            if msg.timeWritten() != ns:
                raise RuntimeError("推力事件时钟不一致")
            raw = msg()
            if self.wheels:
                cmd["wheel_samples"].append(self.wheels.speeds().tolist())
            events.append([ns, *raw.sigma_BN, *raw.omega_BN_B])

        sample(start)
        for ns, dt, jets, knot in segments(cmd["valves"]):
            thrust = sum(jets)
            dm = thrust * dt / ve
            sc.hub.mHub = mass - dm / 2
            mass -= dm
            eff.extForce_B = [[thrust], [0.0], [0.0]]
            x, y, z = cmd["torque"]
            eff.extTorquePntB_B = [[x], [y], [z + cfg.arm_m * (jets[1] - jets[0])]]
            if self.scatter:
                from .valves import wrench

                vector, moment = wrench(cmd["valves"], jets, cfg.arm_m)
                eff.extForce_B = vector.reshape(3, 1).tolist()
                eff.extTorquePntB_B = (moment + cmd["torque"]).reshape(3, 1).tolist()
            if ns == start + self.dt_ns:
                self.index += 1
                self._advance()
            else:
                sc.UpdateState(ns)
            if knot:
                sample(ns)
        # Body Z rate deviation from the chord between consecutive control frames.
        first, last = events[0][-1], events[-1][-1]
        cmd["events"] = events
        cmd["peak"] = max(
            abs(e[-1] - first - (last - first) * (e[0] - start) / self.dt_ns)
            for e in events
        )
        return self.observe()

    def step(self):
        if self.done:
            raise RuntimeError("请先重置或开始新回合")
        self.applied, self.pending = self.pending, {}
        for role, ps in self.power.items():
            if ps["protected"]:
                self.applied.pop(role, None)
        if self.config.hold.enabled:
            self._hold()
        for role, force in self.forces.items():
            if (
                role == "deputy"
                and self.config.hold.enabled
                and self.config.hold.layout == "fixed"
            ):
                continue
            force.extForce_N = [[x] for x in self.applied.get(role, (0.0, 0.0, 0.0))]
        if self.config.hold.event_integration:
            result = self._propagate_events()
        else:
            self.index += 1
            result = self._advance()
        if self.wheels:
            rw = result["deputy"]["wheels"]
            self.wheels.advance_resources(rw, self.config.step_s)
            rw.update(self.wheels.resources)
            self.wheels.energy = np.array(result["deputy"]["wheels"]["energy_wh"])
            self.wheels.committed = True
        self.bodies["deputy"].hub.mHub = result["deputy"]["mass_kg"]
        return self._power_step(result, self.config.step_s)

    def close(self):
        self.wheels = None
        self.readers = {}
        self.sim = None
        self.bodies, self.forces, self.gravity = {}, {}, {}
