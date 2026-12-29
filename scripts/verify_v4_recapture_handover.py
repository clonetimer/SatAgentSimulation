"""用途为验证 V4 编队在原策略第一次漂移或分离后再启用自主恢复的效果。
参数包括归档数据库、原 E 组归档编号、结果目录、--event 和可选的 --trace。
输出为 summary.json 和按需保存的逐帧轨迹。
从零运行原生 Basilisk，全程不重置积分器或七天账本。只读旧 E 归档，不写入工作台。
"""

import argparse
import json
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path

import numpy as np

from sat_sim.formation.fleet import FOCUS_END_S, QUARTER_S, Fleet, FleetEnv
from sat_sim.formation.recapture import Recapture
from sat_sim.formation.minfuel import INTERVAL, WEEK

if __package__:
    from .audit_v4_geometry import peak_window
    from .audit_v4_recapture import DAY, ORBIT, STEP, episodes, runs
else:
    from audit_v4_geometry import peak_window
    from audit_v4_recapture import DAY, ORBIT, STEP, episodes, runs


def recovery_details(trigger_s, error, fuel, shots):
    """Separate the legacy dispatch at handover from subsequent corrections."""
    k = (trigger_s + INTERVAL) // STEP
    week = WEEK // STEP
    good = error <= 5
    firings = np.flatnonzero(shots[k + 1 :].sum(axis=1))
    first = (k + 1 + int(firings[0])) * STEP if firings.size else None
    start = len(fuel) - 1 - 2 * DAY
    recent = fuel[start:] - fuel[start - week : len(fuel) - week]
    # The weekly ceiling and specific impulse are fixed acceptance inputs.
    credit = (38.32 - recent.min(axis=0)) * 0.220 * 9.80665
    return dict(
        first_recovery_decision_s=k * STEP,
        first_recovery_pulse_end_frame_s=first,
        initial_at_recovery=dict(
            spent_g=fuel[k].tolist(),
            preceding_week_g=(fuel[k] - fuel[k - week]).tolist(),
        ),
        end_error_pct=float(error[-1]),
        confirmed_intervals=[
            dict(
                start_s=int(a * STEP),
                confirmed_s=int((a + ORBIT) * STEP),
                last_inside_s=int((b - 1) * STEP),
                open_at_end=bool(b == len(error)),
                max_error_pct_first_orbit=float(error[a : a + ORBIT + 1].max()),
            )
            for a, b in runs(good)
            if a >= k and b - a > ORBIT
        ],
        last_48h=dict(
            spent_g=(fuel[-1] - fuel[start]).tolist(),
            shots=shots[start + 1 :].sum(axis=0).tolist(),
            qualified_pct=float(100 * good[start + 1 :].mean()),
            min_week_used_g=recent.min(axis=0).tolist(),
            max_credit_ns=credit.tolist(),
            worst_error_pct=float(error[start + 1 :].max()),
        ),
        last_burn_end_frame_s=[
            int(np.flatnonzero(column)[-1] * STEP) if column.any() else None
            for column in shots.T
        ],
    )


def compare(path, source, now, frame, charges):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:

        def raw(key, t):
            (payload,) = db.execute(
                "select payload from telemetry where run=? and stream=? and seq=?",
                (source["id"], key, t // 5),
            ).fetchone()
            return json.loads(zlib.decompress(payload))

        assert len(charges) == WEEK // INTERVAL + 1
        for key in [*source["members"], "relative"]:
            assert json.loads(json.dumps(frame[key])) == raw(key, now), key
        for i, (t, f) in enumerate(charges):
            assert t == now - WEEK + i * INTERVAL
            want = [
                1000 * (2 - raw(key, t)["propellant_kg"])
                for key in source["members"][1:]
            ]
            assert np.max(abs(f - want)) < 1e-8
    print("archive state and rolling history matched", now, len(charges), flush=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("database", type=Path)
    cli.add_argument("reference", help="安全优先 E 组原 63 或 90 天归档")
    cli.add_argument("directory", type=Path)
    cli.add_argument(
        "--trace", action="store_true", help="另存逐帧位置、燃料、点火和边长偏差"
    )
    cli.add_argument("--event", choices=("drift", "separate"), default="drift")
    args = cli.parse_args()
    if not __debug__:
        raise RuntimeError("请开启 Python 断言")
    args.directory.mkdir(parents=True, exist_ok=True)
    with closing(
        sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        meta = json.loads(
            db.execute(
                "select metadata from runs where id=?", (args.reference,)
            ).fetchone()[0]
        )
    assert meta["config"]["duration_s"] in (FOCUS_END_S, QUARTER_S)
    assert not meta.get("stop_reason")
    cfg = Fleet.model_validate(meta["config"] | dict(duration_s=QUARTER_S))
    assert cfg.natural_case == "E" and cfg.safety_first and not cfg.auto_recapture
    assert cfg.geometry_pct == 5 and cfg.step_s == 5 and cfg.j2
    n = QUARTER_S // 5 + 1
    members = meta["members"]
    h_time = None
    profiles = [[] for k in members]
    env = FleetEnv(cfg)
    try:
        f = env.reset()
        controller = Recapture(env.geometry.ledger)
        history = controller.history
        events = {}
        error = np.empty(n)
        gap = np.empty(n)
        pos = np.empty((n, 4, 3))
        fuel = np.empty((n, 4))
        shots = np.zeros((n, 4), dtype=np.uint8)
        for j in range(n):
            if j:
                f = env.step()
            t = j * 5
            assert f["time_ns"] == t * 1000000000
            g = f["relative"]["geometry"]
            error[j] = g["error_pct"]
            gap[j] = g["swept_min_m"]
            for k, key in enumerate(members):
                s = f[key]
                pos[j, k] = s["r_n_m"]
                fuel[j, k] = 1000 * (2 - s["propellant_kg"])
                pulses = s.get("pulses", [])
                shots[j, k] = len(pulses)
                for p in pulses:
                    profiles[k].append(p["profile"])
            if j % 17280 == 0:
                print(
                    "day",
                    t // 86400,
                    g["pass_pct"],
                    g["guard_mode"],
                    fuel[j].round(4),
                    history.last_lock,
                    flush=True,
                )
            if h_time is None:
                event = history.sample(t, error[j] <= 5)
                if g["guard_mode"] == args.event:
                    h_time = t
                    print("handover", t, error[j], g["weekly_used_g"], flush=True)
                    compare(args.database, meta, t, f, env.geometry.ledger.history)
                    # The original drift/separation command already belongs to this
                    # frame. Keep it; replan on the next 480 s dispatch.
                    env.geometry.recovery = controller
            else:
                event = g.get("capture_event")
            if event:
                events[j] = event
    finally:
        env.close()
    assert h_time and not shots[:, 0].any()
    out = args.directory
    # A large optional trace for independent, frame-level analysis.
    if args.trace:
        np.savez(
            out / "data.npz", pos=pos, fuel=fuel, shots=shots, error=error, gap=gap
        )
    a, b = np.triu_indices(4, 1)
    dist0 = np.array([2**0.5, 2, 2**0.5, 2**0.5, 2, 2**0.5]) * 1000
    err = np.zeros(n)
    close = np.full(n, np.inf)
    for p, q, d in zip(a, b, dist0, strict=True):
        diff = pos[:, p] - pos[:, q]
        err = np.maximum(err, 100 * abs(np.linalg.norm(diff, axis=1) / d - 1))
        u = diff[:-1]
        v = np.diff(diff, axis=0)
        k = np.clip(
            -np.einsum("ij,ij->i", u, v) / np.maximum(1e-24, (v * v).sum(1)), 0, 1
        )
        close[1:] = np.minimum(close[1:], np.linalg.norm(u + k[:, None] * v, axis=1))
        close[0] = min(close[0], np.linalg.norm(diff[0]))
    assert (
        abs(err - error).max() < 1e-7
        and abs(close - gap).max() < 1e-6
        and close.min() >= 100
    )
    good = err <= 5
    summary, full_events, _ = episodes(good)
    assert summary == history.summary() and events == full_events
    grams = []
    for k, pp in enumerate(profiles):
        area, top, _ = peak_window(pp, QUARTER_S)
        assert abs(area / (220 * 9.80665) * 1000 - fuel[-1, k]) < 1e-6
        grams.append(top / (220 * 9.80665) * 1000)
    assert max(grams) <= 38.32 + 1e-7
    result = dict(
        archive=meta["id"],
        trigger=args.event,
        trigger_s=h_time,
        ledger_samples=WEEK // INTERVAL + 1,
        trigger_worst_pct=err[h_time // 5],
        full_pct=100 * good.mean(),
        min_swept_m=close.min(),
        worst_pct=err.max(),
        shots=shots.sum(axis=0).tolist(),
        fuel_g=fuel[-1].tolist(),
        peak_week_g=grams,
        capture=summary,
        last_bad_s=int(np.flatnonzero(~good)[-1] * 5),
        days_66_90_pct=100 * good[65 * 17280 + 1 :].mean(),
        **recovery_details(h_time, error, fuel, shots),
    )
    body = json.dumps(result, ensure_ascii=False, indent=2, default=int)
    (out / "summary.json").write_text(body + "\n", encoding="utf8")
    print(body, flush=True)


if __name__ == "__main__":
    main()
