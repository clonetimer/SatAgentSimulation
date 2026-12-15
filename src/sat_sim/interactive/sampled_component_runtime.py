"""Step source-model components at their native sample boundaries."""
from functools import lru_cache
from itertools import count
import math

from jsonschema import Draft202012Validator

from sat_sim.adapter_effects import runtime_effects
from sat_sim.adapters import component_source_native_misc as models
from sat_sim.adapters.component_battery import BatteryAdapter
from sat_sim.adapters.component_solar_panel import SolarPanelAdapter
from sat_sim.adapters.component_data_queue import DataQueueAdapter
from sat_sim.adapters.component_onboard_storage import OnboardStorageAdapter
from sat_sim.adapters.component_mtb import MtbAdapter
from sat_sim.adapters.subsystem_thermal_basic_lumped import ThermalBasicLumpedAdapter
from sat_sim.adapters.subsystem_source_native import PayloadSourceNativeAdapter


SAMPLED_ADAPTERS = {adapter.capability_id: adapter for adapter in (
    BatteryAdapter,
    SolarPanelAdapter,
    DataQueueAdapter,
    OnboardStorageAdapter,
    ThermalBasicLumpedAdapter, PayloadSourceNativeAdapter, models.AntennaAdapter, models.CmgAdapter, models.GroundStationAdapter,
    models.ImuAdapter, models.StarTrackerAdapter, models.MagnetometerAdapter, MtbAdapter, models.RadiatorAdapter, models.ThrusterAdapter, models.FuelTankAdapter,
    models.ThermalNodeAdapter, models.PayloadSensorAdapter, models.HeaterAdapter, models.LinkBudgetAdapter, models.PayloadAdapter,
    models.PduAdapter, models.PowerSinkAdapter, models.SunSensorAdapter, models.TransmitterAdapter,
)}


def sampled_fault_target(capability_id):
    return ".".join(capability_id.split(".")[:2])


@lru_cache(maxsize=None)
def sampled_fault_templates(capability_id):
    from sat_sim.form_schema import capability_form_schema

    catalog = capability_form_schema(capability_id)["event_catalog"]["faults"]
    return {entry["effect"]: entry for entry in catalog if not entry.get("persistent")}


def _fault_field_schema(field):
    limits = {key: field[key] for key in ("minimum", "maximum", "enum") if key in field}
    kind = field["type"]
    if kind == "vector3_or_number":
        return {"anyOf": [{"type": "number", **limits}, {
            "type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number", **limits},
        }]}
    return {"type": kind, **limits}


def register_sampled_degradation(runtime, event, kind):
    if runtime.samples is None or kind != "degradation":
        raise ValueError("当前会话无法注入该退化")
    start, end = event["start_s"], event["end_s"]
    if end - start + 1e-10 < max(runtime.period, getattr(runtime, "measurement_period", 0.)):
        raise ValueError("退化持续时间须覆盖一次遥测采样和设备测量")
    raw = {**event, "degradation_type": event["effect"], "degradation_id": event["id"]}
    spec = runtime.spec
    checked = {
        **spec, "target": {**spec["target"], "mode": kind},
        "modifiers": {}, "events": {}, "degradations": [raw],
    }
    errors = [issue.message for issue in runtime.adapter.validate(checked) if issue.severity == "error"]
    if errors:
        raise ValueError(", ".join(errors))
    parsed = runtime_effects(checked, kind)
    runtime.live_degradations["raw"].append(raw)
    runtime.live_degradations["parsed"].extend(parsed)


def prune_sampled_events(events, cutoff):
    # Keep both lists in place. Model iterators retain references to the lists.
    events["raw"][:] = [e for e in events["raw"] if e["end_s"] >= cutoff]
    events["parsed"][:] = [e for e in events["parsed"] if e.end_time_s >= cutoff]


class SampledComponentRuntime:
    def __init__(self, capability_id, task, values, duration, period, continuous):
        self.adapter = SAMPLED_ADAPTERS[capability_id]()
        self.capability_id = capability_id
        if not math.isfinite(period) or period <= 0:
            raise ValueError("invalid component sample period")
        if values.get("physics_backend", "project_reference") != "project_reference":
            raise ValueError("实时模式仅支持当前单机的项目参考模型")
        level = capability_id.split(".")[0]
        simulation = task.get("simulation") or {}
        self.step_s = float((simulation.get("solver") or {}).get("step_s") or simulation.get("step_s") or period)
        self.spec = {
            **task, "task_type": level, "capability_id": capability_id,
            "target": {"level": level, "name": self.adapter.target_name, **task.get("target", {})},
            "parameters": values, "simulation": {**simulation, "duration_s": duration, "sample_s": period},
        }
        errors = [issue.message for issue in self.adapter.validate(self.spec) if issue.severity == "error"]
        if errors:
            raise ValueError(", ".join(errors))
        self.duration = None if continuous else duration
        self.period = period
        self.current_time_s = 0.
        self.index = 1 if isinstance(self.adapter, PayloadSourceNativeAdapter) else 0
        self.pending = ()
        self.samples = None
        self.live_faults = {"raw": [], "parsed": []}
        self.live_degradations = {"raw": [], "parsed": []}
        self.measurement_period = period
        self.measurement_delay = 0.0
        if isinstance(self.adapter, models.ImuAdapter):
            cadence, self.measurement_delay = self.adapter._measurement_timing(values)
            self.measurement_period = cadence or period
        elif isinstance(self.adapter, models.StarTrackerAdapter):
            timing = self.adapter._exposure_timing(values, period)
            if timing is not None:
                self.measurement_period, _, self.measurement_delay = timing

    def _sample_time(self, index):
        time_s = round(index * self.period, 12)
        if self.duration is None:
            return time_s
        if index > 0 and (index - 1) * self.period >= self.duration - 1e-10:
            return math.inf
        return min(time_s, self.duration)

    def prepare(self):
        # Step profiles hold their last value after the last supplied command.
        length = max((len(v) for v in self.spec["parameters"].values() if isinstance(v, list)), default=1)
        times = (self._sample_time(i) for i in count(self.index))
        spec = {**self.spec, "_sampled_live_faults": self.live_faults,
                "_sampled_live_degradations": self.live_degradations}
        self.samples = self.adapter.iter_samples(spec, max(1, length), times)

    def advance_to(self, stop_time_s):
        if self.samples is None or stop_time_s <= self.current_time_s or (
            self.duration is not None and stop_time_s > self.duration + 1e-10
        ):
            raise ValueError("invalid sample runtime advance")
        rows = []
        while self._sample_time(self.index) <= stop_time_s + 1e-10:
            # Fault identity is supplied by the component at its own measurement
            # or exposure time, which may differ from this publication time.
            rows.append(next(self.samples))
            self.index += 1
        self.current_time_s = stop_time_s
        # Retain a finite tail for buffered sensor samples and interval splitting.
        cutoff = stop_time_s - self.measurement_delay - self.measurement_period - max(self.period, self.step_s)
        prune_sampled_events(self.live_faults, cutoff)
        prune_sampled_events(self.live_degradations, cutoff)
        self.pending = tuple(rows)
        return self.pending

    def read_delta(self):
        rows, self.pending = self.pending, ()
        return rows

    def inject_event(self, event, kind):
        register_sampled_degradation(self, event, kind)

    def apply_command(self, command):
        if command.operation == "session.event.inject":
            from .event_commands import apply_runtime_event
            return apply_runtime_event(self, command)
        if self.samples is None or command.operation != sampled_fault_target(self.capability_id) + ".temporary.fault.inject":
            raise ValueError("本次实时会话不支持此指令")
        request = command.parameters
        template = sampled_fault_templates(self.capability_id).get(request["effect"])
        if template is None:
            raise ValueError("本模型不支持所选临时故障")
        duration = request["duration_s"]
        end = round(self.current_time_s + duration, 12)
        if not math.isfinite(duration) or duration <= max(self.period, self.measurement_period) or (
            self.duration is not None and end > self.duration + 1e-9
        ):
            raise ValueError("故障须长于遥测采样间隔，且在限时会话结束前解除")
        event = template["default_event"]
        properties = {field["name"]: _fault_field_schema(field) for field in template["parameter_fields"]}
        parameters = {**event["parameters"], **request.get("fault_parameters", {})}
        errors = list(Draft202012Validator({"type": "object", "properties": properties,
                                            "additionalProperties": False}).iter_errors(parameters))
        if errors:
            raise ValueError("故障参数无效：" + errors[0].message)
        raw = {
            "fault_id": "interactive:" + command.command_id, "fault_type": event["effect"],
            "target_type": event["target"], "target": event["target"],
            "start_s": self.current_time_s, "onset_time_s": self.current_time_s,
            "end_s": math.nextafter(end, -math.inf), "duration_s": end - self.current_time_s,
            "magnitude": request.get("magnitude", event.get("magnitude", 1.0)), "parameters": parameters,
        }
        checked = {**self.spec, "target": {**self.spec["target"], "mode": "fault"}, "modifiers": {}, "faults": [raw]}
        errors = [issue.message for issue in self.adapter.validate(checked) if issue.severity == "error"]
        if errors:
            raise ValueError(", ".join(errors))
        self.live_faults["raw"].append(raw)
        self.live_faults["parsed"].extend(runtime_effects({"faults": [raw]}, "fault"))

    def abort(self):
        if self.samples is not None:
            self.samples.close()
            self.samples = None

    def finalize(self):
        self.abort()
        return {"persistent_instance": True, "capability_id": self.capability_id,
                "final_sim_time_s": self.current_time_s, "physics_backend": "project_reference"}
