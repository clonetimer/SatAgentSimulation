# 用途：Usage: audit_day.py DB CSV RUN_ID [OTHER_RUN_ID ...]. Read-only frame checks. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Usage: audit_day.py DB CSV RUN_ID [OTHER_RUN_ID ...]. Read-only frame checks."""

from collections import deque
import csv
import math
import json
import sqlite3
import zlib
import sys
from pathlib import Path
from itertools import combinations

import numpy as np


class PulseAudit:
    """Reconstruct the two six-jet banks independently from the archive seed."""

    def __init__(self, cfg):
        c = cfg["jet_scatter"]
        self.streams = [
            np.random.default_rng(s) for s in np.random.SeedSequence(c["seed"]).spawn(2)
        ]
        jit = np.clip(
            np.stack([g.standard_normal((6, 3)) for g in self.streams]), -3, 3
        )
        self.gains = 1 + jit[:, :, 0] * c["thrust_pct"] / 100
        a, b = np.tan(np.deg2rad(jit[:, :, 1:] * c["axis_deg"])).transpose(2, 0, 1)
        self.axes = np.stack((np.ones_like(a), a, b), axis=-1)
        for k in range(6):
            self.axes[:, k] = np.roll(self.axes[:, k], k % 3, axis=1) * (
                1 if k < 3 else -1
            )
        self.axes /= np.linalg.norm(self.axes, axis=2, keepdims=True)
        arms = (
            np.roll(np.vstack((np.eye(3), -np.eye(3))), 1, axis=1)
            * cfg["offset_mm"]
            * 0.001
        )
        self.moments = np.cross(arms, self.axes)
        self.sigmas = (
            np.array([c[k + "_ms"] for k in ("open", "close", "rise", "fall")]) * 0.001
        )
        self.rows = []

    def check(self, j, k, i, jet):
        width = jet["width_s"]
        if not width:
            return
        gain = self.gains[j, k]
        assert abs(gain - jet["gain"]) < 1e-12
        assert np.max(abs(self.axes[j, k] - jet["axis_b"])) < 1e-12
        timing = (
            np.array([0.04, 0.03, 0.08, 0.06])
            + np.clip(self.streams[j].standard_normal(4), -3, 3) * self.sigmas
        )
        timing[0] = min(timing[0], width + timing[1])
        assert np.max(abs(timing - jet["timing_s"])) < 1e-12
        op, cl, rise, fall = timing
        start = 2 * (i - 1) + jet["delay_s"] + op
        close = start + width + cl - op
        pts = jet["profile"]
        # Closed form impulse for an isolated trapezoidal or triangular pulse.
        if pts[0][1] == 0 and close + fall <= 2 * i and "cutoff_s" not in jet:
            fraction = min(1, (close - start) / rise)
            expected = (
                0.5
                * gain
                * (fraction * (close - start) + 0.5 * (fall - rise) * fraction**2)
            )
            assert abs(expected - jet["impulse_ns"]) < 1e-8
            assert (
                abs(
                    next(t for (t, u), (_, v) in zip(pts, pts[1:]) if u == 0 and v > 0)
                    - start
                )
                < 1e-8
            )
        self.rows.append(
            [
                i,
                j + 1,
                ("+X", "+Y", "+Z", "-X", "-Y", "-Z")[k],
                start,
                width,
                gain,
                *self.axes[j, k],
                *timing,
                jet["impulse_ns"],
            ]
        )

    def save(self, path):
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            out = csv.writer(f)
            out.writerow(
                [
                    "帧",
                    "从星",
                    "喷口",
                    "计划开阀生效s",
                    "指令脉宽s",
                    "推力系数",
                    "方向X",
                    "方向Y",
                    "方向Z",
                    "开阀延迟s",
                    "关阀延迟s",
                    "建立s",
                    "关断s",
                    "实际冲量Ns",
                ]
            )
            out.writerows(self.rows)
        print(
            "pulses",
            len(self.rows),
            "gain",
            self.gains,
            "timing std ms",
            np.std(np.array([r[9:13] for r in self.rows]), axis=0) * 1000,
        )


def audit(db, run, writer, daily, output=None):
    meta = json.loads(
        db.execute("SELECT metadata FROM runs WHERE id=?", (run,)).fetchone()[0]
    )
    cfg = meta["config"]
    nav = cfg.pop("triangle_nav", None)
    if nav:
        samples = deque(maxlen=1 + nav["delay_s"] // 2)
        rng = np.random.default_rng(nav["seed"])
        noise_scale = (
            np.array([nav["position_mm"]] * 3 + [nav["velocity_mm_s"]] * 3) * 0.001
        )
        residual_sum = np.zeros(3)
        measurement_sum = np.zeros(3)
    pulse = PulseAudit(cfg) if cfg.get("jet_scatter") else None
    cfg.pop("jet_scatter", None)
    scheduled = cfg.pop("schedule_service")
    joint = cfg.pop("coordinated", False)
    predictive = cfg.pop("fuel_predictive", False)
    strategy = "节油协同预测" if predictive else "三基线协同" if joint else "独立控制"
    if nav:
        strategy += "（含噪导航）"
    links = nav and nav.get("links")
    if links:
        strategy += "＋星间通信"
    if pulse:
        strategy += "＋推力器离散"
    phase_counts = {"capture": 0, "settle": 0, "predict": 0}
    assert (
        cfg["duration_s"] in (86400, 604800)
        and cfg["step_s"] == 2
        and cfg["wheel_mode"] == "adaptive"
    )
    geometry = cfg.pop("geometry", "fixed")
    length = cfg["side_m"]
    rate = np.sqrt(
        meta["earth_mu_m3_s2"]
        / (meta["earth_radius_m"] + cfg["altitude_km"] * 1000) ** 3
    )
    fixed = length * np.array(
        [[0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.5, np.sqrt(0.75)]]
    )
    count = cfg["duration_s"] // 2 + 1
    assert meta["frame_count"] == count
    if links:
        drops = (
            np.random.default_rng(links["seed"]).random((count, 3))
            < links["loss_pct"] / 100
        )
        delays = [links[key] // 2 for key in ("delay_1_s", "delay_2_s", "delay_12_s")]
        start = links["start_s"]
        end = start + links["duration_s"]
        latest = [0, 0, 0]
        received = np.zeros((count, 3))
        radio_stats = np.zeros((3, 4), dtype=int)
        window = []
        phase, good, transitions = "normal", 0, []
    lengths = np.empty((count, 3))
    phases = np.zeros_like(lengths)
    firings = np.zeros((3, count, 6), dtype=np.uint8)
    impulses = np.zeros((3, count))
    errors = np.empty_like(lengths)
    names = meta["members"]
    streams = [
        db.execute(
            "SELECT seq,time_ns,payload FROM telemetry WHERE run=? AND stream=? ORDER BY seq",
            (run, k),
        )
        for k in names + ["relative"]
    ]
    fleet = np.empty((3, count, 13))
    for i, rows in enumerate(zip(*streams, strict=True)):
        assert all(seq == i and ns == 2_000_000_000 * i for seq, ns, _ in rows)
        *states, rel = [
            json.loads(zlib.decompress(x[2]) if isinstance(x[2], bytes) else x[2])
            for x in rows
        ]
        if i % 43200 == 0:
            print("verified through previous frame", i, flush=True)
        err = []
        distances = []
        target = fixed
        drift = np.zeros((3, 3))
        if geometry == "periodic":
            # Independent closed-form cartwheel from the chief clock, not logged ROE.
            orbital_phase = rate * (2 * i) + np.array([0.0, -np.pi / 2, -np.pi / 6])
            c, sn = np.cos(orbital_phase), np.sin(orbital_phase)
            target = length * np.column_stack((0.5 * c, -sn, np.sqrt(0.75) * c))
            drift = (
                rate * length * np.column_stack((-0.5 * sn, -c, -np.sqrt(0.75) * sn))
            )
            target[0] = drift[0] = 0
        r = np.array(states[0]["r_n_m"])
        h = np.cross(r, states[0]["v_n_m_s"])
        radial = r / np.linalg.norm(r)
        normal = h / np.linalg.norm(h)
        basis = np.array([radial, np.cross(normal, radial), normal])
        for a, b in combinations(range(3), 2):
            edge = rel["edges"][names[a] + "-" + names[b]]
            pos = basis @ np.subtract(states[b]["r_n_m"], states[a]["r_n_m"])
            assert np.max(abs(pos - edge["r_rtn_m"])) < 1e-7
            expected_target = target[b] - target[a]
            assert np.max(abs(expected_target - edge["target_rtn_m"])) < 1e-7
            assert abs(np.linalg.norm(expected_target) - length) < 1e-7
            if "target_v_rtn_m_s" in edge:
                assert (
                    np.max(abs(drift[b] - drift[a] - edge["target_v_rtn_m_s"])) < 1e-9
                )
            distance = np.linalg.norm(pos)
            assert abs(distance - edge["range_m"]) < 1e-7
            assert (
                abs(distance - length - edge.get("length_error_m", distance - length))
                < 1e-7
            )
            if geometry == "periodic":
                # Project actual RTN onto the cartwheel plane. Positive phase
                # runs from (1/2,0,sqrt(3)/2) toward (0,-1,0).
                def xy(rtn):
                    return 0.5 * rtn[0] + math.sqrt(0.75) * rtn[2], -rtn[1]

                x0, y0 = xy(expected_target)
                x1, y1 = xy(pos)
                assert math.hypot(x1, y1) > 1e-9
                phases[i, len(distances)] = math.atan2(
                    x0 * y1 - y0 * x1, x0 * x1 + y0 * y1
                )
            distances.append(distance)
            delta = np.linalg.norm(pos - expected_target)
            assert abs(delta - edge["error_m"]) < 1e-7
            err.append(delta)
        assert abs(rel["max_error_m"] - max(err)) < 1e-7
        lengths[i] = distances
        errors[i] = err
        if nav:
            packet = rel["triangle_nav"]
            keys = ("chief-deputy", "chief-third", "deputy-third")
            raw = np.array(
                [
                    rel["edges"][k]["r_rtn_m"] + rel["edges"][k]["v_rtn_m_s"]
                    for k in keys[:2]
                ]
            )
            noise = rng.normal(size=(2, 6)) * noise_scale
            range_noise = rng.normal(size=3) * nav["range_mm"] * 0.001
            samples.append((i, raw + noise, distances + range_noise))
            epoch, observation, measured = samples[0]
            assert epoch == packet["source_seq"]
            assert np.max(abs(observation - packet["raw_rtn"])) < 1e-9
            assert np.max(abs(measured - packet["ranges_m"])) < 1e-7
            measurement_sum += [
                range_noise @ range_noise / 3,
                np.mean(noise[:, :3] ** 2),
                np.mean(noise[:, 3:] ** 2),
            ]
            dr = np.array(packet["estimate_rtn"])[:, :3] - raw[:, :3]
            residual_sum += [
                dr[0] @ dr[0],
                dr[1] @ dr[1],
                (dr[1] - dr[0]) @ (dr[1] - dr[0]),
            ]
            if links:
                rx = packet["links"]
                assert ("guard" in rx) == links.get("resilient", False)
                received[i] = measured
                for k, key in enumerate(keys):
                    tx = i - delays[k]
                    affected = links["link"] in ("all", key) and end > start
                    if affected and start <= 2 * i < end:
                        expected = "down"
                    elif tx <= nav["delay_s"] // 2 or (
                        affected and 2 * tx < end <= 2 * i
                    ):
                        expected = "wait"
                    elif drops[tx, k]:
                        expected = "loss"
                    else:
                        expected = "rx"
                        latest[k] = tx
                    radio_stats[k, ("rx", "loss", "down", "wait").index(expected)] += 1
                    epoch = max(0, latest[k] - nav["delay_s"] // 2)
                    assert rx["status"][k] == expected
                    assert rx["source_seq"][k] == epoch
                    assert abs(rx["ranges_m"][k] - received[latest[k], k]) < 1e-7
                    if start - 20 <= 2 * i <= end + 180:
                        de = (dr[0], dr[1], dr[1] - dr[0])[k]
                        window.append(
                            [
                                i,
                                2 * i,
                                ("主从1", "主从2", "从星间")[k],
                                {
                                    "down": "中断",
                                    "loss": "丢帧",
                                    "wait": "等待新帧",
                                    "rx": "收到新帧",
                                }[expected],
                                epoch,
                                2 * (i - epoch),
                                1000 * err[k],
                                1000 * np.linalg.norm(de),
                                *(
                                    [
                                        rx["guard"]["mode"],
                                        1000 * rx["guard"]["sigma_m"][k],
                                        1000 * rx["guard"]["reserve_m"],
                                    ]
                                    if links.get("resilient")
                                    else []
                                ),
                            ]
                        )
                if links.get("resilient"):
                    guard = rx["guard"]
                    sigma = np.asarray(guard["sigma_m"])
                    assert (
                        sigma.shape == (3,)
                        and np.isfinite(sigma).all()
                        and min(sigma) >= 0
                    )
                    age = 2 * (i - min(rx["source_seq"]))
                    assert age == guard["age_s"]
                    nominal = nav["delay_s"] + 2 * max(delays)
                    before = phase
                    if age >= nominal + 20 or (i > 60 and max(sigma) >= 0.004):
                        good = 0
                        phase = "degraded"
                    elif phase != "normal":
                        good = (
                            good + 2 if age <= nominal + 8 and max(sigma) < 0.002 else 0
                        )
                        phase = (
                            ("normal" if good >= 30 else "recovering")
                            if good
                            else "degraded"
                        )
                    assert guard["mode"] == phase
                    margin = (
                        0
                        if phase == "normal"
                        else (30 - good) / 30 * min(0.009, max(0.003, 2 * max(sigma)))
                    )
                    assert abs(guard["reserve_m"] - margin) < 1e-12
                    if phase != before:
                        transitions.append(
                            [i, 2 * i, phase, age, 1000 * max(sigma), 1000 * margin]
                        )
        for j, x in enumerate(states):
            assert x["time_ns"] == i * 2_000_000_000
            p = x["power"]
            rw = x.get("wheels", {})
            assert not p["deferred"] or scheduled
            if i:
                old = fleet[j, i - 1]
                assert not p["deferred"] or (old[0] and not p["interval_protected"])
                assert p["scheduled_loss_s"] == old[4] + 2 * p["deferred"]
                assert p["protection_loss_s"] == old[5] + 2 * p["interval_protected"]
                assert p["service_w"] == (
                    0 if p["interval_protected"] or p["deferred"] else 5
                )
                demand = (
                    10
                    + p["service_w"]
                    + sum(rw.get("power_w", []))
                    + rw.get("coil_w", 0)
                )
                assert abs(p["load_w"] - demand) < 1e-10
                net = old[1] - demand
                expected = min(
                    40, max(0, old[2] + (net * 0.95 if net >= 0 else net / 0.95) / 1800)
                )
                assert abs(expected - p["remaining_wh"]) < 1e-9
            assert abs(p["remaining_wh"] - 40 * p["soc"]) < 1e-9
            speed = np.array(rw.get("speed_rad_s", [0] * 3))
            assert np.max(abs(0.002 * speed - rw.get("momentum_nms", [0] * 3))) < 1e-10
            if rw:
                assert abs(80 - x["mass_kg"] - x["fuel_used_kg"]) < 1e-9
                assert x["mass_kg"] >= 78
                if i:
                    if joint and cfg["maintain"]:
                        assert len(x["joint_accel_rtn_m_s2"]) == 3
                    assert len(x["jets"]) == 6
                    for k, jet in enumerate(x["jets"]):
                        if pulse:
                            pulse.check(j - 1, k, i, jet)
                        points = jet["profile"]
                        assert points[0][0] == 2 * (i - 1) and points[-1][0] == 2 * i
                        total = 0.0
                        for (t0, f0), (t1, f1) in zip(points, points[1:]):
                            assert (
                                t0 <= t1 and 0 <= f1 <= 0.5 * jet.get("gain", 1) + 1e-12
                            )
                            total += (f0 + f1) * (t1 - t0) / 2
                            if f0 == 0 and f1 > 0:
                                firings[j, i, k] += 1
                        assert abs(total - jet["impulse_ns"]) < 1e-10
                        impulses[j, i] += total
                    if pulse and impulses[j, i]:
                        moment = (
                            np.array([a["impulse_ns"] for a in x["jets"]])
                            @ pulse.moments[j - 1]
                        )
                        assert np.max(abs(moment - x["offset_impulse_nms"])) < 1e-10
                    if predictive and cfg["maintain"]:
                        phase_name = x["predictive_phase"]
                        assert phase_name == states[1]["predictive_phase"]
                        if j == 1:
                            phase_counts[phase_name] += 1
                        if phase_name == "predict":
                            assert firings[j, i].sum() <= 1
                            if not x["fuel_empty"] and not pulse:
                                assert (
                                    abs(
                                        impulses[j, i]
                                        - firings[j, i].sum() * 0.05000001
                                    )
                                    < 1e-7
                                )
                    ev = np.array(x["wheel_events"])
                    assert len(ev) == len(x["samples"])
                    assert np.linalg.norm(ev[:, 3:6], axis=1).max() <= 0.060000001
                    assert np.max(abs(ev[:, :3])) <= 400.00001
                    assert np.allclose(
                        np.maximum(abs(speed), abs(ev[:, :3]).max(0)),
                        rw["peak_speed_rad_s"],
                        rtol=1e-7,
                        atol=0.0,
                    )
                    assert bool(ev[:, 6:].any()) == any(rw["speed_limited"])
                    assert (max(abs(speed)) >= 400 - 1e-9) == any(rw["saturated"])
                    assert (
                        abs(
                            sum(jet["impulse_ns"] for jet in x["jets"])
                            - x["impulse_ns"]
                        )
                        < 1e-10
                    )
                if i:
                    assert (
                        abs(old[6] - x["mass_kg"] - x["impulse_ns"] / (220 * 9.80665))
                        < 1e-9
                    )
                    if old[7]:
                        assert x["impulse_ns"] == 0
            fleet[j, i] = [
                p["shadow"],
                p["solar_w"],
                p["remaining_wh"],
                p["load_w"],
                p["scheduled_loss_s"],
                p["protection_loss_s"],
                x["mass_kg"],
                x.get("fuel_empty", False),
                max(rw.get("peak_speed_rad_s", [0])),
                any(rw.get("saturated", [])),
                any(rw.get("speed_limited", [])),
                p["protected"],
                rw.get("coil_wh", 0),
            ]
    assert i == count - 1
    if links and output:
        print("rx loss down wait", radio_stats)
        with open(
            Path(output).with_suffix(".links.csv"),
            "w",
            encoding="utf-8-sig",
            newline="",
        ) as file:
            log = csv.writer(file)
            log.writerow(
                [
                    "帧",
                    "仿真时间s",
                    "基线",
                    "通信状态",
                    "最新测量帧",
                    "数据龄期s",
                    "真实跟踪误差mm",
                    "导航位置误差mm",
                    *(
                        ["控制状态", "位置不确定度mm", "控制预留mm"]
                        if links.get("resilient")
                        else []
                    ),
                ]
            )
            log.writerows(window)
        if links.get("resilient"):
            with (
                Path(output)
                .with_suffix(".modes.csv")
                .open("w", encoding="utf-8-sig", newline="") as file
            ):
                log = csv.writer(file)
                log.writerow(
                    [
                        "帧",
                        "时间s",
                        "状态",
                        "最大龄期s",
                        "最大位置不确定度mm",
                        "控制预留mm",
                    ]
                )
                log.writerows(transitions)
    if pulse and output:
        pulse.save(Path(output).with_suffix("." + run + ".pulses.csv"))
    if nav:
        print(
            "range, position & velocity RMS (mm, mm, mm/s)",
            1000 * np.sqrt(measurement_sum / count),
        )
        print("three estimated baseline RMS (mm)", 1000 * np.sqrt(residual_sum / count))
    if predictive:
        print("control steps", phase_counts)
    for j in (1, 2):
        print(
            names[j],
            "firings by jet",
            firings[j].sum(0),
            "total",
            firings[j].sum(),
            "Ns",
            impulses[j].sum(),
            "after 600s",
            firings[j, 301:].sum(),
            impulses[j, 301:].sum(),
        )
    phases = np.degrees(np.unwrap(phases, axis=0))
    if geometry == "periodic":
        print(
            "phase abs peak, mean, end (deg)",
            abs(phases[300:]).max(0),
            phases[300:].mean(0),
            phases[-1],
        )
        for day in range(count // 43200):
            a, b = day * 43200, (day + 1) * 43200
            span = slice(max(a, 300), b + 1)
            daily.writerow(
                [
                    run,
                    day + 1,
                    *errors[span].max(0),
                    *abs(phases[span]).max(0),
                    *phases[span].mean(0),
                    *phases[b],
                    *(fleet[1:, a, 6] - fleet[1:, b, 6]),
                    *(fleet[1:, b, 6] - 78),
                    *fleet[:, a + 1 : b + 1, 2].min(1) * 2.5,
                    *fleet[:, a + 1 : b + 1, 11].sum(1).astype(int),
                    strategy,
                    *firings[1:, a + 1 : b + 1].sum((1, 2)),
                    *impulses[1:, a + 1 : b + 1].sum(1),
                ]
            )
    print(
        "range raw",
        lengths.min(0),
        lengths.max(0),
        "settled",
        lengths[300:].min(0),
        lengths[300:].max(0),
    )

    print(
        run, scheduled, "initial", errors[0], "peak before 600 s", errors[:300].max(0)
    )
    print("peak 600 to <50506 s", errors[300:25253].max(0))
    print("last over 3 cm", np.flatnonzero(errors.max(1) > 0.03)[-1:] * 2)
    for j, values in enumerate(fleet):
        m = values
        exits = np.flatnonzero(np.diff(m[:, 0]) < 0) + 1
        empty = np.flatnonzero(m[:, 7])
        print("final mass", m[-1, 6])
        print(
            names[j],
            "exit Wh",
            m[exits, 2].round(4),
            "min/end SOC",
            m[:, 2].min() * 2.5,
            m[-1, 2] * 2.5,
            "loss",
            m[-1, 4:6],
            "speed",
            m[:, 8].max(),
            "sat/limit/protect",
            m[:, 9:12].sum(0),
            "empty",
            empty[:1] * 2,
            "coil",
            m[-1, 12],
        )
        limits = [0, *exits, i]
        for n, (a, b) in enumerate(zip(limits, limits[1:])):
            sl = m[a + 1 : b + 1]
            loss, trip = m[b, 4:6] - m[a, 4:6]
            delta = m[b, 2] - m[a, 2]
            assert (
                abs(
                    delta
                    - (
                        (m[a:b, 1] - sl[:, 3]).clip(max=0) / 0.95
                        + (m[a:b, 1] - sl[:, 3]).clip(min=0) * 0.95
                    ).sum()
                    / 1800
                )
                < 1e-6
                or sl[:, 2].max() == 40
            )
            writer.writerow(
                [
                    run,
                    "自然周期" if geometry == "periodic" else "固定 RTN",
                    "开启" if scheduled else "关闭",
                    n if 0 < n < len(exits) else "部分",
                    ["主星", "从星 1", "从星 2"][j],
                    2 * a,
                    2 * b,
                    m[a:b, 1].sum() / 1800,
                    sl[:, 3].sum() / 1800,
                    delta,
                    sl[:, 2].min() * 2.5,
                    m[b, 2] * 2.5,
                    2 * (b - a) - loss - trip,
                    loss,
                    trip,
                    sl[:, 8].max(),
                    sl[:, 8].max() * 0.002,
                    int(sl[:, 9].sum()),
                    int(sl[:, 10].sum()),
                    int(sl[:, 11].sum()),
                    m[b, 6] - 78 if j else "",
                    *errors[max(300, a) : b + 1].max(0),
                    *lengths[a : b + 1].min(0),
                    *lengths[a : b + 1].max(0),
                    m[a, 6] - m[b, 6] if j else "",
                    *(
                        abs(phases[max(300, a) : b + 1]).max(0)
                        if geometry == "periodic"
                        else [""] * 3
                    ),
                    strategy,
                    *firings[j, a + 1 : b + 1].sum(0),
                    impulses[j, a + 1 : b + 1].sum(),
                ]
            )
    dry = np.flatnonzero(np.array(fleet[2])[:, 7])
    if len(dry):
        print("pre depletion peaks", errors[300 : dry[0]].max(0))
    for k, series in enumerate(errors.T):
        over = np.flatnonzero(series[300:] > 0.03) + 300
        print(
            k,
            "peak",
            max(series[300:]),
            "first over",
            over[:1] * 2,
            "count",
            len(over),
            "end",
            series[-1],
        )
    return cfg


if __name__ == "__main__":
    with (
        sqlite3.connect(
            Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True
        ) as db,
        open(sys.argv[2], "w", encoding="utf-8-sig", newline="") as f,
    ):
        writer = csv.writer(f)
        writer.writerow(
            [
                "归档",
                "构型",
                "自主调度",
                "出影到出影圈次",
                "卫星",
                "开始s",
                "结束s",
                "发电Wh",
                "用电Wh",
                "电池净增Wh",
                "最低SOC%",
                "末SOC%",
                "业务执行s",
                "调度损失s",
                "保护损失s",
                "峰值轮速rad/s",
                "峰值动量Nms",
                "饱和帧",
                "限速帧",
                "保护帧",
                "末剩余推进剂kg",
                "主从1最大误差m",
                "主从2最大误差m",
                "从星间最大误差m",
                "主从1最短m",
                "主从2最短m",
                "从星间最短m",
                "主从1最长m",
                "主从2最长m",
                "从星间最长m",
                "本段耗油kg",
                "主从1最大绝对相位差°",
                "主从2最大绝对相位差°",
                "从星间最大绝对相位差°",
                "保持策略",
                *[axis + "点火次数" for axis in ("+X", "+Y", "+Z", "-X", "-Y", "-Z")],
                "总冲量Ns",
            ]
        )
        with open(
            Path(sys.argv[2]).with_suffix(".daily.csv"),
            "w",
            encoding="utf-8-sig",
            newline="",
        ) as out:
            daily = csv.writer(out)
            daily.writerow(
                [
                    "归档",
                    "天",
                    *[
                        edge + item
                        for item in [
                            "峰值误差m",
                            "最大绝对相位差°",
                            "平均相位差°",
                            "日末相位差°",
                        ]
                        for edge in ["主从1", "主从2", "从星间"]
                    ],
                    "从1耗油kg",
                    "从2耗油kg",
                    "从1剩余kg",
                    "从2剩余kg",
                    "主最低SOC%",
                    "从1最低SOC%",
                    "从2最低SOC%",
                    "主保护帧",
                    "从1保护帧",
                    "从2保护帧",
                    "保持策略",
                    "从1脉冲数",
                    "从2脉冲数",
                    "从1冲量Ns",
                    "从2冲量Ns",
                ]
            )
            configs = [audit(db, r, writer, daily, sys.argv[2]) for r in sys.argv[3:]]
        assert all(c == configs[0] for c in configs)
