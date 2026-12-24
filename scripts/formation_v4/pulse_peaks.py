# 用途：pulse peaks 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
import csv
import math
import json
import sqlite3
import sys
from pathlib import Path


def value(p, t):
    for (a, u), (b, v) in zip(p, p[1:]):
        if a <= t <= b and b > a:
            return u + (v - u) * ((t - a) / (b - a))
    return p[-1][1]


def peak(key, path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    result = (0.0, 0.0)
    for (row,) in db.execute(
        "select payload from telemetry where run=? and stream='relative' and seq>0 order by seq",
        (key,),
    ):
        f = json.loads(row)
        a, b = f["valves"]
        p, q = a["profile"], b["profile"]
        x, _, z = a["hardware"]["axis_b"]
        X, _, Z = b["hardware"]["axis_b"]
        for t in {t for t, _ in p + q}:
            u, v = value(p, t), value(q, t)
            result = max(result, (250 * math.hypot(u * z - v * Z, v * X - u * x), t))
    db.close()
    return result


if __name__ == "__main__":
    from concurrent.futures import ProcessPoolExecutor

    root = Path(__file__).parent
    with (root / "paired-30.csv").open() as file:
        rows = list(csv.DictReader(file))
    with ProcessPoolExecutor(max_workers=5) as pool:
        for a, (m, t) in zip(
            rows, pool.map(peak, [a["run"] for a in rows], [sys.argv[1]] * len(rows))
        ):
            a.update(pulse_mNm=m, peak_s=t)
    with (root / "pulse-30.csv").open("w", newline="") as file:
        w = csv.DictWriter(
            file, fieldnames=["run", "pulse_mNm", "peak_s"], extrasaction="ignore"
        )
        w.writeheader()
        w.writerows(rows)
    import numpy as np

    for group in (rows[::2], rows[1::2]):
        print(np.percentile([a["pulse_mNm"] for a in group], [0, 5, 50, 95, 100]))
