"""V3 RF and partition faults on the native clock, before link and packet scheduling."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

FIELDS = (
    "comm.tx_power_ratio", "comm.outage",
    *(f"comm.partition_{i}.{k}" for i in (1,2) for k in ("readable","writable")),
    *(f"comm.event.{kind}_{field}" for kind in ("tx_loss","outage","storage")
      for field in ("active","remaining_s","progress")),
)


class CommEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["tx_loss", "outage", "storage"]
    start: float = Field(ge=0, multiple_of=.5)
    duration: float | None = Field(None, ge=.5, multiple_of=.5)
    rise: float = Field(0, ge=0, multiple_of=.5)
    percent: float = Field(50, gt=0, le=100)
    partition: Literal["1","2","both"] = "1"
    access: Literal["read","write","both"] = "read"

    @model_validator(mode="after")
    def check(self):
        if self.rise and (self.kind != "tx_loss" or self.duration and self.rise > self.duration):
            raise ValueError("仅发射机退化可设置变化时间，且不能超过持续时间")
        return self


class CommEvents:
    def __init__(self, plan):
        self.plan = plan
        self.samples = {}
        self.held = {}

    def install(self, add, gate, storage):
        from Basilisk.architecture import sysModel
        self.storage = storage
        self.factor = 1.
        nominal = gate.antenna_power_ratio
        gate.antenna_power_ratio = lambda: self.factor * (nominal() if nominal else 1.)
        owner = self

        class Apply(sysModel.SysModel):
            def UpdateState(self, nanos):
                owner.apply(nanos)

        self.driver = Apply()
        add(self.driver, "v3_comm_events", "basilisk_project_native", 45)

    def state(self, clock):
        row = {"comm.tx_power_ratio": 1., "comm.outage": 0}
        blocked = set()
        for e in self.plan:
            dt = clock / 1e9 - e.start
            active = dt >= 0 and (e.duration is None or dt < e.duration)
            progress = (min(1.,dt/e.rise) if e.rise else 1.) if active else 0.
            key = f"comm.event.{e.kind}_"
            row[key+"active"] = int(active)
            row[key+"progress"] = progress
            row[key+"remaining_s"] = e.duration-dt if active and e.duration else 0.
            if not active:
                continue
            if e.kind == "tx_loss":
                row["comm.tx_power_ratio"] -= progress*e.percent/100
            elif e.kind == "outage":
                row["comm.outage"] = 1
            else:
                blocked = {f"{op}{i}" for op in ("read","write") for i in (1,2)
                           if e.partition in ("both",str(i)) and e.access in ("both",op)}
        return row, blocked

    def apply(self, clock):
        row, blocked = self.state(clock)
        self.factor = 0. if row["comm.outage"] else row["comm.tx_power_ratio"]
        for op, label in (("read","readable"),("write","writable")):
            permissions = getattr(self.storage, op+"_permissions")
            for index in range(2):
                key = op+str(index+1)
                if key in blocked:
                    self.held.setdefault(key, permissions[index])
                    permissions[index] = False
                elif key in self.held:
                    permissions[index] = self.held.pop(key)
                row[f"comm.partition_{index+1}.{label}"] = int(permissions[index])
        if clock % 500_000_000 == 0:
            self.samples[clock] = row

    def annotate(self, row, t):
        row.update(self.samples.pop(round(t*1e9)))

    def snapshot(self, clock):
        return dict(plan=[e.model_dump() for e in self.plan], state=self.state(clock)[0],
                    held=dict(self.held))

    def restore(self, clock, saved):
        if not saved or set(saved["held"]) != self.state(clock)[1]:
            raise ValueError("缺少通信故障或分区许可快照")
        self.held = dict(saved["held"])
        if saved != self.snapshot(clock):
            raise ValueError("通信故障计划或进度与快照不一致")
        self.apply(clock)
        self.samples.pop(clock, None)
