# 用途：Replay the four P0 archives. Arguments: SQLite path and optional official .npz directory. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Replay the four P0 archives. Arguments: SQLite path and optional official .npz directory."""

import sqlite3
import sys
import json
import csv
from pathlib import Path
import numpy as np
from Basilisk.utilities import orbitalMotion as om, RigidBodyKinematics as rbk

ids = [
    "efd2f4e2dae54e7ea37e35b13f9f2b54",
    "b785d3589d744e01b8161d201bc082d3",
    "dd1ee780d77345e89ba7a2d2fd532169",
    "d299c4f0a007477da15ed13c6697517f",
]
matched = len(sys.argv) > 2 and sys.argv[2] == "--matched"
if matched:
    ids = sys.argv[3:]
    assert len(ids) == 4
db = sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)


def norm(x):
    return np.linalg.norm(x, axis=-1)


def angle(dc):
    return np.degrees(np.arccos(np.clip((dc.trace() - 1) / 2, -1, 1)))


G = np.array(
    [
        rbk.Mi(-np.radians(az), 3) @ rbk.Mi(np.radians(40.0), 2)[:, 0]
        for az in (45, 135, 225, 315)
    ]
).T
prev = {}
summary = []
for j, key in enumerate(ids):
    case = ["basic", "pointing"][j // 2]
    frames = {}
    for stream in ["chief", "deputy", "relative"]:
        seqs = list(
            db.execute(
                "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
                (key, stream),
            )
        )
        assert len(seqs) == 6001 and all(
            i == n and t == 100000000 * i for i, (n, t, _) in enumerate(seqs)
        )
        vals = [json.loads(row[-1]) for row in seqs]
        frames[stream] = {k: np.asarray([v[k] for v in vals]) for k in vals[0]}
    a, b, r = frames.values()
    pos, vel = np.array(
        [
            om.rv2hill(*v)
            for v in zip(a["r_n_m"], a["v_n_m_s"], b["r_n_m"], b["v_n_m_s"])
        ]
    ).transpose(1, 0, 2)
    print(
        case,
        key[:6],
        "Hill",
        norm(pos - r["r_rtn_m"]).max(),
        norm(vel - r["v_rtn_m_s"]).max(),
        "range",
        min(r["range_m"]),
        max(r["range_m"]),
    )
    assert (
        norm(pos - r["r_rtn_m"]).max() < 1e-7
        and norm(vel - r["v_rtn_m_s"]).max() < 1e-8
    )
    for i, c in enumerate((a, b)):
        assert np.array_equal(c["time_ns"], np.arange(6001) * 100000000)
        if j % 2 == 0 and len(sys.argv) > 2 and sys.argv[2] != "--matched":
            ref = np.load(Path(sys.argv[2]) / f"ref{case}.npz")
            ix = i * (1 if j == 2 else 2)
            for field, raw in zip(
                ["r_n_m", "v_n_m_s", "sigma_bn", "omega_bn_b_rad_s"],
                ["r_BN_N", "v_BN_N", "sigma_BN", "omega_BN_B"],
            ):
                np.testing.assert_array_equal(c[field], ref[str(ix) + raw])
                print(field, norm(c[field] - ref[str(ix) + raw]).max(), end=" ")
            if ix or not j:
                np.testing.assert_array_equal(
                    c["command_nm"], ref[str(ix + 1) + "torqueRequestBody"]
                )
                print(
                    "cmd",
                    norm(
                        c["command_nm"] - ref[str(ix + 1) + "torqueRequestBody"]
                    ).max(),
                )
        if case == "pointing" and not i:
            assert not c["applied_nm"].any()
            continue
        if matched:
            raw = c["raw_command_nm"]
            assert norm(c["applied_nm"]).max() < 0.06000001
            np.testing.assert_allclose(
                raw / np.maximum(1, norm(raw)[:, None] / 0.06),
                c["command_nm"],
                atol=1e-10,
            )
        dc = np.array([rbk.MRP2C(x) for x in c["sigma_bn"]])
        if case == "basic":
            err = [angle(x @ rbk.MRP2C(np.array([0.2, 0.4, 0.6])).T) for x in dc]
            applied = -np.clip(-c["command_nm"] @ np.linalg.pinv(G).T, -0.2, 0.2) @ G.T
        else:
            ray = np.einsum("ijk,ik->ij", dc, a["r_n_m"] - b["r_n_m"])
            err = np.degrees(
                np.arccos(
                    np.clip(ray @ [1.0, 2.0, 3.0] / norm(ray) / np.sqrt(14), -1, 1)
                )
            )
            applied = c["command_nm"]
        err_gap = np.max(abs(err - c["pointing_deg"]))
        tq_gap = norm(applied[:-1] - c["applied_nm"][1:]).max()
        assert err_gap < 1e-7 and tq_gap < 1e-10
        summary.append(
            [
                key,
                case,
                "v4" if j % 2 else "official",
                ["chief", "deputy"][i],
                err[0],
                err[-1],
                norm(c["command_nm"]).max(),
                norm(c["applied_nm"]).max(),
                min(r["range_m"]),
                max(r["range_m"]),
                err_gap,
                tq_gap,
            ]
        )
        print(
            i,
            "err",
            err[0],
            err[-1],
            "peak",
            norm(c["command_nm"]).max(),
            norm(c["applied_nm"]).max(),
            "gaps",
            err_gap,
            tq_gap,
        )
    if j % 2:
        for s, x, k in [
            ("chief", a, "r_n_m"),
            ("deputy", b, "r_n_m"),
            ("relative", r, "r_rtn_m"),
            ("relative", r, "v_rtn_m_s"),
        ]:
            assert norm(x[k] - prev[s][k]).max() < 1e-8
        print(
            "diff",
            *[
                norm(x[k] - prev[s][k]).max()
                for s, x, k in [
                    ("chief", a, "r_n_m"),
                    ("deputy", b, "r_n_m"),
                    ("relative", r, "r_rtn_m"),
                    ("relative", r, "v_rtn_m_s"),
                ]
            ],
        )
    else:
        prev = frames

if not matched and len(sys.argv) > 3:
    with open(sys.argv[3], "w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(
            "run scenario controller role initial_deg final_deg peak_command_nm peak_applied_nm min_range_m max_range_m error_check_deg torque_check_nm".split()
        )
        writer.writerows(summary)
