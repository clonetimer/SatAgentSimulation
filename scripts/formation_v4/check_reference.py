# 用途：Independent seven-day J2 reference check at hourly boundaries. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Independent seven-day J2 reference check at hourly boundaries.

Usage: python check_reference.py DB RUN_ID
Integrate once from epoch zero with Decimal Taylor series, without re-anchoring.
"""

import json
import sqlite3
import sys
from decimal import Decimal as D, getcontext
from pathlib import Path

import numpy as np


def product(a, b, n):
    return sum(a[j] * b[n - j] for j in range(n + 1))


def power(a, b, exponent, n):
    # Compare coefficients of a*b' = exponent*b*a' for b = a**exponent.
    if n == 0:
        return a[0] ** exponent
    return sum(((exponent + 1) * i - n) * a[i] * b[n - i] for i in range(1, n + 1)) / (
        n * a[0]
    )


def advance(r, v, mu, k, dt=60, order=22, *, samples=None):
    # The independent variable is time divided by dt.
    xyz = [[p, w * dt] for p, w in zip(r, v)]
    radius2, z2, inv3, inv5, inv7, scale, vertical = [], [], [], [], [], [], []
    for n in range(order - 1):
        radius2.append(sum(product(a, a, n) for a in xyz))
        z2.append(product(xyz[2], xyz[2], n))
        for series, exp in [(inv3, -1.5), (inv5, -2.5), (inv7, -3.5)]:
            series.append(power(radius2, series, D(exp), n))
        scale.append(inv3[n] + k * (inv5[n] - 5 * product(z2, inv7, n)))
        vertical.append(scale[n] + 2 * k * inv5[n])
        for axis, factor in zip(xyz, [scale, scale, vertical]):
            axis.append(-mu * dt**2 * product(axis, factor, n) / ((n + 1) * (n + 2)))
    if samples is not None:
        # Evaluate the series inside the step only for reporting. No
        # binary64 sample is ever fed back to the Decimal propagation.
        coeff = np.asarray(xyz, dtype=float).T
        u = np.arange(dt) / dt
        samples[:, :3] = np.polynomial.polynomial.polyval(u, coeff).T
        derivative = np.polynomial.polynomial.polyder(coeff, scl=1 / dt)
        samples[:, 3:] = np.polynomial.polynomial.polyval(u, derivative).T
    return [sum(a) for a in xyz], [
        sum(i * x for i, x in enumerate(a)) / dt for a in xyz
    ]


def trajectory(meta, position, velocity, dt=60):
    """Independent inertial reference, every second from t=0 including end."""
    from decimal import localcontext

    with localcontext() as context:
        context.prec = 36
        mu = D(meta["earth_mu_m3_s2"])
        cfg = meta["config"]
        k = D("1.5") * D(cfg["j2_coeff"]) * D(meta["earth_radius_m"]) ** 2
        duration = cfg["duration_s"]
        samples = np.empty((duration + 1, 6))
        r, v = list(map(D, position)), list(map(D, velocity))
        for t in range(0, duration, dt):
            end = min(duration, t + dt)
            r, v = advance(r, v, mu, k, dt=end - t, samples=samples[t:end])
        samples[-1] = r + v
        return samples


def archived(db, run, t):
    def frame(stream):
        return json.loads(
            db.execute(
                "SELECT payload FROM telemetry WHERE run=? AND stream=? AND seq=?",
                (run, stream, t),
            ).fetchone()[0]
        )

    chief = frame("chief")
    pos = np.asarray(chief["r_n_m"])
    z = np.cross(pos, chief["v_n_m_s"])
    z /= np.linalg.norm(z)
    x = pos / np.linalg.norm(pos)
    return pos + np.asarray(frame("relative")["target_rtn_m"]) @ np.stack(
        [x, np.cross(z, x), z]
    )


if __name__ == "__main__":
    getcontext().prec = 36
    path, run = sys.argv[1:]
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=180)
    meta = json.loads(
        db.execute("SELECT metadata FROM runs WHERE id=?", (run,)).fetchone()[0]
    )
    cfg = meta["config"]
    assert cfg["j2"]
    mu = meta["earth_mu_m3_s2"]
    k = D("1.5") * D(cfg["j2_coeff"]) * D(meta["earth_radius_m"]) ** 2
    from audit_reconfig import target

    velocity, position = target(mu, cfg, 0)
    r, v = list(map(D, position)), list(map(D, velocity))
    gaps = []
    r2, v2 = r.copy(), v.copy()
    disagreement = 0.0
    for t in range(0, cfg["duration_s"] + 1, 3600):
        if t:
            for _ in range(60):
                r, v = advance(r, v, D(mu), k)
                for _ in range(2):
                    r2, v2 = advance(r2, v2, D(mu), k, dt=30)
        gap = np.linalg.norm(np.asarray(r, float) - archived(db, run, t))
        gaps.append(gap)
        disagreement = max(disagreement, max(float(abs(a - b)) for a, b in zip(r, r2)))
        if t % 86400 == 0:
            print(t, gap, flush=True)
    print("max hourly gap in m", max(gaps), 3600 * np.argmax(gaps))
    print("max component gap between 30 and 60 s Taylor steps in m", disagreement)
    assert disagreement < 1e-7
    assert max(gaps) < 1e-4
