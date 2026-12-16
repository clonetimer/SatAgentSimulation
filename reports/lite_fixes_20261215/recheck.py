"""Run with PYTHONPATH=src in the project environment. Does not use a web service."""
import copy
import csv
import json
import math
from pathlib import Path

from sat_sim.capability_registry import get_adapter_for_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.command_catalog import CommandCatalog
from sat_sim.interactive.event_commands import event_support
from sat_sim.interactive.models import InteractiveSessionSpec, Telecommand
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec

MODELS = {
    "whole_spacecraft": ("whole_spacecraft.unified_native.v1", "整星数字样机"),
    "subsystem.adcs": ("subsystem.adcs_unified_native.v1", "姿态控制分系统"),
    "subsystem.propulsion": ("subsystem.propulsion.unified_native.v1", "推进分系统"),
    "subsystem.eps": ("subsystem.eps.unified_native.v1", "电源分系统"),
    "subsystem.thermal": ("subsystem.thermal.basic_lumped.v1", "热控分系统"),
    "subsystem.payload": ("subsystem.payload.source_native.v1", "载荷分系统"),
    "subsystem.comm_data": ("subsystem.comm_data.unified_native.v1", "通信与数据管理分系统"),
    "component.antenna": ("component.antenna.v1", "天线"),
    "component.battery": ("component.battery.v1", "蓄电池"),
    "component.cmg": ("component.cmg.v1", "控制力矩陀螺"),
    "component.data_queue": ("component.data_queue.v1", "数据队列"),
    "component.fuel_tank": ("component.fuel_tank.v1", "燃料贮箱"),
    "component.ground_station": ("component.ground_station.v1", "地面站"),
    "component.heater": ("component.heater.v1", "加热器"),
    "component.imu": ("component.imu.v1", "惯性测量单元"),
    "component.link_budget": ("component.link_budget.v1", "链路预算"),
    "component.magnetometer": ("component.magnetometer.v1", "磁强计"),
    "component.mtb": ("component.mtb.v1", "磁力矩器"),
    "component.onboard_storage": ("component.onboard_storage.v1", "星上存储"),
    "component.payload": ("component.payload.v1", "载荷仪器"),
    "component.payload_sensor": ("component.payload_sensor.v1", "载荷传感器"),
    "component.pdu": ("component.pdu.v1", "配电单元"),
    "component.power_sink": ("component.power_sink.v1", "功率负载"),
    "component.radiator": ("component.radiator.v1", "散热器"),
    "component.reaction_wheel": ("component.reaction_wheel.v1", "反作用轮"),
    "component.solar_panel": ("component.solar_panel.v1", "太阳电池阵"),
    "component.star_tracker": ("component.star_tracker.v1", "星敏感器"),
    "component.sun_sensor": ("component.sun_sensor.v1", "太阳敏感器"),
    "component.thermal_node": ("component.thermal_node.v1", "热节点"),
    "component.thruster": ("component.thruster.v1", "推力器"),
    "component.transmitter": ("component.transmitter.v1", "发射机"),
}
SCENARIOS = {
    "component.thruster": dict(on_time_s=10.),
    "component.data_queue": dict(initial_queue_bits=10000., downlink_bps=1600.),
    "component.onboard_storage": dict(initial_stored_bits=1000000., downlink_bps=500.),
    "component.antenna": dict(off_boresight_deg=6.),
    "component.mtb": dict(command_dipole_am2=[.2, .12, .1],
                          command_profile_am2=[[.2, .12, .1]] * 12 + [[-.1, 0, 0]] * 21),
    "component.pdu": dict(bus_max_w=150.),
    "subsystem.propulsion": dict(burn_start_s=5., burn_on_time_s=6.),
    "whole_spacecraft": dict(initial_soc=.9, propulsion_enabled=True, propulsion_burn_start_s=5.,
                             propulsion_burn_on_time_s=6., propulsion_thrust_n=5., propulsion_isp_s=200.,
                             propulsion_initial_propellant_kg=1., propulsion_tank_capacity_kg=2.,
                             propulsion_min_burn_soc=.05),
    "subsystem.comm_data": dict(initial_storage_bits=1000000.),
}
BY_EFFECT = {
    "stuck_on": dict(node_temp_k=290.),
    "comm_data_downlink_link_loss": dict(mission_downlink_request="on_request", comm_max_pointing_error_deg=180.),
    "eps_branch_trip": dict(initial_soc=.91),
    "thermal_radiator_rejection_loss": dict(payload_power_w=200., initial_payload_temp_k=339.,
                                            radiator_space_view_factor=1., radiator_earth_view_factor=0.),
    "radiator_rejection_loss": dict(node_temp_k=340., heat_load_w=165.),
    "voltage_regulation_drift": dict(bus_max_w=117.),
    "gover_tdrift": dict(max_range_m=520000.),
    "pointing_accuracy_drift": dict(min_elevation_deg=81.5),
}
TYPES = {"fault": "故障", "degradation": "退化", "constraint": "运行约束"}
MODES = ["离线预设", "限时预设", "持续预设", "限时临时", "持续临时"]
CATALOG = CommandCatalog.default()


def scenario(obj, default, effect):
    form = copy.deepcopy(default)
    form["simulation"].update(duration_s=14., step_s=.1, sample_s=.5, solver={"step_s": .1})
    values = form["parameters"]["values"]
    values.update(SCENARIOS.get(obj, {}))
    values.update(BY_EFFECT.get(effect, {}))
    if effect.startswith("adcs_mtb"):
        values.update(active_attitude_actuator="magnetic_bars")
    if effect.startswith("adcs_cmg"):
        values.update(active_attitude_actuator="cmg_pyramid")
    return form


def run(cap, form, mode, command=None):
    task = normalize_form_task_spec(copy.deepcopy(form))
    if mode == "离线预设":
        return get_adapter_for_capability(cap).run(to_runtime_task_spec(task)).trace_rows
    spec = InteractiveSessionSpec(session_id="trial", capability_id=cap, task_spec=task,
                                  continuous=mode.startswith("持续"), quantum_s=.5)
    runtime, _ = build_persistent_runtime(spec, supervised=False)
    rows = []
    try:
        runtime.prepare()
        for step in range(1, 27):
            if step == 9 and command is not None:
                CATALOG.validate(command)
                runtime.apply_command(command)
            rows.extend(runtime.advance_to(step * .5))
            if hasattr(runtime, "take_command_rejections"):
                errors = runtime.take_command_rejections()
                if errors:
                    raise ValueError(errors)
        runtime.finalize()
    finally:
        runtime.abort()
    return rows


def inject(form, template, mode):
    kind, effect = template["kind"], template["effect"]
    event = copy.deepcopy(template["default_event"])
    if effect == "power_safe_mode_threshold":
        event["parameters"]["soc_threshold"] = .97
    if mode.endswith("预设"):
        event["start_s"] = 4.
        if not template.get("persistent"):
            event["end_s"] = 10.
        form["model"]["target"]["mode"] = kind
        form["events"][kind + "s"] = [event]
        return event["id"], None
    params = dict(kind=kind, effect=effect, duration_s=6., parameters=event["parameters"])
    if "magnitude" in event:
        params["magnitude"] = event["magnitude"]
    return "interactive:audit", Telecommand(
        command_id="audit", session_id="trial", session_revision=1, operation="session.event.inject",
        target="session", actor_id="audit", actor_role="fault_operator", execute_at_sim_time_s=4.,
        parameters=params,
    )


def changes(base, rows):
    diff = {}
    for a, b in zip(base, rows, strict=True):
        assert abs(a["time_s"] - b["time_s"]) < 1e-6
        for field, x in a.items():
            if field in diff or "." not in field or field.startswith((
                "label.", "event.", "runtime.", "meta.", "telemetry.", "task.",
                "validation.", "time.", "fault.", "degradation."
            )) or ".event." in field or field.endswith((
                "_active_ids", "_fault_ids", "_constraint_ids", "_degradation_ids",
                "fault_active", "degradation_active", "constraint_active", "fault_effect", "fault_effects"
            )):
                continue
            y = b.get(field)
            if x == y or (isinstance(x, (float, int)) and isinstance(y, (float, int))
                          and math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-13)):
                continue
            diff[field] = (round(a["time_s"], 9), x, y)
    return diff


def verify(obj, cap, name, writer):
    schema = capability_form_schema(cap)
    supported = event_support(cap)
    level = "单机" if obj.startswith("component.") else "分系统" if obj.startswith("subsystem.") else "整星"
    bases = {}
    for kind, title in TYPES.items():
        for template in schema["event_catalog"][kind + "s"]:
            effect = template["effect"]
            ref = {}
            for mode in MODES:
                key = [level, name, cap, title, template["label"], effect, mode]
                if mode.endswith("临时") and effect not in supported.get("temporary_" + kind + "s", ()):
                    reason = "仅预设，运行约束" if kind == "constraint" else "仅预设，持续性容量突降"
                    writer.writerow(key + [reason] + [""] * 10)
                    continue
                form = scenario(obj, schema["default_form"], effect)
                cache_key = (mode[:2], json.dumps(form["parameters"], sort_keys=True))
                if cache_key not in bases:
                    bases[cache_key] = run(cap, form, mode)
                event_id, command = inject(form, template, mode)
                rows = run(cap, form, mode, command)
                ids = [round(r["time_s"], 9) for r in rows if event_id in r.get("event.active_" + kind + "_ids", [])]
                flags = [round(r["time_s"], 9) for r in rows if r.get("label." + kind + "_active")]
                diff = changes(bases[cache_key], rows)
                assert ids and ids == flags and diff, (key, ids, flags, diff)
                first = min(v[0] for v in diff.values())
                assert min(ids[0], first) >= 4., (key, first, ids)
                common = [t for t in ids if t <= 13.]
                assert ref.setdefault(mode[-2:], common) == common, (key, ref, common)
                field = next((f for f in template["evidence_fields"] if f in diff), next(iter(diff)))
                time, before, after = diff[field]
                writer.writerow(key + ["原始帧有响应", ids[0], ids[-1], len(ids), first, field,
                                       time, before, after, len(diff), " ".join(map(str, ids))])


if __name__ == "__main__":
    out = Path(__file__).with_name("event_matrix.csv")
    pending = out.with_suffix(".partial")
    with pending.open("w", encoding="utf-8-sig", newline="") as stream:
        table = csv.writer(stream)
        table.writerow(["层级", "对象", "能力编号", "类别", "事件", "效果键", "模式", "结果",
                        "首个生效帧秒", "末个生效帧秒", "生效帧数", "最早非标记差异秒", "代表字段",
                        "代表字段首差秒", "基准", "注入后", "变化字段数", "生效帧仿真秒序列"])
        for obj, (cap, name) in sorted(MODELS.items()):
            print(obj, flush=True)
            verify(obj, cap, name, table)
            stream.flush()
    pending.replace(out)
