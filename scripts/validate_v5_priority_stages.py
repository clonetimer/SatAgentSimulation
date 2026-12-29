# 用途为累计复算不同交付优先策略的影响。
# 参数包括冻结工况清单、归档目录和窗口划分选项。
# 输出为分阶段策略对照和轨迹检查结果。
"""Cumulative V5 delivery controls on already frozen P5.2 solver scenarios.

Run this offline, in one isolated V5 interpreter per shard. Interventions are
scoped to that process. Only the original simulator reset and locked actor are
used. A recorded trace can be checked again without loading the native runtime.
"""

import argparse
import csv
import gzip
import json
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from validate_v5_distributed import audit_run, read
from validate_v5_priority import delivery_times, order, write
from validate_v5_service import first_contact

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "sat_sim"))
import learning_priority as priority  # noqa: E402
from learning_protocol import Round, target_id  # noqa: E402


class ValueRound(Round):
    """New bidding order, retaining the original radio, urgency and queue."""

    def __init__(self, now, tick, plans, values, messages):
        super().__init__(now, tick, plans, values, messages)
        names = sorted(plans)
        self.order = sorted(
            names,
            key=lambda n: (
                n != self.radio,
                -(self.reports[n].flags >> 3),
                -values.get(target_id(self.reports[n].tracking), 0),
                (names.index(n) - tick) % len(names),
            ),
        )


def replay(stage, data, case, actor, slots=None):
    import learning_distributed as policy
    from learning_multisat import (
        check_reset,
        configuration,
        simulate,
        diagnostics,
        pressure_rules,
    )

    controller = policy.DistributedPolicy(
        actor, data["seed"], data["policy"]["weights"], delivery=True
    )
    # A None partition restores the ordinary priority/shortest-remaining queue.
    # The first step also removes readiness rewards and expiring-pass exceptions.
    with ExitStack() as stack:
        if stage != "learned":
            stack.enter_context(patch.object(policy, "PriorityRound", ValueRound))
            stack.enter_context(patch.object(policy, "partition", lambda *_: None))
        if slots:
            limits = dict(case["case"]["pressure"], slots_s=slots)
            stack.enter_context(
                patch.object(pressure_rules, "constraints", lambda *_: limits)
            )
        if stage == "value":
            stack.enter_context(patch.object(priority, "booking", lambda *_: None))
        generated, record = simulate(
            controller,
            data["steps"],
            configuration(data["fleet_size"]),
            case["seed"],
            3,
            data["pressure"],
        )
    assert controller.active
    if slots:
        assert generated == dict(case["case"], pressure=limits)
        record["coordination"] = diagnostics(record)
    else:
        assert generated == case["case"]
        check_reset(case.get("original", case["learned"]), record)
    return record


def audit(stage, case, record):
    old = case.get("original", case["learned"])
    assert record["members"].keys() == old["members"].keys()
    for n, m in record["members"].items():
        base = old["members"][n]
        assert m["frames"][0] == base["frames"][0]
        assert all(m[k] == base[k] for k in ("orbit", "pass_budget", "targets"))
        for f in m["frames"][1:]:
            assert (f["decision"]["delivery"]["booking"] is None) or stage == "ready"
            assert len(bytes.fromhex(f["decision"]["status_hex"])) == 16
            assert len(bytes.fromhex(f["decision"]["intent_hex"])) == 3
    values = {j["id"]: j["value"] for j in case["case"]["targets"]}
    links = case["benchmark"]["bound"]["links"]
    win = priority.first_window(links)
    tally = priority.tally(record, win, links, values)
    pair = {
        **case,
        stage: record,
        "delivery": {"window": list(win) if win else None, stage: tally},
    }
    first_contact(pair, stage)
    ledger = audit_run(pair, stage, 1800)
    handoffs, events = order(record)
    assert len(events) == ledger["done"]
    return dict(
        handoffs=handoffs,
        **delivery_times(events, win, tally["sent"]),
        ready=tally["ready_count"],
        sent=tally["sent_count"],
        sent_value=tally["sent_value"],
        **{
            k: ledger[k]
            for k in (
                "high",
                "done",
                "reward",
                "pending_mbit",
                "downlinked_mbit",
                "frames",
                "storage_samples",
            )
        },
    )


def split_window(case):
    """Move three seconds from the first booking to just before the second."""
    first, second, last = case["pressure"]["slots_s"]
    a, b = first
    c, _ = second
    assert a < b - 3 < c - 4
    slots = [[a, b - 3], [c - 4, c - 1], second, last]
    assert sum(y - x for x, y in slots) == case["pressure"]["receiver_s"]
    return slots


def audit_split(stage, case, slots, record, delivery_format):
    p = dict(case, pressure=dict(case["pressure"], slots_s=slots))
    pair = {
        "case": p,
        stage: record,
        "delivery": {"active": True, "format": delivery_format},
    }
    ledger = audit_run(pair, stage, 1800)
    assert len(order(record)[1]) == ledger["done"]
    start, end = slots[1]
    parts = []
    tasks = []
    for i, f in enumerate(record["frames"][1:], 1):
        for n, m in record["members"].items():
            a, b = m["frames"][i - 1 : i + 1]
            if not b["downlinked_mbit"]:
                continue
            target = b["decision"]["partition"]
            if not b["buffers"][target]:
                tasks.append(f"{target}@{b['seconds']:g}")
            if start < f["seconds"] <= end:
                assert a["seconds"] >= start
                parts.append(
                    f"{n}.{target} {a['buffers'][target]:g}->{b['buffers'][target]:g}"
                )

    def count(t):
        return len(next(f["completed"] for f in record["frames"] if f["seconds"] == t))

    return dict(
        before=count(start),
        after=count(end),
        short_tx_mbit=" | ".join(parts),
        sequence_seconds=" ".join(tasks),
        **{
            k: ledger[k]
            for k in (
                "high",
                "done",
                "reward",
                "pending_mbit",
                "downlinked_mbit",
                "frames",
                "storage_samples",
            )
        },
    )


def evaluate(args, data, env):
    actor = None
    for p in [data, *data["holdouts"]]:
        row = dict(
            reference=data["id"],
            fleet=data["fleet_size"],
            pressure=data["pressure"],
            case_seed=p["seed"],
            training_seed=data["training_seed"],
            model=data["policy_source"],
        )
        slots = split_window(p["case"]) if args.split_window else None
        if slots:
            row.update(short_start_s=slots[1][0], short_end_s=slots[1][1])
        for stage in ("ready", "learned") if slots else ("value", "ready"):
            tag = "split-" if slots else ""
            name = args.traces / f"{tag}{data['id']}-{p['seed']}-{stage}.json.gz"
            if name.exists() or args.read_only:
                with gzip.open(name, "rt", encoding="utf8") as file:
                    raw = json.load(file)
                assert raw["source"] == data["id"] and raw["seed"] == p["seed"]
                assert raw["stage"] == stage and raw["model"] == data["policy_source"]
                assert raw.get("slots") == slots
                record = raw["record"]
            else:
                from learning_multisat import PPOController

                if actor is None:
                    actor = PPOController(
                        env, data["seed"], data["policy"]["p4"]["ppo"]
                    ).model.policy
                record = replay(stage, data, p, actor, slots)
                raw = dict(
                    source=data["id"],
                    seed=p["seed"],
                    model=data["policy_source"],
                    stage=stage,
                    slots=slots,
                    record=record,
                )
                tmp = name.with_suffix(".part")
                with gzip.open(tmp, "wt", compresslevel=1, encoding="utf8") as file:
                    json.dump(raw, file, separators=(",", ":"), allow_nan=False)
                tmp.replace(name)
            if slots:
                initial = {
                    n: (m["frames"][0], m["orbit"], m["targets"], m["pass_budget"])
                    for n, m in record["members"].items()
                }
                if stage == "ready":
                    same_reset = initial
                else:
                    assert initial == same_reset
                metrics = audit_split(
                    stage, p["case"], slots, record, p["delivery"]["format"]
                )
            else:
                metrics = audit(stage, p, record)
            row.update({stage + "_" + k: v for k, v in metrics.items()})
        yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--archive-dir", required=True, type=Path)
    parser.add_argument("--traces", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--pressure", choices=("medium", "heavy"))
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument(
        "--split-window",
        action="store_true",
        help="Separate 3-second booking diagnostic, first 4-sat batch with weights 42",
    )
    args = parser.parse_args()
    if not __debug__:
        parser.error("Checks require assertions")
    with args.manifest.open(encoding="utf8", newline="") as file:
        sources = sorted(
            {
                r["archive"]
                for r in csv.DictReader(file)
                if not args.split_window
                or (r["fleet"], r["training_seed"], r["case_seed"])
                == ("4", "42", "34000")
                if r["pressure"]
                in ([args.pressure] if args.pressure else ["medium", "heavy"])
            }
        )
    if not sources:
        parser.error("No matching archives")
    env = None
    if not args.read_only:
        from learning_multisat import OpportunityEnv
        import torch

        torch.set_num_threads(1)
        args.traces.mkdir(parents=True, exist_ok=True)
        env = OpportunityEnv(30)
    rows = []
    try:
        for i, ident in enumerate(sources, 1):
            data = read(args.archive_dir, ident)
            assert data["id"] == ident and data["steps"] == 30
            assert data["benchmark"] and data["task"] == "distributed"
            assert (
                data["policy"]
                == read(args.archive_dir, data["policy_source"])["policy"]
            )
            print(
                f"{i}/{len(sources)} {ident} {data['fleet_size']} {data['pressure']} {data['seed']}",
                flush=True,
            )
            rows.extend(evaluate(args, data, env))
    finally:
        if env is not None:
            env.close()
    assert len(rows) == len({(r["reference"], r["case_seed"]) for r in rows})
    write(args.out, rows)
    print(
        "Checked",
        2 * len(rows),
        "split-window rollouts" if args.split_window else "intermediate rollouts",
    )


if __name__ == "__main__":
    main()
