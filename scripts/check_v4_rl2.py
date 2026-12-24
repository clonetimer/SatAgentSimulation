# 用途：Check sealed RL2, RL3 and MAPPO archives. Arguments: V4 radio directory, browser run list. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Check sealed RL2, RL3 and MAPPO archives. Arguments: V4 radio directory, browser run list."""

from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import sys
import json
import sqlite3
import zlib
import numpy as np


def check(line):
    case, seed, ident = line.split()
    path = Path(sys.argv[1]) / (ident + ".sqlite3")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    meta = json.loads(
        db.execute("select metadata from runs where id=?", (ident,)).fetchone()[0]
    )
    cfg = meta["config"]
    assert cfg["natural_case"] == case
    if seed in ("train", "eval"):
        assert seed == cfg["mappo"]
        seed = str(cfg["timing_seed"])
    assert str(cfg["timing_seed"]) == seed
    assert (
        cfg["j2"]
        and cfg["safety_first"]
        and cfg["weekly_budget"]
        and cfg["geometry_pct"] == 5
    )
    n = 120961
    assert meta["frame_count"] == n and cfg["step_s"] == 5

    def rows(key):
        query = "select seq,time_ns,payload from telemetry where run=? and stream=? order by seq"
        for i, (seq, t, payload) in enumerate(db.execute(query, (ident, key))):
            assert seq == i and t == i * 5000000000
            yield json.loads(zlib.decompress(payload))
        assert i + 1 == n

    r = np.zeros((n, 4, 3))
    v = np.zeros_like(r) if cfg.get("mappo") else None
    shots = np.zeros((n, 4), int)
    signed = np.zeros((n, 4, 3))
    body = (
        np.zeros_like(signed) if (cfg.get("agent_link") or {}).get("direct") else None
    )
    used = np.zeros((n, 4))
    for j, key in enumerate(meta["members"]):
        spec = cfg["satellites"][j]
        impulse = 0
        for i, s in enumerate(rows(key)):
            assert s["time_ns"] == i * 5000000000
            r[i, j] = s["r_n_m"]
            if v is not None:
                v[i, j] = s["v_n_m_s"]
            if body is not None:
                body[i, j] = s["sigma_bn"]
            ps = s.get("pulses", [])
            shots[i, j] = len(ps)
            for pulse in ps:
                assert (i - 1) * 5 <= pulse["open_s"] <= pulse["stop_s"] <= i * 5 + 1e-8
                nozzle = pulse["nozzle"]
                signed[i, j, nozzle % 3] += pulse["impulse_ns"] * (
                    1 if nozzle < 3 else -1
                )
                impulse += pulse["impulse_ns"]
            used[i, j] = 1000 * (spec["propellant_kg"] - s["propellant_kg"])
            assert abs(impulse - s["impulse_ns"]) < 1e-7
            assert abs(used[i, j] - 1000 * impulse / (spec["isp_s"] * 9.80665)) < 1e-7
    assert used.max() <= 38.32 + 1e-7
    a, b = np.triu_indices(4, 1)
    edges = r[:, a] - r[:, b]
    target = 1000 * np.array(
        [0.5, 1, 1, 0.5, np.sqrt(0.75), 1]
        if case == "D"
        else [2**0.5, 2, 2**0.5, 2**0.5, 2, 2**0.5]
    )
    error = np.abs(np.linalg.norm(edges, axis=2) / target - 1).max(1)
    diff = np.diff(edges, axis=0, prepend=edges[:1])
    start = edges - diff
    u = np.clip(
        -np.sum(start * diff, axis=2) / np.maximum(1e-24, np.sum(diff * diff, axis=2)),
        0,
        1,
    )
    gap = np.linalg.norm(start + u[:, :, None] * diff, axis=2).min(1)
    assert gap.min() >= 100
    count = shots.sum(1)
    hits = np.cumsum(error <= 0.05)
    total = np.cumsum(count)
    reward = (
        np.where(error <= 0.05, 1.0, -10 - 20 * (error / 0.05 - 1)) / 96
        - 2 * np.diff(used.sum(1), prepend=0)
        - 0.01 * count
    )
    reward[0] = 0
    link = cfg.pop("agent_link", None)
    auto = bool(link and link.get("autonomous"))
    protection = fallback_burn = overrides = 0
    fallback = 0
    direct = bool(link and link.get("direct"))
    previous = np.zeros((3, 3))
    message = np.zeros_like(previous)
    extra = cancelled = 0.0
    repeats = 0
    outages = []
    if link:
        delay = link["delay_steps"]
        tx = np.arange(n) * 5
        offline = (tx % 86400 >= 43200) & (tx % 86400 < 43200 + link["outage_s"])
        mask = (
            np.random.default_rng([int(seed), 404]).random((n, 6))
            >= link["loss_pct"] / 100
        )
        losses = np.cumsum((~mask).sum(axis=1) * (~offline))
        arrival = np.full((n, 6), -1)
        sent = np.arange(n - delay)
        valid = (~offline[sent]) & (~offline[sent + delay])
        if link["outage_s"]:
            valid &= ~(
                (tx[sent] % 86400 < 43200) & (tx[sent] % 86400 + 5 * delay >= 43200)
            )
        arrival[delay:] = np.where(mask[sent] & valid[:, None], sent[:, None] * 5, -1)
        rx = np.maximum.accumulate(arrival, axis=0)
        stale = offline | (rx.min(1) < 0) | (tx - rx.min(1) > 5 * delay + 30)
        for k in np.flatnonzero(offline & ~np.roll(offline, 1)):
            restored = k + int(link["outage_s"] / 5)
            good = np.flatnonzero((rx.max(1) >= 5 * restored) & (tx >= 5 * restored))
            recovery = good[0] if len(good) else n
            stale[restored:recovery] = True
            outages.append([int(k * 5), int(restored * 5), int(recovery * 5)])
    phase = cfg.pop("mappo", None)
    source = cfg.pop("mappo_source", None)
    for event in outages:
        valid = np.flatnonzero((tx >= event[1]) & ~stale)
        event.append(int(valid[0] * 5) if len(valid) else None)
    if phase:
        model = meta["mappo_policy"]
        streams = [
            np.random.default_rng(s) for s in np.random.SeedSequence(int(seed)).spawn(3)
        ]
        weights = np.array([1.0, 0.45, -0.25, -0.1, -0.15]) if direct else np.zeros(8)
        last_score = None
        batch = 0
        if phase in ("eval", "resume"):
            with sqlite3.connect(
                (path.parent / (source + ".sqlite3")).resolve().as_uri() + "?mode=ro",
                uri=True,
            ) as ref:
                trained = json.loads(
                    ref.execute(
                        "select metadata from runs where id=?", (source,)
                    ).fetchone()[0]
                )
            assert trained["config"]["mappo"] in ("train", "resume") and trained[
                "config"
            ]["timing_seed"] != int(seed)
            weights = np.asarray(trained["mappo_policy"]["actor"])
            prior = trained["mappo_policy"].get(
                "training_seeds", [trained["config"]["timing_seed"]]
            )
            assert int(seed) not in prior
            if phase == "eval":
                assert (
                    trained["mappo_policy"]["actor"] == model["actor"]
                    and model["critic"] is None
                )
            if link:
                assert model["training_seeds"] == prior + (
                    [int(seed)] if phase == "resume" else []
                )
    frozen = cfg.pop("lifetime_model", None)
    if frozen:
        model = meta["lifetime_policy"]
        assert model == json.loads(
            (path.parent / "models" / (frozen + ".json")).read_text()
        )
        assert model["id"] == frozen and int(seed) not in model["seeds"]
        assert model["spec"] == {k: v for k, v in cfg.items() if k != "timing_seed"}
    joint = cfg.pop("cooperative", False)
    load = used[:, 1:]
    balance = 7 * load.max(1) - load.min(1)
    unified = reward.cumsum() - balance
    if joint:
        reward -= np.diff(balance, prepend=0)
    days = np.arange(n) / 17280.0
    peak = load.max(1)
    life = np.divide(days * (2000 - peak), peak, out=np.full(n, np.inf), where=peak > 0)
    cost = 240 * (1 - np.exp(-days)) * 365 / (365 + life)
    if frozen or phase:
        reward -= np.diff(cost, prepend=0)
    score = reward.cumsum()
    changes = switched = 0
    first_change = None
    delivered = np.diff(used, axis=0) * np.array(
        [s["isp_s"] * 9.80665 / 1000 for s in cfg["satellites"]]
    )
    choices = waits = updates = 0
    q = {}
    pending = None
    rng = np.random.default_rng(cfg["timing_seed"])
    first_coast = None
    cooldown = 0
    for i, row in enumerate(rows("relative")):
        g = row["geometry"]
        log = g["timing"]
        assert abs(g["swept_min_m"] - gap[i]) < 1e-7
        assert abs(g["error_pct"] - 100 * error[i]) < 1e-8
        assert abs(g["pass_pct"] - 100 * hits[i] / (i + 1)) < 1e-8
        assert g["shots"] == total[i]
        assert (
            abs(log["reward"] - reward[i]) < 1e-8
            and abs(log["score"] - score[i]) < 1e-7
        )
        if link:
            assert log["lost"] == losses[i] and log["rx_s"] == rx[i].tolist()
            assert log["link_off"] == offline[i] and log["stale"] == stale[i]
            if stale[i]:
                if direct and i % 96 == 0:
                    message.fill(0)
                assert not log.get("local_action")
                if log.get("fallback"):
                    fallback += 1
                    if not auto:
                        assert log["nominal_ns"] == log["assigned_ns"]
            if log.get("fallback") == "protection":
                protection += 1
            fallback_burn += int(bool(log.get("fallback") and log.get("burn")))
            overrides += int(bool(g.get("guard_override")))
        if phase:
            if "team_return" in log:
                assert (
                    phase in ("train", "resume")
                    and abs(log["team_return"] - (score[i] - extra - last_score)) < 1e-7
                )
                batch += 1
            if "mappo_update" in log:
                item = log["mappo_update"]
                assert (
                    phase in ("train", "resume")
                    and batch == item["batch"]
                    and (batch == 24 or i == n - 1)
                )
                weights = np.array(item["actor"])
                batch = 0
                updates += 1
        if auto and i % 96 == 0 and i < n - 1:
            q = signed[i + 1, 1:]
            cancel = np.minimum(abs(q), abs(previous))[q * previous < 0].sum()
            repeat = int(np.sum((abs(q).sum(1) > 1e-8) & (abs(previous).sum(1) > 1e-8)))
            penalty = 2 * cancel + 0.025 * repeat + 0.15 * bool(log.get("fallback"))
            if direct:
                if not stale[i]:
                    last_score = score[i] - extra
                assert (
                    abs(cancel - log["cancel_ns"]) < 1e-8 and repeat == log["repeated"]
                )
                assert abs(penalty - log["action_cost"]) < 1e-8
            extra += penalty
            repeats += repeat
            cancelled += cancel
            previous = q
        if direct:
            assert abs(score[i] - extra - log["net_score"]) < 1e-7
        if frozen or phase:
            assert "update" not in log
            if np.isfinite(life[i]):
                assert abs(life[i] - log["remaining_days"]) < 1e-6
            else:
                assert log["remaining_days"] is None
        if "update" in log:
            updates += 1
            item = log["update"]
            key, choice, when = pending
            assert key == item["state"] and choice == item["action"]
            gain = score[i] - score[when]
            assert abs(item["gain"] - gain) < 1e-8
            values = q.setdefault(key, [0.0] * (8 if joint else 2))
            next_values = q.get(log.get("state"), [0.0, 0.0])
            future = max(next_values[int(joint and not log.get("eligible")) :])
            values[choice] += 0.3 * (gain - int(joint) + 0.95 * future - values[choice])
            assert np.allclose(values, item["q"], atol=1e-8, rtol=0)
            pending = None
        if i < n - 1:
            if not g["correction"]:
                assert count[i + 1] == 0
            if i % 96 == 0:
                assert np.allclose(g["weekly_used_g"], used[i, 1:], atol=1e-8)
                assert log["burn"] == g["correction"]
                if joint:
                    assert log["version"] == (
                        6
                        if auto
                        else 5
                        if phase and log["state"] is not None
                        else 4
                        if frozen or phase
                        else 3
                    )
                    assert np.allclose(
                        log["assigned_ns"], delivered[i, 1:], atol=1e-8, rtol=0
                    )
                    if auto:
                        assert np.allclose(
                            log["actual_body_ns"], signed[i + 1, 1:], rtol=0, atol=1e-8
                        )
                        assert log["accepted"] == (not log.get("fallback"))
                        if log["accepted"]:
                            assert np.allclose(
                                log["requested_body_ns"],
                                signed[i + 1, 1:],
                                rtol=0,
                                atol=1e-8,
                            )
                            changes += int(log["burn"])
                    elif log["accepted"] and log["burn"]:
                        assert (
                            log["action"] == 1
                            if frozen or phase
                            else log["action"] >= 2
                        )
                        assert np.allclose(log["candidate_ns"], log["assigned_ns"])
                        changes += 1
                        if first_change is None:
                            first_change = i
                        switched += int(
                            not np.array_equal(
                                np.array(log["nominal_ns"]) > 1e-9,
                                np.array(log["assigned_ns"]) > 1e-9,
                            )
                        )
                if log.get("version") in (2, 3, 4, 5):
                    assert log["cooldown"] == cooldown
                    if log["eligible"]:
                        assert cooldown == 0 and g["forecast_pct"] < 4.95
                    cooldown = max(0, cooldown - 1)
                    if log["proposed"] and not log["burn"]:
                        assert log["state"] is not None
                        cooldown = 12
                if log.get("state") is not None:
                    choices += 1
                    key = log["state"]
                    if phase:
                        dist = np.linalg.norm(edges[i], axis=1)
                        rate = np.sum(edges[i] * (v[i, a] - v[i, b]), axis=1) / dist
                        if link:
                            idx = rx[i] // 5
                            edge = edges[idx, np.arange(6)]
                            dist = np.linalg.norm(edge, axis=1)
                            rate = np.sum(edge * (v[idx, a] - v[idx, b]), axis=1) / dist
                            dist += rate * (tx[i] - rx[i])
                        local = []
                        for j in range(1, 4):
                            ix = (a == j) | (b == j)
                            local.append(
                                np.r_[
                                    1,
                                    load[i, j - 1] / 38.32,
                                    (dist[ix] / target[ix] - 1) / 0.05,
                                    np.tanh(rate[ix] / 0.1),
                                ]
                            )
                        if direct:
                            x = np.array(key)
                            assert x.shape == (3, 3, 5)
                            inbox = np.zeros((3, 3, 3))
                            for e, (lhs, rhs) in enumerate(zip(a, b)):
                                if lhs and rx[i, e] >= tx[i] - 480:
                                    inbox[lhs - 1, rhs - 1] = message[rhs - 1]
                                    inbox[rhs - 1, lhs - 1] = message[lhs - 1]
                            assert np.allclose(inbox, log["neighbor_ns"])
                            from types import SimpleNamespace
                            from sat_sim.formation.intent import features
                            from sat_sim.formation.dynamics import body_matrix

                            packet = SimpleNamespace(
                                last=rx[i], dr=edge, dv=v[idx, a] - v[idx, b]
                            )
                            policy = SimpleNamespace(
                                links=packet,
                                target=target,
                                used=load[i],
                                tx=(tx[i] - 480, message),
                                last_body=signed[i - 95, 1:]
                                if i >= 96
                                else np.zeros((3, 3)),
                            )
                            rot = np.array(
                                [body_matrix(sigma) for sigma in body[i, 1:]]
                            )
                            expected, _ = features(
                                policy,
                                tx[i],
                                r[i],
                                v[i],
                                rot,
                                min(95, (n - 1 - i) // 12),
                            )
                            assert np.allclose(expected, x, rtol=0, atol=1e-8)
                            mu = x @ weights
                            z = np.array(
                                [rng.normal(m, 0.35) for rng, m in zip(streams, mu)]
                            )
                            assert np.allclose(z, log["axis_action"]) and np.allclose(
                                mu, log["local_mean"]
                            )
                            req = np.zeros((3, 3))
                            for j, row in enumerate(z):
                                k = abs(row).argmax()
                                spec = cfg["satellites"][j + 1]
                                cap = min(
                                    spec["thrust_limit_n"] * 4.4,
                                    max(0, (38.32 - load[i, j]) / 1000)
                                    * spec["isp_s"]
                                    * 9.80665,
                                )
                                bit = spec["thrust_limit_n"] * 0.100001
                                if abs(row[k]) > 0.95 and cap >= bit:
                                    req[j, k] = np.sign(row[k]) * min(
                                        cap, bit + 0.06 * np.tanh(abs(row[k]) - 0.95)
                                    )
                            assert np.allclose(req, log["requested_body_ns"])
                            assert np.allclose(abs(req).sum(1), log["request_ns"])
                            message = req
                            continue
                        assert np.allclose(local, key, atol=1e-10, rtol=0)
                        mu = np.array(local) @ weights
                        acts = np.tanh([s.normal(m, 0.35) for s, m in zip(streams, mu)])
                        assert np.allclose(
                            acts, log["local_action"], atol=1e-10, rtol=0
                        )
                        assert np.allclose(mu, log["local_mean"], atol=1e-10, rtol=0)
                        if auto:
                            signed_request = np.array(log["requested_body_ns"])
                            assert np.allclose(
                                abs(signed_request).sum(1), log["request_ns"]
                            )
                            assert np.all(np.count_nonzero(signed_request, axis=1) <= 1)
                            continue
                        bids = np.exp(1.5 * acts)
                        assert np.allclose(
                            np.array(log["nominal_ns"]) * (0.96 + 0.04 * acts)
                            if link and link["local"]
                            else sum(log["nominal_ns"]) * bids / bids.sum(),
                            log["request_ns"],
                            atol=1e-10,
                            rtol=0,
                        )
                        coast = log["eligible"] and np.all(acts < -0.2)
                        assert coast == (not log["burn"])
                        if coast:
                            assert g["coast_ok"] and g["passive_min_m"] >= 350
                            waits += 1
                        elif not log["accepted"]:
                            assert log["nominal_ns"] == log["assigned_ns"]
                        last_score = score[i]
                        continue
                    if frozen:
                        nominal = np.array(log["nominal_ns"])
                        x = np.r_[
                            1,
                            log["eligible"],
                            (load[i] - load[i].mean()) / 5,
                            nominal / nominal.sum(),
                            nominal.sum(),
                        ]
                        assert np.allclose(x, key, atol=1e-10, rtol=0)
                        prob = (
                            np.clip(x @ model["coast"], 0, 1) if log["eligible"] else 0
                        )
                        assert abs(prob - log["coast_probability"]) < 1e-9
                        coast = rng.random() < prob
                        raw = np.maximum(0.01, x @ model["allocation"]) * np.exp(
                            -0.35 * (load[i] - load[i].mean()) + rng.normal(0, 0.03, 3)
                        )
                        assert np.allclose(
                            log["request_ns"],
                            nominal.sum() * raw / raw.sum(),
                            atol=1e-10,
                            rtol=0,
                        )
                        assert coast == (not log["burn"]) == (log["action"] == 0)
                        if coast:
                            assert (
                                log["eligible"]
                                and g["coast_ok"]
                                and g["passive_min_m"] >= 350
                            )
                            waits += 1
                        elif not log["accepted"]:
                            assert np.allclose(nominal, log["assigned_ns"])
                        continue
                    if joint:
                        allowed = list(range(int(not log["eligible"]), 8))
                        values = q.get(key, [0.0] * 8)
                        best = max(values[j] for j in allowed)
                        fav = 2 + 2 * int(np.argmin(load[i]))
                        choice = (
                            int(rng.choice(allowed))
                            if rng.random() < 0.25
                            else (
                                fav
                                if values[fav] == best
                                else next(j for j in allowed if values[j] == best)
                            )
                        )
                        assert choice == log["action"] and bool(choice) == log["burn"]
                        pending = (key, choice, i)
                        if not choice:
                            assert (
                                log["eligible"]
                                and g["coast_pct"] < 4.85
                                and g["passive_min_m"] >= 350
                            )
                            waits += 1
                            if first_coast is None:
                                first_coast = i
                        continue
                    assert g["coast_pct"] < 4.85 and log["eligible"] and log["proposed"]
                    values = q.get(key, [0.0, 0.0])
                    choice = (
                        int(rng.integers(2))
                        if rng.random() < 0.25
                        else int(values[1] >= values[0])
                    )
                    assert choice == log["burn"]
                    pending = (key, choice, i)
                    if not log["burn"]:
                        assert g["coast_ok"] and g["passive_min_m"] >= 350
                        waits += 1
                        if first_coast is None:
                            first_coast = i
    if phase:
        assert choices == model["decisions"] and updates == model["updates"]
        assert (updates > 0) == (phase in ("train", "resume")) and np.array_equal(
            weights, model["actor"]
        )
    else:
        assert updates == (0 if frozen else choices)
    db.close()
    if "--json" in sys.argv:
        print(
            json.dumps(
                dict(
                    case=case,
                    seed=seed,
                    run=ident,
                    updates=updates,
                    lost=int(losses[-1]) if link else 0,
                    outages=outages,
                    net_score=score[-1] - extra,
                    cancelled_ns=cancelled,
                    repeats=repeats,
                    fallback=fallback,
                    protection=protection,
                    fallback_burn=fallback_burn,
                    overrides=overrides,
                    execution="direct"
                    if direct
                    else "auto"
                    if auto
                    else ("local" if link["local"] else "central")
                    if link
                    else "original",
                    method=phase
                    if phase
                    else "frozen"
                    if frozen
                    else "RL3"
                    if joint
                    else "RL2"
                    if seed != "None"
                    else "base",
                    valid=100 * hits[-1] / n,
                    gap=gap.min(),
                    shots=shots.sum(0).tolist(),
                    grams=used[-1].tolist(),
                    days=min(
                        7000 * s["propellant_kg"] / g
                        for s, g in zip(cfg["satellites"], used[-1])
                        if g > 0
                    ),
                    score=unified[-1],
                    lifetime_score=unified[-1] - cost[-1],
                    spread=np.ptp(load[-1]),
                    std=np.std(load[-1]),
                    peak_pct=100 * error.max(),
                    choices=choices,
                    waits=waits,
                    changes=changes,
                    switched=switched,
                    first=first_change,
                )
            ),
            flush=True,
        )
    else:
        print(
            case,
            seed,
            ident,
            100 * hits[-1] / n,
            gap.min(),
            shots.sum(0).tolist(),
            used[-1].round(6).tolist(),
            round(used[-1].sum(), 6),
            round(score[-1], 6),
            choices,
            waits,
            first_coast,
            flush=True,
        )
    cfg.pop("timing_seed")
    return case, cfg


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Requires assertions")
    configs = {}
    with ProcessPoolExecutor(4) as pool:
        for case, cfg in pool.map(check, Path(sys.argv[2]).read_text().splitlines()):
            assert configs.setdefault(case, cfg) == cfg
