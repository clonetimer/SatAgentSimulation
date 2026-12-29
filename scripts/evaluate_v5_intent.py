# 用途为复算保留任务意图对协同调度的影响。
# 参数包括归档目录、独立样本清单与复算选项。
# 输出为消融统计和样本示例。
"""One pre-specified V5 intent-retention ablation, isolated from the service.

Use the V5 BSK-RL interpreter. The default cohort is the second batch of all
high-pressure P5.2 cases. No fitting. No new sensors, messages or reward.
An unchanged deterministic action prefix is certified by the original log.
Rerun the full native episode only if the first differing decision exists.
"""

import argparse
import csv
import gzip
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src" / "sat_sim")]
from diagnose_v5_delivery import slack  # noqa: E402
from learning_protocol import Report, bit, target_id  # noqa: E402
from validate_v5_distributed import audit_run, prior, read, verify_heads  # noqa: E402


def held_actions(frame, decision, reports, later, must):
    """Exclude only new, negative-margin bids against a viable ongoing intent.

    A peer with a later speaking slot has not yet announced its next choice.
    Its tracking ID and feasibility bitmap are in the ordinary status packet.
    A mandatory sender loses any such protection. No remote state is consulted.
    """
    tracking = set()
    for name in later:
        r = reports[name]
        key = target_id(r.tracking)
        if key and name != must and (r.possible & bit(key)):
            tracking.add(key)
    return {
        c["index"]: c["target"]
        for c in decision["forecast"]["candidates"]
        if c["target"] in tracking
        and frame["target"] != c["target"]
        and slack(frame["opportunities"][c["index"] - 2]) < 0
    }


def first_intervention(run):
    histories = {n: m["frames"] for n, m in run["members"].items()}
    for i, f in enumerate(run["frames"][1:], 1):
        team = f["decision"]
        reports = {
            n: Report.decode(bytes.fromhex(h[i]["decision"]["status_hex"]))
            for n, h in histories.items()
        }
        order = team["order"]
        for j, n in enumerate(order):
            before = histories[n][i - 1]
            choice = histories[n][i]["decision"]
            held = held_actions(
                before, choice, reports, order[j + 1 :], team["protected_link"]
            )
            if choice["index"] in held:
                return i, n, int(before["seconds"]), held[choice["index"]]
    return None


def alternative(archive, pair):
    from learning_multisat import simulate, check_reset, diagnostics
    from learning_distributed import Agent, DistributedPolicy, Round

    class RetainingAgent(Agent):
        def decide(self, frame, trace, tick, messages, earlier, weights, training):
            assert not training
            inputs = trace.copy()
            result = super().decide(
                frame, trace, tick, messages, earlier, weights, False
            )
            if trace["index"] < 2:
                return result
            lease = Round(frame["seconds"], tick, self.plans, self.values, messages)
            later = lease.order[len(earlier) + 1 :]
            held = held_actions(frame, trace, lease.reports, later, lease.must)
            if trace["index"] not in held:
                return result
            original = held[trace["index"]]
            # One local reselection. Keep the complete pre-decision forecast
            # in telemetry and keep every unblocked candidate's original score.
            forecast = inputs["forecast"]
            blocked = set(trace["options"]) & held.keys()
            inputs["forecast"] = dict(
                forecast,
                candidates=[
                    c for c in forecast["candidates"] if c["index"] not in blocked
                ],
            )
            result = super().decide(
                frame, inputs, tick, messages, earlier, weights, False
            )
            inputs["forecast"] = forecast
            inputs["excluded"].update({str(i): "retained" for i in blocked})
            inputs["yielded_to"] = original
            trace.clear()
            trace.update(inputs)
            return result

    class Policy(DistributedPolicy):
        def reset(self, budgets, jobs):
            super().reset(budgets, jobs)
            self.agents = {
                n: RetainingAgent(
                    n, self.plans, self.values, budgets[n], self.streams[j]
                )
                for j, n in enumerate(sorted(budgets))
            }

    p = archive["policy"]
    head = prior(archive["steps"], p["p4"]["id"], json.dumps(p["p4"]["ppo"]))
    ctrl = Policy(head, archive["training_seed"], p["weights"])
    case, run = simulate(
        ctrl, archive["steps"], p["phase_deg"], pair["seed"], 3, "heavy"
    )
    run["coordination"] = diagnostics(run)
    original = pair["learned"]
    assert json.loads(json.dumps(case)) == pair["case"]
    check_reset(original, run)
    return run


def check_prefix(original, run, first):
    i, n, sec, target = first
    assert run["frames"][i - 1]["seconds"] == sec
    assert run["members"][n]["frames"][i]["decision"]["yielded_to"] == target
    for name, data in run["members"].items():
        old = original["members"][name]["frames"]
        for t, f in enumerate(data["frames"][:i]):
            assert {k: v for k, v in f.items() if k != "decision"} == {
                k: v for k, v in old[t].items() if k != "decision"
            }
            assert "yielded_to" not in f.get("decision", {})


def evaluate_one(out, archive, pair, *, read_only=False):
    original = pair["learned"]
    first = first_intervention(original)
    horizon = 60 * archive["steps"]
    ref = audit_run(pair, "learned", horizon)
    stats = dict(
        archive=archive["id"],
        training_seed=archive["training_seed"],
        fleet=archive["fleet_size"],
        case_seed=pair["seed"],
        first_s=first[2] if first else "",
        star=first[1] if first else "",
        target=first[3] if first else "",
        changes=0,
    )
    test = ref
    if first:
        # Never alter service archives. Persist the changed arm separately.
        file = out / f"{archive['id']}-{pair['seed']}.json.gz"
        if not file.exists():
            if read_only:
                raise FileNotFoundError(file)
            result = alternative(archive, pair)
            data = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
            with gzip.open(file, "xb", compresslevel=2) as stream:
                stream.write(data)
        with gzip.open(file, "rb") as stream:
            run = json.load(stream)
        from learning_multisat import check_reset

        check_reset(original, run)
        check_prefix(original, run, first)
        modified = dict(learned=run, case=pair["case"])
        test = audit_run(modified, "learned", horizon)
        verify_heads(
            modified,
            "learned",
            archive["policy"],
            archive["steps"],
            intent_guard=held_actions,
        )
        stats["changes"] = sum(
            "yielded_to" in f["decision"]
            for m in run["members"].values()
            for f in m["frames"][1:]
        )
        assert stats["changes"] > 0
    for source, name in ((ref, "old"), (test, "guard")):
        for col in (
            "done",
            "high",
            "downlinked_mbit",
            "pending_mbit",
            "reward",
            "rx_empty_s",
            "slew_s",
        ):
            stats[name + "_" + col] = source[col]
    return stats


def summarize(rows):
    """Paired comparison includes every case even if the guard never acted."""
    levels = defaultdict(lambda: defaultdict(dict))
    for row in rows:
        n = int(row["fleet"])
        seed, train = int(row["case_seed"]), int(row["training_seed"])
        block = levels[n][seed]
        if train in block:
            raise ValueError("Repeated evaluation")
        block[train] = row
    for n, cases in sorted(levels.items()):
        ordered = []
        for seed, block in sorted(cases.items()):
            if set(block) != {42, 902, 2026}:
                raise ValueError(
                    f"Incomplete evaluation for {n} satellites, seed {seed}"
                )
            ordered.extend(block[k] for k in sorted(block))
        changed = sum(int(r["changes"]) > 0 for r in ordered)
        print(f"{n} satellites, changed {changed}/{len(ordered)}")
        samples = np.random.default_rng(5200).integers(
            len(cases), size=(10000, len(cases))
        )
        for key, factor in (
            ("done", 5),
            ("high", 10),
            ("reward", 1),
            ("rx_empty_s", 1),
            ("slew_s", 1),
        ):
            values = (
                np.array(
                    [
                        [float(r[t + "_" + key]) for t in ("old", "guard")]
                        for r in ordered
                    ]
                )
                * factor
            )
            d = values[:, 1] - values[:, 0]
            by_case = d.reshape(-1, 3).mean(axis=1)
            interval = np.quantile(by_case[samples].mean(axis=1), [0.025, 0.975])
            print(
                f"  {key}",
                *[f"{v:.4f}" for v in (*values.mean(axis=0), d.mean(), *interval)],
                "wins",
                int((d > 0).sum()),
                "losses",
                int((d < 0).sum()),
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--summarize", type=Path, help="Read an existing CSV only")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument(
        "--read-only", action="store_true", help="Only recheck existing raw runs"
    )
    parser.add_argument(
        "--example", action="store_true", help="Only the 34037 diagnostic"
    )
    args = parser.parse_args()
    if args.summarize:
        with args.summarize.open(encoding="utf8", newline="") as stream:
            summarize(list(csv.DictReader(stream)))
        return
    if not args.archive_dir or not args.out:
        parser.error("Choose --summarize or provide --archive-dir and --out")
    if not __debug__:
        parser.error("Verification requires assertions")
    if args.example:
        ids = ["aafe3f2261b545698fdc9c099c46b668"]
    elif args.manifest:
        raw = json.loads(args.manifest.read_bytes())
        ids = sorted(raw.values() if isinstance(raw, dict) else raw)
    else:
        source = ROOT / "docs" / "engineering" / "learning-v5-p52-unseen.csv"
        with source.open(encoding="utf8") as stream:
            ids = sorted(
                {
                    r["archive"]
                    for r in csv.DictReader(stream)
                    if r["pressure"] == "heavy"
                }
            )
    if not args.read_only:
        args.out.mkdir(parents=True, exist_ok=True)
    rows = []
    for ident in ids:
        a = read(args.archive_dir, ident)
        assert a["id"] == ident and a["pressure"] == "heavy" and a["policy_source"]
        assert a["steps"] == 30 and a["task"] == "distributed"
        for p in [a, *a["holdouts"]]:
            if not args.example or p["seed"] == 34037:
                r = evaluate_one(args.out, a, p, read_only=args.read_only)
                rows.append(r)
                if r["changes"]:
                    print("changed", r, flush=True)
        print("verified", ident, len(rows), flush=True)
    keys = {(r["training_seed"], r["case_seed"], r["fleet"]) for r in rows}
    assert len(keys) == len(rows)
    if not args.example:
        assert keys == {
            (k, s + i, n)
            for n in (2, 3, 4)
            for k in (42, 902, 2026)
            for s in (64000, 74000, 84000)
            for i in (0, *range(31, 40))
        }
    rows.sort(key=lambda r: (r["fleet"], r["training_seed"], r["case_seed"]))
    dest = args.out / ("example.csv" if args.example else "ablation.csv")
    if dest.exists() or args.read_only:
        with dest.open(encoding="utf8", newline="") as stream:
            assert list(csv.DictReader(stream)) == [
                {k: str(v) for k, v in row.items()} for row in rows
            ]
    else:
        with dest.open("x", encoding="utf8", newline="") as stream:
            writer = csv.DictWriter(stream, list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    if not args.example:
        summarize(rows)


if __name__ == "__main__":
    main()
