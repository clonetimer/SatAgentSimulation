# 用途：Audit the D/E geometry replays independently of the controller. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Audit the D/E geometry replays independently of the controller."""

import argparse
import csv
import hashlib
import json
from math import hypot
import sqlite3
import time
import zlib
from pathlib import Path
from contextlib import closing

import numpy as np


def peak_window(profiles, end, period=604800):
    """Exact peak impulse. The derivative is thrust(t) - thrust(t-period)."""
    knots = {0.0: 0.0, float(end): 0.0}
    for profile in profiles:
        # Scheduled nozzles fire serially, with zero padding to frame limits.
        for (a, u), (b, v) in zip(profile, profile[1:]):
            if b > a and (u or v):
                knots[a] = u
                knots[b] = v
    t = np.array(sorted(knots))
    force = np.array([knots[x] for x in t])
    grid = np.union1d(t, t + period)
    grid = grid[(grid >= period) & (grid <= end)]
    diff = np.interp(grid, t, force) - np.interp(grid - period, t, force)
    idx = np.flatnonzero((diff[:-1] > 0) & (diff[1:] < 0))
    roots = grid[idx] + np.diff(grid)[idx] * diff[idx] / (diff[idx] - diff[idx + 1])
    grid = np.union1d(grid, roots)
    integral = np.r_[0.0, np.cumsum(np.diff(t) * (force[1:] + force[:-1]) / 2)]

    def area(x):
        j = np.searchsorted(t, x, side="right") - 1
        return integral[j] + (x - t[j]) * (force[j] + np.interp(x, t, force)) / 2

    impulse = area(grid) - area(grid - period)
    best = impulse.argmax()
    return integral[-1], impulse[best], grid[best]


def verify(
    db, meta, active, daily, weekly=None, phases=None, valves=None, capture=None
):
    cfg = meta["config"]
    name = cfg["natural_case"]
    adaptive = cfg.get("adaptive_burns", False)
    rolling = cfg.get("weekly_budget", False)
    multi = cfg.get("geometry_fuel", False)
    strategy = "多轨节油" if multi else "预测修正" if active else "自由飞行"
    if rolling:
        strategy = "构型自适应" if adaptive else "滚动七天预算"
    safe = cfg.get("safety_first", False)
    automatic = cfg.get("auto_recapture", False)
    if safe:
        assert adaptive and rolling
        strategy = "自主恢复" if automatic else "安全优先"
    assert cfg["geometry_hold"] == active == cfg["maintain"]
    requested = cfg["duration_s"]
    days = requested // 86400
    assert (
        cfg["duration_s"] in (5680, 86400, 604800, 2592000, 5443200, 7776000)
        and cfg["step_s"] == 5
        and cfg["j2"]
    )
    if days >= 30:
        assert multi and active
    assert cfg["geometry_pct"] == 5 and cfg["switch"] is None
    n = meta["frame_count"]
    run = meta["id"]
    if "stop_reason" in meta:
        assert days in (63, 90) and meta["stop_s"] == 5 * n <= requested
    else:
        assert n == requested // 5 + 1
    elapsed = (n - 1) * 5
    if days == 90:
        assert adaptive and rolling
    if days == 63:
        assert safe and meta["planning_end_s"] == 7776000
    if capture is not None:
        capture["prefix"] = {}
        capture["max_speed_m_s"] = 0.0
        capture["states"] = np.zeros(n, dtype=np.int8)
        capture["events"] = {}
        capture["reasons"] = {}

    assert (
        json.loads(
            db.execute("select metadata from runs where id=?", (run,)).fetchone()[0]
        )
        == meta
    )

    def stream(name):
        count = 0
        digest = hashlib.sha256()
        for j, t, buf in db.execute(
            "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
            (run, name),
        ):
            assert j == count and t == j * 5000000000
            count += 1
            raw = zlib.decompress(buf) if isinstance(buf, bytes) else buf
            if capture is not None and j <= 63 * 17280:
                # At the terminal frame no further command is scheduled.
                if name != "relative" or j < 63 * 17280:
                    digest.update(raw if isinstance(raw, bytes) else raw.encode())
            yield j, json.loads(raw)
        assert count == n
        if capture is not None:
            capture["prefix"][name] = digest.hexdigest()

    r = np.empty((4, n, 3))
    shots = np.zeros((4, n), dtype=int)
    fuel = np.zeros((4, n))
    first = None
    if phases or capture is not None:
        chief_v = np.empty((n, 3))
    if phases:
        angles = np.zeros((3, n))
        starts = np.zeros((4, 6), dtype=int)

    for i, key in enumerate(meta["members"]):
        sat = cfg["satellites"][i]
        assert (
            sat["mass_kg"],
            sat["propellant_kg"],
            sat["isp_s"],
            sat["thrust_limit_n"],
        ) == ([105, 91, 92, 93][i], 2, 220, 0.2)
        profiles = []
        total = 0
        for j, s in stream(key):
            assert s["time_ns"] == j * 5000000000
            r[i, j] = s["r_n_m"]
            if (phases or capture is not None) and not i:
                chief_v[j] = s["v_n_m_s"]
            pulses = s.get("pulses", [])
            shots[i, j] = len(pulses)
            if not active or not i:
                assert not pulses and not any(s["force_n"])
            for pulse in pulses:
                assert (j - 1) * 5 <= pulse["open_s"] < pulse["stop_s"] <= j * 5 + 1e-8
                if valves:
                    assert 0 <= pulse["nozzle"] < 6
                    starts[i, pulse["nozzle"]] += 1
                first = min(first or np.inf, pulse["open_s"])
                curve = pulse["profile"]
                if weekly:
                    profiles.append(curve)
                area = sum(
                    (b[0] - a[0]) * (b[1] + a[1]) / 2 for a, b in zip(curve, curve[1:])
                )
                assert abs(area - pulse["impulse_ns"]) < 1e-8
                assert max(pt[1] for pt in curve) <= sat["thrust_limit_n"] + 1e-10
                total += area
            fuel[i, j] = 2 - s["propellant_kg"]
            assert (
                abs(s["impulse_ns"] - total) < 1e-6
                and abs(fuel[i, j] - total / (220 * 9.80665)) < 1e-7
            )
            if capture is not None:
                capture["max_speed_m_s"] = max(
                    capture["max_speed_m_s"], hypot(*s["v_n_m_s"])
                )
                assert abs(s["mass_kg"] + fuel[i, j] - sat["mass_kg"]) < 1e-9
                if i:
                    assert (
                        abs(s["step_impulse_ns"] - sum(x["impulse_ns"] for x in pulses))
                        < 1e-8
                    )
        if valves:
            assert starts[i].sum() == shots[i].sum()
            valves.writerow(
                [name, i + 1, *starts[i], starts[i].sum(), starts[i].sum() * 2]
            )
        if weekly and elapsed >= 604800:
            area_all, top, finish = peak_window(profiles, elapsed)
            assert abs(area_all - total) < 1e-6
            grams = top * 1000 / (220 * 9.80665)
            weekly.writerow(
                [
                    name,
                    strategy,
                    i + 1,
                    len(profiles),
                    total,
                    1000 * fuel[i, -1],
                    finish - 604800,
                    finish,
                    grams,
                    grams / 7,
                ]
            )
            if rolling:
                assert grams <= 38.32 + 1e-6
    if capture is not None:
        capture["chief_velocity"] = chief_v
    if phases:
        # Chief argument of latitude relative to its instantaneous ascending node.
        # Sample the relative along-track angles at equal chief phase each orbit.
        h = np.cross(r[0], chief_v)
        node = np.column_stack((-h[:, 1], h[:, 0], np.zeros(n)))
        node /= np.linalg.norm(node, axis=1)[:, None]
        h /= np.linalg.norm(h, axis=1)[:, None]

        def dot(a, b):
            return np.einsum("ij,ij->i", a, b)

        u = np.unwrap(np.arctan2(dot(r[0], np.cross(h, node)), dot(r[0], node)))
        assert np.all(np.diff(u) > 0)
        u -= u[0]
        orbit = np.arange(int(u[-1] / (2 * np.pi)) + 1)
        grid = orbit * (2 * np.pi)
        times = np.interp(grid, u, np.arange(n) * 5)
        for k in range(3):
            angles[k] = np.rad2deg(
                np.unwrap(
                    np.arctan2(dot(r[k + 1], np.cross(h, r[0])), dot(r[k + 1], r[0]))
                )
            )
            same = np.interp(grid, u, angles[k])
            for a, b, c in zip(orbit, times, same):
                phases.writerow([name, k + 2, a, b, c, c - same[0]])
            print(
                name,
                k + 2,
                "same-phase end / max abs deg",
                same[-1] - same[0],
                max(abs(same - same[0])),
                "all deg",
                angles[k].min(),
                angles[k].max(),
                flush=True,
            )
        del chief_v, h, node, u
    # Nominal vertices in the shape plane. Rotation and translation drop out.
    if name == "D":
        points = np.array([[0, 0], [500, 0], [1000, 0], [500, 500 * np.sqrt(3)]])
    else:
        points = np.array([[1000, 0], [0, 1000], [-1000, 0], [0, -1000]])
    p, q = np.triu_indices(4, 1)
    expected = np.linalg.norm(points[p] - points[q], axis=1)
    vec = r[p] - r[q]
    dist = np.linalg.norm(vec, axis=2)
    err = np.max(abs(dist / expected[:, None] - 1), axis=0) * 100
    good = err <= 5
    ratio = np.cumsum(good) * 100 / np.arange(1, n + 1)
    delta = np.diff(vec, axis=1)
    a = np.clip(
        -np.sum(delta * vec[:, :-1], axis=2) / np.maximum(1e-24, (delta**2).sum(2)),
        0,
        1,
    )
    gap = np.r_[
        dist[:, 0].min(),
        np.linalg.norm(vec[:, :-1] + a[:, :, None] * delta, axis=2).min(0),
    ]
    count = shots.sum(0).cumsum()
    if capture is not None:
        capture.update(
            positions=r,
            good=good,
            errors=err,
            lengths=dist,
            gap=gap,
            nominal=expected,
            fuel=fuel,
            shots=shots,
        )
    del vec, delta, a
    overrides = 0
    deferred = np.zeros(3, dtype=int)
    trigger = False
    modes = {}
    previous_mode = None
    for j, s in stream("relative"):
        if phases:
            for k, key in enumerate(meta["members"][1:]):
                xyz = s["edges"]["chief-" + key]["r_rtn_m"]
                angle = np.degrees(np.arctan2(xyz[1], np.linalg.norm(r[0, j]) + xyz[0]))
                assert abs(angle - angles[k, j]) < 1e-8
        g = s["geometry"]
        if capture is not None:
            capture["states"][j] = {None: 0, "lost": 1, "confirming": 2, "locked": 3}[
                g.get("capture_state")
            ]
            if "capture_event" in g:
                capture["events"][j] = g["capture_event"]
            if "recovery_reason" in g and j % 96 == 0:
                why = g["recovery_reason"]
                capture["reasons"][why] = capture["reasons"].get(why, 0) + 1
            for i, key in enumerate(meta["members"][1:], 1):
                assert (
                    abs(s["edges"]["chief-" + key]["range_m"] - dist[i - 1, j]) < 1e-7
                )
        if safe:
            mode = g["guard_mode"]
            if j % 96 == 0 and j < n - 1:
                assert mode in {
                    "hold",
                    "advance",
                    "recover",
                    "separate",
                    "avoid",
                    "drift",
                } or (automatic and mode in {"coast", "approach", "track"})
                if "guard_clearance_m" in g:
                    assert g["guard_clearance_m"] >= 101
                if mode in {"drift", "coast"}:
                    assert not g["correction"]
                if mode in {"advance", "hold"}:
                    assert good[j + 1 : min(n, j + 97)].all(), (j, mode, g)
                modes[mode] = modes.get(mode, 0) + 1
                previous_mode = mode
            elif j < n - 1:
                assert mode == previous_mode
        assert (
            abs(g["error_pct"] - err[j]) < 1e-7 and abs(g["pass_pct"] - ratio[j]) < 1e-7
        )
        assert abs(g["swept_min_m"] - gap[j]) < 1e-6 and g["shots"] == count[j]
        if shots[:, j].any():
            assert trigger
        if multi and g["forecast_pct"] is not None and "balance_weight" in g:
            assert g["balance_weight"] > 0 and 0 < g["inner_pct"] < 5
            assert g["planning_s"] == min(
                11400, (meta.get("planning_end_s", requested) - j * 5) // 60 * 60
            )
        if days >= 30 and j % 96 == 0 and j < n - 1:
            recovering = automatic and "capture_state" in g
            if recovering:
                assert g["forecast_pct"] is not None and g["inner_pct"] == 4.8
                assert g["planning_s"] == min(
                    11520, meta.get("planning_end_s", requested) - j * 5
                )
                assert not any(shots[:, j + 1]) or g["correction"]
            else:
                assert (
                    g["balance_weight"]
                    == (0.35 if rolling and not (adaptive and name == "D") else 4)
                    and g["inner_pct"] == 4.5
                    and g["forecast_pct"] is not None
                )
            if adaptive and not recovering:
                assert g["start_limit"] == 2
                assert g["dispatch_bits"] == (1.75 if name == "D" else 2.5)
                overrides += int(g.get("guard_override", False))
                if not g.get("guard_override", False):
                    deferred += np.array(g.get("requested_starts", [0] * 3)) - np.array(
                        g.get("limited_starts", [0] * 3)
                    )
                    assert shots[1:, j + 1].max() <= 2
                    assert np.all(
                        shots[1:, j + 1] <= np.array(g.get("limited_starts", [0] * 3))
                    )
            if rolling:
                observed = 1000 * (fuel[1:, j] - fuel[1:, max(0, j - 120960)])
                assert np.max(abs(observed - g["weekly_used_g"])) < 1e-7
                assert g["weekly_limit_g"] == 38.32
                assert (
                    np.max(observed + 1000 * (fuel[1:, j + 1] - fuel[1:, j]))
                    <= 38.32 + 1e-6
                )
        trigger = g["correction"]
        if trigger:
            assert (
                active
                and j % (96 if multi else 24) == 0
                and (
                    g["forecast_pct"] >= (4.5 if rolling else 5)
                    or g["forecast_min_m"] <= 101
                )
            )
    if adaptive:
        print(
            name,
            "guard overrides",
            overrides,
            "deferred",
            deferred,
            "max starts per member",
            shots.max(axis=1),
            flush=True,
        )
    if safe:
        print(name, "decisions", modes, flush=True)
        for start, end in [(51 * 17280, 63 * 17280), (0, min(n - 1, 1401791))]:
            if end < n:
                ix = slice(start + 1, end + 1)
                print(
                    "interval",
                    start * 5,
                    end * 5,
                    good[ix].mean() * 100,
                    gap[ix].min(),
                    shots[:, ix].sum(axis=1),
                    1000 * (fuel[:, end] - fuel[:, start]),
                    flush=True,
                )
    life = (
        2 * (elapsed / 86400) / fuel[:, -1].max()
        if active and fuel[:, -1].max() > 0
        else None
    )
    for day in range((n - 1 + 17279) // 17280):
        start = day * 17280
        end = min(n - 1, start + 17280)
        ix = slice(start + 1, end + 1)
        daily.writerow(
            [
                name,
                strategy,
                day + 1,
                good[ix].mean() * 100,
                err[ix].max(),
                gap[ix].min(),
                shots[:, ix].sum(),
                *((fuel[1:, end] - fuel[1:, start]) * 1000),
            ]
        )
    print(
        name,
        "first peak s",
        int(err.argmax()) * 5,
        "closest s",
        int(gap.argmin()) * 5,
        "shots per member",
        shots.sum(1),
        flush=True,
    )
    return [
        name,
        strategy,
        run,
        ratio[-1],
        err.max(),
        gap.min(),
        count[-1],
        first,
        *(fuel[1:, -1] * 1000),
        fuel[:, -1].sum() * 1000,
        life,
        int(np.sum(~good)),
        5 * int(np.argmax(~good)) if not good.all() else None,
        int(np.count_nonzero(shots.sum(0))),
        float(fuel[:, -1].max() * 1000 / (elapsed / 86400)),
        int(fuel[:, -1].argmax() + 1) if active else None,
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--case", choices=["D", "E"])
    modes_group = parser.add_mutually_exclusive_group()
    modes_group.add_argument("--compare-fuel", action="store_true")
    modes_group.add_argument("--month", action="store_true")
    modes_group.add_argument("--quarter", action="store_true")
    args = parser.parse_args()
    if args.quarter:
        args.month = True
    d = args.directory
    windows = (
        (d / "weekly.csv").open("w", encoding="utf-8-sig", newline="")
        if args.month
        else None
    )
    weekly = csv.writer(windows) if windows else None
    if weekly:
        weekly.writerow(
            "组别 策略 星号 点火次数 累计冲量Ns 耗油g 起始秒 结束秒 七天最高g 七天最高日均g".split()
        )
    from contextlib import ExitStack

    with (
        ExitStack() as extra,
        closing(
            sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db,
        (d / "summary.csv").open("w", encoding="utf-8-sig", newline="") as f,
        (d / "daily.csv").open("w", encoding="utf-8-sig", newline="") as g,
    ):
        phases = valves = None
        if args.quarter:

            def table(filename, header):
                handle = extra.enter_context(
                    (d / filename).open("w", encoding="utf-8-sig", newline="")
                )
                writer = csv.writer(handle)
                writer.writerow(header.split())
                return writer

            phases = table(
                "phase.csv",
                "组别 星号 整圈序号 同相位时刻秒 相对沿轨角度 相对初始漂移度",
            )
            valves = table(
                "valves.csv",
                "组别 星号 喷口1 喷口2 喷口3 喷口4 喷口5 喷口6 启闭周期 开关动作",
            )
        result = csv.writer(f)
        daily = csv.writer(g)
        result.writerow(
            "工况 策略 归档 合格率百分比 最大形变百分比 最小距离米 点火次数 首次点火秒 二号耗油g 三号耗油g 四号耗油g 总耗油g 推进剂寿命天 超限帧数 首次超限秒 点火步数 最大日均耗油g 限制星号".split()
        )
        daily.writerow(
            "工况 策略 天 合格率百分比 最大形变百分比 最小距离米 点火次数 二号耗油g 三号耗油g 四号耗油g".split()
        )
        for k in args.case or ("ED" if args.compare_fuel or args.month else "DE"):
            modes = (
                ("fuel",)
                if args.month
                else ("fuel", "auto")
                if args.compare_fuel
                else ("auto", "free")
            )
            for mode in modes:
                file = d / f"{k}-{mode}.json"
                while args.wait and not file.exists():
                    time.sleep(2)
                meta = json.loads(file.read_bytes())
                assert meta["config"]["natural_case"] == k
                assert meta["config"]["duration_s"] == (
                    7776000 if args.quarter else 2592000 if args.month else 604800
                )
                assert meta["config"].get("geometry_fuel", False) == (mode == "fuel")
                if mode == modes[0]:
                    specs = meta["config"]["satellites"]
                else:
                    assert meta["config"]["satellites"] == specs
                row = verify(db, meta, mode != "free", daily, weekly, phases, valves)
                if windows:
                    windows.flush()
                print(row, flush=True)
                result.writerow(row)
                f.flush()
                g.flush()
    if windows:
        windows.close()
