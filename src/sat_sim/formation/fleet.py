"""N independent spacecraft in one Basilisk process and dynamics task."""

from typing import Literal
from math import cos, sin, pi, radians, degrees, sqrt, atan2, hypot

import numpy as np
from pydantic import Field, model_validator

from .reshape import Plan, Switch
from .dynamics import FormationEnv, Satellite, Settings

FOCUS_START_S = 51 * 86400
FOCUS_END_S = 63 * 86400
QUARTER_S = 90 * 86400


class Member(Satellite):
    supply: None = None
    name: str = Field(min_length=1, max_length=24)

    # Initial mass includes propellant.
    propellant_kg: float = Field(2, ge=0)
    thrust_limit_n: float = Field(0.2, ge=0, le=100)
    isp_s: float = Field(220, ge=10, le=10000)
    eccentricity: float = Field(0, ge=0, le=0.5)
    periapsis_deg: float = Field(0, ge=-360, le=360)

    @model_validator(mode="after")
    def above_earth(self):
        if self.mass_kg - self.propellant_kg < 1:
            raise ValueError("扣除推进剂后干质量不能低于 1 kg")
        if (6378.1366 + self.altitude_km) * (1 - self.eccentricity) <= 6378.1366:
            raise ValueError("近地点位于地球内部")
        return self

    def initial(self, radius, mu):
        if not self.eccentricity:
            return super().initial(radius, mu)
        # phase_deg is mean argument of latitude, including for circular orbits.
        a = radius + self.altitude_km * 1000
        e = self.eccentricity
        w = radians(self.periapsis_deg)
        mean = radians(self.phase_deg) - w
        E = mean
        for _ in range(10):
            E -= (E - e * sin(E) - mean) / (1 - e * cos(E))
        r, v = super().initial(radius, mu)
        u, t = r / a, v / sqrt(mu / a)
        p = cos(mean) * u - sin(mean) * t
        q = sin(mean) * u + cos(mean) * t
        b = sqrt(1 - e * e)
        return (
            a * ((cos(E) - e) * p + b * sin(E) * q),
            sqrt(mu / a) / (1 - e * cos(E)) * (-sin(E) * p + b * cos(E) * q),
        )


class Layout(Settings):
    kind: Literal["train", "parallel", "triangle", "diamond", "ring", "helix", "walker"]
    count: int = Field(ge=2, le=60000)
    altitude_km: float = Field(ge=200, le=36000)
    inclination_deg: float = Field(ge=1, le=179)
    scale_km: float = Field(gt=0, le=100)
    planes: int = Field(default=1, ge=1)
    phasing: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check(self):
        if self.count < {"triangle": 3, "diamond": 4, "ring": 3, "helix": 4}.get(
            self.kind, 2
        ):
            raise ValueError("卫星数量不足以构成所选构型")
        if self.kind == "walker" and (
            self.count % self.planes or self.phasing >= self.planes
        ):
            raise ValueError("轨道面数须整除卫星数，相位因子须小于轨道面数")
        a = 6378.1366 + self.altitude_km
        if self.kind == "train" and self.count * self.scale_km > 2 * pi * a:
            raise ValueError("跟飞间距过大，超出一圈")
        if self.kind == "parallel" and self.count * self.scale_km > 0.05 * a * sin(
            radians(self.inclination_deg)
        ):
            raise ValueError("并排跨度过大，请减小间距或增大轨道倾角")
        return self

    def generate(self):
        a = 6378.1366 + self.altitude_km
        inc = radians(self.inclination_deg)
        n, size = self.count, self.scale_km
        for j in range(n):
            theta = 2 * pi * j / n
            x = y = z = dz = offset = node = phase = 0.0
            if self.kind == "walker":
                per = n // self.planes
                plane, slot = divmod(j, per)
                node = 2 * pi * plane / self.planes
                phase = 2 * pi * (slot / per + self.phasing * plane / n)
            elif self.kind == "train":
                phase = -j * size / a
            elif self.kind == "parallel":
                # Stagger the node crossings so the two tracks never co-locate.
                z = (j - (n - 1) / 2) * size
                offset = z * 0.2
            elif self.kind == "helix":
                x, z = size * cos(theta), size * sin(theta)
                y, dz = z, x
                offset = 4 * size * (j / (n - 1) - 0.5)
            else:
                # Circular Hill solution (R,T,N)=(X/2,-Y,sqrt(3) X/2).
                if self.kind == "ring":
                    X, Y = size * cos(theta), size * sin(theta)
                else:
                    vertices = (
                        [
                            (size / sqrt(3), 0),
                            (-size / sqrt(12), size / 2),
                            (-size / sqrt(12), -size / 2),
                        ]
                        if self.kind == "triangle"
                        else [
                            (size / 2, 0),
                            (0, size / 3),
                            (-size / 2, 0),
                            (0, -size / 3),
                        ]
                    )
                    # Split extra seats evenly, retaining every vertex.
                    seat = j
                    for k, (x0, y0) in enumerate(vertices):
                        seats = n // len(vertices) + int(k < n % len(vertices))
                        if seat < seats:
                            x1, y1 = vertices[(k + 1) % len(vertices)]
                            X, Y = (
                                x0 + (x1 - x0) * seat / seats,
                                y0 + (y1 - y0) * seat / seats,
                            )
                            break
                        seat -= seats
                x, y, z, dz = X / 2, Y / 2, sqrt(3) * X / 2, -sqrt(3) * Y / 2
            # Relative eccentricity and inclination vectors, equal semi-major axes.
            node -= z / (a * sin(inc))
            phase += offset / a + z * cos(inc) / (a * sin(inc))
            yield dict(
                altitude_km=self.altitude_km,
                inclination_deg=degrees(inc + dz / a),
                raan_deg=degrees(node) % 360 % 360,
                phase_deg=degrees(phase) % 360 % 360,
                eccentricity=hypot(x, y) / a,
                periapsis_deg=degrees(atan2(y, -x)) if x or y else 0.0,
            )


class Learning(Settings):
    method: Literal["q", "ppo"] = "q"
    task: Literal["legacy", "precision", "economy"] = "legacy"
    model_id: str | None = Field(None, pattern="^[0-9a-f]{32}$")

    @model_validator(mode="after")
    def validate_mode(self):
        if self.model_id and self.episodes:
            raise ValueError("加载模型时训练轮数必须为零")
        if self.method == "ppo" and not self.model_id and not self.episodes:
            raise ValueError("请选择已保存模型或设置训练轮数")
        return self

    episodes: int = Field(default=4, ge=0, le=30)
    seed: int = Field(default=42, ge=0, le=2147483647)


class AgentLink(Settings):
    direct: bool = False
    autonomous: bool = False
    delay_steps: int = Field(2, ge=0, le=24)
    loss_pct: float = Field(10, ge=0, le=100)
    outage_s: int = Field(600, ge=0, le=3600, multiple_of=5)
    local: bool = True


class Fleet(Settings):
    agent_link: AgentLink | None = None
    mappo: Literal["train", "resume", "eval"] | None = None
    mappo_source: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    lifetime_model: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    cooperative: bool = False
    timing_seed: int | None = Field(None, ge=0, le=2147483647)
    learning: Learning | None = None
    natural_case: Literal["A", "B", "C", "D", "E", "F", "G", "H"] | None = None
    geometry_hold: bool = False
    geometry_fuel: bool = False
    weekly_budget: bool = False
    adaptive_burns: bool = False
    safety_first: bool = False
    # Preserve the serialized configuration signature of existing RL archives.
    auto_recapture: bool = Field(default=False, exclude_if=lambda value: not value)
    geometry_pct: float = Field(default=5, ge=1, le=20)
    switch: Switch | None = None
    maintain: bool = False
    layout: Layout | None = None
    scenario: Literal["fleet"]
    satellites: list[Member] = Field(min_length=2)
    duration_s: int = Field(ge=1, le=7776000)
    step_s: int = Field(ge=1, le=10)
    j2: bool = False

    @model_validator(mode="after")
    def validate_run(self):
        if self.layout and self.layout.count != len(self.satellites):
            raise ValueError("构型卫星数不一致")
        if (
            self.agent_link
            and self.agent_link.direct
            and not self.agent_link.autonomous
        ):
            raise ValueError("意图共享需要自主点火")
        if (
            self.agent_link
            and self.agent_link.autonomous
            and not self.agent_link.direct
            and self.mappo != "eval"
        ):
            raise ValueError("自主点火需要冻结评估模型")
        if self.agent_link and not self.mappo:
            raise ValueError("星间观测链路仅用于 MAPPO")
        if (self.mappo in ("resume", "eval")) != (self.mappo_source is not None):
            raise ValueError("MAPPO 续训与评估需要训练归档编号")
        if self.mappo and not (
            self.cooperative
            and not self.lifetime_model
            and not self.learning
            and self.j2
            and self.duration_s in (86400, 604800)
            and self.geometry_pct == 5
        ):
            raise ValueError("MAPPO 适用于 D、E 组 24 小时或七天 J₂，容差 5%")
        if self.lifetime_model is not None and not (
            self.cooperative
            and self.duration_s == 604800
            and self.geometry_pct == 5
            and self.j2
        ):
            raise ValueError("冻结评估需要七天 J₂、5% 容差和多星协同控制")
        if self.cooperative and self.timing_seed is None:
            raise ValueError("多星协同学习需要提供探索种子")
        if self.timing_seed is not None and (
            not self.safety_first or self.duration_s > 604800
        ):
            raise ValueError("自主点火时机需要安全优先策略，最长七天")
        if self.auto_recapture and (
            not self.safety_first or self.timing_seed is not None or self.learning
        ):
            raise ValueError("自主恢复需要 D、E 安全优先策略，不能叠加学习策略")
        if self.safety_first and not self.adaptive_burns:
            raise ValueError("安全优先需要构型自适应调度")
        if self.adaptive_burns and not self.weekly_budget:
            raise ValueError("构型自适应调度需要滚动七天预算")
        if self.weekly_budget and not self.geometry_fuel:
            raise ValueError("滚动七天预算需要多轨节油规划")
        if self.geometry_fuel and not self.geometry_hold:
            raise ValueError("多轨节油规划需要开启几何保持")
        if self.geometry_hold and (
            self.natural_case not in ("D", "E")
            or self.step_s != 5
            or not self.layout
            or self.layout.scale_km != 1
        ):
            raise ValueError("几何保持需要 D、E 四星预设和 5 秒步长")
        if self.natural_case:
            case = self.natural_case
            if (
                len(self.satellites) != 4
                or not self.layout
                or self.layout.kind
                != {"D": "triangle", "E": "ring", "G": "triangle", "H": "ring"}.get(
                    case, "train"
                )
                or self.j2 != (case != "A")
                or self.maintain != (case == "F" or self.geometry_hold)
                or bool(self.switch) != (case == "F")
                or (
                    self.switch
                    and (
                        not self.switch.roe_hold
                        or self.switch.kind != "train"
                        or self.switch.following
                    )
                )
            ):
                raise ValueError("自然动力学对照配置不一致")
        if self.switch:
            req = self.switch
            if req.roe_hold and (
                not self.j2 or (req.following or [req.kind])[-1] != "train"
            ):
                raise ValueError("相对轨道根数保持需要 J₂ 和末段跟飞构型")
            if (
                not self.maintain
                or not self.layout
                or self.layout.kind not in ("train", "triangle", "diamond", "ring")
                or (self.layout.kind == req.kind and self.natural_case != "F")
            ):
                raise ValueError("动态重构需要两种不同的受支持构型")
            if (
                req.earliest_s % self.step_s
                or req.earliest_s + req.dwell_s + 3 * self.step_s > self.duration_s
            ):
                raise ValueError("起始时间须对齐步长，并预留机动和捕获时间")
            if (
                len(self.satellites) ** 2 * (1 + self.duration_s // self.step_s)
                > 5000000
            ):
                raise ValueError("全星对安全检查规模过大，请减少卫星数量或采样帧数")
            if req.jobs != "off" and (
                req.job_s % self.step_s
                or req.window_s % self.step_s
                or self.duration_s % req.job_s
            ):
                raise ValueError(
                    "业务时长和窗口须对齐步长，仿真时长须为业务时长的整数倍"
                )
            if req.link and (
                req.link.outage_s % self.step_s or req.link.span_s % self.step_s
            ):
                raise ValueError("中断时刻和时长需对齐步长")
            if req.link and req.link.pair_span_s:
                lnk = req.link
                if (
                    lnk.pair_a == lnk.pair_b
                    or max(lnk.pair_a, lnk.pair_b) > len(self.satellites)
                    or lnk.pair_start_s % self.step_s
                    or lnk.pair_span_s % self.step_s
                ):
                    raise ValueError(
                        "请选择两颗不同的编队卫星，中断时刻和时长需对齐步长"
                    )
            last = req.kind
            self.destination()
            for kind in req.following:
                if last == kind:
                    raise ValueError("相邻阶段不能采用相同构型")
                self.destination(kind)
                last = kind
        names = {s.name.strip() for s in self.satellites}
        if "" in names or len(names) != len(self.satellites):
            raise ValueError("卫星名称不能为空或重复")
        steps, remainder = divmod(self.duration_s, self.step_s)
        if self.learning:
            if (
                not self.maintain
                or self.switch
                or self.natural_case
                or not self.layout
                or self.layout.kind != "train"
            ):
                raise ValueError("强化学习仅支持同轨等间隔跟飞保持")
            if len(names) ** 2 * steps * (self.learning.episodes + 1) > 500000:
                raise ValueError("强化学习规模过大，请减少训练轮数、卫星数或时长")
        long_run = self.natural_case or (
            self.switch and self.switch.link and self.switch.link.balanced
        )
        limit = 500000 if long_run else 120000
        if self.duration_s > 604800:
            if self.duration_s == FOCUS_END_S:
                if not self.safety_first or not self.j2:
                    raise ValueError("第 52～63 天复验需要 D、E 安全优先和 J₂ 摄动")
            elif self.duration_s == QUARTER_S:
                if not self.adaptive_burns or not self.j2:
                    raise ValueError("90 天验证仅支持 D、E 构型自适应与 J₂ 摄动")
            elif not self.geometry_fuel or self.duration_s != 2592000:
                raise ValueError("超过七天仅支持 D、E 多轨节油 30 天验证")
            limit = 4 * (self.duration_s // 5 + 1)
        if not long_run and self.duration_s > 86400:
            raise ValueError("超过 24 小时请启用长期能源平衡")
        if remainder or (steps + 1) * len(names) > limit:
            raise ValueError(
                f"时长须为步长的整数倍，卫星总采样数不能超过 {limit // 10000} 万"
            )
        return self

    def destination(self, kind=None):
        return Layout.model_validate(
            self.layout.model_dump()
            | dict(kind=kind or self.switch.kind, scale_km=self.switch.scale_km)
        )


def rtn_axes(r, v):
    normal = np.cross(r, v)
    normal /= np.linalg.norm(normal)
    radial = r / np.linalg.norm(r)
    return np.array([radial, np.cross(normal, radial), normal])


def rank_seats(cfg, source, dest, radius, mu):
    """Screen slot assignments using the blend's delta-v before exact Plan checks."""
    from itertools import permutations
    from .reshape import nominal

    n = len(dest)
    req = cfg.switch
    start = req.earliest_s
    span = (req.maneuver_window_s or cfg.duration_s) - start
    omega = sqrt(mu / (radius + cfg.layout.altitude_km * 1000) ** 3)
    duration = max(cfg.step_s, min(span, 4 * pi / omega))
    t = np.linspace(start, start + duration, 97)
    u = ((t - start) / duration)[:, None, None]
    a = nominal(source, t, radius, mu)
    b = nominal(dest, t, radius, mu)
    fuel = np.array([s.propellant_kg for s in cfg.satellites])[1:]
    ratio = np.array([s.mass_kg / (s.isp_s * 9.80665) for s in cfg.satellites])[1:]
    # Bound the search for large fleets to cyclic placements and their reflections.
    orders = (
        permutations(range(n))
        if n <= 5
        else (
            tuple((i + d * j) % n for j in range(n))
            for d in [1, -1]
            for i in range(min(n, 12))
        )
    )
    ranked = []
    for order in orders:
        delta = b[:, order, :] - b[:, order[0] : order[0] + 1, :] - a
        dv = np.gradient(delta, t, axis=0) + np.cross([0, 0, omega], delta)
        accel = (
            delta * 60 * u * (1 - u) * (1 - 2 * u) / duration**2
            + 2 * dv * 30 * u**2 * (1 - u) ** 2 / duration
        )
        burn = np.linalg.norm(accel[:, 1:], axis=2).sum(axis=0) * duration / 96 * ratio
        ranked.append((-float(min(fuel - burn)), float(sum(burn)), order))
    return sorted(ranked)


class FleetEnv(FormationEnv):
    def next_leg(self, earliest):
        req = self.config.switch
        kind = self.route[self.stage]
        dest = [
            Member(name=s.name, **params)
            for s, params in zip(
                self.targets, self.config.destination(kind).generate(), strict=True
            )
        ]
        cfg = self.config.model_copy(
            update=dict(
                switch=req.model_copy(update=dict(kind=kind, earliest_s=earliest)),
                satellites=[
                    s.model_copy(update=dict(propellant_kg=self.fuel[k]))
                    for k, s in self.specs.items()
                ],
            )
        )
        self.seats = tuple(range(len(dest)))
        if req.link and req.link.lifetime and self.stage == len(self.route) - 1:
            ranked = rank_seats(cfg, self.targets, dest, self.radius, self.mu)
            for _, _, order in ranked[:6]:
                choice = [
                    dest[j].model_copy(update={"name": dest[i].name})
                    for i, j in enumerate(order)
                ]
                try:
                    self.plan = Plan(cfg, self.targets, choice, self.radius, self.mu)
                except ValueError:
                    continue
                self.seats = order
                self.targets = choice
                return
        self.plan = Plan(cfg, self.targets, dest, self.radius, self.mu)
        self.targets = dest

    def reset(self):
        self.j2 = self.config.j2
        self._create_fleet(
            {
                f"sat{i + 1}" if i else "chief": spec
                for i, spec in enumerate(self.config.satellites)
            }
        )
        self.specs = dict(zip(self.readers, self.config.satellites, strict=True))
        from collections import deque

        self.fuel_history = deque()
        self.fuel = {k: s.propellant_kg for k, s in self.specs.items()}
        self.impulse = dict.fromkeys(self.specs, 0.0)
        # Rebuild nominal orbits before any manual per-spacecraft overrides.
        layout = self.config.layout
        self.targets = (
            list(self.specs.values())
            if not layout
            else [
                Member(name=s.name, **initial)
                for s, initial in zip(
                    self.config.satellites, layout.generate(), strict=True
                )
            ]
        )
        self.plan = None
        self.natural_path = None
        if self.config.natural_case:
            from .reshape import nominal

            if layout.kind == "train":
                for i, d in enumerate([0, -2000, -1000, 1000]):
                    self.targets[i] = self.targets[i].model_copy(
                        update=dict(phase_deg=degrees(d / (self.radius + 500000)) % 360)
                    )
            times = np.arange(0, self.config.duration_s + 1, self.config.step_s)
            self.natural_path = nominal(self.targets, times, self.radius, self.mu)
        if self.config.switch:
            req = self.config.switch
            self.route = [req.kind, *req.following]
            self.stage = 0
            if self.config.natural_case == "F":
                self.plan = Plan.direct_hold(self.config, self.natural_path)
            else:
                self.next_leg(req.earliest_s)
        self.logs = {}
        self.carry = {}
        self.primary = {}
        self.guided = bool(
            self.config.switch
            and (self.config.switch.pulsed or self.config.switch.following)
        )
        self.geometry = None
        if self.config.natural_case in ("D", "E", "G", "H"):
            from .geometry import Geometry

            self.geometry = Geometry(self.config)
            if self.config.mappo:
                from .mappo import MultiAgent

                self.geometry.timing = MultiAgent(
                    self.config, getattr(self, "mappo_weights", None)
                )
            if self.config.lifetime_model:
                from .lifetime import Frozen

                self.geometry.timing = Frozen(self.config)
                self.geometry.timing.model = self.lifetime_policy
            self.guided = self.config.geometry_hold
        self.dispatch = None
        self.buses = {}
        if self.config.switch and self.config.switch.wheel_power:
            from .fleet_power import Bus

            self.buses = {k: Bus(self, k) for k in self.specs}
            if self.config.switch.jobs != "off":
                from .fleet_power import Dispatch

                self.dispatch = Dispatch(self.config, self.buses)
        self.roe_state = {}
        self.feedback = {}
        self.phase_history = {}
        self.walker = bool(self.config.layout and self.config.layout.kind == "walker")
        self.sim.InitializeSimulation()
        return self._advance()

    def reference(self, seconds):
        # Exact Kepler motion of the nominal formation in its own chief RTN.
        positions = []
        for spec in self.targets:
            a = self.radius + spec.altitude_km * 1000
            phase = spec.phase_deg + degrees(seconds * sqrt(self.mu / a**3))
            r, v = spec.model_copy(update={"phase_deg": phase}).initial(
                self.radius, self.mu
            )
            if not positions:
                basis = rtn_axes(r, v)
            positions.append(r)
        return (np.array(positions) - positions[0]) @ basis.T

    def step(self, scales=None):
        if scales is not None and not self.config.learning:
            raise ValueError("传统控制不接受学习动作")
        dt = self.config.step_s
        if self.buses:
            bus = self.buses["chief"]
            state = self.readers["chief"]()
            bus.begin(state)
            omega = np.array(state.omega_BN_B)
            cmd = (
                -self.specs["chief"].mass_kg
                * np.array([0.1, 0.08, 0.06])
                * (0.18 * omega + 0.04 * np.array(state.sigma_BN))
            )
            bus.drive(
                cmd,
                np.zeros(3),
                self.index * self.dt_ns,
                (self.index + 1) * self.dt_ns,
                omega,
            )
        for slot, (key, (error, rate)) in enumerate(self.feedback.items(), 1):
            spec = self.specs[key]
            mass = spec.mass_kg - spec.propellant_kg + self.fuel[key]
            exhaust = spec.isp_s * 9.80665
            limit = min(spec.thrust_limit_n, self.fuel[key] * exhaust / dt)
            # Brake before capture even when the thrust bound is active.
            length = float(np.linalg.norm(error))
            gain = min(0.03, sqrt(1.3 * limit / (mass * max(length, 1e-12))))
            if self.config.geometry_hold:
                force = mass * self.geometry.dv[slot] / dt
            elif self.walker:
                # Long-baseline phase trim: prograde acceleration increases
                # semi-major axis, reducing mean motion for a leading satellite.
                tangent, phase, drift = self.phase_history[key]
                force = mass * (1e-7 * phase + 1e-5 * drift) * tangent
            else:
                force = -mass * 0.09 * (self.command_axes @ (gain * error + rate))
            if self.plan:
                force += mass * (self.command_axes @ self.plan.feed[self.index, slot])
            if scales is not None:
                if self.config.learning.method == "ppo":
                    force = (
                        -mass
                        * 0.09
                        * (self.command_axes @ ((gain * error + rate) * scales[key]))
                    )
                else:
                    force *= scales[key]
            requested = float(np.linalg.norm(force))
            force *= (
                min(1.0, limit / max(requested, 1e-30)) if self.config.maintain else 0.0
            )
            impulse = float(np.linalg.norm(force)) * dt
            if self.guided:
                from .fleet_jets import propagate

                force, impulse = propagate(self, key, force, mass, exhaust, slot)
            used = impulse / exhaust
            self.impulse[key] += impulse
            self.fuel[key] = max(0.0, self.fuel[key] - used)
            if not self.guided:
                self.bodies[key].hub.mHub = mass - used / 2
            self.applied[key] = force.tolist()
            if not self.guided:
                self.forces[key].extForce_N = force.reshape(3, 1).tolist()
        self.index += 1
        return self._advance()

    def observe(self):
        stamp, states = self._read_fleet()
        chief = states["chief"]
        r = np.array(chief["r_n_m"])
        axes = rtn_axes(r, chief["v_n_m_s"])
        targets = (
            self.plan.path[self.index]
            if self.plan
            else self.natural_path[self.index]
            if self.natural_path is not None
            else self.reference(stamp * 1e-9)
        )
        edges = {}
        frame = None
        if (
            self.plan
            and self.config.switch.roe_hold
            and self.stage + 1 == len(self.route)
            and self.index * self.config.step_s >= self.plan.end
        ):
            from .fleet_roe import ChiefFrame

            frame = ChiefFrame(
                r,
                np.asarray(chief["v_n_m_s"]),
                axes,
                self.mu,
                self.radius,
                self.j2_coeff,
            )
        if self.dispatch:
            self.dispatch.assign(self.index * self.config.step_s)
            if self.config.switch.link:
                self.dispatch.positions = {
                    key: np.asarray(state["r_n_m"]) for key, state in states.items()
                }
        for (key, state), target in zip(states.items(), targets, strict=True):
            spec = self.specs[key]
            state.update(
                propellant_kg=self.fuel[key],
                mass_kg=spec.mass_kg - spec.propellant_kg + self.fuel[key],
                thrust_n=hypot(*state["force_n"]),
                impulse_ns=self.impulse[key],
            )
            if self.buses:
                self.buses[key].observe(state)
            if key == "chief":
                continue
            if self.guided:
                state.update(
                    self.logs.get(
                        key, dict(pulses=[], step_impulse_ns=0.0, peak_torque_nm=0.0)
                    )
                )
                state["attitude_deg"] = degrees(4 * atan2(hypot(*state["sigma_bn"]), 1))
                state["thrust_n"] = state["step_impulse_ns"] / self.config.step_s
            delta = state["r_n_m"] - r
            actual = axes @ delta
            error = actual - target
            # Differentiate the tracking residual, not the moving target itself.
            previous = self.feedback.get(key, (error, None))[0]
            rate = (error - previous) / self.config.step_s
            self.feedback[key] = (error, rate)
            if frame is not None:
                estimate = frame.reference(target, error, np.asarray(state["v_n_m_s"]))
                self.roe_state[key] = estimate
                state["roe"] = estimate.telemetry()
            if self.walker:
                tangent = rtn_axes(np.array(state["r_n_m"]), state["v_n_m_s"])[1]
                phase = float(tangent @ axes.T @ error)
                last = self.phase_history.get(key, (None, phase, None))[1]
                self.phase_history[key] = (
                    tangent,
                    phase,
                    (phase - last) / self.config.step_s,
                )
            edges["chief-" + key] = dict(
                range_m=float(np.linalg.norm(delta)),
                r_rtn_m=actual.tolist(),
                target_rtn_m=target.tolist(),
                error_m=float(np.linalg.norm(error)),
                error_rtn_m=error.tolist(),
            )
        # Map the next command into inertial axes; previous error stays in RTN.
        self.command_axes = axes.T
        extra = {}
        if self.geometry is not None:
            extra["geometry"] = self.geometry.sample(states, self.index)
        if self.plan:
            actual = np.array(
                [[0.0, 0.0, 0.0]] + [e["r_rtn_m"] for e in edges.values()]
            )
            prior = self.plan.previous
            status = self.plan.check(self.index, actual)
            req = self.config.switch
            t = self.index * self.config.step_s
            if (
                self.stage + 1 < len(self.route)
                and status["phase"] == "holding"
                and t - self.plan.since >= req.dwell_s + req.hold_s
            ):
                self.stage += 1
                self.next_leg(t)
                self.plan.previous = prior
                status = self.plan.check(self.index, actual)
            if t == self.config.duration_s and self.stage + 1 < len(self.route):
                status["phase"] = "missed"
            extra["switch"] = dict(
                status,
                stage=self.stage + 1,
                source=self.route[self.stage - 1]
                if self.stage
                else self.config.layout.kind,
            )
            if req.link and req.link.lifetime:
                if status["phase"] != "holding" or self.stage + 1 < len(self.route):
                    self.fuel_history.clear()
                else:
                    self.fuel_history.append((t, self.fuel.copy()))
                    while self.fuel_history[0][0] < t - 86400:
                        self.fuel_history.popleft()
                start, old = (
                    self.fuel_history[0] if self.fuel_history else (t, self.fuel)
                )
                estimates = []
                for name, s in states.items():
                    consumed = old[name] - self.fuel[name]
                    left = (
                        self.fuel[name] * (t - start) / consumed
                        if consumed > 0 and t - start >= 3600
                        else None
                    )
                    s["life_s"] = left
                    if left is not None:
                        estimates.append(left)
                extra["switch"].update(
                    seats=self.seats,
                    life_window_s=t - start,
                    life_s=min(estimates, default=None),
                )
            for j, edge in enumerate(edges.values(), 1):
                edge["destination_rtn_m"] = self.plan.final[self.index, j].tolist()
        return dict(
            seq=self.index,
            time_ns=stamp,
            **states,
            relative=dict(
                **extra,
                edges=edges,
                max_error_m=max(e["error_m"] for e in edges.values()),
            ),
        )
