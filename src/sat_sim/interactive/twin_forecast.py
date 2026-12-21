"""Read-only V3 projections from one archived or live causal state estimate."""
import json
import struct
import zlib
from hashlib import sha256
from collections import OrderedDict
import math
import threading
import time
import logging
from contextlib import closing, ExitStack
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, replace
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .twin_payload_events import FIELDS as PAYLOAD_EVENT_FIELDS
from .twin_prop_events import FIELDS as PROP_EVENT_FIELDS
from .twin_comm_events import FIELDS as COMM_EVENT_FIELDS
from .twin_thermal_events import FIELDS as TH_FIELDS
from .twin_eps_events import FIELDS as EPS_FIELDS
from .twin_events import FIELDS as EVENT_FIELDS, SENSOR_FIELDS, VECTOR_FIELDS
from .models import Telecommand, InteractiveSessionSpec
from .runtime_factory import build_persistent_runtime
from . import twin_state as st, twin_energy, twin_propulsion
from .twin_wheels import WheelProfile, KEYS, CHANNELS, SPEED, MOTOR, DRAG, REQUEST, SIGMA, RATE
LOOP = ( *SPEED,*MOTOR,*DRAG,*REQUEST,*SIGMA,*RATE,
         *(f"adcs.sensor.gyro_measured_body_rad_s_{k}" for k in "xyz"),
         *(f"adcs.sensor_timing.{k}.1.sample_time_s" for k in ("imu","star","mag","css")))

MODES = ("standby","observation","downlink","safe","inertialPoint")
ANGLE = "adcs.pointing_error_deg"


RADIO_FIELDS = (
    "comm.radio.selected_station", "comm.radio.visible_station_count",
    "comm.radio.eligible_station_count", "comm.downlink_rate_bps", "comm.cumulative_delivered_bits",
    *(f"ground_station.station_{i}.{k}" for i in (1, 2) for k in ("available", "has_access")),
    *(f"comm.transmitter.{k}" for k in ("startup_requested", "startup_powered", "startup_ready",
      "startup_elapsed_s", "modcod_profile", "modcod_rate_bps", "modcod_requested_profile")),
    *(f"comm.link_budget.{k}" for k in ("predicted_ebn0_db", "margin_db", "margin_ok", "link_active")),
)
COMM_FIELDS = (
    "data.storage_bits", "data.storage_capacity_bits",
    *(f"comm.fec.{k}" for k in ("attempted_packets", "waiting_feedback_packets", "ack_count",
       "nack_count", "timeout_count", "retransmitted_packets", "window_slots_used", "delivered_bits")),
    *(f"comm.ground_rx.{k}" for k in ("buffered_packets", "duplicate_packets", "delivered_bits")),
)
MISSION_FIELDS = (
    "mission.mode_code", "mission.payload_requested", "mission.downlink_requested",
    "payload.active", "comm.active", "data.storage_bits", "comm.cumulative_delivered_bits",
    *(f"mission.timeline.{k}" for k in ("status","completed_steps","remaining_steps","total_steps")),
    *(f"mission.commands.{k}" for k in ("executed","rejected","pending")),
)
HISTORY_FIELDS = (
    *PAYLOAD_EVENT_FIELDS, *PROP_EVENT_FIELDS, *COMM_EVENT_FIELDS, *TH_FIELDS, *EPS_FIELDS, *EVENT_FIELDS, *SENSOR_FIELDS, *VECTOR_FIELDS,
    *MISSION_FIELDS,
    *COMM_FIELDS, *RADIO_FIELDS, *twin_propulsion.FIELDS, *twin_propulsion.RETRY_FIELDS,
    "adcs.imu_1.sample_time_s", "data.cumulative_offered_bits", "data.cumulative_admitted_bits",
    "data.cumulative_withdrawn_bits", "comm.data_queue.packet_delivered_bps",
    *(f"adcs.control.applied_torque_nm_{i}" for i in range(3)),
    *(f"adcs.rw.command_torque_nm_{i}" for i in range(3)),
    *(f"comm.data_queue.stream_{i}.{field}" for i in (1,2)
      for field in ("queue_bits","downlinked_bits","assembly_bits","downlinked_packets","waiting_ack_packets")),
)
OUTPUT = (*twin_energy.FIELDS,ANGLE,*LOOP,*CHANNELS,*st.FIELDS,*st.ATTITUDE,*HISTORY_FIELDS,"eps.solar_array_power_w",
          "eps.branch.total_power_w","orbit.eclipse_factor","thermal.heater.max_power_w")


class Scenario(BaseModel):
    recovery: Literal["continue","delay"] | None = None
    model_config = ConfigDict(extra="forbid",allow_inf_nan=False)
    timeline: Literal["pause","resume","cancel"] | None = None
    mode: Literal["standby","observation","downlink","safe","inertialPoint"] | None = None
    attitude: tuple[float,float,float] | None = None
    heater_w: float | None = Field(None,ge=0,le=100)
    at_s: float = Field(.5,ge=.5,multiple_of=.5)


from .twin_risk import Risk, evaluate, perturb


class ComputeOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    compute: Literal["auto", "low", "balanced", "high"] = "auto"


class Request(ComputeOptions):
    risk: Risk | None = None
    model_config = ConfigDict(extra="forbid")
    startup: Literal["history","cold","incremental","loop","energy"] = "history"
    prepare_only: bool = False
    sequence: int = Field(ge=0,le=57600)
    horizon: int = Field(ge=2,le=3600)
    orbits: int = Field(0,ge=0,le=3)
    earliest_restart_s: float = Field(0, ge=0, le=60)
    finish_by_s: float = Field(60, ge=0, le=60)
    scenarios: list[Scenario] = Field(default_factory=list,max_length=3)


@dataclass
class Seed:
    position: list
    velocity: list
    mrp: list
    bits: int


def mrp(q):
    w,*v = st.unit(q)
    return [x/(1+w) if w>=0 else -x/(1-w) for x in v]


def target(angles):
    r,p,y = [math.radians(a)/2 for a in angles]
    return mrp(st.product(st.product([math.cos(y),0,0,math.sin(y)],[math.cos(p),0,math.sin(p),0]),
                          [math.cos(r),math.sin(r),0,0]))


def initial(cfg,frame):
    row=frame["analysis"]["state"]
    sim=frame["simulation"]
    values=cfg.simulation.native()
    if not all(k in row for k in (*st.POSITION,*st.VELOCITY,*st.ATTITUDE,st.SOC,st.BATTERY)):
        raise ValueError("缺少轨道、姿态或电热初态")
    pos,vel=st.vector(row,st.POSITION),st.vector(row,st.VELOCITY)
    if not 6.4e6 < math.hypot(*pos)<1e8 or not 100<math.hypot(*vel)<16000:
        raise ValueError("轨道状态超出预测范围")
    if not -100<=row[st.BATTERY]<=150:
        raise ValueError("蓄电池温度超出模型范围")
    if not (0 <= row.get(st.STORAGE,0) <= row.get(st.CAPACITY,6e9) <= 1e12
            and row.get(st.CAPACITY,6e9)>0 and row.get("mission.mode_code",4) in range(len(MODES))
            and 0<=row.get(st.FUEL,0)<=100 and all(abs(row.get(k,0))<=1 for k in st.OMEGA)
            and all(abs(row.get(k,0))<=5000 for k in st.WHEELS)
            and all(-150<=row.get(k,0)<=200 for k in st.TEMP)):
        raise ValueError("存储、任务模式、推进剂或姿态热控初态超出预测范围")
    values.update(initial_soc=row[st.SOC],initial_battery_temp_k=row[st.BATTERY]+273.15,
                  mission_mode=MODES[int(row.get("mission.mode_code",4))],
                  storage_capacity_bits=row.get(st.CAPACITY,6e9))
    for name in ("comm","propulsion","payload"):
        k="thermal."+name+"_temp_c"
        if k in row:
            values["initial_"+name+"_temp_k"]=row[k]+273.15
    for a,k in zip("xyz",st.OMEGA):
        if k in row:
            values["initial_body_rate_"+a+"_rad_s"]=row[k]
    for i,k in enumerate(st.WHEELS):
        if k in row:
            values[f"rw_initial_speed_rad_s_{i}"]=row[k]
    if st.FUEL in row or "propulsion.enabled" in row:
        values.update(propulsion_enabled=False,propulsion_initial_propellant_kg=0.,propulsion_burn_on_time_s=0.)
    if row.get(st.FUEL,0)>0 and row.get("propulsion.enabled",1):
        values.update(propulsion_enabled=True,propulsion_initial_propellant_kg=row[st.FUEL],
                      propulsion_tank_capacity_kg=max(2.,row[st.FUEL]),
                      propulsion_burn_on_time_s=0.)
    for k,ch in (("battery_capacity_wh","eps.effective_battery_capacity_wh"),
                 ("solar_efficiency","eps.panel_efficiency"),("controller_k","adcs.controller_k"),
                 ("battery_heater_power_w","thermal.heater.max_power_w"),
                 ("solar_panel_structure_conductance_w_k","thermal.solar_structure_conductance_w_k")):
        if ch in sim:
            values[k]=sim[ch]
    if "thermal.payload_capacity_j_k" in sim:
        values["payload_specific_heat_j_kg_k"]=sim["thermal.payload_capacity_j_k"]/3.
    if "adcs.rw.viscous_friction_nms" in sim:
        values["rw_viscous_friction_nms"]=sim["adcs.rw.viscous_friction_nms"]
    bits=round(row.get(st.STORAGE,0))
    if cfg.simulation.dual_queue:
        # Cold control only knows total storage, not packet/round-robin history.
        for part in values["storage_partitions"]:
            part[1]=bits/2
        bits=0
    return values,Seed(pos,vel,mrp(st.vector(row,st.ATTITUDE)),bits)


def cold_runtime(cfg,frame,session,horizon):
    values,seed=initial(cfg,frame)
    runtime,_=build_persistent_runtime(InteractiveSessionSpec(session_id=session,
        capability_id="whole_spacecraft.unified_native.v1",task_spec={"parameters":{"values":values},"simulation":{"solver":{"step_s":.5 if cfg.simulation.multi_pass else .1}}},
        max_sim_time_s=horizon,quantum_s=.5))
    profile=None
    if cfg.wheel_tracking:
        profile=WheelProfile(cfg.simulation.model_copy(update={k:frame["simulation"][ch] for k,ch in zip(KEYS,CHANNELS)}))
    runtime.config=replace(runtime.config,twin_initial_state=seed,twin_attitude_profile=profile)
    return runtime


@dataclass
class Barrier:
    """Single-owner native worker stopped at a verified integration boundary."""
    key: str
    session: str
    runtime: object
    origin: dict | None
    fit: object | None = None
    heater: object | None = None
    calibration: dict | None = None
    sequence: int = -1
    rolling: bool = False
    tape: object | None = None
    candidate: bool = False
    chunks: int = 0

    def close(self):
        try:
            if self.fit is not None:
                self.fit.close()
        finally:
            self.runtime.abort()


def model_barrier(cfg,key,session):
    from . import twin

    def start(domain,profile=None):
        if profile and cfg.measurement:
            profile.jitter = bool(cfg.measurement.jitter_s)
        return twin.engine(session,domain,cfg.duration+3600,profile)

    profile = fit = None
    if cfg.power_tracking or cfg.thermal_tracking or cfg.attitude_tracking or cfg.wheel_tracking:
        kind, estimator, _ = twin.tracking_types(cfg)
        profile = kind(cfg.simulation)
        fit = estimator(cfg,start)
    elif cfg.fit_group:
        fit = twin.OnlineFit(cfg,start)
    return Barrier(key,session,start(cfg.simulation,profile),None,fit,
                   twin.HeaterFit() if cfg.calibrate_heater else None)


def history_frames(store, key, after, end):
    """Release SQLite readers before native integration can block a live writer."""
    for start in range(after, end, 32):
        with closing(store.db()) as db:
            rows = db.execute(
                "SELECT pair FROM frames WHERE task=? AND seq>? AND seq<=? ORDER BY seq",
                (key, start, min(start + 32, end)),
            ).fetchall()
        for row in rows:
            yield json.loads(row[0])


def advance_observer(b,cfg,frame,records):
    """Resume both native clocks and the estimator. Only past observations may enter."""
    from . import twin
    end = frame["sequence"]
    while b.sequence < end and end:
        for raw in b.runtime.advance_to(max(1,b.sequence+1)*.5):
            original = next(records,None)
            i = b.sequence+1
            if not original or original["sequence"] != i or original["t"] != .5*i or raw["time_s"] != i*.5:
                raise ValueError("历史帧不连续，无法恢复原生状态")
            pair = dict(sequence=i,t=i*.5,physical=original["physical"],simulation=twin.project(raw))
            saved = original.get("calibration",{})
            if b.fit:
                if i==0 and saved.get("ci_factor"):
                    b.fit.factors = saved["ci_factor"].copy()
                pair["baseline"] = pair["simulation"]
                b.fit.update(pair,saved.get("phase")=="manual" and saved.get("rollback_s")==i*.5)
            if b.heater:
                pair["calibration"] = b.heater.update(pair,b.runtime,b.session,cfg.duration)
            b.origin = pair["simulation"]
            b.calibration = pair.get("calibration")
            b.sequence = i
    if end:
        if b.sequence != end or b.runtime.current_time_s != frame["t"]:
            raise ValueError("分支时钟与归档不一致")
        if json.loads(json.dumps(b.calibration)) != frame.get("calibration"):
            raise ValueError("辨识状态与归档不一致，请复核模型版本")
        for k,v in frame["simulation"].items():
            if k not in b.origin or not math.isclose(b.origin[k],v,abs_tol=1e-8,rel_tol=1e-10):
                raise ValueError("原生重放与归档不一致 · "+k)
    if b.fit and b.fit.phase=="active":
        if b.fit.trial is None or b.fit.trial.current_time_s != frame["t"]:
            raise ValueError("候选模型时钟与归档不一致")
        return b.fit.trial
    return b.runtime


# Keep one command wave for rollback, expanding only when confidence drops.
WAVE = 4
BURST = WAVE+2
SPARES = 2*BURST


# Portable replay state: exact native input decisions, no SWIG pointers.
# Never initialise a new graph from output messages alone.
_DECISION=struct.Struct("<8d")


def pack_decision(online):
    if online.trial is None:
        return b""
    return _DECISION.pack(*online.profile.values)


def journal_entry(key,seq,online):
    data=pack_decision(online)
    return key,seq,data,sha256(f"{key}/{seq}/wheel1".encode()+data).digest()


def read_tape(db,key,end):
    tape=WheelTape(key)
    for seq,data,digest in db.execute(
            "SELECT seq,data,digest FROM wheel_inputs WHERE task=? AND seq<=? ORDER BY seq",
            (key,end)):
        if seq!=len(tape.values) or sha256(f"{key}/{seq}/wheel1".encode()+data).digest()!=digest:
            raise ValueError("逐轮校准记录校验失败")
        if data and tape.first is None:
            tape.first=seq
        tape.values.append(_DECISION.unpack(data) if data else None)
    if len(tape.values)==1:
        return None
    if len(tape.values)!=end+1:
        raise ValueError("逐轮校准记录缺少末帧")
    return tape


class WheelTape:
    """One immutable parameter tuple per committed tick, shared by native spares."""

    def __init__(self,key):
        self.key = key
        self.values = [None]
        self.first = None
        self.active = False
        self.weak_ticks = 0
        self.starts = self.resumes = 0

    def append(self,seq,online):
        if seq != len(self.values):
            raise ValueError("校准参数记录不连续")
        values = tuple(online.profile.values) if online.trial is not None else None
        if values and self.first is None:
            self.first = seq
        self.values.append(values)
        self.active = online.phase=="active"
        # Only scheduling, never feed this threshold back into the estimator.
        confidence=getattr(online,"confidence",None)
        self.weak_ticks=(self.weak_ticks+1 if self.active and confidence is not None
                         and confidence<.95 else 0)


class DrivenWheelProfile(WheelProfile):
    """Apply a bounded slice of past decisions, then hold the last decision."""
    tape = None
    limit = 0

    def apply(self,nanos,wheels,controller):
        if self.tape is not None:
            # A decision made at t starts after t. The first candidate used its
            # initial parameters from zero through the validation start.
            i = max(self.tape.first,min(self.limit,(nanos-1)//500_000_000))
            self.values = self.tape.values[i]
        super().apply(nanos,wheels,controller)


def wheel_spare(cfg,tape,candidate):
    from .twin import engine
    domain = cfg.simulation
    if candidate:
        domain = domain.model_copy(update=dict(zip(KEYS,tape.values[tape.first],strict=True)))
    profile = DrivenWheelProfile(domain)
    profile.jitter = bool(cfg.measurement and cfg.measurement.jitter_s)
    session = "spare-"+uuid4().hex
    runtime = engine(session,domain,cfg.duration+3600,profile)
    tape.starts += 1
    return Barrier(tape.key,session,runtime,None,rolling=True,tape=tape,candidate=candidate)


def drive_spare(b,end):
    from .twin import project
    if end<=b.sequence:
        return
    profile = b.runtime.config.twin_attitude_profile
    if b.candidate:
        profile.tape = b.tape
        profile.limit = end
    try:
        batch = b.runtime.advance_to(end*.5)
        if not batch or batch[-1]["time_s"] != end*.5:
            raise ValueError("备用模型时钟不连续")
        b.origin = project(batch[-1])
        if b.sequence>=1:
            b.tape.resumes += 1
        b.chunks += 1
        b.sequence = end
    finally:
        profile.tape = None


@dataclass(frozen=True)
class RestoredEpoch:
    """Common causal state. Native integrators remain exclusively owned."""
    tape: WheelTape
    sequence: int
    candidate: bool
    values: tuple | None
    origin: tuple
    calibration: dict
    native: tuple | None = None

    @classmethod
    def restore(cls,tape,frame):
        seq=frame["sequence"]
        cal=frame["calibration"]
        candidate=cal["phase"]=="active"
        values=tape.values[seq] if candidate else None
        if candidate and (not values or any(values[i]!=cal["estimate"][k] for i,k in enumerate(KEYS))):
            raise ValueError("校准参数与原始帧不一致")
        return cls(tape,seq,candidate,values,tuple(frame["simulation"].items()),cal)


def fork_spare(b,frame,epoch=None):
    epoch=epoch or RestoredEpoch.restore(b.tape,frame)
    if epoch.tape is not b.tape or b.candidate!=epoch.candidate or b.sequence>epoch.sequence:
        raise ValueError("副本与恢复起点不一致")
    if epoch.native:
        from . import twin_native
        profile = b.runtime.config.twin_attitude_profile
        profile.native_hook = twin_native.checkpoint
        profile.restore_native = epoch.native
    while b.sequence<epoch.sequence:
        drive_spare(b,min(epoch.sequence,b.sequence+60))
    if epoch.native:
        if not getattr(profile,"restored",False):
            raise ValueError("未完成动力学状态恢复")
        profile.native_hook = None
    for k,v in epoch.origin:
        if k not in b.origin or not math.isclose(b.origin[k],v,abs_tol=1e-8,rel_tol=1e-10):
            raise ValueError("备用模型与原始帧不一致 · "+k)
    b.calibration = epoch.calibration
    if b.candidate:
        b.runtime.config.twin_attitude_profile.values = epoch.values
    return b.runtime


class BranchResults:
    """Bounded, process-local memo of exact completed branches, never a native hit."""
    budget=8*1024*1024

    def __init__(self):
        self.items=OrderedDict()
        self.size=0

    def save(self,identity,result,pk):
        if identity in self.items or any(r.get("rejection") for r in result["receipts"]):
            return
        data=zlib.compress(json.dumps(result,allow_nan=False,separators=(",",":")).encode(),1)
        if len(data)>self.budget:
            return
        while self.size+len(data)>self.budget:
            _,(_,old)=self.items.popitem(last=False)
            self.size-=len(old)
        self.items[identity]=(pk,data)
        self.size+=len(data)

    def lookup(self,identity):
        started=time.perf_counter()
        if identity not in self.items:
            return None
        self.items.move_to_end(identity)
        pk,data=self.items[identity]
        result=json.loads(zlib.decompress(data))
        timing=result["timing"]
        result["timing"]=dict(hit=False,rolling=False,reused_from=pk,
                              from_s=timing["from_s"],replayed_s=0,
                              startup_s=time.perf_counter()-started,compute_s=0.)
        return result


class HotSnapshots:
    # No copying SWIG pointers. A command consumes one independent worker.
    def __init__(self):
        self.entries = []
        self.results = BranchResults()
        self.lock = threading.Lock()
        self.closed = False
        self.roller = None
        self.target = None
        self.changed = threading.Event()
        self.ready = threading.Event()
        self.handoff = threading.Condition(self.lock)
        self.inflight = None
        self.priority = False
        self.failed_key = None
        self.tape = None

    def publish(self,store,key,cfg,seq,online=None):
        """Coalesce committed epochs, never enqueue frame copies on the live thread."""
        with self.lock:
            if self.closed or key==self.failed_key:
                return
            if online is not None and cfg.wheel_tracking=="continuous":
                if not self.tape or self.tape.key!=key:
                    self.tape = WheelTape(key)
                try:
                    self.tape.append(seq,online)
                except Exception:
                    logging.exception("Cannot record wheel decisions for %s",key)
                    self.failed_key = key
                    self.target = None
                    return
            else:
                self.tape = None
            self.ready.clear()
            self.target = (key,cfg,seq)
            self.changed.set()
            if self.roller is None:
                self.roller = threading.Thread(target=self._roll,args=(store,),daemon=True)
                self.roller.start()

    def _roll(self,store):
        try:
            self._work(store)
        finally:
            # Release the extra native threads after sealing. Archive browsing
            # only needs the ordinary four most recent barriers and the tape.
            with self.lock:
                spares = sorted((b for b in self.entries if b.tape and b.key!=store.active),
                                key=lambda b:b.sequence,reverse=True)
                for b in spares[WAVE:]:
                    self.entries.remove(b)
            for b in spares[WAVE:]:
                b.close()

    def _work(self,store):
        while True:
            with self.lock:
                self.changed.clear()
                if self.closed or not self.target or store.active != self.target[0]:
                    self.roller = None
                    return
                key,cfg,end = self.target
                tape = self.tape
                if tape:
                    # A partial refill can be handed off after this bounded chunk.
                    job = None if self.priority else self._reserve(tape,end)
                    if job:
                        self.inflight = (tape,job[1])
                    if job is None or (job[1]!=tape.active and tape.active and tape.weak_ticks<3):
                        self.ready.set()
                ready = [b for b in self.entries if b.key==key and b.rolling and b.tape is None]
                # Rotate one worker at a time. Leave the others available to readers.
                # Keep two at the latest epoch and two one frame behind the
                # browser. Catch up a nearby spare before rebuilding a lost one.
                ready.sort(key=lambda item:item.sequence,reverse=True)
                if sum(item.sequence>=end for item in ready)>=2:
                    end=max(1,end-1)
                stale = [item for item in ready if item.sequence<end]
                b = stale[0] if stale and len(ready)>=2 else None
                wait = (len(ready)>=4 and not stale) or (
                    store.forecast_thread is not None and store.forecast_thread.is_alive())
                if not tape and b is not None and not wait:
                    self.entries.remove(b)
            if tape:
                if job is None:
                    self.changed.wait(.08)
                    continue
                b,candidate,stop = job
            elif wait:
                self.changed.wait(.08 if stale or len(ready)<4 else .5)
                continue
            try:
                if tape:
                    if b is None:
                        b = wheel_spare(cfg,tape,candidate)
                    drive_spare(b,min(stop,max(1,b.sequence+12)))
                    if store.active==key and tape is self.tape:
                        self.keep(b)
                    else:
                        b.close()
                    continue
                if b is None:
                    b = model_barrier(cfg,key,"rolling-"+uuid4().hex)
                    b.rolling = True
                # Return verified partial refills to the pool after each chunk.
                # This bounds contention and lets the foreground take priority.
                if not self.closed and store.active==key:
                    stop=min(end,b.sequence+3)
                    with closing(store.db()) as db:
                        frames=[json.loads(r[0]) for r in db.execute(
                            "SELECT pair FROM frames WHERE task=? AND seq>? AND seq<=? ORDER BY seq",
                            (key,b.sequence,stop))]
                    if not frames or frames[-1]["sequence"]!=stop:
                        raise ValueError("后台预热缺少归档帧")
                    advance_observer(b,cfg,frames[-1],iter(frames))
                if b.sequence>=1 and store.active==key:
                    self.keep(b)
                else:
                    b.close()
            except Exception:
                logging.exception("Rolling observer failed for %s",key)
                with self.lock:
                    self.failed_key = key
                    if self.target and self.target[0]==key:
                        self.target = None
                if b is not None:
                    b.close()

            finally:
                if tape:
                    with self.handoff:
                        self.inflight = None
                        self.handoff.notify_all()

    def _reserve(self,tape,end):
        # Pre-position candidates during validation but never serve them
        # until the selected frame actually selected the candidate.
        pool = [b for b in self.entries if b.tape is tape]
        # Fill the usable waves before servicing standby rollback workers.
        # Keep partial builds in the pool, rotating in bounded chunks.
        targets = [(tape.active,WAVE if tape.active or not tape.values[end] else 1,0)]
        if tape.active or (tape.first is not None and not tape.values[end]):
            targets.append((tape.active,BURST,2))
        if tape.active:
            targets.append((False,BURST if tape.weak_ticks>=3 else WAVE,2 if tape.weak_ticks>=3 else 12))
        elif tape.values[end]:
            targets.append((True,WAVE,0))
        for candidate,count,lag in targets:
            ready = [b for b in pool if b.candidate==candidate]
            target = max(1,end-lag)
            if sum(b.sequence>=target for b in ready)>=count:
                continue
            stale = [b for b in ready if b.sequence<target]
            if stale:
                b=max(stale,key=lambda x:x.sequence)
                self.entries.remove(b)
                return b,candidate,target
            return None,candidate,target
        return None

    def pacing(self,key):
        """Yield only accelerated virtual time, never block a pause or stop."""
        with self.lock:
            tape=self.tape
            if not tape or tape.key!=key or tape.first is None or self.failed_key==key:
                return .005
            end=len(tape.values)-1
            # Bound the refill budget even after a whole batch was consumed.
            if not tape.active and tape.values[end]:
                return .005  # still validating
            recent=sum(b.tape is tape and b.candidate==tape.active and b.sequence>=end-2
                       for b in self.entries)
            recovering=not tape.active or tape.weak_ticks>=3
            if recent>=BURST and (not tape.active or not recovering or
                    sum(b.tape is tape and not b.candidate and b.sequence>=end-2
                        for b in self.entries)>=BURST):
                return .005
        self.ready.wait(.28 if recovering else .16)
        return .005

    def status(self,key):
        with self.lock:
            return dict(times=sorted(b.runtime.current_time_s for b in self.entries if b.key==key
                                     and (not b.tape or b.candidate==b.tape.active)),
                        rolling=bool(self.roller and self.target and self.target[0]==key),
                        failed=key==self.failed_key)

    def claim(self,key,frame,count):
        """Atomically reserve siblings before the roller can take another."""
        with self.lock:
            tape=self.tape
            if (not tape or key!=tape.key or key==self.failed_key or
                    not 0<frame["sequence"]<len(tape.values)):
                return None,[]
            restored=RestoredEpoch.restore(tape,frame)
            def eligible():
                return sorted((b for b in self.entries if b.tape is tape
                               and b.candidate==restored.candidate and b.sequence<=restored.sequence),
                              key=lambda b:b.sequence,reverse=True)[:count]
            siblings=eligible()
            if len(siblings)<count or siblings[-1].sequence<restored.sequence-2:
                # One forecast at a time per store. Avoid racing two rebuilds
                # from zero. Release the pool lock while the roller finishes.
                self.priority=True
                if self.inflight==(tape,restored.candidate):
                    self.handoff.wait_for(lambda:self.inflight is None,timeout=2)
                    siblings=eligible()
            for b in siblings:
                self.entries.remove(b)
            self.changed.set()
            return restored,siblings

    def release_wave(self):
        with self.lock:
            self.priority=False
            self.changed.set()

    def take(self,key,stamp,candidate=False):
        with self.lock:
            hit = max((b for b in self.entries if b.key==key and (not b.tape or b.candidate==candidate) and b.runtime.current_time_s<=stamp),
                      key=lambda b:b.runtime.current_time_s,default=None)
            if hit is not None:
                self.entries.remove(hit)
                self.changed.set()
            return hit

    def keep(self,b):
        with self.lock:
            if self.closed:
                old=b
            else:
                self.entries.append(b)
                group = [item for item in self.entries if bool(item.tape)==bool(b.tape)]
                old=None
                if len(group)>(SPARES if b.tape else 4):
                    old=next((x for x in group if x.tape is not self.tape),None)
                    if not old:
                        old=next((x for x in group if x.candidate!=b.candidate),group[0])
                    self.entries.remove(old)
        if old:
            old.close()

    def times(self,key):
        with self.lock:
            return sorted(b.runtime.current_time_s for b in self.entries if b.key==key)

    def close(self):
        with self.lock:
            self.closed=True
            self.changed.set()
            roller=self.roller
            entries,self.entries=self.entries,[]
        if roller:
            roller.join(10)
        for b in entries:
            b.close()


def fixed_model(cfg):
    return not (cfg.fit_group or cfg.calibrate_heater or cfg.wheel_tracking or
                cfg.power_tracking or cfg.attitude_tracking or cfg.thermal_tracking)


def advance_barrier(b,frame):
    """Batched history and hot starts use identical integration and observation cadence."""
    from .twin import project
    end=frame["t"]
    while b.runtime.current_time_s < end:
        stop=min(end,b.runtime.current_time_s+30.)
        batch=b.runtime.advance_to(stop)
        if not batch or not math.isclose(batch[-1]["time_s"],stop,abs_tol=1e-8):
            raise ValueError("历史重放缺少终点帧")
        b.origin=project(batch[-1])
    if end and (b.runtime.current_time_s!=end or not b.origin):
        raise ValueError("增量时钟与归档不一致")
    if end:
        for k,v in frame["simulation"].items():
            if k not in b.origin or not math.isclose(b.origin[k],v,abs_tol=1e-8,rel_tol=1e-10):
                raise ValueError("快照与仿真域不一致，请复核模型版本 · "+k)


def project_case(cfg,frame,case,horizon,prefix=None,*,store=None,key=None,request=None,shared=None,siblings=None,draw=None,snapshot=None):
    started=time.perf_counter()
    session="forecast-"+uuid4().hex
    rows=[]
    receipts=[]
    direct=request is not None and request.startup!="cold"
    epoch=frame["t"] if prefix or direct else 0.
    hot=direct and request.startup=="incremental"
    source=0.
    hit=False
    with ExitStack() as stack:
        fast = direct and request.startup in ("loop","energy")
        energy=fast and request.startup=="energy"
        if fast:
            from . import twin_native
            from .twin import engine
            data = snapshot
            if data is None:
                with closing(store.db()) as db:
                    _,data=twin_native.load(db,key,request.sequence)
            profile=DrivenWheelProfile(cfg.simulation)
            profile.restore_energy=energy
            profile.jump_hook=twin_native.jump
            profile.jump_data=data
            profile.jitter=bool(cfg.measurement and cfg.measurement.jitter_s)
            cal=frame["calibration"]
            if cal["phase"]=="active":
                profile.values=tuple(cal["estimate"][k] for k in KEYS)
            runtime=engine(session,cfg.simulation,cfg.duration+3600,profile)
            stack.callback(runtime.abort)
            runtime.advance_to(epoch)
            if not profile.jumped:
                raise ValueError("未执行姿控直接恢复")
            origin=frame["simulation"]
            source=epoch
            b=Barrier(key,session,runtime,origin,calibration=cal)
        elif direct:
            fixed=fixed_model(cfg)
            candidate=frame.get("calibration",{}).get("phase")=="active"
            if shared:
                b=siblings.pop(0) if siblings else None
                tape=shared.tape
            else:
                b=store.snapshots.take(key,epoch,candidate) if hot else None
                tape=store.snapshots.tape if hot else None
            if b:
                hit=True
                session=b.session
                source=b.runtime.current_time_s
            elif (tape and tape.key==key and 0<frame["sequence"]<len(tape.values)
                  and store.snapshots.failed_key!=key):
                b=wheel_spare(cfg,tape,candidate)
                session=b.session
            else:
                b=model_barrier(cfg,key,session)
            stack.callback(b.close)
            if b.tape:
                runtime=fork_spare(b,frame,shared)
            elif fixed:
                runtime=b.runtime
                advance_barrier(b,frame)
            else:
                records = history_frames(store, key, b.sequence, frame["sequence"])
                runtime = advance_observer(b, cfg, frame, records)
            origin=b.origin
        elif prefix:
            b=model_barrier(cfg,key,session)
            stack.callback(b.close)
            runtime=advance_observer(b,cfg,frame,iter(prefix))
            origin=b.origin
        else:
            runtime=cold_runtime(cfg,frame,session,horizon)
            stack.callback(runtime.abort)
            runtime.prepare()
            origin=None
        ready=time.perf_counter()
        timing=dict(startup_s=ready-started,hit=hit,from_s=source,replayed_s=epoch-source)
        timing["rolling"] = bool(hit and b.rolling)
        if fast:
            timing["loop_restored"]=True
            timing["energy_restored"]=energy
            timing["events_restored"]=energy and (hasattr(profile,"injection") or hasattr(profile,"payload_events") or hasattr(profile,"prop_events") or hasattr(profile,"comm_events") or hasattr(profile,"thermal_events") or hasattr(profile,"eps_events"))
            timing["mission_restored"]=energy and hasattr(profile,"mission")
            timing["transfer_restored"]=energy and cfg.simulation.short_transfer
            timing["radio_restored"]=energy and cfg.simulation.radio_pass
            timing["queues_restored"]=energy and cfg.simulation.dual_queue
        if direct and b.tape:
            timing["schedule_verified"] = getattr(runtime.config.twin_attitude_profile,"schedule_verified",False)
            timing.update(native_restored=bool(shared and shared.native),parameter_rebuild=not hit,native_chunks=b.chunks,native_starts=b.tape.starts,
                          native_resumes=b.tape.resumes,observer_replay_frames=0)
        state = dict(calibration=b.calibration) if direct and b.calibration else {}
        if request and request.prepare_only:
            store.snapshots.keep(b)
            stack.pop_all()
            return dict(timing=timing,**state)
        fields = OUTPUT
        if fast:
            fields = (ANGLE,*LOOP,*CHANNELS)
        if energy:
            fields = (*twin_energy.FIELDS, *MISSION_FIELDS, ANGLE, "thermal.heater.max_power_w")
            if cfg.simulation.payload_events or cfg.simulation.prop_events or cfg.simulation.comm_events or cfg.simulation.thermal_events or cfg.simulation.power_events or cfg.simulation.sensor_events or cfg.simulation.wheel_events or cfg.simulation.timeline or cfg.simulation.commands:
                fields = OUTPUT
            elif cfg.simulation.dual_queue or cfg.simulation.short_transfer:
                fields = (*fields, *HISTORY_FIELDS)
        def emit(r,stamp):
            rows.append(dict(time_s=stamp-epoch,native_time_s=stamp,
                             **{k:r[k] for k in fields if r.get(k) is not None}))
        if origin is not None:
            emit(origin,epoch)
        def advance(t):
            batch=runtime.advance_to(epoch+t)
            for r in batch:
                emit(r,r["time_s"])
            if hot and fixed and batch:
                from .twin import project
                b.origin=project(batch[-1])
        mission = getattr(getattr(runtime.config, "twin_attitude_profile", None), "mission", None)
        if mission:
            state["mission_at_origin"] = mission.snapshot()
        if case.recovery:
            runtime.config.twin_attitude_profile.policy = case.recovery
        if draw is not None:
            perturb(runtime.config.twin_attitude_profile, epoch, draw)
        advance(case.at_s)
        def issue(op,params):
            cmd=Telecommand(command_id=uuid4().hex,session_id=session,session_revision=0,operation=op,
                            target="whole_spacecraft",actor_id="twin",actor_role="operator",
                            execute_at_sim_time_s=epoch+case.at_s,parameters=params)
            runtime.apply_command(cmd)
            receipts.append(dict(operation=op,id=cmd.command_id,at_s=case.at_s,native_time_s=epoch+case.at_s))
        if case.timeline:
            issue("mission.timeline.control.set",dict(action=case.timeline))
        if case.mode:
            issue("session.mode.set",dict(mode=case.mode))
        if case.attitude:
            issue("adcs.target.set",dict(sigma_rn=target(case.attitude)))
        if case.heater_w is not None:
            issue("thermal.heater.parameters.set",dict(circuit="battery",power_w=case.heater_w,
                  setpoint_k=frame["simulation"]["thermal.heater.setpoint_k"],
                  hysteresis_k=frame["simulation"]["thermal.heater.hysteresis_k"]))
        t=case.at_s
        while t<horizon:
            t=min(horizon,t+60)
            advance(t)
        if mission:
            state["mission_at_end"] = mission.snapshot()
        rejected=runtime.take_command_rejections()
        for receipt in receipts:
            receipt["rejection"]=rejected.get(receipt["id"])
        if len(rows)!=2*horizon+1 or any(abs(r["time_s"]-i*.5)>1e-6 for i,r in enumerate(rows)):
            raise ValueError("预测帧不完整")
        timing["compute_s"]=time.perf_counter()-ready
        if hot and fixed and not receipts and runtime.current_time_s<=cfg.duration:
            store.snapshots.keep(b)
            stack.pop_all()
    if energy and not timing.get("mission_restored"):
        return dict(timing=timing,**state,receipts=receipts,rows=rows,summary=dict(
            min_soc=min(r[st.SOC] for r in rows),final_soc=rows[-1][st.SOC],
            min_temp=min(r[st.BATTERY] for r in rows),max_temp=max(r[st.BATTERY] for r in rows)))
    if fast and not energy:
        return dict(timing=timing,**state,receipts=receipts,rows=rows,summary=dict(final_error=rows[-1][ANGLE]))
    return dict(timing=timing,**state,receipts=receipts,rows=rows,summary=dict(
        min_soc=min(r[st.SOC] for r in rows),final_soc=rows[-1][st.SOC],
        min_temp=min(r[st.BATTERY] for r in rows),max_temp=max(r[st.BATTERY] for r in rows),
        final_error=rows[-1][ANGLE],final_storage=rows[-1][st.STORAGE],
        observed_s=sum(.5*r["payload.active"] for r in rows[1:]),
        generated=sum(.5*r["payload.generated_bps"] for r in rows[1:]),
        delivered=rows[-1]["comm.cumulative_delivered_bits"]-rows[0]["comm.cumulative_delivered_bits"],
        safe_s=sum(.5*r["label.power_safe_mode_engaged"] for r in rows[1:])))


def long_arc(state,count):
    import numpy as np
    from sat_sim.orbit.transfer import _propagate
    from sat_sim.orbit.medium import EARTH_MU_M3_S2, EARTH_RADIUS_M
    pos,vel=st.vector(state,st.POSITION),st.vector(state,st.VELOCITY)
    inverse=2/math.hypot(*pos)-math.hypot(*vel)**2/EARTH_MU_M3_S2
    if inverse<1/1e8:
        raise ValueError("多圈预测需要半长轴不超过 10 万 km 的闭合轨道")
    period=math.tau/math.sqrt(EARTH_MU_M3_S2*inverse**3)
    times=np.linspace(0,count*period,180*count+1)
    states,minimum=_propagate(np.array(pos+vel),times)
    return dict(period=period,minimum=minimum,rows=[
        dict(time_s=float(t),altitude_m=math.hypot(*r[:3])-EARTH_RADIUS_M,
             position_m=r[:3].tolist(),velocity_m_s=r[3:].tolist()) for t,r in zip(times,states)])


def copy_quick_trials(store, source, target, original, request, limits, frame):
    from .twin_risk import judge

    advice = original["advice"]
    prefix = advice["risk"]["trials"]
    initial = original["cases"][0]["rows"][0]
    if (len(prefix) != 30 or original["limits"] != limits.model_dump()
            or initial["native_time_s"] != frame["t"]
            or any(frame["simulation"].get(k) != v for k,v in initial.items()
                   if k not in ("time_s","native_time_s"))):
        raise ValueError("快速试算起点或约束与当前归档不一致")
    with closing(store.db()) as db:
        for number, trial in enumerate(prefix, 1):
            branches = []
            for strategy, payload in db.execute(
                    "SELECT strategy,payload FROM forecast_samples WHERE forecast=? AND trial=? ORDER BY strategy",
                    (source, number)):
                sample = json.loads(zlib.decompress(payload))
                rows = sample["rows"]
                if (strategy != len(branches) or sample["strategy"] != strategy or sample["trial"] != number
                        or sample["draw"] != trial["draw"] or rows[0] != initial
                        or len(rows) != 2*math.ceil(60-frame["t"])+1
                        or any(r["native_time_s"] != frame["t"]+i*.5 or r["time_s"] != i*.5
                               for i,r in enumerate(rows))):
                    raise ValueError(f"第 {number} 轮归档不完整或扰动不一致")
                branches.append(dict(rows=rows,receipts=[]))
            if len(branches)!=3 or judge(request.risk,advice,limits,branches,trial["draw"]) != trial["plans"]:
                raise ValueError(f"第 {number} 轮原始帧与判定不一致，无法追加")
        with db:
            db.execute("BEGIN")
            copied = db.execute("""INSERT INTO forecast_samples(forecast,trial,strategy,payload)
                SELECT ?,trial,strategy,payload FROM forecast_samples WHERE forecast=?""", (target,source))
            if copied.rowcount != 90:
                raise ValueError("快速试算分支数量异常")
    return prefix


def _risk_trial(cfg, frame, plans, key, request, snapshot, draw):
    # A worker never receives a live engine or DB. One draw at a time per process.
    return [project_case(cfg, frame, plan, math.ceil(60-frame["t"]), key=key,
                         request=request, draw=draw, snapshot=snapshot) for plan in plans]


def _compute_plan(mode, available, cpus):
    # Keep room for the host and the main simulation. Each spawned engine
    # previously peaked near 2 GiB of private commit on Windows.
    capacity = min(cpus or 1, 3 if available >= 6*2**30 else 2 if available >= 4*2**30 else 1)
    requested = {"auto": 3, "high": 3, "balanced": 2, "low": 1}[mode]
    return dict(requested=mode, available_mib=available//2**20, parallelism=min(capacity, requested))


def _risk_pool(stack, workers=1):
    import multiprocessing
    import os
    import sys
    from concurrent.futures import ProcessPoolExecutor

    if (os.cpu_count() or 1) < 2 or not sys.executable or multiprocessing.current_process().daemon:
        return None
    try:
        return stack.enter_context(ProcessPoolExecutor(
            max_workers=workers, mp_context=multiprocessing.get_context("spawn")))
    except OSError:
        logging.warning("Cannot create V3 risk worker, running serially", exc_info=True)
        return None


class _TrialPair:
    """Overlap the next draw with the current draw, committing both in RNG order."""

    def __init__(self, pool, *args):
        self.pool, self.args = pool, args
        self.pending = {}
        self.completed = 0
        self.fallback = False

    def disable(self):
        logging.warning("V3 worker unavailable, continuing serially", exc_info=True)
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.pending.clear()
        self.pool = None
        self.fallback = True

    def prefetch(self, draw):
        if self.pool:
            try:
                self.pending[id(draw)] = self.pool.submit(_risk_trial, *self.args, draw)
            except (BrokenProcessPool, OSError):
                self.disable()

    def simulate(self, draw):
        if id(draw) in self.pending:
            future = self.pending.pop(id(draw))
            try:
                result = future.result()
                self.completed += 1
                return result
            except (BrokenProcessPool, OSError):
                self.disable()
        return _risk_trial(*self.args, draw)


def run(store,pk,key,cfg,frame,request,source=None,original=None):
    try:
        started=time.perf_counter()
        cases=[]
        shared,siblings=None,[]
        plans=[Scenario(),*request.scenarios]
        wave=request.startup=="incremental" and not request.prepare_only and cfg.wheel_tracking=="continuous"
        memo=store.snapshots.results
        identities=[(key,request.sequence,request.horizon,case.model_dump_json()) for case in plans]
        cacheable=wave and request.horizon<=60
        cached=[memo.lookup(k) if cacheable else None for k in identities]
        prefix = ()
        if source:
            prefix = copy_quick_trials(store,source,pk,original,request,cfg.limits,frame)
            cached = original["cases"]
            for case in cached:
                case["timing"].update(reused_from=source,startup_s=0.,compute_s=0.)
        missing=cached.count(None)
        try:
            if wave and missing:
                if not cfg.on_demand:
                    shared,siblings=store.snapshots.claim(key,frame,missing)
                if not shared and request.sequence and not cfg.study_id:
                    with closing(store.db()) as db:
                        tape=read_tape(db,key,request.sequence)
                    if tape:
                        shared=RestoredEpoch.restore(tape,frame)
                        if cfg.on_demand:
                            from dataclasses import replace
                            from . import twin_native
                            with closing(store.db()) as db:
                                shared=replace(shared,native=twin_native.load(db,key,request.sequence))
                    elif cfg.on_demand:
                        raise ValueError("缺少按需重建的校准记录")
            shared_s=time.perf_counter()-started if shared else 0.
            for case,result in zip(plans,cached,strict=True):
                if result is None:
                    result=project_case(cfg,frame,case,request.horizon,store=store,key=key,request=request,
                                        shared=shared,siblings=siblings)
                    if shared:
                        result["timing"]["startup_s"]+=shared_s
                cases.append(result)
        finally:
            if wave and missing:
                store.snapshots.release_wave()
            for b in siblings:
                store.snapshots.keep(b)
        arc=None
        if request.orbits and not request.prepare_only:
            try:
                arc=long_arc(cases[0]["rows"][0],request.orbits)
            except ValueError as exc:
                arc={"error":str(exc)}
        advice = None
        compute = None
        if any(c.recovery for c in request.scenarios):
            from .twin_advice import assess
            advice = assess(cases, cfg.limits, max(frame["t"], request.earliest_restart_s), request.finish_by_s)
            if request.risk:
                trial = len(prefix)

                with ExitStack() as stack:
                    pool = snapshot = None
                    import psutil
                    compute = _compute_plan(request.compute, psutil.virtual_memory().available,
                                            psutil.cpu_count())
                    if compute["parallelism"] > 1:
                        from . import twin_native
                        with closing(store.db()) as db:
                            _, snapshot = twin_native.load(db, key, request.sequence)
                        pool = _risk_pool(stack, compute["parallelism"]-1)
                        if not pool:
                            compute["parallelism"] = 1
                            compute["fallback"] = True

                    pair = _TrialPair(pool, cfg, frame, plans, key, request, snapshot) if pool else None

                    def simulate(draw):
                        nonlocal trial
                        trial += 1
                        if pair:
                            branches = pair.simulate(draw)
                        else:
                            branches = [project_case(cfg, frame, plan, math.ceil(60-frame["t"]), store=store,
                                                     key=key, request=request, draw=draw) for plan in plans]
                        save_samples(store, pk, trial, draw, branches)
                        return branches

                    evaluate(request.risk, advice, cfg.limits, simulate, prefix=prefix,
                             prefetch=pair.prefetch if pair else None, width=compute["parallelism"])
                    compute["worker_trials"] = pair.completed if pair else 0
                    if pair and pair.fallback:
                        compute["fallback"] = True
                if source:
                    advice["risk"]["extension"] = dict(source=source, reused=len(prefix),
                        simulated=trial-len(prefix), worker_trials=pair.completed if pair else 0,
                        worker_fallback=bool(pair and pair.fallback), quick_s=original["checkpoint"]["total_s"])
                advice["risk"]["telemetry"] = True
        result=json.dumps(dict(cases=cases,advice=advice,startup=request.startup,
                               checkpoint=dict(compute=compute,shared_restore_s=shared_s,sequence=request.sequence,epoch_s=frame["t"],
                                               replayed_frames=round(cases[0]["timing"]["replayed_s"]*2),
                                               total_s=time.perf_counter()-started,
                                               initial=None if request.prepare_only else cases[0]["rows"][0]),analysis=frame["analysis"],arc=arc,limits=cfg.limits.model_dump()),allow_nan=False)
        if cacheable:
            for identity,case in zip(identities,cases,strict=True):
                memo.save(identity,case,pk)
        status="done"
    except Exception as exc:
        logging.exception("Forecast failed")
        status,result="failed",json.dumps({"error":str(exc)[:200]})
    with closing(store.db()) as db:
        if status == "failed":
            db.execute("DELETE FROM forecast_samples WHERE forecast=?", (pk,))
        db.execute("UPDATE forecasts SET state=?,result=? WHERE id=?",(status,result,pk))


def save_samples(store, ident, trial, draw, branches):
    # Compress outside the write transaction. Only one paired draw is held at a time.
    records = []
    for i, branch in enumerate(branches):
        raw = json.dumps(dict(trial=trial, strategy=i, draw=draw, rows=branch["rows"]),
                         allow_nan=False, separators=(",", ":")).encode()
        records.append((ident, trial, i, zlib.compress(raw, 3)))
    with closing(store.db()) as db, db:
        db.execute("BEGIN")
        db.executemany("INSERT INTO forecast_samples VALUES(?,?,?,?)", records)


def load_sample(store, key, ident, trial, strategy):
    with closing(store.db()) as db:
        row = db.execute("""SELECT s.payload FROM forecast_samples s JOIN forecasts f ON f.id=s.forecast
                            WHERE f.task=? AND f.id=? AND f.state='done' AND s.trial=? AND s.strategy=?""",
                         (key, ident, trial, strategy)).fetchone()
    if not row:
        raise HTTPException(404, "未找到该样本的归档遥测")
    return json.loads(zlib.decompress(row[0]))


def replay_factors(store, design, key, ident, strategy, success, failure, joint=False, higher=False):
    from .twin_risk import substitutions
    ids = (ident, strategy, success, failure)
    with closing(store.db()) as db:
        run_row = db.execute("SELECT request,result FROM forecasts WHERE task=? AND id=? AND state='done'",
                             (key, ident)).fetchone()
        if not run_row:
            raise HTTPException(404, "未找到已完成的评估")
        request = Request.model_validate_json(run_row[0])
        advice = json.loads(run_row[1]).get("advice") or {}
        risk = advice.get("risk", {})
        trials = risk.get("trials", [])
        if (not risk.get("telemetry") or not request.risk or strategy not in (1, 2)
                or not 1 <= success <= len(trials) or not 1 <= failure <= len(trials)
                or not trials[success-1]["plans"][strategy]["passed"]
                or trials[failure-1]["plans"][strategy]["passed"]):
            raise HTTPException(422, "请在同一恢复策略下选择成功和失败样本")
        cached = db.execute("""SELECT payload FROM forecast_factors
            WHERE forecast=? AND strategy=? AND success=? AND failure=?""", ids).fetchone()
        existing = json.loads(zlib.decompress(cached[0])) if cached else []
        if len(existing) >= (15 if higher else 10 if joint else 4):
            return existing
        origin = db.execute("SELECT pair FROM frames WHERE task=? AND seq=?", (key,request.sequence)).fetchone()
        if not origin:
            raise HTTPException(409, "缺少复算起点帧")
        frame = json.loads(origin[0])
    cfg = design(**store.get(key)["config"])
    for number in (success, failure):
        original = load_sample(store, key, ident, number, strategy)
        trial = trials[number-1]
        if (original["draw"] != trial["draw"] or original["rows"][-1]["transfer.position_error_m"]
                != trial["plans"][strategy]["error_m"]):
            raise HTTPException(409, "样本摘要与原始帧不一致")

    def simulate(draw):
        return [project_case(cfg, frame, plan, math.ceil(60-frame["t"]), store=store,
                             key=key, request=request, draw=draw) for plan in [Scenario(), *request.scenarios]]

    args = (request.risk, advice, cfg.limits, strategy, trials[success-1], trials[failure-1], simulate)
    results = existing or substitutions(*args)
    for order in range(2, 5 if higher else 3 if joint else 2):
        if not any(len(item.get("factors", ())) == order for item in results):
            results.extend(substitutions(*args, singles=results, order=order))
    payload = zlib.compress(json.dumps(results, allow_nan=False, separators=(",", ":")).encode(), 3)
    with closing(store.db()) as db:
        db.execute("INSERT OR REPLACE INTO forecast_factors VALUES(?,?,?,?,?)", (*ids, payload))
    return results


def install(router,store,design):
    factors_lock = threading.Lock()

    @router.get("/{key}/forecasts/{ident}/sensitivity/{strategy}")
    def overall(key: str, ident: str, strategy: int):
        from .twin_risk import sensitivity_report
        with closing(store.db()) as db:
            record = db.execute("SELECT result FROM forecasts WHERE task=? AND id=? AND state='done'",
                                (key, ident)).fetchone()
            if not record or strategy not in (0,1,2):
                raise HTTPException(404, "未找到该策略的预测归档")
            risk = (json.loads(record[0]).get("advice") or {}).get("risk", {})
            if not risk.get("telemetry"):
                raise HTTPException(422, "归档缺少随机分支遥测")
            options = Risk.model_validate(risk["options"])
            observations = []
            for trial, payload in db.execute("""SELECT trial,payload FROM forecast_samples
                    WHERE forecast=? AND strategy=? ORDER BY trial""", (ident,strategy)):
                sample = json.loads(zlib.decompress(payload))
                if trial != len(observations)+1 or trial > len(risk["trials"]):
                    raise HTTPException(409, "样本序号不连续")
                source = risk["trials"][trial-1]
                last = sample["rows"][-1]
                if (sample["trial"] != trial or sample["strategy"] != strategy
                        or sample["draw"] != source["draw"] or last["native_time_s"] != 60
                        or last["transfer.position_error_m"] != source["plans"][strategy]["error_m"]):
                    raise HTTPException(409, "第 %d 轮扰动或到达帧与摘要不一致" % trial)
                observations.append(dict(trial=trial, draw=sample["draw"], error_m=last["transfer.position_error_m"]))
        if len(observations) != options.samples:
            raise HTTPException(409, "缺少样本原始帧，无法分析全部轮次")
        try:
            return dict(samples=options.samples, **sensitivity_report(options, observations))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/{key}/forecasts/{ident}/factors/{strategy}/{success}/{failure}")
    def factors(key: str, ident: str, strategy: int, success: int, failure: int, joint: bool = False, higher: bool = False):
        with factors_lock:
            with store.lock, closing(store.db()) as db:
                if db.execute("SELECT 1 FROM forecasts WHERE state='running'").fetchone():
                    raise HTTPException(409, "预测运行中，请稍后重试")
            results = replay_factors(store, design, key, ident, strategy, success, failure, joint, higher)
            orders = (3, 4) if higher else (2,) if joint else (1,)
            results = [item for item in results if len(item.get("factors", [item["factor"]])) in orders]
            results.sort(key=lambda item: -abs(item["improvement_m"]))
            return [{k:v for k,v in item.items() if k not in ("rows","stop_rows")} for item in results]

    @router.get("/{key}/forecasts/{ident}/factors/{strategy}/{success}/{failure}/{factor}")
    def factor_frames(key: str, ident: str, strategy: int, success: int, failure: int, factor: str):
        with closing(store.db()) as db:
            row = db.execute("""SELECT s.payload FROM forecast_factors s JOIN forecasts f ON f.id=s.forecast
                WHERE f.task=? AND f.id=? AND s.strategy=? AND s.success=? AND s.failure=?""",
                (key,ident,strategy,success,failure)).fetchone()
        if row:
            for item in json.loads(zlib.decompress(row[0])):
                if item["factor"] == factor:
                    return {k:v for k,v in item.items() if k != "stop_rows"}
        raise HTTPException(404, "未找到对应的复算记录")

    @router.get("/{key}/forecasts/{ident}/samples/{trial}/{strategy}")
    def sample(key: str, ident: str, trial: int, strategy: int):
        return load_sample(store, key, ident, trial, strategy)


    @router.post("/{key}/forecasts")
    def submit(key:str,request:Request):
        return enqueue(key,request)

    @router.post("/{key}/forecasts/{ident}/extend")
    def extend(key:str,ident:str, options: ComputeOptions | None = None):
        with closing(store.db()) as db:
            row=db.execute("SELECT request,result FROM forecasts WHERE task=? AND id=? AND state='done'",
                           (key,ident)).fetchone()
        if not row:
            raise HTTPException(404,"找不到已完成的快速试算")
        request=Request.model_validate_json(row[0])
        original=json.loads(row[1])
        risk=(original.get("advice") or {}).get("risk",{})
        if (not request.risk or request.risk.samples!=30 or not risk.get("telemetry")
                or request.risk.model_dump()!=risk.get("options") or request.startup!="energy"):
            raise HTTPException(422,"仅完整归档的 30 轮快速试算可追加")
        request.compute = options.compute if options else "auto"
        request.risk=request.risk.model_copy(update={"samples":120})
        return enqueue(key,request,ident,original)

    def enqueue(key,request,source=None,original=None):
        for case in request.scenarios:
            if case.at_s>=request.horizon or case.attitude and any(abs(a)>180 for a in case.attitude):
                raise HTTPException(422,"执行时间须早于预测终点，姿态角范围为 ±180°")
        task=store.get(key)
        cfg=design(**task["config"])
        if (cfg.simulation.payload_events or cfg.simulation.prop_events or cfg.simulation.comm_events or cfg.simulation.thermal_events or cfg.simulation.power_events or cfg.simulation.sensor_events or cfg.simulation.wheel_events or cfg.simulation.timeline or cfg.simulation.commands) and request.startup in ("cold","loop"):
            raise HTTPException(422,"此方式无法保留故障、退化或任务计划，请使用直接恢复或全历史重放")
        if any(c.timeline for c in request.scenarios) and not cfg.simulation.timeline:
            raise HTTPException(422,"当前任务未编排时间线")
        if any(c.recovery for c in request.scenarios):
            if (not cfg.simulation.short_transfer or cfg.simulation.recovery_policy != "stop"
                    or request.startup not in ("energy", "history")
                    or any(not c.recovery or c.timeline or c.mode or c.attitude or c.heater_w is not None for c in request.scenarios)):
                raise HTTPException(422,"请在默认中止的变轨任务中单独比较恢复策略")
        if cfg.simulation.short_transfer and request.startup=="cold":
            raise HTTPException(422,"冷启动无法延续双脉冲计划，请选择直接恢复或全历史重放")
        if request.startup=="loop" and not task.get("loop_snapshot"):
            raise HTTPException(422,"此归档没有姿控闭环快照，请新建按需重建任务")
        if request.startup=="energy" and not task.get("energy_snapshot"):
            raise HTTPException(422,"需要新版按需重建任务的电源热控快照")
        if request.startup in ("loop","energy") and (
                not cfg.on_demand or cfg.simulation.multi_pass or (cfg.simulation.propellant_kg and not (cfg.simulation.short_transfer and request.startup=="energy"))
                or not request.sequence or request.orbits or (request.startup=="loop" and request.scenarios) or request.horizon>60):
            raise HTTPException(422,"直接恢复需要标准同步按需任务的非零帧，最长 60 秒。姿控单独恢复仅支持无指令基准")
        if cfg.on_demand and request.prepare_only:
            raise HTTPException(422,"按需重建无需预热")
        if request.prepare_only and (request.startup!="incremental" or request.scenarios or
                                     (not request.sequence and not fixed_model(cfg))):
            raise HTTPException(422,"请在第 1 帧及以后预热单个增量快照")
        with store.lock,closing(store.db()) as db:
            if factors_lock.locked() or db.execute("SELECT 1 FROM forecasts WHERE state='running'").fetchone():
                raise HTTPException(409,"已有预测或复算正在运行")
            r=db.execute("SELECT pair FROM frames WHERE task=? AND seq=?",(key,request.sequence)).fetchone()
            if not r:
                raise HTTPException(422,"请选择已有的同步帧")
            if request.startup not in ("cold","loop","energy"):
                count=db.execute("SELECT count(*) FROM frames WHERE task=? AND seq BETWEEN 0 AND ?",
                                 (key,request.sequence)).fetchone()[0]
                if count!=request.sequence+1:
                    raise HTTPException(422,"历史帧不连续，无法恢复")
            frame=json.loads(r[0])
            if request.risk and (request.startup != "energy" or request.prepare_only
                    or not any(c.recovery for c in request.scenarios)
                    or not any(e.duration and e.start+e.duration > frame["t"] for e in cfg.simulation.prop_events)):
                raise HTTPException(422, "风险评估需直接恢复、比较中断方案，且有未结束的定时推进故障")
            if any(c.recovery for c in request.scenarios) and (
                    request.finish_by_s <= max(frame["t"], request.earliest_restart_s)
                    or frame["t"]+request.horizon < 60):
                raise HTTPException(422, "完成时限须晚于起点和允许点火时刻，预测须覆盖 60 秒")
            if any(c.recovery for c in request.scenarios) and (
                [c.recovery for c in request.scenarios] != ["continue","delay"]
                or frame["simulation"].get("transfer.phase") not in (6,10)):
                raise HTTPException(422, "请从变轨中断帧比较继续、延迟和终止策略")
            if frame.get("sequence")!=request.sequence or frame.get("t")!=request.sequence*.5:
                raise HTTPException(422,"快照时刻与归档不一致")
            if not all(k in frame["simulation"] for k in (*st.VELOCITY,*st.OMEGA,st.STORAGE)):
                raise HTTPException(422,"该历史帧缺少速度、角速率或存储初态，请用新版重新运行")
            if not frame.get("analysis"):
                frame["analysis"]=st.analyze(frame,None,cfg.state_gain)
            ident=uuid4().hex
            db.execute("INSERT INTO forecasts VALUES(?,?,?,?,?,NULL)",
                       (ident,key,time.time(),request.model_dump_json(),"running"))
            store.forecast_thread=threading.Thread(target=run,args=(store,ident,key,cfg,frame,request,source,original),daemon=True)
            store.forecast_thread.start()
            return {"id":ident}

    @router.get("/{key}/snapshots")
    def snapshots(key:str):
        return store.snapshots.status(key)

    @router.get("/{key}/forecasts")
    def history(key:str):
        with closing(store.db()) as db:
            entries = [dict(id=r[0],state=r[1],request=json.loads(r[2])) for r in db.execute(
                "SELECT id,state,request FROM forecasts WHERE task=? ORDER BY created DESC",(key,))]
            for entry in entries:
                if entry["state"] == "running" and entry["request"].get("risk"):
                    # A trial is committed atomically with its three branches.
                    entry["completed_trials"] = db.execute(
                        "SELECT COALESCE(MAX(trial),0) FROM forecast_samples WHERE forecast=?",
                        (entry["id"],)).fetchone()[0]
            return entries

    @router.get("/{key}/forecasts/{ident}")
    def detail(key:str,ident:str):
        with closing(store.db()) as db:
            row=db.execute("SELECT * FROM forecasts WHERE task=? AND id=?",(key,ident)).fetchone()
            if not row:
                raise HTTPException(404,"未找到预测记录")
            return dict(id=ident,state=row["state"],request=json.loads(row["request"]),
                        result=json.loads(row["result"]) if row["result"] else None)
