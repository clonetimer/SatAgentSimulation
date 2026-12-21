"""Project-owned SysModel modules executed inside the Basilisk scheduler.

These modules fill task-specific gaps that do not have a direct Basilisk stock
module.  They are not proxy/post-processing models: each module is scheduled in
the same Process/Task as the official dynamics, FSW, power, data and thermal
modules and communicates through Basilisk messages or mutates an explicitly
owned Basilisk model parameter before that model's scheduled update.
"""
from __future__ import annotations

import math
import random
from dataclasses import replace
from collections.abc import Sequence
from typing import Any

import numpy as np

from .installed_drives import drive_ratios

from Basilisk.architecture import messaging, sysModel  # type: ignore
from Basilisk.utilities import RigidBodyKinematics, macros  # type: ignore

from components.magnetometer.readout import condition_magnetic_field
from sat_sim.interactive.runtime import CommandExecutionRejected

from .types import BSKEventSpec


class MagnetometerReadout(sysModel.SysModel):
    def __init__(self, raw, settings):
        super().__init__()
        self.input = messaging.TAMSensorMsgReader()
        self.input.subscribeTo(raw)
        self.output = messaging.TAMSensorMsg()
        self.limit, self.resolution, self.noise, self.seed = settings

    def Reset(self, current_sim_nanos):  # noqa: N802
        self.generator = random.Random(self.seed)

    def UpdateState(self, current_sim_nanos):  # noqa: N802
        if not self.input.isWritten():
            return
        payload = self.input()
        payload.tam_S = condition_magnetic_field(
            payload.tam_S, limit_t=self.limit, resolution_t=self.resolution,
            noise_std_t=self.noise, generator=self.generator,
        )
        self.output.write(payload, current_sim_nanos, self.moduleID)


def _seconds(nanos: int) -> float:
    return float(nanos) * macros.NANO2SEC


def _active(events: Sequence[BSKEventSpec], nanos: int, effects: set[str] | None = None) -> list[BSKEventSpec]:
    # Division rounds the scheduler's integer time to the same value as a
    # decimal event boundary. Multiplying by NANO2SEC can round 63 s upward.
    now = nanos / 1_000_000_000
    return [event for event in events if event.active_at(now) and (effects is None or event.effect in effects)]


def _event_number(event: BSKEventSpec, names: Sequence[str], default: float) -> float:
    for name in names:
        value = event.parameters.get(name)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
    return float(default)


def _wheel_index(event: BSKEventSpec, wheel_count: int = 3) -> int:
    try:
        index = int(event.parameters.get("wheel_index", 0))
    except (TypeError, ValueError):
        index = 0
    return max(0, min(index, wheel_count - 1))


def _write_status(msg: Any, enabled: int, nanos: int, module_id: int) -> None:
    payload = messaging.DeviceStatusMsgPayload()
    payload.deviceStatus = int(enabled)
    msg.write(payload, nanos, module_id)


def _unit3(values: Sequence[float]) -> list[float]:
    vector = [float(value) for value in list(values)[:3]]
    if len(vector) != 3 or not all(math.isfinite(value) for value in vector):
        return [0.0, 0.0, 0.0]
    magnitude = math.sqrt(sum(value * value for value in vector))
    return [value / magnitude for value in vector] if magnitude > 1.0e-12 else [0.0, 0.0, 0.0]


def _cross3(left: Sequence[float], right: Sequence[float]) -> list[float]:
    return [
        float(left[1]) * float(right[2]) - float(left[2]) * float(right[1]),
        float(left[2]) * float(right[0]) - float(left[0]) * float(right[2]),
        float(left[0]) * float(right[1]) - float(left[1]) * float(right[0]),
    ]


def _triad_dcm(body_1: Sequence[float], body_2: Sequence[float], ref_1: Sequence[float], ref_2: Sequence[float]) -> list[list[float]] | None:
    b1 = _unit3(body_1); b2 = _unit3(_cross3(b1, body_2)); b3 = _cross3(b1, b2)
    n1 = _unit3(ref_1); n2 = _unit3(_cross3(n1, ref_2)); n3 = _cross3(n1, n2)
    if min(sum(value * value for value in b2), sum(value * value for value in n2)) < 0.5:
        return None
    body = (b1, b2, b3); reference = (n1, n2, n3)
    return [[sum(body[column][row] * reference[column][axis] for column in range(3)) for axis in range(3)] for row in range(3)]


class NativeEventStatus(sysModel.SysModel):
    """Publish recorder-grounded event-category activity messages."""

    def __init__(self, events: Sequence[BSKEventSpec]) -> None:
        super().__init__()
        self.ModelTag = "project_native_event_status"
        self.events = tuple(events)
        self.faultOutMsg = messaging.DeviceStatusMsg()
        self.degradationOutMsg = messaging.DeviceStatusMsg()
        self.constraintOutMsg = messaging.DeviceStatusMsg()

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        active = _active(self.events, current_sim_nanos)
        _write_status(self.faultOutMsg, any(e.category == "fault" for e in active), current_sim_nanos, self.moduleID)
        _write_status(self.degradationOutMsg, any(e.category == "degradation" for e in active), current_sim_nanos, self.moduleID)
        _write_status(self.constraintOutMsg, any(e.category == "constraint" for e in active), current_sim_nanos, self.moduleID)


class PrimaryActuatorRouter(sysModel.SysModel):
    """Keep the installed wheel and CMG states while selecting the feedback path."""

    def __init__(self, request, primary, guidance, auto_thresholds=None):
        super().__init__()
        self.request = request
        self.primary = primary
        self.guidance = guidance
        self.auto_thresholds = auto_thresholds
        self.automatic = auto_thresholds is not None
        self.last_switch_ns = 0
        self.pending_selection = None
        self.reason = messaging.DeviceStatusMsg()
        self.automatic_status = messaging.DeviceStatusMsg()
        self.wheel_request = messaging.CmdTorqueBodyMsg()
        self.mode = messaging.DeviceStatusMsg()
        self.wheel_request.write(messaging.CmdTorqueBodyMsgPayload())

    def UpdateState(self, nanos):
        def switch(primary, reason):
            self.primary = primary
            self.last_switch_ns = nanos
            _write_status(self.reason, reason, nanos, self.moduleID)

        if nanos == 0:
            _write_status(self.reason, 0, nanos, self.moduleID)
        selection = self.pending_selection
        self.pending_selection = None
        if selection is not None:
            self.automatic = selection == "auto"
            if not self.automatic and selection != self.primary:
                switch(selection, 1)
        elif self.automatic:
            enter, leave, hold_ns = self.auto_thresholds
            if nanos - self.last_switch_ns >= hold_ns:
                sigma = self.guidance.read().sigma_BR
                error = 4.0 * math.degrees(math.atan(math.hypot(*sigma)))
                if self.primary == "wheels" and error >= enter:
                    switch("cmg_pyramid", 2)
                elif self.primary == "cmg_pyramid" and error <= leave:
                    switch("wheels", 3)
        request = self.request.read() if self.primary == "wheels" else messaging.CmdTorqueBodyMsgPayload()
        self.wheel_request.write(request, nanos, self.moduleID)
        _write_status(self.mode, 1 if self.primary == "wheels" else 2, nanos, self.moduleID)
        _write_status(self.automatic_status, self.automatic, nanos, self.moduleID)


class PyramidCmgController(sysModel.SysModel):
    """Four constant-speed SGCMGs with individual gimbal drive limits."""

    IDLE, HOMING, HOMED, CANCELLED, INTERRUPTED = range(5)
    HOME_ANGLE_TOLERANCE_RAD = 0.001
    HOME_RATE_TOLERANCE_RAD_S = 0.001

    def __init__(self, request, spacecraft_state, values, step_s, selector=None):
        super().__init__()
        from components.cmg.builder import effective_gimbal_acceleration
        from components.cmg.schemas import SingleGimbalCmgConfig

        self.request = request
        self.state = spacecraft_state
        self.step_s = step_s
        self.selector = selector
        self.events = ()
        self.powerPermitInMsg = messaging.DeviceStatusMsgReader()
        self.configs = []
        skew = math.atan(math.sqrt(2.0))
        for index, azimuth in enumerate((0., math.pi/2, math.pi, 3*math.pi/2)):
            def setting(key, default):
                return values.get(f"cmg_{index}_{key}", values.get(f"cmg_{key}", default))

            inertia = setting("wheel_inertia_kg_m2", 1.0)
            speed = setting("wheel_speed_rad_s", 10.0)
            limit = setting("gimbal_rate_limit_rad_s", 1.0)
            angle = setting("initial_gimbal_angle_rad", 0.0)
            travel = setting("gimbal_travel_limit_rad", None)
            accel = setting("gimbal_accel_limit_rad_s2", None)
            drive_torque = setting("gimbal_drive_torque_limit_nm", None)
            gimbal_inertia = setting("gimbal_inertia_kg_m2", 0.01)
            if not all(map(math.isfinite, (inertia, speed, limit, angle))) or inertia <= 0 or limit < 0:
                raise ValueError(f"NATIVE_CMG_PARAMETERS_INVALID: CMG {index+1}")
            if (not math.isfinite(gimbal_inertia) or gimbal_inertia <= 0
                    or any(not math.isfinite(bound) or bound < 0 for bound in (travel, accel, drive_torque) if bound is not None)):
                raise ValueError(f"NATIVE_CMG_GIMBAL_DRIVE_INVALID: CMG {index+1}")
            speed_limit = values.get(f"cmg_{index}_wheel_speed_limit_rad_s", values.get("cmg_wheel_speed_limit_rad_s"))
            if speed_limit is not None:
                if not math.isfinite(speed_limit) or speed_limit < 0:
                    raise ValueError(f"NATIVE_CMG_SPEED_LIMIT_INVALID: CMG {index+1}")
                speed = max(-speed_limit, min(speed_limit, speed))
            c, s = math.cos(azimuth), math.sin(azimuth)
            self.configs.append(SingleGimbalCmgConfig(
                wheel_inertia_kg_m2=inertia, wheel_speed_rad_s=speed, wheel_speed_limit_rad_s=speed_limit,
                spin_axis_g0_b=(-s, c, 0.), gimbal_axis_b=(math.sin(skew)*c, math.sin(skew)*s, math.cos(skew)),
                gimbal_rate_limit_rad_s=limit, gimbal_angle_rad=angle,
                gimbal_travel_limit_rad=travel,
                gimbal_accel_limit_rad_s2=effective_gimbal_acceleration(accel, drive_torque, gimbal_inertia),
            ))
        self.torque = messaging.CmdTorqueBodyMsg()
        self.motion = messaging.VSCMGSpeedMsg()
        self.momentum = np.array([c.wheel_inertia_kg_m2 * c.wheel_speed_rad_s for c in self.configs])
        self.nominal_rate_limit = np.array([c.gimbal_rate_limit_rad_s for c in self.configs], dtype=float)
        self.rate_limit = self.nominal_rate_limit.copy()
        self.limit_status = messaging.VSCMGSpeedMsg()
        self.commanded_limits = messaging.VSCMGSpeedMsg()
        self.home_status = [messaging.DeviceStatusMsg() for _ in self.configs]
        self.Reset(0)

    def set_drive_limit(self, index, limit):
        nominal = self.nominal_rate_limit[index]
        if limit is not None and not 0.0 <= limit <= nominal:
            raise ValueError(f"CMG {index + 1} 框架限速须在 0～{nominal:g} rad/s 范围内")
        self.rate_limit[index] = nominal if limit is None else limit

    def request_home(self, index, action):
        if action == "cancel":
            if self.homing[index] != self.HOMING:
                raise ValueError("此 CMG 没有正在执行的归位")
            self.homing[index] = self.CANCELLED
            return
        if self.selector is None or self.selector.primary != "wheels":
            raise ValueError("请先将反作用轮设为主用执行机构，再进行 CMG 框架归位")
        if self.rate_limit[index] <= 0 or self.configs[index].gimbal_accel_limit_rad_s2 == 0:
            raise ValueError("该 CMG 框架驱动不可运动")
        self.homing[index] = self.HOMING

    def Reset(self, _nanos):
        from components.cmg.builder import SingleGimbalCmgState, propagate_single_cmg_state
        self.drives = [propagate_single_cmg_state(
            SingleGimbalCmgState(c.wheel_speed_rad_s, c.gimbal_angle_rad), c, 0., 0., 0.,
        ) for c in self.configs]
        self.rates = np.zeros(4)
        self.homing = [self.IDLE] * len(self.configs)
        self.previous_ns = None

    def UpdateState(self, nanos):
        from components.cmg.builder import propagate_single_cmg_state, spin_axis_b, transverse_axis_b

        if self.previous_ns is not None:
            dt = _seconds(nanos - self.previous_ns)
            self.drives = [propagate_single_cmg_state(state, config, rate, 0., dt)
                           for state, config, rate in zip(self.drives, self.configs, self.rates)]
        self.previous_ns = nanos
        # Failure is an overlay on the live telecommand, never a write to it.
        scale = np.asarray(drive_ratios(self.events, nanos, 4))
        if self.powerPermitInMsg.isLinked() and not self.powerPermitInMsg().deviceStatus:
            scale = np.zeros(4)
        limits_now = self.rate_limit * scale
        if np.any(scale == 0.):
            self.drives = [
                replace(state, gimbal_rate_rad_s=0.) if ratio == 0. else state
                for state, ratio in zip(self.drives, scale)
            ]
        spins = np.array([spin_axis_b(c, state.gimbal_angle_rad) for c, state in zip(self.configs, self.drives)])
        transverse = np.array([transverse_axis_b(c, state.gimbal_angle_rad) for c, state in zip(self.configs, self.drives)])
        # Body reaction torque is -dH/dt in inertial space, expressed in B.
        transport = np.cross(self.state.read().omega_BN_B, self.momentum @ spins)
        if self.selector is None or self.selector.primary == "cmg_pyramid":
            self.homing = [self.INTERRUPTED if status == self.HOMING else status for status in self.homing]
            jacobian = -self.momentum * transverse.T
            request = np.asarray(self.request.read().torqueRequestBody) + transport
            rates = np.linalg.pinv(jacobian, rcond=1e-5) @ request
            self.rates = np.clip(rates, -self.rate_limit, self.rate_limit)
        else:
            self.rates.fill(0.0)
            for index, status in enumerate(self.homing):
                if status != self.HOMING:
                    continue
                state = self.drives[index]
                error = -state.gimbal_angle_rad
                if abs(error) <= self.HOME_ANGLE_TOLERANCE_RAD and abs(state.gimbal_rate_rad_s) <= self.HOME_RATE_TOLERANCE_RAD_S:
                    self.homing[index] = self.HOMED
                    continue
                accel = self.configs[index].gimbal_accel_limit_rad_s2
                if self.rate_limit[index] <= 0:
                    self.homing[index] = self.INTERRUPTED
                    continue
                # A proportional approach inside the stopping envelope avoids
                # re-accelerating when a finite-acceleration drive nears zero.
                approach = min(self.rate_limit[index], abs(error) / max(self.step_s, 0.5))
                if accel is not None:
                    approach = min(approach, math.sqrt(2 * accel * abs(error)))
                self.rates[index] = math.copysign(approach, error)
        self.rates = np.clip(self.rates * scale, -limits_now, limits_now)
        predicted = [propagate_single_cmg_state(state, config, rate, 0., self.step_s)
                     for state, config, rate in zip(self.drives, self.configs, self.rates)]
        next_spins = np.array([spin_axis_b(c, state.gimbal_angle_rad) for c, state in zip(self.configs, predicted)])
        torque = -(self.momentum @ (next_spins - spins)) / self.step_s - transport
        payload = messaging.CmdTorqueBodyMsgPayload()
        payload.torqueRequestBody = torque.tolist()
        self.torque.write(payload, nanos, self.moduleID)
        motion = messaging.VSCMGSpeedMsgPayload()
        motion.gimbalAngles = [state.gimbal_angle_rad for state in self.drives]
        motion.gimbalRates = [
            state.gimbal_rate_rad_s if c.gimbal_accel_limit_rad_s2 is not None or c.gimbal_travel_limit_rad is not None else rate
            for state, c, rate in zip(self.drives, self.configs, self.rates)
        ]
        self.motion.write(motion, nanos, self.moduleID)
        limits = messaging.VSCMGSpeedMsgPayload()
        limits.gimbalRates = limits_now.tolist()
        self.limit_status.write(limits, nanos, self.moduleID)
        limits.gimbalRates = self.rate_limit.tolist()
        self.commanded_limits.write(limits, nanos, self.moduleID)
        for status, message in zip(self.homing, self.home_status):
            message.write(messaging.DeviceStatusMsgPayload(deviceStatus=status), nanos, self.moduleID)


class MissionTimeline(sysModel.SysModel):
    """Native mission-mode timeline with pause/resume/load/cancel control."""

    EMPTY = 0
    LOADED = 1
    RUNNING = 2
    PAUSED = 3
    COMPLETED = 4
    CANCELLED = 5

    def __init__(self, rows, switch):
        super().__init__()
        self.rows = tuple((float(row[0]), int(row[1])) for row in rows)
        self.switch = switch
        self.index = 0
        self.total_steps = len(self.rows)
        self.status = self.RUNNING if self.rows else self.EMPTY
        self.paused_at_ns = None
        self.statusOutMsg = messaging.DeviceStatusMsg()
        self.completedOutMsg = messaging.DeviceStatusMsg()
        self.remainingOutMsg = messaging.DeviceStatusMsg()
        self.totalOutMsg = messaging.DeviceStatusMsg()

    def _publish(self, nanos):
        _write_status(self.statusOutMsg, self.status, nanos, self.moduleID)
        _write_status(self.completedOutMsg, self.index, nanos, self.moduleID)
        remaining = 0 if self.status in {self.COMPLETED, self.CANCELLED} else max(0, self.total_steps - self.index)
        _write_status(self.remainingOutMsg, remaining, nanos, self.moduleID)
        _write_status(self.totalOutMsg, self.total_steps, nanos, self.moduleID)

    def Reset(self, nanos):
        self.index = 0
        self.total_steps = len(self.rows)
        self.paused_at_ns = None
        self.status = self.RUNNING if self.rows else self.EMPTY
        self._publish(nanos)

    def load(self, rows, current_time_s):
        """Replace a stopped/paused timeline with rows relative to now."""
        if self.status == self.RUNNING:
            raise CommandExecutionRejected("请先暂停或取消正在运行的任务时间线，再装载新计划")
        if not rows:
            raise CommandExecutionRejected("任务时间线至少需要一条任务")
        now = float(current_time_s)
        self.rows = tuple((now + float(row[0]), int(row[1])) for row in rows)
        self.index = 0
        self.total_steps = len(self.rows)
        self.paused_at_ns = None
        self.status = self.LOADED
        self._publish(round(now * 1.0e9))

    def control(self, action, current_time_s):
        action = str(action)
        now_ns = round(float(current_time_s) * 1.0e9)
        if action == "start":
            if self.status == self.LOADED:
                self.status = self.RUNNING
            elif self.status == self.PAUSED:
                pause_ns = now_ns if self.paused_at_ns is None else int(self.paused_at_ns)
                delta = max(0, now_ns - pause_ns)
                shift_s = delta / 1.0e9
                self.rows = tuple(
                    (time_s + shift_s, mode) if index >= self.index else (time_s, mode)
                    for index, (time_s, mode) in enumerate(self.rows)
                )
                self.paused_at_ns = None
                self.status = self.RUNNING
            elif self.status != self.RUNNING:
                raise CommandExecutionRejected("当前任务时间线没有可启动的已装载计划")
        elif action == "pause":
            if self.status != self.RUNNING:
                raise CommandExecutionRejected("只有运行中的任务时间线可以暂停")
            self.paused_at_ns = now_ns
            self.status = self.PAUSED
        elif action == "resume":
            if self.status != self.PAUSED:
                raise CommandExecutionRejected("当前任务时间线未暂停，无法继续")
            pause_ns = now_ns if self.paused_at_ns is None else int(self.paused_at_ns)
            delta = max(0, now_ns - pause_ns)
            shift_s = delta / 1.0e9
            self.rows = tuple(
                (time_s + shift_s, mode) if index >= self.index else (time_s, mode)
                for index, (time_s, mode) in enumerate(self.rows)
            )
            self.paused_at_ns = None
            self.status = self.RUNNING
        elif action == "cancel":
            if self.status in {self.EMPTY, self.COMPLETED, self.CANCELLED}:
                raise CommandExecutionRejected("当前没有可取消的任务时间线")
            self.paused_at_ns = None
            self.status = self.CANCELLED
        else:
            raise CommandExecutionRejected("任务时间线操作仅支持 start、pause、resume、cancel")
        self._publish(now_ns)

    def UpdateState(self, nanos):
        if self.status == self.RUNNING:
            now_s = _seconds(nanos)
            while self.index < len(self.rows) and now_s + 1e-10 >= self.rows[self.index][0]:
                mode = self.rows[self.index][1]
                self.switch(("standby", "observation", "downlink", "safe")[mode], {})
                self.index += 1
            if self.index >= len(self.rows):
                self.status = self.COMPLETED
        self._publish(nanos)

class MagneticBarController(sysModel.SysModel):
    """Allocate the field-perpendicular torque across the installed bars."""

    def __init__(self, torque, measurement, mount, alignment, limits, lag_s, initial):
        super().__init__()
        self.torque = torque
        self.measurement = measurement
        self.mount = np.asarray(mount)
        self.body_to_bar = np.linalg.pinv(alignment)
        from components.mtb.schemas import MtbConfig
        from components.mtb.builder import MtbState
        self.nominal_limits = tuple(limits)
        self.events = ()
        self.powerPermitInMsg = messaging.DeviceStatusMsgReader()
        self.drive = MtbConfig(3, self.nominal_limits, lag_s)
        self.actual = MtbState(tuple(initial))
        self.previous_ns = None
        self.command = messaging.MTBCmdMsg()
        self.limit_status = messaging.MTBCmdMsg()
        self.commanded_limits = messaging.MTBCmdMsg()

    def set_drive_limit(self, index, limit):
        from dataclasses import replace

        nominal = self.nominal_limits[index]
        if limit is not None and not 0.0 <= limit <= nominal:
            raise ValueError(f"磁棒 {index + 1} 的磁矩上限须在 0～{nominal:g} A·m² 范围内")
        limits = list(self.drive.dipole_limit_am2)
        limits[index] = nominal if limit is None else limit
        self.drive = replace(self.drive, dipole_limit_am2=tuple(limits))

    def requested_dipoles(self, field, drive):
        from components.mtb.builder import allocate_bar_dipoles

        return allocate_bar_dipoles(self.torque.read().torqueRequestBody, field, self.body_to_bar, 1e-24)

    def update_dipoles(self, nanos, field):
        from components.mtb.builder import update_mtb_dipole

        ratios = drive_ratios(self.events, nanos, 3)
        if self.powerPermitInMsg.isLinked() and not self.powerPermitInMsg().deviceStatus:
            ratios = (0., 0., 0.)
        effective = replace(self.drive, dipole_limit_am2=tuple(
            limit * ratio for limit, ratio in zip(self.drive.dipole_limit_am2, ratios)
        ))
        dipole = self.requested_dipoles(field, effective)
        if self.previous_ns is not None or self.drive.lag_tau_s == 0:
            dt = _seconds(nanos - self.previous_ns) if self.previous_ns is not None else 0.
            self.actual = update_mtb_dipole(dipole, self.actual, effective, dt)
        if any(ratio < 1. for ratio in ratios):
            self.actual = replace(self.actual, dipole_am2=tuple(
                min(limit, max(-limit, value)) if ratio < 1. else value
                for value, limit, ratio in zip(self.actual.dipole_am2, effective.dipole_limit_am2, ratios)
            ))
        self.previous_ns = nanos
        payload = messaging.MTBCmdMsgPayload()
        payload.mtbDipoleCmds = list(self.actual.dipole_am2)
        self.command.write(payload, nanos, self.moduleID)
        limits = messaging.MTBCmdMsgPayload()
        limits.mtbDipoleCmds = list(effective.dipole_limit_am2)
        self.limit_status.write(limits, nanos, self.moduleID)
        limits.mtbDipoleCmds = list(self.drive.dipole_limit_am2)
        self.commanded_limits.write(limits, nanos, self.moduleID)

    def UpdateState(self, nanos):
        self.update_dipoles(nanos, self.mount.T @ self.measurement.read().tam_S)


class MagneticMomentumUnloader(MagneticBarController):
    """Use external magnetic torque to desaturate wheels while they hold attitude."""

    def configure_unloading(self, wheel_request, rotor_speeds, wheels, gain, permitted):
        self.wheel_request = wheel_request
        self.rotor_speeds = rotor_speeds
        self.momentum_axes = np.array([
            float(wheel.Js) * np.asarray(wheel.gsHat_B).reshape(3) for wheel in wheels
        ]).T
        self.alignment = np.linalg.pinv(self.body_to_bar)
        self.gain = gain
        self.permitted = permitted
        self.enabled = False
        self.enabled_status = messaging.DeviceStatusMsg()
        self.active_status = messaging.DeviceStatusMsg()
        self.wheel_output = messaging.CmdTorqueBodyMsg()

    def request_unloading(self, enabled):
        if enabled and not self.permitted():
            raise ValueError("磁卸载需要反作用轮主用且姿态闭环已开启")
        self.enabled = enabled

    def requested_dipoles(self, field, drive):
        limits = np.asarray(drive.dipole_limit_am2)
        usable = limits > 0
        dipole = np.zeros(3)
        if not self.enabled or not self.permitted() or not usable.any() or np.dot(field, field) <= 1e-24:
            return dipole
        # Allocate torque in the span of the available coils crossed with B,
        # then scale all coils together to preserve the unloading direction.
        torque_axes = np.cross(self.alignment[:, usable].T, field).T
        candidate = np.linalg.pinv(torque_axes, rcond=1e-6) @ (-self.gain * self.momentum)
        scale = max(1.0, float(np.max(np.abs(candidate) / limits[usable])))
        dipole[usable] = candidate / scale
        return dipole

    def UpdateState(self, nanos):
        field = self.mount.T @ self.measurement.read().tam_S
        speeds = list(self.rotor_speeds.read().wheelSpeeds)[:self.momentum_axes.shape[1]]
        self.momentum = self.momentum_axes @ speeds
        self.update_dipoles(nanos, field)
        magnetic_torque = np.cross(self.alignment @ self.actual.dipole_am2, field)
        wheel_request = self.wheel_request.read()
        if self.permitted():
            # Subtract the estimated applied torque, including coil decay after
            # stop, so the wheel loop still supplies the requested net torque.
            wheel_request.torqueRequestBody = (np.asarray(wheel_request.torqueRequestBody) - magnetic_torque).tolist()
        self.wheel_output.write(wheel_request, nanos, self.moduleID)
        active = self.enabled and self.permitted() and np.dot(magnetic_torque, self.momentum) < 0
        self.enabled_status.write(messaging.DeviceStatusMsgPayload(deviceStatus=int(self.enabled)), nanos, self.moduleID)
        self.active_status.write(messaging.DeviceStatusMsgPayload(deviceStatus=int(active)), nanos, self.moduleID)


class AdcsSensorFusion(sysModel.SysModel):
    """Deterministic attitude estimate from measured star, Sun/Earth and magnetic vectors.

    This is an engineering-preview estimator, not a flight-correlated MEKF/Kalman
    filter. StarTracker, IMU and Magnetometer measurements are transformed from
    their sensor frames into body frame B before publishing NavAttMsg.
    """

    def __init__(self) -> None:
        super().__init__()
        self.ModelTag = "project_adcs_sensor_fusion"
        self.starInMsg = messaging.STSensorMsgReader()
        self.imuInMsg = messaging.IMUSensorMsgReader()
        self.magInMsg = messaging.TAMSensorMsgReader()
        self.second_mag = None
        self.css_units = []
        self.mag_route = self.css_route = None
        self.mag_timing = self.css_timing = ()
        self.mag_used_field = messaging.TAMSensorMsg()
        self.last_attitude = None
        self.shadowInMsg = messaging.EclipseMsgReader()
        self.cssSunInMsg = messaging.SpicePlanetStateMsgReader()
        self.cssOrbitInMsg = messaging.SCStatesMsgReader()
        self.cssUsedOutMsg = messaging.DeviceStatusMsg()
        self.magReferenceInMsg = messaging.MagneticFieldMsgReader()
        self.sunBodyInMsg = messaging.TAMSensorMsgReader()
        self.sunReferenceInMsg = messaging.TAMSensorMsgReader()
        self.earthBodyInMsg = messaging.TAMSensorMsgReader()
        self.earthReferenceInMsg = messaging.TAMSensorMsgReader()
        self.starValidInMsg = messaging.DeviceStatusMsgReader()
        self.sunValidInMsg = messaging.DeviceStatusMsgReader()
        self.imuValidInMsg = messaging.DeviceStatusMsgReader()
        self.attOutMsg = messaging.NavAttMsg()
        self.sourceModeOutMsg = messaging.DeviceStatusMsg()
        self.magUsedOutMsg = messaging.DeviceStatusMsg()
        self.bodyRateValidOutMsg = messaging.DeviceStatusMsg()
        # DCMs map body B into the respective sensor frames. The defaults are
        # identity and are overwritten from the actual official Basilisk models.
        self.combination = "automatic"
        self.starMountDcmCB = np.eye(3).tolist()
        self.imuMountDcmPB = np.eye(3).tolist()
        self.magMountDcmSB = np.eye(3).tolist()
        self._last_valid_omega_body = np.zeros(3, dtype=float)

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self._last_valid_omega_body = np.zeros(3, dtype=float)
        self.last_attitude = None
        if self.combination == "star":
            self._last_star_attitude = list(RigidBodyKinematics.EP2MRP(
                RigidBodyKinematics.C2EP(self.initial_attitude)
            ))
        if self.combination in ("imu_only", "star_imu"):
            self.propagated_attitude = self.initial_attitude.copy()
            self.previous_time = current_sim_nanos
        # Environment vectors first become available on the first dynamics tick.
        if self.combination in ("automatic", "star") and self.starValidInMsg().deviceStatus:
            self.UpdateState(current_sim_nanos)

    @staticmethod
    def _slerp_mrp(star_sigma: Sequence[float], coarse_sigma: Sequence[float], coarse_weight: float = 0.1) -> list[float]:
        q_star = np.asarray(RigidBodyKinematics.MRP2EP(list(star_sigma)), dtype=float).reshape(4)
        q_coarse = np.asarray(RigidBodyKinematics.MRP2EP(list(coarse_sigma)), dtype=float).reshape(4)
        if not np.all(np.isfinite(q_star)) or not np.all(np.isfinite(q_coarse)):
            raise ValueError("ADCS_FUSION_QUATERNION_NOT_FINITE")
        q_star /= max(float(np.linalg.norm(q_star)), 1.0e-15)
        q_coarse /= max(float(np.linalg.norm(q_coarse)), 1.0e-15)
        dot = float(np.dot(q_star, q_coarse))
        if dot < 0.0:
            q_coarse = -q_coarse
            dot = -dot
        dot = min(max(dot, -1.0), 1.0)
        weight = min(max(float(coarse_weight), 0.0), 1.0)
        if dot > 0.9995:
            quaternion = (1.0 - weight) * q_star + weight * q_coarse
        else:
            angle = math.acos(dot)
            denominator = math.sin(angle)
            quaternion = (
                math.sin((1.0 - weight) * angle) / denominator * q_star
                + math.sin(weight * angle) / denominator * q_coarse
            )
        quaternion /= max(float(np.linalg.norm(quaternion)), 1.0e-15)
        return list(RigidBodyKinematics.EP2MRP(quaternion.tolist()))

    def configure_vector_routing(self, magnetometers, mounts, nominal_mag, css_count, nominal_css):
        self.mag_route = SensorTelecommandRoute(len(magnetometers), nominal_mag)
        self.mag_sources = tuple(zip((msg.addSubscriber() for msg in magnetometers), mounts, strict=True))
        self.css_route = SensorTelecommandRoute(css_count, nominal_css)

    def routed_magnetic_field(self):
        fields = {}
        for i, (reader, mount) in enumerate(self.mag_sources):
            if self.mag_route.enabled & (1 << i) and reader.isWritten():
                field = mount.T @ np.asarray(reader().tam_S, dtype=float)
                if np.all(np.isfinite(field)) and np.linalg.norm(field) > 1e-12:
                    fields[i] = field
        used = self.mag_route.choose(fields)
        return (np.mean([fields[i] for i in used], axis=0) if used else np.zeros(3)), used

    def _css_update(self, sigma, reference):
        """One damped least-squares attitude update from individual CSS projections."""
        distance = np.linalg.norm(np.asarray(self.cssSunInMsg().PositionVector) - self.cssOrbitInMsg().r_BN_N)
        if distance < 1 or not self.shadowInMsg.isWritten():
            return sigma, 0
        flux = self.shadowInMsg().shadowFactor * (149597870700. / distance) ** 2
        if flux < 1e-6:
            return sigma, 0
        attitude = RigidBodyKinematics.MRP2C(sigma)
        sun = attitude @ reference
        select_dynamically = self.css_route is not None and (
            self.css_route.override or (
                bool(self.css_route.nominal) and any(
                    stage is not None and stage.reset_count and not stage.valid for stage in self.css_timing
                )
            )
        )
        candidates = {}
        for unit, sensor, reader in self.css_units:
            index = unit - 1
            if self.css_route is not None:
                if not self.css_route.enabled & (1 << index):
                    continue
                if not select_dynamically and index not in self.css_route.nominal:
                    continue
            if not reader.isWritten() or (self.css_timing and self.css_timing[index] is not None
                                          and not self.css_timing[index].valid):
                continue
            measured = reader().OutputData
            normal = np.asarray(sensor.nHat_B).reshape(3)
            cosine = float(normal @ sun)
            observed = (measured / sensor.scaleFactor - sensor.senBias) / flux
            if not (sensor.minOutput < measured < sensor.maxOutput and observed > 0
                    and cosine > max(0., math.cos(sensor.fov))):
                continue
            response, slope = cosine, 1.
            if sensor.kellyFactor > 0:
                exponent = cosine**2 / sensor.kellyFactor
                decay = math.exp(-exponent)
                response *= 1 - decay
                slope = 1 - decay + 2 * exponent * decay
            gradient = slope * np.cross(sun, normal)
            if np.linalg.norm(gradient) < 1e-7:
                continue
            candidates[index] = (gradient, observed - response)
        used = self.css_route.choose(candidates) if select_dynamically else list(candidates)
        if not used:
            return sigma, 0
        mask = sum(1 << index for index in used)
        jacobian, residuals = zip(*(candidates[index] for index in used), strict=True)
        # Unit-weight attitude prior constrains the unobserved rotation directions.
        h = np.asarray(jacobian)
        delta = np.linalg.solve(np.eye(3) + h.T @ h, h.T @ residuals)
        # PRV2C uses passive rotations; the Jacobian above uses an active increment.
        corrected = RigidBodyKinematics.PRV2C(-delta) @ attitude if np.linalg.norm(delta) > 1e-12 else attitude
        return RigidBodyKinematics.EP2MRP(RigidBodyKinematics.C2EP(corrected)), mask

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        star = self.starInMsg()
        mag = self.magInMsg()
        mag_reference = self.magReferenceInMsg()
        star_valid = bool(self.starValidInMsg().deviceStatus)
        sun_valid = bool(self.sunValidInMsg().deviceStatus)
        imu_valid = bool(self.imuValidInMsg.isWritten() and self.imuValidInMsg().deviceStatus)

        # StarTracker reports N->C (qInrtl2Case); dcm_CB maps B->C.
        # Therefore C_BN = C_BC * C_CN = dcm_CB.T * C_CN.
        quaternion = [float(x) for x in star.qInrtl2Case]
        quaternion_valid = (
            len(quaternion) == 4
            and all(math.isfinite(value) for value in quaternion)
            and sum(value * value for value in quaternion) > 1.0e-20
        )
        star_sigma: list[float] | None = None
        if star_valid and quaternion_valid:
            sigma_cn = list(RigidBodyKinematics.EP2MRP(quaternion))
            dcm_cn = np.asarray(RigidBodyKinematics.MRP2C(sigma_cn), dtype=float).reshape(3, 3)
            dcm_cb = np.asarray(self.starMountDcmCB, dtype=float).reshape(3, 3)
            dcm_bn = dcm_cb.T @ dcm_cn
            if np.all(np.isfinite(dcm_bn)):
                star_sigma = list(RigidBodyKinematics.EP2MRP(RigidBodyKinematics.C2EP(np.asarray(dcm_bn, dtype=float))))

        # IMUSensor.AngVelPlatform is expressed in platform frame P.
        # Basilisk 2.11.0 intentionally emits a zero payload on its first
        # UpdateState call while seeding its previous-state history. The
        # upstream injector tracks message write-time progression and marks
        # the first real sample; hold the last valid rate until then rather
        # than misrepresenting the startup zero as a physical measurement.
        dcm_pb = np.asarray(self.imuMountDcmPB, dtype=float).reshape(3, 3)
        imu_sample_valid = imu_valid
        if imu_sample_valid:
            imu = self.imuInMsg()
            omega_platform = np.asarray([float(x) for x in imu.AngVelPlatform], dtype=float)
            omega_body = dcm_pb.T @ omega_platform
            if not np.all(np.isfinite(omega_body)):
                raise ValueError("ADCS_IMU_BODY_RATE_NOT_FINITE")
            self._last_valid_omega_body = omega_body.copy()
        else:
            omega_body = self._last_valid_omega_body.copy()

        # Magnetometer.tam_S is expressed in sensor frame S; dcm_SB maps B->S.
        # The official magnetic field reference is expressed in inertial frame N.
        dcm_sb = np.asarray(self.magMountDcmSB, dtype=float).reshape(3, 3)
        mag_sensor = np.asarray([float(x) for x in mag.tam_S], dtype=float)
        mag_body = dcm_sb.T @ mag_sensor
        if self.second_mag is not None:
            mag_body = (mag_body + self.second_mag_mount.T @ self.second_mag.read().tam_S) * 0.5
        mag_units = self.mag_route.nominal if self.mag_route is not None else ()
        mag_resetting = any(stage is not None and stage.reset_count and not stage.valid for stage in self.mag_timing)
        if self.mag_route is not None and (self.mag_route.override or mag_resetting):
            mag_body, mag_units = self.routed_magnetic_field()
        mag_reference_n = [float(x) for x in mag_reference.magField_N]
        mag_norm = float(np.linalg.norm(mag_body))
        reference_norm = math.sqrt(sum(value * value for value in mag_reference_n))
        mag_valid = (
            np.all(np.isfinite(mag_body))
            and all(math.isfinite(value) for value in mag_reference_n)
            and mag_norm > 1.0e-12
            and reference_norm > 1.0e-12
        )

        sun_body = [float(x) for x in self.sunBodyInMsg().tam_S]
        sun_reference_n = [float(x) for x in self.sunReferenceInMsg().tam_S]
        earth_body = [float(x) for x in self.earthBodyInMsg().tam_S]
        earth_reference_n = [float(x) for x in self.earthReferenceInMsg().tam_S]

        # Prefer Sun + measured magnetic field. If the Sun vector is invalid,
        # use Earth-centre + magnetic field. Only fall back to Sun/Earth TRIAD
        # when the magnetic measurement or reference is unavailable.
        coarse_dcm = None
        magnetometer_used = False
        if mag_valid and sun_valid and self.combination != "earth_magnetic":
            coarse_dcm = _triad_dcm(sun_body, mag_body.tolist(), sun_reference_n, mag_reference_n)
            magnetometer_used = coarse_dcm is not None
        if coarse_dcm is None and mag_valid and self.combination != "sun_magnetic":
            coarse_dcm = _triad_dcm(earth_body, mag_body.tolist(), earth_reference_n, mag_reference_n)
            magnetometer_used = coarse_dcm is not None
        if coarse_dcm is None and sun_valid and self.combination in ("automatic", "vectors"):
            coarse_dcm = _triad_dcm(sun_body, earth_body, sun_reference_n, earth_reference_n)
            magnetometer_used = False

        coarse_sigma = (
            list(RigidBodyKinematics.EP2MRP(RigidBodyKinematics.C2EP(np.asarray(coarse_dcm, dtype=float))))
            if coarse_dcm is not None else None
        )
        inertial_mode = self.combination in ("imu_only", "star_imu")
        if self.combination == "imu_only":
            star_sigma = None
        if self.combination == "star" or inertial_mode:
            coarse_sigma = None
            magnetometer_used = False
        elif self.combination in ("vectors", "sun_magnetic", "earth_magnetic"):
            star_sigma = None
        if star_sigma is not None and coarse_sigma is not None:
            sigma = self._slerp_mrp(star_sigma, coarse_sigma, coarse_weight=0.1)
            source_mode = 3
        elif star_sigma is not None:
            sigma = star_sigma
            source_mode = 2
        elif coarse_sigma is not None:
            sigma = coarse_sigma
            source_mode = 1
        elif inertial_mode:
            dt = _seconds(current_sim_nanos - self.previous_time)
            source_mode = 6  # Hold the last estimate until a fresh IMU sample arrives.
            if imu_sample_valid and dt > 0:
                delta = omega_body * dt
                if np.linalg.norm(delta) > 1e-14:
                    self.propagated_attitude = RigidBodyKinematics.PRV2C(delta) @ self.propagated_attitude
                source_mode = 4 if self.combination == "imu_only" else 5
            sigma = RigidBodyKinematics.EP2MRP(RigidBodyKinematics.C2EP(self.propagated_attitude))
        elif self.combination == "star":
            sigma = self._last_star_attitude
            source_mode = 7
        elif self.mag_route is not None and (self.mag_route.override or mag_resetting) and self.last_attitude is not None:
            sigma = self.last_attitude
            source_mode = 8  # Operator excluded a required vector; hold the last valid attitude.
        else:
            # Never publish a fabricated identity attitude into the controller.
            # A missing/degenerate measurement pair is a hard runtime failure;
            # the caller must not seal this as a successful ADCS result.
            raise ValueError("ADCS_FUSION_NO_VALID_ATTITUDE")

        if inertial_mode:
            self.previous_time = current_sim_nanos
            if source_mode == 2:
                self.propagated_attitude = RigidBodyKinematics.MRP2C(sigma)
        css_mask = 0
        if self.css_units and source_mode not in (7, 8):
            sigma, css_mask = self._css_update(sigma, sun_reference_n)
        if source_mode not in (7, 8):
            self.last_attitude = list(sigma)
        if self.mag_route is not None:
            self.mag_route.publish(mag_units if magnetometer_used else (), current_sim_nanos, self.moduleID)
            field = messaging.TAMSensorMsgPayload(tam_S=mag_body.tolist())
            self.mag_used_field.write(field, current_sim_nanos, self.moduleID)
        if self.css_route is not None:
            self.css_route.publish((i for i in range(self.css_route.count) if css_mask & (1 << i)),
                                   current_sim_nanos, self.moduleID)
        if self.combination == "star" and source_mode == 2:
            self._last_star_attitude = sigma
        _write_status(self.cssUsedOutMsg, css_mask, current_sim_nanos, self.moduleID)
        payload = messaging.NavAttMsgPayload()
        payload.sigma_BN = sigma
        payload.omega_BN_B = [float(x) for x in omega_body]
        if css_mask:
            payload.vehSunPntBdy = list(RigidBodyKinematics.MRP2C(sigma) @ sun_reference_n)
        else:
            payload.vehSunPntBdy = sun_body if sun_valid else [0.0, 0.0, 0.0]
        payload.timeTag = _seconds(current_sim_nanos)
        self.attOutMsg.write(payload, current_sim_nanos, self.moduleID)
        _write_status(self.sourceModeOutMsg, source_mode, current_sim_nanos, self.moduleID)
        _write_status(self.magUsedOutMsg, 1 if magnetometer_used else 0, current_sim_nanos, self.moduleID)
        _write_status(self.bodyRateValidOutMsg, 1 if imu_sample_valid else 0, current_sim_nanos, self.moduleID)


class EarthHorizonSensor(sysModel.SysModel):
    """Publish the nadir/earth-centre direction in the spacecraft body frame.

    The project has no stock earth-sensor component. This ideal geometric
    measurement is derived from spacecraft position/attitude truth and is used
    as a coarse TRIAD reference when the Sun vector is unavailable. It is not
    an official Basilisk sensor and does not model optical horizon detection.
    """

    def __init__(self) -> None:
        super().__init__()
        self.ModelTag = "project_earth_horizon_sensor"
        self.stateInMsg = messaging.SCStatesMsgReader()
        self.directionOutMsg = messaging.TAMSensorMsg()
        self.referenceOutMsg = messaging.TAMSensorMsg()

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        state = self.stateInMsg()
        position = [float(value) for value in state.r_BN_N]
        radius = math.sqrt(sum(value * value for value in position))
        direction_n = [-value / radius for value in position] if radius > 0.0 else [0.0, 0.0, 0.0]
        dcm_bn = RigidBodyKinematics.MRP2C([float(value) for value in state.sigma_BN])
        direction_b = [
            sum(float(dcm_bn[row][column]) * direction_n[column] for column in range(3))
            for row in range(3)
        ]
        payload = messaging.TAMSensorMsgPayload()
        payload.tam_S = direction_b
        self.directionOutMsg.write(payload, current_sim_nanos, self.moduleID)
        reference = messaging.TAMSensorMsgPayload(); reference.tam_S = direction_n
        self.referenceOutMsg.write(reference, current_sim_nanos, self.moduleID)


class SunDirectionSensor(sysModel.SysModel):
    """Publish an ideal project-native Sun vector derived from ephemeris and SC truth.

    This is not the scalar CoarseSunSensor output and does not model CSS FOV,
    occultation, albedo, optical response or measurement noise.
    """

    def __init__(self) -> None:
        super().__init__()
        self.ModelTag = "project_sun_direction_sensor"
        self.stateInMsg = messaging.SCStatesMsgReader()
        self.sunInMsg = messaging.SpicePlanetStateMsgReader()
        self.bodyOutMsg = messaging.TAMSensorMsg()
        self.referenceOutMsg = messaging.TAMSensorMsg()

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        state = self.stateInMsg(); sun = self.sunInMsg()
        direction_n = _unit3([float(sun.PositionVector[i]) - float(state.r_BN_N[i]) for i in range(3)])
        dcm_bn = RigidBodyKinematics.MRP2C([float(value) for value in state.sigma_BN])
        direction_b = [sum(float(dcm_bn[row][column]) * direction_n[column] for column in range(3)) for row in range(3)]
        body = messaging.TAMSensorMsgPayload(); body.tam_S = direction_b
        reference = messaging.TAMSensorMsgPayload(); reference.tam_S = direction_n
        self.bodyOutMsg.write(body, current_sim_nanos, self.moduleID)
        self.referenceOutMsg.write(reference, current_sim_nanos, self.moduleID)


class SensorTelecommandRoute:
    """Select valid installed streams without changing model or calibration ownership."""

    def __init__(self, count, nominal):
        self.count = count
        self.nominal = tuple(unit - 1 for unit in nominal)
        self.enabled = (1 << count) - 1
        self.preferred = None
        self.override = False
        self.status = messaging.DeviceStatusMsg()

    def request(self, unit, action):
        index = unit - 1
        if not 0 <= index < self.count:
            raise ValueError("当前会话未装载此编号的敏感器")
        mask = 1 << index
        if action == "restore":
            self.enabled = (1 << self.count) - 1
            self.preferred = None
            self.override = False
            return
        if action == "prefer":
            if not self.enabled & mask:
                raise ValueError("请先启用该敏感器，再指定为主用")
            self.preferred = index
        elif action == "enable":
            self.enabled |= mask
        else:
            self.enabled &= ~mask
        self.override = True

    def choose(self, candidates):
        """Retain nominal fusion unless the operator selects a preferred stream."""
        if self.preferred is not None and self.preferred in candidates:
            return [self.preferred]
        if self.preferred is None:
            nominal = [index for index in self.nominal if index in candidates]
            if nominal:
                return nominal
        return list(candidates)[:1]

    @staticmethod
    def fault_mask(events, effect):
        mask = 0
        for event in events:
            if event.effect == effect:
                mask |= 1 << (event.parameters["unit"] - 1)
        return mask

    def publish(self, used, nanos, module_id, fault_mask=0):
        used_mask = sum(1 << index for index in used)
        preferred = 0 if self.preferred is None else self.preferred + 1
        # Keep operator state, actual inputs and temporary faults independent.
        status = self.enabled | (used_mask << 2) | (preferred << 4) | (fault_mask << 6)
        _write_status(self.status, status, nanos, module_id)


class StarTrackerFaultInjector(sysModel.SysModel):
    """Apply catalogued star-tracker failure signatures at the message boundary."""

    EFFECTS = {
        "adcs_star_tracker_signal_loss", "adcs_star_tracker_bias_drift",
        "adcs_star_tracker_accuracy_loss", "adcs_star_tracker_fov_obstruction",
        "adcs_star_tracker_stuck_at_last", "adcs_star_tracker_blinding",
        "adcs_star_tracker_dropout", "adcs_star_tracker_misalignment", "adcs_star_unit_dropout",
        "adcs_sensor_failure",
    }
    BLACKOUTS = {"adcs_star_tracker_signal_loss", "adcs_star_tracker_blinding", "adcs_star_tracker_dropout",
                 "adcs_star_tracker_fov_obstruction", "adcs_sensor_failure"}

    def __init__(self, events: Sequence[BSKEventSpec], *, seed: int = 0) -> None:
        super().__init__(); self.ModelTag = "project_star_tracker_fault_injector"
        self.events = tuple(event for event in events if event.effect in self.EFFECTS)
        self.starInMsg = messaging.STSensorMsgReader(); self.starOutMsg = messaging.STSensorMsg()
        self.spacecraftStateInMsg = messaging.SCStatesMsgReader()
        self.earth_occultation_half_angle_rad = 0.0
        self.second_half_angle_rad = None
        self.installed = True
        self.second_tracker = None
        self.primary_exposure = self.second_exposure = None
        self.second_to_first = np.eye(3)
        self.second_boresight_b = np.array([0., 0., 1.])
        self.boresight_b = np.array([0., 0., 1.])
        self.validOutMsg = messaging.DeviceStatusMsg(); self._last = [1.0, 0.0, 0.0, 0.0]
        self._rng = random.Random(int(seed) + 701)
        self.route = None

    def configure_routing(self, nominal, outputs, exposures, alignments, boresights, half_angles):
        self.route = SensorTelecommandRoute(len(outputs), nominal)
        self.route_sources = tuple(zip(outputs, exposures, alignments, boresights, half_angles, strict=True))

    def selected_quaternion(self, fault_mask=0):
        candidates = {}
        for index, (source, exposure, alignment, axis, fov) in enumerate(self.route_sources):
            if not (self.route.enabled & ~fault_mask) & (1 << index):
                continue
            if not (exposure.valid if exposure is not None else not self._earth_blocks_field(axis, fov)):
                continue
            quaternion = np.asarray(source.read().qInrtl2Case, dtype=float)
            if np.all(np.isfinite(quaternion)) and np.linalg.norm(quaternion) > 1e-10:
                candidates[index] = np.asarray(RigidBodyKinematics.C2EP(alignment @ RigidBodyKinematics.EP2C(quaternion)))
        used = self.route.choose(candidates)
        if not used:
            return [0.0] * 4, []
        first = candidates[used[0]]
        combined = sum((q if first @ q >= 0 else -q for q in (candidates[index] for index in used)))
        return (combined / np.linalg.norm(combined)).tolist(), used

    def _earth_blocks_field(self, boresight_b, half_angle=None) -> bool:
        if half_angle is None:
            half_angle = self.earth_occultation_half_angle_rad
        if half_angle == 0:
            return False
        if not self.spacecraftStateInMsg.isWritten():
            return True
        state = self.spacecraftStateInMsg()
        position = np.asarray(state.r_BN_N, dtype=float)
        distance = np.linalg.norm(position)
        earth_radius_m = 6371000.0
        if not math.isfinite(distance) or distance <= earth_radius_m:
            return True
        nadir_b = RigidBodyKinematics.MRP2C(state.sigma_BN) @ (-position / distance)
        separation = math.acos(float(np.clip(nadir_b @ boresight_b, -1, 1)))
        return separation + half_angle <= math.asin(earth_radius_m / distance)

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    def optical_blocked(self, nanos, boresight, half_fov):
        return self._earth_blocks_field(boresight, half_fov) or bool(_active(self.events, nanos, self.BLACKOUTS))

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        source = self.starInMsg(); quaternion = [float(value) for value in source.qInrtl2Case]
        visible = self.primary_exposure.valid if self.primary_exposure is not None else not self._earth_blocks_field(self.boresight_b)
        used = list(self.route.nominal[:1]) if visible and self.route is not None else []
        if self.second_tracker is not None:
            second = np.asarray(self.second_tracker.read().qInrtl2Case)
            second_visible = (self.second_exposure.valid if self.second_exposure is not None
                              else not self._earth_blocks_field(self.second_boresight_b, self.second_half_angle_rad))
            if second_visible and np.linalg.norm(second) > 0:
                # Express both inertial-to-case attitudes in the primary case frame.
                aligned = np.asarray(RigidBodyKinematics.C2EP(self.second_to_first @ RigidBodyKinematics.EP2C(second)))
                if visible:
                    first = np.asarray(quaternion)
                    aligned = first + (aligned if first @ aligned >= 0 else -aligned)
                quaternion = (aligned / np.linalg.norm(aligned)).tolist()
                visible = True
                if self.route is not None:
                    used.append(1)
        active = _active(self.events, current_sim_nanos)
        fault_mask = SensorTelecommandRoute.fault_mask(active, "adcs_star_unit_dropout")
        if self.route is not None and (fault_mask or self.route.override or any(
                exposure is not None and exposure.reset_count and not exposure.valid
                for _, exposure, *_ in self.route_sources)):
            quaternion, used = self.selected_quaternion(fault_mask)
            visible = bool(used)
        valid = True; stuck = False
        sigma = list(RigidBodyKinematics.EP2MRP(quaternion)) if any(abs(value) > 0.0 for value in quaternion) else [0.0, 0.0, 0.0]
        for event in active:
            effect = event.effect
            if effect in self.BLACKOUTS:
                valid = False
            elif effect == "adcs_star_tracker_stuck_at_last":
                stuck = True
            elif effect in {"adcs_star_tracker_bias_drift", "adcs_star_tracker_misalignment"}:
                bias_deg = _event_number(event, ("bias_deg", "misalignment_deg"), 0.05)
                axis = int(_event_number(event, ("axis",), 0.0)) % 3
                sigma[axis] += math.tan(math.radians(bias_deg) / 4.0)
            elif effect == "adcs_star_tracker_accuracy_loss":
                noise_arcsec = _event_number(event, ("noise_arcsec",), 30.0)
                sigma = [value + math.tan(math.radians(self._rng.gauss(0.0, noise_arcsec / 3600.0)) / 4.0) for value in sigma]
        if not self.installed or not visible:
            valid = stuck = False
        if stuck:
            quaternion = list(self._last)
        elif valid:
            quaternion = list(RigidBodyKinematics.MRP2EP(sigma)); self._last = list(quaternion)
        else:
            quaternion = [0.0, 0.0, 0.0, 0.0]
        payload = messaging.STSensorMsgPayload(); payload.qInrtl2Case = quaternion
        self.starOutMsg.write(payload, current_sim_nanos, self.moduleID)
        _write_status(self.validOutMsg, int(valid or stuck), current_sim_nanos, self.moduleID)
        if self.route is not None:
            self.route.publish(used if valid and not stuck else (), current_sim_nanos, self.moduleID, fault_mask)


class SunVectorFaultInjector(sysModel.SysModel):
    """Apply coarse Sun-sensor catalog signatures to the vector measurement."""

    EFFECTS = {
        "adcs_sun_sensor_signal_loss", "adcs_sun_sensor_bias_drift",
        "adcs_sun_sensor_noise_increase", "adcs_sun_sensor_saturation",
        "adcs_sun_sensor_eclipse_blindness", "adcs_sun_sensor_false_eclipse",
        "adcs_sun_sensor_cell_failure", "adcs_sun_sensor_contamination",
    }

    def __init__(self, events: Sequence[BSKEventSpec], *, seed: int = 0) -> None:
        super().__init__(); self.ModelTag = "project_sun_vector_fault_injector"
        self.events = tuple(event for event in events if event.effect in self.EFFECTS)
        self.vectorInMsg = messaging.TAMSensorMsgReader(); self.vectorOutMsg = messaging.TAMSensorMsg()
        self.validOutMsg = messaging.DeviceStatusMsg(); self._rng = random.Random(int(seed) + 1701)

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        vector = [float(value) for value in self.vectorInMsg().tam_S]; valid = True
        for event in _active(self.events, current_sim_nanos):
            effect = event.effect
            if effect in {"adcs_sun_sensor_signal_loss", "adcs_sun_sensor_eclipse_blindness", "adcs_sun_sensor_false_eclipse"}:
                valid = False; vector = [0.0, 0.0, 0.0]
            elif effect == "adcs_sun_sensor_cell_failure":
                vector = [0.45 * value for value in vector]
            elif effect == "adcs_sun_sensor_contamination":
                vector = [0.60 * value for value in vector]; vector[0] += math.sin(math.radians(0.5))
            elif effect == "adcs_sun_sensor_bias_drift":
                vector[0] += math.sin(math.radians(_event_number(event, ("bias_deg",), 0.5)))
            elif effect == "adcs_sun_sensor_noise_increase":
                sigma_deg = _event_number(event, ("noise_deg",), 0.5)
                vector = [value + self._rng.gauss(0.0, math.sin(math.radians(sigma_deg))) for value in vector]
            elif effect == "adcs_sun_sensor_saturation":
                level = _event_number(event, ("saturation_level",), 0.35)
                vector = [max(-level, min(level, value)) for value in vector]
        payload = messaging.TAMSensorMsgPayload(); payload.tam_S = vector
        self.vectorOutMsg.write(payload, current_sim_nanos, self.moduleID)
        _write_status(self.validOutMsg, int(valid), current_sim_nanos, self.moduleID)


class ImuBiasRandomWalk(sysModel.SysModel):
    """Drive seeded gyro/accelerometer bias random walks before official IMU updates.

    This is a project-owned Basilisk-scheduled SysModel. It updates the public
    official ImuSensor bias properties before ImuSensor.UpdateState, so the
    random-walk bias is included in the official measurement, delta-angle /
    delta-velocity integration, quantization and saturation stages.
    """

    def __init__(
        self,
        imu_sensor: Any,
        *,
        gyro_bias_rad_s: Sequence[float],
        accel_bias_m_s2: Sequence[float],
        gyro_random_walk_std_rad_s_sqrt_s: float = 0.0,
        accel_random_walk_std_m_s2_sqrt_s: float = 0.0,
        seed: int = 0,
    ) -> None:
        super().__init__()
        self.ModelTag = "project_imu_bias_random_walk"
        self.imu_sensor = imu_sensor
        self.base_gyro_bias = tuple(float(x) for x in gyro_bias_rad_s)
        self.base_accel_bias = tuple(float(x) for x in accel_bias_m_s2)
        if len(self.base_gyro_bias) != 3 or len(self.base_accel_bias) != 3:
            raise ValueError("NATIVE_IMU_BIAS_RANDOM_WALK_VECTOR_INVALID")
        if not all(math.isfinite(x) for x in (*self.base_gyro_bias, *self.base_accel_bias)):
            raise ValueError("NATIVE_IMU_BIAS_RANDOM_WALK_VECTOR_INVALID")
        values = (gyro_random_walk_std_rad_s_sqrt_s, accel_random_walk_std_m_s2_sqrt_s)
        limits = (0.01, 0.1)
        if any(type(value) not in (int, float) or not math.isfinite(value)
               or value < 0.0 or value > limit
               for value, limit in zip(values, limits, strict=True)):
            raise ValueError("NATIVE_IMU_BIAS_RANDOM_WALK_INVALID")
        self.gyro_random_walk_std_rad_s_sqrt_s = float(values[0])
        self.accel_random_walk_std_m_s2_sqrt_s = float(values[1])
        self.seed = int(seed)
        # Basilisk ImuSensor exposes one shared RNGSeed for its internal gyro
        # and accelerometer Gauss-Markov streams. These project-side bias walks
        # deliberately derive independent deterministic streams by channel.
        self._gyro_rng = random.Random((self.seed ^ 0x9E3779B9) & 0xFFFFFFFF)
        self._accel_rng = random.Random((self.seed ^ 0x85EBCA6B) & 0xFFFFFFFF)
        self._gyro_walk = [0.0, 0.0, 0.0]
        self._accel_walk = [0.0, 0.0, 0.0]
        self._last_time_ns: int | None = None
        self.biasWalkOutMsg = messaging.IMUSensorMsg()

    def _apply_bias(self, current_sim_nanos: int) -> None:
        self.imu_sensor.senRotBias = [
            self.base_gyro_bias[i] + self._gyro_walk[i] for i in range(3)
        ]
        self.imu_sensor.senTransBias = [
            self.base_accel_bias[i] + self._accel_walk[i] for i in range(3)
        ]
        payload = messaging.IMUSensorMsgPayload()
        payload.AngVelPlatform = list(self._gyro_walk)
        payload.AccelPlatform = list(self._accel_walk)
        self.biasWalkOutMsg.write(payload, current_sim_nanos, self.moduleID)

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self._gyro_rng = random.Random((self.seed ^ 0x9E3779B9) & 0xFFFFFFFF)
        self._accel_rng = random.Random((self.seed ^ 0x85EBCA6B) & 0xFFFFFFFF)
        self._gyro_walk = [0.0, 0.0, 0.0]
        self._accel_walk = [0.0, 0.0, 0.0]
        self._last_time_ns = int(current_sim_nanos)
        self._apply_bias(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        now_ns = int(current_sim_nanos)
        if self._last_time_ns is None:
            dt_s = 0.0
        else:
            elapsed_ns = now_ns - self._last_time_ns
            if elapsed_ns < 0:
                raise ValueError("NATIVE_IMU_BIAS_RANDOM_WALK_TIME_NOT_MONOTONIC")
            dt_s = float(elapsed_ns) * macros.NANO2SEC
        if dt_s > 0.0:
            root_dt = math.sqrt(dt_s)
            gyro_scale = self.gyro_random_walk_std_rad_s_sqrt_s * root_dt
            accel_scale = self.accel_random_walk_std_m_s2_sqrt_s * root_dt
            for axis in range(3):
                if gyro_scale > 0.0:
                    self._gyro_walk[axis] += self._gyro_rng.gauss(0.0, gyro_scale)
                if accel_scale > 0.0:
                    self._accel_walk[axis] += self._accel_rng.gauss(0.0, accel_scale)
        self._last_time_ns = now_ns
        self._apply_bias(current_sim_nanos)


class ImuFaultInjector(sysModel.SysModel):
    """Apply gyro bias/noise events before the estimator consumes the IMU message."""

    EFFECTS = {
        "gyro_bias_step", "gyro_noise_increase", "adcs_imu_signal_loss", "adcs_imu_unit_loss",
        "adcs_imu_gyro_bias_drift", "adcs_imu_accel_bias_drift",
        "adcs_imu_gyro_noise_increase", "adcs_imu_accel_noise_increase",
        "adcs_imu_stuck_at_zero", "adcs_imu_axis_dropout", "adcs_imu_noise_burst",
    }

    def __init__(self, events: Sequence[BSKEventSpec], *, seed: int = 0, base_noise_std_rad_s: float = 1.0e-5) -> None:
        super().__init__()
        self.second_imu = None
        self.primary_timing = None
        self.second_timing = None
        self.second_to_first = np.eye(3)
        self.ModelTag = "project_imu_fault_injector"
        self.events = tuple(event for event in events if event.effect in self.EFFECTS)
        self.seed = int(seed)
        self.base_noise_std_rad_s = max(float(base_noise_std_rad_s), 0.0)
        self.imuInMsg = messaging.IMUSensorMsgReader()
        self.imuOutMsg = messaging.IMUSensorMsg()
        self.biasOutMsg = messaging.IMUSensorMsg()
        self.noiseOutMsg = messaging.IMUSensorMsg()
        self.imuValidOutMsg = messaging.DeviceStatusMsg()
        self._first_imu_sample_time_ns: int | None = None
        self._last_imu_sample_time_ns: int | None = None
        self._rng = random.Random(self.seed)
        self.route = None

    def configure_routing(self, nominal, outputs, timing, transforms):
        self.route = SensorTelecommandRoute(len(outputs), nominal)
        readers = [source.addSubscriber() for source in outputs]
        self.route_sources = tuple(zip(readers, timing, transforms, strict=True))
        self.route_first_times = [None] * len(outputs)

    def routed_imu_sample(self, fault_mask=0):
        candidates = {}
        for index, (source, timing, transform) in enumerate(self.route_sources):
            if not source.isWritten():
                continue
            time = int(source.timeWritten())
            if self.route_first_times[index] is None:
                self.route_first_times[index] = time
            if not (self.route.enabled & ~fault_mask) & (1 << index):
                continue
            ready = timing.valid if timing is not None else time > self.route_first_times[index]
            if ready:
                candidates[index] = (source(), transform)
        if not fault_mask and not self.route.override and not any(timing is not None and timing.reset_count and not timing.valid
                                               for _, timing, _ in self.route_sources):
            return None, ()
        used = self.route.choose(candidates)
        output = messaging.IMUSensorMsgPayload()
        if used:
            for field in ("AngVelPlatform", "AccelPlatform", "DRFramePlatform", "DVFramePlatform"):
                vectors = [transform @ np.asarray(getattr(sensor, field)) for sensor, transform in
                           (candidates[index] for index in used)]
                setattr(output, field, np.mean(vectors, axis=0).tolist())
        return output, used

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self._rng = random.Random(self.seed)
        self._first_imu_sample_time_ns = None
        self._last_imu_sample_time_ns = None
        # Publish explicit startup payloads so downstream readers never have
        # to consume an uninitialised message during the first task reset.
        zero = messaging.IMUSensorMsgPayload()
        self.imuOutMsg.write(zero, current_sim_nanos, self.moduleID)
        self.biasOutMsg.write(zero, current_sim_nanos, self.moduleID)
        self.noiseOutMsg.write(zero, current_sim_nanos, self.moduleID)
        _write_status(self.imuValidOutMsg, 0, current_sim_nanos, self.moduleID)

    @staticmethod
    def _vector_deg_s(value: Any) -> list[float]:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            seq = list(value)[:3]
            while len(seq) < 3:
                seq.append(0.0)
            return [math.radians(float(x)) for x in seq]
        scalar = math.radians(float(value or 0.0))
        return [scalar, 0.0, 0.0]

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        # Basilisk 2.11.0 deliberately emits a zero payload on its first
        # UpdateState call while it seeds the previous-state history. Track
        # the upstream message write-time progression instead of guessing
        # from the value (zero angular rate is a valid physical measurement).
        source_written = bool(self.imuInMsg.isWritten())
        source = self.imuInMsg() if source_written else messaging.IMUSensorMsgPayload()
        if source_written and self.second_imu is not None and (self.second_timing is None or self.second_timing.valid):
            second = self.second_imu.read()
            # The first payload is shared with the numbered route and raw
            # recorder. Never overwrite that input with the two-unit mean.
            average = messaging.IMUSensorMsgPayload()
            for field in ("AngVelPlatform", "AccelPlatform", "DRFramePlatform", "DVFramePlatform"):
                setattr(average, field, ((np.asarray(getattr(source, field)) + self.second_to_first @ np.asarray(getattr(second, field))) * 0.5).tolist())
            source = average
        source_time_ns = int(self.imuInMsg.timeWritten()) if source_written else None
        imu_sample_ready = False
        if source_time_ns is not None:
            if self._first_imu_sample_time_ns is None:
                self._first_imu_sample_time_ns = source_time_ns
            elif (
                source_time_ns > self._first_imu_sample_time_ns
                and (self._last_imu_sample_time_ns is None or source_time_ns > self._last_imu_sample_time_ns)
            ):
                imu_sample_ready = True
            self._last_imu_sample_time_ns = source_time_ns
        if self.primary_timing is not None:
            imu_sample_ready = self.primary_timing.valid
        if self.second_timing is not None:
            imu_sample_ready = imu_sample_ready and self.second_timing.valid
        used = ()
        active = _active(self.events, current_sim_nanos)
        fault_mask = SensorTelecommandRoute.fault_mask(active, "adcs_imu_unit_loss")
        if self.route is not None:
            selected, used = self.routed_imu_sample(fault_mask)
            if selected is not None:
                source, imu_sample_ready = selected, bool(used)
            else:
                used = self.route.nominal
        bias = [0.0, 0.0, 0.0]
        accel_bias = [0.0, 0.0, 0.0]
        noise_scale = 1.0
        accel_noise_scale = 1.0
        zero_all = False; dropout_axis: int | None = None
        now_s = _seconds(current_sim_nanos)
        for event in active:
            if event.effect == "gyro_bias_step":
                step = self._vector_deg_s(event.parameters.get("bias_step_deg_s", 0.05))
                bias = [left + right for left, right in zip(bias, step)]
            elif event.effect in {"gyro_noise_increase", "adcs_imu_gyro_noise_increase", "adcs_imu_noise_burst"}:
                noise_scale = max(noise_scale, _event_number(event, ("noise_scale",), 5.0))
            elif event.effect == "adcs_imu_gyro_bias_drift":
                axis = int(_event_number(event, ("axis",), 0.0)) % 3
                bias[axis] += math.radians(_event_number(event, ("drift_deg_s2",), 0.001)) * max(0.0, now_s - event.start_s)
            elif event.effect == "adcs_imu_accel_bias_drift":
                axis = int(_event_number(event, ("axis",), 0.0)) % 3
                accel_bias[axis] += _event_number(event, ("bias_m_s2",), 0.02)
            elif event.effect == "adcs_imu_accel_noise_increase":
                accel_noise_scale = max(accel_noise_scale, _event_number(event, ("noise_scale",), 8.0))
            elif event.effect in {"adcs_imu_signal_loss", "adcs_imu_stuck_at_zero"}:
                zero_all = True
            elif event.effect == "adcs_imu_axis_dropout":
                dropout_axis = int(_event_number(event, ("axis",), 0.0)) % 3
        noise_std = self.base_noise_std_rad_s * noise_scale if noise_scale > 1.0 else 0.0
        noise = [self._rng.gauss(0.0, noise_std) for _ in range(3)] if noise_std > 0.0 else [0.0, 0.0, 0.0]
        measured = [float(source.AngVelPlatform[i]) + bias[i] + noise[i] for i in range(3)]
        accel_noise_std = 1.0e-3 * accel_noise_scale if accel_noise_scale > 1.0 else 0.0
        accel_noise = [self._rng.gauss(0.0, accel_noise_std) for _ in range(3)] if accel_noise_std > 0.0 else [0.0, 0.0, 0.0]
        measured_accel = [float(source.AccelPlatform[i]) + accel_bias[i] + accel_noise[i] for i in range(3)]
        if zero_all:
            measured = [0.0, 0.0, 0.0]; measured_accel = [0.0, 0.0, 0.0]
        if dropout_axis is not None:
            measured[dropout_axis] = 0.0; measured_accel[dropout_axis] = 0.0
        # A partially dropped or explicitly lost/stuck sensor is not a valid
        # full-vector rate measurement, even though a payload was written.
        imu_sample_valid = imu_sample_ready and not zero_all and dropout_axis is None

        output = messaging.IMUSensorMsgPayload()
        output.AngVelPlatform = measured
        output.AccelPlatform = measured_accel
        output.DRFramePlatform = [float(x) for x in source.DRFramePlatform]
        output.DVFramePlatform = [float(x) for x in source.DVFramePlatform]
        self.imuOutMsg.write(output, current_sim_nanos, self.moduleID)

        bias_payload = messaging.IMUSensorMsgPayload()
        bias_payload.AngVelPlatform = bias
        bias_payload.AccelPlatform = accel_bias
        self.biasOutMsg.write(bias_payload, current_sim_nanos, self.moduleID)
        noise_payload = messaging.IMUSensorMsgPayload()
        noise_payload.AngVelPlatform = noise
        noise_payload.AccelPlatform = accel_noise
        self.noiseOutMsg.write(noise_payload, current_sim_nanos, self.moduleID)
        _write_status(self.imuValidOutMsg, int(imu_sample_valid), current_sim_nanos, self.moduleID)
        if self.route is not None:
            self.route.publish(used if imu_sample_valid else (), current_sim_nanos, self.moduleID, fault_mask)


class ReactionWheelSpeedFaultInjector(sysModel.SysModel):
    """Inject tachometer bias without changing physical wheel speed."""

    EFFECTS = {"adcs_rw_speed_sensor_fault"}

    def __init__(self, events: Sequence[BSKEventSpec], *, wheel_count: int) -> None:
        super().__init__(); self.ModelTag = "project_rw_speed_fault_injector"
        self.events = tuple(event for event in events if event.effect in self.EFFECTS)
        self.wheel_count = int(wheel_count); self.speedInMsg = messaging.RWSpeedMsgReader(); self.speedOutMsg = messaging.RWSpeedMsg()

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        source = self.speedInMsg(); speeds = list(source.wheelSpeeds)
        for event in _active(self.events, current_sim_nanos):
            index = _wheel_index(event, self.wheel_count)
            speeds[index] += _event_number(event, ("speed_bias_rad_s",), 25.0)
        payload = messaging.RWSpeedMsgPayload(); payload.wheelSpeeds = speeds
        self.speedOutMsg.write(payload, current_sim_nanos, self.moduleID)


class ReactionWheelCommandFaultManager(sysModel.SysModel):
    """Modify wheel torque commands before they reach the wheel dynamics."""

    EFFECTS = {
        "rw_jamming", "adcs_rw_jamming", "rw_motor_failure", "adcs_rw_motor_failure",
        "rw_friction_degradation", "adcs_rw_torque_authority_loss", "reaction_wheel_speed_limit", "adcs_reaction_wheel_speed_limit",
        "adcs_actuator_failure", "adcs_control_loop_failure",
    }

    def __init__(
        self, events: Sequence[BSKEventSpec], *, wheel_count: int = 3,
        max_torque_nm: float = 0.2,
        wheel_max_torques_nm: Sequence[float] | None = None,
        motor_current_limit_a: float = 10.0,
        motor_torque_constant_nm_per_a: float = 0.02,
        wheel_current_limits_a: Sequence[float] | None = None,
        wheel_torque_constants_nm_per_a: Sequence[float] | None = None,
        command_deadband_nm: float = 0.0,
        motor_response_time_constant_s: float = 0.0,
    ) -> None:
        super().__init__()
        self.ModelTag = "project_rw_command_fault_manager"
        self.events = tuple(event for event in events if event.effect in self.EFFECTS)
        self.wheel_count = int(wheel_count)
        self.max_torque_nm = abs(float(max_torque_nm))
        limits = (tuple(float(value) for value in wheel_max_torques_nm)
                  if wheel_max_torques_nm is not None
                  else (self.max_torque_nm,) * self.wheel_count)
        if len(limits) != self.wheel_count or any(
            not math.isfinite(value) or not 0.0 < value <= 0.2 for value in limits
        ):
            raise ValueError("NATIVE_RW_PER_WHEEL_TORQUE_LIMIT_INVALID")
        self.wheel_max_torques_nm = limits
        if (type(motor_current_limit_a) not in (int, float)
                or type(motor_torque_constant_nm_per_a) not in (int, float)):
            raise ValueError("NATIVE_RW_ELECTRICAL_LIMIT_INVALID")
        self.motor_current_limit_a = float(motor_current_limit_a)
        self.motor_torque_constant_nm_per_a = float(motor_torque_constant_nm_per_a)
        if (not math.isfinite(self.motor_current_limit_a)
                or not 0. <= self.motor_current_limit_a <= 20.
                or not math.isfinite(self.motor_torque_constant_nm_per_a)
                or not 0. < self.motor_torque_constant_nm_per_a <= .2):
            raise ValueError("NATIVE_RW_ELECTRICAL_LIMIT_INVALID")
        # Each wheel has independent *driver* electrical parameters. Missing
        # overrides inherit the historical shared Imax/Kt. No electrical
        # model is attributed to upstream Honeywell RW internals: these caps
        # are enforced by this real Basilisk-scheduled command-path SysModel.
        currents = (tuple(wheel_current_limits_a) if wheel_current_limits_a is not None
                    else (self.motor_current_limit_a,) * self.wheel_count)
        constants = (tuple(wheel_torque_constants_nm_per_a) if wheel_torque_constants_nm_per_a is not None
                     else (self.motor_torque_constant_nm_per_a,) * self.wheel_count)
        if len(currents) != self.wheel_count or len(constants) != self.wheel_count:
            raise ValueError("NATIVE_RW_PER_WHEEL_ELECTRICAL_COUNT_INVALID")
        for current, kt in zip(currents, constants):
            if (type(current) not in (int, float) or type(kt) not in (int, float)
                    or not math.isfinite(current) or not math.isfinite(kt)
                    or not 0. <= current <= 20. or not 0. < kt <= .2):
                raise ValueError("NATIVE_RW_PER_WHEEL_ELECTRICAL_INVALID")
        self.wheel_current_limits_a = tuple(float(x) for x in currents)
        self.wheel_torque_constants_nm_per_a = tuple(float(x) for x in constants)
        self.motor_electrical_max_torque_nm = self.motor_current_limit_a * self.motor_torque_constant_nm_per_a
        self.effective_nominal_max_torques_nm = tuple(
            min(hardware_max, current * kt)
            for hardware_max, current, kt in zip(
                limits, self.wheel_current_limits_a, self.wheel_torque_constants_nm_per_a
            )
        )
        # Optional project-driver dead zone, scheduled upstream of the official
        # Basilisk ReactionWheelStateEffector. Zero preserves the old path.
        if (type(command_deadband_nm) not in (int, float)
                or not math.isfinite(command_deadband_nm)
                or not 0.0 <= command_deadband_nm <= 0.2):
            raise ValueError("NATIVE_RW_COMMAND_DEADBAND_INVALID")
        self.command_deadband_nm = float(command_deadband_nm)
        # Optional project-owned first-order motor-drive response lag. This is
        # a command-path engineering model, not an OEM/Honeywell motor model.
        if (type(motor_response_time_constant_s) not in (int, float)
                or not math.isfinite(motor_response_time_constant_s)
                or not 0.0 <= motor_response_time_constant_s <= 5.0):
            raise ValueError("NATIVE_RW_RESPONSE_TIME_CONSTANT_INVALID")
        self.motor_response_time_constant_s = float(motor_response_time_constant_s)
        self._lagged_drive_torque_nm = [0.0] * self.wheel_count
        self.drive_limits_nm = list(self.effective_nominal_max_torques_nm)
        self.operating_speed_limits = [None] * self.wheel_count
        self._last_update_nanos: int | None = None
        self.commandInMsg = messaging.ArrayMotorTorqueMsgReader()
        self.powerPermitInMsg = messaging.DeviceStatusMsgReader()
        self.speedInMsg = messaging.RWSpeedMsgReader()
        self.commandOutMsg = messaging.ArrayMotorTorqueMsg()
        self.dragOutMsg = messaging.ArrayMotorTorqueMsg()
        self.torqueLimitOutMsg = messaging.ArrayMotorTorqueMsg()
        self.speedLimitOutMsg = messaging.RWSpeedMsg()
        self.operatingLimitOutMsg = messaging.RWSpeedMsg()
        self.operatingMomentumOutMsg = messaging.RWSpeedMsg()

    def set_drive_limit(self, index, limit):
        nominal = self.effective_nominal_max_torques_nm[index]
        if limit is not None and not 0.0 <= limit <= nominal:
            raise ValueError(f"反作用轮 {index + 1} 驱动力矩上限须在 0～{nominal:g} N·m 范围内")
        self.drive_limits_nm[index] = nominal if limit is None else limit

    def configure_operating_limits(self, wheels, step_s):
        self.operating_wheels = tuple((float(wheel.Js), float(wheel.Omega_max)) for wheel in wheels)
        self.operating_step_s = step_s

    def set_operating_limit(self, index, mode, limit):
        inertia, nominal_speed = self.operating_wheels[index]
        if mode == "restore":
            self.operating_speed_limits[index] = None
            return
        maximum = nominal_speed * inertia if mode == "momentum" else nominal_speed
        unit = "N·m·s" if mode == "momentum" else "rad/s"
        if not 0.0 < limit <= maximum:
            raise ValueError(f"反作用轮 {index + 1} 上限须大于 0 且不超过 {maximum:g} {unit}")
        self.operating_speed_limits[index] = limit / inertia if mode == "momentum" else limit

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self._lagged_drive_torque_nm = [0.0] * self.wheel_count
        self._last_update_nanos = None
        self.UpdateState(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        command_payload = self.commandInMsg()
        speed_payload = self.speedInMsg()
        source = list(command_payload.motorTorque)
        output = list(source)
        if self.command_deadband_nm > 0.0:
            # Compare the *nominal hardware/electrical bounded* motor drive.
            # Do not suppress jam/overspeed brake events: they run afterwards.
            for index in range(min(self.wheel_count, len(output))):
                limit = self.drive_limits_nm[index]
                bounded = max(-limit, min(limit, float(output[index])))
                if abs(bounded) <= self.command_deadband_nm:
                    output[index] = 0.0
        # Exact discrete first-order response under a zero-order-held drive
        # command: T[k] = T[k-1] + (1-exp(-dt/tau)) * (u[k]-T[k-1]).
        # dt comes from the actual Basilisk scheduler timestamp, not a guessed
        # task period. tau=0 deliberately bypasses the filter to preserve the
        # historical command path exactly. Fault brakes below are explicit
        # overrides and therefore do not inherit normal motor-drive lag.
        now_nanos = int(current_sim_nanos)
        if self.motor_response_time_constant_s == 0.0:
            for index in range(min(self.wheel_count, len(output))):
                self._lagged_drive_torque_nm[index] = float(output[index])
            self._last_update_nanos = now_nanos
        else:
            if self._last_update_nanos is None:
                dt_s = 0.0
            else:
                elapsed_nanos = now_nanos - self._last_update_nanos
                if elapsed_nanos < 0:
                    raise ValueError("NATIVE_RW_RESPONSE_TIME_NOT_MONOTONIC")
                dt_s = float(elapsed_nanos) * macros.NANO2SEC
            alpha = (-math.expm1(-dt_s / self.motor_response_time_constant_s)
                     if dt_s > 0.0 else 0.0)
            for index in range(min(self.wheel_count, len(output))):
                previous = self._lagged_drive_torque_nm[index]
                # Current/u_max authority is the motor-drive target limit; do
                # not let an over-limit FSW request wind up hidden lag state.
                drive_limit = self.drive_limits_nm[index]
                target = max(-drive_limit, min(drive_limit, float(output[index])))
                state = previous + alpha * (target - previous)
                self._lagged_drive_torque_nm[index] = state
                output[index] = state
            self._last_update_nanos = now_nanos
        drag = [0.0] * len(output)
        # Available drive authority and the actual output-command clamp differ
        # for a jam: the wheel has zero drive authority but can still receive a
        # bounded mechanical braking torque from the project fault model.
        torque_limits = [self.max_torque_nm] * len(output)
        command_limits = [self.max_torque_nm] * len(output)
        for index in range(min(self.wheel_count, len(output))):
            torque_limits[index] = self.drive_limits_nm[index]
            command_limits[index] = self.drive_limits_nm[index]
        speed_limits = [0.0] * len(list(speed_payload.wheelSpeeds))
        speeds = list(speed_payload.wheelSpeeds)

        if self.powerPermitInMsg.isLinked() and not self.powerPermitInMsg().deviceStatus:
            # Drop electrical drive and its lag state. Separate mechanical
            # braking or friction events below can still act on a coasting rotor.
            for index in range(self.wheel_count):
                output[index] = 0.
                self._lagged_drive_torque_nm[index] = 0.
                torque_limits[index] = 0.

        for event in _active(self.events, current_sim_nanos):
            index = _wheel_index(event, self.wheel_count)
            if event.effect == "adcs_rw_motor_failure":
                # Whole/unified ADCS motor failure is a binary open torque path.
                # Partial authority is a separate degradation effect with its own
                # explicit torque_scale contract; do not let legacy parameters turn
                # a binary fault into a partial loss.
                scale = 0.0
                output[index] = 0.0
                self._lagged_drive_torque_nm[index] = 0.0
                torque_limits[index] = 0.0
                command_limits[index] = 0.0
            elif event.effect == "rw_motor_failure":
                # Retain the legacy generic alias for older TaskSpecs.
                scale = max(0.0, min(_event_number(event, ("torque_scale", "remaining_torque_ratio"), 0.0), 1.0))
                output[index] *= scale
                self._lagged_drive_torque_nm[index] *= scale
                torque_limits[index] = self.drive_limits_nm[index] * scale
                command_limits[index] = torque_limits[index]
            elif event.effect == "adcs_actuator_failure":
                output[index] = 0.0
                self._lagged_drive_torque_nm[index] = 0.0
                torque_limits[index] = 0.0
                command_limits[index] = 0.0
            elif event.effect == "adcs_control_loop_failure":
                scale = max(0.0, min(_event_number(event, ("command_scale",), 0.0), 1.0))
                for wheel_index in range(self.wheel_count):
                    output[wheel_index] *= scale
                    self._lagged_drive_torque_nm[wheel_index] *= scale
            elif event.effect == "adcs_rw_torque_authority_loss":
                scale = max(0.0, min(_event_number(event, ("torque_scale", "remaining_torque_ratio"), 0.5), 1.0))
                output[index] *= scale
                self._lagged_drive_torque_nm[index] *= scale
                torque_limits[index] = self.drive_limits_nm[index] * scale
                command_limits[index] = torque_limits[index]
            elif event.effect == "rw_friction_degradation":
                coefficient = max(_event_number(event, ("drag_nms",), 0.01), 0.0)
                drag[index] = coefficient
                output[index] -= coefficient * float(speeds[index])
            elif event.effect in {"reaction_wheel_speed_limit", "adcs_reaction_wheel_speed_limit"}:
                limit = max(_event_number(event, ("max_speed_rad_s",), 50.0), 0.0)
                speed_limits[index] = limit
                speed = float(speeds[index])
                if abs(speed) >= limit:
                    gain = max(_event_number(event, ("overspeed_brake_gain_nms",), 0.02), 0.0)
                    brake = min(self.effective_nominal_max_torques_nm[index], gain * max(0.0, abs(speed) - limit))
                    output[index] = -math.copysign(brake, speed)
                    self._lagged_drive_torque_nm[index] = 0.0
            elif event.effect in {"rw_jamming", "adcs_rw_jamming"}:
                brake = min(max(_event_number(event, ("brake_torque_nm",), self.effective_nominal_max_torques_nm[index]), 0.0), self.effective_nominal_max_torques_nm[index])
                tolerance = max(_event_number(event, ("lock_tolerance_rad_s",), 0.25), 0.0)
                speed = float(speeds[index])
                output[index] = -math.copysign(brake, speed) if abs(speed) > tolerance else 0.0
                self._lagged_drive_torque_nm[index] = 0.0
                torque_limits[index] = 0.0

        for index in range(len(output)):
            # This is the actual torque sent to official RW dynamics. Partial
            # authority loss and motor failure must constrain the actuator
            # command itself, not merely the parallel telemetry limit. A jam
            # retains its separate bounded braking command while reporting
            # zero available drive authority.
            limit = max(0.0, float(command_limits[index]))
            output[index] = max(-limit, min(limit, float(output[index])))

        bounds = [0.0] * len(speeds)
        momentum = [0.0] * len(speeds)
        for index, (inertia, nominal) in enumerate(getattr(self, "operating_wheels", ())):
            speed = float(speeds[index])
            momentum[index] = inertia * speed
            cap = self.operating_speed_limits[index]
            bounds[index] = nominal if cap is None else cap
            if cap is not None:
                # Restrict only existing motor commands. Do not generate braking
                # authority when the wheel set is passive or the drive is off.
                gain = inertia / self.operating_step_s
                low = min(0.0, gain * (-cap - speed))
                high = max(0.0, gain * (cap - speed))
                output[index] = max(low, min(high, output[index]))
        limit_status = messaging.RWSpeedMsgPayload()
        limit_status.wheelSpeeds = bounds
        self.operatingLimitOutMsg.write(limit_status, current_sim_nanos, self.moduleID)
        momentum_status = messaging.RWSpeedMsgPayload()
        momentum_status.wheelSpeeds = momentum
        self.operatingMomentumOutMsg.write(momentum_status, current_sim_nanos, self.moduleID)

        out_payload = messaging.ArrayMotorTorqueMsgPayload()
        out_payload.motorTorque = output
        self.commandOutMsg.write(out_payload, current_sim_nanos, self.moduleID)
        drag_payload = messaging.ArrayMotorTorqueMsgPayload()
        drag_payload.motorTorque = drag
        self.dragOutMsg.write(drag_payload, current_sim_nanos, self.moduleID)
        torque_payload = messaging.ArrayMotorTorqueMsgPayload()
        torque_payload.motorTorque = torque_limits
        self.torqueLimitOutMsg.write(torque_payload, current_sim_nanos, self.moduleID)
        speed_payload_out = messaging.RWSpeedMsgPayload()
        speed_payload_out.wheelSpeeds = speed_limits
        self.speedLimitOutMsg.write(speed_payload_out, current_sim_nanos, self.moduleID)


class PowerDataModeGate(sysModel.SysModel):
    """Runtime payload/downlink gate driven by battery, ADCS and events."""

    def __init__(
        self,
        *,
        min_soc: float = 0.20,
        max_pointing_error_deg: float = 20.0,
        comm_max_pointing_error_deg: float | None = None,
        events: Sequence[BSKEventSpec] = (),
    ) -> None:
        super().__init__()
        self.ModelTag = "project_power_data_mode_gate"
        self.batteryInMsg = messaging.PowerStorageStatusMsgReader()
        self.guidInMsg = messaging.AttGuidMsgReader()
        self.min_soc = float(min_soc)
        self.max_pointing_error_deg = float(max_pointing_error_deg)
        self.comm_max_pointing_error_deg = float(comm_max_pointing_error_deg if comm_max_pointing_error_deg is not None else max_pointing_error_deg)
        self.events = tuple(events)
        self.payloadCmdOutMsg = messaging.DeviceCmdMsg()
        self.downlinkCmdOutMsg = messaging.DeviceCmdMsg()
        self.payloadStatusOutMsg = messaging.DeviceStatusMsg()
        self.downlinkStatusOutMsg = messaging.DeviceStatusMsg()
        self.mission_mode_code = 0
        self.modeCodeOutMsg = messaging.DeviceStatusMsg()
        self.safeModeStatusOutMsg = messaging.DeviceStatusMsg()
        self.safeReasonOutMsg = messaging.DeviceStatusMsg()
        self.payloadPowerPermitInMsg = messaging.DeviceStatusMsgReader()
        self.commPowerPermitInMsg = messaging.DeviceStatusMsgReader()
        self.thermalStatusInMsg = messaging.DeviceStatusMsgReader()
        self._has_payload_power_permit = False
        self._has_comm_power_permit = False
        self._has_thermal_status = False

    def subscribe_power_permits(self, *, payload_status_msg: object | None = None, comm_status_msg: object | None = None) -> None:
        if payload_status_msg is not None:
            self.payloadPowerPermitInMsg.subscribeTo(payload_status_msg)
            self._has_payload_power_permit = True
        if comm_status_msg is not None:
            self.commPowerPermitInMsg.subscribeTo(comm_status_msg)
            self._has_comm_power_permit = True

    def subscribe_thermal_status(self, thermal_status_msg: object | None) -> None:
        if thermal_status_msg is not None:
            self.thermalStatusInMsg.subscribeTo(thermal_status_msg)
            self._has_thermal_status = True

    @staticmethod
    def _permit(reader: object, linked: bool) -> bool:
        if not linked:
            return True
        try:
            return bool(reader().deviceStatus)
        except Exception:
            return False

    @staticmethod
    def _pointing_error_deg(sigma_br: object) -> float:
        sigma_norm = math.sqrt(sum(float(x) ** 2 for x in list(sigma_br)[:3]))
        return 4.0 * math.degrees(math.atan(sigma_norm))

    @staticmethod
    def _write_command(msg: object, enabled: int, nanos: int, module_id: int) -> None:
        payload = messaging.DeviceCmdMsgPayload()
        payload.deviceCmd = int(enabled)
        msg.write(payload, nanos, module_id)

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        battery = self.batteryInMsg()
        guidance = self.guidInMsg()
        capacity = max(float(battery.storageCapacity), 1.0e-12)
        soc = float(battery.storageLevel) / capacity
        pointing_error_deg = self._pointing_error_deg(guidance.sigma_BR)
        active = _active(self.events, current_sim_nanos)
        threshold = self.min_soc
        for event in active:
            if event.effect == "power_safe_mode_threshold":
                threshold = max(threshold, _event_number(event, ("soc_threshold", "min_soc", "threshold"), self.min_soc))
        payload_forced_off = any(event.effect == "payload_instrument_off" for event in active)
        downlink_forced_off = any(event.effect == "comm_data_downlink_link_loss" for event in active)
        thermal_safe = self._permit(self.thermalStatusInMsg, self._has_thermal_status)
        _write_status(self.modeCodeOutMsg, self.mission_mode_code, current_sim_nanos, self.moduleID)
        safe_mode = int(self.mission_mode_code == 3 or soc < threshold or not thermal_safe)
        reasons = int(self.mission_mode_code == 3) | (int(soc < threshold) << 1) | (int(not thermal_safe) << 2)
        _write_status(self.safeReasonOutMsg, reasons, current_sim_nanos, self.moduleID)
        payload_power_permit = self._permit(self.payloadPowerPermitInMsg, self._has_payload_power_permit)
        comm_power_permit = self._permit(self.commPowerPermitInMsg, self._has_comm_power_permit)
        payload_enabled = int(not payload_forced_off and not safe_mode and payload_power_permit and pointing_error_deg <= self.max_pointing_error_deg)
        downlink_enabled = int(not downlink_forced_off and not safe_mode and comm_power_permit and pointing_error_deg <= self.comm_max_pointing_error_deg)
        self._write_command(self.payloadCmdOutMsg, payload_enabled, current_sim_nanos, self.moduleID)
        self._write_command(self.downlinkCmdOutMsg, downlink_enabled, current_sim_nanos, self.moduleID)
        _write_status(self.payloadStatusOutMsg, payload_enabled, current_sim_nanos, self.moduleID)
        _write_status(self.downlinkStatusOutMsg, downlink_enabled, current_sim_nanos, self.moduleID)
        _write_status(self.safeModeStatusOutMsg, safe_mode, current_sim_nanos, self.moduleID)


class StorageBalanceObserver(sysModel.SysModel):
    """Observe the native single-partition store after its two input nodes update."""

    counters = ("steps", "offered_bits", "admitted_bits", "withdrawn_bits", "max_error_bits")

    def __init__(self, instrument, downlink, storage):
        super().__init__()
        self.instrument = messaging.DataNodeUsageMsgReader()
        self.downlink = messaging.DataNodeUsageMsgReader()
        self.storage = messaging.DataStorageStatusMsgReader()
        self.instrument.subscribeTo(instrument)
        self.downlink.subscribeTo(downlink)
        self.storage.subscribeTo(storage)
        self.Reset(0)

    def Reset(self, current_sim_nanos):
        self.previous_time = None
        self.valid = True
        self.predicted_bits = 0
        for name in self.counters:
            setattr(self, name, 0)

    def recorder(self, period):
        return self.logger((*self.counters, "valid"), period)

    def UpdateState(self, current_sim_nanos):
        now = _seconds(current_sim_nanos)
        if not self.valid:
            return
        if not all(reader.isWritten() and reader.timeWritten() == current_sim_nanos
                   for reader in (self.instrument, self.downlink, self.storage)):
            self.valid = False
            return
        status = self.storage()
        source_rate = self.instrument().baudRate
        drain_rate = self.downlink().baudRate
        if not (math.isfinite(source_rate) and math.isfinite(drain_rate) and source_rate >= 0 >= drain_rate):
            self.valid = False
            return
        if self.previous_time is None:
            self.predicted_bits = int(status.storageLevel)
        else:
            dt = now - self.previous_time
            offered = math.floor(source_rate * dt + 0.5)
            requested = math.floor(-drain_rate * dt + 0.5)
            # SimpleStorageUnit rejects a positive write that reaches capacity.
            admitted = offered if self.predicted_bits + offered < status.storageCapacity else 0
            withdrawn = min(self.predicted_bits + admitted, requested)
            self.predicted_bits += admitted - withdrawn
            self.offered_bits += offered
            self.admitted_bits += admitted
            self.withdrawn_bits += withdrawn
            self.steps += 1
            self.max_error_bits = max(self.max_error_bits, abs(status.storageLevel - self.predicted_bits))
        self.previous_time = now


class NativeRfDownlinkGate(sysModel.SysModel):
    """Gate a native LinkBudget message by access, pointing, thermal and PDU permits.

    It can replace the transmit antenna response on the native link budget
    before checking margin and modulation. An ineligible link publishes zero CNR.
    """

    TRANSMITTER_MODES = ("auto", "on", "off")

    def __init__(self, *, max_pointing_error_deg: float = 20.0, margin_threshold=None,
                 modcod_settings=None, startup_delay_s=None, misc_loss_db: float = 0.0) -> None:
        super().__init__()
        from components.link_budget.margin import LinkMargin
        from components.transmitter.modcod import ModcodController
        from components.transmitter.startup import TransmitterStartup
        self.ModelTag = "project_native_rf_downlink_gate"
        self.max_pointing_error_deg = float(max_pointing_error_deg)
        self.installed_margin_threshold = margin_threshold or LinkMargin(None, 0.0)
        self.margin_threshold = self.installed_margin_threshold
        self.threshold_override = False
        self.rate_request = None
        self.write_rate = None
        self.antenna_power_ratio = None
        self.remote_rf_power_ratio = 1.0
        self.misc_loss_power_ratio = 10.0 ** (-max(-300.0, min(300.0, misc_loss_db)) / 10.0)
        self.modcod = ModcodController(modcod_settings, self.margin_threshold) if modcod_settings else None
        self.modcod_profile = 0
        self.modcod_rate_bps = 0.0
        self.modcod_requested_profile = self.modcod.requested_profile if self.modcod else -1
        self.startup = TransmitterStartup(startup_delay_s) if startup_delay_s is not None else None
        self.transmitter_mode = "auto"
        self.startup_requested = self.startup_powered = self.startup_ready = False
        self.startup_elapsed_s = 0.0
        self.predicted_ebn0_db = self.margin_db = math.nan
        self.margin_ok = self.link_active = False
        self.accessInMsg = messaging.AccessMsgReader()
        self.linkBudgetInMsg = messaging.LinkBudgetMsgReader()
        self.guidInMsg = messaging.AttGuidMsgReader()
        self.commandPermitInMsg = messaging.DeviceStatusMsgReader()
        self.thermalStatusInMsg = messaging.DeviceStatusMsgReader()
        self.transmitterRequestInMsg = messaging.DeviceCmdMsgReader()
        self.transmitterPowerInMsg = messaging.DeviceStatusMsgReader()
        self.linkBudgetOutMsg = messaging.LinkBudgetMsg()
        self.trace: list[dict[str, Any]] = []
        self.read_errors: list[str] = []

    def set_link_margin(self, threshold=None) -> None:
        self.threshold_override = threshold is not None
        self.margin_threshold = threshold if self.threshold_override else self.installed_margin_threshold
        if self.modcod is not None:
            self.modcod.link_threshold = self.margin_threshold

    @property
    def required_ebn0_db(self):
        required = self.margin_threshold.required_ebn0_db
        return math.nan if required is None else required

    @property
    def minimum_margin_db(self):
        return self.margin_threshold.minimum_margin_db

    def set_transmitter_mode(self, mode: str) -> None:
        if mode not in self.TRANSMITTER_MODES:
            raise ValueError("发射机控制模式无效")
        self.transmitter_mode = mode

    @property
    def transmitter_mode_code(self):
        return self.TRANSMITTER_MODES.index(self.transmitter_mode)

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.trace.clear()
        self.read_errors.clear()
        if self.modcod:
            self.modcod.current = 0
        if self.startup:
            self.startup.reset()
        self.UpdateState(current_sim_nanos)

    def recorder(self, period):
        from components.transmitter.modcod import MODCOD_QUANTITIES
        from components.transmitter.startup import STARTUP_QUANTITIES
        return self.logger(("predicted_ebn0_db", "margin_db", "margin_ok", "link_active",
                            "required_ebn0_db", "minimum_margin_db", "threshold_override", *MODCOD_QUANTITIES,
                            *(("transmitter_mode_code", *STARTUP_QUANTITIES) if self.startup is not None else ())), period)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        from components.link_budget.margin import ebn0_from_cnr
        try:
            access = self.accessInMsg()
            native = self.linkBudgetInMsg()
            guidance = self.guidInMsg()
            permit = bool(self.commandPermitInMsg().deviceStatus)
            thermal_safe = bool(self.thermalStatusInMsg().deviceStatus)
        except Exception as exc:
            if int(current_sim_nanos) > 0:
                self.read_errors.append(f"{type(exc).__name__}: {exc}")
            access = None; native = None; guidance = None; permit = False; thermal_safe = False
        pointing_error_deg = PowerDataModeGate._pointing_error_deg(getattr(guidance, "sigma_BR", [0.0, 0.0, 0.0])) if guidance is not None else float("inf")
        geometric_access = bool(int(getattr(access, "hasAccess", 0))) if access is not None else False
        eligible = geometric_access and permit and thermal_safe and pointing_error_deg <= self.max_pointing_error_deg and native is not None
        cnr2 = max(0., float(native.CNR2)) * self.misc_loss_power_ratio if native is not None else 0.
        # SimpleAntenna updates P_Tx for the power model but caches EIRP at reset.
        cnr2 *= self.remote_rf_power_ratio
        if self.antenna_power_ratio is not None:
            antenna_ratio = self.antenna_power_ratio()
            cnr2 *= antenna_ratio
            eligible = eligible and antenna_ratio > 0.
        if self.startup is not None:
            downlink_requested = self.transmitterRequestInMsg.isWritten() and bool(self.transmitterRequestInMsg().deviceCmd)
            requested = self.transmitter_mode == "on" or (self.transmitter_mode == "auto" and downlink_requested)
            powered = (self.transmitterPowerInMsg.isWritten() and
                       bool(self.transmitterPowerInMsg().deviceStatus) and thermal_safe)
            (self.startup_requested, self.startup_powered, self.startup_ready,
             self.startup_elapsed_s) = self.startup.update(current_sim_nanos, requested, powered)
            eligible = eligible and downlink_requested and self.startup_ready
        estimate = None
        if self.modcod and self.rate_request is not None:
            self.modcod_requested_profile = self.modcod.requested_profile
            decision = self.modcod.evaluate(self.rate_request(), lambda rate: (
                ebn0_from_cnr(cnr2, native.bandwidth, rate) if eligible else None
            ))
            self.modcod_profile, self.modcod_rate_bps = decision.profile, decision.rate_bps
            self.write_rate(decision.rate_bps)
            estimate, margin, self.margin_ok = decision.ebn0_db, decision.margin_db, bool(decision.profile)
        elif geometric_access and native is not None and self.rate_request is not None:
            # DownlinkHandling is configured to receive on antenna 2.
            estimate = ebn0_from_cnr(cnr2, native.bandwidth, self.rate_request())
            margin, self.margin_ok = self.margin_threshold.evaluate(estimate)
        else:
            margin, self.margin_ok = self.margin_threshold.evaluate(None)
        self.predicted_ebn0_db = math.nan if estimate is None else estimate
        self.margin_db = math.nan if margin is None else margin
        active = bool(eligible and self.margin_ok)
        self.link_active = active
        out = messaging.LinkBudgetMsgPayload()
        if native is not None:
            out.antennaName1 = str(getattr(native, "antennaName1", "spacecraft") or "spacecraft")
            out.antennaName2 = str(getattr(native, "antennaName2", "ground") or "ground")
            out.distance = max(0.0, float(getattr(native, "distance", 0.0)))
            out.bandwidth = max(0.0, float(getattr(native, "bandwidth", 0.0)))
            out.frequency = max(0.0, float(getattr(native, "frequency", 0.0)))
        if active:
            out.antennaState1 = int(getattr(native, "antennaState1", 2))
            out.antennaState2 = int(getattr(native, "antennaState2", 1))
            out.CNR1 = max(0.0, float(getattr(native, "CNR1", 0.0)))
            out.CNR2 = cnr2
        else:
            out.antennaState1 = 0
            out.antennaState2 = 0
            out.CNR1 = 0.0
            out.CNR2 = 0.0
        self.linkBudgetOutMsg.write(out, current_sim_nanos, self.moduleID)
        self.trace.append({
            "time_s": _seconds(current_sim_nanos),
            "geometric_access": geometric_access,
            "pointing_error_deg": pointing_error_deg,
            "command_permit": permit,
            "thermal_safe": thermal_safe,
            "link_active": active,
            "native_cnr": max(float(getattr(native, "CNR1", 0.0)), float(getattr(native, "CNR2", 0.0))) if native is not None else 0.0,
        })


class PropulsionBurnController(sysModel.SysModel):
    """Issue scheduled or operator-requested burns through official Basilisk TC.

    This project-owned controller owns permission and pulse timing only. Thrust,
    mass flow and spacecraft response remain in official Basilisk modules.
    """

    REQUEST_IDLE = 0
    REQUEST_PENDING = 1
    REQUEST_ACTIVE = 2
    REQUEST_REJECTED = 3
    REQUEST_CANCELLED = 4
    REQUEST_COMPLETED = 5

    def __init__(
        self,
        *,
        burn_start_s: float,
        on_time_s: Sequence[float],
        min_soc: float = 0.30,
        min_pulse_s: float = 0.05,
        events: Sequence[BSKEventSpec] = (),
    ) -> None:
        super().__init__()
        self.ModelTag = "project_propulsion_burn_controller"
        self.schedule = ()
        self.next_pulse = 0
        self.ends = [0.] * len(on_time_s)
        self.burn_start_s = max(float(burn_start_s), 0.0)
        self.on_time_s = tuple(max(float(value), 0.0) for value in on_time_s)
        self.min_soc = max(0.0, min(float(min_soc), 1.0))
        self.min_pulse_s = float(min_pulse_s)
        self.events = tuple(
            event
            for event in events
            if event.effect in {
                "propulsion_thruster_ignition_failure",
                "propulsion_burn_impulse_loss",
            }
        )
        self.batteryInMsg = messaging.PowerStorageStatusMsgReader()
        self.mission_inhibit = False
        self.safeModeInMsg = messaging.DeviceStatusMsgReader()
        self.commandOutMsg = messaging.THRArrayOnTimeCmdMsg()
        self.burnStatusOutMsg = messaging.DeviceStatusMsg()
        self.permissionStatusOutMsg = messaging.DeviceStatusMsg()
        self.inhibitOutMsg = messaging.DeviceStatusMsg()
        self.thrusterAuthorizationOutMsg = messaging.DeviceStatusMsg()
        self.feedStatusOutMsg = messaging.DeviceStatusMsg()
        self.feed_open = True
        self.manualRequestStatusOutMsg = messaging.DeviceStatusMsg()
        self._issued = False
        self._issued_at_s: float | None = None
        self._issued_duration_s = 0.0
        self._manual_override = False
        self._manual_request: tuple[tuple[float, ...], float] | None = None
        self._manual_cancel_requested = False
        self.manual_request_status = self.REQUEST_IDLE
        self.thruster_authorized = [True] * len(self.on_time_s)

    def burn_in_progress(self, now_s: float) -> bool:
        return (self._manual_request is not None or self._manual_cancel_requested
                or (self._issued_at_s is not None
                    and now_s < self._issued_at_s + self._issued_duration_s - 1e-10))

    def set_thruster_authorized(self, index: int, enabled: bool) -> None:
        if not 0 <= index < len(self.thruster_authorized):
            raise ValueError("当前会话未装载此编号的推力器")
        self.thruster_authorized[index] = enabled

    def _write_authorizations(self, now: int) -> None:
        mask = sum(1 << index for index, enabled in enumerate(self.thruster_authorized) if enabled)
        _write_status(self.thrusterAuthorizationOutMsg, mask, now, self.moduleID)

    def request_manual_burn(
        self, *, thruster_index: int, duration_s: float, execute_at_s: float, current_time_s: float,
    ) -> bool:
        """Queue one operator pulse; the next native tick rechecks all burn interlocks."""
        try:
            index = int(thruster_index)
            duration = float(duration_s)
            execute_at = float(execute_at_s)
            now = float(current_time_s)
        except (TypeError, ValueError, OverflowError):
            self.manual_request_status = self.REQUEST_REJECTED
            return False
        if (
            isinstance(thruster_index, bool)
            or index != thruster_index
            or index < 0
            or index >= len(self.on_time_s)
            or not self.thruster_authorized[index]
            or not self.feed_open
            or not all(math.isfinite(value) for value in (duration, execute_at, now))
            or duration < self.min_pulse_s
            or duration > 10.0
            or execute_at <= now
            or self.schedule
            or self._manual_request is not None
            or self._manual_cancel_requested
            or (
                self._issued_at_s is not None
                and self._issued_duration_s > 0.0
                and now < self._issued_at_s + self._issued_duration_s
            )
        ):
            self.manual_request_status = self.REQUEST_REJECTED
            return False
        values = [0.0] * len(self.on_time_s)
        values[index] = duration
        self._manual_override = True
        self._manual_request = (tuple(values), execute_at)
        self.burn_start_s = math.inf
        self._issued = True
        self._issued_at_s = None
        self._issued_duration_s = 0.0
        self.manual_request_status = self.REQUEST_PENDING
        return True

    def cancel_burn(self) -> None:
        """Cancel the active pulse and discard remaining scheduled pulses."""
        self._manual_override = True
        self._manual_request = None
        self._manual_cancel_requested = True
        self.schedule = ()
        self.next_pulse = 0
        self.burn_start_s = math.inf
        self.on_time_s = tuple(0.0 for _ in self.on_time_s)

    def _write_zero_command(self, current_sim_nanos: int) -> None:
        payload = messaging.THRArrayOnTimeCmdMsgPayload()
        payload.OnTimeRequest = [0.0] * len(payload.OnTimeRequest)
        self.commandOutMsg.write(payload, current_sim_nanos, self.moduleID)

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self._issued = False
        self._issued_at_s = None
        self.next_pulse = 0
        self.ends = [0.] * len(self.on_time_s)
        self._issued_duration_s = 0.0
        self._manual_override = False
        self._manual_request = None
        self._manual_cancel_requested = False
        self.manual_request_status = self.REQUEST_IDLE
        self._write_zero_command(current_sim_nanos)
        _write_status(self.burnStatusOutMsg, 0, current_sim_nanos, self.moduleID)
        _write_status(self.permissionStatusOutMsg, 0, current_sim_nanos, self.moduleID)
        _write_status(self.feedStatusOutMsg, int(self.feed_open), current_sim_nanos, self.moduleID)
        self._write_authorizations(current_sim_nanos)
        _write_status(self.manualRequestStatusOutMsg, self.manual_request_status, current_sim_nanos, self.moduleID)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        now_s = _seconds(current_sim_nanos)
        battery = self.batteryInMsg()
        safe_mode = self.safeModeInMsg()
        capacity = max(float(battery.storageCapacity), 1.0e-12)
        soc = float(battery.storageLevel) / capacity
        permitted = int(self.feed_open and not self.mission_inhibit
                        and soc >= self.min_soc and int(safe_mode.deviceStatus) == 0)
        _write_status(self.inhibitOutMsg, self.mission_inhibit, current_sim_nanos, self.moduleID)
        _write_status(self.feedStatusOutMsg, int(self.feed_open), current_sim_nanos, self.moduleID)

        if self._manual_cancel_requested:
            self._write_zero_command(current_sim_nanos)
            self._manual_cancel_requested = False
            self._manual_request = None
            self._issued = True
            self._issued_at_s = None
            self._issued_duration_s = 0.0
            self.manual_request_status = self.REQUEST_CANCELLED
        elif self._manual_request is not None:
            request, execute_at_s = self._manual_request
            if now_s + 1.0e-12 >= execute_at_s:
                self._manual_request = None
                if not permitted or any(width > 0 and not enabled for width, enabled in
                                        zip(request, self.thruster_authorized)):
                    # A denied telecommand is consumed at its execution tick; it
                    # must never become a delayed burn after an interlock clears.
                    self._write_zero_command(current_sim_nanos)
                    self.on_time_s = tuple(0.0 for _ in self.on_time_s)
                    self.burn_start_s = math.inf
                    self._issued = True
                    self._issued_at_s = None
                    self._issued_duration_s = 0.0
                    self.manual_request_status = self.REQUEST_REJECTED
                else:
                    self.on_time_s = request
                    self.burn_start_s = execute_at_s
                    self._issued = False
                    self._issued_at_s = None
                    self._issued_duration_s = 0.0

        if self.schedule and not self._manual_override:
            self._issued = True
            if self.next_pulse < len(self.schedule) and now_s + 1e-10 >= self.schedule[self.next_pulse][0]:
                self.burn_start_s, *self.on_time_s = self.schedule[self.next_pulse]
                self.next_pulse += 1
                self._issued = not permitted
        if ((self.mission_inhibit or not self.feed_open) and not self._manual_override
                and now_s + 1e-12 >= self.burn_start_s):
            # A pulse skipped during an inhibit must not fire when the inhibit clears.
            self._issued = True
        _write_status(self.permissionStatusOutMsg, permitted, current_sim_nanos, self.moduleID)
        self._write_authorizations(current_sim_nanos)
        if not self._issued and now_s + 1.0e-12 >= self.burn_start_s and permitted:
            impulse_ratio = 1.0
            for event in _active(self.events, current_sim_nanos):
                if event.effect == "propulsion_thruster_ignition_failure":
                    impulse_ratio = 0.0
                elif event.effect == "propulsion_burn_impulse_loss":
                    impulse_ratio = min(
                        impulse_ratio,
                        max(
                            0.0,
                            min(
                                1.0,
                                _event_number(
                                    event,
                                    ("remaining_impulse_ratio", "remaining_ratio"),
                                    0.5,
                                ),
                            ),
                        ),
                    )
            payload = messaging.THRArrayOnTimeCmdMsgPayload()
            values = list(payload.OnTimeRequest)
            for index, value in enumerate(self.on_time_s[: len(values)]):
                if not self.thruster_authorized[index]:
                    value = 0.0
                if self.schedule and not self._manual_override:
                    if value:
                        self.ends[index] = now_s + value * impulse_ratio
                    values[index] = max(0., self.ends[index] - now_s)
                else:
                    values[index] = value * impulse_ratio
            payload.OnTimeRequest = values
            self.commandOutMsg.write(payload, current_sim_nanos, self.moduleID)
            self._issued = True
            self._issued_at_s = now_s
            self._issued_duration_s = max(
                (float(value) for value in values[: len(self.on_time_s)]),
                default=0.0,
            )
            if self._manual_override:
                self.manual_request_status = self.REQUEST_ACTIVE

        active = 0
        if self._issued_at_s is not None:
            active = int(
                self._issued_duration_s > 0.0
                and now_s <= self._issued_at_s + self._issued_duration_s + 1.0e-12
            )
        if self._manual_override and self.manual_request_status == self.REQUEST_ACTIVE and not active:
            self.manual_request_status = self.REQUEST_COMPLETED
        _write_status(self.burnStatusOutMsg, active, current_sim_nanos, self.moduleID)
        _write_status(self.manualRequestStatusOutMsg, self.manual_request_status, current_sim_nanos, self.moduleID)

class WholeSpacecraftParameterEventController(sysModel.SysModel):
    """Apply parameter faults/degradations before official module updates."""

    EFFECTS = {"eps_battery_capacity_loss", "solar_panel_efficiency_loss", "thermal_radiator_rejection_loss"}

    def __init__(
        self,
        events: Sequence[BSKEventSpec],
        *,
        battery: Any,
        solar_panel: Any,
        thermal: Any,
    ) -> None:
        super().__init__()
        self.ModelTag = "project_whole_parameter_event_controller"
        self.events = tuple(event for event in events if event.effect in self.EFFECTS)
        self.battery = battery
        self.solar_panel = solar_panel
        self.thermal = thermal
        self.nominal_capacity = float(battery.storageCapacity)
        self.twin_power_profile = None
        self.nominal_efficiency = float(solar_panel.panelEfficiency)
        self.nominal_emissivity = float(getattr(thermal, "sensorEmissivity", 0.0))
        self.nominal_radiator_factors = {
            str(name): float(getattr(radiator, "rejection_factor", 1.0))
            for name, radiator in getattr(thermal, "radiators", {}).items()
        }

    def Reset(self, current_sim_nanos: int) -> None:  # noqa: N802
        self.UpdateState(current_sim_nanos)

    @staticmethod
    def _remaining_ratio(event: BSKEventSpec, default: float = 0.5) -> float:
        if "remaining_capacity_ratio" in event.parameters:
            value = event.parameters.get("remaining_capacity_ratio")
        elif "remaining_efficiency_ratio" in event.parameters:
            value = event.parameters.get("remaining_efficiency_ratio")
        elif "remaining_rejection_ratio" in event.parameters:
            value = event.parameters.get("remaining_rejection_ratio")
        elif "remaining_ratio" in event.parameters:
            value = event.parameters.get("remaining_ratio")
        elif "loss_fraction" in event.parameters:
            value = 1.0 - float(event.parameters.get("loss_fraction", 0.0))
        elif "loss_pct" in event.parameters:
            value = 1.0 - float(event.parameters.get("loss_pct", 0.0)) / 100.0
        else:
            value = default
        try:
            return max(0.0, min(float(value), 1.0))
        except (TypeError, ValueError):
            return float(default)

    def UpdateState(self, current_sim_nanos: int) -> None:  # noqa: N802
        capacity_ratio = 1.0
        efficiency_ratio = 1.0
        rejection_ratio = 1.0
        for event in _active(self.events, current_sim_nanos):
            if event.effect == "eps_battery_capacity_loss":
                capacity_ratio = min(capacity_ratio, self._remaining_ratio(event, 0.5))
            elif event.effect == "solar_panel_efficiency_loss":
                efficiency_ratio = min(efficiency_ratio, self._remaining_ratio(event, 0.5))
            elif event.effect == "thermal_radiator_rejection_loss":
                rejection_ratio = min(rejection_ratio, self._remaining_ratio(event, 0.5))
        if self.twin_power_profile is not None:
            capacity_wh, efficiency = self.twin_power_profile.at(current_sim_nanos * 1e-9)
            self.nominal_capacity = capacity_wh * 3600
            self.nominal_efficiency = efficiency
        self.battery.storageCapacity = self.nominal_capacity * capacity_ratio
        self.solar_panel.panelEfficiency = self.nominal_efficiency * efficiency_ratio
        if self.twin_power_profile is not None:
            self.twin_power_profile.record(current_sim_nanos, float(self.solar_panel.panelEfficiency))
        if self.nominal_radiator_factors:
            for name, nominal in self.nominal_radiator_factors.items():
                radiator = self.thermal.radiators.get(name)
                if radiator is not None:
                    radiator.rejection_factor = nominal * rejection_ratio
        elif hasattr(self.thermal, "sensorEmissivity"):
            self.thermal.sensorEmissivity = self.nominal_emissivity * rejection_ratio


__all__ = [
    "AdcsSensorFusion",
    "EarthHorizonSensor",
    "StarTrackerFaultInjector",
    "SunDirectionSensor",
    "SunVectorFaultInjector",
    "ImuFaultInjector",
    "NativeEventStatus",
    "NativeRfDownlinkGate",
    "PowerDataModeGate",
    "PropulsionBurnController",
    "ReactionWheelCommandFaultManager",
    "ReactionWheelSpeedFaultInjector",
    "WholeSpacecraftParameterEventController",
]
