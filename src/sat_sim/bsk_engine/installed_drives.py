"""Per-drive event targeting shared by the native attitude control graphs."""
from __future__ import annotations

import math

CMG_EFFECTS = {"adcs_cmg_gimbal_stuck": "fault", "adcs_cmg_rate_loss": "degradation"}
BAR_EFFECTS = {"adcs_mtb_coil_open": "fault", "adcs_mtb_coil_short": "fault",
               "adcs_mtb_capacity_loss": "degradation"}
DRIVE_EFFECTS = {**CMG_EFFECTS, **BAR_EFFECTS}


def validate_drive_event(event, values):
    if event.effect not in DRIVE_EFFECTS:
        return
    primary = values.get("active_attitude_actuator", "wheels")
    if event.effect in CMG_EFFECTS:
        name, count = "控制力矩陀螺", 4
        installed = primary == "cmg_pyramid" or values.get("adcs_actuator_installation") == "wheels_and_cmg"
    else:
        name, count = "磁棒", 3
        installed = primary == "magnetic_bars" or values.get("magnetic_unloading_installed", False)
    if not installed:
        raise ValueError(f"当前未装机{name}")
    unit = event.parameters.get("unit")
    if type(unit) is not int or not 1 <= unit <= count:
        raise ValueError(f"{name}编号须为 1 至 {count} 的整数")
    if event.category != DRIVE_EFFECTS[event.effect]:
        raise ValueError("执行机构事件类别与所选作用不符")
    if event.effect not in ("adcs_cmg_gimbal_stuck", "adcs_mtb_coil_open"):
        ratio = event.parameters.get("remaining_ratio")
        if type(ratio) not in (float, int) or not math.isfinite(ratio) or not 0. <= ratio <= 1.:
            raise ValueError("剩余能力比例须在 0 至 1 之间")


def drive_ratios(events, nanos, count):
    ratios = [1.] * count
    for event in events:
        if event.active_at(nanos / 1e9):
            index = event.parameters["unit"] - 1
            ratio = (0. if event.effect in ("adcs_cmg_gimbal_stuck", "adcs_mtb_coil_open")
                     else event.parameters["remaining_ratio"])
            ratios[index] = min(ratios[index], ratio)
    return ratios
