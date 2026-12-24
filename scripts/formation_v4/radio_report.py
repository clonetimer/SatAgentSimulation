# 用途：Summarize audit_day.py reports named 00..29, with .meta and .ok sidecars. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Summarize audit_day.py reports named 00..29, with .meta and .ok sidecars."""

import csv
import json
import re
import sys
from pathlib import Path
from contextlib import ExitStack


def summarize(root):
    reference = None
    groups = [[], [], []]
    seeds = set()
    with ExitStack() as stack:

        def table(name):
            return csv.writer(
                stack.enter_context(
                    (root / name).open("w", encoding="utf-8-sig", newline="")
                )
            )

        summary = table("通信试验.csv")
        energy = table("逐圈能源.csv")
        links = table("通信明细.csv")
        summary.writerow(
            "编号 档次 种子 延迟s 丢帧率% 中断链路 开始s 持续s 主从1峰值mm 主从2峰值mm 从星间峰值mm 中断峰值mm 恢复40秒峰值mm 修正脉冲 累计冲量Ns 耗油kg 最低SOC% 低电保护帧 从1完整圈净储能Wh 从2完整圈净储能Wh 通过 归档 回放".split()
        )
        for i in range(30):
            prefix = root / f"{i:02}"
            if not prefix.with_suffix(".ok").exists():
                continue

            def read(ext):
                return prefix.with_suffix(ext).read_text(encoding="utf-8-sig")

            m = json.loads(read(".meta"))
            rid = m["id"]
            assert (
                read(".ok") == rid
                and m["frame_count"] == 302401
                and m["gravity"] == "earth_j2"
            )
            cfg = m["config"]
            c = cfg["triangle_nav"].pop("links")
            if reference is None:
                reference = cfg
            assert cfg == reference and c["seed"] not in seeds
            seeds.add(c["seed"])
            level = i // 10
            d, loss_pct, span = [(2, 5, 60), (4, 10, 120), (8, 20, 300)][level]
            start = c["start_s"]
            assert [
                c[k]
                for k in (
                    "delay_1_s",
                    "delay_2_s",
                    "delay_12_s",
                    "loss_pct",
                    "duration_s",
                )
            ] == [d, d + 2, d, loss_pct, span]
            end = start + span
            key = c["link"]
            assert start == [259200, 260700, 262400, 263450, 264610][i % 10 // 2]
            assert key == (
                "all"
                if i % 2
                else [
                    "chief-deputy",
                    "chief-third",
                    "deputy-third",
                    "chief-deputy",
                    "chief-third",
                ][i % 10 // 2]
            )

            def rows(ext):
                return list(csv.reader(read(ext).splitlines()))

            a = rows(".csv")
            b = rows(".links.csv")
            if len(seeds) == 1:
                energy.writerow(["编号", *a[0]])
                links.writerow(["编号", "归档", *b[0]])
            energy.writerows([i + 1, *r] for r in a[1:])
            links.writerows([i + 1, rid, *r] for r in b[1:])
            b = b[1:]
            assert sum(r[3] == "中断" for r in b) == span // 2 * (
                3 if key == "all" else 1
            )
            down = max(float(r[6]) for r in b if start <= int(r[1]) < end)
            after = max(float(r[6]) for r in b if int(r[1]) >= end)
            peaks = [
                float(v) * 1000
                for v in re.findall(r"^\d peak (\S+)", read(".audit"), re.M)
            ]
            assert len(peaks) == 3
            a = a[1:]
            assert len(a) == 324 and all(r[0] == rid for r in a)
            sats = [[r for r in a if r[4] == s] for s in ("从星 1", "从星 2")]
            net = [sum(float(r[9]) for r in sat[1:-1]) for sat in sats]
            fuel = sum(2 - float(sat[-1][20]) for sat in sats)
            impulse = sum(float(r[-1]) for r in a)
            assert abs(impulse / 220 / 9.80665 - fuel) < 1e-8
            bursts = sum(sum(map(int, r[35:41])) for r in a)
            soc = min(float(r[10]) for r in a)
            trip = sum(int(float(r[19])) for r in a)
            ok = max(peaks) <= 30 and fuel <= 1.2 and not trip
            summary.writerow(
                [
                    i + 1,
                    level + 1,
                    c["seed"],
                    f"{d}/{d + 2}/{d} s",
                    loss_pct,
                    {
                        "chief-deputy": "主从1",
                        "chief-third": "主从2",
                        "deputy-third": "从星间",
                        "all": "全部",
                    }[key],
                    start,
                    span,
                    *peaks,
                    down,
                    after,
                    bursts,
                    impulse,
                    fuel,
                    soc,
                    trip,
                    *net,
                    "是" if ok else "否",
                    rid,
                    "http://127.0.0.1:8024/assets/workbench-v4.html#" + rid,
                ]
            )
            groups[level].append(
                [*peaks, down, after, bursts, fuel, soc, trip, *net, int(ok)]
            )
            if not ok:
                print("failed", i + 1, peaks, down, after, fuel, trip)
    for g in groups:
        if g:
            print(len(g), [(round(min(x), 6), round(max(x), 6)) for x in zip(*g)])


if __name__ == "__main__":
    summarize(Path(sys.argv[1]))
