# 用途为从遥测核对资源约束下的优化求解基准。
# 参数包括工况清单、归档目录与汇总选项。
# 输出为逐模型收益及任务可交付性核验结果。
"""Audit V5 optimizer comparisons directly from archived Basilisk telemetry.

With --archive-dir, recompute both PPO ledgers, deterministic controls, 1 Hz
station access, integer certificates and the interval measures. Input can be
a JSON map/list of run IDs, or the IDs from an earlier --csv. Without raw
archives only the paired statistical summaries are computed.
"""

import argparse
import csv
import hashlib
import json
import math
import sys
from collections import defaultdict
from itertools import pairwise
from pathlib import Path
from statistics import mean

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src" / "sat_sim")]
from diagnose_v5_delivery import optimistic  # noqa: E402
from learning_bounds import solve_bound  # noqa: E402
from validate_v5_distributed import LEVELS, audit_run, close, read  # noqa: E402

DOCS = ROOT / "docs" / "engineering"
ARMS = {
    "traditional": "traditional",
    "baseline": "central",
    "learned": "local",
    "planner": "planner",
}
METRICS = ("observation", "observed_delivery", "delivery", "attainment")


def runs(intervals, horizon):
    """Decode independently. Access intervals include the mission's final sample."""
    result = set()
    previous = -1
    for a, b in intervals:
        assert previous <= a < b <= horizon and a >= 0
        result.update(range(a, b))
        previous = b
    return result


def audit_contacts(pair, branches, horizon):
    b = pair["benchmark"]
    bound = b["bound"]
    members = pair["traditional"]["members"]
    catalog = {j["id"]: j["value"] for j in pair["case"]["targets"]}
    slots = (pair["case"].get("pressure") or {}).get("slots_s", [[0, horizon]])
    receiver = runs(slots, horizon)
    assert b["format"] == "v5-schedule-1"
    assert members.keys() == b["access"].keys() == bound["links"].keys()
    windows, service, ready = {}, {}, {}
    deadlines = dict.fromkeys(catalog, 0)
    for name, unit in members.items():
        matrix = [runs(s, horizon + 1) for s in b["access"][name]]
        assert len(matrix) == len(pair["case"]["stations"])
        visible = set().union(*matrix)
        service[name] = receiver & (visible | {t - 1 for t in visible})
        assert runs(bound["links"][name], horizon) == service[name]
        assert {j["id"]: j["value"] for j in unit["targets"]} == catalog
        for job in unit["targets"]:
            key = job["id"]
            a, e = job["start_s"], job["end_s"]
            deadlines[key] = max(deadlines[key], e)
            if job["access_s"] is not None:
                assert [math.ceil(x) for x in job["access_s"]] == [a, e]
            else:
                assert a == e == 0
            if max(a, 0) < min(horizon, e):
                windows[name, key] = max(0, a), min(horizon, e)
                ready[key] = min(ready.get(key, horizon), max(0, a) + 1)
        for branch in branches:
            unit2 = pair[branch]["members"][name]
            assert all(unit[k] == unit2[k] for k in ("orbit", "targets", "pass_budget"))
            frames = unit2["frames"]
            assert frames[0] == unit["frames"][0]
            for f in frames:
                t = int(f["seconds"])
                assert list(f["observation"]["access"]) == [t in row for row in matrix]
                assert bool(f["visible"]) == (t in visible)
            for p, f in pairwise(frames):
                if f["downlinked_mbit"]:
                    level = p["storage_mbit"]
                    for tick, q in enumerate(
                        f["storage_samples_mbit"], int(p["seconds"])
                    ):
                        assert q >= level or tick in service[name]
                        level = q
    assert set(ready) == set(bound["observable"])
    assert deadlines == pair["traditional"]["deadlines"]
    return catalog, windows, service, ready, deadlines


def check_stock(plan, windows, service, horizon):
    """Verify owner assignments, resource envelopes and joint capacity, not just totals."""
    selected = plan["assigned"]
    assert len(selected) == plan["count"]
    assert all((s, t) in windows for t, s in selected.items())
    by_name = defaultdict(list)
    for s, left, right, acquired, readout in plan["stock"]:
        by_name[s].append((left, right, acquired, readout))
    assert set(selected.values()) <= by_name.keys() <= service.keys()
    limits = {0, horizon}
    for start, end in windows.values():
        limits.update((start, start + 1, end))
    for ticks in service.values():
        limits.update(t for t in ticks if t - 1 not in ticks)
        limits.update(t + 1 for t in ticks if t + 1 not in ticks)
    periods = list(pairwise(sorted(limits)))
    usage = defaultdict(float)
    for s, rows in by_name.items():
        assert [(a, b) for a, b, _, _ in rows] == periods
        owned = [windows[s, t] for t, n in selected.items() if s == n]
        capture = radio = 0
        eps = 1e-6
        for a, b, target_count, ticks in rows:
            da, dr = target_count - capture, ticks - radio
            assert min(da, dr) >= -eps and da + dr <= b - a + eps
            assert sum(z <= b for _, z in owned) - eps <= target_count
            assert target_count <= sum(j < b for j, _ in owned) + eps
            assert -eps <= target_count * 160 - ticks * 16 <= 2400 + eps
            assert ticks <= 10 * sum(j < a for j, _ in owned) + eps
            if dr > eps:
                assert all(t in service[s] for t in range(a, b))
            usage[a, b] += dr
            capture, radio = target_count, ticks
        close(capture, len(owned))
        close(radio, 10 * len(owned))
    assert all(v <= b - a + 1e-6 for (a, b), v in usage.items())


def verify_bound(pair, branches, horizon, *, resolve=True):
    jobs, windows, service, ready, deadlines = audit_contacts(pair, branches, horizon)
    bound = pair["benchmark"]["bound"]
    lost = {
        k: (0 if not 0 < deadlines[k] <= horizon else (2 if k in ready else 5) * v)
        for k, v in jobs.items()
    }
    assert lost == bound["unpaid_twentieths"]
    gains = {k: 20 * v + lost[k] for k, v in jobs.items()}
    # Independent, looser release-time bound by packing from the end. A
    # satellite cannot use spare seconds twice when access overlaps.
    ticks = sorted(set().union(*service.values()))
    pooled, _, gross = optimistic(ready, gains, [(t, t + 1) for t in ticks])
    assert bound["count"]["count"] <= pooled
    assert bound["score"]["net"] <= (gross - sum(lost.values())) / 20 + 1e-7
    if resolve:
        check = solve_bound(jobs, windows, bound["links"], deadlines, horizon)
        for name in ("variables", "constraints"):
            assert bound[name] == check[name]
    for kind in ("count", "score"):
        p = bound[kind]
        check_stock(p, windows, service, horizon)
        credit = sum(gains[k] for k in p["assigned"])
        close(p["net"], (credit - sum(lost.values())) / 20)
        weight = 1 + sum(gains.values())
        value = (
            p["count"] * weight + credit
            if kind == "count"
            else credit * (1 + len(jobs)) + p["count"]
        )
        close(p["objective"], value)
        if resolve:
            for k in ("count", "net", "objective"):
                close(p[k], check[kind][k])
    assert bound["count"]["count"] >= bound["score"]["count"]
    assert bound["score"]["net"] >= bound["count"]["net"]
    return {
        "observable": len(ready),
        "targets": len(jobs),
        "capacity_s": len(ticks),
        "pooled": pooled,
        "value": sum(jobs.values()),
        "urgent": sum(v == 6 for v in jobs.values()),
        "upper": bound["count"]["count"],
        "net_upper": bound["score"]["net"],
    }


def fraction(v, low, high):
    if min(low, high) <= 1e-8:
        return None
    a, b = v / low, v / high
    return [min(a, b), max(a, b)]


def equivalent(actual, expected):
    if expected is None or actual is None:
        assert expected is actual
    elif isinstance(expected, list):
        for a, b in zip(actual, expected, strict=True):
            close(a, b)
    else:
        close(actual, expected)


def check_indicators(pair, row, records):
    """Bracket both objectives separately. A reward improvement need not increase count."""
    result = pair["benchmark"]["result"]
    assert records.keys() == result["scores"].keys()
    obs = row["observable"]
    for indicator, quantity, col in [
        ("count", "done", "lower"),
        ("net", "reward", "net_lower"),
    ]:
        witness = result[indicator]["witness"]
        lower = row[col] = max(r[quantity] for r in records.values())
        upper = row[col.replace("lower", "upper")]
        assert lower <= upper + 1e-7
        close(lower, records[witness][quantity])
        close(result[indicator]["lower"], lower)
        close(result[indicator]["upper"], upper)
        assert (abs(upper - lower) < 1e-7) == result[indicator]["exact"]
        row[indicator + "_witness"] = witness
    row["inaccessible"] = row["targets"] - obs
    row["capacity_loss"] = obs - row["upper"]
    row["physical_min"] = row["targets"] - row["upper"]
    row["unresolved"] = row["upper"] - row["lower"]
    row["net_physical_min"] = round(row["value"] - row["net_upper"], 10)
    row["net_unresolved"] = round(row["net_upper"] - row["net_lower"], 10)
    for k in (
        "targets",
        "observable",
        "inaccessible",
        "capacity_loss",
        "physical_min",
        "unresolved",
    ):
        assert row[k] == result[k] >= 0
    for name, r in records.items():
        done, net = r["done"], r["reward"]
        expected = {
            "done": done,
            "captured": r["images"],
            "score": net,
            "observation": r["images"] / obs if obs else None,
            "observed_delivery": done / obs if obs else None,
            "delivery": fraction(done, row["lower"], row["upper"]),
            "attainment": fraction(net, row["net_lower"], row["net_upper"]),
            "recoverable": row["lower"] - done,
            "regret": row["net_lower"] - net,
        }
        assert (
            done + expected["recoverable"] + row["physical_min"] + row["unresolved"]
            == row["targets"]
        )
        for k, v in expected.items():
            equivalent(result["scores"][name][k], v)
        close(
            net + expected["regret"] + row["net_physical_min"] + row["net_unresolved"],
            row["value"],
        )
        # Keep the displayed, per-archive intervals in the detail file. The
        # paired summary may pool better witnesses across frozen model seeds.
        tag = ARMS.get(name, name)
        for k in (*METRICS, "recoverable", "regret"):
            value = expected[k]
            if isinstance(value, list):
                for suffix, v in zip(("lo", "hi"), value, strict=True):
                    row[f"{tag}_{k}_{suffix}"] = round(v, 10)
            elif value is not None:
                row[f"{tag}_{k}"] = round(value, 10)
    q = pair["benchmark"]["quantity_plan"]
    if "volume" in records:
        assert q == "volume"
    else:
        assert q in ("planner", "traditional") and records[q]["done"] == row["upper"]


def check_batch(data, pairs):
    ev = data["evaluation"]
    summary = ev["optimization"]
    results = [p["benchmark"]["result"] for p in pairs]
    assert ev["count"] == summary["count"] == len(pairs)
    for k, total in summary["totals"].items():
        assert total == sum(r[k] for r in results)
    for k in ("count", "net"):
        assert summary["exact"][k] == sum(r[k]["exact"] for r in results)
    for name in [*ARMS, *(["original"] if "original" in data else []), "quantity"]:
        realized = [
            p[name if name != "quantity" else p["benchmark"]["quantity_plan"]]
            for p in pairs
        ]
        for k in ("score", "completion", "high_completion"):
            close(ev[name][k], mean(item[k] for item in realized))
        assert ev[name]["duplicate_images"] == ev[name]["failures"] == 0
        for measure, raw in (
            ("mean_downlinked_mbit", "total_downlinked_mbit"),
            ("mean_pending_mbit", "storage_mbit"),
        ):
            close(ev[name][measure], mean(item["frames"][-1][raw] for item in realized))
        for member, stats in ev[name]["satellites"].items():
            histories = [item["members"][member]["frames"] for item in realized]
            close(stats["minimum_soc"], min(f["soc"] for h in histories for f in h))
            close(stats["end_soc"], mean(h[-1]["soc"] for h in histories))
            close(
                stats["mean_downlinked_mbit"],
                mean(h[-1]["total_downlinked_mbit"] for h in histories),
            )
        if name == "quantity":
            continue
        rows = [r["scores"][name] for r in results]
        for k in rows[0]:
            values = [r[k] for r in rows if r[k] is not None]
            if k in METRICS:
                assert summary["scores"][name]["valid"][k] == len(values)
            actual = summary["scores"][name][k]
            if not values:
                assert actual is None
            elif isinstance(values[0], list):
                equivalent(actual, [mean(v) for v in zip(*values, strict=True)])
            else:
                close(actual, mean(values))


def index_previous():
    cases, dual = {}, {}
    for kind, target in [("p52-evaluation", cases), ("p51-feedback", dual)]:
        with (DOCS / f"learning-v5-{kind}.csv").open(encoding="utf-8-sig") as handle:
            for r in csv.DictReader(handle):
                key = (
                    int(r.get("fleet", 2)),
                    r.get("pressure", r.get("level")),
                    int(r["training_seed"]),
                    int(r["case_seed"]),
                )
                assert key not in target
                target[key] = r
    return cases, dual


def digest(data):
    return hashlib.sha256(
        json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def check_schedule(data, root, previous, dual, cache):
    """One row per physical case and frozen network pair, no padding or new training."""
    inputs = data["policy"]
    model = read(root, data["policy_source"])
    assert data["task"] == model["task"] == "distributed"
    assert data["comparison"] == "centralized" and not model.get("policy_source")
    for k in ("steps", "version", "training", "training_seed", "policy", "fleet_size"):
        assert data[k] == model[k], k
    count, level, trained = data["fleet_size"], data["pressure"], data["training_seed"]
    assert model["seed"] == inputs["p4"]["seed"] == trained
    assert (
        len(data["training"])
        == len(inputs["curriculum"])
        == len(inputs["central"]["scores"])
        == 300
    )
    assert [entry["score"] for entry in inputs["curriculum"]] == model["training"]
    assert data["mission"]["framework"]["environment"] == "ConstellationTasking"
    assert data["mission"]["framework"]["agents"] == list("ABCD"[:count])
    assert data["mission"]["receivers"] == 1
    sat = data["mission"]["satellite"]
    assert (
        sat["batteryStorageCapacity"],
        sat["dataStorageCapacity"],
        sat["instrumentBaudRate"],
        sat["transmitterBaudRate"],
        sat["transmitterPacketSize"],
    ) == (288000, 2400000000, 160000000, -16000000, -4000000)
    horizon = data["steps"] * 60
    assert horizon == 1800
    extra, fraction_open, budget = LEVELS[level]
    pairs = [data, *data["holdouts"]]
    idx = (count, level, trained, data["seed"])
    old = read(root, previous[idx]["archive"])
    assert all(
        old[k] == data[k]
        for k in ("mission", "policy", "policy_source", "version", "training")
    )
    assert [p["seed"] for p in pairs] == [
        data["seed"],
        *range(data["seed"] + 31, data["seed"] + 40),
    ]
    for pos, (pair, before) in enumerate(
        zip(pairs, [old, *old["holdouts"]], strict=True)
    ):
        seed = pair["seed"]
        key = count, level, trained, seed
        base = previous[key]
        assert base["model"] == model["id"] and base["archive"] == old["id"]
        assert all(
            pair[k] == before[k] for k in ("seed", "case", "baseline", "learned")
        ), key
        assert seed > trained + max(inputs["p4"]["episodes"], 1010)
        case = pair["case"]
        pressure = case.get("pressure") or {}
        assert seed == case["seed"] and len(case["targets"]) == 8 + extra
        assert pressure.get("window_fraction", 1) == fraction_open
        assert pressure.get("receiver_s") == budget
        assert all(j["value"] == (1, 3, 6)[j["priority"] - 1] for j in case["targets"])
        assert list(pair["baseline"]["members"]) == list("ABCD"[:count])
        branches = [*ARMS, *(["volume"] if "volume" in pair else [])]
        for k in branches:
            assert list(pair[k]["members"]) == list("ABCD"[:count])
        deterministic = {
            k: pair[k]
            for k in ["case", "traditional", "planner", "volume"]
            if k in pair
        }
        deterministic["access"] = pair["benchmark"]["access"]
        deterministic["bound"] = pair["benchmark"]["bound"]
        signature = digest(deterministic)
        physics = (count, level, seed)
        fresh = physics not in cache
        assert cache.setdefault(physics, signature) == signature
        row = dict(
            fleet=count,
            pressure=level,
            training_seed=trained,
            case_seed=seed,
            distribution=case["distribution"],
            archive=data["id"],
            sample=pos,
            model=model["id"],
            previous=old["id"],
            solver_source=data.get("solver_source", data["id"]),
            deterministic_sha256=signature,
            seconds=horizon,
            quantity_plan=pair["benchmark"]["quantity_plan"],
        )
        # Re-optimize once per unique physical world. Check the raw ledger and
        # each witness, including cached trajectories, for every archive copy.
        row.update(verify_bound(pair, branches, horizon, resolve=fresh))
        records = {}
        for k in branches:
            try:
                records[k] = r = audit_run(pair, k, horizon)
            except Exception as exc:
                exc.add_note(f"{data['id']} {key} {k}")
                raise
            tag = ARMS.get(k, "volume")
            # Transmitted bits need not add up to *complete* partitions. Verify
            # this from the raw terminal buffers independently of the ledger.
            fragments = sum(
                160 - size
                for unit in pair[k]["members"].values()
                for size in unit["frames"][-1]["buffers"].values()
                if 0 < size < 160
            )
            close(fragments, r["downlinked_mbit"] - 160 * r["done"])
            row[tag + "_uncredited_mbit"] = fragments
            if k in ("baseline", "learned") or (count == 2 and k == "traditional"):
                prior, prefix = (dual[key], "v4") if k == "traditional" else (base, tag)
                for col in (
                    "done",
                    "high",
                    "downlinked_mbit",
                    "pending_mbit",
                    "reward",
                ):
                    close(float(prior[prefix + "_" + col]), r[col])
            for col in (
                "frames",
                "storage_samples",
                "done",
                "high",
                "images",
                "downlinked_mbit",
                "pending_mbit",
                "reward",
                "slew_s",
                "rx_empty_s",
                "rx_no_contact_s",
                "rx_low_soc_s",
                "rx_other_action_s",
                "rx_short_read_s",
                "rx_sent_s",
            ):
                row[tag + "_" + col] = r[col]
            row[tag + "_min_soc_pct"] = min(
                r[n + "_min_soc_pct"] for n in "ABCD"[:count]
            )
        check_indicators(pair, row, records)
        yield row
    check_batch(data, pairs)


def audit(archive_dir, identifiers, partial=False):
    previous, dual = index_previous()
    assert len(set(identifiers)) == len(identifiers)
    cache, rows, keys, refs = {}, [], set(), {}
    for position, ident in enumerate(identifiers, 1):
        data = read(archive_dir, ident)
        assert data["id"] == ident
        if "solver_source" in data:
            refs[ident] = data["solver_source"]
        for row in check_schedule(data, archive_dir, previous, dual, cache):
            key = tuple(
                row[k] for k in ("fleet", "pressure", "training_seed", "case_seed")
            )
            assert key not in keys
            keys.add(key)
            rows.append(row)
        if position % 6 == 0:
            print("verified", position, "/", len(identifiers), flush=True)
        del data
    if not partial:
        assert keys == previous.keys() and len(rows) == 1080
        groups = {
            r["archive"]: (r["fleet"], r["pressure"], r["case_seed"])
            for r in rows
            if r["sample"] == 0
        }
        assert len(groups) == 108
        for case, src in refs.items():
            assert src != case and groups[case] == groups[src]
            seen = {case}
            while src in refs:
                assert src not in seen
                seen.add(src)
                src = refs[src]
    return sorted(
        rows,
        key=lambda r: (
            r["fleet"],
            list(LEVELS).index(r["pressure"]),
            r["case_seed"],
            r["training_seed"],
        ),
    )


def write_csv(rows, filename):
    columns = dict.fromkeys(k for r in rows for k in r)
    with filename.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(columns), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def typed(row):
    out = {}
    for k, v in row.items():
        if not v:
            continue
        if k in (
            "archive",
            "previous",
            "model",
            "solver_source",
            "deterministic_sha256",
        ):
            out[k] = v
            continue
        try:
            out[k] = float(v) if "." in v or "e-" in v else int(v)
        except ValueError:
            out[k] = v
    return out


def read_csv(filename):
    with filename.open(encoding="utf-8-sig") as handle:
        return [typed(r) for r in csv.DictReader(handle)]


def split_losses(r, peers):
    """Apply nested upper bounds in order. Never count the same task loss twice.

    An online witness may need a different policy/seed. Separate any further
    improvement demonstrated only with advance knowledge of ground access.
    """
    count = min(r["observable"], r["capacity_s"] // 10)
    assert r["targets"] >= r["observable"] >= count >= r["pooled"] >= r["upper"]
    r["receiver_loss"] = r["observable"] - count
    r["release_loss"] = count - r["pooled"]
    r["owner_loss"] = r["pooled"] - r["upper"]
    assert (
        r["inaccessible"] + r["receiver_loss"] + r["release_loss"] + r["owner_loss"]
        == r["physical_min"]
    )
    online = ("traditional", "central", "local")
    best = max(p[k + "_done"] for p in peers for k in online)
    score = max(p[k + "_reward"] for p in peers for k in online)
    assert best <= r["lower"] and score <= r["net_lower"] + 1e-7
    r["offline_extra"] = r["lower"] - best
    r["offline_reward_extra"] = r["net_lower"] - score
    for k in online:
        r[k + "_online_recoverable"] = best - r[k + "_done"]
        r[k + "_online_regret"] = score - r[k + "_reward"]


def summary(rows, *, pool=True):
    """Use the same feasible lower bounds for all three model seeds of a physical case."""
    groups = defaultdict(list)
    for r in rows:
        groups[r["fleet"], r["pressure"], r["case_seed"]].append(r)
    data = []
    for copies in groups.values():
        assert len({r["deterministic_sha256"] for r in copies}) == 1
        for row in copies:
            r = row.copy()
            if pool:
                for k in ("lower", "net_lower"):
                    r[k] = max(x[k] for x in copies)
            split_losses(r, copies if pool else [r])
            r["unresolved"] = r["upper"] - r["lower"]
            r["net_unresolved"] = r["net_upper"] - r["net_lower"]
            r["exact_count"] = int(r["upper"] == r["lower"])
            r["exact_net"] = int(abs(r["net_upper"] - r["net_lower"]) < 1e-7)
            for branch in ARMS.values():
                prefix = branch + "_"
                done, net = r[prefix + "done"], r[prefix + "reward"]
                r[prefix + "recoverable"] = r["lower"] - done
                r[prefix + "regret"] = r["net_lower"] - net
                r[prefix + "overall"] = done / r["targets"]
                r[prefix + "urgent_rate"] = r[prefix + "high"] / r["urgent"]
                fragment = r[prefix + "downlinked_mbit"] - 160 * done
                recorded = r.setdefault(prefix + "uncredited_mbit", fragment)
                assert fragment >= 0 and fragment == recorded
                obs = r["observable"]
                if obs:
                    r[prefix + "observation"] = r[prefix + "images"] / obs
                    r[prefix + "observed_delivery"] = done / obs
                for name, v, lo, hi in (
                    ("delivery", done, r["lower"], r["upper"]),
                    ("attainment", net, r["net_lower"], r["net_upper"]),
                ):
                    ratio = fraction(v, lo, hi)
                    if ratio:
                        r[prefix + name + "_lo"], r[prefix + name + "_hi"] = ratio
            data.append(r)
    return data


def paired_interval(items, a, b, field, bootstrap):
    """Resample the independent mission seeds, never count weights as more missions."""
    buckets = defaultdict(list)
    for r in items:
        buckets[r["case_seed"]].append(r[a + "_" + field] - r[b + "_" + field])
    delta = np.array([mean(buckets[n]) for n in sorted(buckets)])
    return (
        float(delta.mean()),
        *np.percentile(delta[bootstrap].mean(axis=1), [2.5, 97.5]).tolist(),
    )


def tables(data):
    for count in (2, 3, 4, 0):
        for level in LEVELS:
            group = [
                r
                for r in data
                if (not count or r["fleet"] == count) and r["pressure"] == level
            ]
            if not group:
                continue
            trials = len({r["case_seed"] for r in group})
            bootstrap = np.random.default_rng(3520025).integers(
                0, trials, size=(10000, trials)
            )
            item = dict(
                fleet=count or "all", pressure=level, pairs=len(group), seeds=trials
            )
            for field in (
                "targets",
                "observable",
                "upper",
                "lower",
                "net_upper",
                "net_lower",
                "exact_count",
                "exact_net",
                "capacity_s",
                "inaccessible",
                "capacity_loss",
                "receiver_loss",
                "release_loss",
                "owner_loss",
                "offline_extra",
                "offline_reward_extra",
                "physical_min",
                "unresolved",
                "net_physical_min",
                "net_unresolved",
            ):
                item[field] = mean(r[field] for r in group)
            for arm in ARMS.values():
                if arm != "planner":
                    for field in ("online_recoverable", "online_regret"):
                        name = arm + "_" + field
                        item[name] = mean(r[name] for r in group)
                for field in (
                    "done",
                    "overall",
                    "urgent_rate",
                    "images",
                    "observation",
                    "observed_delivery",
                    "delivery_lo",
                    "delivery_hi",
                    "attainment_lo",
                    "attainment_hi",
                    "recoverable",
                    "reward",
                    "regret",
                    "downlinked_mbit",
                    "uncredited_mbit",
                    "pending_mbit",
                    "min_soc_pct",
                    "rx_empty_s",
                    "rx_no_contact_s",
                    "rx_low_soc_s",
                    "rx_other_action_s",
                    "rx_short_read_s",
                    "rx_sent_s",
                ):
                    name = arm + "_" + field
                    vals = [r[name] for r in group if name in r]
                    item[name] = mean(vals) if vals else None
                    if arm == "local" and field in (
                        "delivery_lo",
                        "attainment_lo",
                        "observation",
                    ):
                        item[field.split("_")[0] + "_valid"] = len(vals)
            for a, b in [
                ("local", "traditional"),
                ("central", "traditional"),
                ("local", "central"),
            ]:
                for field in ["overall", "urgent_rate", "reward"]:
                    ci = paired_interval(group, a, b, field, bootstrap)
                    for k, v in zip(("mean", "p025", "p975"), ci, strict=True):
                        item[f"{a}_minus_{b}_{field}_{k}"] = v
            yield {
                k: round(v, 9) if isinstance(v, float) else v for k, v in item.items()
            }


def main():
    if not __debug__:
        raise RuntimeError("Run the verifier without Python -O")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path)
    p.add_argument("--archive-dir", type=Path)
    p.add_argument(
        "--partial", action="store_true", help="Allow incomplete subsets for debugging"
    )
    p.add_argument(
        "--csv", type=Path, default=DOCS / "learning-v5-solver-evaluation.csv"
    )
    p.add_argument("--summary", type=Path)
    p.add_argument(
        "--per-model",
        action="store_true",
        help="Use only that archive's own feasible witnesses",
    )
    args = p.parse_args()
    if args.manifest and not args.archive_dir:
        p.error("--manifest needs --archive-dir")
    if args.archive_dir:
        if args.manifest:
            manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
            identifiers = (
                list(manifest.values()) if isinstance(manifest, dict) else manifest
            )
            if args.csv.exists():
                p.error("Use a new output CSV for a new manifest")
        else:
            old = read_csv(args.csv)
            identifiers = list(dict.fromkeys(r["archive"] for r in old))
        rows = audit(args.archive_dir, identifiers, partial=args.partial)
        if args.manifest:
            write_csv(rows, args.csv)
        else:
            assert rows == old
        print("Raw archives verified", len(identifiers))
    else:
        rows = read_csv(args.csv)
    summaries = list(tables(summary(rows, pool=not args.per_model)))
    if args.summary:
        write_csv(summaries, args.summary)
    print(
        "Matched settings",
        len(rows),
        "joint frames",
        sum(v for r in rows for k, v in r.items() if k.endswith("_frames")),
        "1 Hz storage samples",
        sum(v for r in rows for k, v in r.items() if k.endswith("_storage_samples")),
    )
    for r in summaries:
        if r["fleet"] == "all":
            print(
                r["pressure"],
                "completion",
                *[round(100 * r[f"{k}_overall"], 2) for k in ARMS.values()],
                "unresolved",
                round(r["unresolved"], 3),
            )


if __name__ == "__main__":
    main()
