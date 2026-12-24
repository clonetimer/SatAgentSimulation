# 用途：Summarize four matched audit_day runs per outage (o, p, g, b). 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Summarize four matched audit_day runs per outage (o, p, g, b)."""

import csv
import json
import re
import sys
from pathlib import Path
from contextlib import ExitStack


def report(root):
    names = ["原策略", "仅改进预测器", "仅自主降级", "联合策略"]
    with ExitStack() as stack:

        def writer(name, header):
            file = stack.enter_context(
                (root / name).open("w", encoding="utf-8-sig", newline="")
            )
            out = csv.writer(file)
            out.writerow(header.split())
            return out

        summary = writer(
            "summary.csv",
            "失联s 策略 主从1预测峰值mm 主从2预测峰值mm 从星间预测峰值mm 失联期预测峰值mm 失联期跟踪峰值mm 恢复180秒跟踪峰值mm 主从1全期峰值mm 主从2全期峰值mm 从星间全期峰值mm 600s起跟踪峰值mm 首次超限s 从1耗油kg 从2耗油kg 七天耗油kg 最低SOC% 保护帧 起推次数 降级s 恢复过渡s 恢复精密保持s 归档 回放",
        )
        effects = writer(
            "effects.csv",
            "失联s 指标 原策略 仅预测 仅降级 联合 原策略减仅预测 原策略减仅降级 仅预测减联合 仅降级减联合 交互增益 平均预测贡献 平均降级贡献",
        )
        timeline = writer(
            "timeline.csv",
            "失联s 策略 帧 时间s 基线 链路状态 数据来源帧 数据龄期s 跟踪误差mm 预测误差mm 状态 风险估计mm 预留mm",
        )
        reference = None
        for span in (470, 600, 900, 1800):
            results = []
            for letter, name in zip("opgb", names):
                prefix = root / f"{letter}{span}"

                def read(suffix):
                    return (
                        prefix.with_suffix(suffix)
                        .read_text(encoding="utf-8-sig")
                        .strip()
                    )

                def rows(suffix):
                    return list(csv.reader(read(suffix).splitlines()))[1:]

                meta = json.loads(read(".meta"))
                rid = meta.pop("id")
                assert rid == read(".ok") and meta["frame_count"] == 302401
                meta.pop("created")
                links = meta["config"]["triangle_nav"]["links"]
                assert links.pop("duration_s") == span
                guard = links.pop("resilient", False)
                assert guard == (letter in "gb")
                assert links.pop("improved_predictor", guard) == (letter in "pb")
                if reference is None:
                    reference = meta
                assert meta == reference
                start = links["start_s"]
                stop = start + span
                r = rows(".links.csv")
                if letter == "o":
                    events = [a[:6] for a in r]
                assert events == [a[:6] for a in r]
                for a in r:
                    state = (
                        {
                            "normal": "精密保持",
                            "degraded": "降级",
                            "recovering": "恢复过渡",
                        }[a[8]]
                        if guard
                        else "未启用降级"
                    )
                    timeline.writerow(
                        [span, name, *a[:8], state, *(a[9:] if guard else ["", ""])]
                    )
                lost = [a for a in r if start <= int(a[1]) < stop]
                assert len(lost) == 3 * span // 2 and all(a[3] == "中断" for a in lost)
                prediction = [
                    max(float(x[7]) for x in lost if x[2] == k)
                    for k in ("主从1", "主从2", "从星间")
                ]
                during = max(float(x[6]) for x in lost)
                after = max(float(x[6]) for x in r if int(x[1]) >= stop)
                log = read(".audit")
                peaks = [
                    float(x) * 1000 for x in re.findall(r"^\d peak (\S+)", log, re.M)
                ]
                first = min(
                    (int(x) for x in re.findall(r"first over \[ *(\d+)\]", log)),
                    default="",
                )
                assert len(peaks) == 3 and bool(first) == (max(peaks) > 30)
                a = rows(".csv")
                assert len(a) == 324 and all(x[0] == rid for x in a)
                fuel = [2 - float(x[20]) for x in a if x[20] and int(x[6]) == 604800]
                assert (
                    len(fuel) == 2
                    and abs(sum(float(x[-1]) for x in a) / 220 / 9.80665 - sum(fuel))
                    < 1e-8
                )
                soc = min(float(x[10]) for x in a)
                trips = sum(int(float(x[19])) for x in a)
                pulses = sum(sum(map(int, x[35:41])) for x in a)
                changes = rows(".modes.csv") if guard else []
                if guard:
                    assert [x[2] for x in changes] == [
                        "degraded",
                        "recovering",
                        "normal",
                    ]
                times = [x[1] for x in changes] if changes else [""] * 3
                summary.writerow(
                    [
                        span,
                        name,
                        *prediction,
                        max(prediction),
                        during,
                        after,
                        *peaks,
                        max(peaks),
                        first,
                        *fuel,
                        sum(fuel),
                        soc,
                        trips,
                        pulses,
                        *times,
                        rid,
                        "http://127.0.0.1:8024/assets/workbench-v4.html#" + rid,
                    ]
                )
                results.append([max(prediction), during, after, max(peaks), sum(fuel)])
                print(span, name, *[round(x, 4) for x in results[-1]], first, trips)
            for metric, (o, p, g, b) in zip(
                (
                    "预测峰值mm",
                    "中断跟踪峰值mm",
                    "恢复跟踪峰值mm",
                    "全期跟踪峰值mm",
                    "耗油kg",
                ),
                zip(*results),
            ):
                effects.writerow(
                    [
                        span,
                        metric,
                        o,
                        p,
                        g,
                        b,
                        o - p,
                        o - g,
                        p - b,
                        g - b,
                        p + g - o - b,
                        (o - p + g - b) / 2,
                        (o - g + p - b) / 2,
                    ]
                )


if __name__ == "__main__":
    report(Path(sys.argv[1]))
