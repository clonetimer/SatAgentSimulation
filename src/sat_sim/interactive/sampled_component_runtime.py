"""Step source-model components at their native sample boundaries."""
from itertools import count
import math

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


class SampledComponentRuntime:
    def __init__(self, capability_id, task, values, duration, period, continuous):
        self.adapter = SAMPLED_ADAPTERS[capability_id]()
        self.capability_id = capability_id
        if not math.isfinite(period) or period <= 0:
            raise ValueError("invalid component sample period")
        if values.get("physics_backend", "project_reference") != "project_reference":
            raise ValueError("实时模式仅支持当前单机的项目参考模型")
        level = capability_id.split(".")[0]
        self.spec = {
            **task, "task_type": level, "capability_id": capability_id,
            "target": {"level": level, "name": self.adapter.target_name, **task.get("target", {})},
            "parameters": values, "simulation": {"duration_s": duration, "sample_s": period},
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

    def prepare(self):
        # Step profiles hold their last value after the last supplied command.
        length = max((len(v) for v in self.spec["parameters"].values() if isinstance(v, list)), default=1)
        times = (round(i * self.period, 12) for i in count(self.index))
        self.samples = self.adapter.iter_samples(self.spec, max(1, length), times)

    def advance_to(self, stop_time_s):
        if self.samples is None or stop_time_s <= self.current_time_s or (
            self.duration is not None and stop_time_s > self.duration + 1e-10
        ):
            raise ValueError("invalid sample runtime advance")
        rows = []
        while self.index * self.period <= stop_time_s + 1e-10:
            rows.append(next(self.samples))
            self.index += 1
        self.current_time_s = stop_time_s
        self.pending = tuple(rows)
        return self.pending

    def read_delta(self):
        rows, self.pending = self.pending, ()
        return rows

    def apply_command(self, command):
        raise ValueError("此单机尚无实时遥控指令接口")

    def abort(self):
        if self.samples is not None:
            self.samples.close()
            self.samples = None

    def finalize(self):
        self.abort()
        return {"persistent_instance": True, "capability_id": self.capability_id,
                "final_sim_time_s": self.current_time_s, "physics_backend": "project_reference"}
