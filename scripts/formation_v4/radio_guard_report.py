# 用途：Compare matched seven-day outages using independently audited telemetry. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Compare matched seven-day outages using independently audited telemetry."""

from pathlib import Path
import sys
import csv
import json
import re


def report(root, old):
    with (
        (root / "comparison.csv").open("w", encoding="utf-8-sig", newline="") as file,
        (root / "outages.csv").open("w", encoding="utf-8-sig", newline="") as timeline,
    ):
        data = csv.writer(file)
        details = csv.writer(timeline)
        data.writerow(
            "时长s 方案 失联期主从1预测峰值mm 失联期主从2预测峰值mm 失联期从星间预测峰值mm 七天主从1跟踪峰值mm 七天主从2跟踪峰值mm 七天从星间跟踪峰值mm 首次超限s 降级s 恢复过渡s 精密保持s 实际起推次数 总冲量Ns 从星1耗油kg 从星2耗油kg 合计耗油kg 最低SOC% 保护帧 失联期最大位置不确定度mm 失联期跟踪峰值mm 恢复40秒峰值mm 归档 回放".split()
        )
        details.writerow(
            "时长s 方案 帧 时间s 基线 通信状态 测量帧 龄期s 跟踪误差mm 预测位置误差mm 控制状态 不确定度mm 预留mm".split()
        )
        for span in (470, 600, 900, 1800):
            case = f"s{span}"
            base = json.loads((old / (case + ".json")).read_text())
            sources = []
            for new in (False, True):
                p = root / (case if new else "old" + case)

                def read(ext):
                    return p.with_suffix(ext).read_text(encoding="utf-8-sig").strip()

                def rows(ext):
                    return list(csv.reader(read(ext).splitlines()))[1:]

                meta = json.loads(read(".json")) if new else base
                assert read(".ok") == meta["id"] and meta["frame_count"] == 302401
                if new:
                    assert meta["config"]["triangle_nav"]["links"].pop("resilient")
                    for key in set(base) - {"id", "created"}:
                        assert meta[key] == base[key], key
                logs = rows(".links.csv")
                start = 259200
                end = start + span
                sources.append([r[:6] for r in logs if int(r[1]) <= end + 40])
                label = "自主降级" if new else "原策略"
                modes = {
                    "degraded": "降级保持",
                    "recovering": "恢复过渡",
                    "normal": "精密保持",
                }
                for r in logs:
                    details.writerow(
                        [
                            span,
                            label,
                            *r[:8],
                            *([modes[r[8]], *r[9:]] if new else ["原策略", "", ""]),
                        ]
                    )
                lost = [r for r in logs if start <= int(r[1]) < end]
                assert len(lost) == 3 * span // 2 and all(r[3] == "中断" for r in lost)
                pred = [
                    max(float(r[7]) for r in lost if r[2] == k)
                    for k in ("主从1", "主从2", "从星间")
                ]
                during = max(float(r[6]) for r in lost)
                after = max(float(r[6]) for r in logs if end <= int(r[1]) <= end + 40)
                sigma = max(float(r[9]) for r in lost) if new else ""
                audit = read(".audit")
                peaks = [
                    1000 * float(x) for x in re.findall(r"^\d peak (\S+)", audit, re.M)
                ]
                first = min(
                    [int(x) for x in re.findall(r"first over \[ *(\d+)\]", audit)],
                    default="",
                )
                assert len(peaks) == 3 and bool(first) == (max(peaks) > 30)
                transitions = (
                    [r for r in rows(".modes.csv") if start <= int(r[1]) <= end + 300]
                    if new
                    else []
                )
                times = [
                    next((r[1] for r in transitions if r[2] == k), "") for k in modes
                ]
                a = rows(".csv")
                assert len(a) == 324 and all(r[0] == meta["id"] for r in a)
                fuel = [2 - float(r[20]) for r in a if r[20] and int(r[6]) == 604800]
                impulses = sum(float(r[-1]) for r in a)
                assert (
                    len(fuel) == 2 and abs(sum(fuel) - impulses / 220 / 9.80665) < 1e-8
                )
                pulses = sum(sum(map(int, r[35:41])) for r in a)
                soc = min(float(r[10]) for r in a)
                trips = sum(int(float(r[19])) for r in a)
                data.writerow(
                    [
                        span,
                        label,
                        *pred,
                        *peaks,
                        first,
                        *times,
                        pulses,
                        impulses,
                        *fuel,
                        sum(fuel),
                        soc,
                        trips,
                        sigma,
                        during,
                        after,
                        meta["id"],
                        "http://127.0.0.1:8024/assets/workbench-v4.html#" + meta["id"],
                    ]
                )
                print(
                    span,
                    label,
                    [
                        round(x, 4)
                        for x in [max(pred), *peaks, sum(fuel), soc, during, after]
                    ],
                    first,
                    times,
                    trips,
                    len(transitions),
                )
            assert sources[0] == sources[1]


if __name__ == "__main__":
    report(Path(sys.argv[1]), Path(sys.argv[2]))
