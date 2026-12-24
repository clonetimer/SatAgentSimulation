# 用途：Independent checks of the V4 natural flight archive, in SI units. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Independent checks of the V4 natural flight archive, in SI units."""

import argparse
import csv
import json
import sqlite3
from contextlib import closing
from itertools import combinations
from pathlib import Path

import numpy as np
from scipy.interpolate import CubicSpline, CubicHermiteSpline


def norm(x):
    return np.linalg.norm(x, axis=-1)


def unit(x):
    return x / norm(x)[..., None]


def orbital(r, v, mu):
    """Osculating elements, using mean latitude and e projections near e=0."""
    h = unit(np.cross(r, v))
    node = np.unwrap(np.arctan2(h[:, 0], -h[:, 1]))
    inc = np.arccos(h[:, 2])
    p = np.column_stack([np.cos(node), np.sin(node), np.zeros(len(r))])
    q = np.cross(h, p)
    a = 1 / (2 / norm(r) - norm(v) ** 2 / mu)
    ev = np.cross(v, np.cross(r, v)) / mu - unit(r)
    ex = (ev * p).sum(1)
    ey = (ev * q).sum(1)
    w = np.arctan2(ey, ex)
    f = np.arctan2((q * r).sum(1), (p * r).sum(1)) - w
    e = norm(ev)
    E = np.arctan2(np.sqrt(1 - e * e) * np.sin(f), e + np.cos(f))
    mean = np.unwrap(w + E - e * np.sin(E))
    return np.column_stack([a, ex, ey, inc, node, mean])


def verify(condition, path, directory, database):
    meta = json.loads(path.read_bytes())
    cfg = meta["config"]
    case = cfg["natural_case"]
    run = meta["id"]
    n = meta["frame_count"]
    step = cfg["step_s"]
    t = np.arange(n) * step
    if (
        case != condition[0]
        or step != 5
        or t[-1] != cfg["duration_s"]
        or cfg["j2"] != (case != "A")
    ):
        raise ValueError("工况或时钟不一致")
    r = np.zeros((4, n, 3))
    v = np.zeros_like(r)
    pos = np.zeros_like(r)
    target = np.zeros_like(r)
    peak = np.zeros(n)
    per_jet = []
    burns = 0
    impulse = 0.0
    with closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        assert (
            json.loads(
                db.execute("select metadata from runs where id=?", (run,)).fetchone()[0]
            )
            == meta
        )

        def rows(stream):
            count = 0
            for seq, stamp, s in db.execute(
                "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
                (run, stream),
            ):
                x = json.loads(s)
                assert seq == count and stamp == int(t[seq]) * 10**9 == x.get(
                    "time_ns", stamp
                )
                count += 1
                yield seq, x
            assert count == n

        for i, key in enumerate(meta["members"]):
            m = cfg["satellites"][i]
            assert (
                m["mass_kg"],
                m["propellant_kg"],
                m["isp_s"],
                m["thrust_limit_n"],
            ) == ([105, 91, 92, 93][i], 2, 220, 0.2)
            before = burns
            total = 0.0
            for j, x in rows(key):
                r[i, j] = x["r_n_m"]
                v[i, j] = x["v_n_m_s"]
                if case != "F" or i == 0:
                    assert (
                        not any(x["force_n"])
                        and x["impulse_ns"] == 0
                        and not x.get("pulses")
                    )
                else:
                    total += sum(z["impulse_ns"] for z in x["pulses"])
                    burns += len(x["pulses"])
                    assert abs(total - x["impulse_ns"]) < 1e-6
                assert abs(x["propellant_kg"] - 2 + total / (220 * 9.80665)) < 1e-7
            per_jet.append((burns - before, total, total / (220 * 9.80665)))
            impulse += total
        for j, x in rows("relative"):
            for i, key in enumerate(meta["members"][1:], 1):
                edge = x["edges"]["chief-" + key]
                pos[i, j] = edge["r_rtn_m"]
                target[i, j] = edge["target_rtn_m"]
                assert abs(edge["range_m"] - np.linalg.norm(r[i, j] - r[0, j])) < 1e-6
                assert (
                    abs(edge["error_m"] - np.linalg.norm(pos[i, j] - target[i, j]))
                    < 1e-6
                )
            peak[j] = x["max_error_m"]
    R = unit(r[0])
    N = unit(np.cross(r[0], v[0]))
    basis = np.stack([R, np.cross(N, R), N], axis=1)
    actual = np.einsum("tij,ktj->kti", basis, r - r[0])
    assert np.max(abs(pos - actual)) < 1e-6
    err = norm(actual - target)
    assert np.max(abs(peak - err.max(axis=0))) < 1e-6
    # Compare at the same argument of latitude even for off-node starts.
    u = np.unwrap(np.arctan2(R[:, 2], basis[:, 1, 2]))
    turns = np.arange(int((u[-1] - u[0]) / (2 * np.pi)) + 1)
    times = CubicSpline(u - u[0], t)(turns * 2 * np.pi)
    assert len(times) > 1
    samples = CubicSpline(t, pos, axis=1)(times)
    closure = norm(samples - samples[:, 0:1]).max(axis=0)
    mu = meta["earth_mu_m3_s2"]
    elems = np.array([orbital(x, y, mu) for x, y in zip(r, v)])
    anchor = CubicSpline(t, elems, axis=1)(times)
    drift = anchor - anchor[:, :1]
    drift -= drift[:1].copy()
    ref = anchor[0, 0, 0]
    longitude = ref * (drift[:, :, 5] + np.cos(anchor[0, 0, 3]) * drift[:, :, 4])
    with (directory / (condition + "-nodes.csv")).open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        out = csv.writer(f)
        out.writerow(
            "圈次 秒 从星 R米 T米 N米 闭合误差米 相对半长轴变化米 相对偏心率X变化 相对偏心率Y变化 相对倾角变化rad 相对升交点赤经变化rad 相对平均纬度幅角变化rad 相对经度漂移米".split()
        )
        for k, when in enumerate(times):
            for i in range(1, 4):
                out.writerow(
                    [
                        k,
                        when,
                        i + 1,
                        *samples[i, k],
                        norm(samples[i, k] - samples[i, 0]),
                        *drift[i, k],
                        longitude[i, k],
                    ]
                )
    # Independently evaluate constant time lag (not constant RTN).
    # Only compare times bracketed by archived chief states.
    lag_peak = None
    with (directory / (condition + "-members.csv")).open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        out = csv.writer(f)
        out.writerow(
            "卫星 最大跟踪误差米 峰值时刻秒 最大径向误差米 最大沿轨误差米 最大法向误差米 初始时差秒 等时差轨迹峰值米 点火次数 冲量Ns 消耗kg".split()
        )
        chief_curve = CubicHermiteSpline(t, r[0], v[0], extrapolate=False)
        for i, d in enumerate((0, -2000, -1000, 1000)):
            tau = lag = None
            if case in "ABCF":
                tau = d / np.sqrt(mu / (meta["earth_radius_m"] + 500000))
                ts = t + tau
                mask = (ts >= 0) & (ts <= t[-1])
                lag = norm(chief_curve(ts[mask]) - r[i, mask]).max()
                lag_peak = max(lag_peak or 0, lag)
            out.writerow(
                [
                    i + 1,
                    err[i].max(),
                    t[err[i].argmax()],
                    *abs(actual[i] - target[i]).max(0),
                    tau,
                    lag,
                    *per_jet[i],
                ]
            )
    minimum = np.inf
    span = 0.0
    baseline_peak = 0.0
    with (directory / (condition + "-pairs.csv")).open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        out = csv.writer(f)
        out.writerow(
            "星对 最小距离米 最大距离米 最近时刻秒 最大边长变化米 最大基线跟踪误差米 低于100米帧数".split()
        )
        for i, j in combinations(range(4), 2):
            baseline_peak = max(
                baseline_peak,
                norm((actual[i] - actual[j]) - (target[i] - target[j])).max(),
            )
            d = r[i] - r[j]
            dist = norm(d)
            dv = np.diff(d, axis=0)
            frac = np.clip(
                -(d[:-1] * dv).sum(1) / np.maximum(1e-24, norm(dv) ** 2), 0, 1
            )
            sweep = norm(d[:-1] + frac[:, None] * dv)
            k = sweep.argmin()
            minimum = min(minimum, sweep[k])
            change = abs(dist - dist[0]).max()
            span = max(span, change)
            out.writerow(
                [
                    f"{i + 1}–{j + 1}",
                    sweep[k],
                    dist.max(),
                    t[k] + step * frac[k],
                    change,
                    norm((actual[i] - actual[j]) - (target[i] - target[j])).max(),
                    sum(dist < 100),
                ]
            )
    exceed = np.flatnonzero(peak > 0.03)
    result = [
        condition,
        run,
        n,
        len(times) - 1,
        peak.max(),
        t[exceed[0]] if len(exceed) else "",
        closure[1],
        closure[-1],
        closure.max(),
        minimum,
        span,
        abs(drift[:, :, 0]).max(),
        abs(longitude).max(),
        burns,
        impulse,
        impulse / (220 * 9.80665),
        baseline_peak,
        lag_peak,
    ]
    print(",".join(map(str, result)), flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--cases", nargs="+", choices=list("ABCDEFGH"), default=list("ABCDEF")
    )
    args = parser.parse_args()
    output = args.output or args.directory
    output.mkdir(parents=True, exist_ok=True)
    with (output / "summary.csv").open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(
            "工况 归档 帧数 完整圈数 跟踪峰值米 首次超限秒 首圈闭合米 末圈闭合米 最大闭合米 最小星距米 最大边长变化米 最大相对半长轴变化米 最大相对经度漂移米 点火次数 冲量Ns 消耗kg 全星对基线峰值米 等时差轨迹峰值米".split()
        )
        for case in args.cases:
            for span in ("orbit", "day", "week"):
                name = case + "-" + span
                path = args.directory / (name + ".json")
                if args.wait:
                    import time

                    while not path.exists() or not path.stat().st_size:
                        time.sleep(3)
                if path.exists():
                    out.writerow(verify(name, path, output, args.database))
                    f.flush()
