# 用途：Check P1 archives. Pass SQLite path and two run IDs (meanOEFeedback, V4). 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Check P1 archives. Pass SQLite path and two run IDs (meanOEFeedback, V4)."""

import sys
import sqlite3
import json
from pathlib import Path
import numpy as np
from Basilisk.architecture import astroConstants as ac
from Basilisk.utilities import orbitalMotion as om


def mean(r, v):
    osc = om.rv2elem(ac.MU_EARTH * 1e9, r, v)
    m = om.ClassicElements()
    om.clMeanOscMap(ac.REQ_EARTH * 1000, ac.J2_EARTH, osc, m, -1)
    w = m.Omega + m.omega
    E = om.f2E(m.f, m.e)
    return np.array(
        [
            m.a,
            m.e * np.sin(w),
            m.e * np.cos(w),
            np.tan(m.i / 2) * np.sin(m.Omega),
            np.tan(m.i / 2) * np.cos(m.Omega),
            w + E - m.e * np.sin(E),
        ]
    )


db = sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)
initial = None
for key, ctrl in zip(sys.argv[2:], ["official", "v4"], strict=True):
    meta = json.loads(
        db.execute("select metadata from runs where id=?", (key,)).fetchone()[0]
    )
    assert meta["config"]["controller"] == ctrl and meta["gravity"] == "earth_j2"
    streams = [
        db.execute(
            "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
            (key, s),
        )
        for s in ("chief", "deputy", "relative")
    ]
    fuel = 0.0
    data = []
    for i, rows in enumerate(zip(*streams, strict=True)):
        assert all(x[:2] == (i, i * 2000000000) for x in rows)
        a, b, h = [json.loads(x[-1]) for x in rows]
        if i == 0:
            if initial is None:
                initial = (a, b)
            assert initial == (a, b)
        rv = [np.array(s[k]) for s in (a, b) for k in ("r_n_m", "v_n_m_s")]
        pos, vel = om.rv2hill(*rv)
        d = mean(*rv[2:]) - mean(*rv[:2])
        d[5] = (np.degrees(d[5]) + 180.1) % 360 - 180
        request = np.array(h["request_n"])
        force = request / max(1.0, np.linalg.norm(request))
        t = np.linalg.norm(force)
        fuel += 2 * t / (220 * 9.80665)
        err = np.linalg.norm(pos - h["target_rtn_m"])
        residual = np.r_[
            pos - h["r_rtn_m"],
            vel - h["v_rtn_m_s"],
            d - h["mean_error_m_pq_deg"],
            force - b["force_n"],
            t - h["thrust_n"],
            fuel - h["fuel_used_kg"],
            err - h["error_m"],
        ]
        assert np.max(abs(residual)) < 1e-8, (i, residual)
        data.append([*d, err, t, fuel, *pos, *vel, np.max(abs(residual))])
    assert len(data) == 6001
    z = np.array(data)
    print(
        ctrl,
        "end",
        z[-1],
        "peak",
        z[:, 6:8].max(0),
        "rms",
        np.sqrt(np.mean(z[:, [0, 5, 6, 7]] ** 2, 0)),
        "max residual",
        z[:, -1].max(),
    )
