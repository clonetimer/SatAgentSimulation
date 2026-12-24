# 用途：Inspect V4 six-nozzle telemetry from a read-only formation archive. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Inspect V4 six-nozzle telemetry from a read-only formation archive.

Usage: python scripts/audit_v4_pulses.py DATABASE RUN_ID [RUN_ID ...]
Reversals refer to the previous pulse of the same body axis, including
across frame boundaries. Opposing impulse is a diagnostic, not fuel waste.
"""

import argparse
import csv
import json
import math
import sqlite3
import sys
from pathlib import Path


def audit(db, run):
    record = db.execute("SELECT metadata FROM runs WHERE id=?", (run,)).fetchone()
    if record is None:
        raise ValueError(f"找不到归档 {run}")
    meta = json.loads(record[0])
    cfg = meta["config"]
    if cfg["scenario"] != "fleet" or not (cfg.get("switch") or {}).get("pulsed"):
        raise ValueError("需要多星脉冲推进归档")
    for key, spec in zip(meta["members"][1:], cfg["satellites"][1:], strict=True):
        last = {}
        impulse = opposing = 0.0
        count = reverse = frame_reverse = 0
        frames = 0
        for seq, stamp, payload in db.execute(
            "SELECT seq,time_ns,payload FROM telemetry WHERE run=? AND stream=? ORDER BY seq",
            (run, key),
        ):
            state = json.loads(payload)
            t = seq * cfg["step_s"]
            if frames != seq or stamp != t * 10**9 or stamp != state["time_ns"]:
                raise ValueError(f"{key} 帧时钟异常 {seq}")
            frames += 1
            step = 0.0
            for pulse in state["pulses"]:
                count += 1
                q = pulse["impulse_ns"]
                step += q
                start = pulse["open_s"]
                nozzle = pulse["nozzle"]
                if not (
                    0 <= nozzle < 6
                    and q > 0
                    and t - cfg["step_s"] <= start < pulse["stop_s"] <= t + 1e-6
                ):
                    raise ValueError(f"{key} 脉冲异常 {seq}")
                axis = nozzle % 3
                if axis in last:
                    old, opened, when = last[axis]
                    if nozzle != old:
                        frame_reverse += int(t - when <= 60)
                        if start - opened <= 60:
                            reverse += 1
                            opposing += q
                last[axis] = nozzle, start, t
            impulse += step
            used = impulse / (9.80665 * spec["isp_s"])
            for value, expected in [
                (step, state["step_impulse_ns"]),
                (impulse, state["impulse_ns"]),
                (spec["propellant_kg"] - used, state["propellant_kg"]),
            ]:
                if not math.isclose(value, expected, abs_tol=1e-7):
                    raise ValueError(f"{key} 冲量或余量不一致 {seq}")
        if frames != meta["frame_count"]:
            raise ValueError(f"{key} 帧数异常")
        yield [run, key, frames, count, reverse, frame_reverse, impulse, opposing, used]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("runs", nargs="+")
    args = parser.parse_args()
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(
        [
            "归档",
            "从星",
            "帧数",
            "点火",
            "按开启时刻60秒内反向",
            "按帧60秒内反向",
            "总冲量(N·s)",
            "反向脉冲冲量(N·s)",
            "消耗(kg)",
        ]
    )
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        for run in args.runs:
            out.writerows(audit(db, run))


if __name__ == "__main__":
    main()
