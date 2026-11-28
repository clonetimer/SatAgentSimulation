"""Propulsion subsystem builder entry points."""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Optional, Sequence

from components.fault_spec import FaultSpec
from components.thruster.faults import ThrusterFaultType
from components.fuel_tank import FuelTankConfig
from components.thruster import ThrusterCommandConfig, ThrusterPhysicalConfig

from .degradation import PropulsionDegradation, apply_propulsion_degradation
from .model import initialize_propulsion_state
from .schemas import PropulsionBasiliskConfig, PropulsionConfig, PropulsionStepInput


@dataclass(frozen=True)
class PropulsionBasiliskAssemblyGraph:
    thruster_effector: Any
    fuel_tank: Any
    command_msg: Any
    thruster_specs: tuple[Any, ...]
    on_time_s: tuple[float, ...]


@dataclass(frozen=True)
class BasiliskThrusterSpec:
    index: int
    thrust_n: float
    isp_s: float
    direction_b: tuple[float, float, float]
    location_b_m: tuple[float, float, float]
    min_on_time_s: float


@dataclass(frozen=True)
class BasiliskPropulsionSummary:
    backend: str
    available: bool
    status: str
    num_thrusters: int
    on_time_roundtrip_s: tuple[float, ...]
    thruster_specs: tuple[BasiliskThrusterSpec, ...]
    tank_initial_mass_kg: float
    tank_capacity_kg: float
    messages: tuple[str, ...]


def basilisk_available() -> bool:
    try:
        import Basilisk  # noqa: F401

        return True
    except Exception:
        return False


def require_basilisk() -> None:
    if not basilisk_available():
        raise RuntimeError("Basilisk is not available. Install bsk before running propulsion Basilisk bridge tests.")


def _get_tuple(seq: Sequence[Any], idx: int, default: Any) -> Any:
    return seq[idx] if idx < len(seq) else default


def _vec3(value: Sequence[float], default: tuple[float, float, float]) -> tuple[float, float, float]:
    vals = [float(x) for x in list(value)[:3]]
    if len(vals) < 3:
        vals.extend(list(default[len(vals):]))
    return (vals[0], vals[1], vals[2])


def write_thruster_on_time_msg(on_time_s: Sequence[float]):
    require_basilisk()
    from Basilisk.architecture import messaging

    payload = messaging.THRArrayOnTimeCmdMsgPayload()
    values = list(payload.OnTimeRequest)
    for idx, value in enumerate(on_time_s):
        if idx < len(values):
            values[idx] = max(0.0, float(value))
    payload.OnTimeRequest = values
    return messaging.THRArrayOnTimeCmdMsg().write(payload)


def read_thruster_on_time_msg(msg, num_thrusters: int) -> tuple[float, ...]:
    payload = msg.read()
    return tuple(float(x) for x in list(payload.OnTimeRequest)[: int(num_thrusters)])


def build_basilisk_thruster_effector(cfg: PropulsionConfig):
    require_basilisk()
    from components.thruster.builder import build_thruster_dynamic_effector_bundle, build_thruster_specs_from_configs

    native_specs = build_thruster_specs_from_configs(cfg.thruster_command, cfg.thruster_physical)
    bundle = build_thruster_dynamic_effector_bundle("propulsionThrusterDynamicEffector", native_specs)
    specs: list[BasiliskThrusterSpec] = []
    for idx, spec in enumerate(native_specs):
        specs.append(BasiliskThrusterSpec(
            idx,
            float(spec["max_thrust_n"]),
            float(spec["isp_s"]),
            _vec3(spec["direction"], (1.0, 0.0, 0.0)),
            _vec3(spec["location"], (0.0, 0.0, 0.0)),
            float(spec["min_on_time_s"]),
        ))
    return bundle.effector, tuple(specs)


_fuel_tank_bundles: list = []


def build_basilisk_fuel_tank(cfg: PropulsionConfig):
    require_basilisk()
    from components.fuel_tank.builder import build_fuel_tank_bundle_from_config

    bundle = build_fuel_tank_bundle_from_config("propulsionFuelTank", cfg.fuel_tank)
    _fuel_tank_bundles.append(bundle)
    return bundle.tank


def build_propulsion_basilisk_assembly_graph(
    cfg: PropulsionConfig,
    *,
    on_time_s: Sequence[float] | None = None,
) -> PropulsionBasiliskAssemblyGraph:
    thruster_effector, thruster_specs = build_basilisk_thruster_effector(cfg)
    fuel_tank = build_basilisk_fuel_tank(cfg)
    nominal_on_time = list(on_time_s or [0.0] * int(cfg.thruster_command.num_thrusters))
    if on_time_s is None:
        for idx in cfg.thruster_command.active_ids:
            if 0 <= idx < len(nominal_on_time):
                nominal_on_time[idx] = max(float(cfg.thruster_command.nominal_on_time_s), float(cfg.thruster_command.min_pulse_s))
    command_msg = write_thruster_on_time_msg(nominal_on_time)
    thruster_effector.cmdsInMsg.subscribeTo(command_msg)
    return PropulsionBasiliskAssemblyGraph(
        thruster_effector=thruster_effector,
        fuel_tank=fuel_tank,
        command_msg=command_msg,
        thruster_specs=thruster_specs,
        on_time_s=tuple(float(x) for x in nominal_on_time),
    )


def attach_propulsion_basilisk_graph_to_spacecraft(
    spacecraft: Any,
    sim: Any,
    task_name: str,
    graph: PropulsionBasiliskAssemblyGraph,
) -> None:
    spacecraft.addDynamicEffector(graph.thruster_effector)
    graph.fuel_tank.addThrusterSet(graph.thruster_effector)
    spacecraft.addStateEffector(graph.fuel_tank)
    sim.AddModelToTask(task_name, graph.thruster_effector)
    sim.AddModelToTask(task_name, graph.fuel_tank)


def build_basilisk_propulsion_graph(cfg: PropulsionConfig) -> BasiliskPropulsionSummary | dict[str, object]:
    if not basilisk_available():
        return {"backend": "basilisk", "available": False, "reason": "Basilisk not installed"}
    graph = build_propulsion_basilisk_assembly_graph(cfg)
    return BasiliskPropulsionSummary(
        backend="basilisk",
        available=True,
        status="graph_constructed",
        num_thrusters=int(cfg.thruster_command.num_thrusters),
        on_time_roundtrip_s=read_thruster_on_time_msg(graph.command_msg, int(cfg.thruster_command.num_thrusters)),
        thruster_specs=graph.thruster_specs,
        tank_initial_mass_kg=float(cfg.fuel_tank.initial_mass_kg),
        tank_capacity_kg=float(cfg.fuel_tank.capacity_kg),
        messages=(
            type(graph.command_msg).__name__,
            type(graph.thruster_effector.cmdsInMsg).__name__,
            type(graph.fuel_tank.fuelTankOutMsg).__name__,
        ),
    )


def build_basilisk_propulsion_context(cfg: PropulsionConfig | None = None):
    """Build the Basilisk-side propulsion context without running the subsystem."""
    from .builder import build_nominal_propulsion_config

    cfg = cfg or build_nominal_propulsion_config()
    return cfg, summary_to_dict(build_basilisk_propulsion_graph(cfg))


def summary_to_dict(summary: BasiliskPropulsionSummary | dict[str, object]) -> dict[str, object]:
    if isinstance(summary, dict):
        return dict(summary)
    return {
        "backend": summary.backend,
        "available": summary.available,
        "status": summary.status,
        "num_thrusters": summary.num_thrusters,
        "on_time_roundtrip_s": list(summary.on_time_roundtrip_s),
        "thruster_specs": [spec.__dict__ for spec in summary.thruster_specs],
        "tank_initial_mass_kg": summary.tank_initial_mass_kg,
        "tank_capacity_kg": summary.tank_capacity_kg,
        "messages": list(summary.messages),
    }


def installed_thruster_geometry(values: Mapping[str, Any]) -> ThrusterPhysicalConfig:
    thruster_count = values.get("propulsion_thruster_count", 2)
    physical = build_nominal_propulsion_config(thruster_count=thruster_count).thruster_physical
    nominal_directions = physical.directions_b
    nominal_positions = physical.lever_arms_b_m
    thruster_directions = []
    thruster_positions = []
    for thr_index in range(thruster_count):
        direction = tuple(float(values.get(
            f"propulsion_thruster_{thr_index}_direction_b_{axis}",
            nominal_directions[thr_index][axis_index],
        )) for axis_index, axis in enumerate("xyz"))
        position = tuple(float(values.get(
            f"propulsion_thruster_{thr_index}_location_b_{axis}_m",
            nominal_positions[thr_index][axis_index],
        )) for axis_index, axis in enumerate("xyz"))
        norm_sq = sum(x * x for x in direction)
        if not all(math.isfinite(x) for x in (*direction, *position)):
            raise ValueError("NATIVE_PROPULSION_GEOMETRY_NOT_FINITE")
        if not 0.999 <= norm_sq <= 1.001 or any(abs(x) > 2 for x in position):
            raise ValueError("NATIVE_PROPULSION_GEOMETRY_OUT_OF_RANGE：推力方向须为单位向量，位置各分量须在 ±2 m 内")
        thruster_directions.append(direction)
        thruster_positions.append(position)
    def installed_values(key, defaults, minimum, label):
        result = []
        for index, default in enumerate(defaults):
            shared = values.get(f"propulsion_{key}", default)
            value = values.get(f"propulsion_thruster_{index}_{key}", shared)
            if type(value) not in (float, int) or not math.isfinite(value) or value < minimum:
                raise ValueError(f"{index+1} 号推力器{label}须为不小于 {minimum} 的有限数值")
            result.append(value)
        return tuple(result)

    from components.thruster.schemas import TRANSIENT_FIELDS

    timing_columns = [installed_values(key, (0.,) * thruster_count, 0., label) for key, label in zip(
        TRANSIENT_FIELDS, ("阀门开启延迟", "阀门关闭延迟", "推力上升时间", "推力关断时间"), strict=True
    )]
    return replace(physical, directions_b=tuple(thruster_directions), lever_arms_b_m=tuple(thruster_positions),
                   thrust_n=installed_values("thrust_n", physical.thrust_n, 0., "额定推力"),
                   isp_s=installed_values("isp_s", physical.isp_s, .001, "比冲"),
                   valve_transients=tuple(zip(*timing_columns, strict=True)))


def build_nominal_propulsion_config(degradation: Optional[PropulsionDegradation] = None, *, thruster_count: int = 2) -> PropulsionConfig:
    """Build the default propulsion configuration."""
    if type(thruster_count) is not int or thruster_count not in (1, 2):
        raise ValueError("PROPULSION_THRUSTER_COUNT_INVALID")
    cfg = PropulsionConfig(
        thruster_command=ThrusterCommandConfig(
            num_thrusters=thruster_count,
            active_ids=tuple(range(thruster_count)),
            nominal_on_time_s=0.2,
            min_pulse_s=0.05,
        ),
        thruster_physical=ThrusterPhysicalConfig(
            thrust_n=(1.0,) * thruster_count,
            isp_s=(200.0,) * thruster_count,
            directions_b=((1.0, 0.0, 0.0),) * thruster_count,
            lever_arms_b_m=((0.0, 0.5, 0.0), (0.0, -0.5, 0.0))[:thruster_count],
        ),
        fuel_tank=FuelTankConfig(
            capacity_kg=2.0,
            initial_mass_kg=1.0,
            full_pressure_pa=2.5e6,
            dry_pressure_pa=1.5e5,
        ),
        min_soc_for_burn=0.3,
        require_eps_permission=True,
    )
    if degradation is not None:
        cfg = apply_propulsion_degradation(cfg, degradation)
    return cfg


def apply_propulsion_config_faults(cfg: PropulsionConfig, fault_specs: list[FaultSpec]) -> PropulsionConfig:
    """Apply propulsion-relevant faults to the subsystem config."""
    for fault in fault_specs:
        if not isinstance(fault.fault_type, ThrusterFaultType):
            continue
        if fault.fault_type == ThrusterFaultType.IgnitionFailure:
            thrust_list = list(cfg.thruster_physical.thrust_n)
            for idx in cfg.thruster_command.active_ids:
                if 0 <= idx < len(thrust_list):
                    thrust_list[idx] = 0.0
            cfg = replace(cfg, thruster_physical=replace(cfg.thruster_physical, thrust_n=tuple(thrust_list)))
        elif fault.fault_type == ThrusterFaultType.NozzleBlockage:
            thrust_list = list(cfg.thruster_physical.thrust_n)
            for idx in cfg.thruster_command.active_ids:
                if 0 <= idx < len(thrust_list):
                    thrust_list[idx] = thrust_list[idx] * (1.0 - fault.magnitude)
            cfg = replace(cfg, thruster_physical=replace(cfg.thruster_physical, thrust_n=tuple(thrust_list)))
    return cfg


def nominal_propulsion_steps() -> tuple[PropulsionStepInput, ...]:
    """Return the reference propulsion step sequence used by tests and demos."""
    return (
        PropulsionStepInput(dt_s=1.0, burn_requested=True, battery_soc=0.8, eps_allows_burn=True, mode="reboost"),
        PropulsionStepInput(dt_s=1.0, burn_requested=False, battery_soc=0.75, eps_allows_burn=True, mode="coast"),
        PropulsionStepInput(dt_s=1.0, burn_requested=True, battery_soc=0.2, eps_allows_burn=True, mode="reboost"),
        PropulsionStepInput(dt_s=1.0, burn_requested=True, battery_soc=0.8, eps_allows_burn=False, mode="reboost"),
        PropulsionStepInput(dt_s=1.0, burn_requested=True, battery_soc=0.7, eps_allows_burn=True, mode="reboost"),
    )


def build_reference_propulsion_context(cfg: PropulsionConfig | None = None):
    """Build the reference propulsion context used by tests and policy runners."""
    cfg = cfg or build_nominal_propulsion_config()
    return cfg, initialize_propulsion_state(cfg)


def build_propulsion_context(cfg: PropulsionConfig | None = None):
    """Compatibility wrapper for the reference propulsion context."""
    return build_reference_propulsion_context(cfg)



@dataclass(frozen=True)
class PropulsionBasiliskSimContext:
    """Built propulsion Basilisk simulation graph; execution is left to runner.py."""

    subsystem: str
    propulsion_config: PropulsionConfig
    config: "PropulsionBasiliskConfig"
    simulation: Any
    process: Any
    task: Any
    task_name: str
    modules: dict[str, Any]
    recorders: dict[str, Any]
    message_handles: dict[str, Any]
    base_parameters: dict[str, Any]
    component_sources: dict[str, str]


def _require_propulsion_basilisk() -> None:
    try:
        from Basilisk.utilities import SimulationBaseClass, macros, simIncludeThruster  # noqa: F401
        from Basilisk.simulation import spacecraft, thrusterDynamicEffector, fuelTank  # noqa: F401
        from Basilisk.architecture import messaging  # noqa: F401
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"Basilisk propulsion modules are unavailable: {exc}") from exc


def _nominal_basilisk_on_times(cfg: PropulsionConfig) -> tuple[float, ...]:
    values = [0.0] * int(cfg.thruster_command.num_thrusters)
    for idx in cfg.thruster_command.active_ids:
        if 0 <= idx < len(values):
            values[idx] = max(float(cfg.thruster_command.nominal_on_time_s), float(cfg.thruster_command.min_pulse_s))
    return tuple(values)


try:
    from Basilisk.architecture import messaging as _bsk_messaging
    from Basilisk.architecture import sysModel as _bsk_sys_model
except Exception:  # pragma: no cover - guarded by _require_propulsion_basilisk at runtime
    _bsk_messaging = None
    _bsk_sys_model = None


_DelayedBurnBase = _bsk_sys_model.SysModel if _bsk_sys_model is not None else object


class _DelayedBurnController(_DelayedBurnBase):
    """Basilisk SysModel that publishes a delayed thruster command in-task."""

    def __init__(self, burn_start_ns, on_times, cmd_msg, schedule=()):
        if _bsk_sys_model is None or _bsk_messaging is None:
            raise RuntimeError("Basilisk is required for the delayed burn controller")
        super().__init__()
        self.schedule = schedule or ((burn_start_ns * 1e-9, *on_times),)
        self.index = 0
        self.ends = [0.] * len(on_times)
        self.burn_start_ns = int(burn_start_ns)
        self.on_times = tuple(float(value) for value in on_times)
        self.cmd_msg = cmd_msg
        self.burn_started = False
        self.ModelTag = "projectDelayedBurnController"

    def Reset(self, currentTime):  # noqa: N802
        self.burn_started = False
        self.index = 0
        self.ends = [0.] * len(self.on_times)

    def UpdateState(self, currentTime):  # noqa: N802
        now = currentTime * 1e-9
        if self.index >= len(self.schedule) or now + 1e-10 < self.schedule[self.index][0]:
            return
        payload = _bsk_messaging.THRArrayOnTimeCmdMsgPayload()
        values = list(payload.OnTimeRequest)
        for idx, width in enumerate(self.schedule[self.index][1:]):
            if width:
                self.ends[idx] = now + width
            values[idx] = max(0., self.ends[idx] - now)
        self.index += 1
        payload.OnTimeRequest = values
        self.cmd_msg.write(payload, int(currentTime), self.moduleID)
        self.burn_started = True


def build_propulsion_basilisk_sim(
    propulsion_config: PropulsionConfig | None = None,
    native_config: "PropulsionBasiliskConfig | None" = None,
) -> PropulsionBasiliskSimContext:
    """Build the propulsion Basilisk simulation context without executing it."""

    _require_propulsion_basilisk()
    ncfg = native_config or PropulsionBasiliskConfig()
    pcfg = propulsion_config or build_nominal_propulsion_config(thruster_count=ncfg.thruster_count)
    if ncfg.min_pulse_s is not None:
        pcfg = replace(pcfg, thruster_command=replace(pcfg.thruster_command, min_pulse_s=ncfg.min_pulse_s))
    if ncfg.installed_geometry is not None:
        pcfg = replace(pcfg, thruster_physical=ncfg.installed_geometry)
    if ncfg.step_s <= 0 or ncfg.duration_s <= 0:
        raise ValueError("duration_s and step_s must be positive")

    from Basilisk.simulation import spacecraft
    from Basilisk.utilities import SimulationBaseClass, macros
    from components.fuel_tank.builder import attach_fuel_tank_to_spacecraft, build_fuel_tank_bundle_from_config
    from components.thruster.builder import (
        attach_thruster_to_spacecraft,
        build_thruster_dynamic_effector_bundle,
        build_thruster_specs_from_configs,
        write_thruster_on_time_message,
    )

    sim = SimulationBaseClass.SimBaseClass()
    process = sim.CreateNewProcess("propulsionBasiliskProcess")
    task_name = "propulsionBasiliskTask"
    task = sim.CreateNewTask(task_name, macros.sec2nano(float(ncfg.step_s)))
    process.addTask(task)

    sc = spacecraft.Spacecraft()
    sc.ModelTag = "propulsionSpacecraft"
    sc.hub.mHub = float(ncfg.spacecraft_mass_kg)
    sc.hub.r_CN_NInit = [[0.0], [0.0], [0.0]]
    sc.hub.v_CN_NInit = [[0.0], [0.0], [0.0]]
    sc.hub.sigma_BNInit = [[0.0], [0.0], [0.0]]
    sc.hub.omega_BN_BInit = [[0.0], [0.0], [0.0]]

    thruster_specs = build_thruster_specs_from_configs(pcfg.thruster_command, pcfg.thruster_physical)

    thruster_bundle = build_thruster_dynamic_effector_bundle("propulsionThrusterDynamicEffector", thruster_specs)
    thruster_effector = thruster_bundle.effector

    on_times = ncfg.on_time_s or _nominal_basilisk_on_times(pcfg)
    if ncfg.burn_start_s > 0 or ncfg.pulse_schedule:
        initial_on_times = tuple(0.0 for _ in on_times)
        cmd_msg = write_thruster_on_time_message(initial_on_times)
    else:
        cmd_msg = write_thruster_on_time_message(on_times)
    thruster_effector.cmdsInMsg.subscribeTo(cmd_msg)

    initial_mass = float(ncfg.initial_propellant_kg if ncfg.initial_propellant_kg is not None else pcfg.fuel_tank.initial_mass_kg)
    capacity = float(ncfg.tank_capacity_kg if ncfg.tank_capacity_kg is not None else pcfg.fuel_tank.capacity_kg)
    fuel_tank_cfg = replace(pcfg.fuel_tank, initial_mass_kg=initial_mass, capacity_kg=capacity)
    fuel_tank_bundle = build_fuel_tank_bundle_from_config("propulsionFuelTank", fuel_tank_cfg)
    tank = fuel_tank_bundle.tank

    attach_thruster_to_spacecraft(thruster_bundle, sc)
    attach_fuel_tank_to_spacecraft(tank, sc, thruster_effector)

    feed = restore_feed = None
    if ncfg.unusable_residual_kg:
        from components.fuel_tank.native_feed import TankFeedLimit, TankFeedRestore

        feed = TankFeedLimit(sc, tank, thruster_effector, ncfg.unusable_residual_kg)
        restore_feed = TankFeedRestore(feed)
        sim.AddModelToTask(task_name, feed, None, 115)
    sim.AddModelToTask(task_name, sc)
    if restore_feed is not None:
        sim.AddModelToTask(task_name, restore_feed)
    sim.AddModelToTask(task_name, thruster_effector)
    sim.AddModelToTask(task_name, tank)

    timing = pcfg.thruster_physical.valve_transients
    use_valve = any(open_s or close_s for open_s, close_s, _, _ in timing)
    controller = None
    if ncfg.burn_start_s > 0 or ncfg.pulse_schedule:
        controller = _DelayedBurnController(
            macros.sec2nano(float(ncfg.burn_start_s)),
            on_times,
            cmd_msg, ncfg.pulse_schedule,
        )
        sim.AddModelToTask(task_name, controller, None, 110 if ncfg.pulse_schedule or use_valve else 0)

    valve = None
    if use_valve:
        from components.thruster.native_valve import ThrusterValveDelays

        valve = ThrusterValveDelays(cmd_msg, timing, pcfg.thruster_command.min_pulse_s)
        thruster_effector.cmdsInMsg.subscribeTo(valve.output)
        sim.AddModelToTask(task_name, valve, None, 105)

    period = macros.sec2nano(float(ncfg.step_s))
    sc_rec = sc.scStateOutMsg.recorder(period)
    tank_rec = tank.fuelTankOutMsg.recorder(period)
    sim.AddModelToTask(task_name, sc_rec)
    sim.AddModelToTask(task_name, tank_rec)
    recorders = {"spacecraft": sc_rec, "fuel_tank": tank_rec}
    for index, message in enumerate(thruster_effector.thrusterOutMsgs):
        recorder = message.recorder(period)
        sim.AddModelToTask(task_name, recorder)
        recorders[f"thruster_{index}"] = recorder

    modules = {
        "spacecraft": sc,
        "thruster_effector": thruster_effector,
        "thruster_bundle": thruster_bundle,
        "fuel_tank": tank,
        "fuel_tank_bundle": fuel_tank_bundle,
    }
    if controller is not None:
        modules["delayed_burn_controller"] = controller
    if valve is not None:
        modules["thruster_valve_delays"] = valve
    if feed is not None:
        modules["tank_feed_limit"] = feed
        modules["tank_feed_restore"] = restore_feed

    return PropulsionBasiliskSimContext(
        subsystem="propulsion",
        propulsion_config=pcfg,
        config=ncfg,
        simulation=sim,
        process=process,
        task=task,
        task_name=task_name,
        modules=modules,
        recorders=recorders,
        message_handles={
            "thruster_command": cmd_msg,
            "spacecraft_state": sc.scStateOutMsg,
            "fuel_tank": tank.fuelTankOutMsg,
            "fuel_leak_rate": fuel_tank_bundle.leak_rate_msg,
        },
        base_parameters={
            "period_ns": period,
            "initial_fuel_mass_kg": initial_mass,
            "tank_capacity_kg": capacity,
            "on_time_s": on_times,
            "thruster_specs": tuple(thruster_specs),
            "fuel_tank_model": fuel_tank_cfg.tank_model,
            "fuel_leak_rate_kg_s": float(fuel_tank_cfg.leak_rate_kg_s),
        },
        component_sources={
            "thruster": "components.thruster.builder.build_thruster_dynamic_effector_bundle",
            "fuel_tank": "components.fuel_tank.builder.build_fuel_tank_bundle_from_config",
        },
    )
