"""V4 recovery: use measured geometry, actual pulse costs and the original guards."""

import json
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from sat_sim.formation.archive import read_archive, run_archive
from sat_sim.formation.dynamics import body_matrix
from sat_sim.formation.fleet import FOCUS_END_S, QUARTER_S, Fleet
from sat_sim.formation.geometry import LEFT, RIGHT, Geometry, coast, gravity, lengths
from sat_sim.formation.minfuel import INTERVAL, WEEK, WEEK_G, RollingFuel
from sat_sim.formation.natural import A, MU, N, R, preset
from sat_sim.formation.recapture import (
    CONFIRM_S,
    CaptureHistory,
    Recapture,
    gravity_gradient,
    influence,
    quantize,
    solve_plan,
)


def test_focus_uses_full_study_horizon_and_existing_hardware():
    cfg = preset("E", FOCUS_END_S)
    assert Geometry(cfg).planning_end == QUARTER_S
    assert "auto_recapture" not in cfg.model_dump()
    assert cfg.model_dump() == preset("E", QUARTER_S).model_dump() | {
        "duration_s": FOCUS_END_S,
        "safety_first": True,
    }
    auto = Fleet.model_validate(cfg.model_dump() | {"auto_recapture": True})
    assert auto.model_dump() == cfg.model_dump() | {"auto_recapture": True}
    for override in (dict(safety_first=False), dict(duration_s=WEEK, timing_seed=123)):
        with pytest.raises(ValidationError):
            Fleet.model_validate(auto.model_dump() | override)


def test_measured_return_needs_a_whole_consecutive_orbit():
    h = CaptureHistory()
    assert h.sample(0, True) is None
    assert h.sample(5, False) == "loss"
    assert h.sample(10, False) is None
    assert h.sample(15, True) == "return"
    assert not h.locked
    assert h.sample(15 + CONFIRM_S - 5, False) == "loss"
    assert h.sample(15 + CONFIRM_S, True) == "return"
    assert h.sample(15 + 2 * CONFIRM_S - 5, True) is None
    assert h.sample(15 + 2 * CONFIRM_S, True) == "confirmed"
    assert h.locked and h.longest == 10
    assert h.first_return == 15 and h.first_lock == 15 + 2 * CONFIRM_S
    h.sample(25 + 2 * CONFIRM_S, False)
    h.sample(125 + 2 * CONFIRM_S, False)
    assert not h.locked and h.longest == 100
    assert h.summary()["loss_count"] == 3 and h.captures == 1


def test_cumulative_allowance_cannot_use_an_unexpired_pulse():
    ledger = RollingFuel()
    zeros = np.zeros(3)
    spent = np.array([WEEK_G, 0, 2])
    ledger.usage(0, zeros)
    ledger.usage(INTERVAL, spent)
    assert np.allclose(ledger.allowances(3), WEEK_G - spent)
    more = spent + [0, 3, 0]
    ledger.usage(2 * INTERVAL, more)
    ledger.usage(WEEK, more)
    actual = ledger.allowances(3)
    assert actual[0, 0] == 0
    assert np.allclose(actual, [WEEK_G - more, WEEK_G - more + spent, [WEEK_G] * 3])
    assert np.array_equal(ledger.allowances(3), actual)
    assert np.allclose(ledger.usage(WEEK + INTERVAL, more), more - spent)


def test_raw_frame_audit_distinguishes_a_return_from_a_confirmed_orbit():
    from scripts.audit_v4_recapture import ORBIT, episodes

    # A single bad sample on the would-be confirmation frame restarts the clock.
    good = np.r_[
        True, False, np.ones(ORBIT, bool), False, np.ones(ORBIT + 1, bool), False, False
    ]
    report, events, states = episodes(good)
    assert sum(event == "return" for event in events.values()) == 2
    assert report["first_confirmed_s"] == (len(good) - 3) * 5
    assert report["capture_count"] == 1
    assert report["open_loss_s"] == (len(good) - 2) * 5
    assert not report["locked"] and report["longest_loss_s"] == 5
    assert events[len(good) - 3] == "confirmed"
    assert states[-4:].tolist() == [2, 3, 1, 1]


def test_orbit_check_includes_closest_point_inside_a_five_second_interval():
    from scripts.audit_v4_recapture import orbit_error_bound

    # Two endpoint squares have identical edges. Rotating one by 90 degrees
    # makes every relative chord contract by 1 - sqrt(1/2) at the midpoint.
    square = np.array([[1, 0, 0], [0, 1, 0], [-1, 0, 0], [0, -1, 0]])
    nominal = lengths("ring", 1)
    data = dict(
        positions=np.stack([square, np.roll(square, 1, axis=0)], axis=1),
        lengths=np.tile(nominal[:, None], (1, 2)),
        nominal=nominal,
        shots=np.zeros((4, 2), dtype=int),
    )
    meta = dict(config=preset("E", 5680).model_dump())
    bounds = dict(max_chord_departure_m=0.0, gravity_gradient_bound_s2=0.0)
    linear = orbit_error_bound(meta, data, bounds, 0, 1)
    assert linear == pytest.approx(100 * (1 - np.sqrt(0.5)))
    data["shots"][2, 1] = 1
    assert orbit_error_bound(meta, data, bounds, 0, 1) > linear


def test_following_orbit_includes_relapse_and_rejects_truncated_tail():
    from scripts.audit_v4_recapture import ORBIT, orbit_metrics

    # A new loss just after a valid confirmation cannot be hidden by the
    # previous revolution, nor can a short, good tail prove an entire orbit.
    count = 2 * ORBIT + 1
    square = np.array([[1, 0, 0], [0, 1, 0], [-1, 0, 0], [0, -1, 0]])
    scale = np.ones(count)
    scale[ORBIT + 1] = 1.06
    nominal = lengths("ring", 1)
    data = dict(
        positions=square[:, None, :] * scale[None, :, None],
        lengths=nominal[:, None] * scale,
        nominal=nominal,
        shots=np.zeros((4, count), dtype=int),
        errors=100 * (scale - 1),
    )
    meta = dict(config=preset("E", 5680).model_dump())
    bounds = dict(max_chord_departure_m=0.0, gravity_gradient_bound_s2=0.0)
    u = np.linspace(0, 4.01 * np.pi, count)
    assert orbit_metrics(meta, data, bounds, u, 0)["worst_pct"] == 0
    following = orbit_metrics(meta, data, bounds, u, ORBIT)
    assert following["worst_pct"] == pytest.approx(6)
    assert following["between_samples_upper_pct"] == pytest.approx(6)
    assert orbit_metrics(meta, data, bounds, u, ORBIT + 2) is None


def ring():
    states = [s.initial(R, MU) for s in preset("E", 5680).satellites]
    return np.array([s[0] for s in states]), np.array([s[1] for s in states])


def test_j2_impulse_response_matches_independent_finite_differences():
    r, v = ring()
    unit = np.eye(3)
    finite = np.stack(
        [(gravity(r + axis) - gravity(r - axis)) / 2 for axis in unit], axis=2
    )
    np.testing.assert_allclose(gravity_gradient(r), finite, atol=1e-14)
    future, _ = coast(r, v, 48)
    edges = future[:, LEFT] - future[:, RIGHT]
    axes = np.broadcast_to(unit[[2, 0, 1]], (3, 3, 3))
    mass = np.arange(91.0, 94.0)
    grad = influence(
        r, future, mass, axes, edges / np.linalg.norm(edges, axis=2, keepdims=True)
    )
    # At the second dispatch, add opposite perturbations at the pulse centroid.
    h = 0.01
    p, u = coast(r, v, 8)
    kick = np.zeros_like(r)
    kick[2] = axes[1, :, 1] * h / mass[1]

    def distances(sign):
        arc, _ = coast(p[-1] - sign * 2.5 * kick, u + sign * kick, 40)
        return np.linalg.norm(arc[:, LEFT] - arc[:, RIGHT], axis=2)

    derivative = (distances(1) - distances(-1)) / (2 * h)
    assert not grad[: 8 * 6, 13].any()
    np.testing.assert_allclose(
        grad[8 * 6 :, 13], derivative.ravel(), atol=1e-5, rtol=2e-5
    )


def test_separate_before_recapture_and_respect_exhausted_budget():
    r = np.array([[A, 0, 0], [A, 180, 0], [A, 2000, 0], [A, -1500, 0]])
    v = np.tile([0.0, A * N, 0.0], (4, 1))
    v[1, 1] -= 0.05
    future, _ = coast(r, v, 60)
    for budget in (np.zeros(3), np.full(3, WEEK_G)):
        ledger = RollingFuel()
        ledger.usage(0, np.zeros(3))
        ledger.usage(WEEK, budget)
        guide = Recapture(ledger)
        guide.pending = [np.ones((3, 3))]
        info = {}
        dv, _, _ = guide.plan(
            r,
            v,
            future,
            lengths("ring", 1000),
            0.05,
            np.full(3, 90.0),
            budget / 1000,
            np.full(3, 220.0),
            np.full(3, 0.2),
            np.tile(np.eye(3), (3, 1, 1)),
            2 - budget / 1000,
            budget,
            info,
            "ring",
        )
        assert info["recovery_reason"] == "separation" and not guide.pending
        if budget.any():
            assert not dv.any() and info["guard_mode"] == "drift"
        else:
            assert info["guard_mode"] == "separate" and not dv[0].any()
            assert info["guard_clearance_m"] > info["passive_min_m"]


def test_planner_waits_for_released_credit_and_rechecks_the_current_cap():
    r, v = ring()
    v[2, 0] += 0.12
    future, _ = coast(r, v, 64)
    limit = np.full(3, 0.2)
    allowance = np.full((8, 3), 0.5)
    allowance[:2] = 0.0
    q = solve_plan(
        r,
        future,
        lengths("ring", 1000),
        0.05,
        np.arange(91.0, 94.0),
        np.tile(np.eye(3), (3, 1, 1)),
        limit,
        allowance,
        np.ones(3),
    )
    assert q is not None and abs(q).max() > 0.02
    assert np.max(abs(q[:2])) < 1e-10
    assert np.all(abs(q).sum(axis=2).cumsum(axis=0) <= allowance + 1e-9)
    assert not quantize(q[2], limit, np.full(3, 0.019)).any()
    cmd = quantize(np.full((3, 3), 0.075), limit, np.array([0.1, 0.0, 0.22]))
    assert np.all(abs(cmd).sum(axis=1) <= [0.1, 0.0, 0.22])
    assert abs(cmd[cmd != 0]).min() >= 0.02


def test_short_run_archive_labels_never_lost(tmp_path):
    cfg = Fleet.model_validate(
        preset("E", FOCUS_END_S).model_dump() | dict(duration_s=60, auto_recapture=True)
    )
    path = tmp_path / "fleet.sqlite3"
    meta = run_archive(path, cfg)
    assert meta["recapture"]["first_confirmed_s"] is None
    assert meta["recapture"]["loss_count"] == 0
    assert read_archive(path, meta["id"])["recapture"] == meta["recapture"]
    frames = read_archive(path, meta["id"], "all")["frames"]
    assert not any("capture_event" in f["relative"]["geometry"] for f in frames)
    assert len(frames) == 13


@pytest.mark.parametrize(
    "before,time",
    [
        ("recover", 5040000),
        ("drift", 5151840),
        ("separate", 5357280),
        ("drift", 5357760),
    ],
)
def test_act_on_r1_archived_state_without_resetting_separation_or_fuel(before, time):
    """Four independent decisions from the 63-day R1 replay, not a spliced trajectory.

    Rows contain position, velocity, MRP, mass and remaining propellant.
    The 24 pre-burn readings at t-week, t-week+480, ... are sufficient
    for every seven-day allowance in the new two-orbit horizon.
    """
    samples = json.loads(
        (Path(__file__).parent / "fixtures/v4_r1_recapture.json").read_text()
    )
    event = next(x for x in samples if x["t_s"] == time)
    assert event["mode"] == before
    states = np.array(event["states"])
    mass = states[1:, 9]
    fuel = states[1:, 10]
    rotations = np.array([body_matrix(s[6:9]) for s in states[1:]])
    r, v = states[:, :3], states[:, 3:6]
    ledger = RollingFuel()
    for i, spent in enumerate(event["history_g"]):
        ledger.usage(time - WEEK + i * INTERVAL, np.array(spent))
    used = ledger.usage(time, 1000 * (2 - fuel))
    policy = Recapture(ledger)
    policy.history.sample(time, False)
    diag = {"released": before != "recover"}
    dv, _, _ = policy.plan(
        r,
        v,
        coast(r, v, 192)[0],
        lengths("ring", 1000),
        0.05,
        mass,
        2 - fuel,
        np.full(3, 220.0),
        np.full(3, 0.2),
        rotations,
        fuel,
        used,
        diag,
        "ring",
    )
    body = np.einsum("sji,sj->si", rotations, dv[1:] * mass[:, None])
    cost = abs(body).sum(1)
    assert not dv[0].any() and cost.sum() > 0
    assert np.all(used + cost / (0.220 * 9.80665) <= WEEK_G + 1e-9)
    assert diag["guard_clearance_m"] > 350
    if time == 5357280:
        assert diag["guard_mode"] == "separate"
        assert diag["passive_min_m"] < 350
        np.testing.assert_allclose(cost, [0, 0.4, 0], atol=1e-9)
    else:
        assert diag["guard_mode"] == "approach"
        assert not diag["released"]
        if time == 5151840:
            assert 0 < WEEK_G - used[1] < 0.001
            assert not cost[1] and cost[0] and cost[2]
