"""Frozen V5 delivery comparison. No test in this module trains a policy."""

import json
import os
import subprocess
import sys
from itertools import product
from math import radians
from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sat_sim.learning_api import learning_router
from sat_sim.learning_priority import (
    PriorityRound,
    acquisition,
    announce,
    booking,
    constrained,
    fits,
    grant,
    partition,
    priority_scores,
    supply,
    tally,
    tracked,
)
from sat_sim.learning_protocol import (
    AVAILABLE,
    LAST,
    Intent,
    Report,
    Schedule,
    bit,
    report,
)
from sat_sim.learning_reserve import PassBudget
from scripts.validate_v5_service import (
    best_partition,
    check_deferred_choices,
    status_bid,
)


def budget(*spans):
    return PassBudget(list(spans), 80, 16, 4, 160, 38.2, 68.2, 39.4, (900, 2000))


def state(*opps, target=None, buffers=None):
    buffers = buffers or {}
    return dict(
        seconds=0,
        storage_mbit=sum(buffers.values()),
        buffers=buffers,
        opportunities=opps,
        target=target,
        captured=list(buffers),
        duration_s=0,
    )


def job(i, value, angle=10, closes=90, opens=0):
    return dict(
        id=f"T{i}",
        angle_rad=radians(angle),
        opens_in_s=opens,
        closes_in_s=closes,
        value=value,
    )


def msg(key=0, packets=0, left=0, tracking=0, flags=0, possible=0):
    return Report(
        bit(f"T{key}") if key else 0,
        possible,
        packets,
        key,
        packets,
        left,
        flags,
        tracking,
    )


def test_partition_resumes_completable_subset_including_partial_images():
    values = {"T1": 6, "T2": 3, "T3": 3, "T4": 1}
    f = state(buffers=dict(T1=160, T2=64, T3=64, T4=16))
    # A 6-point target needs ten seconds. With nine left the 3+3+1 bundle wins.
    assert partition(f, budget((0, 9)), values, 9) == "T2"
    # All four fit across two contacts. Finish an available short partition first.
    assert partition(f, budget((0, 4), (10, 30)), values, 4) == "T2"
    tied = state(buffers=dict(T1=160, T2=64, T3=64))
    assert partition(tied, budget((0, 10)), values, 10) == "T1"
    assert partition(state(), budget((0, 10)), values, 10) is None
    with pytest.raises(ValueError):
        report(f, {}, budget((0, 10)), True, values, head="T5")


def test_lease_maximizes_completed_value_before_greedy_priority():
    plans = {k: Schedule.upload(budget((0, 10))) for k in "ABCD"}
    reports = {
        k: msg(i, p, 10, flags=AVAILABLE)
        for i, (k, p) in enumerate(zip(plans, [40, 16, 16, 8], strict=True), 1)
    }
    values = dict(T1=6, T2=3, T3=3, T4=1)
    rotation = {k: i for i, k in enumerate(plans)}
    assert grant(list(reports), reports, plans, values, 0, rotation) == "B"
    # A can wait for its next pass, B cannot.
    plans["A"] = Schedule.upload(budget((0, 10), (30, 40)))
    assert grant(["A", "B"], reports, plans, values, 0, rotation) == "A"
    assert grant(["A", "B"], reports, plans, {**values, "T2": 6}, 0, rotation) == "B"
    assert grant([], reports, plans, values, 0, rotation) is None


def test_only_postpone_for_a_viable_high_value_capture_with_later_service():
    # Both spacecraft have a full picture. A gets the present pass but can
    # take T3 first if both old images plus T3 still have service afterwards.
    values = dict(T1=6, T2=3, T3=6, T4=1)
    messages = {
        "A": msg(1, 40, 10, flags=AVAILABLE, possible=bit("T3")).encode(),
        "B": msg(2, 40).encode(),
    }

    def allowed(a, b, *, key="T3", ready=30, status=messages):
        plans = {
            "A": Schedule.upload(budget((0, 10), a)),
            "B": Schedule.upload(budget(b)),
        }
        exchange = PriorityRound(0, 0, plans, values, status)
        assert exchange.radio == "A"
        forecast = dict(
            queued_mbit=160,
            candidates=[dict(index=2, target=key, ready_s=ready, capacity_mbit=640)],
        )
        return exchange.allowed("A", {}, forecast, True)[0]

    assert allowed((30, 50), (50, 60)) == [1, 2]
    # Spare time on B cannot carry data owned by A.
    assert allowed((30, 49), (49, 60)) == [1]
    # Do not double count a shared second.
    assert allowed((30, 50), (49, 59)) == [1]
    # Future capacity is real only after this image can be ready.
    assert allowed((30, 50), (50, 60), ready=31) == [1]
    assert allowed((30, 50), (50, 60), key="T4") == [1]
    no_access = {**messages, "A": msg(1, 40, 10, flags=AVAILABLE).encode()}
    assert allowed((30, 50), (50, 60), status=no_access) == [1]
    last_pass = {
        **messages,
        "A": msg(1, 40, 10, flags=AVAILABLE | LAST, possible=bit("T3")).encode(),
    }
    assert allowed((30, 50), (50, 60), status=last_pass) == [1]


def test_deferred_image_preserves_other_owners_future_bandwidth():
    # A and B together need 30 distinct seconds later. C's 20 seconds
    # cannot make up for an overlap borne by A and B only.
    values = dict(T1=6, T2=3, T3=1, T4=6)
    messages = {
        "A": msg(1, 40, 10, flags=AVAILABLE, possible=bit("T4")).encode(),
        "B": msg(2, 40).encode(),
        "C": msg(3, 40).encode(),
    }
    plans = {
        "A": Schedule.upload(budget((0, 10), (30, 50))),
        "B": Schedule.upload(budget((30, 40))),
        "C": Schedule.upload(budget((50, 70))),
    }
    exchange = PriorityRound(0, 0, plans, values, messages)
    assert exchange.demand == exchange.future == 640
    job = dict(index=2, target="T4", ready_s=30, capacity_mbit=320)
    forecast = dict(queued_mbit=160, candidates=[job])
    choices, excluded, _ = exchange.allowed("A", {}, forecast, True)
    assert choices == [1] and excluded["2"] == "reserve_delivery"
    members = {n: {"pass_budget": {"windows": p.windows}} for n, p in plans.items()}
    trace = dict(options=choices, forecast=forecast)
    check_deferred_choices(members, exchange.reports, values, 0, "A", trace)
    with pytest.raises(AssertionError):
        check_deferred_choices(
            members, exchange.reports, values, 0, "A", dict(trace, options=[1, 2])
        )


def test_shared_pass_union_does_not_double_count_capacity_or_late_releases():
    plans = {k: Schedule.upload(budget((0, 10))) for k in "AB"}
    plans["C"] = Schedule.upload(budget((5, 20)))
    assert not constrained(plans, {"T1": 6, "T2": 1})
    assert constrained(plans, {"T1": 6, "T2": 1, "T3": 3})
    assert supply(plans, dict.fromkeys(plans, 0), dict(A=160, B=160, C=0), 0, 20) == 160
    exchange = PriorityRound(
        0, 0, plans, {"T1": 6, "T2": 3, "T3": 1}, {n: msg().encode() for n in plans}
    )
    info = booking(exchange, {"A": Intent(1, 0).encode()})
    assert info["unfilled_mbit"] == 160
    assert not fits(info, plans, "B", 0)
    assert fits(info, plans, "C", 10)
    assert not fits(info, plans, "C", 11)
    assert (
        booking(PriorityRound(20, 0, plans, {}, {n: msg().encode() for n in plans}), {})
        is None
    )


def test_small_shared_calendar_matches_explicit_per_second_sender_choices():
    rng = Random(8205)
    for _ in range(150):
        end = rng.randrange(1, 7)
        names = "ABCD"[: rng.randrange(2, 5)]
        released = {k: rng.randrange(end + 1) for k in names}
        # Whole seconds of data keep the enumerated slots comparable to
        # the divisible capacity bound on these small calendars.
        stock = {k: 16 * rng.randrange(4) for k in names}
        plans = {
            k: Schedule.upload(
                budget(*((t, t + 1) for t in range(end) if rng.randrange(2)))
            )
            for k in names
        }
        choices = [
            [k for k in names if released[k] <= t and (t, t + 1) in plans[k].windows]
            or [None]
            for t in range(end)
        ]
        expected = max(
            sum(min(slots.count(k) * 16, stock[k]) for k in names)
            for slots in product(*choices)
        )
        assert supply(plans, released, stock, 0, end) == expected


def test_partial_partition_selection_matches_all_complete_subsets():
    rng = Random(578)
    for _ in range(200):
        values = {
            "T" + str(i): rng.choice([1, 3, 6]) for i in range(1, rng.randrange(3, 9))
        }
        f = state(buffers={k: rng.randrange(41) * 4 for k in values})
        end = rng.randrange(1, 21)
        p = budget((0, end), (30, 30 + rng.randrange(1, 16)))
        assert partition(f, p, values, end) == best_partition(
            f, values, {"windows": p.windows, "rate_mbit_s": 16}, end
        )


def test_bid_half_bin_uses_the_actual_packet_rounding():
    p = budget((0, 160))
    f = state(job(1, 3, angle=20, closes=60))
    forecast = dict(
        reason="policy",
        pass_s=160,
        remaining_mbit=2560,
        queued_mbit=0,
        candidates=[dict(index=2, capacity_mbit=2560)],
    )
    trace = dict(forecast=forecast, tracked_s=0)
    raw = report(f, forecast, p, False, dict(T1=3))
    packet = announce(raw, f, trace, Schedule.upload(p))
    assert Report.decode(packet).flags >> 3 == status_bid({"frames": [f]}, 1, trace)


def test_status_stays_sixteen_bytes_and_low_power_cannot_bid_for_radio():
    p = budget((0, 30))
    f = state(job(2, 6), buffers={"T1": 160})
    forecast = dict(reason="low_soc", remaining_mbit=480, pass_s=30, candidates=[])
    packet = report(f, forecast, p, False, dict(T1=3, T2=6))
    assert len(packet) == 16
    assert (
        announce(packet, f, {"forecast": forecast, "tracked_s": 0}, Schedule.upload(p))
        == packet
    )
    assert not Report.decode(packet).flags & AVAILABLE
    forecast.update(
        reason="policy", queued_mbit=160, candidates=[dict(index=2, capacity_mbit=480)]
    )
    bid = announce(packet, f, dict(forecast=forecast, tracked_s=0), Schedule.upload(p))
    r = Report.decode(bid)
    assert r.flags >> 3
    assert r._replace(flags=r.flags & 7).encode() == packet
    assert len(bid) + len(Intent(2, 40).encode()) == 19


def test_interrupted_slew_credits_only_consecutive_progress():
    f = state(job(1, 6, angle=2), target="T1")
    past = [
        dict(f, duration_s=10),
        dict(f, target=None, duration_s=3),
        dict(f, duration_s=25),
        dict(f, duration_s=5),
    ]
    assert tracked(past) == 30 and tracked(past[:-2]) == 0
    assert (
        0
        < acquisition(f["opportunities"][0], f, 30)
        < acquisition(f["opportunities"][0], f, 0)
    )
    assert acquisition(job(2, 6, angle=2), f, 30) == 22


def test_handoff_requires_clear_bid_advantage_and_a_nonnegative_margin():
    plans = {name: Schedule.upload(budget((60, 150))) for name in "AB"}
    owner = msg(tracking=1, flags=13 << 3, possible=bit("T1"))

    def offer(quote, closes=90):
        newcomer = msg(flags=quote << 3, possible=bit("T1"))
        exchange = PriorityRound(
            0, 0, plans, {"T1": 6}, {"A": newcomer.encode(), "B": owner.encode()}
        )
        if exchange.order[0] != "A":
            return None
        f = state(job(1, 6, closes=closes))
        trace = dict(
            forecast=dict(candidates=[dict(index=2, ready_s=30, duration_s=30)]),
            tracked_s=0,
        )
        scores = priority_scores("A", f, trace, exchange, {}, [0, 2], [0, 0])
        assert trace["delivery"]["bids"][0]["protected"]
        return scores[1] > scores[0]

    assert offer(13) is None
    assert not offer(14)
    assert offer(15)
    assert not offer(31, closes=29)


def test_ready_high_value_observation_outranks_a_tempting_routine_target():
    plans = {"A": Schedule.upload(budget((30, 50)))}
    exchange = PriorityRound(
        0, 0, plans, dict(T1=1, T2=6), {"A": msg(possible=3).encode()}
    )
    frame = state(job(1, 1), job(2, 6))
    trace = dict(
        forecast=dict(
            candidates=[dict(index=i, ready_s=30, duration_s=30) for i in (2, 3)]
        ),
        tracked_s=0,
    )
    scores = priority_scores("A", frame, trace, exchange, {}, [0, 2, 3], [0, 4, -1])
    assert trace["delivery"]["actor_index"] == 2
    assert all(b["fits_next"] for b in trace["delivery"]["bids"])
    assert scores[2] > scores[1] > scores[0]


def test_do_not_keep_a_dying_pass_empty_for_a_late_high_priority_target():
    p = Schedule.upload(budget((30, 40), (100, 110)))
    values = {"T1": 3, "T2": 6, "T3": 6}

    def offer(opens):
        exchange = PriorityRound(
            0, 0, {"A": p}, values, {"A": msg(possible=7).encode()}
        )
        f = state(job(1, 3), job(2, 6, opens=opens), job(3, 6, opens=opens))
        trace = dict(
            forecast=dict(candidates=[dict(index=2, ready_s=30, duration_s=30)]),
            tracked_s=0,
        )
        priority_scores("A", f, trace, exchange, {}, [0, 2], [0, 0])
        return trace["delivery"]["bids"][0]

    assert offer(60)["fits_next"]
    assert not offer(60)["displaced"]
    assert offer(0)["displaced"] == 6


def test_first_window_tally_includes_in_pass_capture_and_excludes_fragments():
    f0 = state()

    def event(seconds, key, samples, start, buffers):
        return dict(
            seconds=seconds,
            target=key,
            storage_samples_mbit=samples,
            storage_mbit=samples[-1],
            buffers=buffers,
            decision={"partition": start},
        )

    series = [
        f0,
        event(1, "T1", [160], None, {"T1": 160}),
        event(2, "T2", [320], None, {"T1": 160, "T2": 160}),
        event(12, None, list(range(304, 159, -16)), "T2", {"T1": 160, "T2": 0}),
        event(15, None, [144, 128, 112], "T1", {"T1": 112, "T2": 0}),
    ]
    r = dict(
        members={"A": {"frames": series}},
        frames=[dict(storage_mbit=112, completed=["T2"])],
    )
    info = tally(r, (1, 15), {"A": [[1, 15]]}, {"T1": 1, "T2": 6})
    assert info["ready"] == ["T1"] and info["sent"] == ["T2"]
    assert (
        info["sent_mbit"] == 208 and info["high_count"] == 1 and info["sent_value"] == 6
    )
    assert not tally(r, None, {"A": []}, {"T1": 1, "T2": 6})["sent"]


def test_delivery_is_frozen_only_and_missing_comparator_is_not_saved(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SAT_SIM_RL_PYTHON", sys.executable)
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    c = TestClient(app)
    url = "/learning-v5"
    assert (
        c.post(url, json=dict(task="distributed", with_delivery=True)).status_code
        == 422
    )
    source = dict(
        id="c" * 32,
        task="distributed",
        seed=42,
        fleet_size=2,
        version="1.4.0",
        training=[0] * 4,
        steps=10,
        policy=dict(p4={"episodes": 4}, weights=[3]),
    )
    f = tmp_path / (source["id"] + ".json")
    f.write_text(json.dumps(source))
    route = url + "/archives/" + source["id"] + "/evaluate"
    assert c.post(route, json=dict(seed=9900, with_delivery=1)).status_code == 422

    def worker(cmd, **kwargs):
        assert cmd[4] == "0" and "--delivery" in cmd and "--solver" in cmd
        assert json.loads(kwargs["input"])["policy"] == source["policy"]
        result = dict(
            holdouts=[],
            seed=9900,
            evaluation={"optimization": {"count": 1}},
            benchmark=True,
            baseline=True,
            learned=True,
            traditional=True,
            planner=True,
        )
        return SimpleNamespace(returncode=0, stdout=json.dumps(result).encode())

    monkeypatch.setattr(subprocess, "run", worker)
    fail = c.post(route, json=dict(seed=9900, with_delivery=True, samples=[9900]))
    assert fail.status_code == 500 and "未归档" in fail.json()["detail"]
    assert list(tmp_path.glob("*.json")) == [f]
    source["task"] = "dynamic"
    del source["fleet_size"]
    f.write_text(json.dumps(source))
    assert c.post(route, json=dict(seed=9900, with_delivery=True)).status_code == 422


@pytest.mark.skipif(
    not (os.getenv("SAT_SIM_V5_FROZEN_REPLAY") and os.getenv("SAT_SIM_RL_PYTHON")),
    reason="Requires an existing independent V5 archive and the BSK-RL interpreter",
)
def test_frozen_comparison_from_a_prior_archive(tmp_path):
    source = Path(os.environ["SAT_SIM_V5_FROZEN_REPLAY"])
    data = json.loads(source.read_text(encoding="utf8"))
    (tmp_path / (data["id"] + ".json")).write_bytes(source.read_bytes())
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    c = TestClient(app)
    base = "/learning-v5/archives/"
    for attempt in range(2):
        result = c.post(
            base + data["id"] + "/evaluate",
            json=dict(
                seed=data["seed"],
                samples=[data["seed"]],
                comparison="centralized",
                pressure=data["pressure"],
                with_delivery=True,
            ),
        )
        assert result.status_code == 200, result.text[:200]
        pair = result.json()
        assert pair["policy"] == data["policy"] and pair["training"] == data["training"]
        assert (
            pair["original"] == data["learned"] and pair["baseline"] == data["baseline"]
        )
        assert c.get(base + pair["id"]).json() == pair
        assert "original" in pair["benchmark"]["result"]["scores"]
        assert pair["delivery"]["format"] == "v5-delivery-2"
        if not attempt:
            stored = pair
        else:
            assert pair["solver_source"] == stored["id"]
            for k in (
                "case",
                "delivery",
                "learned",
                "original",
                "benchmark",
                "evaluation",
            ):
                assert pair[k] == stored[k]
