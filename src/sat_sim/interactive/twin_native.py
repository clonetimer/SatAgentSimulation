"""V3 native dynamics checkpoint. Hidden state still requires causal replay."""

from hashlib import sha256
from struct import Struct
import math
import json

# Sim clock, integration epoch, six 3-vectors and three wheel speeds.
_LAYOUT = Struct("<QQ21d")


def checkpoint(profile, sim, sc, rw, *loop, energy=None, propulsion=None):
    clock = int(sim.TotalSim.CurrentNanos)
    if clock % 500_000_000:
        return
    states = dynamics_states(sc, rw)

    def encode():
        values = [float(v) for state in states for row in state.getState() for v in row]
        if not all(map(math.isfinite, values)):
            raise ValueError("动力学状态非有限")
        return _LAYOUT.pack(clock, int(sc.timeBeforeNanos), *values)

    if getattr(profile, "save_native", False):
        data = encode()
        if getattr(profile, "save_schedule", False):
            schedule = schedule_state(sim)
            if energy and getattr(profile, "save_energy", False):
                from . import twin_energy

                schedule["energy"] = twin_energy.capture(*energy)
            if hasattr(profile,"payload_events"):
                schedule["payload_events"] = profile.payload_events.snapshot(clock)
            if hasattr(profile,"prop_events"):
                schedule["prop_events"] = profile.prop_events.snapshot(clock)
            if hasattr(profile,"comm_events"):
                schedule["comm_events"] = profile.comm_events.snapshot(clock)
            if hasattr(profile,"thermal_events"):
                schedule["thermal_events"] = profile.thermal_events.snapshot(clock)
            if hasattr(profile,"eps_events"):
                schedule["eps_events"] = profile.eps_events.snapshot(clock)
            if hasattr(profile, "injection"):
                schedule["injection"] = profile.injection.snapshot(clock)
            if hasattr(profile, "mission"):
                schedule["mission"] = profile.mission.snapshot()
                if energy and "queues" not in schedule.get("energy", {}):
                    schedule["delivered"] = energy[5].downlinkOutMsg.read().cumulativeDeliveredBits
            if propulsion:
                from . import twin_propulsion
                schedule["propulsion"] = twin_propulsion.capture(sc, propulsion)
            if loop:
                schedule["loop"] = capture_loop(profile, rw, *loop)
            data += json.dumps(
                schedule, separators=(",", ":"), allow_nan=False
            ).encode()
        profile.native = (clock // 500_000_000, data)
    restore = getattr(profile, "restore_native", None)
    if restore and clock == restore[0] * 500_000_000:
        data = restore[1][: _LAYOUT.size]
        if len(restore[1]) > _LAYOUT.size:
            saved = json.loads(restore[1][_LAYOUT.size :])
            if saved.pop("payload_events",None)!=(profile.payload_events.snapshot(clock) if hasattr(profile,"payload_events") else None):
                raise ValueError("载荷事件历史校验失败")
            if saved.pop("prop_events",None)!=(profile.prop_events.snapshot(clock) if hasattr(profile,"prop_events") else None):
                raise ValueError("推进事件历史校验失败")
            if saved.pop("comm_events",None)!=(profile.comm_events.snapshot(clock) if hasattr(profile,"comm_events") else None):
                raise ValueError("通信事件历史校验失败")
            if saved.pop("thermal_events",None)!=(profile.thermal_events.snapshot(clock) if hasattr(profile,"thermal_events") else None):
                raise ValueError("热控事件历史校验失败")
            if saved.pop("eps_events",None)!=(profile.eps_events.snapshot(clock) if hasattr(profile,"eps_events") else None):
                raise ValueError("电源事件历史校验失败")
            saved.pop("loop", None)
            saved.pop("energy", None)
            saved.pop("delivered", None)
            saved.pop("propulsion", None)
            if saved.pop("injection", None) != (profile.injection.snapshot(clock) if hasattr(profile, "injection") else None):
                raise ValueError("故障退化历史与快照不一致")
            saved.pop("mission", None)
            if schedule_state(sim) != saved:
                raise ValueError("调度状态与原生快照不一致")
            profile.schedule_verified = True
        if encode() != data:
            raise ValueError("重建时钟或动力学状态与原生快照不一致")
        values = _LAYOUT.unpack(data)[2:]
        for i, state in enumerate(states):
            state.setState([[v] for v in values[3 * i : 3 * i + 3]])
        if encode() != data:
            raise ValueError("原生状态回读失败")
        profile.restored = True


def digest(key, seq, data):
    return sha256(f"{key}/{seq}/native-v1".encode() + data).digest()


def load(db, key, seq):
    row = db.execute(
        "SELECT data,digest FROM twin_native_v1 WHERE task=? AND seq=?", (key, seq)
    ).fetchone()
    if not row or len(row[0]) < _LAYOUT.size or digest(key, seq, row[0]) != row[1]:
        raise ValueError("原生快照缺失或校验失败")
    return seq, row[0]


def dynamics_states(sc, rw):
    hub = sc.hub
    names = (
        hub.nameOfHubPosition,
        hub.nameOfHubVelocity,
        hub.nameOfHubSigma,
        hub.nameOfHubOmega,
        hub.nameOfHubGravVelocity,
        hub.nameOfBcGravVelocity,
        rw.nameOfReactionWheelOmegasState,
    )
    return [sc.dynManager.getStateObject(name) for name in names]


def scheduler(sim):
    """Versioned primitive fields only. Restrict to the single fixed-rate graph."""
    total = sim.TotalSim
    if len(total.processList) != 1 or len(total.processList[0].processTasks) != 1:
        raise ValueError("仅支持单进程单任务调度")
    proc = total.processList[0]
    entry = proc.processTasks[0]
    task = entry.TaskPtr
    if (
        not proc.processActive
        or not task.taskActive
        or task.TaskPeriod != entry.TaskUpdatePeriod
    ):
        raise ValueError("调度任务停用或周期不匹配")
    return total, proc, entry, task


_FIELDS = (
    ("CurrentNanos", "NextTaskTime", "nextProcPriority"),
    ("nextTaskTime", "prevRouteTime"),
    ("NextTaskStart",),
    ("NextStartTime", "NextPickupTime"),
)


def schedule_state(sim):
    owners = scheduler(sim)
    _, proc, entry, task = owners
    return dict(
        version=1,
        graph=[
            proc.processName,
            proc.processPriority,
            task.TaskName,
            entry.taskPriority,
            task.TaskPeriod,
            task.FirstTaskTime,
        ],
        ticks=[
            getattr(owner, k) for owner, fields in zip(owners, _FIELDS) for k in fields
        ],
    )


def restore_plant(sim, sc, rw, schedule, data):
    """Only for an isolated, initialized plant. Never a whole-spacecraft restore."""
    current = schedule_state(sim)
    if len(data) > _LAYOUT.size and json.loads(data[_LAYOUT.size :]) != schedule:
        raise ValueError("调度快照不匹配")
    clock, epoch, *values = _LAYOUT.unpack(data[: _LAYOUT.size])
    if (
        current["graph"] != schedule["graph"]
        or schedule["version"] != 1
        or current["ticks"][0] != 0
        or not clock
        or clock != epoch
        or not all(map(math.isfinite, values))
    ):
        raise ValueError("动力学起点或任务不匹配")
    ticks = schedule["ticks"]
    if (
        len(ticks) != 8
        or not all(type(v) is int for v in ticks)
        or ticks[0] != clock
        or any(ticks[i] != clock + current["graph"][4] for i in (1, 3, 5, 6))
        or ticks[2] != current["ticks"][2]
        or not 0 <= ticks[4] <= clock
        or ticks[7] < 0
    ):
        raise ValueError("调度时钟不一致")
    states = dynamics_states(sc, rw)
    if any(len(state.getState()) != 3 for state in states):
        raise ValueError("动力学状态维度不符")
    it = iter(ticks)
    for owner, fields in zip(scheduler(sim), _FIELDS):
        for k in fields:
            setattr(owner, k, next(it))
    sc.timeBeforeNanos = epoch
    sc.timeBefore = epoch * 1e-9
    for i, state in enumerate(states):
        state.setState([[v] for v in values[3 * i : 3 * i + 3]])
    if schedule_state(sim) != schedule:
        raise ValueError("调度回读不一致")


def capture_loop(profile, rw, control, fusion, speed, drive, ref, stages):
    def controller(c):
        return dict(
            priorTime=c.priorTime,
            int_sigma=list(c.int_sigma),
            z=list(c.z),
            K=c.K,
            P=c.P,
            torque=list(c.cmdTorqueOutMsg.read().torqueRequestBody),
        )

    return dict(
        version=1,
        sensors=[sensor_state(m) for m in stages if m],
        controller=controller(control),
        zero=controller(profile.reference),
        reference=list(ref.sigma_R0N),
        mode=fusion.combination,
        omega=fusion._last_valid_omega_body.tolist(),
        attitude=fusion.last_attitude,
        feedback=list(speed.speedOutMsg.read().wheelSpeeds)[:3],
        motor=list(drive.commandOutMsg.read().motorTorque)[:3],
        lag=drive._lagged_drive_torque_nm,
        last=drive._last_update_nanos,
        wheels=[
            [w.Omega, w.u_current, w.frictionTorque, w.cViscous, w.fCoulomb]
            for w in rw.ReactionWheelData
        ],
    )


def jump(
    profile, sim, sc, rw, control, fusion, speed, drive, ref, stages, *, energy=None, propulsion=None
):
    import numpy as np

    raw = profile.jump_data
    schedule = json.loads(raw[_LAYOUT.size :])
    payload_event_state = schedule.pop("payload_events",None)
    prop_event_state = schedule.pop("prop_events",None)
    comm_event_state = schedule.pop("comm_events",None)
    thermal_event_state = schedule.pop("thermal_events",None)
    eps = schedule.pop("eps_events",None)
    injection = schedule.pop("injection", None)
    mission_state = schedule.pop("mission", None)
    propulsion_state = schedule.pop("propulsion", None)
    delivered = schedule.pop("delivered", None)
    energy_state = schedule.pop("energy", None)
    state = schedule.pop("loop", None)
    if not state or state["version"] != 1 or state["mode"] != fusion.combination:
        raise ValueError("缺少兼容的姿控闭环快照，请重新运行按需重建任务")
    restore_plant(sim, sc, rw, schedule, raw[: _LAYOUT.size])
    clock = sim.TotalSim.CurrentNanos

    def message(out, key, values):
        payload = out.read()
        setattr(payload, key, values)
        out.write(payload, clock)

    for c, key in [(control, "controller"), (profile.reference, "zero")]:
        for field, value in state[key].items():
            if field != "torque":
                setattr(c, field, value)
        message(c.cmdTorqueOutMsg, "torqueRequestBody", state[key]["torque"])
    ref.sigma_R0N = state["reference"]
    fusion._last_valid_omega_body = np.array(state["omega"])
    fusion.last_attitude = state["attitude"]
    for m, saved in zip((m for m in stages if m), state["sensors"], strict=True):
        if (
            saved["pending"]
            or saved["delay"]
            or saved["period"] != m.schedule.period_ns
        ):
            raise ValueError("暂不支持带延迟队列的原生传感器")
        m.schedule.next_capture_ns = saved["next"]
        for k, v in saved["history"].items():
            setattr(m, k, v)
        payload = m.payload_factory()
        for name, v in saved["sample"].items():
            setattr(payload, name, v)
        m.output.write(payload, saved["stamp"], m.moduleID)
    drive._lagged_drive_torque_nm = state["lag"]
    drive._last_update_nanos = state["last"]
    for w, values in zip(rw.ReactionWheelData, state["wheels"], strict=True):
        w.Omega, w.u_current, w.frictionTorque, w.cViscous, w.fCoulomb = values
    message(speed.speedOutMsg, "wheelSpeeds", state["feedback"])
    message(rw.rwSpeedOutMsg, "wheelSpeeds", state["feedback"])
    message(drive.commandOutMsg, "motorTorque", state["motor"])
    if capture_loop(profile, rw, control, fusion, speed, drive, ref, stages) != state:
        raise ValueError("姿控闭环状态回读不一致")
    if hasattr(profile,"thermal_events"):
        profile.thermal_events.restore(clock,thermal_event_state)
    if hasattr(profile,"eps_events"):
        profile.eps_events.restore(clock,eps)
    elif eps:
        raise ValueError("缺少电源事件计划")
    if getattr(profile, "restore_energy", False):
        from . import twin_energy

        twin_energy.restore(clock, energy_state, *energy)
        if hasattr(profile,"payload_events"):
            profile.payload_events.restore(clock,payload_event_state)
        elif payload_event_state:
            raise ValueError("缺少载荷事件计划")
        if hasattr(profile,"comm_events"):
            profile.comm_events.restore(clock,comm_event_state)
        elif comm_event_state:
            raise ValueError("缺少通信事件计划")
    if propulsion:
        from . import twin_propulsion
        if hasattr(profile,"prop_events"):
            profile.prop_events.restore(clock,prop_event_state)
        elif prop_event_state:
            raise ValueError("缺少推进事件计划")
        twin_propulsion.restore(clock, propulsion_state, sc, propulsion)
    if hasattr(profile, "mission"):
        if not mission_state:
            raise ValueError("归档缺少时间线状态")
        profile.mission.restore(clock, mission_state)
        if delivered is not None and energy:
            # Native counter is read-only and includes the clock priming tick.
            profile.mission.delivery_offset = delivered - energy[5].downlinkOutMsg.read().cumulativeDeliveredBits
    if hasattr(profile, "injection"):
        profile.injection.restore(clock, injection)
    elif injection:
        raise ValueError("缺少归档故障计划")
    profile.jumped = True


def sensor_state(m):
    sample = m.output.read()
    fields = list(m.calibration)
    if "AngVelPlatform" in fields:
        fields.extend(["DRFramePlatform", "DVFramePlatform"])
    return dict(
        period=m.schedule.period_ns,
        delay=m.schedule.delay_ns,
        next=m.schedule.next_capture_ns,
        pending=len(m.schedule.pending),
        history={
            k: getattr(m, k)
            for k in (
                "first_source_ns",
                "last_source_ns",
                "measured_ns",
                "sample_time_s",
                "sample_age_s",
                "last_output_s",
                "valid",
                "reset_count",
            )
        },
        stamp=max(0, round(m.last_output_s * 1e9)),
        sample={k: getattr(sample, k) for k in fields},
    )
