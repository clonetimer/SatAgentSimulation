"""Persistent runtimes for native EPS, Comm/Data and propulsion models."""
from __future__ import annotations

from dataclasses import replace
from math import isfinite
from typing import Any

from subsystems.native_degradation import degradation_fields_at
from subsystems.runtime_injection import AppliedFaultHistory

from .models import Telecommand


class NativeFaultSchedule(AppliedFaultHistory):
    def __init__(self, specs=(), degradation_specs=()):
        super().__init__(specs)
        self.specs = specs
        self.degradation_specs = degradation_specs
        self.temporary = None

    def attach(self, context):
        from subsystems.runtime_injection import attach_degradation_runtime_events, prepare_frame_degradations

        if self.specs:
            self._register(context, self.specs)
        if self.degradation_specs:
            names = attach_degradation_runtime_events(context, self.degradation_specs)
            if not names or context.base_parameters["unsupported_degradation_update_specs"]:
                raise ValueError("当前分系统配置不支持所选退化")
        # The task graph must be fixed before Basilisk initializes the runtime.
        prepare_frame_degradations(context)

    def inject_event(self, context, runtime, event, kind, effect, compile_degradation):
        from subsystems.runtime_injection import partition_direct_runtime_specs_with_scope

        if context is None:
            raise ValueError("分系统尚未启动")
        event_id = event.get("id")
        start, end = event.get("start_s"), event.get("end_s")
        config = runtime.config
        if (not isinstance(event_id, str) or not event_id or kind not in ("fault", "degradation")
                or any(type(t) not in (float, int) or not isfinite(t) for t in (start, end))
                or start < runtime.current_time_s - 1e-9 or end <= start
                or (not runtime.continuous and end > config.duration_s + 1e-9)):
            raise ValueError("请检查临时事件的编号、类型和起止时刻")
        units = context.modules.get("thruster_effects")
        if (any(s["degradation_event_id"] == event_id for s in self.degradation_specs)
                or (units and any(e.event_id == event_id for e in units.events))):
            raise ValueError("临时事件编号已存在")
        if units is not None and event.get("effect") != effect:
            return units.inject(event, kind)
        if kind != "degradation" or event.get("effect") != effect:
            raise ValueError("当前分系统不支持所选退化")
        if getattr(runtime, "_fault_active", False):
            raise ValueError("当前有持续故障")
        specs = tuple({**spec, "event_name": event_id + "." + spec["event_name"]}
                      for spec in compile_degradation([event], config.step_s))
        supported, unsupported, _ = partition_direct_runtime_specs_with_scope(context, specs)
        if unsupported or not supported:
            raise ValueError("当前分系统配置不支持所选退化")
        context.base_parameters["degradation_model"].add(supported)
        self.degradation_specs = (*self.degradation_specs, *supported)

    @staticmethod
    def _register(context, specs):
        from subsystems.runtime_injection import attach_fault_runtime_events, partition_direct_runtime_specs_with_scope

        supported, unsupported, out_of_scope = partition_direct_runtime_specs_with_scope(context, specs)
        if unsupported or out_of_scope or len(supported) != len(specs):
            raise ValueError("当前分系统配置不支持所选故障的全部作用项")
        return attach_fault_runtime_events(context, specs)

    def inject(self, context, command, start_s, config, continuous, compile_fault):
        if context is None:
            raise ValueError("分系统尚未启动")
        end_s = round(start_s + command.parameters["duration_s"], 9)
        if end_s - start_s <= config.step_s:
            raise ValueError("故障持续时间须大于积分步长")
        if not continuous and end_s > config.duration_s + 1e-9:
            raise ValueError("故障结束时刻超过限时会话时长")
        if self.temporary is not None:
            raise ValueError("上一条临时故障尚未解除")
        pending_starts = [row["time_s"] for row in self.specs if row["phase"] == "start"]
        pending_ends = [row["time_s"] for row in self.specs if row["phase"] == "end"]
        for start, end in zip(sorted(set(pending_starts)),
                              [*sorted(set(pending_ends)), float("inf")]):
            if start <= end_s and end >= start_s:
                raise ValueError("临时故障与预设故障时间重叠")
        specs = compile_fault([{**command.parameters, "start_s": start_s, "end_s": end_s}], None)
        if context.subsystem == "propulsion":
            specs = tuple(row for row in specs if row["component"] == "thruster")
        prefix = "interactive:" + command.command_id
        specs = tuple({**row, "event_name": prefix + "." + row["event_name"]} for row in specs)
        names = self._register(context, specs)
        self.event_ids.update((row["event_name"], prefix) for row in specs)
        self.temporary = (prefix, end_s, names)

    def start_batch(self, context):
        if context.base_parameters.get("runtime_injection_records"):
            records = context.base_parameters.get("runtime_injection_records", [])
            for record in records:
                if record.event_name in self.event_ids:
                    self.records.append(record)
                elif not record.applied_to_basilisk:
                    raise RuntimeError(f"分系统退化未生效: {record.event_name}")
            records.clear()

    def fields_at(self, time_s, legacy_active=False):
        fault_ids = self.ids_at(time_s)
        fault_active = bool(fault_ids) or legacy_active
        degradation = degradation_fields_at(self.degradation_specs, time_s)
        return {
            "label.fault_active": fault_active,
            **degradation,
            "event.active_fault_ids": fault_ids,
            "label.health_state": "fault" if fault_active else ("degraded" if degradation["label.degradation_active"] else "nominal"),
        }

    def retire(self, context, stop_time_s):
        if self.degradation_specs:
            self.degradation_specs = tuple(
                s for s in self.degradation_specs if s["end_s"] is None or stop_time_s <= s["end_s"] + 1e-9
            )
        units = context.modules.get("thruster_effects")
        if units is not None and units.events:
            units.events = tuple(e for e in units.events if e.end_s is None or stop_time_s <= e.end_s + 1e-9)
            units.seen.intersection_update(e.event_id for e in units.events)
        if self.temporary is None or stop_time_s <= self.temporary[1] + 1e-9:
            return
        prefix, _, names = self.temporary
        if any(name.startswith(prefix + ".") for name in self.active.values()) or self.records:
            return
        for name in names:
            context.simulation.eventMap.pop(name, None)
        for name in tuple(self.event_ids):
            if name.startswith(prefix + "."):
                del self.event_ids[name]
        params = context.base_parameters
        params["registered_fault_runtime_events"] = tuple(
            name for name in params["registered_fault_runtime_events"] if name not in names
        )
        params["fault_event_specs"] = tuple(
            row for row in params["fault_event_specs"] if not row["event_name"].startswith(prefix + ".")
        )
        self.temporary = None


class EpsPersistentRuntime:
    capability_id = "subsystem.eps.unified_native.v1"

    def __init__(self, config: Any, *, continuous: bool = False, fault_specs=(), degradation_specs=()) -> None:
        self.config = config
        self.continuous = continuous
        self._faults = NativeFaultSchedule(fault_specs, degradation_specs)
        self._ctx: Any = None
        self._macros: Any = None
        self._time_s = 0.0
        self._emitted = 0
        self._pending_delta: tuple[dict[str, Any], ...] = ()
        self._fault_active = False
        self._closed = False

    @property
    def current_time_s(self) -> float:
        return self._time_s

    def prepare(self) -> None:
        if self._ctx is not None or self._closed:
            raise RuntimeError("EPS runtime cannot be prepared")
        from Basilisk.utilities import macros
        from subsystems.eps.builder import build_eps_basilisk_sim

        self._ctx = build_eps_basilisk_sim(self.config)
        self._faults.attach(self._ctx)
        self._ctx.simulation.InitializeSimulation()
        self._macros = macros

    @staticmethod
    def _public(row: Any) -> dict[str, Any]:
        from subsystems.eps.runner import _eps_public_row

        return _eps_public_row(row)

    def advance_to(self, stop_time_s: float) -> tuple[dict[str, Any], ...]:
        if self._ctx is None or self._closed:
            raise RuntimeError("EPS runtime is not active")
        stop_time_s = float(stop_time_s)
        if stop_time_s <= self._time_s or (not self.continuous and stop_time_s > float(self.config.duration_s)):
            raise ValueError("stop time must increase within EPS duration")
        self._ctx.simulation.ConfigureStopTime(self._macros.sec2nano(stop_time_s))
        self._ctx.simulation.ExecuteSimulation()
        from subsystems.eps.runner import _eps_rows_from_recorders

        rows = _eps_rows_from_recorders(self._ctx.recorders, self.config, self._ctx.modules["pdu"])
        self._faults.start_batch(self._ctx)
        self._pending_delta = tuple({**self._public(row), **self._faults.fields_at(row.time_s, self._fault_active)}
                                    for row in rows[self._emitted:])
        self._faults.retire(self._ctx, stop_time_s)
        if self.continuous:
            for recorder in self._ctx.recorders.values():
                recorder.clear()
            self._ctx.modules["pdu"].trace.clear()
        else:
            self._emitted = len(rows)
        self._time_s = stop_time_s
        return self._pending_delta

    def inject_event(self, event, kind):
        from sat_sim.adapters.subsystem_eps_unified_native import eps_degradation_specs

        self._faults.inject_event(self._ctx, self, event, kind, "energy_margin_degradation", eps_degradation_specs)

    def apply_command(self, command: Telecommand) -> None:
        if command.operation == "session.event.inject":
            from .event_commands import apply_runtime_event

            return apply_runtime_event(self, command)
        if self._ctx is None or self._closed:
            raise RuntimeError("EPS runtime is not active")
        params = command.parameters
        if command.operation == "eps.load.set":
            load = {"downlink": "comm"}.get(str(params["load_id"]), str(params["load_id"]))
            self._ctx.modules[f"{load}_request"].requested = bool(params["enabled"])
        elif command.operation == "eps.protection.set":
            pdu = self._ctx.modules["pdu"]
            if bool(params["enabled"]):
                pdu.config = replace(
                    pdu.config,
                    payload_min_soc=self.config.payload_min_soc,
                    comm_min_soc=self.config.comm_min_soc,
                    heater_min_soc=self.config.heater_min_soc,
                    adcs_min_soc=self.config.adcs_min_soc,
                )
            else:
                pdu.config = replace(pdu.config, payload_min_soc=0.0, comm_min_soc=0.0, heater_min_soc=0.0, adcs_min_soc=0.0)
        elif command.operation == "eps.temporary.fault.inject":
            from sat_sim.adapters.subsystem_eps_unified_native import eps_fault_specs, validate_eps_branch_trip

            if self._fault_active:
                raise ValueError("当前有持续故障")
            if params.get("effect") == "eps_branch_trip":
                validate_eps_branch_trip(params, self.config)
            self._faults.inject(self._ctx, command, self._time_s, self.config, self.continuous, eps_fault_specs)
        elif command.operation == "eps.fault.inject":
            if self._faults.temporary:
                raise ValueError("上一条临时故障尚未解除")
            severity = max(0.0, min(float(params["severity"]), 1.0))
            if params["fault_id"] == "battery_capacity_loss":
                self._ctx.modules["battery"].storageCapacity = float(self.config.battery_capacity_wh) * 3600.0 * (1.0 - severity)
            elif params["fault_id"] == "solar_array_degradation":
                solar = self._ctx.modules["solar_power_node"]
                # SimpleSolarPanel recomputes nodePowerOut at each step.
                if hasattr(solar, "panelEfficiency"):
                    solar.panelEfficiency = float(self.config.solar_efficiency) * (1.0 - severity)
                elif hasattr(solar, "nodePowerOut"):
                    solar.nodePowerOut = abs(float(self.config.solar_power_w)) * (1.0 - severity) if self.config.solar_panel_enabled else 0.0
                else:
                    raise ValueError("当前太阳电池阵模型不支持功率退化")
            self._fault_active = True
        else:
            raise ValueError(f"operation has no EPS runtime adapter: {command.operation}")

    def read_delta(self) -> tuple[dict[str, Any], ...]:
        rows, self._pending_delta = self._pending_delta, ()
        return rows

    def finalize(self) -> dict[str, Any]:
        if self._ctx is None:
            raise RuntimeError("EPS runtime was not prepared")
        self._closed = True
        self._ctx = None
        return {"persistent_instance": True, "capability_id": self.capability_id, "final_sim_time_s": self._time_s}

    def abort(self) -> None:
        self._closed = True
        self._ctx = None


class CommDataPersistentRuntime:
    capability_id = "subsystem.comm_data.unified_native.v1"

    def __init__(self, config: Any, *, continuous: bool = False, fault_specs=(), degradation_specs=()) -> None:
        self.config = config
        self.continuous = continuous
        self._faults = NativeFaultSchedule(fault_specs, degradation_specs)
        self._ctx: Any = None
        self._macros: Any = None
        self._time_s = 0.0
        self._emitted = 0
        self._pending_delta: tuple[dict[str, Any], ...] = ()
        self._pending_generate_bits: float | None = None
        self._fault_active = False
        self._closed = False

    @property
    def current_time_s(self) -> float:
        return self._time_s

    def prepare(self) -> None:
        if self._ctx is not None or self._closed:
            raise RuntimeError("Comm/Data runtime cannot be prepared")
        from Basilisk.utilities import macros
        from subsystems.comm_data.builder import build_comm_data_basilisk_sim

        self._ctx = build_comm_data_basilisk_sim(self.config)
        self._faults.attach(self._ctx)
        self._ctx.simulation.InitializeSimulation()
        self._macros = macros

    @staticmethod
    def _public(row: Any) -> dict[str, Any]:
        return {
            "time_s": row.time_s,
            **row.radio,
            "comm_data.instrument_baud_bps": row.instrument_baud_bps,
            "comm_data.storage_level_bits": row.storage_level_bits,
            "comm_data.storage_capacity_bits": row.storage_capacity_bits,
            "comm_data.transmitter_baud_bps": row.transmitter_baud_bps,
            "comm_data.native_storage_drain_enabled": row.native_storage_drain_enabled,
            "comm_data.transmitter_storage_node_baud_bps": row.transmitter_storage_node_baud_bps,
        }

    def advance_to(self, stop_time_s: float) -> tuple[dict[str, Any], ...]:
        if self._ctx is None or self._closed:
            raise RuntimeError("Comm/Data runtime is not active")
        stop_time_s = float(stop_time_s)
        if stop_time_s <= self._time_s or (not self.continuous and stop_time_s > float(self.config.duration_s)):
            raise ValueError("stop time must increase within Comm/Data duration")
        instrument = self._ctx.modules["instrument"]
        if self._pending_generate_bits is not None:
            instrument.nodeBaudRate = self._pending_generate_bits / max(stop_time_s - self._time_s, float(self.config.step_s))
        self._ctx.simulation.ConfigureStopTime(self._macros.sec2nano(stop_time_s))
        self._ctx.simulation.ExecuteSimulation()
        if self._pending_generate_bits is not None:
            instrument.nodeBaudRate = float(self.config.instrument_baud_bps)
            self._pending_generate_bits = None
        from subsystems.comm_data.runner import _comm_rows_from_recorders

        transmitter_baud = float(self._ctx.base_parameters["transmitter_storage_node_baud_bps"])
        rows = _comm_rows_from_recorders(self._ctx.recorders, self.config, transmitter_baud)
        self._faults.start_batch(self._ctx)
        self._pending_delta = tuple({**self._public(row), **self._faults.fields_at(row.time_s, self._fault_active)}
                                    for row in rows[self._emitted:])
        self._faults.retire(self._ctx, stop_time_s)
        if self.continuous:
            for recorder in self._ctx.recorders.values():
                recorder.clear()
        else:
            self._emitted = len(rows)
        self._time_s = stop_time_s
        return self._pending_delta

    def inject_event(self, event, kind):
        from sat_sim.adapters.subsystem_comm_data_unified_native import comm_data_degradation_specs

        self._faults.inject_event(self._ctx, self, event, kind, "transmitter_rate_degradation", comm_data_degradation_specs)

    def apply_command(self, command: Telecommand) -> None:
        if command.operation == "session.event.inject":
            from .event_commands import apply_runtime_event

            return apply_runtime_event(self, command)
        if self._ctx is None or self._closed:
            raise RuntimeError("Comm/Data runtime is not active")
        params = command.parameters
        if command.operation == "comm_data.generate":
            self._pending_generate_bits = float(params["bits"])
        elif command.operation == "comm_data.queue.set":
            from subsystems.comm_data.installed_queues import InstalledStorageQueues

            storage = self._ctx.modules.get("storage")
            if not isinstance(storage, InstalledStorageQueues):
                raise ValueError("当前会话未配置下传队列")
            storage.request_queue(params["queue"])
        elif command.operation == "comm_data.modcod.set":
            radio = self._ctx.modules.get("installed_radio")
            if radio is None or radio.modcod is None:
                raise ValueError("当前会话未启用调制编码模型")
            radio.modcod.request_profile(params["profile"])
        elif command.operation == "comm_data.station.set":
            from subsystems.comm_data.installed_radio import GroundStationSelector

            selector = self._ctx.modules.get("ground_station")
            if not isinstance(selector, GroundStationSelector):
                raise ValueError("当前会话未配置多站选择")
            selector.request_station(params["station"])
        elif command.operation == "comm_data.downlink.set":
            enabled = bool(params["enabled"])
            rate = abs(float(params["rate_bps"]))
            if self.config.partition_settings and "installed_radio" not in self._ctx.modules:
                rate = min(rate, self._ctx.modules["storage"].read_limit_bps)
            self._ctx.modules["transmitter"].nodeBaudRate = -rate if enabled else 0.0
            startup = self._ctx.modules.get("transmitter_startup")
            if startup is not None:
                startup.requested = startup.drain_enabled = enabled
        elif command.operation == "comm_data.temporary.fault.inject":
            from sat_sim.adapters.subsystem_comm_data_unified_native import comm_data_fault_specs

            if self._fault_active:
                raise ValueError("当前有持续故障")
            self._faults.inject(self._ctx, command, self._time_s, self.config, self.continuous, comm_data_fault_specs)
        elif command.operation == "comm_data.fault.inject":
            if self._faults.temporary:
                raise ValueError("上一条临时故障尚未解除")
            self._ctx.modules["transmitter"].nodeBaudRate = 0.0
            self._fault_active = True
        else:
            raise ValueError(f"operation has no Comm/Data runtime adapter: {command.operation}")

    def read_delta(self) -> tuple[dict[str, Any], ...]:
        rows, self._pending_delta = self._pending_delta, ()
        return rows

    def finalize(self) -> dict[str, Any]:
        if self._ctx is None:
            raise RuntimeError("Comm/Data runtime was not prepared")
        self._closed = True
        self._ctx = None
        return {"persistent_instance": True, "capability_id": self.capability_id, "final_sim_time_s": self._time_s}

    def abort(self) -> None:
        self._closed = True
        self._ctx = None


class PropulsionPersistentRuntime:
    capability_id = "subsystem.propulsion.unified_native.v1"

    def __init__(self, spec, continuous, fault_specs=(), degradation_specs=()):
        from sat_sim.adapters.subsystem_propulsion_unified_native import (
            PropulsionUnifiedNativeAdapter, propulsion_config, propulsion_unit_events,
        )

        issues = PropulsionUnifiedNativeAdapter().validate(spec)
        if issues:
            raise ValueError(", ".join(issue.message for issue in issues))
        self.config = propulsion_config(spec)
        self.unit_events = propulsion_unit_events(spec)
        self.continuous = continuous
        self.current_time_s = 0.
        self.ctx = None
        self.pending = ()
        self._faults = NativeFaultSchedule(fault_specs, degradation_specs)

    def prepare(self):
        from sat_sim.bsk_engine.installed_thrusters import attach_thruster_effects
        from subsystems.propulsion.builder import build_propulsion_basilisk_sim

        self.ctx = build_propulsion_basilisk_sim(native_config=self.config)
        attach_thruster_effects(self.ctx, self.unit_events)
        self._faults.attach(self.ctx)
        self.ctx.simulation.InitializeSimulation()

    def advance_to(self, stop_time_s):
        from Basilisk.utilities import macros
        from sat_sim.bsk_engine.installed_thrusters import thruster_event_fields
        from subsystems.propulsion.runner import propulsion_recorder_rows

        if self.ctx is None or stop_time_s <= self.current_time_s or (not self.continuous and stop_time_s > self.config.duration_s):
            raise ValueError("invalid propulsion runtime advance")
        self.ctx.simulation.ConfigureStopTime(macros.sec2nano(stop_time_s))
        self.ctx.simulation.ExecuteSimulation()
        self._faults.start_batch(self.ctx)
        events = self.ctx.modules["thruster_effects"].events
        forces = [self.ctx.recorders[f"thruster_{i}"].thrustForce for i in range(self.config.thruster_count)]
        ratings = [self.ctx.recorders[f"thruster_{i}"].maxThrust for i in range(self.config.thruster_count)]
        nominal = self.config.installed_geometry.thrust_n
        self.pending = tuple({
            "time_s": row.time_s,
            **{"propulsion." + key: value for key, value in vars(row).items() if key != "time_s"},
            **{f"propulsion.thrust_force_n_{i}": float(series[index]) for i, series in enumerate(forces)},
            **{f"propulsion.thruster_available_ratio_{i}": float(series[index]) / nominal[i]
               if nominal[i] else 0.0 for i, series in enumerate(ratings)},
            **thruster_event_fields(events, row.time_s, self._faults.fields_at(row.time_s)),
        } for index, row in enumerate(propulsion_recorder_rows(self.ctx)))
        self._faults.retire(self.ctx, stop_time_s)
        for rec in self.ctx.recorders.values():
            rec.clear()
        self.current_time_s = stop_time_s
        return self.pending

    def read_delta(self):
        rows, self.pending = self.pending, ()
        return rows

    def inject_event(self, event, kind):
        from sat_sim.adapters.subsystem_propulsion_unified_native import propulsion_degradation_specs

        self._faults.inject_event(self.ctx, self, event, kind, "performance_degradation", propulsion_degradation_specs)

    def apply_command(self, command):
        if command.operation == "session.event.inject":
            from .event_commands import apply_runtime_event

            return apply_runtime_event(self, command)
        if command.operation != "propulsion.temporary.fault.inject":
            raise ValueError("推进分系统仅支持临时故障指令")
        from sat_sim.adapters.subsystem_propulsion_unified_native import propulsion_fault_specs

        self._faults.inject(self.ctx, command, self.current_time_s, self.config, self.continuous, propulsion_fault_specs)

    def abort(self):
        self.ctx = None

    def finalize(self):
        self.abort()
        return {"persistent_instance": True, "capability_id": self.capability_id, "final_sim_time_s": self.current_time_s}
