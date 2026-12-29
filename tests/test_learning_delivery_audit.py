"""Independent checks of the delivery relaxation and archived opportunity labels."""

import itertools
import math
from collections import Counter, defaultdict

import numpy as np
import pytest

from scripts.calibrate_v5_opportunities import compare, evaluate, fit
from scripts.diagnose_v5_delivery import classify, optimistic


def test_complete_delivery_bound_matches_exhaustive_packet_schedules():
    # Each job takes two service ticks. Allow arbitrary interleaving, partial
    # products, skipped service, and releases during a contact or its gap.
    slots = [(1, 4), (7, 9)]
    calendar = (1, 2, 3, 7, 8)
    values = {"a": 3, "b": 6, "c": 1}
    for releases in itertools.product((0, 2, 3, 4, 8, 9), repeat=3):
        ready = dict(zip(values, releases, strict=True))
        options = [[None, *(k for k in values if ready[k] <= s)] for s in calendar]
        optimum = [0, 0, 0]
        for commands in itertools.product(*options):
            done = [v for k, v in values.items() if commands.count(k) >= 2]
            optimum[0] = max(optimum[0], len(done))
            optimum[1] = max(optimum[1], done.count(6))
            optimum[2] = max(optimum[2], sum(done))
        assert optimistic(ready, values, slots, ticks=2) == tuple(optimum)


def test_bound_is_a_shared_booking_and_requires_complete_images():
    values = {"a": 1, "b": 6, "c": 3}
    assert optimistic({"a": 0, "b": 0, "c": 0}, values, [(0, 19)]) == (1, 1, 6)
    assert optimistic({"a": 0, "b": 1}, values, [(0, 10)]) == (1, 0, 1)
    assert optimistic({"b": 0}, values, [(0, 6), (30, 34)]) == (1, 1, 6)
    assert optimistic({}, values, []) == (0, 0, 0)
    with pytest.raises(ValueError):
        optimistic({}, values, [(0, 2), (1, 3)])


def test_same_owner_replanning_is_one_attempt_and_peer_is_only_a_screen():
    job = "T5"

    def step(t, action, captured=False):
        return {
            "action": action,
            "target": job if action == 1 else None,
            "seconds": t,
            "captured": [job] if captured else [],
            "opportunities": [
                {"id": job, "value": 6, "closes_in_s": 50 - t, "angle_rad": math.pi / 2}
            ],
            "decision": {
                "index": 2 if action == 1 else 0,
                "options": [0, 2] if action == 1 else [0],
                "excluded": {} if action == 1 else {"2": "claimed"},
                "forecast": {
                    "candidates": [
                        {
                            "index": 2,
                            "target": job,
                            "duration_s": 50,
                            "capacity_mbit": 160,
                        }
                    ],
                    "queued_mbit": 0,
                },
            },
        }

    frames = [step(0, 0), step(5, 1), step(12, 1), step(14, 0)]
    peer = [step(t, 0) for t in (0, 5, 12, 14)]
    peer[0]["opportunities"][0]["angle_rad"] = 0
    members = {"A": {"frames": frames}, "B": {"frames": peer}}

    def outcomes():
        counts = Counter()
        attempts = defaultdict(list)
        classify(
            members,
            "A",
            {job: {"end_s": 50}},
            {job},
            defaultdict(set),
            attempts,
            counts,
        )
        return counts, attempts[job]

    counts, attempts = outcomes()
    assert attempts == [(12, "charge", -60)]
    assert counts["alternative_peer_charging"] == 1
    assert counts["unfinished_s"] == counts["attempt_s"] == 12
    # Clipping is a warning. A real capture still wins, even before the estimate.
    frames[2] = step(12, 1, True)
    peer[1]["decision"]["forecast"]["queued_mbit"] = 160
    counts, attempts = outcomes()
    assert attempts == [(12, "imaged", -60)]
    assert counts["alternative_peer"] == counts["unfinished_s"] == 0


def test_calibration_uses_only_disjoint_resolved_attempts():
    # Low, medium, and high window margins. A cancelled exposure is censored.
    training = np.array(
        [[1, -7, 4, 0], [2, 1, 3, 0], [3, 1, 1, 1], [4, 15, 4, 1], [5, 15, 100, -1]]
    )
    validation = training.copy()
    validation[:, 0] += 100
    k = (4, "heavy")
    result = compare({k: training}, {k: validation})[0]
    curve = result["calibration"]
    assert curve["attempts"] == 12 and curve["interrupted"] == 100
    assert curve["nonnegative"] == 5 / 8
    assert curve["probability"] == [0, 0.25, 1]
    stats = result["validation"]
    assert stats["brier_monotone"] == (3 * 0.25**2 + 0.75**2) / 12
    assert stats["gain"] > 0
    assert stats["scenarios"] == 4
    # The fit is unchanged by the held-out outcomes.
    flipped = validation.copy()
    flipped[:4, 3] = 1 - flipped[:4, 3]
    assert compare({k: training}, {k: flipped})[0]["calibration"] == curve
    with pytest.raises(ValueError, match="disjoint"):
        compare({k: training}, {k: training})
    curve2 = fit(np.repeat(training, 2, axis=0))
    assert evaluate(curve2, validation)["gain_ci95"] == stats["gain_ci95"]


def test_retention_uses_only_later_viable_intents_and_yields_to_a_radio_lease():
    from scripts.evaluate_v5_intent import held_actions
    from sat_sim.learning_protocol import Report, bit

    report = Report(0, bit("T3"), 0, 0, 0, 0, 0, 3)
    frame = dict(
        target=None, opportunities=[dict(angle_rad=math.pi / 2, closes_in_s=80)]
    )
    decision = dict(forecast=dict(candidates=[dict(index=2, target="T3")]))

    def blocked(later=("B",), must=None, announce=report):
        return held_actions(frame, decision, {"B": announce}, later, must)

    assert blocked() == {2: "T3"}
    assert blocked(()) == {}
    assert blocked(must="B") == {}
    assert blocked(announce=report._replace(possible=0)) == {}
    assert blocked(announce=report._replace(tracking=0)) == {}
    frame["target"] = "T3"
    assert blocked() == {}
    frame["target"] = None
    frame["opportunities"][0]["closes_in_s"] = 110
    assert blocked() == {}
