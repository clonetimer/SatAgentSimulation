"""V3 wheel events run on the native clock, including between telemetry frames."""
from math import nextafter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sat_sim.bsk_engine.types import BSKEventSpec


class WheelEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["motor", "jam", "drag"]
    wheel: int = Field(ge=1, le=3)
    start: float = Field(ge=0, multiple_of=.5)
    duration: float | None = Field(None, ge=.5, multiple_of=.5)
    rise: float = Field(5, ge=.5, multiple_of=.5)
    peak: float = Field(.0001, gt=0, le=.01)

    @model_validator(mode="after")
    def valid(self):
        if self.kind == "drag" and self.duration and self.duration < self.rise:
            raise ValueError("退化持续时间不能短于增长时间")
        return self

    def end(self):
        return None if self.duration is None else self.start + self.duration

    def progress(self, t):
        return min(1., max(0., (t-self.start)/self.rise))


FIELDS = ("label.fault_active", "label.degradation_active", *(
    f"adcs.rw.{k}_{i}" for i in range(3) for k in
    ("effective_drag_nms", "effective_max_torque_nm", "event_active", "remaining_s", "progress")
))


class WheelEvents:
    def __init__(self, plan):
        self.plan = plan
        self.events = []
        for e in plan:
            effect = dict(motor="adcs_rw_motor_failure", jam="adcs_rw_jamming",
                          drag="rw_friction_degradation")[e.kind]
            # BSK uses an inclusive last tick. V3 releases at start + duration.
            self.events.append(BSKEventSpec(
                f"wheel-{e.wheel}-{e.kind}", "degradation" if e.kind == "drag" else "fault",
                effect, "adcs", e.start, None if e.duration is None else nextafter(e.end(), 0.),
                dict(wheel_index=e.wheel-1, drag_nms=0.),
            ))

    def apply(self, nanos):
        # Priority 110 precedes the native wheel drive (59). Each runtime owns its events.
        t = nanos / 1e9
        for e, native in zip(self.plan, self.events, strict=True):
            if e.kind == "drag":
                native.parameters["drag_nms"] = e.peak*e.progress(t) if native.active_at(t) else 0.

    def snapshot(self, nanos):
        t = nanos / 1e9
        return dict(version=1, clock=nanos, events=[
            dict(plan=e.model_dump(), active=n.active_at(t),
                 remaining=None if e.duration is None else max(0., e.end()-max(t,e.start)),
                 progress=e.progress(t) if e.kind=="drag" else 0.,
                 drag=n.parameters["drag_nms"])
            for e,n in zip(self.plan,self.events,strict=True)])

    def restore(self, nanos, saved):
        self.apply(nanos)
        if saved != self.snapshot(nanos):
            raise ValueError("故障或退化计划与原生快照不一致")

    def annotate(self, row, t):
        for e,n in zip(self.plan,self.events,strict=True):
            i = e.wheel-1
            active = n.active_at(t)
            row[f"adcs.rw.event_active_{i}"] = int(active)
            if e.duration is not None:
                row[f"adcs.rw.remaining_s_{i}"] = e.end()-t if active else 0.
            if e.kind == "drag":
                row[f"adcs.rw.progress_{i}"] = e.progress(t) if active else 0.


class SensorEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["star", "gyro", "sun", "mag", "sun_drift", "mag_drift"]
    start: float = Field(ge=0, multiple_of=.5)
    duration: float | None = Field(None, ge=.5, multiple_of=.5)
    rise: float = Field(5, ge=.5, multiple_of=.5)
    axis: Literal["x", "y", "z"] = "x"
    bias: float = Field(.05, ge=-10, le=10)

    @model_validator(mode="after")
    def validate_bias(self):
        if self.kind.endswith("_drift") and (not self.bias or self.duration and self.duration < self.rise):
            raise ValueError("漂移峰值须非零，增长时间不能超过持续时间")
        if self.kind == "gyro" and not self.bias:
            raise ValueError("陀螺偏置突变量不能为零")
        return self


VECTOR_KINDS = ("sun", "mag", "sun_drift", "mag_drift")
VECTOR_FIELDS = (
    "adcs.sun_sensor.valid", "adcs.magnetometer.valid", "adcs.fusion.source_mode",
    "adcs.fusion.magnetometer_used", "adcs.sensor.sun_bias_deg", "adcs.sensor.mag_bias_ut",
    *(f"adcs.{field}_{a}" for a in "xyz" for field in (
        "sun_sensor.direction_b", "sun_sensor.raw_direction_b",
        "magnetometer.tesla", "magnetometer.raw_tesla")),
    *(f"adcs.sensor.{kind}_{key}" for kind in VECTOR_KINDS for key in ("active", "remaining_s")),
)
SENSOR_FIELDS = (
    "adcs.star_tracker.valid", "adcs.sensor.imu_sample_valid",
    *(f"adcs.star_tracker.{prefix}q{i}" for prefix in ("", "raw_") for i in range(4)),
    *(f"adcs.sensor.gyro_{name}_rad_s_{axis}" for name in ("bias", "measured") for axis in "xyz"),
    *(f"adcs.sensor.{kind}_{key}" for kind in ("star","gyro") for key in ("active","remaining_s")),
)


class SensorEvents(WheelEvents):
    """Native outputs and injector history complement the fusion and timing snapshots."""
    def __init__(self, wheels, sensors):
        super().__init__(wheels)
        self.native = []
        self.vectors = any(e.kind in VECTOR_KINDS for e in sensors)
        effects = dict(star="adcs_star_tracker_dropout", gyro="gyro_bias_step",
                       sun="adcs_sun_sensor_signal_loss", sun_drift="adcs_sun_sensor_bias_drift",
                       mag="v3_mag_loss", mag_drift="v3_mag_drift")
        # Apply loss after bias so an outage never emits a spurious measurement.
        self.sensors = sorted(sensors, key=lambda e: e.kind in ("sun", "mag"))
        for e in self.sensors:
            params = {}
            if e.kind == "gyro":
                params["bias_step_deg_s"] = [e.bias if a == e.axis else 0. for a in "xyz"]
            if e.kind == "sun_drift":
                params["bias_deg"] = 0.
            self.native.append(BSKEventSpec(
                e.kind, "degradation" if e.kind.endswith("_drift") else "fault", effects[e.kind],
                "adcs", e.start, None if e.duration is None else nextafter(e.start+e.duration, 0.), params))

    def bias_at(self, kind, t):
        for e, n in zip(self.sensors, self.native, strict=True):
            if e.kind == kind and n.active_at(t):
                return e.bias * min(1., (t-e.start)/e.rise)
        return 0.

    def apply(self, nanos):
        super().apply(nanos)
        for n in self.native:
            if n.event_id == "sun_drift":
                n.parameters["bias_deg"] = self.bias_at("sun_drift", nanos/1e9)

    def install_vectors(self, source, sun, add):
        from Basilisk.architecture import messaging, sysModel
        owner = self

        class VectorReadout(sysModel.SysModel):
            def __init__(self):
                super().__init__()
                self.output = messaging.TAMSensorMsg()
                self.history = {}
                self.samples = {}

            def UpdateState(self, nanos):
                t = nanos/1e9
                raw = list(source.read().tam_S)
                values = raw.copy()
                bias = owner.bias_at("mag_drift", t)
                for e, n in zip(owner.sensors, owner.native, strict=True):
                    if e.kind == "mag_drift":
                        values["xyz".index(e.axis)] += bias*1e-6
                    elif e.kind == "mag" and n.active_at(t):
                        values = [0.]*3
                msg = messaging.TAMSensorMsgPayload()
                msg.tam_S = values
                self.output.write(msg, nanos, self.moduleID)
                valid = sum(v*v for v in values) > 1e-24
                if valid:
                    self.history["mag"] = [nanos, values]
                if sun.validOutMsg.read().deviceStatus:
                    self.history["sun"] = [nanos, list(sun.vectorOutMsg.read().tam_S)]
                if nanos % 500_000_000 == 0:
                    self.samples[nanos] = dict(zip(("adcs.magnetometer.raw_tesla_"+a for a in "xyz"), raw))
                    self.samples[nanos]["adcs.magnetometer.valid"] = int(valid)

        self.readout = VectorReadout()
        add(self.readout, "v3_vector_readout", "basilisk_project_native", 82)
        self.sun = sun
        return self.readout.output

    def bind(self, star, imu):
        self.star, self.imu = star, imu
        self.channels = (
            (star.starOutMsg, "qInrtl2Case"), (star.validOutMsg, "deviceStatus"),
            (imu.imuOutMsg, "AngVelPlatform"), (imu.biasOutMsg, "AngVelPlatform"),
            (imu.imuValidOutMsg, "deviceStatus"),
        )

    def annotate(self, row, t):
        self.activity(row, t)
        if self.vectors:
            row.update(self.readout.samples.pop(round(t*1e9)))

    def activity(self, row, t):
        super().annotate(row, t)
        if self.vectors:
            row["adcs.sensor.sun_bias_deg"] = self.bias_at("sun_drift", t)
            row["adcs.sensor.mag_bias_ut"] = self.bias_at("mag_drift", t)
        for e, n in zip(self.sensors, self.native, strict=True):
            active = n.active_at(t)
            row[f"adcs.sensor.{e.kind}_active"] = int(active)
            if e.duration is not None:
                row[f"adcs.sensor.{e.kind}_remaining_s"] = e.start+e.duration-t if active else 0.

    def snapshot(self, nanos):
        state = super().snapshot(nanos)
        state.update(sensor_plan=[e.model_dump() for e in self.sensors],
                     last_star=list(self.star._last), first=self.imu._first_imu_sample_time_ns,
                     last=self.imu._last_imu_sample_time_ns, routes=list(self.imu.route_first_times),
                     outputs=[getattr(msg.read(), key) for msg,key in self.channels])
        state["activity"] = {}
        self.activity(state["activity"], nanos/1e9)
        if self.vectors:
            state["vectors"] = dict(history=self.readout.history.copy(),
                                    mag=list(self.readout.output.read().tam_S),
                                    sun=list(self.sun.vectorOutMsg.read().tam_S),
                                    valid=self.sun.validOutMsg.read().deviceStatus)
        else:
            for e in state["sensor_plan"]:
                e.pop("rise")
        return state

    def restore(self, nanos, saved):
        if not saved or saved.get("sensor_plan") != [e.model_dump(exclude=set() if self.vectors else {"rise"}) for e in self.sensors]:
            raise ValueError("姿态传感器故障计划与快照不一致")
        self.star._last = list(saved["last_star"])
        self.imu._first_imu_sample_time_ns = saved["first"]
        self.imu._last_imu_sample_time_ns = saved["last"]
        self.imu.route_first_times = list(saved["routes"])
        for (msg, key), value in zip(self.channels, saved["outputs"], strict=True):
            payload = msg.read()
            setattr(payload, key, value)
            msg.write(payload, nanos)
        if self.vectors:
            vectors = saved["vectors"]
            self.readout.history = vectors["history"].copy()
            for msg, field, key in ((self.readout.output,"tam_S","mag"),
                                    (self.sun.vectorOutMsg,"tam_S","sun"),
                                    (self.sun.validOutMsg,"deviceStatus","valid")):
                payload = msg.read()
                setattr(payload, field, vectors[key])
                msg.write(payload, nanos)
        super().restore(nanos, saved)
