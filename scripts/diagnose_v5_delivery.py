# 用途为追查多星任务未完整交付的环节。
# 参数包括归档目录、样本分组与观测尝试路径。
# 输出为交付诊断和观测尝试明细。
"""Offline V5 P5.2 diagnosis. Never imports BSK-RL, trains, or changes a policy.

Run after validate_v5_distributed.py. The two optimistic bounds pool the
receiver over all satellites and relax slew, visibility, storage and energy.
They are *not* alternative simulated trajectories or reward predictions.
"""

import argparse
import csv
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "engineering"
ARMS = {"baseline": "central", "initial": "initial", "learned": "local"}


def optimistic(ready, values, slots, ticks=10):
    """Maximum complete image count, high count and gross value in a relaxation.

    Equal-sized payloads, common deadline, preemptible, no service before
    release. Remove idle time and right-justify service. In any feasible
    assignment sort served jobs by first service, then pack them in that
    order: the suffix starting at job i must contain its entire suffix load.
    Earlier blocks have nested sets of eligible jobs, so a highest-value
    eligible job can be exchanged into the first block without harm.
    """
    seconds = [s for a, b in slots for s in range(a, b)]
    if ticks < 1 or seconds != sorted(set(seconds)):
        raise ValueError("Expected ordered disjoint receiver intervals")
    unsent = set(ready)
    served = []
    for start in seconds[len(seconds) % ticks :: ticks]:
        options = (k for k in unsent if ready[k] <= start)
        chosen = max(options, key=lambda k: (values[k], k), default=None)
        if chosen is not None:
            served.append(chosen)
            unsent.remove(chosen)
    return totals(served, values)


def totals(served, values):
    return (
        len(served),
        sum(values[k] == 6 for k in served),
        sum(values[k] for k in served),
    )


def slack(op):
    """Available ticks minus the uncapped PassBudget.decide slew proxy."""
    return math.ceil(op["closes_in_s"]) - math.ceil(20 + math.degrees(op["angle_rad"]))


def options_at_start(members, owner, i, key):
    """Alternatives in the same archived decision. No lookahead or proposed commands.

    A peer blocked by the owner's intent cannot be assumed to have free time.
    Report an optimistic screen and its narrower idle-while-eligible subset.
    """
    alternatives = set()
    for name, member in members.items():
        h = member["frames"]
        start, current = h[i - 1], h[i]
        d = current["decision"]
        fc = d["forecast"]
        for item in fc["candidates"]:
            ix = item["index"]
            op = start["opportunities"][ix - 2]
            if slack(op) < 0:
                continue
            if name == owner:
                if ix in d["options"]:
                    alternatives.add("local_other")
                    if op["value"] == 6:
                        alternatives.add("local_high")
                continue
            if (
                op["id"] == key
                and d["excluded"].get(str(ix)) == "claimed"
                and d["options"] != [1]
                and item["capacity_mbit"] >= fc["queued_mbit"] + 160
            ):
                alternatives.add("peer")
                if current["action"] == 0:
                    alternatives.add("peer_charging")
                if start["action"] == 1 and start["target"] == key:
                    alternatives.add("incumbent")
                    chosen = members[owner]["frames"]
                    previous = chosen[i - 1]["target"]
                    if current["action"] == 1 and current["target"] == previous:
                        alternatives.add("swap")
    return alternatives


def classify(members, name, jobs, high, before, attempted, counts):
    """Merge consecutive observation commands by owner and physical target ID.

    Count the last outcome per *missed* high-value target separately from
    attempt outcomes. An interrupted attempt is censored, not a failed slew.
    """
    frames = members[name]["frames"]
    for i, f in enumerate(frames[1:], 1):
        start = frames[i - 1]
        decision = f["decision"]
        for cost in decision["forecast"]["candidates"]:
            k = cost["target"]
            if k not in high:
                continue
            before[k].add("candidate")
            if "options" in decision and cost["index"] in decision["options"]:
                before[k].add("option")
            elif "excluded" in decision:
                before[k].add(decision["excluded"].get(str(cost["index"]), "forced"))
        if f["action"] != 1:
            continue
        k = f["target"]
        if k not in high or (start["action"] == 1 and start["target"] == k):
            continue
        # Event-triggered decisions on another satellite can split one slew.
        j = i
        while (
            j + 1 < len(frames)
            and frames[j + 1]["target"] == k
            and frames[j + 1]["action"] == 1
        ):
            j += 1
        end = frames[j]
        op = start["opportunities"][decision["index"] - 2]
        assert op["id"] == k
        margin = slack(op)
        clipped = margin < 0
        kind = "clipped" if clipped else "unclipped"
        cost = next(c for c in decision["forecast"]["candidates"] if c["target"] == k)
        if clipped:
            assert cost["duration_s"] == math.ceil(op["closes_in_s"])
            if "options" in decision:
                options = options_at_start(members, name, i, k)
                for label in options:
                    counts["alternative_" + label] += 1
                counts["alternative_any"] += bool(options)
                counts["alternative_none"] += not options
                if "incumbent" in options:
                    counts["incumbent_challenger_captured"] += k in end["captured"]
        if k in end["captured"]:
            outcome = "imaged"
        elif end["seconds"] >= jobs[k]["end_s"]:
            outcome = "expired"
        elif j + 1 == len(frames):
            outcome = "horizon"
        else:
            outcome = ("charge", "retarget", "radio")[frames[j + 1]["action"]]
        counts[f"{kind}_{outcome}"] += 1
        counts["attempt_s"] += int(end["seconds"] - start["seconds"])
        if outcome != "imaged":
            counts["unfinished_s"] += int(end["seconds"] - start["seconds"])
        attempted[k].append((end["seconds"], outcome, margin))


def assess(pair, branch):
    case, run = pair["case"], pair[branch]
    slots = case["pressure"]["slots_s"]
    assert len(slots) == 3
    values = {j["id"]: j["value"] for j in case["targets"]}
    high = {k for k in values if values[k] == 6}
    counts = Counter(runs=1, targets=len(values), high=len(high))
    members = run["members"]
    final = run["frames"][-1]
    captured, delivered = set(final["captured"]), set(final["completed"])
    earliest, actual = {}, {}
    attempts, before = defaultdict(list), defaultdict(set)
    for name, m in members.items():
        p = m["pass_budget"]
        assert (p["rate_mbit_s"], p["image_mbit"], p["packet_mbit"]) == (16, 160, 4)
        jobs = {j["id"]: j for j in m["targets"]}
        for key, job in jobs.items():
            if job["end_s"] > job["start_s"]:
                # First possible storage write is at least one tick after opening.
                earliest[key] = min(earliest.get(key, math.inf), job["start_s"] + 1)
        h = m["frames"]
        classify(members, name, jobs, high, before, attempts, counts)
        for f in h[1:]:
            if f.get("capture_s") is not None:
                key = f["target"]
                assert key not in actual and f["collected_mbit"] == 160
                actual[key] = f["capture_s"]
    assert captured == actual.keys() and all(
        earliest[k] <= s for k, s in actual.items()
    )
    assert delivered <= captured
    for k in high - captured:
        if k in attempts:
            # No duplicate observation commands within a step. On a handover,
            # use the latest attempt across the constellation, counted once.
            _, outcome, margin = max(attempts[k])
            assert outcome != "imaged"
            counts["miss_" + outcome] += 1
            counts["miss_multiple_attempts"] += len(attempts[k]) > 1
            counts["miss_last_clipped"] += margin < 0
        elif "candidate" not in before[k]:
            counts["miss_not_candidate"] += 1
        elif branch == "baseline":
            counts["miss_unselected"] += 1  # Joint admissible tuples were not logged.
        elif "option" in before[k]:
            counts["miss_declined"] += 1
        else:
            counts["miss_filtered"] += 1
            if before[k] == {"candidate", "local_capacity"}:
                counts["filtered_local_only"] += 1
            elif before[k] == {"candidate", "shared_capacity"}:
                counts["filtered_shared_only"] += 1
            else:
                counts["filtered_other_or_mixed"] += 1
    counts["pending_high"] = len((captured - delivered) & high)
    counts["imaged"] = len(captured)
    counts["imaged_high"] = len(captured & high)
    realized = totals(delivered, values)
    frozen = optimistic(actual, values, slots)
    relaxed = optimistic(earliest, values, slots)
    for i, label in enumerate(("done", "urgent", "gross")):
        assert realized[i] <= frozen[i] <= relaxed[i]
        for key, result in (
            ("executed", realized),
            ("fixed_images", frozen),
            ("optimistic", relaxed),
        ):
            counts[f"{key}_{label}"] = result[i]
    assert (
        counts["imaged_high"] == counts["clipped_imaged"] + counts["unclipped_imaged"]
    )
    assert counts["high"] == counts["imaged_high"] + sum(
        counts["miss_" + label]
        for label in (
            "charge",
            "expired",
            "horizon",
            "radio",
            "retarget",
            "not_candidate",
            "unselected",
            "declined",
            "filtered",
        )
    )
    for start, end in zip(run["frames"], run["frames"][1:]):
        now, stop = start["seconds"], end["seconds"]
        for idx, (a, b) in enumerate(slots, 1):
            if a <= now < b:
                assert stop <= b
                counts[f"pass{idx}_sent_s"] += end["downlinked_mbit"] / 16
                if (
                    start["storage_mbit"] == 0
                    and "sender" not in end["decision"]["service"]
                ):
                    counts[f"pass{idx}_empty_s"] += stop - now
    return counts, attempts


def matched_handoffs(pair, when):
    """First physical disagreement only, selected without looking at outcomes.

    One arm starts a negative-slack attempt, the other assigns that same
    target to a different owner with nonnegative slack. Both directions count.
    Subsequent decisions can differ and no causal reward delta is assumed.
    """
    if when == "":
        return {}
    a, b = pair["initial"], pair["learned"]
    i = next(j + 1 for j, f in enumerate(a["frames"]) if f["seconds"] == int(when))
    assert b["frames"][i - 1]["seconds"] == int(when)
    for name in a["members"]:
        x = a["members"][name]["frames"][i - 1]
        y = b["members"][name]["frames"][i - 1]
        for k in ("observation", "opportunities", "soc", "buffers", "target", "action"):
            assert x[k] == y[k]

    def assignments(arm):
        result = {}
        for name, m in arm["members"].items():
            past, f = m["frames"][i - 1 : i + 1]
            if f["action"] == 1:
                op = past["opportunities"][f["decision"]["index"] - 2]
                if op["value"] == 6:
                    result[f["target"]] = name, slack(op), past["target"] == f["target"]
        return result

    original, trained = assignments(a), assignments(b)
    matches = {}
    for k in original.keys() & trained.keys():
        (n, s, active), (m, t, continuing) = original[k], trained[k]
        if n != m and (s < 0) != (t < 0):
            # Ignore a negative-slack *continuation*. Its cost to finish can
            # differ from a new start, even at the same instantaneous angle.
            if active if s < 0 else continuing:
                continue
            matches[k] = "initial" if s < 0 else "learned"
    return matches


def diagnose(folder, source, label, observations):
    groups = defaultdict(Counter)
    with source.open(encoding="utf-8-sig", newline="") as f:
        index = defaultdict(dict)
        for row in csv.DictReader(f):
            if row["pressure"] in ("medium", "heavy"):
                ident = row["archive"]
                if not re.fullmatch("[0-9a-f]{32}", ident):
                    raise ValueError("Invalid archive identifier")
                seed = int(row["case_seed"])
                assert seed not in index[ident]
                index[ident][seed] = row
    for ident, results in index.items():
        archive = json.loads((folder / f"{ident}.json").read_bytes())
        assert archive["id"] == ident and archive["mission"]["receivers"] == 1
        samples = [archive, *archive["holdouts"]]
        assert (
            len(samples) == len(results)
            and {p["seed"] for p in samples} == results.keys()
        )
        for pair in samples:
            row = results[pair["seed"]]
            n, level = archive["fleet_size"], archive["pressure"]
            assert int(row["fleet"]) == n and row["pressure"] == level
            assert int(row["training_seed"]) == archive["training_seed"]
            matches = matched_handoffs(pair, row["first_learned_change_s"])
            for branch, tag in ARMS.items():
                details, attempts = assess(pair, branch)
                if branch != "baseline":
                    for key, negative in matches.items():
                        label_ = "negative" if branch == negative else "nonnegative"
                        details[f"paired_{label_}"] += 1
                        details[f"paired_{label_}_done"] += (
                            key in pair[branch]["frames"][-1]["completed"]
                        )
                for name in ("sent", "empty"):
                    duration = sum(details[f"pass{i}_{name}_s"] for i in (1, 2, 3))
                    assert duration == float(row[f"{tag}_rx_{name}_s"])
                assert details["executed_done"] == int(row[f"{tag}_done"])
                assert details["executed_urgent"] == int(row[f"{tag}_high"])
                assert details["pending_high"] == int(row[f"{tag}_high_pending"])
                groups[n, level, tag, int(row["training_seed"])].update(details)
                if (label == "evaluation" and tag in ("central", "initial")) or (
                    label == "unseen" and tag == "local"
                ):
                    for rows in attempts.values():
                        for _, outcome, margin in rows:
                            observations[
                                label, n, level, pair["seed"], margin, outcome
                            ] += 1
        del samples, pair, archive
    if not groups:
        raise ValueError("No medium or heavy P5.2 results found")
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--attempts", type=Path, help="Optional calibration histogram")
    parser.add_argument(
        "--sets",
        nargs="+",
        choices=["evaluation", "unseen"],
        default=["evaluation", "unseen"],
    )
    args = parser.parse_args()
    rows = {}
    observations = Counter()
    for label in args.sets:
        for key, group in diagnose(
            args.archive_dir, DOCS / f"learning-v5-p52-{label}.csv", label, observations
        ).items():
            rows[(label, *key)] = group
        print(
            label,
            "verified",
            sum(v["runs"] for k, v in rows.items() if k[0] == label),
            "runs",
            flush=True,
        )
    fields = sorted(set().union(*rows.values()) - {"runs"})
    with args.output.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(
            ["set", "fleet", "pressure", "arm", "training_seed", "runs", *fields]
        )
        for key, c in rows.items():
            writer.writerow([*key, c["runs"], *(c[f] for f in fields)])
    if args.attempts:
        with args.attempts.open("x", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(
                ["set", "fleet", "pressure", "case", "slack_s", "outcome", "count"]
            )
            for key, count in sorted(observations.items()):
                writer.writerow([*key, count])


if __name__ == "__main__":
    main()
