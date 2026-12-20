"""V3 power events on the native simulation clock."""
from math import nextafter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sat_sim.bsk_engine.types import BSKEventSpec

EFFECTS = dict(solar="solar_panel_efficiency_loss", capacity="eps_battery_capacity_loss",
               resistance="v3_resistance_growth", trip="eps_branch_trip")
BRANCHES = ("payload", "comm", "heater", "adcs")
FIELDS = (
    "eps.battery_capacity_j", "eps.effective_battery_capacity_wh", "eps.battery_capacity_ratio",
    "eps.solar_array_efficiency_ratio", "eps.internal_resistance_ohm", "eps.internal_loss_w",
    "eps.charge_w", "eps.discharge_w", "eps.restore_wait_s",
    *(f"eps.pdu.{b}_enabled" for b in BRANCHES),
    *(f"eps.branch.{b}_power_w" for b in BRANCHES),
    *(f"eps.event.{k}_{f}" for k in EFFECTS for f in ("active", "remaining_s", "progress")),
)


class PowerEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    kind: Literal["solar","capacity","resistance","trip"]
    start: float = Field(ge=0, multiple_of=.5)
    duration: float | None = Field(None, ge=.5, multiple_of=.5)
    rise: float = Field(5, ge=0, multiple_of=.5)
    percent: float = Field(20, gt=0, le=500)
    branch: Literal["payload","comm","heater","adcs"] = "payload"
    delay: float = Field(0, ge=0, le=3600, multiple_of=.5)

    @model_validator(mode="after")
    def check(self):
        if self.kind in ("solar","capacity") and self.percent > (100 if self.kind=="solar" else 99):
            raise ValueError("太阳阵效率最大下降 100%，容量最大衰减 99%")
        if self.kind!="trip" and self.duration and self.rise>self.duration:
            raise ValueError("变化时间不能超过持续时间")
        return self

    def end(self):
        return None if self.duration is None else self.start+self.duration


class PowerEvents:
    def __init__(self, plan):
        self.plan = plan
        self.events = [BSKEventSpec(
            e.kind, "fault" if e.kind=="trip" else "degradation", EFFECTS[e.kind], "eps",
            e.start, None if e.duration is None else nextafter(e.end(), 0.),
            {"branch":e.branch} if e.kind=="trip" else {"remaining_ratio":1.})
            for e in plan]
        self.samples = {}
        self.trip = next((e for e in plan if e.kind=="trip"), None)

    def state(self, t):
        row = {}
        ratios = dict(solar=1., capacity=1., resistance=1.)
        for e,n in zip(self.plan,self.events,strict=True):
            active = n.active_at(t)
            prefix = "eps.event."+e.kind
            row[prefix+"_active"] = int(active)
            if e.duration is not None:
                row[prefix+"_remaining_s"] = e.end()-t if active else 0.
            if e.kind!="trip":
                progress = (min(1.,(t-e.start)/e.rise) if e.rise else 1.) if active else 0.
                row[prefix+"_progress"] = progress
                ratios[e.kind] += (1 if e.kind=="resistance" else -1)*progress*e.percent/100
        row["eps.solar_array_efficiency_ratio"] = ratios["solar"]
        row["eps.battery_capacity_ratio"] = ratios["capacity"]
        row["eps.internal_resistance_ohm"] = .08*ratios["resistance"]
        return row

    def apply(self, nanos):
        self.current = self.state(nanos/1e9)
        for e,n in zip(self.plan,self.events,strict=True):
            if e.kind in ("solar","capacity"):
                key = "eps.solar_array_efficiency_ratio" if e.kind=="solar" else "eps.battery_capacity_ratio"
                n.parameters["remaining_ratio"] = self.current[key]

    def install(self, add, panel, battery, branches, pdu):
        from Basilisk.architecture import messaging, sysModel
        self.panel, self.battery, self.pdu = panel,battery,pdu
        self.nominal = battery.storageCapacity, panel.panelEfficiency
        owner = self
        self.resistive = any(e.kind=="resistance" for e in self.plan)
        self.apply(0)

        class BatteryLoss(sysModel.SysModel):
            def __init__(self):
                super().__init__()
                self.output = messaging.PowerNodeUsageMsg()

            def UpdateState(self, nanos):
                # Fixed nominal bus approximation, before SimpleBattery integration.
                load = -sum(node.read().netPower for group in branches.values() for node in group)
                balance = panel.nodePowerOutMsg.read().netPower-load
                energy = battery.batPowerOutMsg.read().storageLevel
                # V3 standard native step is 0.1 s. Capacity clipping is not discharge.
                available = max(0., battery.storageCapacity-energy)*10
                current = min(available,max(-energy*10,balance))/28.
                loss = current**2*owner.current["eps.internal_resistance_ohm"] if owner.resistive else 0.
                msg = messaging.PowerNodeUsageMsgPayload()
                msg.netPower = -loss
                self.output.write(msg,nanos,self.moduleID)
                if nanos%500_000_000==0:
                    row = owner.current.copy()
                    if not owner.resistive:
                        row.pop("eps.internal_resistance_ohm")
                    row["eps.internal_loss_w"] = loss
                    row["eps.charge_w"] = min(available,max(0.,balance-loss))
                    row["eps.discharge_w"] = min(energy*10,max(0.,loss-balance))
                    row["eps.branch.total_power_w"] = load
                    rec = pdu.recovery
                    wait = 0.
                    if rec and rec.waiting_branch and rec.ready_since is not None:
                        wait = max(0.,rec.policy.delay_s-(nanos/1e9-rec.ready_since))
                    row["eps.restore_wait_s"] = wait
                    owner.samples[nanos] = row

        self.loss = BatteryLoss()
        add(self.loss,"v3_battery_loss","basilisk_project_native",-1)
        battery.addPowerNodeToModel(self.loss.output)

    def annotate(self,row,t):
        row.update(self.samples.pop(round(t*1e9)))

    def snapshot(self,clock):
        rec = self.pdu.recovery
        return dict(plan=[e.model_dump() for e in self.plan], state=self.state(clock/1e9),
                    nominal=list(self.nominal), recovery=None if not rec else dict(
                        off=sorted(rec.off), waiting=rec.waiting_branch, ready=rec.ready_since, start=rec.start_s),
                    enabled=[getattr(self.pdu,b+"StatusOutMsg").read().deviceStatus for b in BRANCHES])

    def restore(self,clock,saved):
        self.apply(clock)
        if not saved or saved["plan"]!=[e.model_dump() for e in self.plan]:
            raise ValueError("电源事件计划与快照不一致")
        self.battery.storageCapacity=self.nominal[0]*self.current["eps.battery_capacity_ratio"]
        self.panel.panelEfficiency=self.nominal[1]*self.current["eps.solar_array_efficiency_ratio"]
        rec = self.pdu.recovery
        if rec:
            state = saved["recovery"]
            rec.off,rec.waiting_branch=set(state["off"]),state["waiting"]
            rec.ready_since,rec.start_s=state["ready"],state["start"]
        for b,enabled in zip(BRANCHES,saved["enabled"],strict=True):
            node=getattr(self.pdu,b+"StatusOutMsg")
            msg=node.read()
            msg.deviceStatus=enabled
            node.write(msg,clock)
        # Clear the loss node for the battery integration clock priming tick.
        if self.loss is not None:
            msg=self.loss.output.read()
            msg.netPower=0.
            self.loss.output.write(msg,clock)
        if self.snapshot(clock)!=saved:
            raise ValueError("电源事件快照回读不一致")
