# 用途：Aggregate audit_day outputs for isolated radio sweeps around trial 22. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Aggregate audit_day outputs for isolated radio sweeps around trial 22."""

import csv
import json
import re
import sys
from pathlib import Path


def summarize(folder, baseline):
    def read(path, extension):
        return path.with_suffix(extension).read_text(encoding="utf-8-sig").strip()

    def cases():
        yield "基准", baseline
        for p in sorted(
            folder.glob("*.ok"), key=lambda f: (f.stem[0], int(f.stem[1:]))
        ):
            yield {"d": "延迟", "s": "中断", "l": "丢帧率"}[p.stem[0]], p

    ref = json.loads(read(baseline, ".meta"))["config"]
    ref_links = ref["triangle_nav"].pop("links")
    assert ref_links == dict(
        delay_1_s=8,
        delay_2_s=10,
        delay_12_s=8,
        seed=643868640,
        start_s=259200,
        duration_s=300,
        link="all",
        loss_pct=20,
    )

    with (
        (folder / "limits.csv").open("w", encoding="utf-8-sig", newline="") as out,
        (folder / "cycles.csv").open("w", encoding="utf-8-sig", newline="") as cycles,
    ):
        summary = csv.writer(out)
        energy = csv.writer(cycles)
        summary.writerow(
            "试验 参数项 主从1延迟s 主从2延迟s 从星间延迟s 丢帧率% 中断s 主从1峰值mm 主从2峰值mm 从星间峰值mm 首次超限s 中断峰值mm 恢复后40秒峰值mm 最低SOC% 低电保护帧 起推次数 总冲量Ns 合计耗油kg 验收 归档 回放".split()
        )
        for label, p in cases():
            m = json.loads(read(p, ".meta"))
            assert m == json.loads(read(p, ".json"))
            assert (
                m["id"] == read(p, ".ok")
                and m["frame_count"] == 302401
                and m["gravity"] == "earth_j2"
            )
            c = m["config"]["triangle_nav"].pop("links")
            assert m["config"] == ref
            expected = ref_links.copy()
            if p != baseline:
                value = int(p.stem[1:])
                if label == "延迟":
                    expected.update(
                        delay_1_s=value, delay_2_s=value + 2, delay_12_s=value
                    )
                if label == "中断":
                    expected.update(duration_s=value)
                if label == "丢帧率":
                    expected.update(loss_pct=value)
            assert expected == c
            a = read(p, ".audit")
            peaks = [float(x) * 1000 for x in re.findall(r"^\d peak (\S+)", a, re.M)]
            first = min(
                (int(x) for x in re.findall(r"first over \[ *(\d+)\]", a)), default=""
            )
            assert len(peaks) == 3 and bool(first) == (max(peaks) > 30)
            rows = list(csv.reader(read(p, ".csv").splitlines()))
            if p == baseline:
                energy.writerow(["试验", *rows[0]])
            rows = rows[1:]
            assert len(rows) == 324 and all(r[0] == m["id"] for r in rows)
            energy.writerows([p.stem, *r] for r in rows)
            impulse = sum(float(r[-1]) for r in rows)
            fuel = sum(2 - float(r[20]) for r in rows if r[20] and int(r[6]) == 604800)
            assert abs(impulse / 220 / 9.80665 - fuel) < 1e-8
            trip = sum(int(float(r[19])) for r in rows)
            soc = min(float(r[10]) for r in rows)
            pulses = sum(sum(map(int, r[35:41])) for r in rows)
            window = list(csv.reader(read(p, ".links.csv").splitlines()))[1:]
            start = c["start_s"]
            end = start + c["duration_s"]
            assert sum(r[3] == "中断" for r in window) == 3 * c["duration_s"] // 2
            during = max(float(r[6]) for r in window if start <= int(r[1]) < end)
            after = max(float(r[6]) for r in window if int(r[1]) >= end)
            ok = not first and not trip and fuel <= 1.2
            print(p.stem, round(max(peaks), 4), first, round(fuel, 5), trip)
            summary.writerow(
                [
                    p.stem,
                    label,
                    c["delay_1_s"],
                    c["delay_2_s"],
                    c["delay_12_s"],
                    c["loss_pct"],
                    c["duration_s"],
                    *peaks,
                    first,
                    during,
                    after,
                    soc,
                    trip,
                    pulses,
                    impulse,
                    fuel,
                    "通过" if ok else "未通过",
                    m["id"],
                    "http://127.0.0.1:8024/assets/workbench-v4.html#" + m["id"],
                ]
            )


if __name__ == "__main__":
    summarize(Path(sys.argv[1]), Path(sys.argv[2]))
