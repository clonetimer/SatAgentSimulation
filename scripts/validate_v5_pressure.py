# 用途为复核接收资源受限时的双星调度对照。
# 参数包括分档测试表与可选的原始归档目录。
# 输出为策略配对统计和动作核对结果。
"""Reproduce the V5 P5.1 paired comparison, optionally checking local raw archives.

Run from the project checkout. No native simulator or trained model is required.
Pass --archive-dir to also check the model identity and the per-satellite records.
Use --course to compare the shared receiver policy with both historical controls.
Use --feedback to compare against dispatch, the previous course and the
unchanged initial head. With archives, reconstruct credit and contact feedback.
Use --diagnostics for paired results of the two separate interventions. Supply
--archive-dir and --control-dirs ORIGINAL_ZERO UNSEEN_ZERO CREDIT to also
verify the workbench and the two independent simulations frame by frame.
With the native V5 interpreter, --replay-initial also reruns the heavy-load
ablation from the same frozen P4 and the joint head's initial weights.
"""

import argparse
import csv
import json
import math
import re
import sys
from collections import Counter
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

import numpy as np


RESULTS = (
    Path(__file__).resolve().parents[1]
    / "docs/engineering/learning-v5-p51-pressure.csv"
)
METRICS = (
    "completion_pp",
    "high_pp",
    "downlinked_mbit",
    "pending_mbit",
    "peak_mbit",
    "A_end_soc_pct",
    "B_end_soc_pct",
    "reward",
)


def observations(row, tag):
    count = int(row["targets"])
    return [
        100 * int(row[tag + "_done"]) / count,
        200 * int(row[tag + "_high"]) / count,
        *(float(row[tag + "_" + name]) for name in METRICS[2:]),
    ]


def paired_results(rows, tags=("v4", "ppo")):
    """Resample entire missions. Never count the three weights as independent draws."""
    cases = sorted({row["case_seed"] for row in rows})
    weights = sorted({row["training_seed"] for row in rows})
    pairs = {(row["case_seed"], row["training_seed"]): row for row in rows}
    if len(pairs) != len(rows) or len(pairs) != len(cases) * len(weights):
        raise ValueError("Missing or duplicate case/model pair")
    per_case = np.array(
        [
            [
                [observations(pairs[seed, train], tag) for tag in tags]
                for train in weights
            ]
            for seed in cases
        ]
    ).mean(axis=1)
    if not np.isfinite(per_case).all():
        raise ValueError("Non-finite evaluation")
    baseline, learned = per_case.mean(axis=0)
    difference = per_case[:, 1] - per_case[:, 0]
    rng = np.random.default_rng(5100)
    sample = rng.integers(0, len(cases), size=(10000, len(cases)))
    low, high = np.quantile(difference[sample].mean(axis=1), [0.025, 0.975], axis=0)
    return dict(
        zip(METRICS, zip(baseline, learned, learned - baseline, low, high), strict=True)
    )


def read(root, key):
    if not re.fullmatch("[0-9a-f]{32}", key):
        raise ValueError("Invalid archive ID")
    return json.loads((root / (key + ".json")).read_text(encoding="utf8"))


def verify_run(row, pair, branch, tag):
    record = pair[branch]
    diagnostic = "unshifted_done" in row
    local = [record["members"][name]["frames"] for name in ("A", "B")]
    pressure = pair["case"].get("pressure")
    slots = pressure["slots_s"] if pressure else [[0, 1800]]
    if diagnostic:
        assert pressure["window_fraction"] == 0.25
        assert sum(b - a for a, b in slots) == 90
    elif pressure:
        assert 100 * pressure["window_fraction"] == int(row["window_pct"])
        assert sum(b - a for a, b in slots) == int(row["receiver_s"])
    done = set()
    peak = sent = first_pass = 0
    assert len(record["frames"]) == int(row[tag + "_frames"])
    for name, frames in zip(("A", "B"), local, strict=True):
        soc = [f["observation"]["battery_charge_fraction"] * 100 for f in frames]
        assert math.isclose(soc[-1], float(row[f"{tag}_{name}_end_soc_pct"]))
        assert math.isclose(min(soc), float(row[f"{tag}_{name}_min_soc_pct"]))
        if not diagnostic:
            assert sum(f["soc"] < 0.35 for f in frames) == int(
                row[f"{tag}_{name}_below35_frames"]
            )
            assert frames[-1]["total_downlinked_mbit"] == float(
                row[f"{tag}_{name}_tx_mbit"]
            )
    previous = [0, 0]
    values = {job["id"]: job["value"] for job in pair["case"]["targets"]}
    buffers = {k: m["frames"][0]["buffers"] for k, m in record["members"].items()}
    t = 0
    for team, a, b in zip(
        record["frames"][1:], local[0][1:], local[1][1:], strict=True
    ):
        assert team["seconds"] == a["seconds"] == b["seconds"]
        assert a["action"] != 2 or b["action"] != 2
        if tag in {"course", "initial", "feedback", "zero", "unshifted"}:
            service = team["decision"]["service"]
            assert service["at_s"] == t
            assert service["queued_mbit"] == sum(previous)
            usable = set()
            for member in record["members"].values():
                budget = member["pass_budget"]
                assert budget["rate_mbit_s"] == 16 and budget["packet_mbit"] == 4
                for begin, end in budget["windows"]:
                    usable.update(range(max(t, begin), end))
            assert service["remaining_mbit"] == 16 * len(usable)
            assert service["high_reserve_mbit"] % 160 == 0
            assert service["high_reserve_mbit"] <= max(
                0, 16 * len(usable) - sum(previous)
            )
            senders = [n for n, f in zip(("A", "B"), (a, b)) if f["action"] == 2]
            assert senders == ([service["sender"]] if "sender" in service else [])
            if senders:
                name = service["sender"]
                start = buffers[name]
                key = min(
                    (k for k in start if start[k] > 0),
                    key=lambda k: (-values[k], start[k], k),
                )
                frame = a if name == "A" else b
                assert frame["decision"]["partition"] == service["target"] == key
                assert start[key] - frame["buffers"][key] == frame["downlinked_mbit"]
            buffers = {"A": a["buffers"], "B": b["buffers"]}
        prior = done
        for levels in zip(
            a["storage_samples_mbit"], b["storage_samples_mbit"], strict=True
        ):
            drops = [u - v for u, v in zip(previous, levels) if u > v]
            if drops:
                assert len(drops) == 1 and drops[0] in (4, 8, 12, 16)
                assert any(left <= t < right for left, right in slots)
                sent += drops[0]
                if slots[0][0] <= t < slots[0][1]:
                    first_pass += drops[0]
            peak = max(peak, sum(levels))
            previous = levels
            t += 1
        assert t == team["seconds"] and sent == team["total_downlinked_mbit"]
        assert sum(previous) == team["storage_mbit"]
        done = {
            key
            for member in (a, b)
            for key in member["captured"]
            if member["buffers"][key] == 0
        }
        assert done == set(team["completed"])
        assert prior <= done
        assert team["reward_terms"]["delivery"] == sum(
            job["value"] for job in pair["case"]["targets"] if job["id"] in done - prior
        )
    targets = pair["case"]["targets"]
    assert len(targets) == int(row["targets"])
    urgent = {job["id"] for job in targets if job["priority"] == 3}
    assert len(urgent) * 2 == len(targets)
    assert t == 1800 and len(done) == int(row[tag + "_done"])
    assert len(urgent & done) == int(row[tag + "_high"])
    captured = {job for frames in local for job in frames[-1]["captured"]}
    if not diagnostic:
        assert len(urgent & captured) == int(row[tag + "_high_captured"])
        assert len(urgent & (captured - done)) == int(row[tag + "_high_pending"])
        assert len(urgent - captured) == int(row[tag + "_high_missed"])
        assert sent + sum(previous) == 160 * int(row[tag + "_images"])
    assert sent == float(row[tag + "_downlinked_mbit"])
    assert sent + sum(previous) == 160 * sum(len(h[-1]["captured"]) for h in local)
    assert peak == float(row[tag + "_peak_mbit"])
    assert sum(previous) == float(row[tag + "_pending_mbit"])
    reward = sum(sum(f["reward_terms"].values()) for f in record["frames"])
    assert math.isclose(reward, float(row[tag + "_reward"]), abs_tol=1e-9)
    # Include partial attempts by either spacecraft, but do not classify
    # a target acquired later in the episode as a missed observation.
    missed_time = math.fsum(
        f["duration_s"]
        for history in local
        for f in history[1:]
        if f["action"] == 1 and f["target"] not in captured
    )
    return missed_time, first_pass


def replay_initial(data, rows):
    """No training or archive writes. Reset just the joint scheduling head."""
    from learning_constellation import cooperative_experiment
    from learning_joint_policy import PRIOR, SERVICE_PRIOR

    references = [data, *data["holdouts"]]
    result = cooperative_experiment(
        data["seed"],
        0,
        data["steps"],
        frozen=dict(data["policy"], weights=PRIOR | SERVICE_PRIOR),
        samples=[r["seed"] for r in references],
        comparison="v4_dispatch",
        pressure="heavy",
        benchmarks=[
            dict(
                seed=r["seed"],
                case=r["case"],
                baseline=r["baseline"],
                learned=r["previous"],
            )
            for r in references
        ],
    )
    for sample in [result, *result["holdouts"]]:
        row = rows[sample["seed"]]
        policy = sample["learned"]
        frames = policy["frames"]
        members = [policy["members"][n]["frames"] for n in ("A", "B")]
        peak = max(
            x + y
            for a, b in zip(*members, strict=True)
            for x, y in zip(
                a.get("storage_samples_mbit", []),
                b.get("storage_samples_mbit", []),
                strict=True,
            )
        )
        actual = [
            100 * policy["completion"],
            100 * policy["high_completion"],
            frames[-1]["total_downlinked_mbit"],
            frames[-1]["storage_mbit"],
            peak,
            *(100 * m[-1]["soc"] for m in members),
            sum(f["reward"] for f in frames),
        ]
        assert len(frames) == int(row["initial_frames"])
        np.testing.assert_allclose(
            actual, observations(row, "initial"), rtol=1e-10, atol=1e-10
        )


def verify_outlook(members, index, forecast, bias):
    """Use only pre-action target windows, viewing angles and local queues."""
    begin, end = int(forecast["begin_s"]), int(forecast["end_s"])
    prior = {n: m["frames"][index - 1] for n, m in members.items()}
    taken = set.union(*(set(f["captured"]) for f in prior.values()))
    new = set()
    queue_limit = supply = 0
    for n, f in prior.items():
        assert forecast["at_s"] == f["seconds"] <= begin
        coverage = [
            (max(begin, a), min(end, b))
            for a, b in members[n]["pass_budget"]["windows"]
            if a < end and begin < b
        ]
        if not coverage:
            continue
        allowed = 16 * sum(b - a for a, b in coverage)
        queue_limit += min(f["storage_mbit"], allowed)
        ready = []
        for option in f["opportunities"]:
            release = option["opens_in_s"]
            wait = release if release > 0 else math.degrees(option["angle_rad"])
            required = math.ceil(wait + 20)
            if option["id"] in taken or required > option["closes_in_s"]:
                continue
            if f["seconds"] + required < max(b for _, b in coverage):
                ready.append(option["id"])
        new.update(ready)
        supply += min(f["storage_mbit"] + 160 * len(ready), allowed)
    ceiling = (end - begin) * 16
    floor = min(ceiling, queue_limit)
    raw = min(ceiling, supply, queue_limit + 160 * len(new))
    assert forecast["ceiling_mbit"] == ceiling and forecast["ready_mbit"] == floor
    assert forecast["uncorrected_mbit"] == raw
    assert math.isclose(forecast["bias"], bias, abs_tol=1e-12)
    assert math.isclose(
        forecast["predicted_mbit"], max(floor, raw + bias * ceiling), abs_tol=1e-8
    )


def verify_feedback(pair, branch, *, apply_correction=True):
    """Reconstruct pass settlement and action credits from native member histories.

    No episode summaries or simulator helpers are used as reference values.
    """
    run = pair[branch]
    frames = run["frames"]
    members = run["members"]
    target_values = {v["id"]: v["value"] for v in pair["case"]["targets"]}
    assert set(target_values.values()) <= {1, 3, 6}
    intervals = set()
    sent = {}
    for name, member in members.items():
        assert member["pass_budget"]["image_mbit"] == 160
        for begin, end in member["pass_budget"]["windows"]:
            intervals.update(range(begin, end))
        previous = member["frames"][0]
        for f in member["frames"][1:]:
            remaining = previous["storage_mbit"]
            assert previous["seconds"] == int(previous["seconds"])
            for t, size in enumerate(
                f["storage_samples_mbit"], int(previous["seconds"])
            ):
                if size < remaining:
                    assert t not in sent and f["action"] == 2
                    sent[t] = remaining - size
                remaining = size
            previous = f
    starts = sorted(t for t in intervals if t - 1 not in intervals)
    ends = sorted(t + 1 for t in intervals if t + 1 not in intervals)
    windows = list(zip(starts, ends, strict=True))
    bookings = {}
    bias = 0
    settled = 0
    allocated = [f["reward"] for f in frames]
    shifts = []
    for i, f in enumerate(frames[1:], 1):
        t = frames[i - 1]["seconds"]
        info = f["decision"]["service"]["outlook"]
        assert info["settled_count"] == settled
        assert math.isclose(info["bias"], bias, abs_tol=1e-12)
        if settled == len(windows):
            assert info["next"] is None
        else:
            begin, end = windows[settled]
            assert info["next"]["begin_s"] == max(t, begin)
            assert info["next"]["end_s"] == end
            verify_outlook(members, i, info["next"], bias)
        expected = [(a, b) for a, b in windows if a not in bookings and a <= t + 120]
        assert [(p["begin_s"], p["end_s"]) for p in info["issued"]] == expected
        for forecast in info["issued"]:
            verify_outlook(members, i, forecast, bias)
            bookings[forecast["begin_s"]] = forecast
        closed = f.get("contacts_closed", [])
        assert len(closed) == sum(t < b <= f["seconds"] for b in ends)
        for row in closed:
            begin, end = windows[settled]
            assert all(row[k] == v for k, v in bookings[begin].items())
            received = sum(sent.get(tick, 0) for tick in range(begin, end))
            busy = sum(tick in sent for tick in range(begin, end))
            assert row["actual_mbit"] == received
            assert row["busy_s"] == busy and row["idle_s"] == end - begin - busy
            residual = received - bookings[begin]["predicted_mbit"]
            assert row["error_mbit"] == residual
            bias = min(0, max(-1, bias + 0.4 * residual / (16 * (end - begin))))
            assert math.isclose(row["next_bias"], bias, abs_tol=1e-12)
            settled += 1
        if not apply_correction:
            bias = 0
        done = sorted(set(f["completed"]) - set(frames[i - 1]["completed"]))
        sources = f.get("credit_sources", [])
        assert [r["target"] for r in sources] == done
        for source, key in zip(sources, done, strict=True):
            (owner,) = (
                name for name, m in members.items() if key in m["frames"][i]["captured"]
            )
            history = members[owner]["frames"]
            assert source["owner"] == owner and history[i]["buffers"][key] == 0
            (capture,) = (
                j
                for j in range(1, i)
                if history[j]["target"] == key and history[j]["collected_mbit"] == 160
            )
            start = 1 + max(j for j in range(capture) if history[j]["target"] != key)
            assert source["capture"] == capture and source["first"] == start
            value = target_values[key]
            allocated[i] -= value
            duration = frames[capture]["seconds"] - frames[start - 1]["seconds"]
            for j in range(start, capture + 1):
                allocated[j] += (
                    0.6
                    * value
                    * (frames[j]["seconds"] - frames[j - 1]["seconds"])
                    / duration
                )
            chunks = {
                j: history[j - 1]["buffers"][key] - history[j]["buffers"][key]
                for j in range(capture + 1, i + 1)
                if history[j - 1]["buffers"][key] > history[j]["buffers"][key]
            }
            assert (
                list(chunks) == source["transmissions"] and sum(chunks.values()) == 160
            )
            for j, bits in chunks.items():
                assert history[j]["decision"]["partition"] == key
                allocated[j] += 0.4 * value * bits / 160
            shifts.append(value * (1 - 0.4 * chunks[i] / 160))
            assert math.isclose(shifts[-1], source["shifted"])
    assert settled == len(windows)
    assert all(
        math.isclose(credit, f["training_credit"], abs_tol=1e-10)
        for f, credit in zip(frames, allocated, strict=True)
    )
    assert math.isclose(math.fsum(allocated), run["score"], abs_tol=1e-9)
    assert math.isclose(run["credit"]["total"], run["score"], abs_tol=1e-9)
    assert math.isclose(run["credit"]["shifted"], math.fsum(shifts), abs_tol=1e-9)


def verify_actions(pair, policy, branch="learned", *, flips=None):
    """Check the frozen head and change one input at a time at identical states.

    These are local action flips, not independent trajectories. Never apply
    counterfactual actions to the recorded state or recompute mission returns.
    """
    import torch
    from learning_delivery import shared_choices
    from learning_feedback import ServiceTracker
    from learning_joint_policy import (
        FEEDBACK_PRIOR,
        PRIOR,
        SERVICE_PRIOR,
        pair_features,
    )
    from learning_reserve import PassBudget
    from learning_team import joint_choices

    run = pair[branch]
    members = run["members"]
    heads = []
    for name in ("weights", "initial_weights"):
        w = policy[name]
        heads.append(
            torch.tensor(
                [w[k] for k in PRIOR | SERVICE_PRIOR | FEEDBACK_PRIOR],
                dtype=torch.float32,
            )
        )
    if branch == "initial":
        heads.reverse()
    budgets = {n: PassBudget(**m["pass_budget"]) for n, m in members.items()}
    tracker = ServiceTracker(budgets)
    totals = Counter()
    views = {
        n: SimpleNamespace(
            run=SimpleNamespace(frames=[m["frames"][0]]),
            targets=m["targets"],
            image_size=budgets[n].image_mbit,
        )
        for n, m in members.items()
    }
    fleet = SimpleNamespace(case=pair["case"], budgets=budgets, locals=views)
    for i, frame in enumerate(run["frames"][1:], 1):
        recorded = frame["decision"]
        step = {n: m["frames"][i] for n, m in members.items()}
        masks = {n: np.array(f["decision"]["valid"]) for n, f in step.items()}
        probs = {n: np.array(f["decision"]["probabilities"]) for n, f in step.items()}
        pairs, trace, must = joint_choices(fleet, masks, probs, shared=True)
        pairs, must, service = shared_choices(
            fleet, pairs, trace, must, tracker=tracker
        )
        assert (
            len(pairs) == recorded["alternatives"]
            and must == recorded["protected_link"]
        )
        assert all(recorded["service"][k] == v for k, v in service.items())

        def scores(s):
            return torch.from_numpy(
                np.stack(pair_features(fleet, pairs, trace, list(probs.values()), s))
            )

        base = scores(service)
        logits = base @ heads[0]
        selected = int(logits.argmax())
        assert list(pairs[selected]) == recorded["pair"]
        assert math.isclose(
            float(logits.log_softmax(0)[selected].exp()),
            recorded["probability"],
            abs_tol=1e-6,
        )
        assert float(base[selected, -1]) == recorded["service"]["borrowed_images"]
        totals["frames"] += 1
        if len(pairs) > 1:
            totals["choices"] += 1
            totals["weight_changes"] += int(selected != int((base @ heads[1]).argmax()))
            outlook = service["outlook"]
            if outlook["bias"] and outlook["next"]:
                totals["feedback_choices"] += 1
                contact = outlook["next"]
                without = dict(
                    outlook,
                    bias=0,
                    next=dict(
                        contact, bias=0, predicted_mbit=contact["uncorrected_mbit"]
                    ),
                )
                trial = scores(dict(service, outlook=without)) @ heads[0]
                totals["feedback_changes"] += int(selected != int(trial.argmax()))
                if flips is not None and selected != int(trial.argmax()):
                    flips.append((i, list(pairs[int(trial.argmax())])))
        tracker.after(run["frames"][i - 1]["seconds"], step)
        for n, v in views.items():
            v.run.frames.append(step[n])
    return totals


def verify_archives(root, rows, initial=False, actions=False):
    if not __debug__:
        raise RuntimeError("Archive assertions require a non-optimized interpreter")
    action_stats = {}
    acquisition = {}
    for key, group in groupby(
        sorted(rows, key=lambda r: r["archive"]), key=lambda r: r["archive"]
    ):
        data = read(root, key)
        group = list(group)
        if initial and group[0]["level"] == "heavy":
            replay_initial(data, {int(r["case_seed"]): r for r in group})
        source = read(root, data["policy_source"])
        assert (
            data["policy"] == source["policy"]
            and data["training"] == source["training"]
        )
        assert data["comparison"] == "v4_dispatch"
        if "previous" in data:
            old = read(root, data["benchmark_id"])
            assert old["policy"]["p4"] == data["policy"]["p4"]
            assert old["training_seed"] == data["training_seed"]
            assert old["mission"]["satellite"] == data["mission"]["satellite"]
            assert old["mission"]["receivers"] == data["mission"]["receivers"] == 1
            if "feedback_done" in group[0]:
                assert old["policy"]["format"] == "v5-cooperative-2"
                assert data["policy"]["format"] == "v5-cooperative-3"
                assert len(data["training"]) == 300
                assert data["policy"]["initial_weights"] != data["policy"]["weights"]
                for step, episode in enumerate(data["policy"]["curriculum"], 1):
                    assert episode["seed"] == source["training_seed"] + step
                    assert math.isclose(
                        episode["credit"]["total"], episode["score"], abs_tol=1e-9
                    )
            else:
                assert data["policy"]["format"] == "v5-cooperative-2"
            assert [r["score"] for r in data["policy"]["curriculum"]] == data[
                "training"
            ]
            for p, q in zip(
                [data, *data["holdouts"]], [old, *old["holdouts"]], strict=True
            ):
                assert p["case"] == q["case"] and p["seed"] == q["seed"]
                assert p["baseline"] == q["baseline"] and p["previous"] == q["learned"]
        by_seed = {pair["seed"]: pair for pair in [data, *data["holdouts"]]}
        for row in group:
            pair = by_seed.pop(int(row["case_seed"]))
            assert row["training_archive"] == source["id"]
            assert int(row["training_seed"]) == data["training_seed"]
            assert row["level"] == data.get("pressure", "normal")
            for member in ("A", "B"):
                base, ppo = (
                    pair[side]["members"][member] for side in ("baseline", "learned")
                )
                assert base["frames"][0] == ppo["frames"][0]
                assert (
                    base["targets"] == ppo["targets"] and base["orbit"] == ppo["orbit"]
                )
            verify_run(row, pair, "baseline", "v4")
            if "feedback_done" in row:
                assert row["benchmark_archive"] == data["benchmark_id"]
                for branch, tag in (
                    ("previous", "course"),
                    ("initial", "initial"),
                    ("learned", "feedback"),
                ):
                    for name in ("A", "B"):
                        sat = pair[branch]["members"][name]
                        ref = pair["baseline"]["members"][name]
                        assert sat["frames"][0] == ref["frames"][0]
                        assert all(
                            sat[k] == ref[k]
                            for k in ("orbit", "targets", "pass_budget")
                        )
                    costs = verify_run(row, pair, branch, tag)
                    if row["level"] in ("medium", "heavy"):
                        acquisition.setdefault((row["level"], tag), []).append(costs)
                    if tag == "course":
                        continue
                    verify_feedback(pair, branch)
                    if actions:
                        result = verify_actions(pair, data["policy"], branch)
                        if branch == "learned":
                            action_stats.setdefault(row["level"], Counter()).update(
                                result
                            )
            elif "course_done" in row:
                assert row["benchmark_archive"] == data["benchmark_id"]
                verify_run(row, pair, "previous", "ppo")
                verify_run(row, pair, "learned", "course")
            else:
                verify_run(row, pair, "learned", "ppo")
        assert not by_seed
    for level, totals in action_stats.items():
        print(level, "fixed-state action check", dict(totals))
    for (level, tag), costs in sorted(acquisition.items()):
        seconds, mbit = np.mean(costs, axis=0)
        print(
            level,
            tag,
            f"uncaptured target attempts {seconds:.2f} s, first slot {mbit:.2f} Mbit",
        )


def verify_diagnostics(root, controls, rows):
    """Check both interventions against the same held-out cases and source runs."""
    if not __debug__:
        raise RuntimeError("Archive assertions require a non-optimized interpreter")
    residual = dict(zip(("original", "unseen"), controls[:2], strict=True))
    for key, group in groupby(
        sorted(rows, key=lambda r: r["archive"]), key=lambda r: r["archive"]
    ):
        data = read(root, key)
        assert data["id"] == key and data["pressure"] == "heavy"
        by_seed = {p["seed"]: p for p in [data, *data["holdouts"]]}
        for row in group:
            seed = int(row["case_seed"])
            pair = by_seed.pop(seed)
            filename = f"{key}-{seed}.json"
            zero = json.loads(
                (residual[row["batch"]] / filename).read_text(encoding="utf8")
            )
            delivery = json.loads((controls[2] / filename).read_text(encoding="utf8"))
            meta = zero["row"]
            assert key == meta["archive"] == delivery["archive"]
            assert seed == meta["case_seed"] == delivery["seed"]
            assert (
                int(row["training_seed"])
                == data["training_seed"]
                == meta["training_seed"]
                == delivery["training_seed"]
            )
            assert int(row["fixed_state_flips"]) == meta["fixed_state_flips"]
            assert row["first_change_s"] == str(meta["first_change_s"])
            assert pair["case"] == zero["case"] == delivery["case"]
            for tag, run in (
                ("feedback", pair["learned"]),
                ("zero", zero["without_residual"]),
                ("unshifted", delivery["learned"]),
            ):
                for name in ("A", "B"):
                    member = run["members"][name]
                    base = pair["learned"]["members"][name]
                    assert member["frames"][0] == base["frames"][0]
                    assert all(
                        member[k] == base[k]
                        for k in ("orbit", "targets", "pass_budget")
                    )
                trial = dict(case=pair["case"], learned=run)
                verify_run(row, trial, "learned", tag)
                verify_feedback(trial, "learned", apply_correction=tag != "zero")
        assert not by_seed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--csv", type=Path, default=RESULTS)
    source.add_argument("--course", action="store_true")
    source.add_argument("--feedback", action="store_true")
    source.add_argument("--diagnostics", action="store_true")
    parser.add_argument("--archive-dir", type=Path)
    parser.add_argument(
        "--control-dirs",
        type=Path,
        nargs=3,
        metavar=("ORIGINAL_ZERO", "UNSEEN_ZERO", "CREDIT"),
    )
    parser.add_argument("--replay-initial", action="store_true")
    parser.add_argument(
        "--check-actions",
        action="store_true",
        help="Rebuild actions from V5 P4 proposal probabilities (requires V5 Python and feedback archives)",
    )
    args = parser.parse_args()
    if args.replay_initial:
        if not args.archive_dir:
            parser.error("--replay-initial requires --archive-dir")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/sat_sim"))
    path = RESULTS.with_name("learning-v5-p51-course.csv") if args.course else args.csv
    if args.feedback:
        path = RESULTS.with_name("learning-v5-p51-feedback.csv")
    if args.diagnostics:
        path = RESULTS.with_name("learning-v5-p51-diagnostics.csv")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if not rows:
        raise ValueError("Empty comparison")
    feedback = "feedback_done" in rows[0]
    diagnostics = "unshifted_done" in rows[0]
    if args.control_dirs and not (diagnostics and args.archive_dir):
        parser.error("--control-dirs needs --diagnostics and --archive-dir")
    if diagnostics and args.archive_dir and not args.control_dirs:
        parser.error("Diagnostic archive checks also need --control-dirs")
    if args.check_actions:
        if not args.archive_dir or not feedback or diagnostics:
            parser.error("--check-actions needs feedback records and --archive-dir")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/sat_sim"))
    if args.replay_initial and (
        feedback or not any(r.get("initial_frames") for r in rows)
    ):
        parser.error(
            "Choose --course or supply a CSV containing the heavy-load ablation"
        )
    if args.archive_dir:
        if diagnostics:
            verify_diagnostics(args.archive_dir, args.control_dirs, rows)
        else:
            verify_archives(
                args.archive_dir, rows, args.replay_initial, args.check_actions
            )
        print(f"Verified {len(rows)} paired runs.")
    comparisons = (
        [("zero", "feedback"), ("unshifted", "feedback")]
        if diagnostics
        else [("v4", "feedback"), ("course", "feedback"), ("initial", "feedback")]
        if feedback
        else [("v4", "course"), ("ppo", "course")]
        if "course_done" in rows[0]
        else [("v4", "ppo")]
    )
    group_field = "batch" if diagnostics else "level"
    for level in dict.fromkeys(r[group_field] for r in rows):
        group = [r for r in rows if r[group_field] == level]
        extra = (
            [("initial", "course")]
            if not feedback and group[0].get("initial_done")
            else []
        )
        for pair in comparisons + extra:
            print(
                f"{level} ({len(group)} pairs)  {pair[0]} / {pair[1]} / difference / 95% lower / upper"
            )
            for name, values in paired_results(group, pair).items():
                print(f"{name:20s}", " ".join(f"{v:9.4f}" for v in values))


if __name__ == "__main__":
    main()
