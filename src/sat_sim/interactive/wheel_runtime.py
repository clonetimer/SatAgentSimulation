"""Interactive execution of the same reaction-wheel reference model used offline."""
from __future__ import annotations

import math

from sat_sim.adapters.component_reaction_wheel import ReactionWheelAdapter


class WheelPersistentRuntime:
    capability_id = ReactionWheelAdapter.capability_id

    def __init__(self, task, values, duration, period, continuous):
        if values.get("physics_backend", "project_reference") != "project_reference":
            raise ValueError("反作用轮实时模式当前支持项目参考模型")
        if not math.isfinite(period) or period <= 0:
            raise ValueError("invalid wheel record period")
        self.spec = {
            **task, "capability_id": self.capability_id, "task_type": "component",
            "target": {"level": "component", "name": "reaction_wheel", **task.get("target", {})},
            "parameters": values, "simulation": {"duration_s": duration, "sample_s": period},
        }
        self.adapter = ReactionWheelAdapter()
        errors = [i.message for i in self.adapter.validate(self.spec) if i.severity == "error"]
        if errors:
            raise ValueError(", ".join(errors))
        self.continuous = continuous
        self.duration = duration
        self.period = period
        self.current_time_s = 0.0
        self.next_sample = 0.0
        self.samples = None
        self.pending = ()
        self.torque_overrides = {}

    def prepare(self):
        self.samples = self.adapter.reference_samples(
            self.spec, continuous=self.continuous, command_override=self._torque_command,
        )

    def _torque_command(self, profile):
        return tuple(self.torque_overrides.get(index, torque) for index, torque in enumerate(profile, 1))

    def advance_to(self, stop_time_s):
        if self.samples is None or stop_time_s <= self.current_time_s:
            raise ValueError("wheel runtime requires an active session and increasing time")
        if not self.continuous and stop_time_s > self.duration + 1e-10:
            raise ValueError("wheel runtime duration exceeded")
        rows = []
        while self.next_sample <= stop_time_s + 1e-10:
            row, _ = next(self.samples)
            rows.append(row)
            self.next_sample = row["time_s"] + self.period
            if not self.continuous:
                self.next_sample = (math.inf if row["time_s"] >= self.duration - 1e-12
                                    else min(self.duration, self.next_sample))
        self.current_time_s = stop_time_s
        self.pending = tuple(rows)
        return self.pending

    def read_delta(self):
        rows, self.pending = self.pending, ()
        return rows

    def apply_command(self, command):
        if command.operation != "wheel.torque.set":
            raise ValueError("反作用轮单机仅接受力矩指令")
        index = command.parameters["wheel"]
        if not 1 <= index <= int(self.spec["parameters"].get("num_wheels", 1)):
            raise ValueError("轮号超出本次仿真的装机数量")
        if command.parameters["mode"] == "profile":
            self.torque_overrides.pop(index, None)
        else:
            self.torque_overrides[index] = float(command.parameters["torque_nm"])

    def abort(self):
        if self.samples is not None:
            self.samples.close()
            self.samples = None

    def finalize(self):
        self.abort()
        return {"persistent_instance": True, "capability_id": self.capability_id,
                "physics_backend": "project_reference", "final_sim_time_s": self.current_time_s}
