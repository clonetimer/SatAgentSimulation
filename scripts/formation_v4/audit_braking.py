# 用途：Read-only check of V4 attitude runs. Pass DB and run IDs from 8024. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Read-only check of V4 attitude runs. Pass DB and run IDs from 8024."""

import json
from pathlib import Path
import sqlite3
import sys

import numpy as np
from scipy.spatial.transform import Rotation


def norm(v):
    return np.linalg.norm(v, axis=-1)


def stream(db, key, role, n):
    rows = db.execute(
        "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
        (key, role),
    )
    data = []
    for i, (seq, t, payload) in enumerate(rows):
        x = json.loads(payload)
        assert seq == i and t == x["time_ns"] == i * 100000000
        data.append(x)
    assert len(data) == n
    return {k: np.asarray([x[k] for x in data]) for k in data[0]}


def audit(db, key, ref):
    meta = json.loads(
        db.execute("select metadata from runs where id=?", (key,)).fetchone()[0]
    )
    cfg = meta["config"]
    assert cfg["matched"] and cfg["step_s"] == 0.1
    n = int(cfg["duration_s"] * 10) + 1
    case = cfg["scenario"]
    point = case == "pointing"
    a, b = (stream(db, key, role, n) for role in ["chief", "deputy"])
    for name, x in (("chief", a), ("deputy", b)):
        for col in ["r_n_m", "v_n_m_s", "omega_bn_b_rad_s", "sigma_bn"]:
            values = x[col] if col in ("r_n_m", "v_n_m_s") else x[col][0]
            baseline = ref.setdefault((case, name, col), values)
            np.testing.assert_array_equal(values[0], baseline[0])
            delta = norm(values - baseline).max()
            print(name, col, "max delta", delta)
            assert delta < 1e-8
        if point and name == "chief":
            assert not x["applied_nm"].any()
            continue
        omega = x["omega_bn_b_rad_s"]
        orient = Rotation.from_mrp(x["sigma_bn"])
        # Check each adjacent pair against integrated body rate, including MRP shadow flips.
        diff = (orient[:-1].inv() * orient[1:]).as_rotvec() / 0.1
        rate_gap = norm(diff - (omega[:-1] + omega[1:]) / 2).max()
        assert rate_gap < 1e-7, rate_gap
        raw = x["raw_command_nm"]
        cmd = raw / np.maximum(1, norm(raw)[:, None] / 0.06)
        assert norm(cmd - x["command_nm"]).max() < 1e-10
        if point:
            dr = a["r_n_m"] - b["r_n_m"]
            dv = a["v_n_m_s"] - b["v_n_m_s"]
            los = dr / norm(dr)[:, None]
            axis = orient.apply(np.array([1.0, 2.0, 3.0]) / np.sqrt(14))
            err = 2 * np.arctan2(norm(axis - los), norm(axis + los))
            los_dot = (dv - los * (dv * los).sum(1)[:, None]) / norm(dr)[:, None]
            residual = norm(np.cross(orient.apply(omega), los) - los_dot)
            applied = cmd
        else:
            err = (Rotation.from_mrp([0.2, 0.4, 0.6]).inv() * orient).magnitude()
            residual = norm(omega)
            az = np.deg2rad([45, 135, 225, 315])
            el = np.radians(40)
            axes = np.stack(
                [
                    np.cos(az) * np.cos(el),
                    np.sin(az) * np.cos(el),
                    np.full(4, np.sin(el)),
                ]
            )
            applied = -np.clip(-cmd @ np.linalg.pinv(axes).T, -0.2, 0.2) @ axes.T
        err = np.degrees(err)
        residual = np.degrees(residual)
        gap = abs(err - x["pointing_deg"]).max()
        assert gap < 3e-6, gap
        assert abs(residual - x["rate_error_deg_s"]).max() < 1e-9
        actual = norm(x["applied_nm"])
        torque_gap = norm(applied[:-1] - x["applied_nm"][1:]).max()
        assert actual[0] == 0 and actual.max() <= 0.060000001 and torque_gap < 1e-10
        start = np.flatnonzero(np.r_[True, (err > 1) | (residual > 0.01)])[-1]
        settled = start / 10 if n - 1 - start >= 300 else None
        print(
            key,
            case,
            cfg["controller"],
            name,
            "settled",
            settled,
            "saturated_s",
            round(sum(actual >= 0.06 - 1e-9) / 10, 1),
            "peak_raw",
            norm(raw).max(),
        )
        for i in [6000, n - 1]:
            print(
                i / 10,
                "err,rate,residual,torque",
                *(
                    f"{val:.8g}"
                    for val in (
                        err[i],
                        np.degrees(norm(omega[i])),
                        residual[i],
                        actual[i],
                    )
                ),
            )
        print("gaps", gap, rate_gap, torque_gap)


if __name__ == "__main__":
    reference = {}
    with sqlite3.connect(
        Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True
    ) as conn:
        for run in sys.argv[2:]:
            audit(conn, run, reference)
