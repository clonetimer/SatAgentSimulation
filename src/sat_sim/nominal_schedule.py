"""Validate time-tagged operator commands against the native integration clock."""
import math


def schedule_rows(values, key, duration, step):
    rows = values.get(key, [])
    if not isinstance(rows, (list, tuple)):
        raise ValueError(f"{key} 须为行列表")
    count = values.get("propulsion_thruster_count", 2)
    if key == "pulse_schedule" and (type(count) is not int or count not in (1, 2)):
        raise ValueError("推力器数量须为 1 或 2")
    previous = -1.
    ends = [0.] * count if key == "pulse_schedule" else []
    result = []
    for number, row in enumerate(rows, 1):
        def invalid(reason):
            raise ValueError(f"{key} 第 {number} 行：{reason}")
        if not isinstance(row, (list, tuple)) or len(row) != (1 + count if key == "pulse_schedule" else 2):
            invalid("列数与当前配置不符")
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in row):
            invalid("请填写有限数值")
        t, *commands = row
        if not 0 <= t < duration or t <= previous:
            invalid("时间须递增，并处于仿真时段内")
        if step <= 0 or not math.isclose(t / step, round(t / step), abs_tol=1e-8, rel_tol=0):
            invalid("开始时间须落在积分步上")
        if key == "pulse_schedule":
            if not any(commands) or any(x < 0 or t+x > duration+1e-9 for x in commands):
                invalid("至少一台点火，且脉冲须在仿真结束前完成")
            for i, width in enumerate(commands):
                if width:
                    if t < ends[i]-1e-9:
                        invalid(f"{i+1} 号推力器脉冲重叠")
                    ends[i] = t + width
        elif commands[0] not in (0, 1, 2, 3):
            invalid("未知任务模式")
        previous = t
        result.append(tuple(row))
    return tuple(result)
