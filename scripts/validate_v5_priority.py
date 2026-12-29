# 用途为核查高价值任务的完整交付和策略执行。
# 参数包括样本清单、归档目录和策略复算选项。
# 输出为逐样本结果及策略配对表。
"""Read-only V5 delivery evaluation audit, native actor replay and paired estimates.

No training and no simulator rollout. Use the isolated V5 interpreter for
--actors. Read either a key-to-UUID JSON manifest or this script's output CSV.
"""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean

import numpy as np

from validate_v5_distributed import (
    LEVELS,
    audit_run,
    close,
    read,
    verify_heads,
)
from validate_v5_service import first_contact
from validate_v5_solver import (
    check_batch,
    check_indicators,
    digest,
    verify_bound,
)


def physical_key(p):
    return digest(
        {
            **{k: p[k] for k in ("case", "traditional", "planner", "volume") if k in p},
            **{k: p["benchmark"][k] for k in ("access", "bound")},
        }
    )


def manifest(path):
    if path.suffix == ".json":
        return sorted(set(json.loads(path.read_text(encoding="utf8")).values()))
    with path.open(encoding="utf8", newline="") as file:
        return sorted({r["archive"] for r in csv.DictReader(file)})


def commands(record):
    return [
        (f["seconds"], f["action"], f["target"], f["decision"].get("partition"))
        for m in record["members"].values()
        for f in m["frames"][1:]
    ]


def service_differences(record, values):
    """Count grant and partition changes on exactly the same queued states.

    A diagnostic of local decisions, not a counterfactual trajectory. In
    particular two runs can have different stock before their first pass.
    """
    names = list(record["members"])
    counts = dict(
        tx_slots=0,
        contested_slots=0,
        grant_changes=0,
        deferred_for_capture=0,
        partition_changes=0,
        protected_bids=0,
        blocked_bids=0,
        actor_changes=0,
        actor_choices=0,
    )
    for i, frame in enumerate(record["frames"][1:], 1):
        requests = {}
        heads = {}
        for j, n in enumerate(names):
            before, after = record["members"][n]["frames"][i - 1 : i + 1]
            d = after["decision"]
            if decision := d.get("delivery"):
                if len(d["options"]) > 1:
                    counts["actor_choices"] += 1
                    counts["actor_changes"] += decision["actor_index"] != d["index"]
                for bid in decision["bids"]:
                    counts["protected_bids"] += bid["protected"]
                    if bid["blocked"]:
                        assert bid["protected"] and bid["index"] != d["index"]
                        counts["blocked_bids"] += 1
            sizes = before["buffers"]
            pending = [k for k, size in sizes.items() if size]
            if not d["valid"][1] or not pending:
                continue
            k = heads[n] = min(pending, key=lambda k: (-values[k], sizes[k], k))
            remaining = d["forecast"]["remaining_mbit"]
            left = d["forecast"]["pass_s"]
            requests[n] = (
                remaining >= sizes[k],
                values[k],
                16 * left >= sizes[k],
                -sizes[k],
                -left,
                -((j - i + 1) % len(names)),
            )
        radio = frame["decision"]["radio"]
        if not radio:
            assert not requests
            continue
        assert radio in requests
        counts["contested_slots"] += len(requests) > 1
        counts["grant_changes"] += radio != max(requests, key=requests.get)
        sent = record["members"][radio]["frames"][i]
        if sent["decision"].get("delivery") and sent["target"]:
            counts["deferred_for_capture"] += 1
        if sent["downlinked_mbit"]:
            counts["tx_slots"] += 1
            counts["partition_changes"] += heads[radio] != sent["decision"]["partition"]
    return counts


def order(record):
    """Find the final native sample of every partition and check the UI event clock."""
    events = {}
    images = {}
    handoffs = 0
    prior = {}
    for i, frame in enumerate(record["frames"][1:], 1):
        active = {}
        for n, m in record["members"].items():
            a, b = m["frames"][i - 1 : i + 1]
            if b["target"]:
                active[b["target"]] = n
                if prior.get(b["target"], n) != n:
                    handoffs += 1
            if b["collected_mbit"]:
                assert b["target"] not in images
                images[b["target"]] = n, b["capture_s"]
            if b["downlinked_mbit"]:
                k = b["decision"]["partition"]
                if not b["buffers"][k]:
                    assert a["buffers"][k] == b["downlinked_mbit"] and k not in events
                    last = b["storage_start_s"] + b["storage_samples_mbit"].index(
                        b["storage_mbit"]
                    )
                    owner, captured = images[k]
                    assert owner == n and last == frame["seconds"] and captured < last
                    assert not events or events[next(reversed(events))][2] < last
                    events[k] = n, captured, last
        assert set(events) == set(frame["completed"])
        prior = active
    return handoffs, events


def delivery_times(events, window, sent):
    """Order final packets across owners, including images captured during a pass."""
    start, end = window or (0, 0)
    first = [j for j, (_, _, t) in events.items() if start < t <= end]
    # The window summary itself groups IDs by owner, not delivery time.
    assert sorted(first) == sorted(sent)
    return {
        "first_deliveries": " ".join(first),
        "deliveries": " ".join(
            f"{owner}.{key}@{shot:g}>{last:g}"
            for key, (owner, shot, last) in events.items()
        ),
    }


def check_policy(root, data):
    assert data["task"] == "distributed" and data["comparison"] == "centralized"
    model = read(root, data["policy_source"])
    assert not model.get("policy_source")
    for k in (
        "task",
        "steps",
        "version",
        "training",
        "training_seed",
        "policy",
        "fleet_size",
    ):
        assert data[k] == model[k], k
    p = data["policy"]
    assert p["p4"]["seed"] == model["seed"] == data["training_seed"]
    assert len(data["training"]) == len(p["central"]["scores"]) == 300
    assert data["training"] == [f["score"] for f in p["curriculum"]]
    mission = data["mission"]
    assert mission["framework"]["environment"] == "ConstellationTasking"
    assert mission["framework"]["agents"] == list("ABCD"[: data["fleet_size"]])
    assert mission["receivers"] == 1
    assert (
        mission["messages"]["status_bytes"] == 16
        and mission["messages"]["intent_bytes"] == 3
    )
    sat = mission["satellite"]
    assert (
        sat["batteryStorageCapacity"],
        sat["dataStorageCapacity"],
        sat["instrumentBaudRate"],
        sat["transmitterBaudRate"],
        sat["transmitterPacketSize"],
    ) == (288000, 2400000000, 160000000, -16000000, -4000000)


def check_archive(root, data, cache, actors, previous):
    check_policy(root, data)
    n, level, train = data["fleet_size"], data["pressure"], data["training_seed"]
    horizon = 60 * data["steps"]
    assert horizon == 1800
    extra, fraction, capacity = LEVELS[level]
    pairs = [data, *data["holdouts"]]
    baseline = previous.get((n, level, train, data["seed"]))
    if baseline:
        reference = read(root, baseline)
        prior = {p["seed"]: p for p in [reference, *reference["holdouts"]]}
        assert data["policy_source"] == reference["policy_source"]
    if len(pairs) == 10:
        assert [p["seed"] for p in pairs] == [
            data["seed"],
            *range(data["seed"] + 31, data["seed"] + 40),
        ]
    for i, p in enumerate(pairs):
        seed, case = p["seed"], p["case"]
        assert seed == case["seed"] and len(case["targets"]) == 8 + extra
        assert seed > train + max(data["policy"]["p4"]["episodes"], 1010)
        pressure = case.get("pressure") or {}
        assert pressure.get("window_fraction", 1) == fraction
        assert pressure.get("receiver_s") == capacity
        assert all(j["value"] == (1, 3, 6)[j["priority"] - 1] for j in case["targets"])
        if baseline:
            old = prior[seed]
            assert p["original"] == old["learned"]
            for key in ("case", "baseline", "planner", "traditional", "volume"):
                assert old.get(key) == p.get(key), key
            for key in ("bound", "access", "quantity_plan"):
                assert old["benchmark"][key] == p["benchmark"][key]
        all_keys = ["traditional", "baseline", "original", "learned", "planner"]
        if "volume" in p:
            all_keys.append("volume")
        schedules = p["original"]["members"]
        slots = {
            j
            for m in schedules.values()
            for a, b in m["pass_budget"]["windows"]
            for j in range(a, b)
        }
        active = len(slots) * 16 < 160 * len(case["targets"])
        assert (
            p["delivery"]["active"] == active
            and p["delivery"]["format"] == data["delivery"]["format"]
        )
        if not active:
            assert p["original"] == p["learned"]
        sig = physical_key(p)
        idx = (n, level, seed)
        fresh = idx not in cache
        assert cache.setdefault(idx, sig) == sig, idx
        row = dict(
            fleet=n,
            pressure=level,
            training_seed=train,
            case_seed=seed,
            distribution=case["distribution"],
            archive=data["id"],
            sample=i,
            anchor=data["seed"],
            model=data["policy_source"],
            solver_reference=baseline or "",
            arm_active=int(active),
            delivery_format=data["delivery"]["format"],
            all_frames=0,
            storage_samples=0,
            changed=int(commands(p["learned"]) != commands(p["original"])),
            actor_replay=int(actors),
        )
        row.update(verify_bound(p, all_keys, horizon, resolve=fresh))
        ledger = {}
        for k in all_keys:
            r = ledger[k] = audit_run(p, k, horizon)
            row["all_frames"] += r["frames"]
            row["storage_samples"] += r["storage_samples"]
            if k in ("original", "learned", "baseline") and actors:
                verify_heads(p, k, data["policy"], data["steps"])
            if k not in ("original", "learned"):
                for m in ("done", "high", "reward"):
                    row[f"{k}_{m}"] = r[m]
                continue
            members = p[k]["members"]
            assert list(members) == list(schedules)
            for name, m in members.items():
                mate = schedules[name]
                assert m["frames"][0] == mate["frames"][0]
                assert all(m[v] == mate[v] for v in ("pass_budget", "targets", "orbit"))
                assert (
                    sum(len(f["storage_samples_mbit"]) for f in m["frames"][1:])
                    == horizon
                )
            transfers, events = order(p[k])
            assert len(events) == r["done"]
            service = first_contact(p, k)
            times = delivery_times(
                events, p["delivery"]["window"], p["delivery"][k]["sent"]
            )
            row.update({f"{k}_{metric}": value for metric, value in times.items()})
            assert (
                service["high_count"] == r["high"]
                and service["high_total"] == row["urgent"]
            )
            samples = [f for m in members.values() for f in m["frames"]]
            row.update(
                {
                    f"{k}_{m}": r[m]
                    for m in (
                        "frames",
                        "done",
                        "high",
                        "images",
                        "high_missed",
                        "high_pending",
                        "reward",
                        "downlinked_mbit",
                        "pending_mbit",
                        "rx_empty_s",
                        "slew_s",
                        "payload_bytes",
                    )
                }
            )
            row.update(
                {
                    f"{k}_{m}": v
                    for m, v in service.items()
                    if m in ("ready_count", "sent_count", "sent_value", "sent_mbit")
                }
            )
            values = {t["id"]: t["value"] for t in case["targets"]}
            diff = service_differences(p[k], values)
            if k == "original" or not active:
                assert diff["grant_changes"] == diff["partition_changes"] == 0
            row.update({f"{k}_{key}": count for key, count in diff.items()})
            for phase in ("ready", "sent"):
                row[f"{k}_{phase}_high"] = sum(
                    values[t] == 6 for t in p["delivery"][k][phase]
                )
            row[k + "_handoffs"] = transfers
            row[k + "_min_soc"] = round(min(f["soc"] for f in samples), 9)
            row[k + "_terminal_soc"] = round(
                mean(m["frames"][-1]["soc"] for m in members.values()), 9
            )
            row[k + "_fragment_mbit"] = sum(
                160 - s
                for m in members.values()
                for s in m["frames"][-1]["buffers"].values()
                if 0 < s < 160
            )
            close(row[k + "_fragment_mbit"], r["downlinked_mbit"] - r["done"] * 160)
        check_indicators(p, dict(row), ledger)
        for k in ("volume_done", "volume_high", "volume_reward"):
            row.setdefault(k, "")
        yield row
    check_batch(data, pairs)
    summary = data["evaluation"]["delivery"]
    assert summary["format"] in ("v5-delivery-1", "v5-delivery-2")
    assert summary["format"] == data["delivery"]["format"] and summary["count"] == len(
        pairs
    )
    assert summary["active"] == sum(p["delivery"]["active"] for p in pairs)
    assert summary["with_contact"] == sum(
        p["delivery"]["window"] is not None for p in pairs
    )
    for k in ("learned", "original"):
        for metric, v in summary[k].items():
            close(v, mean(p["delivery"][k][metric] for p in pairs))


def audit(root, ids, actors):
    rows = []
    cache = {}
    previous = {}
    path = (
        Path(__file__).resolve().parents[1]
        / "docs/engineering/learning-v5-solver-evaluation.csv"
    )
    if path.exists():
        with path.open(encoding="utf8", newline="") as stream:
            for row in csv.DictReader(stream):
                if row["sample"] == "0":
                    previous[
                        int(row["fleet"]),
                        row["pressure"],
                        int(row["training_seed"]),
                        int(row["case_seed"]),
                    ] = row["archive"]
    for idx, key in enumerate(ids, 1):
        data = read(root, key)
        assert data["id"] == key
        print(
            f"{idx}/{len(ids)} {key} {data['fleet_size']} {data['pressure']} {data['seed']}",
            flush=True,
        )
        try:
            rows.extend(check_archive(root, data, cache, actors, previous))
        except Exception as err:
            err.add_note(f"Archive {key}")
            raise
    keys = [
        (r["fleet"], r["pressure"], r["training_seed"], r["case_seed"]) for r in rows
    ]
    assert len(set(keys)) == len(rows)
    return rows


def measures(row, branch):
    return np.array(
        [
            row[branch + "_done"] * 100 / row["targets"],
            row[branch + "_high"] * 100 / row["urgent"],
            row[branch + "_reward"],
            row[branch + "_ready_count"],
            row[branch + "_sent_count"],
            row[branch + "_sent_value"],
            row[branch + "_sent_mbit"],
            row[branch + "_pending_mbit"],
            row[branch + "_downlinked_mbit"],
            row[branch + "_rx_empty_s"],
            row[branch + "_handoffs"],
            row[branch + "_min_soc"] * 100,
            row[branch + "_terminal_soc"] * 100,
            row[branch + "_high_missed"],
            row[branch + "_high_pending"],
            row[branch + "_slew_s"],
            row[branch + "_fragment_mbit"],
            row[branch + "_ready_high"],
            row[branch + "_sent_high"],
        ]
    )


NAMES = (
    "completion_pct",
    "high_pct",
    "reward",
    "ready",
    "sent",
    "sent_value",
    "sent_mbit",
    "backlog_mbit",
    "downlinked_mbit",
    "empty_s",
    "handoffs",
    "min_soc_pct",
    "end_soc_pct",
    "high_missed",
    "high_pending",
    "slew_s",
    "fragment_mbit",
    "ready_high",
    "sent_high",
)


def paired(rows):
    """Keep all vehicle counts and learned heads sharing a seed in the same draw."""
    groups = defaultdict(list)
    for r in rows:
        for n in (r["fleet"], "all"):
            for train in (r["training_seed"], "all"):
                groups[r["pressure"], n, train].append(r)
    for (level, n, train), samples in groups.items():
        by_seed = defaultdict(list)
        for r in samples:
            by_seed[r["case_seed"]].append(
                [measures(r, k) for k in ("original", "learned")]
            )
        assert len({len(items) for items in by_seed.values()}) == 1
        table = np.array([np.mean(by_seed[k], axis=0) for k in sorted(by_seed)])
        delta = table[:, 1] - table[:, 0]
        draws = np.random.default_rng(5701).integers(
            0, len(table), size=(10000, len(table))
        )
        means = table.mean(axis=0)
        lo, hi = np.quantile(delta[draws].mean(axis=1), [0.025, 0.975], axis=0)
        for i, name in enumerate(NAMES):
            yield dict(
                pressure=level,
                fleet=n,
                training_seed=train,
                metric=name,
                pairs=len(samples),
                physical_seeds=len(table),
                original=round(means[0, i], 8),
                learned=round(means[1, i], 8),
                delta=round(delta[:, i].mean(), 8),
                lower95=round(lo[i], 8),
                upper95=round(hi[i], 8),
            )


def validate_design(rows, cohort):
    anchors = [34000, 44000, 54000]
    levels = list(LEVELS)
    assert len({r["delivery_format"] for r in rows}) == 1
    if cohort in ("fresh", "confirmation"):
        offset = 100000 if cohort == "fresh" else 200000
        anchors = [a + offset for a in anchors]
        levels = ["medium", "heavy"]
    expected = {
        (n, level, s, k)
        for n in (2, 3, 4)
        for level in levels
        for s in (42, 902, 2026)
        for a in anchors
        for k in [a, *range(a + 31, a + 40)]
    }
    assert {
        (r["fleet"], r["pressure"], r["training_seed"], r["case_seed"]) for r in rows
    } == expected
    assert len(rows) == len(expected)
    if cohort == "original":
        assert all(r["solver_reference"] for r in rows)
    else:
        assert not any(r["solver_reference"] for r in rows)


def write(path, rows):
    with path.open("w", encoding="utf8", newline="") as stream:
        output = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        output.writeheader()
        output.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--cohort",
        choices=("original", "fresh", "confirmation", "partial"),
        required=True,
    )
    parser.add_argument(
        "--actors",
        action="store_true",
        help="Also replay frozen PPO using isolated V5 Python",
    )
    options = parser.parse_args()
    if not __debug__:
        parser.error("Validation requires Python assertions")
    ids = manifest(options.manifest)
    rows = audit(options.archive_dir, ids, options.actors)
    rows.sort(
        key=lambda r: (
            list(LEVELS).index(r["pressure"]),
            r["fleet"],
            r["case_seed"],
            r["training_seed"],
        )
    )
    if options.cohort != "partial":
        validate_design(rows, options.cohort)
        report = list(paired(rows))
        write(options.out.with_suffix(".paired.csv"), report)
        for r in report:
            if r["fleet"] == r["training_seed"] == "all" and r["metric"] in (
                "completion_pct",
                "high_pct",
                "reward",
                "sent",
            ):
                print(
                    r["pressure"],
                    r["metric"],
                    r["original"],
                    r["learned"],
                    "95%",
                    r["lower95"],
                    r["upper95"],
                )
    write(options.out, rows)
    print(
        "Verified archives, pairs, joint frames, 1 Hz samples:",
        len(ids),
        len(rows),
        sum(r["all_frames"] for r in rows),
        sum(r["storage_samples"] for r in rows),
    )


if __name__ == "__main__":
    main()
