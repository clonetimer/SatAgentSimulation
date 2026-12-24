# 用途：Read-only V4 reconstruction check. Usage: audit_reconfig.py DB RUN_ID [CLOSED_ID]. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Read-only V4 reconstruction check. Usage: audit_reconfig.py DB RUN_ID [CLOSED_ID]."""

from pathlib import Path
import sqlite3
import json
import sys
import numpy as np
from scipy.spatial.transform import Rotation as R


def stream(db, run, role):
    for i, (seq, t, data) in enumerate(
        db.execute(
            "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
            (run, role),
        )
    ):
        assert i == seq and t == i * 10**9
        obj = json.loads(data)
        if role != "relative":
            assert obj["time_ns"] == t
        yield obj


def target(mu, cfg, t):
    a, e, inc, node, w, M = np.add(
        cfg["chief"]["classic_m_rad"], cfg["target_difference"]
    )
    M += np.sqrt(mu / a**3) * t
    E = M
    for _ in range(10):
        E -= (E - e * np.sin(E) - M) / (1 - e * np.cos(E))
    rotate = R.from_euler("ZXZ", [node, inc, w])
    velocity = (
        rotate.apply([-np.sin(E), np.sqrt(1 - e * e) * np.cos(E), 0.0])
        * np.sqrt(mu / a)
        / (1 - e * np.cos(E))
    )
    return velocity, rotate.apply(
        [a * (np.cos(E) - e), a * np.sqrt(1 - e**2) * np.sin(E), 0.0]
    )


def norm(x):
    return np.linalg.norm(x)


def zonal_orbit(meta):
    """Independent fixed-step RK4 check of target and unforced spacecraft."""
    cfg = meta["config"]
    mu = meta["earth_mu_m3_s2"]
    coeff = -np.sqrt(5) * (-4.841692638330e-4)
    assert abs(coeff - cfg["j2_coeff"]) < 1e-15
    k = 1.5 * coeff * meta["earth_radius_m"] ** 2

    def acc(r):
        x, y, z = r
        rr = r @ r
        q = k / rr
        scale = -mu / rr**1.5
        f = 1 + q * (1 - 5 * z * z / rr)
        return scale * np.array([x * f, y * f, z * (f + 2 * q)])

    def advance(r, v, dt):
        a = acc(r)
        b = acc(r + dt / 2 * v)
        c = acc(r + dt / 2 * (v + dt / 2 * a))
        d = acc(r + dt * (v + dt / 2 * b))
        return r + dt * v + dt**2 / 6 * (a + b + c), v + dt / 6 * (
            a + 2 * b + 2 * c + d
        )

    return acc, advance


def audit(db, run):
    meta = json.loads(
        db.execute("select metadata from runs where id=?", (run,)).fetchone()[0]
    )
    cfg = meta["config"]
    assert (
        cfg["controller"] == "spacecraftReconfig" and cfg["hold"]["torque_nm"] == 0.06
    )
    burns = cfg["burns"]
    total = np.zeros(2)
    checks = [dict(impulse=0.0, max_angle=0.0, max_axis=0.0, peak=0.0) for b in burns]
    streams = (stream(db, run, role) for role in ["chief", "deputy", "relative"])
    worst = np.zeros(6)
    samples = []
    reported = []
    max_rate_gap = 0.0
    zonal = cfg.get("j2", False)
    assert (meta["gravity"] == "earth_j2") == zonal
    prior = None
    ballistic = np.zeros(2)
    if zonal:
        acc, advance = zonal_orbit(meta)
        desired_v, desired = target(meta["earth_mu_m3_s2"], cfg, 0)
        from check_reference import trajectory

        independent = trajectory(meta, desired, desired_v)
        max_target = (0.0, 0)
    decisions = []
    widths = np.zeros((len(burns), 2))
    previous = False
    peak_torque = 0.0
    for i, (a, b, h) in enumerate(zip(*streams, strict=True)):
        pos = np.array(a["r_n_m"])
        z = np.cross(pos, a["v_n_m_s"])
        z /= norm(z)
        x = pos / norm(pos)
        basis = np.stack([x, np.cross(z, x), z])
        if zonal:
            if i:
                desired, desired_v = independent[i, :3], independent[i, 3:]
                for role, craft in enumerate((a, b)):
                    if role == 0 or not h["thrust_n"]:
                        exp_r, exp_v = advance(*prior[role], 1.0)
                        ballistic = np.maximum(
                            ballistic,
                            [
                                norm(exp_r - craft["r_n_m"]),
                                norm(exp_v - craft["v_n_m_s"]),
                            ],
                        )
            prior = [(np.array(c["r_n_m"]), np.array(c["v_n_m_s"])) for c in (a, b)]
        else:
            desired_v, desired = target(meta["earth_mu_m3_s2"], cfg, i)
        delta = basis @ (b["r_n_m"] - desired)
        rate = np.linalg.norm(np.cross(pos, a["v_n_m_s"])) / (pos @ pos)

        # Derive the basis rate from the chief acceleration.
        normal_rate = (acc(pos) @ z) / (basis[1] @ a["v_n_m_s"]) if zonal else 0

        def rotating(dr, dv):
            return basis @ dv - np.cross([normal_rate, 0, rate], basis @ dr)

        gap = norm(basis @ (desired - pos) - h["target_rtn_m"])
        if zonal:
            max_target = max(max_target, (gap, i))
        assert gap < 1e-4, (i, gap)
        assert norm(basis @ (b["r_n_m"] - pos) - h["r_rtn_m"]) < 1e-7

        actual_v = rotating(b["r_n_m"] - pos, np.subtract(b["v_n_m_s"], a["v_n_m_s"]))
        residual = rotating(b["r_n_m"] - desired, b["v_n_m_s"] - desired_v)
        max_rate_gap = max(max_rate_gap, norm(actual_v - h["v_rtn_m_s"]))
        if "error_v_rtn_m_s" in h:
            max_rate_gap = max(
                max_rate_gap,
                norm(residual - h["error_v_rtn_m_s"]),
                norm(actual_v - residual - h["target_v_rtn_m_s"]),
                abs(norm(residual) - h["speed_error_m_s"]),
            )
        m = h["maneuver"]
        reference = R.identity()
        idx = None
        for j, burn in enumerate(burns):
            if (
                burn.get("reference_s", burn["center_s"] - cfg["lead_s"])
                <= i
                < burn["center_s"]
                + burn["width_s"] / 2
                + cfg["hold"]["close_s"]
                + cfg["hold"]["fall_s"]
                + cfg["step_s"]
            ):
                idx = j
                reference = R.from_mrp(burn["sigma_rn"])
        assert m["number"] == (0 if idx is None else idx + 1)
        actual = R.from_mrp(b["sigma_bn"])
        angle = np.rad2deg((actual.inv() * reference).magnitude())
        axis_err = np.rad2deg(
            2
            * np.arcsin(
                norm(actual.as_matrix()[:, 0] - reference.as_matrix()[:, 0]) / 2
            )
        )
        ready = bool(angle <= 1 and np.rad2deg(norm(b["omega_bn_b_rad_s"])) <= 0.01)
        assert m["ready"] == ready
        torque = norm(h["actuator_nm"])
        peak_torque = max(peak_torque, torque)
        assert torque <= 0.060000001
        assert norm(np.add(h["actuator_nm"], b["wheels"]["motor_nm"])) < 1e-10
        if "hold_check" in h:
            check = h["hold_check"]
            assert ready and idx is None
            if "distance_m" in check:
                assert abs(check["distance_m"][0] - h["error_m"]) < 1e-8
                inside = (
                    max(check["distance_m"]) < 0.65
                    and check["inertial_speed_error_m_s"] < 0.001
                )
                assert (check["action"] == "coast") == inside
            if check["action"] == "below_minimum":
                assert check["requested_width_s"] < cfg["hold"]["min_pulse_s"]
            decisions.append((i, check))
        impulse = 0.0
        for k, valve in enumerate(h["valves"]):
            if valve["width_s"]:
                assert idx is not None and previous
                widths[idx, k] += valve["width_s"]
            area = 0.0
            for (t0, u), (t1, v) in zip(valve["profile"], valve["profile"][1:]):
                assert t1 >= t0 and 0 <= max(u, v) <= 0.50000001
                area += (t1 - t0) * (u + v) / 2
                if u > 0 or v > 0:
                    assert idx is not None and previous
                    row = checks[idx]
                    row.setdefault("ignition", t0)
                    row["cutoff"] = t1
                    if u == 0 and v > 0:
                        assert abs(valve["ignition_s"] - t0) < 1e-8
            total[k] += area
            assert abs(total[k] - valve["total_ns"]) < 1e-9
            assert abs(area - h["jets_n"][k]) < 1e-9
            impulse += area
        if impulse:
            row = checks[idx]
            row["impulse"] += impulse
            row["peak"] = max(row["peak"], impulse)
            row["max_angle"] = max(row["max_angle"], angle)
            row["max_axis"] = max(row["max_axis"], axis_err)
            for event in h["events"]:
                event_att = R.from_mrp(event[1:4])
                row["max_angle"] = max(
                    row["max_angle"],
                    np.rad2deg((event_att.inv() * reference).magnitude()),
                )
        if ready and idx is not None:
            checks[idx].setdefault("aligned", i)
        if ready and idx is None:
            for row in checks:
                if "cutoff" in row:
                    row.setdefault("restored", i)
        used = sum(total) / (cfg["hold"]["isp_s"] * 9.80665)
        worst = np.maximum(
            worst,
            [
                norm(delta - h["error_rtn_m"]),
                abs(norm(delta) - h["error_m"]),
                abs(angle - m["error_deg"]),
                abs(axis_err - h["pointing_deg"]),
                abs(h["thrust_n"] - impulse),
                abs(used - h["fuel_used_kg"]),
            ],
        )
        samples.append(
            [norm(delta), norm(actual_v), norm(residual), angle, impulse, used, torque]
        )
        reported.append([h["error_m"], h.get("speed_error_m_s", norm(residual))])
        previous = ready
    assert i == cfg["duration_s"] and i + 1 == meta["frame_count"]
    if zonal:
        print("continuous target peak m and frame", max_target)
    print("worst unforced step position and velocity gaps", ballistic)
    assert np.all(ballistic < [1e-6, 1e-8])
    print("max gaps", worst, "speed gap", max_rate_gap)
    assert max_rate_gap < (1e-7 if zonal else 1e-8)
    stats = np.asarray(samples)
    end = stats[-601:]
    print("last 600 s peaks", end.max(axis=0))
    print("terminal", stats[-1], "velocity", actual_v, "error", residual)
    if cfg.get("terminal"):
        assert [b["kind"] for b in burns[3:5]] == ["intercept", "brake"]
        assert burns[4]["planned_at_s"] == checks[3]["restored"]
        enter = np.flatnonzero(stats[:, 0] >= 1)[-1] + 1
        print("within 1m until end", enter, "duration", i - enter)
        print(
            "speed error below 1 mm/s from",
            np.flatnonzero(stats[:, 2] >= 0.001)[-1] + 1,
        )
        if i == 12000:
            assert enter <= 11400 and max(end[:, 2]) < 0.001
            assert max(end[:, 4]) == 0.0
        else:
            start = checks[4]["restored"]
            raw = np.asarray(reported)
            print(
                "archive terminal errors",
                raw[-1],
                "hold peaks",
                raw[start:].max(axis=0),
            )
            period = (
                2
                * np.pi
                * np.sqrt(
                    cfg["chief"]["classic_m_rad"][0] ** 3 / meta["earth_mu_m3_s2"]
                )
            )
            print("period", period, "hold start", start, "duration", i - start)
            print(
                "all held peak",
                stats[start:].max(axis=0),
                "peak seq",
                start + np.argmax(stats[start:, 0]),
                "count >=1m",
                sum(stats[start:, 0] >= 1),
            )
            for j in range(int((i - start) // period) + 1):
                lo = start + int(np.ceil(j * period))
                hi = min(i, start + int(np.ceil((j + 1) * period)) - 1)
                interval = stats[lo : hi + 1]
                print(
                    "window",
                    lo,
                    hi,
                    "archive peak",
                    raw[lo : hi + 1].max(axis=0),
                    "independent peak",
                    interval[:, [0, 2]].max(axis=0),
                    "over",
                    sum(interval[:, 0] >= 1),
                    "ignitions",
                    sum(lo - 1 < c["ignition"] <= hi for c in checks),
                )
            assert i - start >= 3 * period
            assert np.all(raw[start:, 0] < 1) and np.all(stats[start:, 0] < 1)
            # The 1 mm/s acquisition check applies after velocity matching.
            # Keep all burn and transfer frames in the 1 m gate and speed peaks.
            acquired = checks[-1]["restored"]
            assert max(stats[acquired:, 2]) < 0.001
    for index in [10350, 10588, 10988, 11000, 11400]:
        print(index, stats[index])
    assert np.all(
        worst
        < [1e-4 if zonal else 1e-5, 1e-4 if zonal else 1e-5, 1e-6, 5e-6, 1e-9, 1e-10]
    )
    for burn, row, width in zip(burns, checks, widths, strict=True):
        assert np.allclose(width, burn["width_s"], rtol=0, atol=1e-8)
        assert min(width) >= cfg["hold"]["min_pulse_s"]
        print(
            "command widths",
            width,
            "fuel g",
            1000 * row["impulse"] / (9.80665 * cfg["hold"]["isp_s"]),
        )
        print(burn["center_s"], row)
        assert (
            abs(
                row["ignition"]
                - (burn["center_s"] - burn["width_s"] / 2 + cfg["hold"]["open_s"])
            )
            < 1e-7
        )
        assert row["aligned"] < row["ignition"] < row["cutoff"] < row["restored"]
    print(
        "peak torque",
        peak_torque,
        "jet impulses",
        total,
        "fuel",
        used,
        "remaining",
        h["fuel_left_kg"],
        "final RTN error",
        delta,
        norm(delta),
        "final angle",
        angle,
    )
    if cfg["duration_s"] >= 172800 and cfg["terminal"]:
        verify_holding(meta, np.asarray(reported), stats, decisions, checks)
    return cfg, stats


def verify_holding(meta, raw, stats, decisions, checks):
    """Verify 30 s hold checks, scheduled burns and recovery against original events."""
    cfg = meta["config"]
    burns = cfg["burns"]
    count = meta["frame_count"]
    print("checks", len(decisions))
    next_due = checks[2]["restored"]
    cursor = 3
    for seq, check in decisions:
        assert seq == next_due, (seq, next_due)
        action = check["action"]
        next_due = seq + 30
        if action != "coast":
            print("decision", seq, check)
        if action not in {"intercept", "brake"}:
            continue
        burn = burns[cursor]
        assert (seq, action) == (burn["planned_at_s"], burn["kind"])
        assert check["requested_width_s"] == burn["width_s"]
        next_due = checks[cursor]["restored"]
        cursor += 1
    assert cursor == len(burns) and next_due >= count - 1
    start = checks[4]["restored"]
    period = (
        2
        * np.pi
        * np.sqrt(cfg["chief"]["classic_m_rad"][0] ** 3 / meta["earth_mu_m3_s2"])
    )
    for j in range(int((count - 1 - start) // period) + 1):
        lo = start + int(np.ceil(j * period))
        stop = min(count, start + int(np.ceil((j + 1) * period)))
        segment = raw[lo:stop]
        print(
            "orbit",
            j + 1,
            lo,
            stop - 1,
            "peak m and mm/s",
            segment[:, 0].max(),
            segment[:, 1].max() * 1000,
            "peak frame",
            lo + segment[:, 0].argmax(),
            "fuel g",
            1000 * (stats[stop - 1, 5] - stats[lo - 1, 5]),
        )
    last = checks[-1]["restored"]
    print(
        "last restored",
        last,
        "time held",
        count - 1 - last,
        "terminal peaks",
        raw[last:].max(axis=0),
    )
    print(
        "max overall speed error seq",
        start + raw[start:, 1].argmax(),
        "peak norm",
        raw[start:, 1].max(),
    )
    print("fuel since initial match g", 1000 * (stats[-1, 5] - stats[start, 5]))


def compare(db, before, after):
    baseline, a = audit(db, before)
    closed, b = audit(db, after)
    if closed.get("j2"):
        assert not baseline["j2"] and baseline["terminal"] and closed["terminal"]
        assert baseline == dict(closed, j2=False, j2_coeff=0.0, burns=baseline["burns"])
        assert baseline["burns"][:3] == closed["burns"][:3]
        print("fuel difference kg", b[-1, 5] - a[-1, 5])
        return
    assert not baseline["terminal"] and closed["terminal"]
    assert baseline == dict(closed, terminal=False, burns=closed["burns"][:3])
    plan = closed["burns"][3]["planned_at_s"]
    count, changed = db.execute(
        """SELECT count(*), sum(a.payload != b.payload)
           FROM telemetry a JOIN telemetry b ON a.seq=b.seq AND a.stream=b.stream
           WHERE a.run=? AND b.run=? AND a.seq<=?""",
        (before, after, plan),
    ).fetchone()
    assert count == (plan + 1) * 3 and changed == 0
    print("identical records", count, "additional fuel kg", b[-1, 5] - a[-1, 5])
    print("post-plan slew peaks deg", max(a[plan:, 3]), max(b[plan:, 3]))


if __name__ == "__main__":
    with sqlite3.connect(
        Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True, timeout=180
    ) as db:
        if len(sys.argv) == 4:
            compare(db, *sys.argv[2:])
        else:
            audit(db, sys.argv[2])
