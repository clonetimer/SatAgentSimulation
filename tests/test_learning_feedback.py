"""V5 contact accounting and delayed credit, independent of the flight runtime."""

from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest

from sat_sim.learning_adaptive import time_advantages
from sat_sim.learning_api import Experiment
from sat_sim.learning_feedback import ServiceTracker, assign_team_credit


def test_course_validation():
    assert Experiment(task="cooperative", feedback_course=True, episodes=300)
    with pytest.raises(ValueError):
        Experiment(task="cooperative", resource_course=True, episodes=300)


def budget(*windows):
    return SimpleNamespace(rate_mbit_s=16, image_mbit=160, windows=windows)


def state(t, size, *options):
    return dict(seconds=t, storage_mbit=size, captured=[], opportunities=options)


def receipt(t, start, samples):
    return dict(
        seconds=t,
        storage_mbit=samples[-1],
        downlinked_mbit=start - samples[-1],
        action=2 if start > samples[-1] else 0,
        storage_samples_mbit=samples,
    )


def test_causal_forecast_and_single_receiver():
    # Overlapping views of the first pass count only once. A later pass is not
    # booked until after this one has been measured. Scheduled rate stays fixed.
    tracker = ServiceTracker(dict(A=budget((2, 8), (132, 152)), B=budget((5, 12))))
    first = tracker.before(dict(A=state(0, 128), B=state(0, 96)))
    assert first["next"] == first["issued"][0]
    assert first["next"]["predicted_mbit"] == first["next"]["ceiling_mbit"] == 160
    assert (
        tracker.after(
            0,
            dict(
                A=receipt(6, 128, [128, 128, 112, 96, 80, 64]),
                B=receipt(6, 96, [96] * 6),
            ),
        )
        == []
    )
    still_open = tracker.before(dict(A=state(6, 64), B=state(6, 96)))
    assert still_open["bias"] == 0 and still_open["issued"] == []
    (closed,) = tracker.after(
        6, dict(A=receipt(13, 64, [64] * 7), B=receipt(13, 96, [96] * 7))
    )
    assert closed["actual_mbit"] == 64
    assert closed["error_mbit"] == -96
    assert (closed["busy_s"], closed["idle_s"]) == (4, 6)
    opportunity = dict(id="job", opens_in_s=15, closes_in_s=105, angle_rad=0)
    next_pass = tracker.before(dict(A=state(13, 64, opportunity), B=state(13, 96)))
    assert next_pass["settled_count"] == 1
    (second,) = next_pass["issued"]
    assert second["bias"] == pytest.approx(-0.24)
    assert second["uncorrected_mbit"] == 224
    assert second["predicted_mbit"] == pytest.approx(224 - 0.24 * 320)
    assert second["ready_mbit"] == 64
    assert tracker.rate == 16
    assert (
        tracker.before(dict(A=state(14, 64), B=state(14, 96)))["next"]["predicted_mbit"]
        == 64
    )
    assert not ServiceTracker(dict(A=budget())).before(dict(A=state(9, 0)))["next"]


def test_distinct_contacts_in_one_step_settle_against_their_original_forecasts():
    tracker = ServiceTracker(dict(A=budget((1, 3), (5, 7)), B=budget((1, 2))))
    plan = tracker.before(dict(A=state(0, 64), B=state(0, 0)))
    assert len(plan["issued"]) == 2
    assert all(p["predicted_mbit"] == 32 and p["bias"] == 0 for p in plan["issued"])
    first, second = tracker.after(
        0,
        dict(
            A=receipt(8, 64, [64, 60, 60, 60, 60, 44, 28, 28]),
            B=receipt(8, 0, [0] * 8),
        ),
    )
    assert (first["actual_mbit"], first["busy_s"], first["idle_s"]) == (4, 1, 1)
    assert first["next_bias"] == pytest.approx(-0.35)
    assert (second["actual_mbit"], second["busy_s"], second["idle_s"]) == (32, 2, 0)
    assert second["bias"] == 0 and second["error_mbit"] == 0
    assert second["next_bias"] == first["next_bias"]
    end = tracker.before(dict(A=state(8, 28), B=state(8, 0)))
    assert end["next"] is None and not end["issued"] and end["settled_count"] == 2


def test_credit_respects_interruptions_complete_delivery_and_partial_sends():
    # An interrupted first slew earns nothing. The completed image takes
    # 10+30 s to acquire, and 40+120 Mbit are drained in two different passes.
    local = []
    frames = []
    t = 0
    for i, duration in enumerate((0, 8, 7, 10, 30, 3, 4, 8)):
        t += duration
        size = [0, 0, 0, 0, 160, 120, 120, 0][i]
        sent = {5: 40, 7: 120}.get(i, 0)
        local.append(
            dict(
                seconds=t,
                duration_s=duration,
                action=2 if sent else 0,
                downlinked_mbit=sent,
                collected_mbit=160 if i == 4 else 0,
                target="x" if i in (1, 3, 4) else None,
                decision=dict(partition="x"),
                buffers={"x": size},
            )
        )
        frames.append(
            dict(
                owners={"x": "B"} if i >= 4 else {},
                completed=["x"] if i == 7 else [],
                reward=6.0 if i == 7 else -0.25 if i == 2 else 0.0,
                reward_terms=dict(delivery=6 if i == 7 else 0),
            )
        )
    jobs = [dict(id="x", value=6)]
    original = deepcopy(frames)
    pending = deepcopy(frames[:-1])
    assert (
        assign_team_credit(pending, {"B": dict(frames=local[:-1])}, jobs)["shifted"]
        == 0
    )
    assert [f["training_credit"] for f in pending] == [f["reward"] for f in pending]
    metrics = assign_team_credit(frames, {"B": dict(frames=local)}, jobs)
    assert metrics["total"] == pytest.approx(5.75)
    assert [f["training_credit"] for f in frames] == pytest.approx(
        [0, 0, -0.25, 0.9, 2.7, 0.6, 0, 1.8]
    )
    assert [f["reward"] for f in frames] == [f["reward"] for f in original]
    (source,) = frames[-1]["credit_sources"]
    assert source["first"] == 3 and source["transmissions"] == [5, 7]
    assert source["shifted"] == pytest.approx(4.2)
    with pytest.raises(ValueError, match="owner"):
        assign_team_credit(original, {"A": dict(frames=local)}, jobs)
    local[-1]["buffers"]["x"] = 4
    with pytest.raises(ValueError, match="partition evidence"):
        assign_team_credit(original, {"B": dict(frames=local)}, jobs)


def test_discount_includes_elapsed_time_of_forced_actions():
    def step(choices, score, duration):
        return ((range(choices), 0, -0.5, np.ones(1)), score, duration, 0)

    # With only one episode, the leave-one-out value function must be zero.
    batch = [[step(2, 0, 15), step(1, 0, 45), step(1, 6, 30)]]
    rows = list(time_advantages(batch))
    assert len(rows) == 1
    assert rows[0][-1] == pytest.approx(6 * 0.99 * 0.72)
