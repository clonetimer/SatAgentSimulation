"""Paired finite native simulations on a dedicated clock, outside V2 sessions."""
import json
import logging
import math
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from dataclasses import replace
from .twin_payload_events import PayloadEvent, PayloadEvents
from .twin_prop_events import PropEvent, PropEvents
from .twin_comm_events import CommEvent, CommEvents
from .twin_thermal_events import ThermalEvent, ThermalEvents
from .twin_eps_events import PowerEvent, PowerEvents
from .twin_events import WheelEvent, WheelEvents, SensorEvent, SensorEvents
from . import twin_stream, twin_state, twin_forecast, twin_health
from .twin_recording import Recording, parse
from .twin_noisy import Measurement, NoisyWheelFit, calibrated_factors
from .twin_wheels import FIELDS as WHEEL_FIELDS, WheelProfile, WheelFit
from .twin_attitude import FIELDS as ATTITUDE_FIELDS, AttitudeFit, AttitudeProfile
from .twin_thermal import FIELDS as THERMAL_FIELDS, ThermalFit, ThermalProfile
from .twin_power import CAP, EFF, PowerFit, PowerProfile
from .twin_fit import EXTRA, OnlineFit
from .models import InteractiveSessionSpec, Telecommand
from .runtime_factory import build_persistent_runtime

STEP = 0.5
DRAW = "eps.loads.battery_thermostat_power_w"
RATING = "thermal.heater.max_power_w"
FIELDS = (
    *twin_forecast.twin_energy.FIELDS, *twin_forecast.LOOP, *twin_forecast.HISTORY_FIELDS, *twin_state.FIELDS, *EXTRA, *THERMAL_FIELDS, *ATTITUDE_FIELDS, *WHEEL_FIELDS, CAP, EFF,
    DRAW, RATING, "eps.pdu.heater_enabled", "thermal.heater.heater_on",
    "thermal.heater.setpoint_k", "thermal.heater.hysteresis_k", "thermal.battery.heater_heat_w",
    "thermal.battery_temp_c", "eps.battery_soc", "eps.solar_array_power_w",
    "eps.branch.total_power_w", "eps.net_power_w", "orbit.eclipse_factor",
    "adcs.pointing_error_deg", "attitude.truth.valid",
    *(f"adcs.rw.speed_rad_s_{i}" for i in range(4)),
    *(f"attitude.truth.quaternion_BN_q{i}" for i in range(4)),
    *(f"orbit.position_m_{a}" for a in "xyz"),
    *(f"orbit.velocity_m_s_{a}" for a in "xyz"),
)


class WheelParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    rw_viscous_friction_nms_0: float = Field(0, ge=0, le=.01)
    rw_coulomb_friction_nm_0: float = Field(0, ge=0, le=.01)
    rw_viscous_friction_nms_1: float = Field(0, ge=0, le=.01)
    rw_coulomb_friction_nm_1: float = Field(0, ge=0, le=.01)
    rw_viscous_friction_nms_2: float = Field(0, ge=0, le=.01)
    rw_coulomb_friction_nm_2: float = Field(0, ge=0, le=.01)
    controller_p: float = Field(30, ge=.001, le=100)


class WheelRamp(WheelParameters):
    start_s: float = Field(ge=4, multiple_of=.5)
    end_s: float = Field(gt=4, le=3600, multiple_of=.5)
    controller_k: float = Field(ge=.001, le=100)


class Domain(WheelParameters):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    altitude_km: float = Field(500, ge=200, le=36000)
    inclination_deg: float = Field(35, ge=0, le=180)
    multi_pass: bool = False
    dual_queue: bool = False
    ack_queue: bool = False
    radio_pass: bool = False
    short_transfer: bool = False
    repeated_recovery: bool = False  # Missing in single-retry archives.
    recovery_policy: Literal["stop","continue","delay"] = "stop"
    payload_events: list[PayloadEvent] = Field(default_factory=list, max_length=4)
    prop_events: list[PropEvent] = Field(default_factory=list, max_length=4)
    comm_events: list[CommEvent] = Field(default_factory=list, max_length=3)
    thermal_events: list[ThermalEvent] = Field(default_factory=list, max_length=4)
    power_events: list[PowerEvent] = Field(default_factory=list, max_length=4)
    sensor_events: list[SensorEvent] = Field(default_factory=list, max_length=6)
    wheel_events: list[WheelEvent] = Field(default_factory=list, max_length=3)
    timeline: list[tuple[float, Literal["standby","observation","downlink","safe"]]] = Field(default_factory=list, max_length=32)
    commands: list[tuple[float, Literal["pause","resume","cancel","standby","observation","downlink","safe","inertialPoint"]]] = Field(default_factory=list, max_length=32)
    propellant_kg: float = Field(0,ge=0,le=100)
    spacecraft_mass_kg: float = Field(100, ge=1, le=2000)
    initial_pointing_error_deg: float = Field(8, ge=0, le=60)
    soc_percent: float = Field(62, ge=0, le=100)
    battery_capacity_wh: float = Field(160, gt=0, le=100000)
    temperature_c: float = Field(16.85, ge=-53.15, le=46.85)
    battery_heater_power_w: float = Field(12, ge=0, le=100)

    solar_efficiency: float = Field(.28, gt=0, le=1)
    payload_specific_heat_j_kg_k: float = Field(600, gt=0, le=3000)
    solar_panel_structure_conductance_w_k: float = Field(2, ge=0, le=20)
    rw_viscous_friction_nms: float = Field(0, ge=0, le=.01)
    controller_k: float = Field(3.5, gt=0, le=100)

    def native(self):
        propulsion = dict(propulsion_enabled=True,propulsion_initial_propellant_kg=self.propellant_kg,
                          propulsion_tank_capacity_kg=max(2.,self.propellant_kg),
                          propulsion_burn_on_time_s=0.) if self.propellant_kg else {}
        for event in self.power_events:
            if event.kind=="trip":
                propulsion["pdu_restore_delay_s"] = event.delay
        if self.multi_pass:
            propulsion.update(rf_station_network=[[0,0,0,0,5000000],[5,8,0,0,5000000]],
                              rf_station_windows=[[1,0,90],[1,5400,5767],[1,11000,11444],
                                                  [2,90,5400],[2,5767,11000],[2,11444,16000]])
        if self.dual_queue:
            propulsion.update(storage_partitions=[[3e9,0,5e6,5e6],[3e9,0,5e6,5e6]],
                              storage_queue_routes=[[1,3e9,1],[2,3e9,1]],
                              storage_queue_scheduler="round_robin",storage_queue_packet_size_bits=200000)
        if self.ack_queue:
            if not self.dual_queue:
                raise ValueError("确认重传需要启用双队列")
            propulsion.update(storage_partitions=[[3e9,2e6,5e6,5e6],[3e9,2e6,5e6,5e6]],
                              storage_queue_packet_size_bits=256, mission_mode="downlink",
                              rf_fec_delivery_enabled=True, rf_modcod_mode="fixed",
                              rf_modcod_profile=1, rf_modcod_symbol_rate=2048.,
                              downlink_window_size=4, downlink_feedback_delay_s=.8,
                              downlink_retransmission_timeout_s=2.)
        if self.radio_pass:
            propulsion.update(
                rf_station_network=[[0, 0, 0, 0, 5000000], [1, 2, 0, 0, 5000000]],
                rf_station_windows=[[1, 0, 25], [2, 25, 60]],
                rf_transmitter_startup_delay_s=5., rf_misc_loss_db=38.,
                rf_modcod_mode="adaptive", rf_modcod_profile=3,
            )
        if self.timeline:
            propulsion["mission_schedule"] = [[t, twin_forecast.MODES.index(mode)] for t, mode in self.timeline]
        if self.short_transfer:
            from .twin_propulsion import installation
            propulsion.update(installation(self))
        return dict(**propulsion, **self.model_dump(exclude={"multi_pass","dual_queue","ack_queue","radio_pass","short_transfer","repeated_recovery","recovery_policy","wheel_events","payload_events","prop_events","comm_events","thermal_events","power_events","sensor_events","timeline","commands","propellant_kg","altitude_km", "soc_percent", "temperature_c", *WheelParameters.model_fields}),
                    rw_friction_mode="coulomb_viscous" if self.rw_viscous_friction_nms else "disabled",
                    orbit_radius_m=6378137 + self.altitude_km * 1000, eccentricity=0,
                    initial_soc=self.soc_percent / 100, initial_battery_temp_k=self.temperature_c + 273.15)


class Ramp(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0, le=3600)
    capacity_wh: float = Field(gt=0, le=100000)
    efficiency: float = Field(gt=0, le=1)


class ThermalRamp(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    start_s: float = Field(ge=4)
    end_s: float = Field(gt=4, le=3600)
    capacity_j_k: float = Field(ge=3, le=9000)
    conductance_w_k: float = Field(ge=0, le=20)


class AttitudeRamp(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    start_s: float = Field(ge=4)
    end_s: float = Field(gt=4, le=3600)
    rw_viscous_friction_nms: float = Field(ge=0, le=.01)
    controller_k: float = Field(gt=0, le=100)


class Design(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=64)
    duration: int = Field(60, ge=2, le=28800)
    physical: Domain
    simulation: Domain
    source: str | None = None
    limits: twin_health.Limits = Field(default_factory=twin_health.Limits)
    state_gain: float = Field(1., ge=0., le=1., allow_inf_nan=False)
    stream: bool = False
    recording: str | None = Field(None, pattern="^[a-f0-9]{64}$")
    adaptive_wheels: bool = False
    mc_reference: str | None = Field(None, pattern="^[a-f0-9]{32}$")
    mc_first: int | None = Field(None, ge=0, le=2147483588)
    study_id: str | None = Field(None, pattern="^[a-f0-9]{32}$")
    measurement: Measurement | None = None
    wheel_ramp: WheelRamp | None = None
    on_demand: bool = False
    continuous_handoff: bool = False  # Missing in legacy archives.
    wheel_tracking: Literal["off","once","continuous"] | None = None
    attitude_ramp: AttitudeRamp | None = None
    attitude_tracking: Literal["off","once","continuous"] | None = None
    thermal_ramp: ThermalRamp | None = None
    thermal_tracking: Literal["off","once","continuous"] | None = None
    ramp: Ramp | None = None
    power_tracking: Literal["off","once","continuous"] | None = None
    calibrate_heater: bool = False
    fit_group: Literal["capacity", "solar", "thermal", "attitude", "joint"] | None = None
    gain: Literal[0.15, 0.35, 0.7] = 0.35
    cutoff: float | None = Field(None, ge=0, le=3600)


def tracking_types(cfg):
    if cfg.wheel_tracking:
        profile_type, fit_type, ramp = WheelProfile, WheelFit, cfg.wheel_ramp
        if cfg.measurement:
            fit_type = NoisyWheelFit
    elif cfg.attitude_tracking:
        profile_type, fit_type, ramp = AttitudeProfile, AttitudeFit, cfg.attitude_ramp
    elif cfg.thermal_tracking:
        profile_type, fit_type, ramp = ThermalProfile, ThermalFit, cfg.thermal_ramp
    else:
        profile_type, fit_type, ramp = PowerProfile, PowerFit, cfg.ramp
    return profile_type, fit_type, ramp


def engine(key, config, duration, profile=None):
    spec = InteractiveSessionSpec(
        session_id=key, capability_id="whole_spacecraft.unified_native.v1",
        task_spec={"parameters": {"values": config.native()},
                   "simulation":{"solver":{"step_s":.5 if config.multi_pass else .1}}},
        max_sim_time_s=duration, quantum_s=STEP,
    )
    runtime, _ = build_persistent_runtime(spec)
    if config.sensor_events:
        profile.injection = SensorEvents(config.wheel_events, config.sensor_events)
        runtime.config = replace(runtime.config, events=tuple(profile.injection.events + profile.injection.native))
    elif config.wheel_events:
        profile.injection = WheelEvents(config.wheel_events)
        runtime.config = replace(runtime.config, events=tuple(profile.injection.events))
    if config.power_events:
        profile.eps_events = PowerEvents(config.power_events)
        runtime.config = replace(runtime.config, events=(*runtime.config.events,*profile.eps_events.events))
    if config.payload_events:
        profile.payload_events = PayloadEvents(config.payload_events)
    if config.prop_events:
        profile.prop_events = PropEvents(config.prop_events)
    if config.comm_events:
        profile.comm_events = CommEvents(config.comm_events)
    if config.thermal_events:
        profile.thermal_events = ThermalEvents(config.thermal_events)
    if config.payload_events or config.prop_events or config.comm_events or config.thermal_events or config.timeline or config.commands or config.wheel_events or config.sensor_events or config.power_events:
        profile.timed_commands = tuple(config.commands)
    if isinstance(profile, AttitudeProfile):
        runtime.config = replace(runtime.config, twin_attitude_profile=profile)
    elif isinstance(profile, ThermalProfile):
        runtime.config = replace(runtime.config, twin_thermal_profile=profile)
    elif profile is not None:
        runtime.config = replace(runtime.config, twin_power_profile=profile)
    if config.short_transfer:
        from .twin_propulsion import plan
        from .twin_recovery import RecoveryGuidance
        profile.guidance_factory = RecoveryGuidance
        profile.policy = config.recovery_policy
        profile.repeated = config.repeated_recovery
        runtime.config = replace(runtime.config, transfer_plan=plan(config))
    runtime.prepare()
    return runtime


def project(row):
    return {k: float(row[k]) for k in FIELDS if row.get(k) is not None and math.isfinite(row[k])}


class HeaterFit:
    """Online least squares for draw = on * rated watts, using powered samples only."""

    def __init__(self):
        self.count = 0
        self.estimate = 0.
        self.pending = None
        self.confirmed = None

    def update(self, pair, runtime, session, duration):
        obs, sim, t = pair["physical"], pair["simulation"], pair["t"]
        actual = sim[RATING]
        rejected = bool(runtime.take_command_rejections()) if self.pending is not None else False
        if self.pending is not None:
            if rejected or not math.isclose(actual, self.pending, abs_tol=.001):
                rejected = True
            else:
                self.confirmed = t
            self.pending = None

        draw = obs.get(DRAW)
        usable = (t > 0 and obs.get("eps.pdu.heater_enabled") == 1
                  and obs.get("thermal.heater.heater_on") == 1
                  and draw is not None and 0 < draw <= 100)
        if usable:
            self.count += 1
            self.estimate += (draw - self.estimate) / self.count
        if (usable and self.count >= 3 and t < duration and not rejected
                and abs(actual - self.estimate) > .01):
            runtime.apply_command(Telecommand(
                command_id=f"fit-{pair['sequence']}", session_id=session, session_revision=0,
                operation="thermal.heater.parameters.set", target="whole_spacecraft",
                actor_id="twin", actor_role="operator", execute_at_sim_time_s=t,
                parameters=dict(circuit="battery", power_w=self.estimate,
                                setpoint_k=sim["thermal.heater.setpoint_k"],
                                hysteresis_k=sim["thermal.heater.hysteresis_k"])))
            self.pending = self.estimate
        return dict(samples=self.count, usable=bool(usable), estimate_w=self.estimate if self.count else None,
                    applied_w=actual, requested_w=self.pending, confirmed_s=self.confirmed, rejected=rejected)


class TwinStore:
    def __init__(self, root: Path):
        self.path = root / "twin.sqlite3"
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.pending = None
        self.rollback_requested = False
        self.mc_cache = {}
        self.worker = None
        self.forecast_thread = None
        self.snapshots = twin_forecast.HotSnapshots()
        self.active = None
        with closing(self.db()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS forecasts(id TEXT PRIMARY KEY,task TEXT,created REAL,request TEXT,state TEXT,result TEXT);
                CREATE TABLE IF NOT EXISTS forecast_factors(
                    forecast TEXT, strategy INTEGER, success INTEGER, failure INTEGER, payload BLOB NOT NULL,
                    PRIMARY KEY(forecast,strategy,success,failure));
                CREATE TABLE IF NOT EXISTS forecast_samples(
                    forecast TEXT, trial INTEGER, strategy INTEGER, payload BLOB NOT NULL,
                    PRIMARY KEY(forecast,trial,strategy));
                DELETE FROM forecast_samples WHERE NOT EXISTS (
                    SELECT 1 FROM forecasts WHERE id=forecast_samples.forecast AND state='done');
                UPDATE forecasts SET state='interrupted' WHERE state='running';
                CREATE TABLE IF NOT EXISTS stream_state(task TEXT PRIMARY KEY, next_seq INTEGER DEFAULT 0,
                    received INTEGER DEFAULT 0, duplicates INTEGER DEFAULT 0, reordered INTEGER DEFAULT 0,
                    updated REAL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS packets(task TEXT, seq INTEGER, stamp REAL, data TEXT, PRIMARY KEY(task,seq));
                CREATE INDEX IF NOT EXISTS packet_clock ON packets(task,stamp);
                CREATE TABLE IF NOT EXISTS recordings(id TEXT PRIMARY KEY, meta TEXT);
                CREATE TABLE IF NOT EXISTS samples(
                    recording TEXT, seq INTEGER, stamp REAL, data TEXT, PRIMARY KEY(recording,seq));
                CREATE TABLE IF NOT EXISTS tasks(
                    id TEXT PRIMARY KEY, config TEXT, state TEXT, created REAL, error TEXT);
                CREATE TABLE IF NOT EXISTS twin_native_v1(
                    task TEXT,seq INTEGER,data BLOB,digest BLOB,PRIMARY KEY(task,seq)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS wheel_inputs(
                    task TEXT,seq INTEGER,data BLOB,digest BLOB,PRIMARY KEY(task,seq)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS frames(
                    task TEXT, seq INTEGER, pair TEXT, PRIMARY KEY(task,seq));
                UPDATE tasks SET state='interrupted' WHERE state IN ('running','paused','starting');
            """)

    def db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def import_recording(self, upload: Recording):
        meta, samples = parse(upload,set(FIELDS))
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("INSERT OR IGNORE INTO recordings VALUES(?,?)",
                          (meta["id"],json.dumps(meta))).rowcount:
                db.executemany("INSERT INTO samples VALUES(?,?,?,?)",
                               ((meta["id"],*row) for row in samples))
            return json.loads(db.execute("SELECT meta FROM recordings WHERE id=?",(meta["id"],)).fetchone()[0])

    def recordings(self):
        with closing(self.db()) as db:
            return [json.loads(r[0]) for r in db.execute("SELECT meta FROM recordings ORDER BY rowid DESC")]

    def tasks(self, key=None):
        with closing(self.db()) as db:
            rows = db.execute("""SELECT *, (SELECT max(seq) FROM frames WHERE task=tasks.id) AS last,
                EXISTS(SELECT 1 FROM twin_native_v1 WHERE task=tasks.id AND seq=1
                       AND instr(data,cast('"loop":' as blob))>0) AS loop_snapshot,
                EXISTS(SELECT 1 FROM twin_native_v1 WHERE task=tasks.id AND seq=1
                       AND instr(data,cast('"energy":' as blob))>0) AS energy_snapshot
                FROM tasks WHERE ? IS NULL OR id=? ORDER BY created DESC""", (key, key))
            return [dict(dict(r), config=json.loads(r["config"])) for r in rows]

    def get(self, key):
        rows = self.tasks(key)
        if not rows:
            raise HTTPException(404, "找不到孪生任务")
        return rows[0]

    def mc_factors(self, cfg):
        # Calibration seeds are always the upper half. Validation never writes
        # or contributes to the frozen coefficients.
        first = cfg.mc_first
        if cfg.mc_reference:
            ref = self.get(cfg.mc_reference)
            original = Design(**ref["config"])
            start = original.mc_first
            if (start is None or original.mc_reference or ref["state"] != "sealed"
                    or ref["last"] != 2 * original.duration or not original.measurement
                    or not start <= original.measurement.seed < start + 30):
                raise HTTPException(422, "请选择已完成的原始蒙特卡洛验证归档")
            if (first is None or not first <= cfg.measurement.seed < first + 30
                    or (first < start + 60 and first + 30 > start)
                    or cfg.study_id == original.study_id):
                raise HTTPException(422, "泛化验证需独立分组，30 个种子不能与原校准或验证种子重叠")
            with closing(self.db()) as db:
                row = db.execute("SELECT pair FROM frames WHERE task=? ORDER BY seq DESC LIMIT 1",
                                 (cfg.mc_reference,)).fetchone()
            frozen = json.loads(row[0])["calibration"].get("ci_factor") if row else None
            from .twin_wheels import KEYS
            if not frozen or set(frozen) != set(KEYS) or not all(math.isfinite(v) and v > 0 for v in frozen.values()):
                raise HTTPException(422, "归档缺少完整的逐参数校准系数")
            return frozen
        if first is None or cfg.measurement.seed >= first+30:
            return None
        signature = cfg.model_dump(exclude={"name": True, "measurement": {"seed"}})
        cache_key = json.dumps(signature, sort_keys=True)
        if cache_key in self.mc_cache:
            return self.mc_cache[cache_key]
        seeds = {}
        for task in self.tasks():
            if task["config"].get("study_id")!=cfg.study_id or task["state"]!="sealed" or task["last"]!=2*cfg.duration:
                continue
            ref = Design(**task["config"])
            if ref.model_dump(exclude={"name": True, "measurement": {"seed"}})!=signature:
                continue
            seed = ref.measurement.seed
            if first+30<=seed<first+60:
                seeds[seed] = task["id"]
        if len(seeds)!=30:
            raise HTTPException(422,"请先完成同一工况下的 30 个独立校准种子")
        with closing(self.db()) as db:
            def series(task):
                for row in db.execute("SELECT pair FROM frames WHERE task=? ORDER BY seq",(task,)):
                    yield json.loads(row[0])["calibration"]
            try:
                factors = calibrated_factors(series(key) for key in seeds.values())
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from exc
        self.mc_cache[cache_key] = factors
        return factors

    def save(self, cfg: Design):
        cfg = cfg.model_copy(deep=True, update={"continuous_handoff": cfg.on_demand})
        for domain in (cfg.physical, cfg.simulation):
            domain.repeated_recovery = domain.short_transfer
        for domain in (cfg.physical, cfg.simulation):
            if domain.radio_pass and (not domain.dual_queue or not domain.ack_queue or domain.multi_pass):
                raise HTTPException(422,"双站自适应过境需要普通步长和双队列确认重传")
        for domain in (cfg.physical, cfg.simulation):
            if domain.payload_events and (not cfg.on_demand or domain.multi_pass
                    or (domain.propellant_kg and not domain.short_transfer)
                    or len({e.kind for e in domain.payload_events}) != len(domain.payload_events)
                    or any(e.start >= cfg.duration for e in domain.payload_events)):
                raise HTTPException(422,"载荷事件需标准步长与按需重建，每类限一次且早于结束，带推进剂时需启用变轨")
            if domain.prop_events and (not domain.short_transfer
                    or len({e.kind for e in domain.prop_events}) != len(domain.prop_events)
                    or any(e.start >= cfg.duration for e in domain.prop_events)):
                raise HTTPException(422,"推进故障需双脉冲变轨，每类限一次且早于结束")
            if domain.comm_events:
                if (not cfg.on_demand or not domain.radio_pass
                        or len({e.kind for e in domain.comm_events}) != len(domain.comm_events)
                        or any(e.start >= cfg.duration for e in domain.comm_events)):
                    raise HTTPException(422,"通信故障需双站自适应过境、按需重建，每类限一次且早于结束")
            if domain.thermal_events:
                if (not cfg.on_demand or domain.multi_pass or (domain.propellant_kg and not domain.short_transfer)
                        or len({e.kind for e in domain.thermal_events}) != len(domain.thermal_events)
                        or any(e.start >= cfg.duration for e in domain.thermal_events)):
                    raise HTTPException(422,"热控事件需标准步长与按需重建，每类限一次且早于任务结束，带推进剂时需启用变轨")
            if domain.power_events:
                if (not cfg.on_demand or domain.multi_pass or (domain.propellant_kg and not domain.short_transfer)
                        or len({e.kind for e in domain.power_events}) != len(domain.power_events)
                        or any(e.start >= cfg.duration for e in domain.power_events)):
                    raise HTTPException(422,"电源事件需标准步长与按需重建，每类限一次且早于任务结束，带推进剂时需启用变轨")
            if domain.sensor_events:
                if (not cfg.on_demand or domain.multi_pass or (domain.propellant_kg and not domain.short_transfer)
                        or len({e.kind for e in domain.sensor_events}) != len(domain.sensor_events)
                        or any(e.start >= cfg.duration for e in domain.sensor_events)):
                    raise HTTPException(422, "传感器事件需标准步长与按需重建，每类限一次且早于任务结束，带推进剂时需启用变轨")
            if domain.wheel_events:
                if (not cfg.on_demand or domain.multi_pass or (domain.propellant_kg and not domain.short_transfer) or
                        len({e.wheel for e in domain.wheel_events}) != len(domain.wheel_events) or
                        any(e.start >= cfg.duration for e in domain.wheel_events)):
                    raise HTTPException(422, "请使用标准步长、逐轮持续辨识与按需重建，每轮限一个事件，起点须早于任务结束。装载推进剂时需启用双脉冲变轨")
            if domain.timeline or domain.commands:
                if not cfg.on_demand or domain.multi_pass:
                    raise HTTPException(422,"时间线与定时遥控需使用标准同步和逐轮持续辨识的按需重建")
                for rows in (domain.timeline, domain.commands):
                    prev = -1.
                    for t, _ in rows:
                        if not (prev < t < cfg.duration and t >= 0 and (2*t).is_integer()):
                            raise HTTPException(422,"各表时刻须递增，以 0.5 秒为间隔且小于运行时长")
                        prev = t
        if cfg.simulation.short_transfer or cfg.physical.short_transfer:
            if not cfg.on_demand or cfg.duration < 60 or not all(
                d.short_transfer and d.propellant_kg >= .1 and not d.multi_pass
                for d in (cfg.physical, cfg.simulation)
            ):
                raise HTTPException(422,"双脉冲变轨需两域各装至少 0.1 kg 推进剂，使用按需重建，时长至少 60 秒")
        if cfg.physical.multi_pass != cfg.simulation.multi_pass:
            raise HTTPException(422,"多轨工况需同时用于两域")
        if cfg.simulation.multi_pass:
            if cfg.duration>14400:
                raise HTTPException(422,"多轨加速最长 14400 秒")
            if (cfg.source or cfg.recording or cfg.stream or cfg.fit_group or cfg.calibrate_heater or
                    cfg.power_tracking or cfg.thermal_tracking or cfg.attitude_tracking or cfg.wheel_tracking):
                raise HTTPException(422,"多轨加速仅用于虚拟物理星，请关闭在线辨识")
        elif cfg.duration>3600 and (cfg.wheel_tracking!="continuous" or cfg.source or
                                    cfg.recording or cfg.stream or cfg.study_id):
            raise HTTPException(422,"超过 3600 秒请使用虚拟样机逐轮持续辨识或多轨加速")
        if cfg.limits.cold >= cfg.limits.hot:
            raise HTTPException(422,"温度下限须小于上限")
        if cfg.stream and (cfg.recording or cfg.source or cfg.fit_group or cfg.calibrate_heater or
                           cfg.power_tracking or cfg.thermal_tracking or cfg.wheel_tracking or cfg.attitude_tracking):
            raise HTTPException(422,"实时输入单独使用，不能叠加模拟物理源或预设校准")
        if cfg.recording:
            rec = next((r for r in self.recordings() if r["id"] == cfg.recording), None)
            if not rec or rec["frames"] <= cfg.duration*2:
                raise HTTPException(422,"文件没有覆盖本次运行时长")
            if (cfg.source or cfg.calibrate_heater or cfg.fit_group or cfg.power_tracking
                    or cfg.thermal_tracking or cfg.attitude_tracking or cfg.measurement or cfg.wheel_ramp):
                raise HTTPException(422,"文件仅支持原帧对照或使用文件内逐轮遥测辨识")
            if cfg.wheel_tracking and not rec["wheel"]:
                raise HTTPException(422,"文件缺少逐轮辨识所需的成对轮速、力矩或控制参数")
        if cfg.mc_reference and (cfg.mc_first is None or cfg.source):
            raise HTTPException(422, "泛化验证需使用独立的虚拟物理样机")
        if cfg.mc_first is not None and (not cfg.study_id or not cfg.measurement or cfg.wheel_tracking!="continuous"
                or not cfg.mc_first<=cfg.measurement.seed<cfg.mc_first+60):
            raise HTTPException(422,"蒙特卡洛验证需使用逐轮持续校准和分离的种子范围")
        if cfg.study_id and not cfg.measurement:
            raise HTTPException(422, "多种子对照仅用于含噪遥测")
        if cfg.measurement:
            if not cfg.wheel_tracking:
                raise HTTPException(422, "含噪遥测仅用于逐轮摩擦与姿控对照")
            if cfg.duration < 6 + 2*cfg.measurement.delay_s:
                raise HTTPException(422, "任务时长至少为 6 秒加两倍采样延迟")
        if cfg.on_demand and (cfg.wheel_tracking!="continuous" or cfg.study_id or cfg.source or cfg.recording or cfg.stream):
            raise HTTPException(422,"按需重建仅支持虚拟样机逐轮持续校准")
        if cfg.wheel_ramp and not cfg.wheel_tracking:
            raise HTTPException(422, "请先选择逐轮摩擦与姿控对照")
        if cfg.wheel_tracking:
            if cfg.fit_group or cfg.power_tracking or cfg.thermal_tracking or cfg.attitude_tracking or cfg.calibrate_heater or cfg.duration < 6:
                raise HTTPException(422, "逐轮摩擦与姿控对照需单独运行至少 6 秒")
            r = cfg.wheel_ramp
            if not cfg.source and not cfg.recording and (not r or not r.start_s < r.end_s <= cfg.duration):
                raise HTTPException(422, "变化从第 4 秒或之后开始，结束时间须在任务内")
        if cfg.attitude_ramp and not cfg.attitude_tracking:
            raise HTTPException(422, "请先选择姿控时变对照")
        if cfg.attitude_tracking:
            if cfg.fit_group or cfg.power_tracking or cfg.thermal_tracking or cfg.calibrate_heater or cfg.duration < 6:
                raise HTTPException(422, "姿控时变对照需单独运行至少 6 秒")
            r = cfg.attitude_ramp
            if not cfg.source and (not r or not r.start_s < r.end_s <= cfg.duration):
                raise HTTPException(422, "姿控变化从第 4 秒或之后开始，结束时间须在任务内")
        if cfg.thermal_ramp and not cfg.thermal_tracking:
            raise HTTPException(422, "请先选择热控时变对照")
        if cfg.thermal_tracking:
            if cfg.fit_group or cfg.power_tracking or cfg.calibrate_heater or cfg.duration < 6:
                raise HTTPException(422, "热控时变对照需单独运行至少 6 秒")
            r = cfg.thermal_ramp
            if not cfg.source and (not r or not r.start_s < r.end_s <= cfg.duration):
                raise HTTPException(422, "热控变化从第 4 秒或之后开始，结束时间须在任务内")
        if cfg.ramp and not cfg.power_tracking:
            raise HTTPException(422, "请先选择电源退化对照")
        if cfg.power_tracking:
            if cfg.fit_group or cfg.calibrate_heater or cfg.duration < 6:
                raise HTTPException(422, "电源退化对照需单独运行至少 6 秒")
            if not cfg.source:
                r = cfg.ramp
                if (not r or not 4 <= r.start_s < r.end_s <= cfg.duration
                        or r.capacity_wh > cfg.physical.battery_capacity_wh
                        or r.efficiency > cfg.physical.solar_efficiency):
                    raise HTTPException(422, "退化从第 4 秒或之后开始，结束时间须在任务内，终值不能超过初值")
        if cfg.fit_group and (cfg.calibrate_heater or cfg.duration < 5):
            raise HTTPException(422, "参数辨识需至少 5 秒，请单独选择一种校准模式")
        if cfg.cutoff is not None and cfg.cutoff > cfg.duration:
            raise HTTPException(422, "校正截止时间超过任务时长")
        if cfg.source:
            source = self.get(cfg.source)
            if source["state"] not in ("sealed", "interrupted") or (source["last"] or 0) < cfg.duration * 2:
                raise HTTPException(422, "请选用覆盖本次运行时长的物理域归档")
            if source["config"].get("stream"):
                raise HTTPException(422,"请使用原始数据包复播实时输入")
            if source["config"].get("recording"):
                raise HTTPException(422, "请直接选用原始遥测文件")
            if cfg.wheel_tracking:
                if not source["config"].get("wheel_tracking"):
                    raise HTTPException(422, "请选择逐轮摩擦与姿控对照的物理域归档")
                if cfg.measurement and cfg.measurement.jitter_s and not (source["config"].get("measurement") or {}).get("jitter_s"):
                    raise HTTPException(422, "该归档未记录抖动采样点，请改用模拟物理星或启用过采样抖动的归档")
                cfg.wheel_ramp = WheelRamp(**source["config"]["wheel_ramp"])
            if cfg.attitude_tracking:
                if not source["config"].get("attitude_tracking"):
                    raise HTTPException(422, "请选择姿控时变对照的物理域归档")
                cfg.attitude_ramp = AttitudeRamp(**source["config"]["attitude_ramp"])
            if cfg.thermal_tracking:
                if not source["config"].get("thermal_tracking"):
                    raise HTTPException(422, "请选择热控时变对照的物理域归档")
                cfg.thermal_ramp = ThermalRamp(**source["config"]["thermal_ramp"])
            if cfg.power_tracking:
                if not source["config"].get("power_tracking"):
                    raise HTTPException(422, "请选择有电源退化记录的物理域归档")
                cfg.ramp = Ramp(**source["config"]["ramp"])
            if cfg.fit_group:
                with closing(self.db()) as db:
                    row = db.execute("SELECT pair FROM frames WHERE task=? AND seq=1", (cfg.source,)).fetchone()
                if not set(EXTRA).issubset(json.loads(row[0])["physical"]):
                    raise HTTPException(422, "归档缺少参数辨识所需遥测，请选择新版物理域归档")
            if cfg.calibrate_heater:
                with closing(self.db()) as db:
                    first = db.execute("SELECT pair FROM frames WHERE task=? AND seq=0", (cfg.source,)).fetchone()
                if DRAW not in json.loads(first[0])["physical"]:
                    raise HTTPException(422, "此归档缺少加热器实耗，请选择新版归档或模拟物理星")
            cfg.physical = Domain(**source["config"]["physical"])
        self.mc_factors(cfg)
        key = uuid4().hex
        with closing(self.db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if cfg.stream:
                db.execute("INSERT INTO stream_state(task) VALUES(?)",(key,))
            db.execute("INSERT INTO tasks VALUES(?,?,?,?,?)",
                       (key, cfg.model_dump_json(), "ready", time.time(), None))
        return self.get(key)

    def mark(self, key, state, error=None):
        with closing(self.db()) as db:
            db.execute("UPDATE tasks SET state=?,error=? WHERE id=?", (state, error, key))

    def control(self, key, action):
        wait = None
        with self.lock:
            if self.pending:
                raise HTTPException(409, "正在单步")
            task = self.get(key)
            state = task["state"]
            if action == "start" and state == "ready":
                if self.active:
                    raise HTTPException(409, "已有运行中或暂停的孪生任务，请先结束")
                self.rollback_requested = False
                self.active = key
                self.mark(key, "starting")
                self.wake.clear()
                self.worker = threading.Thread(target=self.run, args=(key, Design(**task["config"])), daemon=True)
                self.worker.start()
            elif key != self.active:
                raise HTTPException(409, "请选择当前孪生任务")
            elif action == "pause" and state == "running":
                self.mark(key, "paused")
            elif action == "resume" and state == "paused":
                self.mark(key, "running")
            elif action == "step" and state == "paused":
                if task["config"].get("stream"):
                    last = task["last"] if task["last"] is not None else -1
                    with closing(self.db()) as db:
                        if not twin_stream.aligned_batch(db,key,last+1,max(1,last+1)):
                            raise HTTPException(409,"请等待下一帧遥测或补包")
                self.pending = wait = threading.Event()
            elif action == "rollback" and state in ("running", "paused") and (task["config"].get("fit_group") or task["config"].get("power_tracking") or task["config"].get("thermal_tracking") or task["config"].get("attitude_tracking") or task["config"].get("wheel_tracking")):
                with closing(self.db()) as db:
                    row = db.execute("SELECT pair FROM frames WHERE task=? ORDER BY seq DESC LIMIT 1", (key,)).fetchone()
                if (not row or self.rollback_requested or
                        json.loads(row[0])["calibration"]["phase"] not in ("active", "accepted", "validating", "watching")):
                    raise HTTPException(409, "当前没有可回退的校准结果")
                self.rollback_requested = True
            elif action == "stop":
                self.mark(key, "sealed")
                self.active = None
            else:
                raise HTTPException(409, "当前状态不允许此操作")
            self.wake.set()
        if wait and not wait.wait(30):
            raise HTTPException(504, "单步超时，请刷新核实")
        return self.get(key)

    def run(self, key, cfg):
        runtimes = []
        online = None
        try:
            if cfg.power_tracking or cfg.thermal_tracking or cfg.attitude_tracking or cfg.wheel_tracking:
                profile_type, fit_type, ramp = tracking_types(cfg)
                def tracked_engine(prefix, domain, profile):
                    if cfg.measurement:
                        profile.jitter = bool(cfg.measurement.jitter_s)
                    if cfg.on_demand and prefix in ("s","c"):
                        from . import twin_native
                        profile.save_energy = not domain.propellant_kg or domain.short_transfer
                        profile.save_schedule = True
                        profile.save_native = True
                        profile.native_hook = twin_native.checkpoint
                    return engine(prefix+key, domain, cfg.duration, profile)

                if not cfg.source and not cfg.recording:
                    runtimes.append(tracked_engine("p", cfg.physical, profile_type(cfg.physical, ramp)))
                simulation = tracked_engine("s", cfg.simulation, profile_type(cfg.simulation))
                online = fit_type(cfg, lambda c, profile: tracked_engine("c", c, profile))
            else:
                if not cfg.source and not cfg.recording and not cfg.stream:
                    runtimes.append(engine("p"+key, cfg.physical, cfg.duration))
                simulation = engine("s"+key, cfg.simulation, cfg.duration)
            runtimes.append(simulation)
            if cfg.mc_first is not None:
                factors = self.mc_factors(cfg)
                if factors is not None:
                    online.factors = factors
            if cfg.fit_group:
                online = OnlineFit(cfg, lambda config: engine("c"+key, config, cfg.duration))
            if cfg.calibrate_heater:
                fit = HeaterFit()
                runtimes.append(engine("b"+key, cfg.simulation, cfg.duration))
            with closing(self.db()) as db:
                seq = -1
                previous = None
                health = twin_health.Health(cfg.limits)

                def advance():
                    nonlocal seq, previous
                    try:
                        target = max(1, seq+1)*STEP
                        if cfg.simulation.multi_pass and not self.pending:
                            target=min(cfg.duration,max(0,seq)*STEP+30)
                        if cfg.stream:
                            live = twin_stream.aligned_batch(db,key,seq+1,int(target*2))
                            if not live:
                                return
                        batches = [list(r.advance_to(target)) for r in runtimes]
                        if cfg.stream:
                            batches.insert(0,live)
                        if cfg.recording:
                            rows = db.execute("SELECT seq,stamp,data FROM samples WHERE recording=? AND seq>? AND seq<=? ORDER BY seq",
                                              (cfg.recording,seq,int(target*2)))
                            batches.insert(0,[dict(json.loads(data),time_s=index*STEP,source_time_s=stamp)
                                              for index,stamp,data in rows])
                        if cfg.source:
                            history = db.execute("SELECT pair FROM frames WHERE task=? AND seq>? AND seq<=? ORDER BY seq",
                                                 (cfg.source, seq, int(target*2)))
                            pairs = (json.loads(r[0]) for r in history)
                            batches.insert(0, [dict(pair["physical"], time_s=pair["t"]) for pair in pairs])
                        if not batches[0] or len(batches[0]) != len(batches[1]):
                            raise ValueError("unpaired frames")
                        if cfg.simulation.multi_pass:
                            db.execute("BEGIN IMMEDIATE")
                        for left, right, *baseline in zip(*batches, strict=True):
                            t = (seq+1)*STEP
                            if any(abs(row["time_s"]-t) > 1e-8 for row in (left, right, *baseline)):
                                raise ValueError("unaligned clocks")
                            pair = dict(sequence=seq+1, t=t, physical=project(left), simulation=project(right))
                            if cfg.stream:
                                pair["source_sequences"] = left["source_sequences"]
                            if cfg.recording or cfg.stream:
                                pair["source_time_s"] = left["source_time_s"]
                            if online:
                                pair["baseline"] = pair["simulation"]
                                online.update(pair, self.rollback_requested)
                                self.rollback_requested = False
                            if cfg.calibrate_heater:
                                pair["baseline"] = project(baseline[0])
                                pair["calibration"] = fit.update(pair, simulation, "s"+key, cfg.duration)
                            pair["analysis"] = twin_state.analyze(pair,previous,cfg.state_gain)
                            pair["health"] = health.update(pair)
                            previous = pair
                            if seq>=0 and cfg.wheel_tracking=="continuous" and not cfg.study_id:
                                db.execute("BEGIN IMMEDIATE")
                                if cfg.on_demand:
                                    from . import twin_native
                                    selected = online.trial if online.phase=="active" else simulation
                                    index,data = selected.config.twin_attitude_profile.native
                                    if index!=seq+1:
                                        raise ValueError("动力学快照时刻错位")
                                    db.execute("INSERT INTO twin_native_v1 VALUES(?,?,?,?)",
                                               (key,index,data,twin_native.digest(key,index,data)))
                                db.execute("INSERT INTO wheel_inputs VALUES(?,?,?,?)",
                                           twin_forecast.journal_entry(key,seq+1,online))
                            db.execute("INSERT INTO frames VALUES(?,?,?)", (key, seq+1, json.dumps(pair, allow_nan=False)))
                            seq += 1
                        if seq*STEP != target:
                            raise ValueError("missing sample")
                        db.commit()
                        if not cfg.on_demand and not cfg.study_id and not twin_forecast.fixed_model(cfg) and target < cfg.duration:
                            self.snapshots.publish(self,key,cfg,seq,online)
                        if target >= cfg.duration:
                            self.mark(key, "sealed")
                            self.active = None
                    except Exception:
                        db.rollback()
                        self.fail(key)
                with self.lock:
                    if self.active != key:
                        return
                    self.mark(key, "running")
                    advance()
                while True:
                    delay = .005 if cfg.study_id or cfg.duration>3600 or cfg.simulation.multi_pass else STEP
                    if not cfg.on_demand and cfg.duration>3600 and cfg.wheel_tracking=="continuous" and not self.wake.is_set():
                        delay = self.snapshots.pacing(key)
                    self.wake.wait(delay)
                    with self.lock:
                        if self.active != key:
                            return
                        if self.wake.is_set():
                            self.wake.clear()
                            if self.pending:
                                advance()
                                self.pending.set()
                                self.pending = None
                        elif self.get(key)["state"] == "running":
                            advance()
        except Exception:
            with self.lock:
                if self.active == key:
                    self.fail(key)
        finally:
            if online:
                online.close()
            for runtime in runtimes:
                runtime.abort()

    def fail(self, key):
        logging.exception("Twin task %s failed", key)
        self.mark(key, "interrupted", "双域计算中断，仅保留已同步的原始帧")
        self.active = None

    def shutdown(self):
        with self.lock:
            if self.active:
                self.mark(self.active, "interrupted")
                self.active = None
                self.wake.set()
        if self.worker:
            self.worker.join(10)
        self.snapshots.close()
        if self.forecast_thread:
            self.forecast_thread.join(10)


def twin_router(store):
    router = APIRouter(prefix="/twins")
    @router.get("")
    def list_tasks():
        return store.tasks()

    router.add_api_route("", store.save, methods=["POST"])
    router.add_api_route("/recordings", store.recordings, methods=["GET"])
    router.add_api_route("/recordings", store.import_recording, methods=["POST"])

    twin_stream.install(router,store,set(FIELDS))
    twin_forecast.install(router,store,Design)

    @router.post("/{key}/{action}")
    def control(key: str, action: Literal["start","pause","resume","step","stop","rollback"]):
        return store.control(key, action)

    @router.get("/{key}")
    def window(key: str, after: int = Query(-1, ge=-1)):
        task = store.get(key)
        with closing(store.db()) as db:
            rows = db.execute("SELECT pair FROM frames WHERE task=? AND seq>? AND seq<=? ORDER BY seq LIMIT 500",
                              (key, after, task["last"]))
            if task["config"].get("stream"):
                task["stream_status"] = twin_stream.status(db,key)
            if task["config"].get("simulation",{}).get("multi_pass") or task["config"]["duration"]>3600:
                from fastapi import Response
                payload='{"task":'+json.dumps(task)+',"frames":['+','.join(r[0] for r in rows)+']}'
                return Response(payload,media_type="application/json")
            return dict(task=task, frames=[json.loads(r[0]) for r in rows])
    return router
