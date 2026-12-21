"""V3 native thermal faults. The controller alone sees the biased probe."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

KINDS = ("heater", "radiator", "conductance", "probe")
FIELDS = (
    "thermal.probe_c", "thermal.probe_bias_c", "thermal.radiator_w",
    "thermal.radiator_ratio", "thermal.battery_link_w_k", "thermal.actual_heater_w",
    *(f"thermal.event.{kind}_{field}" for kind in KINDS
      for field in ("active", "remaining_s", "progress")),
)


class ThermalEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["heater", "radiator", "conductance", "probe"]
    start: float = Field(ge=0, multiple_of=.5)
    duration: float | None = Field(None, ge=.5, multiple_of=.5)
    rise: float = Field(0, ge=0, multiple_of=.5)
    percent: float = Field(40, gt=0, le=100)
    deployment: Literal["auto", "deploy"] = "auto"
    bias: float = Field(10, ge=-100, le=100)

    @model_validator(mode="after")
    def check(self):
        if self.duration and self.rise > self.duration:
            raise ValueError("变化时间不能超过持续时间")
        if self.kind in ("heater", "probe") and self.rise:
            raise ValueError("加热器和测点异常仅支持突变")
        return self


class ThermalEvents:
    def __init__(self, plan):
        self.plan = plan
        self.samples = {}

    def install(self, add, graph):
        from Basilisk.architecture import sysModel
        owner = self
        self.heater = graph.heaters["battery"]
        self.paths = graph.network._conduction_paths
        [self.index] = [i for i, path in enumerate(self.paths)
                        if set(path[:2]) == {"battery", "structure"}]
        self.base = self.paths[self.index]
        self.rads = graph.radiators
        self.deploy = any(e.kind == "radiator" and e.deployment == "deploy" for e in self.plan)
        self.node = self.heater._node
        self.bias = 0.

        class Probe:
            name = owner.node.name

            @property
            def temp_k(self):
                return owner.node.temp_k + owner.bias

        self.heater._node = Probe()

        class Apply(sysModel.SysModel):
            def UpdateState(self, nanos):
                owner.apply(nanos)

        class Record(sysModel.SysModel):
            def UpdateState(self, nanos):
                if nanos % 500_000_000 == 0:
                    owner.samples[nanos] = {
                        **owner.current,
                        "thermal.probe_c": owner.heater._node.temp_k - 273.15,
                        "thermal.radiator_w": sum(rad.rejected_heat_w for rad in owner.rads.values()),
                        "thermal.actual_heater_w": owner.heater.last_heat_power_w,
                    }

        self.driver, self.recorder = Apply(), Record()
        add(self.driver, "v3_thermal_apply", "basilisk_project_native", 57)
        add(self.recorder, "v3_thermal_record", "basilisk_project_native", -5)

    def apply(self, nanos):
        t = nanos / 1e9
        a, b, link = self.base
        ratio = 1.
        self.bias = 0.
        self.heater.forced_state = None
        row = {}
        for e in self.plan:
            dt = t - e.start
            active = dt >= 0 and (e.duration is None or dt < e.duration)
            progress = (min(1., dt/e.rise) if e.rise else 1.) if active else 0.
            key = "thermal.event." + e.kind + "_"
            row[key+"active"] = int(active)
            row[key+"progress"] = progress
            row[key+"remaining_s"] = e.duration-dt if active and e.duration else 0.
            if e.kind == "heater" and active:
                self.heater.forced_state = False
            elif e.kind == "probe" and active:
                self.bias = e.bias
            elif e.kind == "conductance":
                link *= 1 - progress*e.percent/100
            elif e.kind == "radiator":
                ratio = 1 - progress*e.percent/100
        self.paths[self.index] = (a, b, link)
        for rad in self.rads.values():
            if self.deploy and rad.params.deployable:
                rad.set_control_mode("deploy")
            rad.rejection_factor = ratio
        self.current = {**row, "thermal.probe_bias_c": self.bias,
                        "thermal.battery_link_w_k": link, "thermal.radiator_ratio": ratio}

    def annotate(self, row, t):
        row.update(self.samples.pop(round(t*1e9)))

    def snapshot(self, clock):
        return dict(plan=[e.model_dump() for e in self.plan], state=self.current,
                    deployed={k: bool(rad._automatic_deployed) for k,rad in self.rads.items()})

    def restore(self, clock, saved):
        self.apply(clock)
        if not saved or saved["plan"] != [e.model_dump() for e in self.plan] or saved["state"] != self.current:
            raise ValueError("热控事件计划或进度与快照不一致")
        for k, rad in self.rads.items():
            rad._automatic_deployed = saved["deployed"][k]
