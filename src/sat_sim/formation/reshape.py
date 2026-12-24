"""Time-tagged, thrust-constrained transitions between moving RTN formations."""

from typing import Literal

import numpy as np
from pydantic import Field, model_validator

from .dynamics import Settings


class TaskLink(Settings):
    aware: bool = False
    value: bool = False
    relay: bool = False
    joint: bool = False
    rolling: bool = False
    balanced: bool = False
    lifetime: bool = False
    cache_mbit: float = Field(128, gt=0, le=1e7)
    pair_a: int = Field(1, ge=1)
    pair_b: int = Field(2, ge=1)
    pair_start_s: int = Field(0, ge=0)
    pair_span_s: int = Field(0, ge=0)

    @model_validator(mode="after")
    def require_planner(self):
        if self.lifetime and not self.balanced:
            raise ValueError("寿命调度需要长期能源平衡")
        if self.balanced and not self.rolling:
            raise ValueError("长期能源平衡需要滚动优化")
        if self.rolling and not self.joint:
            raise ValueError("滚动优化需要联合规划")
        if self.joint and not self.relay:
            raise ValueError("联合规划需要开启多跳中继")
        if (self.relay or self.pair_span_s) and not self.value:
            raise ValueError("星对中断与多跳中继需要任务价值调度")
        if self.value and not self.aware:
            raise ValueError("任务价值调度需要启用通信感知")
        return self

    data_mbit: float = Field(40, gt=0, le=1e6)
    checkpoint_mbit: float = Field(8, ge=0, le=1e6)
    range_km: float = Field(5, gt=0, le=1e5)
    mbps: float = Field(2, gt=0, le=1e6)
    latency_s: float = Field(1, ge=0, le=86400)
    tx_w: float = Field(2, ge=0, le=1000)
    rx_w: float = Field(1, ge=0, le=1000)
    outage_s: int = Field(0, ge=0, le=86400)
    span_s: int = Field(0, ge=0, le=86400)


class Switch(Settings):
    link: TaskLink | None = None
    following: list[Literal["train", "triangle", "diamond", "ring"]] = Field(
        default_factory=list, max_length=7
    )
    pulsed: bool = False
    economy: bool = False
    pulse_guard: bool = False
    roe_hold: bool = False
    wheel_power: bool = False
    adaptive_unload: bool = False
    tracking: Literal["ideal", "fixed", "single"] = "ideal"
    hinge: Literal["Y", "Z"] = "Z"
    mount_deg: float = Field(0, ge=-180, le=180)
    predictive: bool = False
    drive_w: float | None = Field(None, ge=0, le=1000)
    schedule_service: bool = False
    jobs: Literal["off", "local", "shared"] = "off"
    job_s: int = Field(300, ge=1, le=86400)
    window_s: int = Field(900, ge=1, le=86400)
    priorities: list[Literal[1, 2, 3]] = Field(
        default_factory=lambda: [3, 2, 1], min_length=1, max_length=24
    )
    maneuver_window_s: int | None = Field(None, gt=0, le=86400)
    hold_s: int = Field(120, ge=1, le=86400)
    kind: Literal["train", "triangle", "diamond", "ring"]
    scale_km: float = Field(gt=0, le=100)
    earliest_s: int = Field(ge=0)
    clearance_m: float = Field(gt=0)
    tolerance_m: float = Field(default=0.03, gt=0)
    speed_m_s: float = Field(default=0.001, gt=0)
    dwell_s: int = Field(default=30, ge=1)

    @model_validator(mode="after")
    def require_jets(self):
        if self.roe_hold and not self.pulse_guard:
            raise ValueError("相对轨道根数控制需要预测脉冲")
        if self.pulse_guard and not self.economy:
            raise ValueError("预测脉冲保持需要节油调姿")
        if self.link and self.jobs != "shared":
            raise ValueError("星间传输需要跨星协同调度")
        if self.jobs != "off" and (
            not self.schedule_service or self.window_s < self.job_s
        ):
            raise ValueError("任务需要自主调度，时间窗口不得短于业务时长")
        if (
            self.schedule_service or self.drive_w is not None
        ) and self.tracking != "single":
            raise ValueError("能源调度与驱动功耗需要单轴跟踪")
        if self.schedule_service and self.drive_w is None:
            raise ValueError("请设置太阳翼驱动功率")
        if self.predictive and not self.adaptive_unload:
            raise ValueError("提前卸载需要自适应磁卸载")
        if self.tracking != "ideal" and not self.wheel_power:
            raise ValueError("太阳阵需要逐星电源")
        if self.adaptive_unload and not self.wheel_power:
            raise ValueError("自适应卸载需要三轮控制")
        if self.wheel_power and not self.pulsed:
            raise ValueError("多星轮控需要脉冲推进")
        if self.economy and not self.pulsed:
            raise ValueError("节油控制需要脉冲推进")
        return self


def nominal(specs, times, radius, mu):
    """Vectorized Kepler solution in each template's moving chief frame."""
    positions = []
    for spec in specs:
        inc, node, w, u = np.radians(
            [spec.inclination_deg, spec.raan_deg, spec.periapsis_deg, spec.phase_deg]
        )
        a = radius + spec.altitude_km * 1000
        e = spec.eccentricity
        mean = u - w + times * np.sqrt(mu / a**3)
        E = mean.copy()
        for _ in range(6):
            E -= (E - e * np.sin(E) - mean) / (1 - e * np.cos(E))
        c, s = np.cos, np.sin
        x = np.array([c(node), s(node), 0])
        y = np.array([-s(node) * c(inc), c(node) * c(inc), s(inc)])
        P = c(w) * x + s(w) * y
        Q = (-s(w) * x + c(w) * y) * np.sqrt(1 - e * e)
        r = a * ((c(E) - e)[:, None] * P + s(E)[:, None] * Q)
        if not positions:
            R = r / np.linalg.norm(r, axis=1)[:, None]
            N = np.broadcast_to(np.cross(x, y), r.shape)
            axes = np.stack([R, np.cross(N, R), N], axis=1)
        positions.append(r)
    return np.einsum(
        "tij,tkj->tki", axes, np.stack(positions, axis=1) - positions[0][:, None]
    )


def separation(a, b):
    """Closest distance on the relative chord for every pair over a time step."""
    i, j = np.triu_indices(a.shape[-2], 1)
    d = a[..., i, :] - a[..., j, :]
    v = b[..., i, :] - b[..., j, :] - d
    f = np.clip(
        -np.sum(d * v, axis=-1) / np.maximum(1e-24, np.sum(v * v, axis=-1)), 0, 1
    )
    return float(np.min(np.linalg.norm(d + f[..., None] * v, axis=-1)))


class Plan:
    def __init__(self, config, source, dest, radius, mu):
        self.cfg = req = config.switch
        dt = config.step_s
        self.dt = dt
        self.times = t = np.arange(0, config.duration_s + 1, dt)
        initial = nominal(source, t, radius, mu)
        self.final = nominal(dest, t, radius, mu)
        delta = self.final - initial
        n = np.sqrt(mu / (radius + config.layout.altitude_km * 1000) ** 3)
        # Differential inertial velocity expressed in RTN for the blend cross term.
        dv = np.gradient(delta, dt, axis=0) + np.cross([0, 0, n], delta)
        limit = np.array([m.thrust_limit_n / m.mass_kg for m in config.satellites])
        budget = np.array(
            [m.propellant_kg * m.isp_s * 9.80665 / m.mass_kg for m in config.satellites]
        )
        if req.following or req.pulsed:
            # Reserve the bus time for three non-overlapping pulses and their valve tails.
            limit *= (1 - 0.33 / dt) / np.sqrt(3)
            budget /= np.sqrt(3)
        window = req.maneuver_window_s or config.duration_s
        if window > config.duration_s or window % dt:
            raise ValueError("机动窗口须与步长对齐且不超过仿真时长")
        latest = window - req.dwell_s - max(2 * dt, 120)
        span = latest - req.earliest_s
        # Search increasing transfer times and shift the departure epoch to avoid crossings.
        for duration in np.unique(
            np.linspace(
                min(300, span), span, 96 if req.following or req.pulsed else 32
            ).astype(int)
            // dt
            * dt
        ):
            if duration <= 0:
                continue
            for start in np.unique(
                np.linspace(
                    req.earliest_s,
                    min(req.earliest_s + 2 * np.pi / n, latest - duration),
                    9,
                ).astype(int)
                // dt
                * dt
            ):
                if req.link and req.link.lifetime:
                    # Outside the blend both derivatives vanish. Reject excess
                    # thrust before allocating the full multi-day trajectory.
                    ix = slice(start // dt, (start + duration) // dt + 1)
                    phase = ((t[ix] - start) / duration)[:, None, None]
                    trial = (
                        delta[ix]
                        * 60
                        * phase
                        * (1 - phase)
                        * (1 - 2 * phase)
                        / duration**2
                        + dv[ix] * 60 * phase**2 * (1 - phase) ** 2 / duration
                    )
                    if np.any(
                        np.linalg.norm(trial, axis=2).max(axis=0) > 0.9 * limit + 1e-12
                    ):
                        continue
                u = np.clip((t - start) / duration, 0, 1)[:, None, None]
                weight = u**3 * (10 - 15 * u + 6 * u**2)
                d1 = 30 * u**2 * (1 - u) ** 2 / duration
                d2 = 60 * u * (1 - u) * (1 - 2 * u) / duration**2
                accel = delta * d2 + 2 * dv * d1
                magnitude = np.linalg.norm(accel, axis=2)
                if np.any(magnitude.max(axis=0) > 0.9 * limit) or np.any(
                    magnitude.sum(axis=0) * dt > 0.9 * budget
                ):
                    continue
                path = initial + weight * delta
                margin = req.clearance_m + max(2 * req.tolerance_m, 1.0)
                if any(
                    separation(path[:-1][k : k + 128], path[1:][k : k + 128]) < margin
                    for k in range(req.earliest_s // dt, len(t) - 1, 128)
                ):
                    continue
                self.path = path
                self.feed = (accel[:-1] + accel[1:]) / 2
                self.start = int(start)
                self.end = int(start + duration)
                self.since = None
                self.captured = None
                self.previous = None
                return
        raise ValueError(
            "未找到满足安全距离、推力和推进剂约束的重构轨迹，请延长仿真或调整构型尺度"
        )

    @classmethod
    def direct_hold(cls, config, path):
        obj = cls.__new__(cls)
        obj.cfg = config.switch
        obj.dt = config.step_s
        obj.times = np.arange(len(path)) * obj.dt
        obj.final = obj.path = path
        obj.feed = np.zeros_like(path[:-1])
        obj.start = obj.end = 0
        obj.previous = obj.since = obj.captured = None
        return obj

    def check(self, index, actual):
        time = index * self.dt
        current = separation(actual, actual)
        gap = separation(self.previous, actual) if index else current
        if gap < self.cfg.clearance_m:
            raise ValueError(f"{time} s 前的星间距离低于安全门限，已中止重构仿真")
        residual = actual - self.final[index]
        err = float(np.linalg.norm(residual, axis=1).max())
        rate = (
            float(
                np.linalg.norm(
                    (actual - self.previous)
                    - (self.final[index] - self.final[index - 1]),
                    axis=1,
                ).max()
                / self.dt
            )
            if index
            else None
        )
        self.previous = actual
        phase = (
            "waiting"
            if time < self.start
            else "transfer"
            if time < self.end
            else "settling"
        )
        if time >= self.end:
            if rate is not None and err <= self.cfg.tolerance_m and rate <= self.cfg.speed_m_s:
                if self.since is None:
                    self.since = time
                if time - self.since >= self.cfg.dwell_s:
                    phase = "holding"
                    if self.captured is None:
                        self.captured = time
            else:
                self.since = None
        if time == self.times[-1] and phase != "holding":
            phase = "missed"
        return dict(
            phase=phase,
            start_s=self.start,
            end_s=self.end,
            capture_s=self.captured,
            min_distance_m=current,
            swept_min_m=gap,
            final_error_m=err,
            velocity_error_m_s=rate,
            kind=self.cfg.kind,
        )
