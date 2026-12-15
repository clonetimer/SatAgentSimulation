"""Per-unit propulsion events shared by both native Basilisk assemblies."""
from __future__ import annotations

import math

from .event_manager import parse_bsk_events
from .types import BSKEventSpec


VALVE_CLOSED = "propulsion_thruster_valve_stuck_closed"
THRUST_LOSS = "propulsion_thruster_thrust_loss"
THRUSTER_EFFECTS = {VALVE_CLOSED, THRUST_LOSS}


def validate_thruster_event(event, values, *, whole=True):
    if event.effect not in THRUSTER_EFFECTS:
        return
    if whole and not values.get("propulsion_enabled", values.get("enable_propulsion", False)):
        raise ValueError("当前整星未启用推进分系统")
    expected = "fault" if event.effect == VALVE_CLOSED else "degradation"
    if event.category != expected:
        raise ValueError("推力器事件类别不正确")
    count = values.get("propulsion_thruster_count", 2)
    unit = event.parameters.get("unit")
    if type(count) is not int or count not in (1, 2) or type(unit) is not int or not 1 <= unit <= count:
        raise ValueError("推力器编号超出装机范围，请从 1 号开始选择已装机的推力器")
    if event.effect == THRUST_LOSS:
        loss = event.parameters.get("loss_fraction", 0.2)
        if type(loss) not in (float, int) or not math.isfinite(loss) or not 0 <= loss <= 1:
            raise ValueError("推力损失比例须为 0 到 1 之间的有限数值")


def parse_thruster_event(event, kind):
    if isinstance(event, BSKEventSpec):
        return event
    effect = event.get("effect") or event.get(f"{kind}_type") or event.get("modifier_type") or event.get("type")
    return parse_bsk_events({"events": {kind + "s": [{**event, "effect": effect}]}})[0]


def make_thruster_effects(effector, events, record=None):
    """Clamp only the selected native rating during dynamics, leaving pulse timing intact."""
    from Basilisk.architecture import sysModel

    class ThrusterEffects(sysModel.SysModel):
        def __init__(self):
            super().__init__()
            self.ModelTag = "project_thruster_effects"
            self.events = ()
            self.count = len(effector.thrusterData)
            self.ratings = []
            self.seen = set()
            for event in events:
                if event.effect in THRUSTER_EFFECTS:
                    self.inject(event, event.category)

        def inject(self, event, kind):
            event = parse_thruster_event(event, kind)
            if event.effect not in THRUSTER_EFFECTS:
                raise ValueError("不支持的推力器事件")
            validate_thruster_event(event, {"propulsion_thruster_count": self.count}, whole=False)
            self.events = (*self.events, event)

        def UpdateState(self, currentTime):
            now = currentTime / 1e9
            active = [event for event in self.events if event.active_at(now)]
            for i in {event.parameters["unit"] - 1 for event in active}:
                selected = [event for event in active if event.parameters["unit"] == i + 1]
                loss = max(1.0 if event.effect == VALVE_CLOSED else event.parameters.get("loss_fraction", 0.2)
                           for event in selected)
                unit = effector.thrusterData[i]
                rating = unit.MaxThrust
                self.ratings.append((unit, rating))
                unit.MaxThrust = rating * (1 - loss)
                if record is not None:
                    for event in selected:
                        if event.event_id not in self.seen:
                            record(event, now, i, rating, unit.MaxThrust)
                            self.seen.add(event.event_id)

    controller = ThrusterEffects()

    class RestoreThrusters(sysModel.SysModel):
        def UpdateState(self, currentTime):
            # Other models (aging, tank reserve) own their own limits. Do not
            # feed a transient limit back into the next step's nominal rating.
            for unit, rating in controller.ratings:
                unit.MaxThrust = rating
            controller.ratings.clear()

    restore = RestoreThrusters()
    restore.ModelTag = "project_thruster_effects_restore"
    return controller, restore


def attach_thruster_effects(ctx, events):
    from subsystems.runtime_injection import RuntimeInjectionRecord

    def record(event, time_s, i, before, after):
        field = f"thruster_bundle.thruster_refs[{i}].MaxThrust"
        ctx.base_parameters.setdefault("runtime_injection_records", []).append(RuntimeInjectionRecord(
            time_s=time_s, event_name=event.event_id, scenario=event.effect, phase="start",
            component="thruster", target_id=f"thruster_{i}", injection="module_parameter",
            module_key="thruster_bundle", parameter="MaxThrust", applied_to_basilisk=True,
            before={field: before}, after={field: after},
        ))

    controller, restore = make_thruster_effects(ctx.modules["thruster_effector"], events, record)
    ctx.modules["thruster_effects"] = controller
    ctx.modules["thruster_effects_restore"] = restore
    ctx.simulation.AddModelToTask(ctx.task_name, controller, None, 117)
    ctx.simulation.AddModelToTask(ctx.task_name, restore, None, -1)


def thruster_event_fields(events, time_s, existing):
    fields = dict(existing)
    for category in ("fault", "degradation"):
        name = f"event.active_{category}_ids"
        label = f"label.{category}_active"
        active = [e.event_id for e in events if e.category == category and e.active_at(round(time_s, 9))]
        fields[name] = list(dict.fromkeys([*fields.get(name, ()), *active]))
        fields[label] = bool(fields.get(label) or active)
    fields["label.health_state"] = ("fault" if fields["label.fault_active"] else
                                    "degraded" if fields["label.degradation_active"] else "nominal")
    return fields
