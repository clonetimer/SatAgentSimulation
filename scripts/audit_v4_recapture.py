"""用途为逐帧核对 V4 四星编队失形、重新捕获和滚动七天燃料消耗。
参数包括归档数据库、运行编号、证据目录和可选的同工况对照记录。
输出为事件、逐日及逐周 CSV 明细和 summary.json 汇总。
"""

import argparse
import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np

if __package__:
    from .audit_v4_geometry import verify
else:
    from audit_v4_geometry import verify


STEP = 5
DAY = 86400 // STEP
ORBIT = 5680 // STEP


def runs(mask):
    """Half-open contiguous True intervals; do not bridge short excursions."""
    changes = np.diff(np.r_[False, mask, False].astype(np.int8))
    return list(
        zip(np.flatnonzero(changes == 1), np.flatnonzero(changes == -1), strict=True)
    )


def episodes(good):
    failures = runs(~good)
    state = np.zeros(len(good), dtype=np.int8)
    events = {}
    confirmed = []
    longest = 0
    for i, (a, b) in enumerate(failures):
        stop = failures[i + 1][0] if i + 1 < len(failures) else len(good)
        state[a:b] = 1
        events[a] = "loss"
        # A failure still open at the last sample is right-censored.
        longest = max(longest, min(b, len(good) - 1) - a)
        if b == len(good):
            continue
        events[b] = "return"
        state[b:stop] = 2
        if b + ORBIT < stop:
            confirmed.append(b + ORBIT)
            events[b + ORBIT] = "confirmed"
            state[b + ORBIT : stop] = 3
    summary = dict(
        confirm_window_s=ORBIT * STEP,
        first_loss_s=failures[0][0] * STEP if failures else None,
        first_return_s=failures[0][1] * STEP
        if failures and failures[0][1] < len(good)
        else None,
        first_confirmed_s=confirmed[0] * STEP if confirmed else None,
        last_confirmed_s=confirmed[-1] * STEP if confirmed else None,
        loss_count=len(failures),
        capture_count=len(confirmed),
        longest_loss_s=longest * STEP,
        open_loss_s=failures[-1][0] * STEP
        if failures and failures[-1][1] == len(good)
        else None,
        locked=bool(state[-1] in (0, 3)),
    )
    return summary, events, state


def metrics(data, begin, end, include_initial=False):
    # For day 52–63 follow the original R1 interval (51 days, 63 days].
    ix = slice(begin + int(not include_initial), end + 1)
    valid = data["good"][ix]
    loss = runs(~valid)
    gap = data["gap"][ix]
    lengths = data["lengths"][:, ix]
    ref = data["nominal"]
    return dict(
        frames=valid.size,
        qualified=int(valid.sum()),
        qualified_pct=100 * valid.mean(),
        worst_pct=data["errors"][ix].max(),
        min_sample_m=lengths.min(),
        min_swept_m=gap.min(),
        closest_step_end_s=(gap.argmin() + ix.start) * STEP,
        first_bad_s=(loss[0][0] + ix.start) * STEP if loss else None,
        last_bad_s=(loss[-1][1] + ix.start - 1) * STEP if loss else None,
        longest_observed_loss_s=max(
            (min(b, len(valid) - 1) - a for a, b in loss), default=0
        )
        * STEP,
        shots=data["shots"][:, ix].sum(axis=1).tolist(),
        fuel_g=(1000 * (data["fuel"][:, end] - data["fuel"][:, begin])).tolist(),
        max_edge_error_pct=[
            100 * abs(d / target - 1).max()
            for d, target in zip(lengths, ref, strict=True)
        ],
    )


def clearance_bound(meta, data):
    """Bound the possible departure from a relative chord between samples.

    This is a model-based check independent of the controller's interpolator.
    For an acceleration bounded by A, the chord interpolation error is at
    most A dt² / 8. First bound each spacecraft, then bound *relative*
    acceleration using the central-field gradient along the intersatellite
    segment. The J2 term and all six nozzles are bounded in absolute value.
    """
    mu, radius = meta["earth_mu_m3_s2"], meta["earth_radius_m"]
    specs = meta["config"]["satellites"]
    jet = max(
        6 * s["thrust_limit_n"] / (s["mass_kg"] - s["propellant_kg"]) for s in specs
    )
    # The V4 Earth field uses only the fully normalized degree-2 zonal term.
    model = Path(__file__).resolve().parents[1] / "src/sat_sim/orbit/earth-j2.txt"
    terms = [row for row in csv.reader(model.read_text().splitlines()) if row[0] == "2"]
    assert terms and terms[0][1] == "0"
    assert all(float(x) == 0 for row in terms[1:] for x in row[2:4])
    j2 = np.sqrt(5) * abs(float(terms[0][2]))
    g0 = mu / radius**2
    # Each J2 multiplier |1-5u| or |3-5u| <= 4 for u = z²/r² in [0,1].
    offset = 6 * j2 * g0 + jet
    accel = g0 + offset
    v = data["max_speed_m_s"]
    r_min = min(np.min(np.linalg.norm(r, axis=1)) for r in data["positions"])
    radial_floor = r_min - v * STEP - accel * STEP**2 / 2
    max_gap = data["lengths"].max() + accel * STEP**2 / 4
    # A first crossing of the reference sphere would contradict this bound.
    assert radial_floor - max_gap > radius
    relative_accel = 2 * mu / radius**3 * max_gap + 2 * offset
    deviation = relative_accel * STEP**2 / 8
    floor = float(data["gap"].min() - deviation)
    assert floor >= 100
    return dict(
        max_sample_speed_m_s=v,
        min_sample_radius_m=r_min,
        max_chord_departure_m=deviation,
        min_distance_lower_bound_m=floor,
        # Outside the reference sphere the central-field Jacobian has norm
        # <= 2 mu/R³. Factoring 1.5 J2 mu R²/r⁵ from the zonal Jacobian
        # leaves four terms bounded by 30, 20, 4 and 2 respectively.
        gravity_gradient_bound_s2=(2 + 84 * j2) * mu / radius**3,
    )


def orbit_error_bound(meta, data, bounds, start, end):
    """Conservative edge-error envelope during a confirmation orbit.

    The closest point of a chord may be inside its interval. A bound based
    on just the two endpoint lengths would miss that minimum. The coarse
    distance check already puts every baseline outside the Earth, so here
    the differential field and the actual firing intervals give a tighter
    bound on the deviation from each relative chord.
    """
    left, right = np.triu_indices(4, 1)
    times = slice(start, end + 1)
    edge = data["positions"][left, times] - data["positions"][right, times]
    start_vec = edge[:, :-1]
    delta = np.diff(edge, axis=1)
    w = np.clip(
        -np.sum(start_vec * delta, axis=2)
        / np.maximum(np.sum(delta**2, axis=2), 1e-24),
        0,
        1,
    )
    low = np.linalg.norm(start_vec + w[..., None] * delta, axis=2)
    lengths = data["lengths"][:, times]
    high = np.maximum(lengths[:, :-1], lengths[:, 1:])
    max_dist = high + bounds["max_chord_departure_m"]
    # A profile is recorded on the end frame. Bound even overlapping jets
    # by the number of recorded firings times the nominal nozzle limit.
    jet = np.array(
        [
            s["thrust_limit_n"] / (s["mass_kg"] - s["propellant_kg"])
            for s in meta["config"]["satellites"]
        ]
    )
    applied = jet[:, None] * data["shots"][:, start + 1 : end + 1]
    accel = bounds["gravity_gradient_bound_s2"] * max_dist
    deviation = (accel + applied[left] + applied[right]) * STEP**2 / 8
    ref = data["nominal"][:, None]
    return (
        100
        * np.maximum(1 - (low - deviation) / ref, (high + deviation) / ref - 1).max()
    )


def orbit_metrics(meta, data, bounds, u, start):
    """Measure an additional revolution without using a truncated tail."""
    end = start + ORBIT
    if end >= len(u):
        return None
    section = slice(start, end + 1)
    assert u[end] - u[start] >= 2 * np.pi
    return dict(
        phase_deg=np.degrees(u[end] - u[start]),
        worst_pct=data["errors"][section].max(),
        between_samples_upper_pct=orbit_error_bound(meta, data, bounds, start, end),
    )


def evaluate(meta, data, evidence):
    auto = meta["config"].get("auto_recapture", False)
    good = data["good"]
    end = len(good) - 1
    summary, events, states = episodes(good)
    if auto:
        assert meta["recapture"] == summary, (meta["recapture"], summary)
        assert np.array_equal(data["states"], states)
        assert data["events"] == events
        reported = meta["geometry_result"]
        assert abs(reported["qualified_pct"] - 100 * good.mean()) < 1e-8
        assert abs(reported["min_swept_m"] - data["gap"].min()) < 1e-7
        assert np.max(abs(reported["fuel_g"] - 1000 * data["fuel"][:, -1])) < 1e-7
    assert data["gap"].min() >= 100
    # Verify an entire chief revolution, independently of the fixed 5,680 s
    # confirmation time. The chief's instantaneous orbital frame gives u.
    r = data["positions"][0]
    h = np.cross(r, data["chief_velocity"])
    x = r / np.linalg.norm(r, axis=1)[:, None]
    z = h / np.linalg.norm(h, axis=1)[:, None]
    u = np.unwrap(np.arctan2(x[:, 2], np.cross(z, x)[:, 2]))
    assert np.all(np.diff(u) > 0)
    bounds = clearance_bound(meta, data)
    locks = dict(runs(states == 3))
    periods = []
    with (evidence / "events.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        table = csv.writer(handle)
        table.writerow(
            "原始帧 时刻_s 事件 最大偏差_pct 帧间最近_m 12_m 13_m 14_m 23_m 24_m 34_m".split()
        )
        for i, kind in sorted(events.items()):
            if kind == "confirmed":
                start = i - ORBIT
                assert good[start : i + 1].all()
                # Capture requires an unbroken orbit ending at i. Check a
                # separate orbit *after* i, even if there is a relapse.
                stop = locks[i]
                periods.append(
                    dict(
                        start_s=start * STEP,
                        confirmed_s=i * STEP,
                        **orbit_metrics(meta, data, bounds, u, start),
                        following_orbit=orbit_metrics(meta, data, bounds, u, i),
                        next_loss_s=stop * STEP if stop <= end else None,
                        last_inside_s=(stop - 1) * STEP,
                    )
                )
            table.writerow(
                [
                    i,
                    i * STEP,
                    kind,
                    data["errors"][i],
                    data["gap"][i],
                    *data["lengths"][:, i],
                ]
            )
    result = dict(
        archive=meta["id"],
        case=meta["config"]["natural_case"],
        engine=meta["engine"],
        version=meta["version"],
        auto_recapture=auto,
        streams=len(meta["members"]) + 1,
        full=metrics(data, 0, end, True),
        between_samples=bounds,
        capture=summary,
        confirmed_intervals=periods,
        decision_reasons=data["reasons"],
        prefix_sha256=data["prefix"],
    )
    if end >= 63 * DAY:
        result["days_52_63"] = metrics(data, 51 * DAY, 63 * DAY)
    return result


def compare_until_dispatch(db, meta, reference_id):
    """Establish identical plant states until the first post-loss decision."""
    baseline = json.loads(
        db.execute("SELECT metadata FROM runs WHERE id=?", (reference_id,)).fetchone()[
            0
        ]
    )
    assert meta["version"] == baseline["version"]
    a, b = meta["config"].copy(), baseline["config"].copy()
    assert a.pop("auto_recapture", False) and not b.pop("auto_recapture", False)
    assert a == b
    t = meta["recapture"]["first_loss_s"]
    assert t is not None
    matched = {}
    for stream in [*meta["members"], "relative"]:
        # The command is in the relative stream at dispatch; body telemetry
        # does not include the effects of that decision until the next frame.
        last = t // STEP - 1 if stream == "relative" else ((t + 479) // 480) * 96
        count, delta = db.execute(
            """SELECT count(*), sum(x.payload!=y.payload)
               FROM telemetry x JOIN telemetry y
               ON y.run=? AND y.stream=x.stream AND y.seq=x.seq
               WHERE x.run=? AND x.stream=? AND x.seq<=?""",
            (reference_id, meta["id"], stream, last),
        ).fetchone()
        assert count == last + 1 and delta == 0, (stream, count, last, delta)
        matched[stream] = dict(frames=count, last_s=last * STEP)
    return dict(archive=reference_id, matched=matched)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("run")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--prefix", type=Path, help="同策略 63 天复验的 summary.json")
    parser.add_argument("--reference", help="同配置、同时长的原安全优先基准归档编号")
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("请开启 Python 断言")
    args.directory.mkdir(exist_ok=True, parents=True)
    data = {}
    with (
        closing(
            sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db,
        (args.directory / "daily.csv").open(
            "w", encoding="utf-8-sig", newline=""
        ) as daily,
        (args.directory / "weekly.csv").open(
            "w", encoding="utf-8-sig", newline=""
        ) as weekly,
    ):
        meta = json.loads(
            db.execute("SELECT metadata FROM runs WHERE id=?", (args.run,)).fetchone()[
                0
            ]
        )
        assert meta["config"]["safety_first"] and not meta.get("stop_reason")
        assert meta["gravity"] == "earth_j2" and meta["engine"] == "Basilisk"
        d, w = csv.writer(daily), csv.writer(weekly)
        d.writerow(
            "组别 策略 天 合格率_pct 最大偏差_pct 最近距离_m 点火次数 二号_g 三号_g 四号_g".split()
        )
        w.writerow(
            "组别 策略 星号 点火次数 冲量_Ns 耗油_g 起始_s 结束_s 最高七天_g 日均_g".split()
        )
        verify(db, meta, True, d, w, capture=data)
        if args.reference:
            comparison = compare_until_dispatch(db, meta, args.reference)
    result = evaluate(meta, data, args.directory)
    if args.reference:
        result["matching_initial_history"] = comparison
    if args.prefix:
        before = json.loads(args.prefix.read_text(encoding="utf-8"))
        assert before["full"]["frames"] == 63 * DAY + 1
        assert (
            before["case"] == result["case"]
            and before["auto_recapture"] == result["auto_recapture"]
        )
        assert before["prefix_sha256"] == result["prefix_sha256"]
        assert before["days_52_63"] == result["days_52_63"]
        result["matched_prefix_archive"] = before["archive"]
    body = json.dumps(
        result, indent=2, ensure_ascii=False, allow_nan=False, default=int
    )
    (args.directory / "summary.json").write_text(body + "\n", encoding="utf-8")
    print(body, flush=True)


if __name__ == "__main__":
    main()
