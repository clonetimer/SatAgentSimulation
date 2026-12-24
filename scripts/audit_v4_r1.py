# 用途：Replay individual E decisions against the R0 archive, not a continuous run. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Replay individual E decisions against the R0 archive, not a continuous run."""

from pathlib import Path
import numpy as np
import csv
from sat_sim.formation.safe_hold import supervise
from sat_sim.formation.geometry import coast, lengths
from sat_sim.formation.dynamics import body_matrix

if __package__:
    from .audit_v4_r0 import CACHE, extract, START, END, BASE
else:
    from audit_v4_r0 import CACHE, extract, START, END, BASE

if not CACHE.exists():
    extract()
x = np.load(CACHE)["x"]
out = Path("docs/engineering/formation-v4/r1")
out.mkdir(exist_ok=True)
with (out / "replay.csv").open("w", newline="") as f:
    w = csv.writer(f)
    w.writerow(
        ["t", "mode", "before_pct", "after_pct", "impulse2", "impulse3", "impulse4"]
    )
    for t in range(START, END, 480):
        k = (t - BASE) // 5
        s = x[k]
        r = s[:, :3]
        v = s[:, 3:6]
        rot = np.array([body_matrix(m) for m in s[1:, 6:9]])
        mass = s[1:, 9]
        fuel = s[1:, 10]
        diag = {}
        dv, _, _ = supervise(
            r,
            v,
            coast(r, v, 190)[0],
            lengths("ring", 1000),
            0.05,
            mass,
            2 - fuel,
            np.full(3, 220.0),
            np.full(3, 0.2),
            rot,
            fuel,
            1000 * (2 - fuel) - 1000 * (2 - x[k - 120960, 1:, 10]),
            diag,
            "ring",
        )
        assert np.all(
            1000 * (2 - fuel)
            - 1000 * (2 - x[k - 120960, 1:, 10])
            + np.abs(np.einsum("sji,sj->si", rot, dv[1:] * mass[:, None])).sum(axis=1)
            / (9.80665 * 0.22)
            <= 38.32000001
        )
        q = np.einsum("sji,sj->si", rot, dv[1:] * mass[:, None])
        w.writerow(
            [
                t,
                diag["guard_mode"],
                diag.get("before_pct"),
                diag.get("after_pct", diag.get("before_pct")),
                *abs(q).sum(1),
            ]
        )
        if t % 86400 == 0 or t in (5022240, 5022720):
            print(t, diag["guard_mode"], diag.get("after_pct"), q[2], flush=True)
            f.flush()
