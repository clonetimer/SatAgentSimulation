# 用途：Audit the V4 paired test from 8024, using the unmodified 500/501 km setup. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Audit the V4 paired test from 8024, using the unmodified 500/501 km setup."""

import csv
import json
import math
import sqlite3
import sys
import numpy as np
from pathlib import Path


def audit(
    path, run, proactive=False, hard=False, stress=False, degrade=False, extended=False
):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)

    def config(key):
        return json.loads(
            db.execute("SELECT metadata FROM runs WHERE id=?", (key,)).fetchone()[0]
        )["config"]

    cfg = config(run)
    ref = config("2800fc858c98489a9e8324f0007aa201")
    nav, jet, on = [cfg["hold"][k] for k in ["nav_seed", "jet_seed", "compensate"]]
    ref["hold"].update(nav_seed=nav, jet_seed=jet, compensate=on)
    if proactive:
        from pulse_peaks import value

        ref["hold"]["proactive"] = True
        crest = early = sat = coils = 0
    if hard:
        ref["hold"]["hard"] = True
        failures = conflicts = 0
    ns = js = 1.0
    if stress:
        seeds = [
            tuple(map(int, v.generate_state(2) % 2147483648))
            for v in np.random.SeedSequence(20270419).spawn(120)
        ]
        index = seeds.index((nav, jet))
        level, kind = divmod(index // 10, 4)
        factor = (1.5, 2, 3)[level]
        ns = factor if kind in (1, 3) else 1.0
        js = factor if kind in (2, 3) else 1.0
        offset = (
            (50, 150, 300)[level] * (1 if index % 2 else -1) if kind in (0, 3) else 0
        )
        ref["deputy"]["altitude_km"] += offset / 1000
        base = "1ba024ba41ae49078b1014464562629b"
        ref["hold"]["target_rtn_m"] = json.loads(
            db.execute(
                "SELECT payload FROM telemetry WHERE run=? and stream='relative' and seq=0",
                (base,),
            ).fetchone()[0]
        )["target_rtn_m"]
        for k in ("range_sigma_m", "position_sigma_m", "velocity_sigma_m_s"):
            ref["hold"][k] *= ns
        for k in ("thrust_pct", "axis_deg", "open_ms", "close_ms", "rise_ms"):
            ref["hold"][k] *= js
    if degrade:
        ref["hold"]["degrade"] = True
    elif "degrade" in cfg["hold"]:
        ref["hold"]["degrade"] = False
    events = []
    last = "hold"
    since = 0
    if extended or "extended" in cfg["hold"]:
        ref["hold"]["extended"] = extended
    if extended:
        from Basilisk.utilities.orbitalMotion import rv2hill
    assert cfg == ref

    def rows(stream):
        for i, (seq, t, s) in enumerate(
            db.execute(
                "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
                (run, stream),
            )
        ):
            assert i == seq and t == 2 * i * 10**9
            yield json.loads(s)

    rng = np.random.default_rng(nav)
    gen = np.random.default_rng(jet)
    devices = []
    for _ in range(2):
        g = 1 + np.clip(gen.normal(), -3, 3) * 0.01 * js
        y, z = np.tan(np.radians(np.clip(gen.normal(size=2), -3, 3) * 0.1 * js))
        devices.append((g, np.array([1.0, y, z]) / math.hypot(1, y, z)))
    errors = []
    ranges = []
    protection = []
    moments = []
    raw = []
    used = 0
    ve = 220 * 9.80665
    for i, (c, d, f) in enumerate(
        zip(rows("chief"), rows("deputy"), rows("relative"), strict=True)
    ):
        assert c["time_ns"] == d["time_ns"] == 2 * i * 10**9
        r = np.array(c["r_n_m"])
        dr = d["r_n_m"] - r
        R = r / math.hypot(*r)
        N = np.cross(r, c["v_n_m_s"])
        N /= math.hypot(*N)
        x = np.array([R, np.cross(N, R), N]) @ dr
        if extended:
            rho, rate = rv2hill(
                r,
                np.asarray(c["v_n_m_s"]),
                np.asarray(d["r_n_m"]),
                np.asarray(d["v_n_m_s"]),
            )
            assert abs(rho - f["r_rtn_m"]).max() < 1e-7
            assert abs(rate - f["v_rtn_m_s"]).max() < 1e-8
        if not i:
            target = np.asarray(ref["hold"]["target_rtn_m"]) if stress else x.copy()
            if stress:
                assert abs(math.hypot(*(x - target)) - abs(offset)) < 1e-6
        if stress:
            assert np.array_equal(target, f["target_rtn_m"])
        e = math.hypot(*(x - target))
        dist = math.hypot(*dr)
        assert abs(e - f["error_m"]) < 1e-7 and abs(dist - f["range_m"]) < 1e-7
        assert f["safety"]["range_alert"] == (dist < 11850) and f["safety"][
            "error_alert"
        ] == (e > 500)
        errors.append(e)
        ranges.append(dist)
        protection.append(d["power"]["protected"])
        curr = np.array([a["r_n_m"] + a["v_n_m_s"] for a in (c, d)])
        if not i:
            prev = curr
        if i != 1:
            noise = rng.normal(size=(2, 6)) * [0.1, 0.1, 0.1, 0.001, 0.001, 0.001] * ns
            bias = rng.normal() * 0.05 * ns
        fix = f["navigation"]
        assert (
            fix["source_seq"] == max(i - 1, 0)
            and abs(prev + noise - fix["orbit_fixes"]).max() < 1e-7
        )
        assert abs(fix["range_m"] - ranges[max(0, i - 1)] - bias) < 1e-7
        prev = curr
        if not i:
            continue
        if degrade:
            state = f["recovery"]["degradation"]
            stage = state["stage"]
            assert stage in ("hold", "release", "drift", "reform")
            if stage != last:
                since = 2 * (i - 1)
                events.append((since, stage, state["reason"]))
                last = stage
            assert state["since_s"] == since
        if proactive:
            if hard:
                failures += bool(f["recovery"].get("constraint_failure"))
                g = f["safety"]["forecast"]
                if g and g["epoch_s"] == 2 * i - 2 and g.get("hard"):
                    conflicts += g["conflict"]
                    if not g["conflict"]:
                        assert (
                            g["predicted_peak_m"] <= 500
                            and g["predicted_min_m"] >= 11850
                        )
            pred = f["prediction"]
            assert pred["early"] == any(
                t is not None and t < 600 for t in pred["eta_s"]
            )
            early += int(pred["early"])
            sat += int(max(map(abs, d["wheels"]["speed_rad_s"])) >= 399.9)
            coils += d["wheels"]["coil_w"] / 1800
            a, b = f["valves"]
            assert bool(a["width_s"]) == bool(b["width_s"])
            assert (
                abs(
                    a["width_s"] / 2
                    + a["hardware"]["offset_s"]
                    - b["width_s"] / 2
                    - b["hardware"]["offset_s"]
                )
                < 1e-8
            )
            p, q = a["profile"], b["profile"]
            x0, _, z0 = a["hardware"]["axis_b"]
            X, _, Z = b["hardware"]["axis_b"]
            for t in {t for t, _ in p + q}:
                u, v = value(p, t), value(q, t)
                crest = max(crest, 250 * math.hypot(u * z0 - v * Z, v * X - u * x0))
        forces = []
        impulse = 0
        for u, (gain, axis) in zip(f["valves"], devices, strict=True):
            h = u["hardware"]
            assert (
                abs(gain - h["gain"]) < 1e-12 and abs(axis - h["axis_b"]).max() < 1e-10
            )
            if u["width_s"]:
                ms = np.array([h[k] for k in ["open_s", "close_s", "rise_s"]]) * 1e3
                assert (
                    abs(
                        ms
                        - [40, 30, 80]
                        - np.clip(gen.normal(size=3), -3, 3) * [2, 2, 4] * js
                    ).max()
                    < 1e-8
                )
            area = sum(
                (b - a) * (p + q) / 2
                for (a, p), (b, q) in zip(u["profile"], u["profile"][1:])
            )
            assert abs(area - u["impulse_ns"]) < 1e-9
            forces.append(axis * area / 2)
            impulse += area
        torque = np.cross([0, 0.25, 0], forces[0] - forces[1])
        assert (
            abs(torque - f["jet_torque_nm"]).max() < 1e-9
            and abs(sum(forces) - f["force_b_n"]).max() < 1e-9
        )
        raw.append(math.hypot(*torque))
        torque[2] -= f["planned_yaw_nm"]
        moments.append(math.hypot(*torque))
        used += impulse / ve
        assert (
            abs(f["fuel_left_kg"] - (2 - used)) < 1e-8
            and abs(f["delta_v_m_s"] - ve * math.log(80 / (80 - used))) < 1e-7
        )
    db.close()
    assert len(errors) == 6001
    releases = np.flatnonzero(np.diff(np.array(protection, int)) == -1) + 1
    start = int(releases[1]) if len(releases) >= 2 else None
    stable = (
        max(start, 1 + max((j for j, e in enumerate(errors) if e > 1), default=-1))
        if start
        else None
    )
    ok = stable is not None and stable <= 5970
    return dict(
        **(
            dict(
                trigger_s=events[0][0] if events else "",
                events="|".join(f"{t}:{a}:{b}" for t, a, b in events),
            )
            if degrade
            else {}
        ),
        **(
            dict(
                sample=index + 1,
                kind=("orbit", "navigation", "jets", "combined")[kind],
                level=level + 1,
                offset_m=offset,
                nav_scale=ns,
                jet_scale=js,
                peak_s=2 * int(np.argmax(errors)),
                closest_s=2 * int(np.argmin(ranges)),
                passed=int(
                    ok
                    and max(errors) <= 500
                    and min(ranges) >= 11850
                    and 2 - used >= 0.1 - 1e-10
                ),
            )
            if stress
            else {}
        ),
        **(dict(fallback_s=failures * 2, conflicts=conflicts) if hard else {}),
        **(
            dict(pulse_mNm=crest, early_s=early * 2, sat_s=sat * 2, coil_wh=coils)
            if proactive
            else {}
        ),
        nav=nav,
        jet=jet,
        compensate=int(on),
        releases=len(releases),
        second_s=start and 2 * start,
        catch_s=2 * (stable - start) if ok else None,
        stable=int(ok),
        success=int(ok and 2 - used >= 0.1 - 1e-10),
        min_m=min(ranges),
        unsafe=int(min(ranges) < 11850),
        max_m=max(errors),
        final_m=errors[-1],
        peak_extra_mNm=max(moments) * 1000,
        peak_total_mNm=max(raw) * 1000,
        fuel_kg=2 - used,
        run=run,
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run without -O to enable checks")
    from concurrent.futures import ProcessPoolExecutor

    extended = "--extended" in sys.argv
    degrade = extended or "--degrade" in sys.argv
    stress = degrade or "--stress" in sys.argv
    hard = stress or "--hard" in sys.argv
    proactive = hard or "--proactive" in sys.argv
    with (
        (Path(__file__).resolve().parents[2]/"docs/engineering/formation-v4/audit_pairs.py")
        .with_name(
            "extended-120.csv"
            if extended
            else "degrade-120.csv"
            if degrade
            else "stress-120.csv"
            if stress
            else "hard-60.csv"
            if hard
            else "proactive-60.csv"
            if proactive
            else "paired-30.csv"
        )
        .open() as stream
    ):
        entries = list(csv.DictReader(stream))
    count = 120 if stress else 60
    assert len(entries) == count
    seeds = np.random.SeedSequence(20261222).spawn(30)
    if proactive:
        seeds += np.random.SeedSequence(20270123).spawn(30)
    if stress:
        seeds = np.random.SeedSequence(20270419).spawn(120)
    with ProcessPoolExecutor(max_workers=4) as pool:
        for i, result in enumerate(
            pool.map(
                audit,
                [sys.argv[1]] * count,
                [e["run"] for e in entries],
                [proactive] * count,
                [hard] * count,
                [stress] * count,
                [degrade] * count,
                [extended] * count,
            )
        ):
            assert (result["nav"], result["jet"]) == tuple(
                seeds[i if proactive else i // 2].generate_state(2) % 2147483648
            )
            assert result["compensate"] == (1 if proactive else i % 2)
            for k, v in result.items():
                value = entries[i][k]
                if isinstance(v, float):
                    assert math.isclose(float(value), v, abs_tol=1e-8)
                else:
                    assert value == ("" if v is None else str(v))
            print(i + 1, result["run"], "OK")
