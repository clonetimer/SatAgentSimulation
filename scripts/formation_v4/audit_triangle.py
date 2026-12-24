# 用途：Read-only independent baseline reconstruction. Usage: audit_triangle.py DB RUN_ID. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Read-only independent baseline reconstruction. Usage: audit_triangle.py DB RUN_ID."""

from itertools import combinations
import json
from pathlib import Path
import sqlite3
import sys

import numpy as np


def check_wheels(frames, h, owner, last, samples, external, w):
    wheels = [f["wheels"] for f in frames]

    def field(k):
        return np.array([x[k] for x in wheels[1:]])

    rows = np.vstack([f["wheel_events"] for f in frames[1:]])
    speed = rows[:, :3]
    motor = rows[:, 3:6]
    end = np.vstack([speed[1:], field("speed_rad_s")[-1]])
    np.testing.assert_allclose(end[last], field("speed_rad_s"))
    np.testing.assert_allclose(0.002 * end[last], field("momentum_nms"))
    starts = np.r_[0, last[:-1] + 1]

    def total(x):
        return np.add.reduceat(x, starts)

    dur = h[:, None]
    body = np.vstack([w[0], samples[:-1, 4:]])
    net = 0.002 * (end - speed + samples[:, 4:] - body)
    np.testing.assert_allclose(-total(net) / 2, field("actual_nm"), atol=1e-11)
    np.testing.assert_allclose(
        total(net - motor * dur) / 2, field("mean_friction_nm"), atol=1e-11
    )
    np.testing.assert_allclose(
        total(5e-7 * (speed**2 + end**2) * dur), field("loss_j"), atol=1e-10
    )
    np.testing.assert_allclose(
        np.maximum.reduceat(np.maximum(abs(speed), abs(end)), starts, axis=0),
        field("peak_speed_rad_s"),
    )
    mag = np.cross(field("dipole_am2"), field("field_b_t"))
    np.testing.assert_allclose(mag, field("magnetic_nm"), atol=1e-13)
    assert np.linalg.norm(motor, axis=1).max() <= 0.060000001
    assert np.linalg.norm(field("dipole_am2"), axis=1).max() <= 10.000001
    assert abs(end).max() <= 400.0001
    active = field("unloading")
    print(
        "wheel peaks",
        abs(end).max(0),
        "torque",
        abs(field("actual_nm")).max(0),
        "momentum",
        abs(field("momentum_nms")).max(0),
        "friction J",
        field("loss_j").sum(0),
        "limits",
        field("speed_limited").sum(0),
        "saturated",
        field("saturated").sum(0),
        "unload seconds",
        2 * active.sum(),
        "starts",
        2 * np.flatnonzero(active & ~np.r_[False, active[:-1]])[:10],
    )
    # Balanced model uses locked stack inertia including rotors.
    inertia = np.array([8.0, 6.4, 4.8])

    def change(rate, spin):
        m = motor - spin * 1e-6
        da = (
            external
            + dur * (mag[owner] - m - np.cross(rate, inertia * rate + 0.002 * spin))
        ) / (inertia - 0.002)
        return da, m * dur / 0.002 - da

    a, e = change(body, speed)
    b, f = change(body + a / 2, speed + e / 2)
    c, g = change(body + b / 2, speed + f / 2)
    d, k = change(body + c, speed + g)
    print(
        "body/rotor error",
        abs(body + (a + 2 * b + 2 * c + d) / 6 - samples[:, 4:]).max(),
        abs(speed + (e + 2 * f + 2 * g + k) / 6 - end).max(),
    )
    np.testing.assert_allclose(
        body + (a + 2 * b + 2 * c + d) / 6, samples[:, 4:], atol=1e-8
    )
    np.testing.assert_allclose(speed + (e + 2 * f + 2 * g + k) / 6, end, atol=1e-7)


def check_events(frames, cfg, mass, u):
    from scipy.spatial.transform import Rotation

    axis = np.vstack([np.eye(3), -np.eye(3)])
    arms = np.cross(np.roll(axis, 1, axis=1) * cfg["offset_mm"] * 0.001, axis)
    rows = []
    impulses = []
    dt = cfg["step_s"]
    for i, x in enumerate(frames[1:]):
        grid = np.array([frames[i]["time_ns"]] + [s[0] for s in x["samples"]]) * 1e-9
        assert abs(grid[-1] - (i + 1) * dt) < 1e-8 and np.all(np.diff(grid) > 0)
        blocks = []
        for jet in x["jets"]:
            if (
                cfg.get("compensate_events")
                and "cutoff_s" not in jet
                and jet["impulse_ns"]
                and jet["width_s"] < dt - 0.3
                and jet["profile"][0][1] == 0
            ):
                pts = jet["profile"]
                centroid = (
                    sum(
                        (b - a)
                        * ((a - i * dt) * (2 * y + z) + (b - i * dt) * (y + 2 * z))
                        / 6
                        for (a, y), (b, z) in zip(pts, pts[1:])
                    )
                    / jet["impulse_ns"]
                )
                assert abs(centroid - dt / 2) < 1e-8
            times, levels = zip(*jet["profile"])
            if "cutoff_s" in jet:
                # Integrate the two sides of the discontinuity separately.
                pieces = np.zeros(len(grid) - 1)
                for (a, y), (b, z) in zip(jet["profile"], jet["profile"][1:]):
                    if b <= a:
                        continue
                    e = np.clip(grid - a, 0, b - a)
                    pieces += np.diff(y * e + 0.5 * (z - y) * e**2 / (b - a))
                blocks.append(pieces)
                continue
            y = np.interp(grid, times, levels)
            blocks.append(np.diff(grid) * (y[1:] + y[:-1]) / 2)
        block = np.array(blocks).T
        impulses.extend(block)
        rows.extend(x["samples"])
        assert np.max(abs(block.sum(axis=0) @ arms - x["offset_impulse_nms"])) < 1e-10
    samples = np.array(rows)
    impulses = np.array(impulses)
    times = samples[:, 0] * 1e-9
    h = np.diff(times, prepend=0)
    owner = np.repeat(
        np.arange(len(frames) - 1), [len(x["samples"]) for x in frames[1:]]
    )
    last = np.cumsum([len(x["samples"]) for x in frames[1:]]) - 1
    w = np.array([x["omega_bn_b_rad_s"] for x in frames])
    np.testing.assert_allclose(samples[last, 4:], w[1:])
    residual = (
        samples[:, 4:]
        - w[owner]
        - np.diff(w, axis=0)[owner] * (times / dt - owner)[:, None]
    )
    ripple = np.maximum.reduceat(
        np.linalg.norm(residual, axis=1), np.r_[0, last[:-1] + 1]
    )
    np.testing.assert_allclose(
        ripple, [x["rate_ripple_rad_s"] for x in frames[1:]], atol=1e-11
    )
    print(
        "ripple after 600", max(ripple[600 // dt :], default=None), "all", max(ripple)
    )
    # Independent Euler equation RK4 over every valve segment.
    inertia = np.array([8.0, 6.4, 4.8])
    cmd = np.array([x["torque_nm"] for x in frames[1:]])[owner]
    if cfg.get("compensate_events"):
        actual = np.vstack([x["segment_control_nm"] for x in frames[1:]])
        predicted = cmd - impulses @ arms / h[:, None]
        predicted /= np.maximum(1.0, np.linalg.norm(predicted, axis=1)[:, None] / 0.06)
        np.testing.assert_allclose(actual, predicted, atol=1e-8, rtol=0)
        cmd = actual
    peak_control = np.linalg.norm(cmd, axis=1).max()
    assert peak_control <= 0.060000001
    print("peak control", peak_control, "total impulse", impulses.sum())
    if "wheel_events" in frames[1]:
        check_wheels(frames, h, owner, last, samples, impulses @ arms, w)
    else:
        angular = cmd * h[:, None] + impulses @ arms

        def change(rate):
            return (angular - h[:, None] * np.cross(rate, rate * inertia)) / inertia

        start = np.vstack([w[0], samples[:-1, 4:]])
        a = change(start)
        b = change(start + a / 2)
        c = change(start + b / 2)
        d = change(start + c)
        np.testing.assert_allclose(
            start + (a + 2 * b + 2 * c + d) / 6, samples[:, 4:], atol=1e-9
        )
    att = Rotation.from_mrp(np.vstack([frames[0]["sigma_bn"], samples[:, 1:4]]))
    impulse = (att[:-1].apply(impulses @ axis) + att[1:].apply(impulses @ axis)) / 2
    first = np.r_[0, last[:-1] + 1]
    np.testing.assert_allclose(np.add.reduceat(impulse, first) / dt, u[1:], atol=1e-9)
    # Position correction relative to a uniform force over the frame.
    return (
        np.add.reduceat(impulse * ((owner + 0.5) * dt - times + h / 2)[:, None], first)
        / mass[:-1, None]
    )


def check_supply(frames, cfg, radius, dt, name):
    """Rebuild thermal and energy balances independently from archive events."""

    def series(group, k):
        return np.array([f[group][k] for f in frames])

    x, y, z = np.array([f["r_n_m"] for f in frames]).T
    shadow = (x < 0) & (np.hypot(y, z) < radius)
    np.testing.assert_array_equal(shadow, series("power", "shadow"))
    exits = np.flatnonzero(shadow[:-1] & ~shadow[1:]) + 1
    stored_exit = series("power", "remaining_wh")[exits]
    print(name, "exit Wh", stored_exit, "orbit balance Wh", np.diff(stored_exit))
    solar = series("power", "solar_w")
    if cfg["tracking"] == "ideal":
        np.testing.assert_allclose(solar, np.where(shadow, 0, cfg["array_w"]))
    np.testing.assert_allclose(solar[:-1], series("power", "interval_solar_w")[1:])
    adcs = np.zeros(len(frames) - 1)
    if "wheels" in frames[0]:

        def rw(key):
            return series("wheels", key)

        if "unload_plan" in frames[1]:
            plans = [f["unload_plan"] for f in frames[1:]]
            ratio = np.max(abs(rw("speed_rad_s")[:-1]), axis=1) / 400
            np.testing.assert_allclose([p["speed_fraction"] for p in plans], ratio)
            active = rw("unloading")
            np.testing.assert_array_equal(
                active[1:], np.where(active[:-1], ratio > 0.1, ratio >= 0.2)
            )
            base = series("power", "load_w")[:-1] - rw("coil_w")[:-1]
            watts = np.clip(
                (solar[:-1] - base) / np.maximum(1e-6, cfg["array_w"] - base), 0, 1
            )
            wait = np.array(
                [
                    p["shadow_in_s"] if p["shadow_in_s"] is not None else np.inf
                    for p in plans
                ]
            )
            reserve = np.array([p["reserve_soc"] for p in plans])
            margin = np.clip((series("power", "soc")[:-1] - reserve) * 4, 0, 1)
            fraction = np.maximum(
                0.06 + margin * watts * (0.22 + 0.18 * np.maximum(0, 1 - wait / 600)),
                np.clip((ratio - 0.45) / 0.30, 0, 1),
            )
            np.testing.assert_allclose(fraction, [p["budget"] for p in plans])
            field = rw("field_b_t")[1:]
            raw = (
                np.cross(field, -rw("momentum_nms")[:-1] / 200)
                / np.sum(field**2, axis=1)[:, None]
            )
            expected = (
                raw
                * (
                    active[1:]
                    * fraction
                    / np.maximum(1, np.linalg.norm(raw, axis=1) / 10)
                )[:, None]
            )
            np.testing.assert_allclose(expected, rw("dipole_am2")[1:], atol=1e-10)
        rows = np.vstack([f["wheel_events"] for f in frames[1:]])
        times = np.array([s[0] for f in frames[1:] for s in f["samples"]])
        h = np.diff(times, prepend=0)[:, None] / 1e9
        first = np.r_[0, np.cumsum([len(f["samples"]) for f in frames[1:-1]])]
        v = rows[:, :3]
        end = np.vstack((v[1:], rw("speed_rad_s")[-1]))
        work = h * rows[:, 3:6] * (v + end) * 0.5
        power = 0.4 + np.add.reduceat(np.maximum(work, 0), first) / (0.8 * dt)
        heat = (
            power + np.add.reduceat(h * 5e-7 * (v * v + end * end) - work, first) / dt
        )
        coil = np.sum(rw("dipole_am2")[1:] ** 2, axis=1) * 0.02
        adcs = power.sum(axis=1) + coil
        np.testing.assert_allclose(power, rw("power_w")[1:])
        np.testing.assert_allclose(heat, rw("heat_w")[1:])
        np.testing.assert_allclose(coil, rw("coil_w")[1:])
        np.testing.assert_allclose(coil.cumsum() * dt / 3600, rw("coil_wh")[1:])
        np.testing.assert_allclose(
            power.cumsum(axis=0) * dt / 3600, rw("energy_wh")[1:]
        )
        temp = rw("wheel_c")
        plate = rw("plate_c")
        transfer = 0.18 * (temp[1:] - plate[1:, None])
        np.testing.assert_allclose(
            180 * np.diff(temp, axis=0) / dt, heat - transfer, atol=1e-9
        )
        np.testing.assert_allclose(
            900 * np.diff(plate) / dt,
            coil + transfer.sum(axis=1) - 0.6 * (plate[1:] - 20),
            atol=1e-9,
        )
        print(
            name,
            "avg W",
            power.mean(0),
            "peak W",
            power.max(0),
            "coil Wh",
            coil.sum() * dt / 3600,
            "peak C",
            temp.max(0),
            "end C",
            temp[-1],
        )
    allowed = ~series("power", "protected")[:-1]
    if "deferred" in frames[0]["power"]:
        shed = series("power", "deferred")[1:]
        assert np.all(~shed | (allowed & shadow[:-1]))
        np.testing.assert_array_equal(
            series("power", "scheduled_loss_s")[1:], shed.cumsum() * dt
        )
        np.testing.assert_array_equal(
            series("power", "protection_loss_s")[1:], (~allowed).cumsum() * dt
        )
        allowed &= ~shed
    load = cfg["base_w"] + adcs + cfg["service_w"] * allowed
    np.testing.assert_allclose(load, series("power", "load_w")[1:])
    net = solar[:-1] - load
    stored = series("power", "remaining_wh")
    cap = cfg["capacity_wh"]
    np.testing.assert_allclose(stored[0], cap * cfg["initial_soc"])
    np.testing.assert_allclose(
        stored[1:],
        np.clip(
            stored[:-1] + dt / 3600 * np.where(net > 0, 0.95 * net, net / 0.95), 0, cap
        ),
        atol=1e-10,
        rtol=0,
    )
    np.testing.assert_allclose(stored / cap, series("power", "soc"))
    np.testing.assert_allclose(
        np.diff(stored) * 3600 / dt, series("power", "battery_w")[1:]
    )
    print(
        name,
        "transitions",
        (np.flatnonzero(np.diff(shadow)) + 1) * dt,
        "solar Wh",
        solar[:-1].sum() * dt / 3600,
        "SOC min/end",
        stored.min() / cap,
        stored[-1] / cap,
        "protected",
        series("power", "protected").sum(),
    )


def audit(path, run):
    db = sqlite3.connect(
        Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=120
    )
    meta = json.loads(
        db.execute("select metadata from runs where id=?", (run,)).fetchone()[0]
    )
    cfg = meta["config"]
    names = meta["members"]
    assert names == ["chief", "deputy", "third"]
    count = meta["frame_count"]
    t = np.arange(count) * cfg["step_s"]
    assert t[-1] == cfg["duration_s"]

    def stream(name):
        records = []
        for i, ns, data in db.execute(
            "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq",
            (run, name),
        ):
            assert i == len(records) and ns == int(t[i]) * 10**9
            obj = json.loads(data)
            if name in names:
                assert obj["time_ns"] == ns
            records.append(obj)
        assert len(records) == count
        return records

    def norm(x):
        return np.linalg.norm(x, axis=1)

    def unit(x):
        return x / norm(x)[:, None]

    positions = []
    speeds = []
    for name in names:
        frames = stream(name)
        if "supplies" in cfg:
            check_supply(
                frames,
                cfg["supplies"][names.index(name)],
                meta["earth_radius_m"],
                cfg["step_s"],
                name,
            )
        r, v, u = [
            np.array([x[key] for x in frames])
            for key in ["r_n_m", "v_n_m_s", "force_n"]
        ]
        positions.append(r)
        speeds.append(v)
        assert norm(u).max() <= (
            0.5 + 1e-10 if cfg["maintain"] and name != "chief" else 0
        )
        # Propagate one step from raw state using independent vectorized RK4.
        dt = cfg["step_s"]

        correction = 0
        mass = np.array([x["mass_kg"] for x in frames])
        if name != "chief" and (
            cfg.get("j2") or cfg.get("drive") in ("jets", "events")
        ):
            from scipy.spatial.transform import Rotation

            rot = Rotation.from_mrp([x["sigma_bn"] for x in frames])
            rt = unit(r)
            nt = unit(np.cross(r, v))
            ref = Rotation.from_matrix(np.stack([rt, np.cross(nt, rt), nt], axis=2))
            angle = np.degrees((ref.inv() * rot).magnitude())
            np.testing.assert_allclose(
                angle, [x["pointing_deg"] for x in frames], atol=3e-6
            )
            assert norm(np.array([x["torque_nm"] for x in frames])).max() <= 0.060000001
            imp = norm(u[1:]) * dt
            if cfg["drive"] in ("jets", "events"):
                raw = []
                for i, x in enumerate(frames[1:]):
                    row = []
                    for j in x["jets"]:
                        pts = j["profile"]
                        assert pts[0][0] == t[i] and pts[-1][0] == t[i + 1]
                        assert not j["width_s"] or j["width_s"] >= 0.1
                        row.append(
                            sum(
                                (b - a) * (y + z) * 0.5
                                for (a, y), (b, z) in zip(pts, pts[1:])
                            )
                        )
                        assert abs(row[-1] - j["impulse_ns"]) < 1e-10
                    raw.append(row)
                pulses = np.array(raw)
                for k in range(6):
                    starts = [
                        a
                        for x in frames[1:]
                        for (a, y), (b, z) in zip(
                            x["jets"][k]["profile"], x["jets"][k]["profile"][1:]
                        )
                        if y == 0 and z > 0
                    ]
                    print(name, k, len(starts), starts[:1], pulses[:, k].sum())
                if cfg["drive"] == "events":
                    correction = check_events(frames, cfg, mass, u)
                else:
                    np.testing.assert_allclose(
                        rot[:-1].apply(pulses[:, :3] - pulses[:, 3:]) / dt,
                        u[1:],
                        atol=1e-10,
                    )
                imp = pulses.sum(axis=1)
            np.testing.assert_allclose(
                imp, [x["impulse_ns"] for x in frames[1:]], atol=1e-10
            )
            used = imp.cumsum() / (220 * 9.80665)
            np.testing.assert_allclose(80 - mass[1:], used, atol=1e-9)
            np.testing.assert_allclose(
                [x["fuel_used_kg"] for x in frames[1:]], used, atol=1e-9
            )
            print(
                name,
                "fuel",
                used[-1],
                "deg peak after 600s",
                angle[t >= 600].max(),
                "thrust mean",
                norm(u[1:]).mean(),
            )

        def gravity(x):
            d = norm(x)[:, None]
            z = 5 * (x[:, 2:] / d) ** 2
            return (
                -meta["earth_mu_m3_s2"]
                * x
                / d**3
                * (
                    1
                    + 1.5
                    * meta.get("j2_coeff", 0)
                    * (meta["earth_radius_m"] / d) ** 2
                    * ([1, 1, 3] - z)
                )
            )

        def acc(x):
            return u[1:] * 2 / (mass[:-1] + mass[1:])[:, None] + gravity(x)

        p, w = r[:-1], v[:-1]
        a = acc(p)
        b = acc(p + dt * w / 2)
        c = acc(p + dt * w / 2 + dt**2 * a / 4)
        d = acc(p + dt * w + dt**2 * b / 2)
        gap = norm(p + correction + dt * w + dt**2 * (a + b + c) / 6 - r[1:]).max()
        rate = norm(w + dt * (a + 2 * b + 2 * c + d) / 6 - v[1:]).max()
        print(name, "force peak", norm(u).max(), "step gaps", gap, rate)
        assert gap < 1e-5 and rate < 1e-7
    rel = stream("relative")
    db.close()
    radius = norm(positions[0])
    radial = unit(positions[0])
    normal = unit(np.cross(positions[0], speeds[0]))
    basis = np.stack([radial, np.cross(normal, radial), normal], axis=1)
    omega = norm(np.cross(positions[0], speeds[0])) / radius**2

    def project(x):
        return np.einsum("ijk,ik->ij", basis, x)

    points = cfg["side_m"] * np.array([[0, 0, 0], [0, 1, 0], [0, 0.5, np.sqrt(0.75)]])
    if cfg.get("geometry") == "periodic":
        angle = t * np.sqrt(
            meta["earth_mu_m3_s2"]
            / (meta["earth_radius_m"] + cfg["altitude_km"] * 1000) ** 3
        )
        points = [np.zeros((count, 3))]
        for phi in (-np.pi / 2, -np.pi / 6):
            c = np.cos(angle + phi)
            points.append(
                cfg["side_m"]
                * np.column_stack([0.5 * c, -np.sin(angle + phi), np.sqrt(0.75) * c])
            )
    errors = []
    for a, b in combinations(range(3), 2):
        key = names[a] + "-" + names[b]
        dr = positions[b] - positions[a]
        dv = speeds[b] - speeds[a]
        pos = project(dr)
        vel = project(dv) + np.column_stack(
            [omega * pos[:, 1], -omega * pos[:, 0], np.zeros(count)]
        )
        spin = project(gravity(positions[0]))[:, 2] / project(speeds[0])[:, 1]
        vel[:, 1] += spin * pos[:, 2]
        vel[:, 2] -= spin * pos[:, 1]
        print(
            key, "peak after 600", norm(pos - (points[b] - points[a]))[t >= 600].max()
        )
        target = points[b] - points[a]
        err = pos - target
        errors.append(norm(err))
        for field, truth in dict(
            range_m=norm(dr),
            range_rate_m_s=np.sum(dr * dv, axis=1) / norm(dr),
            r_rtn_m=pos,
            v_rtn_m_s=vel,
            target_rtn_m=np.broadcast_to(target, (count, 3)),
            error_rtn_m=err,
            error_m=norm(err),
        ).items():
            np.testing.assert_allclose(
                [f["edges"][key][field] for f in rel], truth, atol=1e-8, rtol=0
            )
        print(
            key,
            "distance min/max",
            min(norm(dr)),
            max(norm(dr)),
            "end error",
            norm(err)[-1],
        )
    peak = np.max(errors, axis=0)
    print("frames above 3 cm after 600", np.count_nonzero(peak[t >= 600] > 0.03))
    np.testing.assert_allclose(peak, [f["max_error_m"] for f in rel], atol=1e-8, rtol=0)
    over = t[peak >= 1]
    period = 2 * np.pi * np.sqrt(radius[0] ** 3 / meta["earth_mu_m3_s2"])
    print(
        count,
        "frames",
        t[-1] / period,
        "orbits",
        "settled",
        over[-1] + dt if len(over) and over[-1] < t[-1] else None,
        "peak after 600s",
        peak[t >= 600].max(),
        "end",
        peak[-1],
    )
    for i in range(int(t[-1] // period)):
        print(
            "orbit",
            i + 1,
            peak[(t >= max(600, i * period)) & (t < (i + 1) * period)].max(),
        )


if __name__ == "__main__":
    audit(*sys.argv[1:])
