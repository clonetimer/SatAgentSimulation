"""Basilisk helpers for the battery component."""
from __future__ import annotations
from utils.runtime_diagnostics import DiagnosticCategory, record_runtime_diagnostic
from .schemas import BatteryNativeConfig

import csv
import json
import math
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Iterable

from .model import (
    apply_battery_config_faults,
    battery_terminal_power_w,
    build_nominal_battery_config,
    initialize_battery,
    simulate_battery_power_profile,
    step_battery,
)
from .schemas import BatteryConfig, BatteryProfileResult, BatteryState


_messaging = None
_sysModel = None

try:
    from Basilisk.architecture import messaging, sysModel

    _messaging = messaging
    _sysModel = sysModel
except ImportError as exc:
    record_runtime_diagnostic(
        code='OPTIONAL_DEPENDENCY_IMPORT_UNAVAILABLE',
        category=DiagnosticCategory.OPTIONAL_DEPENDENCY_PROBE,
        location='src/components/battery/builder.py:<module>:01',
        exception=exc,
        strict=False,
    )




@dataclass(frozen=True)
class BatteryNativeTraceRow:
    time_s: float
    storage_j: float
    capacity_j: float
    soc: float
    net_power_w: float


@dataclass(frozen=True)
class BatteryNativeSummary:
    backend: str
    component: str
    basilisk_simbase_used: bool
    execute_simulation_used: bool
    native_modules: tuple[str, ...]
    sample_count: int
    initial_storage_j: float
    final_storage_j: float
    expected_final_storage_j: float
    status: str


def basilisk_available() -> bool:
    return _messaging is not None and _sysModel is not None


def require_basilisk_battery() -> None:
    try:
        from Basilisk.utilities import SimulationBaseClass, macros  # noqa: F401
        from Basilisk.simulation import simpleBattery, simplePowerSink  # noqa: F401
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"Basilisk battery modules are unavailable: {exc}") from exc


def build_simple_battery(
    model_tag: str,
    capacity_wh: float,
    initial_soc: float,
    discharge_efficiency: float = 1.0,
    charge_efficiency: float = 1.0,
):
    discharge_efficiency = float(discharge_efficiency)
    charge_efficiency = float(charge_efficiency)
    if abs(discharge_efficiency - 1.0) > 1e-12 or abs(charge_efficiency - 1.0) > 1e-12:
        raise ValueError(
            "Basilisk SimpleBattery 2.11.0 does not expose charge/discharge "
            "efficiency parameters; use unity values for the native builder or "
            "an explicitly labelled project battery proxy"
        )

    require_basilisk_battery()
    from Basilisk.simulation import simpleBattery

    battery = simpleBattery.SimpleBattery()
    battery.ModelTag = model_tag
    battery.storageCapacity = max(0.0, float(capacity_wh)) * 3600.0
    battery.storedCharge_Init = battery.storageCapacity * max(0.0, min(1.0, float(initial_soc)))
    return battery


def attach_power_nodes_to_battery(battery, node_msgs: Iterable[object]) -> None:
    for msg in node_msgs:
        battery.addPowerNodeToModel(msg)


def build_installed_battery(model_tag: str, config: BatteryConfig):
    """Use the stock storage module for its native contract, or schedule the component law."""
    if not 0 <= config.min_soc <= config.max_soc <= 1:
        raise ValueError("battery SOC bounds must satisfy 0 <= minimum <= maximum <= 1")
    if not all(0 <= value <= 1 for value in (config.charge_efficiency, config.discharge_efficiency)):
        raise ValueError("battery efficiencies must lie in [0,1]")
    if not all(value >= 0. for value in (config.max_charge_power_w, config.max_discharge_power_w)):
        raise ValueError("battery charge and discharge limits must be nonnegative")
    if ((config.min_soc, config.max_soc, config.charge_efficiency, config.discharge_efficiency) == (0, 1, 1, 1)
            and not any(map(math.isfinite, (config.max_charge_power_w, config.max_discharge_power_w)))):
        return build_simple_battery(model_tag, config.capacity_wh, config.initial_soc)
    require_basilisk_battery()
    return ComponentBatteryStorage(model_tag, config)


class ComponentBatteryStorage(_sysModel.SysModel if _sysModel else object):
    """Basilisk message adapter around the existing component battery state update."""

    def __init__(self, tag, config):
        super().__init__()
        self.ModelTag = tag
        # Installed storage accepts power bounds directly at the battery terminals.
        self.config = replace(config, max_charge_current_a=math.inf)
        self.installed_power_limits = (config.max_charge_power_w, config.max_discharge_power_w)
        self.storageCapacity = config.capacity_wh * 3600
        self.state = initialize_battery(config)
        self.storedCharge_Init = self.state.storage_wh * 3600
        self.nodes = []
        self.batPowerOutMsg = _messaging.PowerStorageStatusMsg()
        self.batteryFaultInMsg = _messaging.PowerStorageFaultMsgReader()
        self.previous_ns = 0
        self.terminal_power_w = self.rejected_charge_w = self.unserved_demand_w = 0.

    def recorder(self, period):
        return self.logger(("terminal_power_w", "rejected_charge_w", "unserved_demand_w",
                            "charge_limit_w", "discharge_limit_w"), period)

    @property
    def charge_limit_w(self):
        return self.config.max_charge_power_w

    @property
    def discharge_limit_w(self):
        return self.config.max_discharge_power_w

    def set_power_limit(self, direction, limit_w):
        if direction not in ("charge", "discharge"):
            raise ValueError("请选择充电或放电")
        if limit_w is not None and (not math.isfinite(limit_w) or limit_w < 0):
            raise ValueError("功率上限须为非负有限数")
        if limit_w is None:
            limit_w = self.installed_power_limits[int(direction == "discharge")]
        self.config = replace(self.config, **{f"max_{direction}_power_w": limit_w})

    def addPowerNodeToModel(self, msg):
        self.nodes.append(msg)

    def Reset(self, current_ns):
        self.previous_ns = current_ns
        self.state = initialize_battery(self.config)
        self.terminal_power_w = self.rejected_charge_w = self.unserved_demand_w = 0.

    def UpdateState(self, current_ns):
        capacity = self.storageCapacity
        if self.batteryFaultInMsg.isLinked():
            capacity *= self.batteryFaultInMsg().faultCapacityRatio
        wh = capacity / 3600
        if wh != self.state.capacity_wh:
            stored = max(wh * self.config.min_soc, min(wh * self.config.max_soc, self.state.storage_wh))
            self.state = BatteryState(stored, wh, stored / wh if wh else 0, self.state.shunt_dissipated_wh)
        power = sum(node.read().netPower for node in self.nodes)
        if current_ns > self.previous_ns:
            dt = (current_ns - self.previous_ns) * 1e-9
            before_wh = self.state.storage_wh
            self.state = step_battery(self.state, self.config, power, dt)
            self.terminal_power_w = battery_terminal_power_w(self.config, before_wh, self.state.storage_wh, dt)
            self.rejected_charge_w = max(0., power - self.terminal_power_w) if power > 0. else 0.
            self.unserved_demand_w = max(0., self.terminal_power_w - power) if power < 0. else 0.
        self.previous_ns = current_ns
        status = _messaging.PowerStorageStatusMsgPayload()
        status.storageCapacity = capacity
        status.storageLevel = self.state.storage_wh * 3600
        status.currentNetPower = power
        self.batPowerOutMsg.write(status, current_ns, self.moduleID)


def run_battery_native_case(config: BatteryNativeConfig | None = None) -> tuple[BatteryNativeSummary, tuple[BatteryNativeTraceRow, ...]]:
    cfg = config or BatteryNativeConfig()
    if not all(math.isfinite(float(value)) for value in (
        cfg.duration_s, cfg.step_s, cfg.capacity_wh, cfg.initial_soc,
        cfg.charge_efficiency, cfg.discharge_efficiency, *cfg.power_nodes_w,
    )):
        raise ValueError("NATIVE_BATTERY_PARAMETERS_MUST_BE_FINITE")
    if cfg.duration_s <= 0:
        raise ValueError("duration_s must be positive")
    if cfg.step_s <= 0:
        raise ValueError("step_s must be positive")
    # The fixed-period task must record the requested endpoint. Do not compare
    # a truncated trace against a full-duration analytical result.
    # Use Basilisk sec2nano rounding, then reuse these integers for scheduling.
    step_ns = int(float(cfg.step_s) * 1.0e9 + 0.5)
    duration_ns = int(float(cfg.duration_s) * 1.0e9 + 0.5)
    if step_ns < 1 or duration_ns < step_ns or duration_ns % step_ns:
        raise ValueError("NATIVE_BATTERY_TIME_GRID_REQUIRES_COMPLETE_SAMPLE_INTERVALS")
    if cfg.capacity_wh <= 0:
        raise ValueError("capacity_wh must be positive")
    if cfg.initial_soc < 0 or cfg.initial_soc > 1:
        raise ValueError("initial_soc must be between 0 and 1")
    if cfg.discharge_efficiency <= 0 or cfg.discharge_efficiency > 1:
        raise ValueError("discharge_efficiency must be between 0 and 1")
    if cfg.charge_efficiency <= 0 or cfg.charge_efficiency > 1:
        raise ValueError("charge_efficiency must be between 0 and 1")

    require_basilisk_battery()
    from Basilisk.utilities import SimulationBaseClass, macros
    from components.power_sink.builder import build_simple_power_sink

    sim = SimulationBaseClass.SimBaseClass()
    process = sim.CreateNewProcess("batteryComponentNativeProcess")
    task_name = "batteryComponentNativeTask"
    process.addTask(sim.CreateNewTask(task_name, step_ns))

    battery = build_simple_battery(
        "componentSimpleBattery",
        cfg.capacity_wh,
        cfg.initial_soc,
        discharge_efficiency=cfg.discharge_efficiency,
        charge_efficiency=cfg.charge_efficiency,
    )
    fault_msg = write_battery_capacity_fault_message(cfg.fault_capacity_ratio)
    attach_battery_capacity_fault_message(battery, fault_msg)
    nodes = []
    for idx, power_w in enumerate(cfg.power_nodes_w):
        node = build_simple_power_sink(f"componentBatteryPowerNode{idx}", power_w)
        nodes.append(node)
        sim.AddModelToTask(task_name, node)
    attach_power_nodes_to_battery(battery, [n.nodePowerOutMsg for n in nodes])
    sim.AddModelToTask(task_name, battery)
    rec = battery.batPowerOutMsg.recorder(step_ns)
    sim.AddModelToTask(task_name, rec)
    sim.InitializeSimulation()
    sim.ConfigureStopTime(duration_ns)
    sim.ExecuteSimulation()

    net_power = sum(float(x) for x in cfg.power_nodes_w)
    rows = []
    for i, t_ns in enumerate(list(rec.times())):
        time_s = float(t_ns) * macros.NANO2SEC
        capacity_j = float(rec.storageCapacity[i])
        storage_j = float(rec.storageLevel[i])
        measured_power_w = float(rec.currentNetPower[i])
        rows.append(BatteryNativeTraceRow(time_s, storage_j, capacity_j, storage_j / capacity_j if capacity_j else 0.0, measured_power_w))
    initial = cfg.capacity_wh * 3600.0 * max(0.0, min(1.0, cfg.initial_soc))
    expected = max(0.0, min(cfg.capacity_wh * 3600.0, initial + net_power * cfg.duration_s))
    final = rows[-1].storage_j if rows else initial
    status = "PASS" if rows and abs(final - expected) <= max(1e-3, abs(expected) * 1e-9) else "FAIL"
    return (
        BatteryNativeSummary(
            "basilisk_native_component",
            "battery",
            True,
            True,
            ("simpleBattery.SimpleBattery", "simplePowerSink.SimplePowerSink"),
            len(rows),
            initial,
            final,
            expected,
            status,
        ),
        tuple(rows),
    )


def write_battery_native_dataset(output_dir: str | Path, config: BatteryNativeConfig | None = None) -> dict[str, str]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    summary, rows = run_battery_native_case(config)
    summary_path = output_dir / "battery_native_summary.json"
    trace_path = output_dir / "battery_native_trace.csv"
    manifest_path = output_dir / "battery_native_manifest.json"
    summary_path.write_text(json.dumps(asdict(summary), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with trace_path.open("w", newline="", encoding="utf-8") as f:
        fields = list(asdict(rows[0]).keys()) if rows else list(BatteryNativeTraceRow.__annotations__.keys())
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(asdict(row))
    manifest = {
        "dataset_type": "basilisk_native_component_battery",
        "backend_truth": "Basilisk simpleBattery component runner",
        "files": {"summary": summary_path.name, "trace": trace_path.name},
        "summary": asdict(summary),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"summary": str(summary_path), "trace": str(trace_path), "manifest": str(manifest_path)}


def write_battery_capacity_fault_message(fault_capacity_ratio: float | None):
    """Create a Basilisk ``PowerStorageFaultMsg`` for SimpleBattery capacity faults.

    ``faultCapacityRatio`` is a native input-message field consumed by
    ``SimpleBattery.batteryFaultInMsg``.  ``None`` returns ``None`` so callers
    can keep the fault path unconnected for a nominal battery.
    """
    if fault_capacity_ratio is None:
        return None
    require_basilisk_battery()
    from Basilisk.architecture import messaging

    ratio = max(0.0, min(1.0, float(fault_capacity_ratio)))
    payload = messaging.PowerStorageFaultMsgPayload()
    payload.faultCapacityRatio = ratio
    return messaging.PowerStorageFaultMsg().write(payload)


def attach_battery_capacity_fault_message(battery, fault_msg) -> None:
    """Subscribe a SimpleBattery to a native PowerStorageFaultMsg."""
    if fault_msg is None:
        return
    if not hasattr(battery, "batteryFaultInMsg"):
        raise AttributeError("battery object does not expose batteryFaultInMsg")
    battery.batteryFaultInMsg.subscribeTo(fault_msg)
