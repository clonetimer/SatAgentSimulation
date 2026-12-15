"""Thermal network implementation with multi-node heat transfer.

This module implements a comprehensive thermal network that:
- Models multiple thermal nodes with mass, specific heat, and surface properties
- Handles heat conduction between nodes (fixed: no double-counting)
- Models solar heating with eclipse modulation (fixed: eclipse_factor actually works)
- Implements active heaters with hysteresis control (fixed: float temp precision)
- Implements active radiators with deployable control (fixed: uses space sink temp)
- Uses Basilisk SysModel for scheduling and messaging
"""
from __future__ import annotations
from utils.runtime_diagnostics import DiagnosticCategory, record_runtime_diagnostic

import csv
import json
import math
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable

from Basilisk.architecture import messaging, sysModel
from Basilisk.utilities import SimulationBaseClass, macros

from .network_config import (
    ThermalNetworkConfig,
    ThermalNodeParams,
    HeaterParams,
    RadiatorParams,
)

_SIGMA = 5.670374419e-8
HEATER_NODES = ("battery", "electronics", "payload", "adcs", "structure", "solar_panel", "comm", "propulsion")


@dataclass(frozen=True)
class ThermalNetworkTraceRow:
    """Single time step trace data for thermal network."""
    time_s: float
    node_name: str
    temp_k: float
    heat_input_w: float
    heater_on: bool
    heater_power_w: float
    radiator_on: bool
    radiator_rejected_w: float
    conduction_in_w: float
    conduction_out_w: float
    solar_heat_w: float
    radiation_heat_w: float
    thermal_safe: bool
    direct_solar_heat_w: float = 0.0
    albedo_heat_w: float = 0.0
    earth_ir_heat_w: float = 0.0
    electrical_extracted_w: float = 0.0
    radiator_surface: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class ThermalNetworkSummary:
    """Simulation summary for thermal network."""
    duration_s: float
    step_s: float
    sample_count: int
    final_temps_k: dict[str, float]
    min_temps_k: dict[str, float]
    max_temps_k: dict[str, float]
    heater_activation_count: dict[str, int]
    radiator_activation_count: dict[str, int]
    unsafe_sample_count: int
    unsafe_nodes: list[str]
    status: str


class ThermalNode(sysModel.SysModel):
    """Single thermal node with heat capacity and energy balance."""

    def __init__(self, name: str, params: ThermalNodeParams):
        super().__init__()
        self.ModelTag = f"{name}ThermalNode"
        self.name = name
        self.params = params
        self.temp_k = float(params.initial_temp_k)
        self._heat_input_w = 0.0
        self._conduction_in_w = 0.0
        self._conduction_out_w = 0.0
        self._solar_heat_w = 0.0
        self._radiation_heat_w = 0.0
        self._last_ns: int | None = None
        self.last_heat_input_w = 0.0
        self.last_conduction_net_w = 0.0
        self.last_radiation_net_w = 0.0
        self.last_net_heat_w = 0.0
        self.cumulative_external_heat_energy_j = 0.0
        self.input_read_status = "VALID"
        self.input_read_error: str | None = None

        self.heatInMsg = messaging.PowerNodeUsageMsgReader()
        self.tempOutMsg = messaging.DeviceStatusMsg()
        self.temperatureOutMsg = messaging.TemperatureMsg()
        self.thermalStatusOutMsg = messaging.DeviceStatusMsg()

    def Reset(self, CurrentSimNanos: int) -> None:
        self.temp_k = float(self.params.initial_temp_k)
        self._heat_input_w = 0.0
        self._conduction_in_w = 0.0
        self._conduction_out_w = 0.0
        self._solar_heat_w = 0.0
        self._radiation_heat_w = 0.0
        self._last_ns = None
        self.last_heat_input_w = 0.0
        self.last_conduction_net_w = 0.0
        self.last_radiation_net_w = 0.0
        self.last_net_heat_w = 0.0
        self.cumulative_external_heat_energy_j = 0.0
        self.input_read_status = "VALID"
        self.input_read_error = None
        self.UpdateState(CurrentSimNanos)

    def UpdateState(self, CurrentSimNanos: int) -> None:
        if self._last_ns is None:
            dt = 0.0
        else:
            dt = max(0.0, float(CurrentSimNanos - self._last_ns) * macros.NANO2SEC)
        self._last_ns = CurrentSimNanos

        self.input_read_status = "VALID"
        self.input_read_error = None
        self._heat_input_w = 0.0
        try:
            linked = bool(self.heatInMsg.isLinked()) if hasattr(self.heatInMsg, "isLinked") else True
            if linked:
                written = bool(self.heatInMsg.isWritten()) if hasattr(self.heatInMsg, "isWritten") else True
                if not written:
                    self.input_read_status = "NOT_READY" if int(CurrentSimNanos) == 0 else "ERROR"
                    self.input_read_error = "thermal power input message has not been written"
                else:
                    msg = self.heatInMsg()
                    if msg is not None and hasattr(msg, "netPower"):
                        self._heat_input_w = abs(float(msg.netPower))
            # An unlinked input is valid for a passive node with only internal,
            # conductive, radiative or solar heat sources.
        except Exception as exc:
            self.input_read_status = "NOT_READY" if int(CurrentSimNanos) == 0 else "ERROR"
            self.input_read_error = f"{type(exc).__name__}: {exc}"
            self._heat_input_w = 0.0

        # This is energy consumed by the receiving integrator, independently of
        # the bridge's own counters and any standalone internal heat boundary.
        self.cumulative_external_heat_energy_j += self._heat_input_w * dt
        self._heat_input_w += self.params.internal_heat_w
        self.last_heat_input_w = float(self._heat_input_w)
        self.last_conduction_net_w = self._conduction_in_w - self._conduction_out_w

        net_w = (
            self._heat_input_w
            + self.last_conduction_net_w
            + self._solar_heat_w
            + self._radiation_heat_w
        )
        self.last_radiation_net_w = self._radiation_heat_w
        self.last_net_heat_w = net_w

        self.temp_k += net_w * dt / max(1e-9, self.params.thermal_capacity_j_per_k)

        safe = self.params.min_temp_k <= self.temp_k <= self.params.max_temp_k

        temp_msg = messaging.DeviceStatusMsgPayload()
        temp_msg.deviceStatus = int(round(self.temp_k))
        self.tempOutMsg.write(temp_msg, CurrentSimNanos, self.moduleID)
        reading = messaging.TemperatureMsgPayload()
        reading.temperature = self.temp_k
        self.temperatureOutMsg.write(reading, CurrentSimNanos, self.moduleID)

        safe_msg = messaging.DeviceStatusMsgPayload()
        safe_msg.deviceStatus = int(safe)
        self.thermalStatusOutMsg.write(safe_msg, CurrentSimNanos, self.moduleID)

        self._heat_input_w = 0.0
        self._conduction_in_w = 0.0
        self._conduction_out_w = 0.0
        self._solar_heat_w = 0.0
        self._radiation_heat_w = 0.0

    @property
    def thermal_safe(self) -> bool:
        return self.params.min_temp_k <= self.temp_k <= self.params.max_temp_k

    def recorder(self, period):
        fields = ("last_heat_input_w", "last_conduction_net_w")
        if self.name == "battery":
            fields += ("last_radiation_net_w", "last_net_heat_w")
        return self.logger(fields, period)


class ThermalHeater(sysModel.SysModel):
    """Active heater with operator modes, thermostat hysteresis and EPS interlock."""

    def __init__(self, name: str, params: HeaterParams):
        super().__init__()
        self.ModelTag = f"{name}Heater"
        self.name = name
        self.params = params
        self._heater_on = False
        self._node = None
        # Normal operational control is separate from fault-injection overrides.
        # "auto" preserves the installed thermostat; "on"/"off" are operator
        # requests that remain subject to the EPS/PDU enable interlock.
        self.control_mode = "auto"
        # Runtime fault hooks remain a distinct, higher-priority override.
        self.forced_state: bool | None = None
        self.power_scale: float = 1.0
        self.enableInMsg = messaging.DeviceStatusMsgReader()
        self._has_enable_input = False
        self.enable_read_status = "VALID"
        self.enable_read_error: str | None = None

        self.heaterOutMsg = messaging.DeviceStatusMsg()
        self.powerOutMsg = messaging.PowerNodeUsageMsg()
        # Separate electrical consumption from deposited heat (efficiency < 1).
        self.electricalPowerOutMsg = messaging.PowerNodeUsageMsg()
        self.last_electrical_power_w = 0.0
        self.last_heat_power_w = 0.0
        self._power_last_ns: int | None = None
        self.cumulative_heater_electrical_energy_j = 0.0
        self.cumulative_heater_heat_energy_j = 0.0
        self.input_error_count = 0
        self.input_errors: list[str] = []

    def set_node(self, node: ThermalNode) -> None:
        """Set the temperature measurement node."""
        self._node = node

    def set_control_mode(self, mode: str) -> None:
        """Apply a normal operator control request without using fault hooks."""
        normalized = str(mode).strip().lower()
        if normalized not in {"auto", "on", "off"}:
            raise ValueError("heater control mode must be auto, on, or off")
        self.control_mode = normalized

    @property
    def control_sample(self):
        sensor = self._node.name if self._node else self.name
        target = self.params.target_node or self.name
        return [
            HEATER_NODES.index(sensor) + 1 if sensor in HEATER_NODES else 0,
            HEATER_NODES.index(target) + 1 if target in HEATER_NODES else 0,
            ("auto", "on", "off").index(self.control_mode),
            int(self._heater_on),
            self._node.temp_k if self._node else self.params.setpoint_k,
            self.params.setpoint_k, self.params.hysteresis_k, self.params.power_w,
            self.last_electrical_power_w, self.last_heat_power_w,
        ]

    def recorder(self, period):
        return self.logger("control_sample", period)

    def subscribe_enable(self, status_msg) -> None:
        """Subscribe the heater to an EPS/PDU enable status message."""
        self.enableInMsg.subscribeTo(status_msg)
        self._has_enable_input = True

    def Reset(self, CurrentSimNanos: int) -> None:
        self._heater_on = False
        self.control_mode = "auto"
        self._initial_ns = CurrentSimNanos
        self.enable_read_status = "VALID"
        self.enable_read_error = None
        self._power_last_ns = None
        self.cumulative_heater_electrical_energy_j = 0.0
        self.cumulative_heater_heat_energy_j = 0.0
        self.input_error_count = 0
        self.input_errors.clear()
        self.last_electrical_power_w = 0.0
        self.last_heat_power_w = 0.0
        self.UpdateState(CurrentSimNanos)

    def UpdateState(self, CurrentSimNanos: int) -> None:
        # The bridge/node consumed the previously published heater heat for
        # this completed interval. Publish the next held output only afterward.
        dt = 0.0 if self._power_last_ns is None else max(0.0, (int(CurrentSimNanos) - self._power_last_ns) * macros.NANO2SEC)
        self.cumulative_heater_electrical_energy_j += self.last_electrical_power_w * dt
        self.cumulative_heater_heat_energy_j += self.last_heat_power_w * dt
        self._power_last_ns = int(CurrentSimNanos)
        node_temp_k = self._node.temp_k if self._node else self.params.setpoint_k

        if self.control_mode == "on":
            self._heater_on = True
        elif self.control_mode == "off":
            self._heater_on = False
        else:
            if self.params.initial_on is not None and CurrentSimNanos == self._initial_ns:
                self._heater_on = self.params.initial_on
            elif node_temp_k < self.params.on_below_k:
                self._heater_on = True
            elif node_temp_k > self.params.off_above_k:
                self._heater_on = False
        # Fault injection has a separate override path and takes precedence over
        # normal operator control; ordinary commands never mutate forced_state.
        if self.forced_state is not None:
            self._heater_on = bool(self.forced_state)
        self.enable_read_status = "VALID"
        self.enable_read_error = None
        if self._has_enable_input:
            try:
                linked = bool(self.enableInMsg.isLinked()) if hasattr(self.enableInMsg, "isLinked") else True
                written = bool(self.enableInMsg.isWritten()) if hasattr(self.enableInMsg, "isWritten") else True
                if not linked:
                    self.enable_read_status = "ERROR"
                    self.enable_read_error = "heater enable message is not linked"
                    self._heater_on = False
                elif not written:
                    self.enable_read_status = "NOT_READY" if int(CurrentSimNanos) == 0 else "ERROR"
                    self.enable_read_error = "heater enable message has not been written"
                    self._heater_on = False
                else:
                    permit = int(self.enableInMsg().deviceStatus)
                    if permit not in (0, 1):
                        self.enable_read_status = "ERROR"
                        self.enable_read_error = "heater PDU status is outside {0, 1}"
                        self._heater_on = False
                    elif permit == 0:
                        self._heater_on = False
            except Exception as exc:
                self.enable_read_status = "NOT_READY" if int(CurrentSimNanos) == 0 else "ERROR"
                self.enable_read_error = f"{type(exc).__name__}: {exc}"
                self._heater_on = False
        if self.enable_read_status == "ERROR":
            self.input_error_count += 1
            if len(self.input_errors) < 10:
                self.input_errors.append(f"{int(CurrentSimNanos)}ns: {self.enable_read_error}")

        heater_msg = messaging.DeviceStatusMsgPayload()
        heater_msg.deviceStatus = int(self._heater_on)
        self.heaterOutMsg.write(heater_msg, CurrentSimNanos, self.moduleID)

        scale = max(0.0, float(getattr(self, 'power_scale', 1.0)))
        self.apply_power_allocation(CurrentSimNanos, abs(self.params.power_w * scale) if self._heater_on else 0.)

    def apply_power_allocation(self, current_ns: int, electrical_power_w: float) -> None:
        self.last_electrical_power_w = electrical_power_w
        self.last_heat_power_w = self.last_electrical_power_w * self.params.efficiency
        power_msg = messaging.PowerNodeUsageMsgPayload()
        power_msg.netPower = -self.last_heat_power_w
        self.powerOutMsg.write(power_msg, current_ns, self.moduleID)
        electrical_msg = messaging.PowerNodeUsageMsgPayload()
        electrical_msg.netPower = -self.last_electrical_power_w
        self.electricalPowerOutMsg.write(electrical_msg, current_ns, self.moduleID)


class ThermalRadiator(sysModel.SysModel):
    """Active radiator with deployable control."""

    def __init__(self, name: str, params: RadiatorParams, sink_temp_k: float = 2.7):
        super().__init__()
        self.ModelTag = f"{name}Radiator"
        self.name = name
        self.params = params
        self.sink_temp_k = sink_temp_k
        self._radiator_on = False
        self._automatic_deployed = False
        self.control_mode = "auto"
        self._node = None
        self._rejected_heat_w = 0.0
        self.surface_result = None
        # Direct runtime mutation target for radiator fouling/blockage faults.
        self.rejection_factor: float = 1.0

        self.radiatorOutMsg = messaging.DeviceStatusMsg()

    def set_node(self, node: ThermalNode) -> None:
        """Set the target thermal node (direct reference for float precision)."""
        self._node = node

    def subscribe_enable(self, status_msg) -> None:
        """Subscribe the heater to an EPS/PDU enable status message."""
        self.enableInMsg.subscribeTo(status_msg)
        self._has_enable_input = True

    def Reset(self, CurrentSimNanos: int) -> None:
        self._radiator_on = False
        self._automatic_deployed = False
        self.control_mode = "auto"
        self._rejected_heat_w = 0.0
        self.surface_result = None
        self.UpdateState(CurrentSimNanos)

    def set_control_mode(self, mode: str) -> None:
        if not self.params.deployable:
            raise ValueError("固定散热器不支持展开或收起")
        if mode not in ("auto", "deploy", "stow"):
            raise ValueError("散热器控制模式无效")
        self.control_mode = mode

    @property
    def control_mode_code(self):
        return ("auto", "deploy", "stow").index(self.control_mode)

    @property
    def deployable(self):
        return self.params.deployable

    def recorder(self, period):
        return self.logger(("control_mode_code", "deployable"), period)

    def compute_rejection(self, node_temp_k: float) -> float:
        # A deployable radiator rejects heat only after its control state has
        # commanded deployment.  A fixed radiator is always physically present
        # and therefore does not depend on ``_radiator_on``.
        if self.params.deployable and not self._radiator_on:
            return 0.0
        if self.params.surface is not None:
            self.solve_surface(max(0., self.params.surface.normal_b[2]), node_k=node_temp_k)
            return max(0., self.surface_result[1])

        raw = (
            self.params.emissivity
            * self.params.view_factor
            * _SIGMA
            * self.params.area_m2
            * (node_temp_k ** 4 - self.sink_temp_k ** 4)
        )
        factor = max(0.0, float(getattr(self, 'rejection_factor', 1.0)))
        return max(0.0, raw * factor)

    def solve_surface(self, earth_view, earth_ir_w_m2=234., absorbed_shortwave_w=0., *, node_k=None):
        from components.radiator.surface import surface_exchange

        area = self.params.area_m2 * max(0., self.rejection_factor)
        self.surface_result = surface_exchange(
            self.params.surface, self._node.temp_k if node_k is None else node_k, area,
            self.params.emissivity, self.sink_temp_k,
            earth_view, earth_ir_w_m2, absorbed_shortwave_w,
        )
        self._rejected_heat_w = max(0., self.surface_result[1])

    def UpdateState(self, CurrentSimNanos: int) -> None:
        node_temp_k = self._node.temp_k if self._node else self.params.min_temp_k

        if self.params.deployable:
            if node_temp_k > self.params.max_temp_k:
                self._automatic_deployed = True
            elif node_temp_k < self.params.min_temp_k:
                self._automatic_deployed = False
            self._radiator_on = self._automatic_deployed if self.control_mode == "auto" else self.control_mode == "deploy"
        elif self.params.surface is not None:
            self._radiator_on = True

        self.surface_result = None
        self._rejected_heat_w = self.compute_rejection(node_temp_k)

        radiator_msg = messaging.DeviceStatusMsgPayload()
        radiator_msg.deviceStatus = int(self._radiator_on)
        self.radiatorOutMsg.write(radiator_msg, CurrentSimNanos, self.moduleID)

    @property
    def rejected_heat_w(self) -> float:
        return self._rejected_heat_w


class SolarHeatInput(sysModel.SysModel):
    """Dynamic solar heat input modulated by eclipse."""

    def __init__(self, config: ThermalNetworkConfig):
        super().__init__()
        self.ModelTag = "SolarHeatInput"
        self.config = config
        self._shadow_factor = 1.0
        self._external_shadow_factor: float | None = None
        self.input_read_status = "VALID"
        self.input_read_error: str | None = None

        self.eclipseInMsg = messaging.EclipseMsgReader()
        self.heatOutMsg = messaging.PowerNodeUsageMsg()

    def set_external_shadow_factor(self, shadow_factor: float) -> None:
        """Set external shadow factor to override message-based value."""
        self._external_shadow_factor = shadow_factor

    def Reset(self, CurrentSimNanos: int) -> None:
        self._shadow_factor = 1.0
        self.input_read_status = "VALID"
        self.input_read_error = None
        self.UpdateState(CurrentSimNanos)

    def UpdateState(self, CurrentSimNanos: int) -> None:
        self.input_read_status = "VALID"
        self.input_read_error = None
        if self._external_shadow_factor is not None:
            self._shadow_factor = self._external_shadow_factor
        elif hasattr(self.eclipseInMsg, "isLinked") and bool(self.eclipseInMsg.isLinked()):
            try:
                written = bool(self.eclipseInMsg.isWritten()) if hasattr(self.eclipseInMsg, "isWritten") else True
                if not written:
                    self.input_read_status = "NOT_READY" if int(CurrentSimNanos) == 0 else "ERROR"
                    self.input_read_error = "eclipse message has not been written"
                else:
                    msg = self.eclipseInMsg()
                    for field in ("illuminationFactor", "eclipseFactor", "shadowFactor"):
                        if hasattr(msg, field):
                            self._shadow_factor = max(0.0, min(1.0, float(getattr(msg, field))))
                            break
            except Exception as exc:
                self.input_read_status = "NOT_READY" if int(CurrentSimNanos) == 0 else "ERROR"
                self.input_read_error = f"{type(exc).__name__}: {exc}"
        else:
            # An intentionally unlinked eclipse input represents a configured
            # always-illuminated standalone thermal case.
            self._shadow_factor = 1.0

        solar_heat_w = 0.0
        if self.config.solar_panels and self._shadow_factor > 0:
            solar_heat_w = (
                self.config.sun_power_w_per_m2
                * self.config.solar_panels.area_m2
                * self.config.solar_panels.absorptivity
                * (1.0 - self.config.solar_panels.electrical_efficiency)
                * self._shadow_factor
            )

        payload = messaging.PowerNodeUsageMsgPayload()
        payload.netPower = -abs(solar_heat_w)
        self.heatOutMsg.write(payload, CurrentSimNanos, self.moduleID)

    @property
    def shadow_factor(self) -> float:
        return self._shadow_factor




class _ThermalPowerSampler(sysModel.SysModel):
    """Integrate held native power outputs without retaining a growing history."""

    def __init__(self, bridge, input_count: int):
        super().__init__()
        self.ModelTag = f"{bridge.node_name}ThermalPowerSampler"
        self.bridge = bridge
        self.input_count = input_count
        self.held_power_w = [0.0] * input_count
        self.energy_j = [0.0] * input_count
        self.sample_count = 0
        self.last_ns: int | None = None

    def Reset(self, CurrentSimNanos: int) -> None:
        self.held_power_w = [0.0] * self.input_count
        self.energy_j = [0.0] * self.input_count
        self.sample_count = 0
        self.last_ns = None
        self.UpdateState(CurrentSimNanos)

    def advance_to(self, now_ns: int) -> None:
        if self.last_ns is not None:
            if int(now_ns) < self.last_ns:
                raise ValueError("THERMAL_POWER_SAMPLER_TIME_REVERSED")
            dt = float(int(now_ns) - self.last_ns) * macros.NANO2SEC
            for index, watts in enumerate(self.held_power_w):
                self.energy_j[index] += watts * dt
        self.last_ns = int(now_ns)

    def UpdateState(self, CurrentSimNanos: int) -> None:
        # A message published at t describes the following held interval.  Read
        # it only after integrating the old value; a short pulse must not be
        # extended backward to the preceding coarse thermal tick.
        self.advance_to(CurrentSimNanos)
        self.held_power_w = [
            self.bridge._read_power(index, int(CurrentSimNanos))
            for index in range(self.input_count)
        ]
        # Some assemblies publish requested electrical loads even when the
        # bus cannot serve them. Only supplied loads may deposit heat.
        available = self.bridge.load_power_available
        if available is not None and not available():
            self.held_power_w = [0.0] * self.input_count
        self.sample_count += 1


class ThermalPowerBridge(sysModel.SysModel):
    """Aggregate subsystem electrical loads into one node-specific heat input.

    Each input is a Basilisk ``PowerNodeUsageMsg``.  The bridge converts the
    absolute electrical draw into deposited heat through an explicit efficiency
    factor and publishes one message consumed by exactly one thermal node.
    Dynamics sampling retains short electrical pulses and supplies interval
    averages before thermal integration. Counters and pending energy let audits
    compare this transfer with the receiving node's actual consumed heat.
    """

    def __init__(self, node_name: str):
        super().__init__()
        self.ModelTag = f"{node_name}ThermalPowerBridge"
        self.node_name = str(node_name)
        self.powerInMsgs: list[messaging.PowerNodeUsageMsgReader] = []
        self.efficiency_factors: list[float] = []
        self.source_labels: list[str] = []
        self.source_messages: list[object] = []
        self.heatOutMsg = messaging.PowerNodeUsageMsg()
        self.last_electrical_input_w = 0.0
        self.last_heat_output_w = 0.0
        self.last_heater_heat_w = 0.0
        self.cumulative_electrical_energy_j = 0.0
        self.cumulative_heat_energy_j = 0.0
        self.last_source_power_w: dict[str, float] = {}
        self.last_source_average_power_w: dict[str, float] = {}
        self.cumulative_source_electrical_energy_j: dict[str, float] = {}
        self.cumulative_source_heat_energy_j: dict[str, float] = {}
        self._last_ns: int | None = None
        self.input_read_status = "VALID"
        self.input_read_errors: list[str] = []
        self.input_error_count = 0
        self.read_errors: list[str] = []
        self.power_sampler: _ThermalPowerSampler | None = None
        self.load_power_available: Callable[[], bool] | None = None
        self._sampled_consumed_energy_j: list[float] = []

    def add_power_input(self, power_msg, efficiency_factor: float = 1.0, *, source_label: str = "") -> None:
        if self.power_sampler is not None:
            raise ValueError("THERMAL_POWER_INPUTS_MUST_PRECEDE_SAMPLING")
        if not math.isfinite(float(efficiency_factor)) or float(efficiency_factor) < 0.0:
            raise ValueError("THERMAL_POWER_EFFICIENCY_MUST_BE_FINITE_NONNEGATIVE")
        reader = messaging.PowerNodeUsageMsgReader()
        reader.subscribeTo(power_msg)
        self.powerInMsgs.append(reader)
        self.efficiency_factors.append(max(0.0, float(efficiency_factor)))
        self.source_labels.append(str(source_label or f"source_{len(self.source_labels)}"))
        self.source_messages.append(power_msg)

    def enable_dynamics_sampling(self, sim, task_name: str, input_count: int | None = None) -> None:
        """Sample external sources after dynamics; keep local thermal sources local.

        ``input_count`` selects the first N inputs.  Network heater heat is
        already a thermal-interval output, so callers exclude it from this fast
        sampler.  The bridge itself remains scheduled once on the thermal task.
        """
        if self.power_sampler is not None:
            raise ValueError("THERMAL_POWER_SAMPLER_ALREADY_SCHEDULED")
        count = len(self.powerInMsgs) if input_count is None else int(input_count)
        if count < 0 or count > len(self.powerInMsgs):
            raise ValueError("THERMAL_POWER_SAMPLER_INPUT_COUNT_INVALID")
        self.power_sampler = _ThermalPowerSampler(self, count)
        self._sampled_consumed_energy_j = [0.0] * count
        sim.AddModelToTask(task_name, self.power_sampler, None, -5)

    @property
    def pending_source_electrical_energy_j(self) -> dict[str, float]:
        pending: dict[str, float] = {}
        if self.power_sampler is not None:
            for index, energy in enumerate(self.power_sampler.energy_j):
                label = self.source_labels[index]
                pending[label] = pending.get(label, 0.0) + max(0.0, energy - self._sampled_consumed_energy_j[index])
        return pending

    @property
    def pending_source_heat_energy_j(self) -> dict[str, float]:
        pending: dict[str, float] = {}
        if self.power_sampler is not None:
            for index, energy in enumerate(self.power_sampler.energy_j):
                label = self.source_labels[index]
                pending[label] = pending.get(label, 0.0) + max(0.0, energy - self._sampled_consumed_energy_j[index]) * self.efficiency_factors[index]
        return pending

    @property
    def pending_heat_energy_j(self) -> float:
        return sum(self.pending_source_heat_energy_j.values())

    def _read_power(self, index: int, now_ns: int) -> float:
        reader = self.powerInMsgs[index]
        label = self.source_labels[index]
        error: str | None = None
        status = "ERROR"
        try:
            if not reader.isLinked():
                error = "power message is not linked"
            elif not reader.isWritten():
                error = "power message has not been written"
                status = "NOT_READY" if now_ns == 0 else "ERROR"
            else:
                power = float(reader().netPower)
                if math.isfinite(power):
                    return abs(power)
                error = "power message netPower must be finite"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        detail = f"{label}: {error}"
        if len(self.input_read_errors) < 10 and detail not in self.input_read_errors:
            self.input_read_errors.append(detail)
        if status == "ERROR":
            self.input_error_count += 1
            self.input_read_status = "ERROR"
            if len(self.read_errors) < 10 and detail not in self.read_errors:
                self.read_errors.append(detail)
        elif self.input_read_status != "ERROR":
            self.input_read_status = status
        return 0.0

    def Reset(self, CurrentSimNanos: int) -> None:
        self.last_electrical_input_w = 0.0
        self.last_heat_output_w = 0.0
        self.last_heater_heat_w = 0.0
        self.cumulative_electrical_energy_j = 0.0
        self.cumulative_heat_energy_j = 0.0
        self.last_source_power_w.clear()
        self.last_source_average_power_w.clear()
        self.cumulative_source_electrical_energy_j.clear()
        self.cumulative_source_heat_energy_j.clear()
        self._last_ns = None
        self.input_read_status = "VALID"
        self.input_read_errors.clear()
        self.input_error_count = 0
        self.read_errors.clear()
        if self.power_sampler is not None:
            self._sampled_consumed_energy_j = [0.0] * self.power_sampler.input_count
        self.UpdateState(CurrentSimNanos)

    def UpdateState(self, CurrentSimNanos: int) -> None:
        if self._last_ns is None:
            dt = 0.0
        else:
            dt = max(0.0, float(CurrentSimNanos - self._last_ns) * macros.NANO2SEC)
        self._last_ns = int(CurrentSimNanos)

        electrical_w = 0.0
        heat_w = 0.0
        heater_heat_w = 0.0
        # A recovered source must not erase an earlier invalid native interval.
        self.input_read_status = "ERROR" if self.input_error_count else "VALID"
        self.input_read_errors.clear()
        self.last_source_power_w.clear()
        self.last_source_average_power_w.clear()
        sampler = self.power_sampler
        if sampler is not None:
            sampler.advance_to(int(CurrentSimNanos))
        for index, (efficiency, label) in enumerate(zip(self.efficiency_factors, self.source_labels)):
            if sampler is not None and index < sampler.input_count:
                source_w = sampler.held_power_w[index]
                energy_j = sampler.energy_j[index] - self._sampled_consumed_energy_j[index]
                self._sampled_consumed_energy_j[index] = sampler.energy_j[index]
                average_w = energy_j / dt if dt > 0.0 else source_w
            else:
                source_w = self._read_power(index, int(CurrentSimNanos))
                energy_j = source_w * dt
                average_w = source_w
            source_heat_j = energy_j * efficiency
            electrical_w += average_w
            heat_w += average_w * efficiency
            if label.startswith("heater."):
                heater_heat_w += average_w * efficiency
            self.last_source_power_w[label] = self.last_source_power_w.get(label, 0.0) + source_w
            self.last_source_average_power_w[label] = self.last_source_average_power_w.get(label, 0.0) + average_w
            self.cumulative_source_electrical_energy_j[label] = (
                self.cumulative_source_electrical_energy_j.get(label, 0.0) + energy_j
            )
            self.cumulative_source_heat_energy_j[label] = (
                self.cumulative_source_heat_energy_j.get(label, 0.0) + source_heat_j
            )

        self.last_electrical_input_w = electrical_w
        self.last_heat_output_w = heat_w
        self.last_heater_heat_w = heater_heat_w
        self.cumulative_electrical_energy_j += electrical_w * dt
        self.cumulative_heat_energy_j += heat_w * dt

        output = messaging.PowerNodeUsageMsgPayload()
        output.netPower = -abs(heat_w)
        self.heatOutMsg.write(output, CurrentSimNanos, self.moduleID)

    def recorder(self, period):
        return self.logger(("last_heater_heat_w",), period)


class ThermalNetworkSysModel(sysModel.SysModel):
    """Integrated thermal network system model."""

    def __init__(
        self,
        config: ThermalNetworkConfig,
        *,
        external_power_inputs_by_node: dict[str, list[tuple[object, float, str]]] | None = None,
        eclipse_msg=None,
    ):
        super().__init__()
        self.ModelTag = "ThermalNetwork"
        self.config = config
        self.external_power_inputs_by_node = {
            str(node): list(inputs)
            for node, inputs in (external_power_inputs_by_node or {}).items()
        }
        self.eclipse_msg = eclipse_msg
        self.nodes: dict[str, ThermalNode] = {}
        self.heaters: dict[str, ThermalHeater] = {}
        self.heaters_by_target: dict[str, list[ThermalHeater]] = {}
        self.radiators: dict[str, ThermalRadiator] = {}
        self.power_bridges: dict[str, ThermalPowerBridge] = {}
        self.solar_input: SolarHeatInput | None = None
        self.radiative_environment = None
        self._last_ns: int | None = None
        self.trace: list[ThermalNetworkTraceRow] = []
        self.read_errors: list[str] = []

        self._conduction_paths: list[tuple[str, str, float]] = []
        for path in config.conduction_paths:
            self._conduction_paths.append((path.from_node, path.to_node, path.conductance_w_per_k))

        self.thermalStatusOutMsg = messaging.DeviceStatusMsg()

    def build(self, sim, task_name: str) -> None:
        for name, params in self.config.nodes.items():
            node = ThermalNode(name, params)
            self.nodes[name] = node
            sim.AddModelToTask(task_name, node)

        if self.config.heaters:
            for node_name, params in self.config.heaters.items():
                if node_name in self.nodes:
                    heater = ThermalHeater(node_name, params)
                    sensor = params.sensor_node or node_name
                    target = params.target_node or node_name
                    if sensor not in self.nodes or target not in self.nodes:
                        raise ValueError(f"{node_name} 加热器的测点或受热节点未装配")
                    heater.set_node(self.nodes[sensor])
                    self.heaters[node_name] = heater
                    self.heaters_by_target.setdefault(target, []).append(heater)
                    sim.AddModelToTask(task_name, heater)

        if self.config.radiators:
            for node_name, params in self.config.radiators.items():
                if node_name in self.nodes:
                    radiator = ThermalRadiator(
                        node_name, params, sink_temp_k=self.config.sink_temp_k
                    )
                    radiator.set_node(self.nodes[node_name])
                    self.radiators[node_name] = radiator
                    sim.AddModelToTask(task_name, radiator)

        if self.config.solar_panels:
            self.solar_input = SolarHeatInput(self.config)
            if self.eclipse_msg is not None:
                self.solar_input.eclipseInMsg.subscribeTo(self.eclipse_msg)
            sim.AddModelToTask(task_name, self.solar_input)

        # One reader may subscribe to only one source message.  Build an explicit
        # node-local aggregation bridge so EPS heat and heater thermal output are
        # both applied without overwriting either connection.
        for node_name, node in self.nodes.items():
            bridge = ThermalPowerBridge(node_name)
            for power_msg, efficiency, label in self.external_power_inputs_by_node.get(node_name, []):
                bridge.add_power_input(power_msg, efficiency, source_label=label)
            for heater in self.heaters_by_target.get(node_name, ()):
                # Heater.powerOutMsg is already the deposited thermal power after
                # heater efficiency, so no second efficiency factor is applied.
                bridge.add_power_input(heater.powerOutMsg, 1.0, source_label=f"heater.{heater.name}")
            if bridge.powerInMsgs:
                self.power_bridges[node_name] = bridge
                # A node integrates the completed interval on this activation;
                # its interval-average input must be published before it runs.
                sim.AddModelToTask(task_name, bridge, None, 1)
                node.heatInMsg.subscribeTo(bridge.heatOutMsg)

    def Reset(self, CurrentSimNanos: int) -> None:
        self.trace.clear()
        self.read_errors.clear()
        self._last_ns = None
        # Publish a valid aggregate state at reset so downstream gates and
        # recorders never interpret the unwritten DeviceStatus default (0) as
        # an actual over-temperature condition at t=0.
        status_msg = messaging.DeviceStatusMsgPayload()
        status_msg.deviceStatus = int(all(node.thermal_safe for node in self.nodes.values()))
        self.thermalStatusOutMsg.write(status_msg, CurrentSimNanos, self.moduleID)

    def UpdateState(self, CurrentSimNanos: int) -> None:
        if self._last_ns is None:
            _dt = 0.0
        else:
            _dt = max(0.0, float(CurrentSimNanos - self._last_ns) * macros.NANO2SEC)
        self._last_ns = CurrentSimNanos

        self._compute_conduction()
        if self.radiative_environment is not None:
            self.radiative_environment.apply(self, CurrentSimNanos)
        self._compute_radiation()
        self._compute_solar()

        for name, node in self.nodes.items():
            heaters = self.heaters_by_target.get(name, ())
            heater_on = any(heater._heater_on for heater in heaters)
            heater_power = sum(heater.last_heat_power_w for heater in heaters)
            radiator_on = self.radiators[name]._radiator_on if name in self.radiators else False
            radiator_rejected = self.radiators[name].rejected_heat_w if name in self.radiators else 0.0

            self.trace.append(ThermalNetworkTraceRow(
                time_s=float(CurrentSimNanos) * macros.NANO2SEC,
                node_name=name,
                temp_k=node.temp_k,
                heat_input_w=node.last_heat_input_w,
                heater_on=heater_on,
                heater_power_w=heater_power,
                radiator_on=radiator_on,
                radiator_rejected_w=radiator_rejected,
                conduction_in_w=node._conduction_in_w,
                conduction_out_w=node._conduction_out_w,
                solar_heat_w=node._solar_heat_w,
                radiation_heat_w=node._radiation_heat_w,
                thermal_safe=node.thermal_safe,
                direct_solar_heat_w=(self.radiative_environment.last_heat.get(name, {}).get('solar_heat_w', 0.) if self.radiative_environment else 0.),
                albedo_heat_w=(self.radiative_environment.last_heat.get(name, {}).get('albedo_heat_w', 0.) if self.radiative_environment else 0.),
                earth_ir_heat_w=(self.radiative_environment.last_heat.get(name, {}).get('earth_ir_heat_w', 0.) if self.radiative_environment else 0.),
                electrical_extracted_w=(self.radiative_environment.last_heat.get(name, {}).get('electrical_extracted_w', 0.) if self.radiative_environment else 0.),
                radiator_surface=self.radiators[name].surface_result if name in self.radiators else None,
            ))

        for name, node in self.nodes.items():
            if node.input_read_status == "ERROR":
                item = f"node.{name}: {node.input_read_error or 'thermal power input read failure'}"
                if item not in self.read_errors:
                    self.read_errors.append(item)
        for name, bridge in self.power_bridges.items():
            if bridge.input_read_status == "ERROR":
                for error in bridge.input_read_errors or ["thermal power bridge input read failure"]:
                    item = f"bridge.{name}: {error}"
                    if item not in self.read_errors:
                        self.read_errors.append(item)
        for name, heater in self.heaters.items():
            if heater.enable_read_status == "ERROR":
                item = f"heater.{name}: {heater.enable_read_error or 'heater enable read failure'}"
                if item not in self.read_errors:
                    self.read_errors.append(item)
        if self.solar_input is not None and self.solar_input.input_read_status == "ERROR":
            item = f"solar_input: {self.solar_input.input_read_error or 'eclipse read failure'}"
            if item not in self.read_errors:
                self.read_errors.append(item)

        all_safe = all(node.thermal_safe for node in self.nodes.values())
        status_msg = messaging.DeviceStatusMsgPayload()
        status_msg.deviceStatus = int(all_safe)
        self.thermalStatusOutMsg.write(status_msg, CurrentSimNanos, self.moduleID)

    def _compute_conduction(self) -> None:
        for from_node, to_node, conductance in self._conduction_paths:
            if from_node in self.nodes and to_node in self.nodes:
                temp_diff = self.nodes[from_node].temp_k - self.nodes[to_node].temp_k
                heat_w = conductance * temp_diff
                self.nodes[from_node]._conduction_out_w += heat_w
                self.nodes[to_node]._conduction_in_w += heat_w

    def _compute_radiation(self) -> None:
        for name, node in self.nodes.items():
            radiation_heat = (
                _SIGMA
                * node.params.emissivity
                * node.params.surface_area_m2
                * (self.config.sink_temp_k ** 4 - node.temp_k ** 4)
            )
            node._radiation_heat_w += radiation_heat

            if name in self.radiators:
                radiator = self.radiators[name]
                node._radiation_heat_w -= (radiator.surface_result[1] if radiator.surface_result is not None
                                           else radiator.rejected_heat_w)

    def _compute_solar(self) -> None:
        if self.solar_input and self.solar_input._shadow_factor > 0:
            for name, node in self.nodes.items():
                solar_heat = (
                    self.config.sun_power_w_per_m2
                    * node.params.absorptivity
                    * node.params.surface_area_m2
                    * self.solar_input._shadow_factor
                )
                node._solar_heat_w += solar_heat


def run_thermal_network_simulation(
    config: ThermalNetworkConfig,
    eclipse_factor: float = 1.0,
) -> tuple[ThermalNetworkSummary, list[ThermalNetworkTraceRow]]:
    """Run thermal network simulation.
    
    Args:
        config: Thermal network configuration
        eclipse_factor: Eclipse factor (0=full eclipse, 1=full sun)
    
    Returns:
        Tuple of summary and trace data
    """
    sim = SimulationBaseClass.SimBaseClass()
    process = sim.CreateNewProcess("thermalNetworkProcess")
    task_name = "thermalNetworkTask"
    process.addTask(sim.CreateNewTask(task_name, macros.sec2nano(float(config.step_s))))

    network = ThermalNetworkSysModel(config)
    network.build(sim, task_name)

    if network.solar_input:
        network.solar_input.set_external_shadow_factor(eclipse_factor)

    sim.AddModelToTask(task_name, network)

    sim.InitializeSimulation()
    sim.ConfigureStopTime(macros.sec2nano(float(config.duration_s)))
    sim.ExecuteSimulation()

    final_temps = {name: node.temp_k for name, node in network.nodes.items()}
    min_temps = {name: min(r.temp_k for r in network.trace if r.node_name == name) for name in network.nodes}
    max_temps = {name: max(r.temp_k for r in network.trace if r.node_name == name) for name in network.nodes}
    
    heater_counts = {name: sum(1 for r in network.trace if r.node_name == name and r.heater_on) for name in config.heaters}
    radiator_counts = {name: sum(1 for r in network.trace if r.node_name == name and r.radiator_on) for name in config.radiators}
    
    unsafe_count = sum(1 for r in network.trace if not r.thermal_safe)
    unsafe_nodes = list(set(r.node_name for r in network.trace if not r.thermal_safe))
    
    status = "PASS" if unsafe_count == 0 else "WARNING" if unsafe_count < len(network.trace) * 0.1 else "FAIL"

    summary = ThermalNetworkSummary(
        duration_s=float(config.duration_s),
        step_s=float(config.step_s),
        sample_count=len(network.trace),
        final_temps_k=final_temps,
        min_temps_k=min_temps,
        max_temps_k=max_temps,
        heater_activation_count=heater_counts,
        radiator_activation_count=radiator_counts,
        unsafe_sample_count=unsafe_count,
        unsafe_nodes=unsafe_nodes,
        status=status,
    )

    return summary, network.trace


def write_thermal_network_dataset(output_dir: str | Path, config: ThermalNetworkConfig) -> dict[str, str]:
    """Write thermal network simulation results to files."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    profiles = [
        ("full_sun", 1.0),
        ("partial_eclipse", 0.5),
        ("full_eclipse", 0.0),
    ]

    all_summaries = []
    all_rows: list[ThermalNetworkTraceRow] = []

    for profile_name, eclipse_factor in profiles:
        summary, rows = run_thermal_network_simulation(config, eclipse_factor=eclipse_factor)
        summary_dict = asdict(summary)
        summary_dict["profile_name"] = profile_name
        summary_dict["eclipse_factor"] = eclipse_factor
        all_summaries.append(summary_dict)
        all_rows.extend(rows)

    summary_path = output_dir / "thermal_network_summary.json"
    trace_path = output_dir / "thermal_network_trace.csv"
    manifest_path = output_dir / "thermal_network_manifest.json"

    summary_payload = {
        "dataset_type": "thermal_network",
        "profile_count": len(profiles),
        "profiles": [p[0] for p in profiles],
        "summaries": all_summaries,
        "overall_status": "PASS" if all(s["status"] == "PASS" for s in all_summaries) else "FAIL",
    }

    summary_path.write_text(json.dumps(summary_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    with trace_path.open("w", newline="", encoding="utf-8") as f:
        fields = list(ThermalNetworkTraceRow.__annotations__.keys())
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in all_rows:
            writer.writerow(asdict(row))

    manifest = {
        "dataset_type": "thermal_network",
        "files": {"summary": summary_path.name, "trace": trace_path.name},
        "summary": summary_payload,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {"summary": str(summary_path), "trace": str(trace_path), "manifest": str(manifest_path)}
