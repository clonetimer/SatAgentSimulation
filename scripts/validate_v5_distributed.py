# 用途为核对分布式策略对共享接收资源的使用。
# 参数包括样本表及可选的归档与动作清单。
# 输出为配对统计和动作一致性结论。
"""Audit the P5.2 shared-receiver experiment.

A results CSV alone is sufficient to reproduce the paired statistics. Given
--archive-dir, rederive each score and every transfer from raw storage samples,
check identity, timing, messages, safety masks, contact forecasts and credit.
--actions also reconstructs the P4 features/probabilities and the frozen
central and local policies. Use the V5 BSK-RL interpreter for this option.

A new CSV can be written with --manifest FILE --archive-dir DIR --csv OUTPUT.
FILE is a JSON list or mapping of frozen V5 archive IDs, not trained weights.
"""

import argparse
import csv
import json
import math
import sys
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from statistics import mean
from struct import unpack

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src" / "sat_sim")]
from validate_v5_pressure import read, verify_actions, verify_feedback  # noqa: E402

RESULTS = ROOT / "docs/engineering/learning-v5-p52-evaluation.csv"
LEVELS = {
    "normal": (0, 1.0, None),
    "light": (4, 0.75, 240),
    "medium": (8, 0.5, 150),
    "heavy": (12, 0.25, 90),
}
BRANCHES = {"baseline": "central", "initial": "initial", "learned": "local"}


def close(a, b):
    assert math.isclose(a, b, rel_tol=1e-8, abs_tol=1e-8), (a, b)


def check_protocol(
    members, values, i, team, counters, *, delivery=False, deferrable=False
):
    """Decode the wire format independently, including the rotating radio grant."""
    if delivery:
        from validate_v5_service import (
            best_partition,
            check_deferred_choices,
            radio_order,
            status_bid,
        )
    decision = team["decision"]
    names = list(members)
    reports = {}
    t = members["A"]["frames"][i - 1]["seconds"]
    for name, m in members.items():
        before = m["frames"][i - 1]
        frame = m["frames"][i]
        trace = frame["decision"]
        assert ("delivery" in trace) == delivery
        bits = bytes.fromhex(trace["status_hex"])
        reported = unpack("!IIHBBHBB", bits)
        seen = sum(1 << (int(k[1:]) - 1) for k in before["captured"])
        data = before["buffers"]
        queue = sorted(
            (k for k in data if data[k] > 0), key=lambda k: (-values[k], data[k], k)
        )
        head = queue[0] if queue else None
        if delivery:
            head = best_partition(
                before, values, m["pass_budget"], trace["forecast"]["pass_s"]
            )
            assert head == decision["service"]["next_partition"][name]
        amount = data[head] if head else 0
        fc = trace["forecast"]
        assert fc["at_s"] == t
        flags = int(bool(head) and trace["valid"][1])
        flags += 2 * int(fc["reason"] == "last_pass")
        flags += 4 * int(bool(head) and fc["remaining_mbit"] >= amount)
        if delivery:
            flags += status_bid(m, i, trace) << 3
        possible = tracking = 0
        for op in before["opportunities"]:
            delay = 20 + (
                op["opens_in_s"]
                if op["opens_in_s"] > 0
                else math.degrees(op["angle_rad"])
            )
            ready = t + math.ceil(delay)
            capacity = (
                sum(max(0, b - max(a, ready)) for a, b in m["pass_budget"]["windows"])
                * 16
            )
            if delay <= op["closes_in_s"] and capacity >= 160:
                possible |= 1 << (int(op["id"][1:]) - 1)
            if op["id"] == before["target"] and op["id"] not in before["captured"]:
                tracking = int(op["id"][1:])
        assert reported == (
            seen,
            possible,
            before["storage_mbit"] / 4,
            int(head[1:]) if head else 0,
            amount / 4,
            fc["pass_s"],
            flags,
            tracking,
        )
        reports[name] = reported
    rotation = {n: (k - i + 1) % len(names) for k, n in enumerate(names)}
    requests = [n for n, r in reports.items() if r[6] & 1]

    def rank(n):
        _, _, _, key, size, left, flags, _ = reports[n]
        return (
            bool(flags & 4),
            values[f"T{key}"],
            4 * left >= size,
            -size,
            -left,
            -rotation[n],
        )

    assigned = max(requests, key=rank, default=None)
    if delivery:
        assigned = radio_order(requests, reports, values, members, t, rotation)
    assert assigned == decision["radio"]
    order = sorted(
        names,
        key=lambda n: (
            n != assigned,
            -(reports[n][6] >> 3) if delivery else 0,
            -values.get(f"T{reports[n][7]}", 0),
            rotation[n],
        ),
    )
    assert order == decision["order"]
    occupied = 0
    ready = 0
    for r in reports.values():
        occupied |= r[0]
        ready |= r[1]
    svc = decision["service"]
    demand = svc["queued_mbit"] + 160 * (ready & ~occupied).bit_count()
    assert svc["demand_mbit"] == demand
    urgent = (
        (delivery and not deferrable)
        or any(r[6] & 2 for r in reports.values())
        or demand > svc["after_pass_mbit"]
    )
    assert decision["protected_link"] == (assigned if urgent else None)
    claims = set()
    size = 16 * len(names)
    free = 0
    probability = 1
    for k, n in enumerate(order):
        f = members[n]["frames"][i]
        d = f["decision"]
        assert d["slot"] == k and d["index"] in d["options"]
        code, delay = unpack("!BH", bytes.fromhex(d["intent_hex"]))
        size += 3
        if f["action"] == 1:
            assert code == int(f["target"][1:]) and code not in claims
            assert not (occupied & (1 << (code - 1)))
            claims.add(code)
            (item,) = (
                c for c in d["forecast"]["candidates"] if c["index"] == d["index"]
            )
            assert delay == item["ready_s"] - t
        else:
            assert (code, delay) == (255 if f["action"] == 2 else 0, 0)
        if 1 in d["options"]:
            assert n == assigned
        if assigned == n and urgent:
            assert d["options"] == [1]
        elif assigned == n and deferrable:
            check_deferred_choices(members, reports, values, t, n, d)
        free += len(d["options"]) > 1
        probability *= d["probability"]
        counters["claimed"] += sum(x == "claimed" for x in d["excluded"].values())
    assert decision["free_agents"] == free and decision["payload_bytes"] == size
    close(probability, decision["probability"])
    counters["payload_bytes"] += size
    counters["free_agents"] += free
    counters["radio_conflicts"] += len(requests) > 1


def check_step(
    f, prev, values, targets, slots, origin, end, *, partitioned=True, preferred=None
):
    """Recover actual captures and 4-Mbit packet transfers in the native log."""
    d = f["decision"]
    ix = d["index"]
    assert d["valid"][ix] and f["action"] == (0 if ix == 0 else 2 if ix == 1 else 1)
    assert f["storage_start_s"] == origin + 1
    assert end - origin == len(f["storage_samples_mbit"]) == f["duration_s"]
    assert f["seconds"] == end
    close(f["soc"], f["observation"]["battery_charge_fraction"])
    close(f["storage_mbit"], f["observation"]["storage_level"] / 1e6)
    if prev["soc"] < 0.35:
        assert ix == 0
    if ix >= 2:
        key = prev["opportunities"][ix - 2]["id"]
        assert key == f["target"] and key not in prev["captured"]
        assert targets[key]["start_s"] <= origin < targets[key]["end_s"]
    if ix == 1:
        assert prev["visible"] and prev["storage_mbit"] > 0
        assert any(a <= origin < b for a, b in slots)
        if partitioned:
            start = prev["buffers"]
            key = preferred or min(
                (k for k in start if start[k] > 0),
                key=lambda k: (-values[k], start[k], k),
            )
            assert key == d["partition"]
        else:
            assert "partition" not in d
    captured = set(prev["captured"])
    buffers = prev["buffers"].copy()
    size = prev["storage_mbit"]
    sent = written = 0
    for t, level in enumerate(f["storage_samples_mbit"], origin):
        assert 0 <= level <= 2400
        delta = level - size
        if delta > 0:
            assert ix >= 2 and delta == 160 and key not in captured
            assert t + 1 == f["capture_s"] <= targets[key]["end_s"]
            captured.add(key)
            buffers[key] += delta
            written += delta
        if delta < 0:
            assert ix == 1 and -delta in (4, 8, 12, 16)
            assert any(a <= t < b for a, b in slots)
            if partitioned:
                buffers[key] += delta
                assert buffers[key] >= 0
            sent -= delta
        size = level
    if ix == 1 and not partitioned:
        # The historical dispatch policy leaves Basilisk's native transmitter
        # free to drain more than one partition within an event. Only total
        # storage is logged at 1 Hz. Check individual packet counts at the
        # event boundaries without inventing an intra-event read order.
        assert buffers.keys() == f["buffers"].keys()
        debits = {k: v - f["buffers"][k] for k, v in buffers.items()}
        assert all(0 <= v <= buffers[k] and v % 4 == 0 for k, v in debits.items())
        assert sum(debits.values()) == sent
        buffers = f["buffers"]
    assert buffers == f["buffers"] and captured == set(f["captured"])
    assert {k for k in captured if buffers[k] == 0} == set(f["completed"])
    assert size == sum(buffers.values()) == f["storage_mbit"]
    assert written == f["collected_mbit"] and sent == f["downlinked_mbit"]
    assert prev["total_downlinked_mbit"] + sent == f["total_downlinked_mbit"]
    penalties = dict(
        low_soc=-10 * max(0, 0.35 - f["soc"]),
        full=-0.1 * (size >= 2400),
        idle_transmission=-0.25 * (ix == 1 and sent == 0),
        failure=0,
    )
    assert f["reward_terms"] == penalties
    close(f["reward"], sum(penalties.values()))
    return penalties


def receiver_use(usage, duration, before, requested, actual_mbit):
    """Break down one booked interval using only information at its start.

    A new packet or a change in visibility inside an interval cannot change
    its assigned action. Report short reads separately from scheduling choices.
    """
    if requested:
        used = actual_mbit / 16
        assert 0 <= used <= duration
        usage["sent"] += used
        usage["short_read"] += duration - used
        return
    assert actual_mbit == 0
    queues = [f for f in before if f["storage_mbit"]]
    visible = [f for f in queues if f["visible"]]
    if not queues:
        reason = "empty"
    elif not visible:
        reason = "no_contact"
    elif all(f["soc"] < 0.35 for f in visible):
        reason = "low_soc"
    else:
        reason = "other_action"
    usage[reason] += duration


def audit_run(pair, branch, horizon):
    run = pair[branch]
    local_policy = branch in ("learned", "initial", "original")
    delivery = branch == "learned" and pair.get("delivery", {}).get("active", False)
    partitioned = branch != "traditional"
    case = pair["case"]
    members = run["members"]
    values = {job["id"]: job["value"] for job in case["targets"]}
    urgent = {k for k, v in values.items() if v == 6}
    jobs = {n: {job["id"]: job for job in m["targets"]} for n, m in members.items()}
    deadlines = {k: max(j[k]["end_s"] for j in jobs.values()) for k in values}
    assert run["deadlines"] == deadlines
    assert not run["terminated"] and run["truncated"]
    frames = run["frames"]
    assert frames[0]["seconds"] == 0 and frames[-1]["seconds"] == horizon
    slots = (case.get("pressure") or {}).get("slots_s", [[0, horizon]])
    counters = Counter()
    usage = dict.fromkeys(
        ("sent", "empty", "no_contact", "low_soc", "other_action", "short_read"), 0
    )
    row = dict(frames=len(frames), storage_samples=horizon * len(members))
    access = set()
    for n, m in members.items():
        h = m["frames"]
        assert len(h) == len(frames) and not h[0]["captured"]
        assert not any(h[0]["buffers"].values())
        p = m["pass_budget"]
        assert (
            p["battery_wh"],
            p["rate_mbit_s"],
            p["packet_mbit"],
            p["image_mbit"],
        ) == (80, 16, 4, 160)
        for a, b in p["windows"]:
            access.update(range(a, b))
        row[n + "_tx_mbit"] = h[-1]["total_downlinked_mbit"]
        row[n + "_min_soc_pct"] = 100 * min(f["soc"] for f in h)
        row[n + "_end_soc_pct"] = 100 * h[-1]["soc"]
        row[n + "_below35_frames"] = sum(f["soc"] < 0.35 for f in h)
    previous = 0
    delivered = set()
    score = 0
    peak = 0
    offered = declined = 0
    for i, team in enumerate(frames[1:], 1):
        now = int(team["seconds"])
        assert previous < now <= previous + 60 and now - previous == team["duration_s"]
        decision = team["decision"]
        service = decision.get("service")
        if partitioned:
            assert service["at_s"] == previous
            assert service["remaining_mbit"] == 16 * sum(s >= previous for s in access)
            assert service["queued_mbit"] == frames[i - 1]["storage_mbit"]
        else:
            assert service is None
        if local_policy:
            check_protocol(
                members,
                values,
                i,
                team,
                counters,
                delivery=delivery,
                deferrable=delivery
                and pair["delivery"].get("format") == "v5-delivery-2",
            )
        local = {n: m["frames"][i] for n, m in members.items()}
        assert decision["pair"] == [f["decision"]["index"] for f in local.values()]
        assert team["soc"] == min(f["soc"] for f in local.values())
        owners = {}
        current = set()
        terms = Counter()
        reservations = set()
        tx = []
        for n, f in local.items():
            prev = members[n]["frames"][i - 1]
            terms.update(
                check_step(
                    f,
                    prev,
                    values,
                    jobs[n],
                    slots,
                    previous,
                    now,
                    partitioned=partitioned,
                    preferred=service["next_partition"][n] if delivery else None,
                )
            )
            if f["action"] == 2:
                tx.append(n)
                if partitioned:
                    assert f["decision"]["partition"] == service["target"]
            if f["action"] == 1:
                assert f["target"] not in reservations
                reservations.add(f["target"])
            for key in f["captured"]:
                assert key not in owners
                owners[key] = n
                if f["buffers"][key] == 0:
                    current.add(key)
        assert len(tx) <= 1
        if partitioned:
            assert tx == ([service["sender"]] if "sender" in service else [])
        if any(f["decision"]["valid"][1] for f in local.values()):
            offered += 1
            declined += not tx
        assert not decision["protected_link"] or tx == [decision["protected_link"]]
        if local_policy and tx:
            assert tx == [decision["radio"]]
        assert team["owners"] == owners and not team["duplicates"]
        assert sorted(current) == team["completed"] and delivered <= current
        assert sorted(owners) == team["captured"]
        for key in (
            "downlinked_mbit",
            "total_downlinked_mbit",
            "collected_mbit",
            "storage_mbit",
            "slew_s",
            "slew_wh",
        ):
            close(team[key], sum(f.get(key, 0) for f in local.values()))
        assert team["total_downlinked_mbit"] + team["storage_mbit"] == len(owners) * 160
        # No booking boundary may be crossed without another policy decision.
        booked = any(a <= previous < b for a, b in slots)
        assert not any(previous < t < now for slot in slots for t in slot)
        before = [m["frames"][i - 1] for m in members.values()]
        for f, prev in zip(local.values(), before, strict=True):
            assert f["decision"]["valid"][1] == (
                booked
                and bool(prev["visible"])
                and prev["storage_mbit"] > 0
                and prev["soc"] >= 0.35
            )
        if booked:
            receiver_use(usage, now - previous, before, tx, team["downlinked_mbit"])
        peak = max(
            peak,
            max(
                map(
                    sum,
                    zip(
                        *(f["storage_samples_mbit"] for f in local.values()),
                        strict=True,
                    ),
                )
            ),
        )
        terms["delivery"] = sum(values[k] for k in current - delivered)
        terms["expired"] = -0.25 * sum(
            values[k]
            for k, t in deadlines.items()
            if k not in owners and previous < t <= now
        )
        terms["pending"] = (
            -0.1 * sum(values[k] for k in owners.keys() - current)
            if now == horizon
            else 0
        )
        assert set(terms) == set(team["reward_terms"])
        for k, v in terms.items():
            close(v, team["reward_terms"][k])
        close(team["reward"], sum(terms.values()))
        score += team["reward"]
        delivered = current
        previous = now
    assert (
        not run["duplicate_images"]
        and not run["duplicate_rate"]
        and run["images"] == len(owners)
    )
    close(len(delivered) / len(values), run["completion"])
    close(len(delivered & urgent) / len(urgent), run["high_completion"])
    close(score, run["score"])
    if local_policy or branch == "baseline":
        verify_feedback(pair, branch)
    if local_policy:
        assert dict(counters) == run["coordination"]
    close(sum(usage.values()), sum(b - a for a, b in slots))
    close(16 * usage["sent"], frames[-1]["total_downlinked_mbit"])
    row.update({f"rx_{k}_s": v for k, v in usage.items()})
    row.update(
        done=len(delivered),
        high=len(delivered & urgent),
        high_missed=len(urgent - owners.keys()),
        high_pending=len((urgent & owners.keys()) - delivered),
        tx_ready_steps=offered,
        tx_unused_steps=declined,
        images=len(owners),
        duplicate_images=run["duplicate_images"],
        downlinked_mbit=frames[-1]["total_downlinked_mbit"],
        peak_mbit=peak,
        pending_mbit=frames[-1]["storage_mbit"],
        reward=round(score, 10),
        slew_s=sum(f["slew_s"] for f in frames),
        **counters,
    )
    return row


@lru_cache(maxsize=2)
def prior(steps, identifier, weights):
    from learning_opportunities import OpportunityEnv
    from learning_ppo import PPOController

    env = OpportunityEnv(steps)
    head = PPOController(env, 0, json.loads(weights)).model.policy
    head.set_training_mode(False)
    return head


def local_input(frame, m, case, steps):
    """Obtain the actor input without observing another vehicle's state."""
    from learning_mission import MissionEnv
    from types import SimpleNamespace

    state = {k: np.asarray(v) for k, v in frame["observation"].items()}
    view = SimpleNamespace(
        run=SimpleNamespace(frames=[frame], observation={"state": state}),
        capacity=2400,
        steps=steps,
        stations=case["stations"],
    )
    vec = MissionEnv.common_features(view)
    if case.get("pressure"):
        now = frame["seconds"]
        upcoming = [
            (max(now, a), min(b, now + 1200))
            for a, b in m["pass_budget"]["windows"]
            if b > now and a < now + 1200
        ]
        opened = any(a <= now < b for a, b in case["pressure"]["slots_s"])
        assert opened == frame["receiver_open"]
        if not opened:
            vec[5:8] = [0, 0, 0]
        vec[3] = (upcoming[0][0] - now) / 1200 if upcoming else 1
        vec[4] = sum(b - a for a, b in upcoming) / 1200
    ok = frame["soc"] >= 0.35
    mask = [
        True,
        ok
        and bool(frame["visible"])
        and frame["storage_mbit"] > 0
        and frame.get("receiver_open", True),
    ]
    jobs = {t["id"]: t for t in m["targets"]}
    for op in frame["opportunities"]:
        key = op["id"]
        vec.extend(
            [
                op["value"] / 6,
                op["opens_in_s"] / 300,
                op["closes_in_s"] / 300,
                np.cos(op["angle_rad"]),
                key == frame["target"],
                op["opens_in_s"] <= 0,
                1,
            ]
        )
        mask.append(
            ok
            and frame["storage_mbit"] <= 2240
            and key not in frame["captured"]
            and jobs[key]["start_s"] <= frame["seconds"] < jobs[key]["end_s"]
        )
    padding = len(jobs) - len(frame["opportunities"])
    vec.extend([0.0] * (7 * padding))
    mask.extend([False] * padding)
    return np.clip(np.asarray(vec, dtype=np.float32), -1, 1), np.array(mask)


def verify_heads(pair, branch, policy, steps, *, intent_guard=None):
    """Replay every decision, using pre-action data exclusively."""
    import torch
    from learning_distributed import local_matrix
    from learning_feedback import ServiceTracker
    from learning_joint_policy import (
        PRIOR,
        SERVICE_PRIOR,
        FEEDBACK_PRIOR,
        local_proposals,
    )
    from learning_protocol import Round, Schedule
    from learning_priority import PriorityRound, priority_scores, tracked
    from learning_reserve import PassBudget

    run = pair[branch]
    p4 = policy["p4"]
    delivery = branch == "learned" and pair.get("delivery", {}).get("active", False)
    dispatch = PriorityRound if delivery else Round
    if delivery and pair["delivery"]["format"] == "v5-delivery-1":
        # The first frozen evaluation always sent data when granted the radio.
        class ImmediateRound(PriorityRound):
            def __init__(self, *args):
                super().__init__(*args)
                self.must = self.radio

        dispatch = ImmediateRound
    head = prior(steps, p4["id"], json.dumps(p4["ppo"], sort_keys=True))
    members = run["members"]
    budgets = {n: PassBudget(**m["pass_budget"]) for n, m in members.items()}
    plans = {n: Schedule.upload(b) for n, b in budgets.items()}
    values = {job["id"]: job["value"] for job in pair["case"]["targets"]}
    trackers = {n: ServiceTracker({n: b}) for n, b in budgets.items()}
    weights = policy["initial_weights" if branch == "initial" else "weights"]
    coefficients = torch.tensor(
        [weights[k] for k in PRIOR | SERVICE_PRIOR | FEEDBACK_PRIOR],
        dtype=torch.float32,
    )
    batch = [
        local_input(f, m, pair["case"], steps)
        for m in members.values()
        for f in m["frames"][:-1]
    ]
    states, masks = map(np.stack, zip(*batch, strict=True))
    with torch.no_grad():
        probs = local_proposals(head, states, masks)
    for idx, m in enumerate(members.values()):
        for tick, f in enumerate(m["frames"][1:]):
            j = idx * (len(m["frames"]) - 1) + tick
            d = f["decision"]
            assert d["valid"] == masks[j].tolist()
            # Batched matrix products and per-agent GEMV round slightly differently.
            np.testing.assert_allclose(
                probs[j], d["probabilities"], atol=2e-6, rtol=1e-5
            )
    if branch == "baseline":
        verify_actions(
            pair,
            dict(
                weights=policy["central"]["weights"],
                initial_weights=policy["initial_weights"],
            ),
            branch,
        )
        return
    for tick, team in enumerate(run["frames"][1:]):
        before = {n: m["frames"][tick] for n, m in members.items()}
        local = {n: m["frames"][tick + 1] for n, m in members.items()}
        packets = {
            n: bytes.fromhex(f["decision"]["status_hex"]) for n, f in local.items()
        }
        earlier = {}
        for n in team["decision"]["order"]:
            d = local[n]["decision"]
            m = members[n]
            assert d["proposal"] == int(np.argmax(d["probabilities"]))
            advice, forecast = budgets[n].decide(
                m["frames"][: tick + 1], m["targets"], d["valid"], d["proposal"]
            )
            assert advice == d["advice"] and forecast == d["forecast"]
            outlook = trackers[n].before({n: before[n]})
            assert d["local_outlook"] == outlook
            # Reconstruct from the local state and the proposals checked above.
            # Do not hand the action function the recorded choice, its score,
            # the other agents' observations or later intent packets.
            origin = {
                k: before[n][k]
                for k in (
                    "seconds",
                    "soc",
                    "target",
                    "captured",
                    "opportunities",
                    "storage_mbit",
                )
            }
            inputs = dict(
                forecast=forecast,
                advice=advice,
                local_outlook=outlook,
                probabilities=d["probabilities"],
                valid=d["valid"],
            )
            indices, features, excluded = local_matrix(
                n,
                origin,
                inputs,
                plans,
                values,
                tick,
                packets,
                earlier.copy(),
                round_type=dispatch,
            )
            logits = torch.from_numpy(features) @ coefficients
            if delivery:
                inputs["tracked_s"] = tracked(m["frames"][: tick + 1])
                exchange = dispatch(origin["seconds"], tick, plans, values, packets)
                ranked = priority_scores(
                    n, origin, inputs, exchange, earlier, indices, logits.tolist()
                )
                assert inputs["delivery"] == d["delivery"]
                logits = logits.new_tensor(ranked)
            if intent_guard is not None:
                # Score the *unrestricted* frozen policy first. A guarded
                # choice may only delete competitors, never alter its logits.
                exchange = Round(origin["seconds"], tick, plans, values, packets)
                blocked = intent_guard(
                    origin,
                    inputs,
                    exchange.reports,
                    exchange.order[len(earlier) + 1 :],
                    exchange.must,
                )
                veto = blocked.get(indices[int(logits.argmax())])
                assert veto == d.get("yielded_to")
                if veto:
                    keep = [
                        j for j, index in enumerate(indices) if index not in blocked
                    ]
                    excluded.update(
                        {str(i): "retained" for i in indices if i in blocked}
                    )
                    indices = [indices[j] for j in keep]
                    logits = torch.from_numpy(features[keep]) @ coefficients
            assert indices == d["options"] and excluded == d["excluded"]
            k = int(logits.argmax())
            assert indices[k] == d["index"]
            close(float(logits.log_softmax(0)[k].exp()), d["probability"])
            earlier[n] = bytes.fromhex(d["intent_hex"])
            trackers[n].after(before[n]["seconds"], {n: local[n]})


def first_action_change(pair):
    """Isolate a learned decision before any action has changed the physical state."""
    a, b = pair["initial"], pair["learned"]
    for i, (left, right) in enumerate(zip(a["frames"], b["frames"], strict=True)):
        if not i:
            continue
        for n in a["members"]:
            old = a["members"][n]["frames"][i]
            new = b["members"][n]["frames"][i]
            if any(old[k] != new[k] for k in ("target", "action")) or (
                old["decision"].get("partition") != new["decision"].get("partition")
            ):
                return int(a["frames"][i - 1]["seconds"])
        assert left["seconds"] == right["seconds"]
        for n in a["members"]:
            old = a["members"][n]["frames"][i]
            new = b["members"][n]["frames"][i]
            assert old["observation"] == new["observation"]
            assert old["buffers"] == new["buffers"]
    return ""


def archive_rows(root, ident, actions, starts):
    frozen = read(root, ident)
    assert frozen["id"] == ident and frozen["task"] == "distributed"
    assert frozen["comparison"] == "centralized"
    trained = read(root, frozen["policy_source"])
    policy = frozen["policy"]
    assert trained["id"] == frozen["policy_source"] and not trained.get("policy_source")
    assert policy == trained["policy"] and trained["training"] == frozen["training"]
    assert (
        policy["format"] == "v5-distributed-1"
        and policy["weights"] != policy["initial_weights"]
    )
    count = frozen["fleet_size"]
    assert count == trained["fleet_size"] and 2 <= count <= 4
    names = list("ABCD"[:count])
    mission = frozen["mission"]
    assert mission["framework"]["environment"] == "ConstellationTasking"
    assert mission["framework"]["communication"] == "NoCommunication"
    assert mission["framework"]["baseline_communication"] == "FreeCommunication"
    assert mission["framework"]["image_reward"] == "UniqueImageReward"
    assert mission["framework"]["agents"] == names
    assert mission["receivers"] == 1 and mission["phase_deg"] == policy["phase_deg"]
    assert (
        mission["messages"]["status_bytes"] == 16
        and mission["messages"]["intent_bytes"] == 3
    )
    episodes = len(frozen["training"])
    origin = trained["training_seed"]
    assert frozen["training_seed"] == origin == trained["seed"] == policy["p4"]["seed"]
    assert [r["seed"] for r in policy["curriculum"]] == list(
        range(origin + 1, origin + 1 + episodes)
    )
    assert [r["score"] for r in policy["curriculum"]] == frozen["training"]
    assert len(policy["central"]["scores"]) == episodes
    for i, row in enumerate(policy["curriculum"]):
        assert (
            row["profile"]
            == list(LEVELS)[sum(i * 10 >= episodes * k for k in [1, 3, 6])]
        )
        assert row["payload_bytes"] == count * 19 * row["decisions"]
        close(row["credit"]["total"], row["score"])
    if ref := policy["p4"]["id"]:
        assert read(root, ref)["policy"]["ppo"] == policy["p4"]["ppo"]
    if central := policy["central"]["source"]:
        old = read(root, central)
        assert count == 2 and old["policy"]["p4"] == policy["p4"]
        assert old["policy"]["weights"] == policy["central"]["weights"]
        assert old["training"] == policy["central"]["scores"]
        for p, q in zip(
            [trained, *trained["holdouts"]], [old, *old["holdouts"]], strict=True
        ):
            assert p["case"] == q["case"] and p["baseline"] == q["learned"]
    level = frozen["pressure"]
    extra, fraction, booked = LEVELS[level]
    horizon = frozen["steps"] * 60
    assert frozen["steps"] == trained["steps"]
    pairs = [frozen, *frozen["holdouts"]]
    assert (
        len(pairs)
        == len(set(p["seed"] for p in pairs))
        == frozen["evaluation"]["count"]
    )
    rejected = {
        origin,
        *range(origin + 1, origin + max(episodes, policy["p4"]["episodes"]) + 1),
        *range(origin + 1001, origin + 1010),
    }
    for pair in pairs:
        seed = pair["seed"]
        assert seed not in rejected
        case = pair["case"]
        jobs = case["targets"]
        assert len(jobs) == {10: 4, 30: 8, 60: 12}[frozen["steps"]] + extra
        assert all(j["value"] == (1, 3, 6)[j["priority"] - 1] for j in jobs)
        pressure = case.get("pressure") or {}
        assert (
            pressure.get("window_fraction", 1) == fraction
            and pressure.get("receiver_s") == booked
        )
        row = dict(
            fleet=count,
            pressure=level,
            training_seed=origin,
            case_seed=seed,
            episodes=episodes,
            seconds=horizon,
            targets=len(jobs),
            urgent=sum(j["value"] == 6 for j in jobs),
            receiver_s=booked or horizon,
            archive=ident,
            model=trained["id"],
        )
        reference = pair["baseline"]["members"]
        # Same scenario across training seeds and fleet sizes. Only additional
        # agents may differ. Keep the original records, never a derived score.
        for name, member in reference.items():
            key = level, horizon, seed, name
            initial = (
                case,
                member["frames"][0],
                member["orbit"],
                member["targets"],
                member["pass_budget"],
            )
            assert starts.setdefault(key, initial) == initial, (key, ident)
        row["first_learned_change_s"] = first_action_change(pair)
        for branch, tag in BRANCHES.items():
            current = pair[branch]["members"]
            assert list(current) == names
            for idx, n in enumerate(names):
                m = current[n]
                assert m["frames"][0] == reference[n]["frames"][0]
                assert all(
                    m[k] == reference[n][k] for k in ("orbit", "targets", "pass_budget")
                )
                assert m["orbit"] == dict(
                    case["orbit"], phase_deg=case["orbit"]["phase_deg"] - 4 * idx
                )
            try:
                metrics = audit_run(pair, branch, horizon)
                if actions:
                    verify_heads(pair, branch, policy, frozen["steps"])
            except Exception as exc:
                exc.add_note(f"archive {ident}, case {seed}, branch {branch}")
                raise
            row.update({tag + "_" + k: v for k, v in metrics.items()})
        yield row
    for branch in BRANCHES:
        ev = frozen["evaluation"][branch]
        histories = [p[branch]["frames"] for p in pairs]
        for field in ("score", "completion", "high_completion"):
            close(ev[field], mean(p[branch][field] for p in pairs))
        close(
            ev["mean_downlinked_mbit"],
            mean(f[-1]["total_downlinked_mbit"] for f in histories),
        )
        close(ev["mean_pending_mbit"], mean(f[-1]["storage_mbit"] for f in histories))
        assert ev["duplicate_images"] == ev["failures"] == 0
        for n in names:
            sat = ev["satellites"][n]
            members = [p[branch]["members"][n]["frames"] for p in pairs]
            close(sat["minimum_soc"], min(f["soc"] for h in members for f in h))
            close(sat["end_soc"], mean(h[-1]["soc"] for h in members))
            close(
                sat["mean_downlinked_mbit"],
                mean(h[-1]["total_downlinked_mbit"] for h in members),
            )


def compare(rows):
    """Average over model seeds first, then bootstrap whole paired cases."""
    group = defaultdict(dict)
    for r in rows:
        level = (int(r["fleet"]), r["pressure"], int(r["episodes"]), int(r["seconds"]))
        key = int(r["training_seed"]), int(r["case_seed"])
        if key in group[level]:
            raise ValueError(f"Repeated model and case {level} {key}")
        group[level][key] = r

    def measures(row, tag):
        return [
            100 * int(row[tag + "_done"]) / int(row["targets"]),
            100 * int(row[tag + "_high"]) / int(row["urgent"]),
            *[
                float(row[tag + "_" + m])
                for m in ("downlinked_mbit", "pending_mbit", "reward")
            ],
        ]

    for (count, profile, episodes, seconds), block in sorted(
        group.items(), key=lambda i: (i[0][0], list(LEVELS).index(i[0][1]))
    ):
        train = sorted({k[0] for k in block})
        cases = sorted({k[1] for k in block})
        if len(block) != len(train) * len(cases):
            raise ValueError(f"Incomplete paired design for {count} {profile}")
        per_case = np.array(
            [
                [
                    [measures(block[t, s], tag) for tag in BRANCHES.values()]
                    for t in train
                ]
                for s in cases
            ]
        ).mean(axis=1)
        if not np.isfinite(per_case).all():
            raise ValueError("Non-finite observation")
        print(
            f"{count} agents {profile} / {len(cases)} cases x {len(train)} weights, {episodes} episodes {seconds}s"
        )
        print("  policy    all %   high %  sent Mb  left Mb   reward")
        for tag, values in zip(BRANCHES.values(), per_case.mean(axis=0), strict=True):
            print(f"  {tag:8}", *(f"{v:8.3f}" for v in values))
        if profile != "normal":
            print(
                "  policy  urgent missed / queued   RX seconds sent / empty / no contact / low SOC / other action / short read"
            )
            for tag in BRANCHES.values():
                fields = [
                    "high_missed",
                    "high_pending",
                    "rx_sent_s",
                    "rx_empty_s",
                    "rx_no_contact_s",
                    "rx_low_soc_s",
                    "rx_other_action_s",
                    "rx_short_read_s",
                ]
                means = [
                    mean(float(r[tag + "_" + key]) for r in block.values())
                    for key in fields
                ]
                print(f"  {tag:8}", *(f"{v:8.3f}" for v in means))
        samples = np.random.default_rng(5200).integers(
            0, len(cases), size=(10000, len(cases))
        )
        for k, tag in enumerate(("central", "initial")):
            diff = per_case[:, 2] - per_case[:, k]
            ci = np.quantile(diff[samples].mean(axis=1), [0.025, 0.975], axis=0)
            print(
                "  local - " + tag + " / paired 95% CI",
                *(f"[{a:.3f},{b:.3f}]" for a, b in ci.T),
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=RESULTS)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--archive-dir", type=Path)
    parser.add_argument("--actions", action="store_true")
    args = parser.parse_args()
    if (args.manifest or args.actions) and not args.archive_dir:
        parser.error("--manifest and --actions require --archive-dir")
    if not __debug__:
        parser.error("Verification requires Python assertions")
    if args.manifest:
        if args.csv.exists():
            parser.error("Use --csv to choose a new output file")
        ids = json.loads(args.manifest.read_text(encoding="utf8"))
        ids = sorted(ids.values() if isinstance(ids, dict) else ids)
        if not ids or len(ids) != len(set(ids)):
            parser.error("Invalid or duplicate archive IDs")
    else:
        with args.csv.open(encoding="utf8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if not rows:
            parser.error("No assessment rows")
        ids = sorted({r["archive"] for r in rows})
    if args.archive_dir:
        verified = []
        starts = {}
        for k, ident in enumerate(ids, 1):
            verified.extend(archive_rows(args.archive_dir, ident, args.actions, starts))
            print(f"Verified {k}/{len(ids)} {ident}", flush=True)
        verified.sort(
            key=lambda r: (
                r["fleet"],
                list(LEVELS).index(r["pressure"]),
                r["training_seed"],
                r["case_seed"],
            )
        )
        if not args.manifest:
            assert set(rows[0]) == {k for r in verified for k in r}
            assert rows == [{k: str(r.get(k, "")) for k in rows[0]} for r in verified]
        rows = verified
    compare(rows)
    if args.manifest:
        columns = list(dict.fromkeys(k for r in rows for k in r))
        with args.csv.open("x", newline="", encoding="utf8") as out:
            writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    for tag in BRANCHES.values():
        print(
            tag,
            "frames",
            sum(int(r[tag + "_frames"]) for r in rows),
            "native samples",
            sum(int(r[tag + "_storage_samples"]) for r in rows),
        )


if __name__ == "__main__":
    main()
