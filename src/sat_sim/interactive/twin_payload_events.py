"""Frame-level faults for the V3 optical observation bench."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

KINDS = ("shutdown", "rate_loss", "angle_bias", "drop")
FIELDS = (
    "payload.frame_count", "payload.dropped_frames", "payload.valid_frames",
    "payload.measurement_valid", "payload.last_truth_deg", "payload.last_measured_deg",
    "payload.last_error_deg", "payload.last_sample_s", "payload.cumulative_bits",
    "payload.rate_ratio", "payload.observation_phase",
    *(f"payload.event.{kind}_{field}" for kind in KINDS
      for field in ("active", "remaining_s", "progress")),
)


class PayloadEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["shutdown","rate_loss","angle_bias","drop"]
    start: float = Field(ge=0, multiple_of=.5)
    duration: float | None = Field(None, ge=.5, multiple_of=.5)
    rise: float = Field(0, ge=0, multiple_of=.5)
    percent: float = Field(40, gt=0, le=100)
    bias_deg: float = Field(.5, ge=-180, le=180)
    every: int = Field(3, ge=1, le=100000)

    @model_validator(mode="after")
    def check(self):
        if self.rise and (self.kind != "rate_loss" or self.duration and self.rise > self.duration):
            raise ValueError("仅数据生成率下降支持渐变，变化时间不能超过持续时间")
        return self


class PayloadEvents:
    def __init__(self, plan):
        self.plan = plan
        self.samples = {}
        self.balance = None
        self.drop_index = self.dropped = self.total = self.previous_total = 0
        self.last = [-1.,0.,0.,0.]

    def state(self,t):
        row = {"payload.rate_ratio":1.}
        for e in self.plan:
            dt = t-e.start
            active = dt >= 0 and (e.duration is None or dt < e.duration)
            progress = (min(1.,dt/e.rise) if e.rise else 1.) if active else 0.
            key = f"payload.event.{e.kind}_"
            row[key+"active"] = int(active)
            row[key+"remaining_s"] = e.duration-dt if active and e.duration else 0.
            row[key+"progress"] = progress
            if e.kind=="rate_loss":
                row["payload.rate_ratio"] -= progress*e.percent/100
        return row

    def timing_class(self, base):
        owner = self

        class Timing(base):
            def __init__(self,*args,**kwargs):
                super().__init__(*args,**kwargs)
                owner.drive = self

            def UpdateState(self, now):
                row = owner.state(now/1e9)
                self.control_mode = "off" if row.get("payload.event.shutdown_active") else "inherit"
                previous, count = self.previous_ns, self.frames
                super().UpdateState(now)
                owner.accept(row, now, now-previous, self.frames-count)

        return Timing

    def accept(self,row,now,dt,frames):
        drive = self.drive
        bits = 0
        for _ in range(frames):
            bias = 0.
            lost = False
            for e in self.plan:
                if not row[f"payload.event.{e.kind}_active"]:
                    continue
                if e.kind == "drop":
                    self.drop_index += 1
                    lost = self.drop_index % e.every == 0
                elif e.kind == "angle_bias":
                    bias = e.bias_deg
            if lost:
                self.dropped += 1
                continue
            size = round(drive.sensor.bits_per_frame*row["payload.rate_ratio"])
            bits += size
            if size:
                truth = drive.sensor_angle_deg
                self.last = [now/1e9, truth, truth+bias, bias]
        self.total += bits
        drive.cumulative_bits = self.total
        drive.instrument.nodeBaudRate = bits*1e9/dt if dt else 0.
        if now % 500_000_000 == 0:
            stamp, truth, measured, error = self.last
            self.samples[now] = {
                **row, "payload.frame_count":drive.frames,
                "payload.dropped_frames":self.dropped,
                "payload.valid_frames":drive.frames-self.dropped,
                "payload.last_sample_s":stamp, "payload.last_truth_deg":truth,
                "payload.last_measured_deg":measured, "payload.last_error_deg":error,
                "payload.measurement_valid":int(stamp>now/1e9-.5 and drive.duty>0),
                "payload.cumulative_bits":self.total,
                "payload.generated_bps":2*(self.total-self.previous_total),
                "payload.observation_phase":drive.phase,
            }
            self.previous_total = self.total

    def annotate(self,row,t):
        row.update(self.samples.pop(round(t*1e9)))

    def ledger(self):
        if self.balance is None:  # partitioned counters are part of twin_comm
            return {}
        return {k:getattr(self.balance,k) for k in
                (*self.balance.counters,"previous_time","valid","predicted_bits")}

    def snapshot(self,clock):
        d = self.drive
        return dict(plan=[e.model_dump() for e in self.plan], state=self.state(clock/1e9),
                    ledger=self.ledger(), counters=[self.drop_index,self.dropped,self.total,self.previous_total],
                    last=self.last.copy(), frames=d.frames, previous=d.previous_ns,
                    timing={k:getattr(d.timing,k) for k in
                            ("mode","ready_at_s","powered_since_s","observation_s")},
                    exposure=[d.exposures.elapsed_s,d.exposures.released])

    def restore(self,clock,saved):
        if not saved or saved["previous"]!=clock:
            raise ValueError("载荷采集快照时钟不一致")
        d = self.drive
        self.drop_index,self.dropped,self.total,self.previous_total = saved["counters"]
        for key in self.ledger():
            setattr(self.balance,key,saved["ledger"][key])
        self.last = saved["last"].copy()
        d.frames,d.previous_ns,d.cumulative_bits = saved["frames"],clock,self.total
        d.exposures.elapsed_s,d.exposures.released = saved["exposure"]
        for key in ("mode","ready_at_s","powered_since_s","observation_s"):
            setattr(d.timing,key,saved["timing"][key])
        if self.snapshot(clock)!=saved:
            raise ValueError("载荷故障计划或采集历史不一致")
