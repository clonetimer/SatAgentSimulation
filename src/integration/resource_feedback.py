"""Cross-subsystem status adapters and compatibility resource bridges.

Status adapters select electrical states from actual native activity; official
Basilisk power nodes own the resulting watts. Legacy activity-to-power classes
remain available for compatibility and explicit proxy tests. Thermal conversion
bridges deposit heat from existing electrical messages without owning a second
electrical load.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import math
from typing import Any, Iterable

try:
    from Basilisk.architecture import messaging, sysModel
except ImportError:  # pragma: no cover - optional runtime dependency
    messaging = None  # type: ignore[assignment]
    sysModel = None  # type: ignore[assignment]


def _require_basilisk() -> None:
    if messaging is None or sysModel is None:
        raise RuntimeError("Basilisk messaging/sysModel modules are required")


class InputReadStatus(StrEnum):
    VALID = "VALID"
    NOT_READY = "NOT_READY"
    ERROR = "ERROR"


def _read_payload(reader: Any | None, current_ns: int, *, optional: bool = False) -> tuple[Any | None, InputReadStatus, str | None]:
    if reader is None:
        return None, InputReadStatus.VALID if optional else InputReadStatus.ERROR, None if optional else "reader is not configured"
    try:
        if hasattr(reader, "isLinked") and not bool(reader.isLinked()):
            return None, InputReadStatus.ERROR, "message reader is not linked"
        if hasattr(reader, "isWritten") and not bool(reader.isWritten()):
            status = InputReadStatus.NOT_READY if int(current_ns) == 0 else InputReadStatus.ERROR
            return None, status, "message has not been written"
        return reader(), InputReadStatus.VALID, None
    except Exception as exc:
        status = InputReadStatus.NOT_READY if int(current_ns) == 0 else InputReadStatus.ERROR
        return None, status, f"{type(exc).__name__}: {exc}"


def _status_enabled(reader: Any | None, current_ns: int, default: bool = True) -> tuple[bool, InputReadStatus, str | None]:
    if reader is None:
        return default, InputReadStatus.VALID, None
    payload, status, error = _read_payload(reader, current_ns)
    if payload is None:
        return False, status, error
    return bool(payload.deviceStatus), status, error


def _write_power(out_msg: Any, power_w: float, t: int, module_id: int) -> None:
    payload = messaging.PowerNodeUsageMsgPayload()
    # Basilisk simpleBattery convention: generation positive, electrical load negative.
    payload.netPower = -max(0.0, float(power_w))
    out_msg.write(payload, t, module_id)


@dataclass(frozen=True)
class ActivityPowerSample:
    time_ns: int
    enabled: bool
    activity: float
    electrical_power_w: float
    input_status: InputReadStatus = InputReadStatus.VALID
    error: str | None = None


@dataclass(frozen=True)
class DownlinkAntennaStatusSample:
    time_ns: int
    pdu_enabled: bool
    link_active: bool
    attempted_rate_bps: float
    delivered_rate_bps: float
    antenna_tx_power_w: float
    antenna_state: int
    tx_enabled: bool
    idle_enabled: bool
    input_status: InputReadStatus = InputReadStatus.VALID
    error: str | None = None


@dataclass(frozen=True)
class PayloadActivityStatusSample:
    time_ns: int
    pdu_enabled: bool
    generated_rate_bps: float
    payload_active: bool
    input_status: InputReadStatus = InputReadStatus.VALID
    error: str | None = None


@dataclass(frozen=True)
class ThrusterActivityStatusSample:
    time_ns: int
    thrust_factor: float
    thruster_active: bool
    input_status: InputReadStatus = InputReadStatus.VALID
    error: str | None = None


@dataclass(frozen=True)
class TransmitterActivityStatusSample:
    time_ns: int
    pdu_enabled: bool
    baud_rate_bps: float
    transmitter_active: bool
    idle_enabled: bool
    input_status: InputReadStatus = InputReadStatus.VALID
    error: str | None = None


if sysModel is not None:
    class TransmitterActivityStatusAdapter(sysModel.SysModel):
        """Select fixed active/idle electrical states from native transmitter output.

        Basilisk transmitters publish a negative baud rate while draining data.
        Any finite negative value selects the active state; magnitude is not an
        electrical-power model. Official SimplePowerSink nodes own the watts.
        """

        def __init__(self, model_tag: str, *, data_msg: Any, enable_status_msg: Any) -> None:
            super().__init__()
            if data_msg is None or enable_status_msg is None:
                raise ValueError("TRANSMITTER_ACTIVITY_STATUS_INPUTS_REQUIRED")
            self.ModelTag = str(model_tag)
            self.dataInMsg = messaging.DataNodeUsageMsgReader()
            self.dataInMsg.subscribeTo(data_msg)
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self.enableInMsg.subscribeTo(enable_status_msg)
            self.activeStatusOutMsg = messaging.DeviceStatusMsg()
            # Common Comm recorder interface shared with the antenna adapter.
            self.txStatusOutMsg = self.activeStatusOutMsg
            self.idleStatusOutMsg = messaging.DeviceStatusMsg()
            self.trace: list[TransmitterActivityStatusSample] = []
            self.input_error_count = 0
            self.input_errors: list[str] = []
            self.not_ready_sample_count = 0
            self.sample_count = 0

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.input_error_count = 0
            self.input_errors.clear()
            self.not_ready_sample_count = 0
            self.sample_count = 0
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            permit, permit_status, permit_error = _read_payload(self.enableInMsg, CurrentSimNanos)
            data, data_status, data_error = _read_payload(self.dataInMsg, CurrentSimNanos)
            rate = float(data.baudRate) if data is not None else 0.0
            permission = int(permit.deviceStatus) if permit is not None else 0
            statuses = (permit_status, data_status)
            status = (
                InputReadStatus.ERROR if InputReadStatus.ERROR in statuses
                else InputReadStatus.NOT_READY if InputReadStatus.NOT_READY in statuses
                else InputReadStatus.VALID
            )
            error = permit_error or data_error
            if not math.isfinite(rate) or rate > 0.0:
                status = InputReadStatus.ERROR
                error = "transmitter baud rate is non-finite or positive"
            if permission not in (0, 1):
                status = InputReadStatus.ERROR
                error = "transmitter PDU status is outside {0, 1}"
            permitted = bool(status is InputReadStatus.VALID and permission == 1)
            active = bool(permitted and rate < 0.0)
            idle = bool(permitted and rate == 0.0)
            for output, enabled in ((self.activeStatusOutMsg, active), (self.idleStatusOutMsg, idle)):
                payload = messaging.DeviceStatusMsgPayload()
                payload.deviceStatus = int(enabled)
                output.write(payload, CurrentSimNanos, self.moduleID)
            self.sample_count += 1
            if status is InputReadStatus.NOT_READY:
                self.not_ready_sample_count += 1
            if status is InputReadStatus.ERROR:
                self.input_error_count += 1
                if len(self.input_errors) < 10:
                    self.input_errors.append(f"{int(CurrentSimNanos)}ns: {error or status.value}")
            self.trace.append(TransmitterActivityStatusSample(
                time_ns=int(CurrentSimNanos),
                pdu_enabled=permission == 1,
                baud_rate_bps=rate if math.isfinite(rate) else 0.0,
                transmitter_active=active,
                idle_enabled=idle,
                input_status=status,
                error=error,
            ))
            if len(self.trace) > 256:
                del self.trace[:-256]


if sysModel is not None:
    class ThrusterActivityStatusAdapter(sysModel.SysModel):
        """Publish actual thruster activity for an official auxiliary load node.

        This is a fixed-load activity profile, not a thrust-to-electric-power
        equation. Burn-start permission is deliberately not an input: it does
        not switch off an already active native thruster.
        """

        def __init__(self, model_tag: str, *, thruster_output_msg: Any, require_positive_thrust: bool = False) -> None:
            super().__init__()
            if thruster_output_msg is None:
                raise ValueError("THRUSTER_ACTIVITY_INPUT_REQUIRED")
            self.ModelTag = str(model_tag)
            self.require_positive_thrust = require_positive_thrust
            self.thrusterInMsg = messaging.THROutputMsgReader()
            self.thrusterInMsg.subscribeTo(thruster_output_msg)
            self.activeStatusOutMsg = messaging.DeviceStatusMsg()
            self.trace: list[ThrusterActivityStatusSample] = []
            self.input_error_count: int = 0
            self.input_errors: list[str] = []
            self.not_ready_sample_count: int = 0
            self.sample_count: int = 0

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.input_error_count = 0
            self.input_errors.clear()
            self.not_ready_sample_count = 0
            self.sample_count = 0
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            payload, status, error = _read_payload(self.thrusterInMsg, CurrentSimNanos)
            factor = float(payload.thrustFactor) if payload is not None else 0.0
            if not math.isfinite(factor) or not 0.0 <= factor <= 1.0:
                status = InputReadStatus.ERROR
                error = "thruster activity factor is non-finite or outside [0, 1]"
            # Continuous sessions retain cumulative health while keeping only
            # a bounded diagnostic window. Eviction must never erase a fault.
            self.sample_count += 1
            if status is InputReadStatus.NOT_READY:
                self.not_ready_sample_count += 1
            if status is InputReadStatus.ERROR or (
                status is InputReadStatus.NOT_READY and int(CurrentSimNanos) > 0
            ):
                self.input_error_count += 1
                if len(self.input_errors) < 10:
                    self.input_errors.append(f"{int(CurrentSimNanos)}ns: {error or status.value}")
            active = bool(status is InputReadStatus.VALID and factor > 0.0
                          and (not self.require_positive_thrust or float(payload.thrustForce) > 0.0))
            output = messaging.DeviceStatusMsgPayload()
            output.deviceStatus = int(active)
            self.activeStatusOutMsg.write(output, CurrentSimNanos, self.moduleID)
            self.trace.append(ThrusterActivityStatusSample(
                time_ns=int(CurrentSimNanos),
                thrust_factor=factor if math.isfinite(factor) else 0.0,
                thruster_active=active,
                input_status=status,
                error=error,
            ))
            if len(self.trace) > 256:
                del self.trace[:-256]


if sysModel is not None:
    class PayloadActivityStatusAdapter(sysModel.SysModel):
        """Translate actual instrument activity and PDU permission into a load-enable status.

        This adapter owns no power equation. The configured fixed active load is
        represented by an official Basilisk SimplePowerSink.
        """

        def __init__(self, model_tag: str, *, data_msg: Any, enable_status_msg: Any) -> None:
            super().__init__()
            if data_msg is None or enable_status_msg is None:
                raise ValueError("PAYLOAD_ACTIVITY_STATUS_INPUTS_REQUIRED")
            self.ModelTag = str(model_tag)
            self.dataInMsg = messaging.DataNodeUsageMsgReader()
            self.dataInMsg.subscribeTo(data_msg)
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self.enableInMsg.subscribeTo(enable_status_msg)
            self.activeStatusOutMsg = messaging.DeviceStatusMsg()
            self.trace: list[PayloadActivityStatusSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            pdu_enabled, pdu_status, pdu_error = _status_enabled(
                self.enableInMsg, CurrentSimNanos, default=False,
            )
            data, data_status, data_error = _read_payload(
                self.dataInMsg, CurrentSimNanos,
            )
            rate = float(getattr(data, "baudRate", 0.0)) if data is not None else 0.0
            status = (
                InputReadStatus.ERROR
                if InputReadStatus.ERROR in (pdu_status, data_status)
                else InputReadStatus.NOT_READY
                if InputReadStatus.NOT_READY in (pdu_status, data_status)
                else InputReadStatus.VALID
            )
            error = pdu_error or data_error
            if not math.isfinite(rate) or rate < 0.0:
                status = InputReadStatus.ERROR
                error = error or "payload data-rate telemetry is non-finite or negative"
            active = bool(status is InputReadStatus.VALID and pdu_enabled and rate > 0.0)
            output = messaging.DeviceStatusMsgPayload()
            output.deviceStatus = int(active)
            self.activeStatusOutMsg.write(output, CurrentSimNanos, self.moduleID)
            self.trace.append(PayloadActivityStatusSample(
                time_ns=int(CurrentSimNanos),
                pdu_enabled=bool(pdu_enabled),
                generated_rate_bps=rate if math.isfinite(rate) else 0.0,
                payload_active=active,
                input_status=status,
                error=error,
            ))


if sysModel is not None:
    class DownlinkAntennaStatusAdapter(sysModel.SysModel):
        """Translate PDU/downlink/antenna telemetry into power-side TX and idle state.

        This module owns no electrical-power equation. It publishes status for
        official base/idle SimplePowerSink nodes and a separate gated AntennaLogMsg
        for official AntennaPower. The physical SimpleAntenna message is untouched.
        """

        def __init__(
            self,
            model_tag: str,
            *,
            downlink_msg: Any,
            enable_status_msg: Any,
            antenna_msg: Any,
        ) -> None:
            super().__init__()
            if downlink_msg is None or enable_status_msg is None or antenna_msg is None:
                raise ValueError("DOWNLINK_ANTENNA_STATUS_INPUTS_REQUIRED")
            self.ModelTag = str(model_tag)
            self.downlinkInMsg = messaging.DownlinkHandlingMsgReader()
            self.downlinkInMsg.subscribeTo(downlink_msg)
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self.enableInMsg.subscribeTo(enable_status_msg)
            self.antennaInMsg = messaging.AntennaLogMsgReader()
            self.antennaInMsg.subscribeTo(antenna_msg)
            self.txStatusOutMsg = messaging.DeviceStatusMsg()
            self.idleStatusOutMsg = messaging.DeviceStatusMsg()
            # A power-only AntennaLogMsg copy gates the official AntennaPower
            # module without modifying the physical SimpleAntenna used by RF.
            self.antennaPowerOutMsg = messaging.AntennaLogMsg()
            self.trace: list[DownlinkAntennaStatusSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            pdu_enabled, pdu_status, pdu_error = _status_enabled(
                self.enableInMsg, CurrentSimNanos, default=False,
            )
            payload, downlink_status, downlink_error = _read_payload(
                self.downlinkInMsg, CurrentSimNanos,
            )
            antenna_payload, antenna_status, antenna_error = _read_payload(
                self.antennaInMsg, CurrentSimNanos,
            )
            link_active = bool(getattr(payload, "linkActive", 0)) if payload is not None else False
            attempted = float(getattr(payload, "attemptedDataRate", 0.0)) if payload is not None else 0.0
            delivered = float(getattr(payload, "deliveredDataRate", 0.0)) if payload is not None else 0.0
            antenna_tx_power = float(getattr(antenna_payload, "P_Tx", 0.0)) if antenna_payload is not None else 0.0
            antenna_rx_power = float(getattr(antenna_payload, "P_Rx", 0.0)) if antenna_payload is not None else 0.0
            antenna_state = int(getattr(antenna_payload, "antennaState", 0)) if antenna_payload is not None else 0
            antenna_tx_available = antenna_state in (2, 3)  # TX or RXTX
            statuses = (pdu_status, downlink_status, antenna_status)
            status = (
                InputReadStatus.ERROR
                if InputReadStatus.ERROR in statuses
                else InputReadStatus.NOT_READY
                if InputReadStatus.NOT_READY in statuses
                else InputReadStatus.VALID
            )
            error = pdu_error or downlink_error or antenna_error
            if (
                not math.isfinite(attempted) or attempted < 0.0
                or not math.isfinite(delivered) or delivered < 0.0
                or not math.isfinite(antenna_tx_power) or antenna_tx_power < 0.0
                or not math.isfinite(antenna_rx_power) or antenna_rx_power < 0.0
            ):
                status = InputReadStatus.ERROR
                error = error or "downlink or antenna power telemetry is non-finite or negative"
            valid = status is InputReadStatus.VALID
            tx_enabled = bool(
                valid and pdu_enabled and link_active and attempted > 0.0
                and antenna_tx_available and antenna_tx_power > 0.0
            )
            idle_enabled = bool(valid and pdu_enabled and not tx_enabled)

            tx_payload = messaging.DeviceStatusMsgPayload()
            tx_payload.deviceStatus = 1 if tx_enabled else 0
            idle_payload = messaging.DeviceStatusMsgPayload()
            idle_payload.deviceStatus = 1 if idle_enabled else 0
            self.txStatusOutMsg.write(tx_payload, CurrentSimNanos, self.moduleID)
            self.idleStatusOutMsg.write(idle_payload, CurrentSimNanos, self.moduleID)

            # AntennaPower consumes only the physical antenna state and RF
            # transmit/receive powers. Gate a copy for electrical accounting;
            # never change the SimpleAntenna message used by LinkBudget.
            power_antenna_payload = messaging.AntennaLogMsgPayload()
            power_antenna_payload.antennaState = 2 if tx_enabled else 0  # TX / OFF
            power_antenna_payload.P_Tx = antenna_tx_power if valid else 0.0
            power_antenna_payload.P_Rx = antenna_rx_power if valid else 0.0
            self.antennaPowerOutMsg.write(
                power_antenna_payload, CurrentSimNanos, self.moduleID,
            )
            self.trace.append(DownlinkAntennaStatusSample(
                time_ns=int(CurrentSimNanos),
                pdu_enabled=bool(pdu_enabled),
                link_active=link_active,
                attempted_rate_bps=attempted if math.isfinite(attempted) else 0.0,
                delivered_rate_bps=delivered if math.isfinite(delivered) else 0.0,
                antenna_tx_power_w=antenna_tx_power if math.isfinite(antenna_tx_power) else 0.0,
                antenna_state=antenna_state,
                tx_enabled=tx_enabled,
                idle_enabled=idle_enabled,
                input_status=status,
                error=error,
            ))


if sysModel is not None:
    class DataActivityPowerBridge(sysModel.SysModel):
        """Convert a DataNodeUsage rate into an electrical power sink."""

        def __init__(
            self,
            model_tag: str,
            *,
            nominal_rate_bps: float,
            active_power_w: float,
            idle_power_w: float = 0.0,
            data_msg: Any | None = None,
            enable_status_msg: Any | None = None,
        ) -> None:
            super().__init__()
            self.ModelTag = model_tag
            self.nominal_rate_bps = max(1e-12, abs(float(nominal_rate_bps)))
            self.active_power_w = max(0.0, float(active_power_w))
            self.idle_power_w = max(0.0, float(idle_power_w))
            self.dataInMsg = messaging.DataNodeUsageMsgReader()
            if data_msg is not None:
                self.dataInMsg.subscribeTo(data_msg)
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self._has_enable = enable_status_msg is not None
            if enable_status_msg is not None:
                self.enableInMsg.subscribeTo(enable_status_msg)
            self.powerOutMsg = messaging.PowerNodeUsageMsg()
            self.trace: list[ActivityPowerSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            enabled, enable_status, enable_error = _status_enabled(self.enableInMsg if self._has_enable else None, CurrentSimNanos)
            data, data_status, data_error = _read_payload(self.dataInMsg, CurrentSimNanos)
            baud = abs(float(data.baudRate)) if data is not None else 0.0
            status = InputReadStatus.ERROR if InputReadStatus.ERROR in (enable_status, data_status) else (InputReadStatus.NOT_READY if InputReadStatus.NOT_READY in (enable_status, data_status) else InputReadStatus.VALID)
            error = enable_error or data_error
            activity = min(1.0, max(0.0, baud / self.nominal_rate_bps))
            power = 0.0 if not enabled else self.idle_power_w + self.active_power_w * activity
            _write_power(self.powerOutMsg, power, CurrentSimNanos, self.moduleID)
            self.trace.append(ActivityPowerSample(CurrentSimNanos, enabled, activity, power, status, error))


    class DownlinkActivityPowerBridge(sysModel.SysModel):
        """Convert native DownlinkHandling activity into communication power."""

        def __init__(
            self,
            model_tag: str,
            *,
            nominal_rate_bps: float,
            active_power_w: float,
            idle_power_w: float = 0.0,
            downlink_msg: Any | None = None,
            enable_status_msg: Any | None = None,
        ) -> None:
            super().__init__()
            self.ModelTag = model_tag
            self.nominal_rate_bps = max(1e-12, abs(float(nominal_rate_bps)))
            self.active_power_w = max(0.0, float(active_power_w))
            self.idle_power_w = max(0.0, float(idle_power_w))
            self.downlinkInMsg = messaging.DownlinkHandlingMsgReader()
            if downlink_msg is not None:
                self.downlinkInMsg.subscribeTo(downlink_msg)
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self._has_enable = enable_status_msg is not None
            if enable_status_msg is not None:
                self.enableInMsg.subscribeTo(enable_status_msg)
            self.powerOutMsg = messaging.PowerNodeUsageMsg()
            self.trace: list[ActivityPowerSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            enabled, enable_status, enable_error = _status_enabled(self.enableInMsg if self._has_enable else None, CurrentSimNanos)
            payload, data_status, data_error = _read_payload(self.downlinkInMsg, CurrentSimNanos)
            attempted = 0.0
            link_active = False
            if payload is not None:
                attempted = max(abs(float(getattr(payload, "attemptedDataRate", 0.0))), abs(float(getattr(payload, "deliveredDataRate", 0.0))))
                link_active = bool(getattr(payload, "linkActive", 0))
            status = InputReadStatus.ERROR if InputReadStatus.ERROR in (enable_status, data_status) else (InputReadStatus.NOT_READY if InputReadStatus.NOT_READY in (enable_status, data_status) else InputReadStatus.VALID)
            error = enable_error or data_error
            activity = min(1.0, max(0.0, attempted / self.nominal_rate_bps)) if link_active else 0.0
            power = 0.0 if not enabled else self.idle_power_w + self.active_power_w * activity
            _write_power(self.powerOutMsg, power, CurrentSimNanos, self.moduleID)
            self.trace.append(ActivityPowerSample(CurrentSimNanos, enabled, activity, power, status, error))


    class AdcsControlPowerBridge(sysModel.SysModel):
        """Convert RW mechanical work into additional ADCS electrical power."""

        def __init__(
            self,
            model_tag: str,
            *,
            motor_torque_msg: Any,
            wheel_speed_msg: Any,
            base_power_w: float = 0.0,
            drive_efficiency: float = 0.75,
            max_power_w: float = 120.0,
            enable_status_msg: Any | None = None,
        ) -> None:
            super().__init__()
            self.ModelTag = model_tag
            self.motorTorqueInMsg = messaging.ArrayMotorTorqueMsgReader()
            self.motorTorqueInMsg.subscribeTo(motor_torque_msg)
            self.wheelSpeedInMsg = messaging.RWSpeedMsgReader()
            self.wheelSpeedInMsg.subscribeTo(wheel_speed_msg)
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self._has_enable = enable_status_msg is not None
            if enable_status_msg is not None:
                self.enableInMsg.subscribeTo(enable_status_msg)
            self.base_power_w = max(0.0, float(base_power_w))
            self.drive_efficiency = min(1.0, max(1e-6, float(drive_efficiency)))
            self.max_power_w = max(self.base_power_w, float(max_power_w))
            self.powerOutMsg = messaging.PowerNodeUsageMsg()
            self.trace: list[ActivityPowerSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            enabled, enable_status, enable_error = _status_enabled(self.enableInMsg if self._has_enable else None, CurrentSimNanos)
            torque_payload, torque_status, torque_error = _read_payload(self.motorTorqueInMsg, CurrentSimNanos)
            speed_payload, speed_status, speed_error = _read_payload(self.wheelSpeedInMsg, CurrentSimNanos)
            mechanical_w = 0.0
            if torque_payload is not None and speed_payload is not None:
                torques = tuple(float(v) for v in torque_payload.motorTorque)
                speeds = tuple(float(v) for v in speed_payload.wheelSpeeds)
                mechanical_w = sum(abs(t * w) for t, w in zip(torques, speeds))
            statuses = (enable_status, torque_status, speed_status)
            status = InputReadStatus.ERROR if InputReadStatus.ERROR in statuses else (InputReadStatus.NOT_READY if InputReadStatus.NOT_READY in statuses else InputReadStatus.VALID)
            error = enable_error or torque_error or speed_error
            raw_power = self.base_power_w + mechanical_w / self.drive_efficiency
            power = min(self.max_power_w, raw_power) if enabled else 0.0
            activity = min(1.0, mechanical_w / max(1e-12, self.max_power_w))
            _write_power(self.powerOutMsg, power, CurrentSimNanos, self.moduleID)
            self.trace.append(ActivityPowerSample(CurrentSimNanos, enabled, activity, power, status, error))


    class StatusPowerBridge(sysModel.SysModel):
        """Convert a PDU/device enable status into a fixed electrical load.

        This is intended for loads whose physical activity is represented by an
        enable/disable state rather than a continuous rate, such as survival
        heaters.  It keeps the EPS and thermal paths on the same source message.
        """

        def __init__(
            self,
            model_tag: str,
            *,
            active_power_w: float,
            idle_power_w: float = 0.0,
            enable_status_msg: Any | None = None,
        ) -> None:
            super().__init__()
            self.ModelTag = model_tag
            self.active_power_w = max(0.0, float(active_power_w))
            self.idle_power_w = max(0.0, float(idle_power_w))
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self._has_enable = enable_status_msg is not None
            if enable_status_msg is not None:
                self.enableInMsg.subscribeTo(enable_status_msg)
            self.powerOutMsg = messaging.PowerNodeUsageMsg()
            self.trace: list[ActivityPowerSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            enabled, status, error = _status_enabled(self.enableInMsg if self._has_enable else None, CurrentSimNanos)
            power = self.active_power_w if enabled else self.idle_power_w
            _write_power(self.powerOutMsg, power, CurrentSimNanos, self.moduleID)
            self.trace.append(ActivityPowerSample(CurrentSimNanos, enabled, 1.0 if enabled else 0.0, power, status, error))


    class ThrusterActivityPowerBridge(sysModel.SysModel):
        """Convert native thruster output factors into propulsion electrical power."""

        def __init__(
            self,
            model_tag: str,
            *,
            thruster_output_msgs: Iterable[Any],
            active_power_per_thruster_w: float = 20.0,
            idle_power_w: float = 0.0,
            enable_status_msg: Any | None = None,
        ) -> None:
            super().__init__()
            self.ModelTag = model_tag
            self.thrusterInMsgs = []
            for msg in thruster_output_msgs:
                reader = messaging.THROutputMsgReader()
                reader.subscribeTo(msg)
                self.thrusterInMsgs.append(reader)
            self.enableInMsg = messaging.DeviceStatusMsgReader()
            self._has_enable = enable_status_msg is not None
            if enable_status_msg is not None:
                self.enableInMsg.subscribeTo(enable_status_msg)
            self.active_power_per_thruster_w = max(0.0, float(active_power_per_thruster_w))
            self.idle_power_w = max(0.0, float(idle_power_w))
            self.powerOutMsg = messaging.PowerNodeUsageMsg()
            self.trace: list[ActivityPowerSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            enabled, enable_status, enable_error = _status_enabled(self.enableInMsg if self._has_enable else None, CurrentSimNanos)
            factors: list[float] = []
            statuses = [enable_status]
            errors = [enable_error]
            for reader in self.thrusterInMsgs:
                payload, status, error = _read_payload(reader, CurrentSimNanos)
                statuses.append(status); errors.append(error)
                factors.append(min(1.0, max(0.0, float(payload.thrustFactor)))) if payload is not None else factors.append(0.0)
            status = InputReadStatus.ERROR if InputReadStatus.ERROR in statuses else (InputReadStatus.NOT_READY if InputReadStatus.NOT_READY in statuses else InputReadStatus.VALID)
            error = next((item for item in errors if item), None)
            activity = sum(factors)
            power = 0.0 if not enabled else self.idle_power_w + self.active_power_per_thruster_w * activity
            _write_power(self.powerOutMsg, power, CurrentSimNanos, self.moduleID)
            self.trace.append(ActivityPowerSample(CurrentSimNanos, enabled, activity, power, status, error))

    class PowerToThermalAggregationBridge(sysModel.SysModel):
        """Feed actual electrical activity into one Basilisk SensorThermal node.

        The bridge is used by the legacy unified runtime, whose official
        ``SensorThermal`` module exposes power draw as a mutable model parameter
        rather than an input message.  It executes immediately before the
        thermal module and derives heat only from PowerNodeUsage messages.
        """

        def __init__(
            self,
            model_tag: str,
            *,
            power_msgs: Iterable[Any],
            thermal_model: Any,
            heat_efficiencies: Iterable[float] | None = None,
            fixed_heat_w: float = 0.0,
        ) -> None:
            super().__init__()
            self.ModelTag = model_tag
            self.powerInMsgs = []
            for msg in power_msgs:
                reader = messaging.PowerNodeUsageMsgReader()
                reader.subscribeTo(msg)
                self.powerInMsgs.append(reader)
            efficiencies = tuple(float(v) for v in (heat_efficiencies or ()))
            if efficiencies and len(efficiencies) != len(self.powerInMsgs):
                raise ValueError("heat_efficiencies must match power_msgs length")
            self.heat_efficiencies = efficiencies or tuple(1.0 for _ in self.powerInMsgs)
            self.thermal_model = thermal_model
            self.fixed_heat_w = max(0.0, float(fixed_heat_w))
            self.trace: list[ActivityPowerSample] = []

        def Reset(self, CurrentSimNanos: int) -> None:
            self.trace.clear()
            self.UpdateState(CurrentSimNanos)

        def UpdateState(self, CurrentSimNanos: int) -> None:
            heat_w = self.fixed_heat_w
            electrical_w = 0.0
            statuses: list[InputReadStatus] = []
            errors: list[str | None] = []
            for reader, efficiency in zip(self.powerInMsgs, self.heat_efficiencies):
                payload, status, error = _read_payload(reader, CurrentSimNanos)
                statuses.append(status); errors.append(error)
                power_w = max(0.0, -float(payload.netPower)) if payload is not None else 0.0
                electrical_w += power_w
                heat_w += power_w * min(1.0, max(0.0, float(efficiency)))
            status = InputReadStatus.ERROR if InputReadStatus.ERROR in statuses else (InputReadStatus.NOT_READY if InputReadStatus.NOT_READY in statuses else InputReadStatus.VALID)
            error = next((item for item in errors if item), None)
            self.thermal_model.sensorPowerDraw = float(heat_w)
            self.trace.append(ActivityPowerSample(CurrentSimNanos, True, electrical_w, heat_w, status, error))


else:  # pragma: no cover
    # Keep imports of the unified runtime available in lightweight environments
    # that intentionally do not install Basilisk. These placeholders are never
    # instantiated by a native run; the official Basilisk dependency remains
    # mandatory at execution time.
    DownlinkAntennaStatusAdapter = None
    PayloadActivityStatusAdapter = None
    ThrusterActivityStatusAdapter = None
    TransmitterActivityStatusAdapter = None
    DataActivityPowerBridge = DownlinkActivityPowerBridge = AdcsControlPowerBridge = StatusPowerBridge = ThrusterActivityPowerBridge = PowerToThermalAggregationBridge = None


__all__ = [
    "ActivityPowerSample",
    "DownlinkAntennaStatusSample",
    "PayloadActivityStatusSample",
    "ThrusterActivityStatusSample",
    "TransmitterActivityStatusSample",
    "InputReadStatus",
    "DownlinkAntennaStatusAdapter",
    "PayloadActivityStatusAdapter",
    "ThrusterActivityStatusAdapter",
    "TransmitterActivityStatusAdapter",
    "DataActivityPowerBridge",
    "DownlinkActivityPowerBridge",
    "AdcsControlPowerBridge",
    "StatusPowerBridge",
    "ThrusterActivityPowerBridge",
    "PowerToThermalAggregationBridge",
]
