"""V3 dual-pulse bench. Faults act on completed native integration intervals."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .twin_propulsion import ISP, RATING

KINDS = ("thrust_loss", "valve_closed", "isp_loss", "leak")
FIELDS = (
    "propulsion.rating_n", "propulsion.isp_s", "propulsion.leaked_kg",
    "propulsion.burned_kg", "propulsion.leak_rate_kg_s",
    *(f"propulsion.event.{kind}_{field}" for kind in KINDS
      for field in ("active", "remaining_s", "progress")),
)


class PropEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["thrust_loss", "valve_closed", "isp_loss", "leak"]
    start: float = Field(ge=0, multiple_of=.5)
    duration: float | None = Field(None, ge=.5, multiple_of=.5)
    rise: float = Field(0, ge=0, multiple_of=.5)
    percent: float = Field(25, gt=0, le=100)
    grams_s: float = Field(.5, gt=0, le=10)

    @model_validator(mode="after")
    def check(self):
        if self.kind == "isp_loss" and self.percent >= 100:
            raise ValueError("比冲降幅必须小于 100%")
        if self.rise and (self.kind not in ("thrust_loss","isp_loss") or self.duration and self.rise > self.duration):
            raise ValueError("仅推力和比冲可渐变，变化时间不能超过持续时间")
        return self


class PropEvents:
    def __init__(self, plan):
        self.plan = plan
        self.samples = {}
        self.leaked = self.burned = self.impulse = 0.

    def state(self, t):
        row = {"propulsion.rating_n": RATING, "propulsion.isp_s": ISP,
               "propulsion.leak_rate_kg_s": 0.}
        for e in self.plan:
            dt = t-e.start
            active = dt >= 0 and (e.duration is None or dt < e.duration)
            progress = (min(1.,dt/e.rise) if e.rise else 1.) if active else 0.
            key = f"propulsion.event.{e.kind}_"
            row[key+"active"] = int(active)
            row[key+"remaining_s"] = e.duration-dt if active and e.duration else 0.
            row[key+"progress"] = progress
            if e.kind == "thrust_loss":
                row["propulsion.rating_n"] *= 1-progress*e.percent/100
            elif e.kind == "isp_loss":
                row["propulsion.isp_s"] *= 1-progress*e.percent/100
            elif e.kind == "leak" and active:
                row["propulsion.leak_rate_kg_s"] = e.grams_s/1000
        row["propulsion.rating_n"] *= getattr(self, "rating_scale", 1.)
        return row

    def install(self, add, sc, tank, interval):
        from Basilisk.architecture import sysModel
        from components.thruster.model import G0
        owner = self

        def mass():
            return sc.dynManager.getStateObject(tank.getNameOfMassState())

        class Apply(sysModel.SysModel):
            def UpdateState(self, nanos):
                dt = (nanos-interval.previous)/1e9
                row = owner.state((nanos+interval.previous)/2e9)
                level = mass().getState()[0][0]
                loss = min(max(0.,level), dt*row["propulsion.leak_rate_kg_s"])
                owner.before = level-loss
                if loss:
                    mass().setState([[owner.before]])
                    owner.leaked += loss
                stuck = row.get("propulsion.event.valve_closed_active")
                owner.isp = row["propulsion.isp_s"]
                for unit, ramp in zip(interval.effector.thrusterData, interval.ramps, strict=True):
                    unit.steadyIsp = owner.isp
                    unit.MaxThrust = 0. if stuck else row["propulsion.rating_n"]
                    if stuck:
                        ramp.fraction = 0.

        class Record(sysModel.SysModel):
            def UpdateState(self, nanos):
                burned = max(0.,owner.before-mass().getState()[0][0])
                owner.burned += burned
                owner.impulse += burned*G0*owner.isp
                for unit in interval.effector.thrusterData:
                    unit.MaxThrust, unit.steadyIsp = RATING, ISP
                if owner.state((nanos-1)/1e9).get("propulsion.event.valve_closed_active"):
                    for ramp in interval.ramps:
                        ramp.fraction = 0.
                if nanos % 500_000_000 == 0:
                    owner.samples[nanos] = {
                        **owner.state(nanos/1e9), "propulsion.impulse_ns": owner.impulse,
                        "propulsion.leaked_kg": owner.leaked, "propulsion.burned_kg": owner.burned}

        self.driver, self.recorder = Apply(), Record()
        add(self.driver, "v3_prop_events", "basilisk_project_native", 107)
        add(self.recorder, "v3_prop_record", "basilisk_project_native", 94)

    def annotate(self, row, t):
        row.update(self.samples.pop(round(t*1e9)))

    def snapshot(self, clock):
        return dict(plan=[e.model_dump() for e in self.plan], state=self.state(clock/1e9),
                    leaked=self.leaked, burned=self.burned, impulse=self.impulse)

    def restore(self, clock, saved):
        if not saved:
            raise ValueError("缺少推进故障快照")
        self.leaked, self.burned, self.impulse = saved["leaked"], saved["burned"], saved["impulse"]
        if saved != self.snapshot(clock):
            raise ValueError("推进故障计划或进度与快照不一致")
