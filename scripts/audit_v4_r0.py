# 用途：Re-solve V4 E guidance from archived observations without changing flight code. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Re-solve V4 E guidance from archived observations without changing flight code."""

import csv
import json
import sqlite3
import zlib
from pathlib import Path

import numpy as np

RUN = "844f892feaff432aa14fcfa05a03473d"
START = 51 * 86400
END = 63 * 86400
BASE = START - 604800 - 480
OUT = Path("docs/engineering/formation-v4/r0")
CACHE = Path(".tmp") / (RUN + "-r0.npz")


def extract():
    db = sqlite3.connect(
        "file:.tmp/v4-p0/state/formation_v4/formation.sqlite3?mode=ro", uri=True
    )
    meta = json.loads(
        db.execute("select metadata from runs where id=?", (RUN,)).fetchone()[0]
    )
    cfg = meta["config"]
    assert (
        cfg["geometry_pct"] == 5
        and cfg["j2"]
        and cfg["adaptive_burns"]
        and cfg["weekly_budget"]
    )
    n = (END - BASE) // 5 + 1
    x = np.zeros((n, 4, 14))
    logs = []
    for i, key in enumerate(meta["members"] + ["relative"]):
        count = 0
        for j, ns, buf in db.execute(
            "select seq,time_ns,payload from telemetry where run=? and stream=? and seq between ? and ? order by seq",
            (RUN, key, BASE // 5, END // 5),
        ):
            assert j * 5 == BASE + 5 * count and ns == j * 5000000000
            t = j * 5
            k = count
            count += 1
            if i == 4 and t < START:
                continue
            s = json.loads(zlib.decompress(buf) if isinstance(buf, bytes) else buf)
            if i == 4:
                g = s["geometry"]
                if not t % 480:
                    logs.append(g)
                r = x[k, :, :3]
                assert (
                    abs(
                        g["error_pct"]
                        - 100
                        * abs(np.linalg.norm(r[L] - r[R], axis=1) / target - 1).max()
                    )
                    < 1e-8
                )
            else:
                if k == 0:
                    print(key, s.keys())
                x[k, i, :11] = (
                    s["r_n_m"]
                    + s["v_n_m_s"]
                    + s["sigma_bn"]
                    + [s["mass_kg"], s["propellant_kg"]]
                )
                for p in s.get("pulses", []):
                    assert (t - 5) % 480 == 0
                    a = p["profile"]
                    area = sum(
                        (v[0] - u[0]) * (v[1] + u[1]) / 2 for u, v in zip(a, a[1:])
                    )
                    assert abs(area - p["impulse_ns"]) < 1e-8
                    b = p["nozzle"]
                    x[k, i, 11 + b % 3] += area * (1 if b < 3 else -1)
        assert count == n
        print(key, count)
    np.savez(CACHE, x=x, logs=json.dumps(logs))


L, R = np.triu_indices(4, 1)
target = np.array([2**0.5, 2, 2**0.5, 2**0.5, 2, 2**0.5]) * 1000
if __name__ == "__main__":
    if not CACHE.exists():
        extract()

    from unittest.mock import patch

    from sat_sim.formation import minfuel as mf
    from sat_sim.formation.dynamics import body_matrix
    from sat_sim.formation.fleet_jets import schedule
    from sat_sim.formation.geometry import coast

    data = np.load(CACHE)
    x = data["x"]
    logs = json.loads(str(data["logs"]))
    OUT.mkdir(exist_ok=True)
    lp = mf.linprog

    def trace(*args, **kwargs):
        sol = lp(*args, **kwargs)
        dim = (len(sol.x) - 2) // 2
        plan = (sol.x[:dim] - sol.x[dim : 2 * dim]).reshape(-1, 3, 3)
        plans[len(plan)] = (
            plan[0].copy(),
            sol.x[-1],
            sol.ineqlin.marginals[3 * len(plan) + 3 : 3 * len(plan) + 6],
        )
        if event:
            full[len(plan)] = plan
        return sol

    def errors(r):
        return 100 * (np.linalg.norm(r[:, L] - r[:, R], axis=2) / target - 1)

    def peak(r):
        return abs(errors(r)).max()

    import sys

    event = "--event" in sys.argv
    full = {}
    probes = []
    with (OUT / ("event.csv" if event else "slots.csv")).open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            "t,day,coast_pct,horizon_s,long_slack_m,final_slack_m,margin2_g,margin3_g,margin4_g,dual2,dual3,dual4,raw_ns,bit_ns,sparse_ns,cmd_ns,actual_ns,override,coast480_pct,cmd480_pct,actual60_pct,actual5_pct,max_edge_delta_m,max_pulse_delta_ns".split(
                ","
            )
        )
        for j, t in enumerate(range(START, END, 480)):
            if event and not 5021280 <= t <= 5023200:
                continue
            k = (t - BASE) // 5
            g = logs[j]
            r = x[k, :, :3]
            v = x[k, :, 3:6]
            m = x[k, 1:, 9]
            fuel = x[k, 1:, 10]
            rot = np.array([body_matrix(s) for s in x[k, 1:, 6:9]])
            window = 1000 * (2 - fuel) - 1000 * (2 - x[k - 604800 // 5, 1:, 10])
            assert np.allclose(window, g["weekly_used_g"], rtol=0, atol=1e-10)
            future = coast(r, v, 190)[0]
            plans = {}
            diag = {}
            with patch.object(mf, "linprog", trace):
                dv, p, _ = mf.optimize(
                    r,
                    v,
                    future,
                    target,
                    0.05,
                    m,
                    2 - fuel,
                    np.full(3, 220.0),
                    np.full(3, 0.2),
                    rot,
                    fuel,
                    window,
                    diag,
                    "ring",
                )
            assert abs(p * 100 - g["forecast_pct"]) < 1e-7 and diag.get(
                "guard_override"
            ) == g.get("guard_override")
            h = diag.get("dispatch_horizon_s", 0)
            raw, slack, duals = plans.get(
                h // 480 + int(h % 480 > 0), (np.zeros((3, 3)), 0, np.zeros(3))
            )
            bit = raw.copy()
            bit[abs(bit) < 0.2 * 0.1] = 0
            sparse = mf.sparse_dispatch(bit, np.full(3, 0.2 * 0.1), "ring")
            cmd = np.array([a.T @ (b * c / 5 * 5) for a, b, c in zip(rot, dv[1:], m)])
            actual = x[k + 1, 1:, 11:]
            delta = abs(actual - cmd).max()
            if event:
                # Independently reconstruct the short LP's six linearized distances.
                def record(label):
                    grid = np.arange(60, 3601, 60)
                    demand = full[8]
                    basis = mf.frames(r, v, future[:60])
                    edges = future[:60, L] - future[:60, R]
                    dist = np.linalg.norm(edges, axis=2)
                    dr = np.einsum("tij,tkj->tki", basis[1:], edges / dist[:, :, None])
                    impulse = (
                        np.einsum("bij,sjk,bsk->bsi", basis[::8], rot, demand)
                        / m[None, :, None]
                    )
                    lag = np.maximum(0, grid[:, None] - np.arange(0, 3600, 480) - 2.5)
                    move = np.einsum("tbij,bsj->tsi", mf.response(lag), impulse)
                    rel = np.einsum("ks,tsi->tki", mf.INCIDENCE, move)
                    predicted = dist + (rel * dr).sum(axis=2)
                    bound = 0.045 + 0.003 * np.maximum(0, 1 - grid / 1440)
                    excess = abs(predicted - target) - target * bound[:, None]
                    assert excess.max() <= plans[8][1] + 0.0011
                    for edge in range(6):
                        a = excess[:, edge].argmax()
                        probes.append(
                            [
                                t,
                                label,
                                f"{L[edge] + 1}-{R[edge] + 1}",
                                grid[a],
                                excess[a, edge],
                                plans[8][1],
                                *demand[0, 2],
                                *abs(demand).sum(axis=(0, 2)),
                            ]
                        )

                record("base")

                def probe(*args, **kwargs):
                    n = (len(args[0]) - 2) // 18
                    kwargs["b_ub"][3 * n + 4] += 0.5
                    return trace(*args, **kwargs)

                original = plans
                plans = {}
                with patch.object(mf, "linprog", probe):
                    mf.optimize(
                        r,
                        v,
                        future,
                        target,
                        0.05,
                        m,
                        2 - fuel,
                        np.full(3, 220.0),
                        np.full(3, 0.2),
                        rot,
                        fuel,
                        window,
                        {},
                        "ring",
                    )
                record("virtual3")
                if t in (5022240, 5022720):

                    def fixed(*args, **kwargs):
                        n = (len(args[0]) - 2) // 2
                        bounds = [(0, None)] * len(args[0])
                        for i in (6, 7, 8):
                            value = (0.1 if t == 5022240 else 0.2) if i == 6 else 0
                            bounds[i] = (value, value)
                            bounds[n + i] = (0, 0)
                        return trace(*args, **kwargs, bounds=bounds)

                    plans = {}
                    with patch.object(mf, "linprog", fixed):
                        mf.optimize(
                            r,
                            v,
                            future,
                            target,
                            0.05,
                            m,
                            2 - fuel,
                            np.full(3, 220.0),
                            np.full(3, 0.2),
                            rot,
                            fuel,
                            window,
                            {},
                            "ring",
                        )
                    record("fixed4")
                plans = original
                if t == 5022240:
                    previous = bit[2].copy()
                    long4 = plans[24][0][2].copy()
                    long4[abs(long4) < 0.02] = 0
                if t == 5022720:
                    from sat_sim.formation.geometry import gravity

                    # Replay all other jets as flown. Hold archived body axes during each pulse.
                    def branch(early, late):
                        y = x[k - 96, :, :3].copy()
                        u = x[k - 96, :, 3:6].copy()
                        masses = x[k - 96, :, 9].copy()
                        track = []
                        for step in range(192):
                            forces = [[] for _ in range(4)]
                            knots = {0.0, 5.0}
                            if step % 96 == 0:
                                idx = k - 96 + step
                                impulses = x[idx + 1, :, 11:].copy()
                                impulses[3] = late if step else early
                                for i in (1, 2, 3):
                                    rr = body_matrix(x[idx, i, 6:9])
                                    for pulse in schedule(0, 5, impulses[i], 0.2, 100):
                                        a, b = np.array(pulse["profile"]).T
                                        knots.update(a)
                                        axis = pulse["nozzle"]
                                        forces[i].append(
                                            (
                                                a,
                                                b,
                                                rr[:, axis % 3]
                                                * (1 if axis < 3 else -1),
                                            )
                                        )
                            grid = sorted(knots)
                            for left, h in zip(grid, grid[1:]):
                                dt = h - left
                                force = np.zeros_like(u)
                                for i, group in enumerate(forces):
                                    for a, b, d in group:
                                        force[i] += np.interp((left + h) / 2, a, b) * d
                                loss = (
                                    np.linalg.norm(force, axis=1) * dt / (220 * 9.80665)
                                )
                                acc = force / (masses - loss / 2)[:, None]
                                aa = gravity(y) + acc
                                bb = gravity(y + dt * u / 2) + acc
                                cc = gravity(y + dt * u / 2 + dt**2 * aa / 4) + acc
                                dd = gravity(y + dt * u + dt**2 * bb / 2) + acc
                                y = y + dt * u + dt**2 * (aa + bb + cc) / 6
                                u = u + dt * (aa + 2 * bb + 2 * cc + dd) / 6
                                masses -= loss
                            track.append(y)
                        return errors(np.array(track))

                    zero = np.zeros(3)
                    ref = errors(x[k - 95 : k + 97, :, :3])
                    with (OUT / "branches.csv").open("w", newline="") as file:
                        writer = csv.writer(file)
                        writer.writerow(
                            [
                                "case",
                                "early_x",
                                "early_y",
                                "early_z",
                                "late_x",
                                "late_y",
                                "late_z",
                                "peak_pct",
                                "breach_frames",
                                "min14_m",
                                "worst_pair",
                                "peak_s",
                                "hill_max_error_m",
                            ]
                        )
                        cases = [
                            ("as_flown", zero, actual[2]),
                            ("skip4", zero, zero),
                            ("hardware", previous, actual[2]),
                            ("long", long4, actual[2]),
                        ]
                        for axis in np.vstack((np.eye(3), -np.eye(3))):
                            for impulse in (0.05, 0.10, 0.20, 0.40, 0.80):
                                cases.extend(
                                    [
                                        ("early", axis * impulse, actual[2]),
                                        ("late", zero, axis * impulse),
                                    ]
                                )
                        for label, early, late in cases:
                            e = branch(early, late)
                            if label == "as_flown":
                                diff = abs(e - ref) * target / 100
                                print("max deviation m", diff.max())
                                assert diff.max() < 0.001
                            origin = x[k - 96, :, :3]
                            vel = x[k - 96, :, 3:6]
                            free = coast(origin, vel, 16)[0]
                            basis = mf.frames(origin, vel, free)
                            vectors = free[:, L] - free[:, R]
                            length = np.linalg.norm(vectors, axis=2)
                            unit = np.einsum(
                                "tij,tkj->tki", basis[1:], vectors / length[:, :, None]
                            )
                            linear = length.copy()
                            for offset, jet in [(0, early), (480, late)]:
                                idx = k - 96 + offset // 5
                                impulses = x[idx + 1, 1:, 11:].copy()
                                impulses[2] = jet
                                kick = np.array(
                                    [
                                        body_matrix(row[6:9]) @ pulse / row[9]
                                        for row, pulse in zip(x[idx, 1:], impulses)
                                    ]
                                )
                                lag = np.maximum(
                                    0, np.arange(60, 961, 60) - offset - 2.5
                                )
                                motion = np.einsum(
                                    "tij,sj->tsi",
                                    mf.response(lag),
                                    kick @ basis[offset // 60].T,
                                )
                                linear += np.einsum(
                                    "tki,ks,tsi->tk", unit, mf.INCIDENCE, motion
                                )
                            hill_error = abs(
                                linear - (1 + e[11::12] / 100) * target
                            ).max()
                            if label == "as_flown":
                                print("Hill max error m", hill_error)
                            it, edge = np.unravel_index(abs(e).argmax(), e.shape)
                            writer.writerow(
                                [
                                    label,
                                    *early,
                                    *late,
                                    abs(e).max(),
                                    (abs(e).max(axis=1) > 5).sum(),
                                    (1 + e[:, 2].min() / 100) * target[2],
                                    f"{L[edge] + 1}-{R[edge] + 1}",
                                    t - 480 + 5 * (it + 1),
                                    hill_error,
                                ]
                            )
            near = coast(r, v + dv, 8)[0]
            arc = x[k + 1 : k + 97, :, :3]
            dif = abs((errors(near) - errors(arc[11::12])) * target / 100).max()
            w.writerow(
                [
                    t,
                    t // 86400 + 1,
                    100 * p,
                    h,
                    plans.get(24, (None, 0))[1],
                    slack,
                    *(38.32 - window),
                    *duals,
                    *[abs(a).sum() for a in (raw, bit, sparse, cmd, actual)],
                    int(bool(g.get("guard_override"))),
                    peak(future[:8]),
                    peak(near),
                    peak(arc[11::12]),
                    peak(arc),
                    dif,
                    delta,
                ]
            )
            if j % 180 == 0 or t == 5022720:
                print(t, h, plans.keys(), delta, flush=True)
    if event:
        with (OUT / "constraints.csv").open("w", newline="") as handle:
            report = csv.writer(handle)
            report.writerow(
                "t,variant,pair,offset_s,excess_m,slack_m,x4_ns,y4_ns,z4_ns,total2_ns,total3_ns,total4_ns".split(
                    ","
                )
            )
            report.writerows(probes)
    else:
        rows = np.genfromtxt(OUT / "slots.csv", delimiter=",", names=True)
        assert np.array_equal(rows["t"], np.arange(START, END, 480))
        assert rows["max_pulse_delta_ns"].max() < 1e-8
        failed = rows[rows["actual5_pct"] > 5]
        print(
            "breach slots, predicted, with slack:",
            len(failed),
            sum(failed["cmd480_pct"] > 5),
            sum(failed["final_slack_m"] > 0),
        )
