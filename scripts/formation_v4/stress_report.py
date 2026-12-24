# 用途：stress report 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
import csv
import math
from pathlib import Path
from statistics import median
from numpy import random, percentile

root = Path(__file__).resolve().parent
with (root / "stress-120.csv").open() as f:
    rows = list(csv.DictReader(f))
assert len(rows) == len({r["run"] for r in rows}) == 120
old = {
    int(k)
    for seed in (20261222, 20270123)
    for child in random.SeedSequence(seed).spawn(30)
    for k in child.generate_state(2) % 2147483648
}
used = {int(r[k]) for k in ("nav", "jet") for r in rows}
assert not old & used and len(used) == 240
for i, s in enumerate(random.SeedSequence(20270419).spawn(120)):
    r = rows[i]
    assert int(r["sample"]) == i + 1 and tuple(
        int(r[k]) for k in ("nav", "jet")
    ) == tuple(s.generate_state(2) % 2147483648)
    assert int(r["passed"]) == int(
        float(r["max_m"]) <= 500
        and float(r["min_m"]) >= 11850
        and float(r["fuel_kg"]) >= 0.1 - 1e-10
        and r["stable"] == "1"
    )


def values(g, k):
    return [float(r[k]) for r in g if r[k] != ""]


def count(g, k):
    return sum(int(r[k]) for r in g)


def ci(s, n):
    z = 1.959964
    d = 1 + z * z / n
    p = s / n
    m = (p + z * z / (2 * n)) / d
    w = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return f"{max(0, m - w) * 100:.1f}–{min(1, m + w) * 100:.1f}%"


def summary(g, title):
    t = values(g, "catch_s")
    tt = f"{median(t):.0f} / {percentile(t, 95):.0f}" if t else "—"
    return f"|{title}|{max(values(g, 'max_m')):.2f}|{min(values(g, 'min_m')):.2f}|{count(g, 'stable')}/{len(g)}|{tt}|{min(values(g, 'fuel_kg')):.5f}|{count(g, 'passed')}/{len(g)}|{ci(count(g, 'passed'), len(g))}|"


names = ["高度", "导航", "推力器", "联合"]


def label(i):
    return names[i % 4] + " " + str(i // 4 + 1)


out = [
    "# V4 硬约束编队 · 分级扰动试验",
    "",
    "[基准归档](http://127.0.0.1:8024/assets/workbench-v4.html#1ba024ba41ae49078b1014464562629b) · [120 次逐项数据](stress-120.csv) · [原始帧复算](audit_pairs.py)（参数为 formation.sqlite3 路径及 --stress）",
    "",
    "主星 500 km，从星标称 501 km。每次 12000 秒，间隔 2 秒，共 6001 个时刻。固定基准首帧 RTN 目标，根种子 20270419 生成 120 个子序列，每次独立派生导航、推力器种子。控制器、设备标称值及门限保持不变。",
    "",
    "|档位|从星高度偏差 m|测距 / 单轴位置标准差 m|单轴速度标准差 mm/s|推力 / 单横轴偏角标准差|开阀 / 关阀 / 建立标准差 ms|",
    "|---|---:|---:|---:|---|---|",
    "|基准|0|0.05 / 0.10|1|1% / 0.1°|2 / 2 / 4|",
    "|1|±50|0.075 / 0.15|1.5|1.5% / 0.15°|3 / 3 / 6|",
    "|2|±150|0.10 / 0.20|2|2% / 0.2°|4 / 4 / 8|",
    "|3|±300|0.15 / 0.30|3|3% / 0.3°|6 / 6 / 12|",
    "",
    "单项组其余量保持基准。联合组同时施加该档三项扰动。高度组和联合组各档正负方向各 5 次。导航延迟固定 2 秒。未覆盖轨道倾角、相位偏差或更长导航延迟。",
    "",
    "## 结果",
    "",
    "第二次解除低电保护后进入 1 m 并持续至末帧至少 60 秒才计为恢复。没有第二次解除也计入分母。追赶时间仅统计成功样本。全通过还要求最大偏差 ≤ 500 m、最近距离 ≥ 11850 m、末帧余量 ≥ 0.1 kg。极值来自离散归档帧。区间为全通过率的 Wilson 95% 描述区间；总计按本试验配比汇总，不代表在轨概率。",
    "",
    "|试验|最大偏差 m|最小距离 m|恢复|追赶中位 / P95 s|最低余量 kg|全通过|95% 区间|",
    "|---|---:|---:|---:|---:|---:|---:|---:|",
]
out.extend(summary(rows[i * 10 : i * 10 + 10], label(i)) for i in range(12))
out.append(summary(rows, "合计"))
print("\n".join(out[-13:]))
out += [
    "",
    "## 各次归档",
    "",
    "点击样本编号打开本机 8024。预测冲突统计预调整筛选中没有可行候选的规划次数，与采样帧实测越界分开计数。追赶时间空缺表示没有通过稳定恢复判据。",
    "",
    "|样本|试验|高度偏差 m|最大偏差 m @ s|最近距离 m @ s|追赶 s|末帧误差 m|余量 kg|预测冲突次数|追赶回退 s|未达标项|",
    "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
]
for i, r in enumerate(rows):
    why = "、".join(
        k
        for k, v in [
            ("偏差", float(r["max_m"]) > 500),
            ("距离", r["unsafe"] == "1"),
            ("恢复", r["stable"] == "0"),
            ("余量", float(r["fuel_kg"]) < 0.1 - 1e-10),
        ]
        if v
    )
    out.append(
        f"""|[{i + 1}](http://127.0.0.1:8024/assets/workbench-v4.html#{r["run"]})|{label(i // 10)}|{r["offset_m"]}|{float(r["max_m"]):.2f} @ {r["peak_s"]}|{float(r["min_m"]):.2f} @ {r["closest_s"]}|{r["catch_s"] or "—"}|{float(r["final_m"]):.3f}|{float(r["fuel_kg"]):.5f}|{r["conflicts"]}|{r["fallback_s"]}|{why or "无"}|"""
    )
(root / "stress-120.md").write_text("\n".join(out) + "\n", encoding="utf8")
