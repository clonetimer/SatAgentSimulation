"""Guards on comparing independent CMG target sweeps."""

import json
from copy import deepcopy
from zipfile import ZipFile

import pytest

from scripts.validate_v5_cmg_sweep import (
    check_brake_pair,
    deltas,
    experiment,
    handover,
    index_originals,
    matched,
    report,
)


def single(angle):
    target = [0.0, 0.0, angle]
    return dict(
        task="momentum",
        version=1,
        packages={"basilisk": "2.12"},
        cmg={"hold_s": 10},
        settings={"mixed_platforms": True},
        policy={"gain": [1.0]},
        training=[0],
        training_seed=1,
        policy_source="frozen",
        wheel_profile="normal",
        mission=dict(
            rest_s=0,
            cycles=1,
            sample_s=0.5,
            targets_deg=[target],
            target_deg=target,
            timeline=[{"kind": "slew", "target_deg": target}],
        ),
        cases=[{"seed": 91, "case": {"wheelSpeeds": [1, 2, 3]}}],
    )


def test_sweep_only_varies_the_target():
    target, ref = experiment(single(30))
    other, candidate = experiment(single(180))
    assert target == ("yaw", 30) and other == ("yaw", 180)
    matched(ref, candidate)
    for key in (
        "mission",
        "policy",
        "wheel_profile",
        "cases",
        "cmg",
        "policy_source",
        "initial",
    ):
        changed = deepcopy(candidate)
        before = {**ref, "initial": {91: [0, 0, 0]}}
        changed.update(initial=before["initial"])
        changed[key] = {}
        with pytest.raises(ValueError, match="unpaired sweep " + key):
            matched(before, changed)


def test_energy_comparisons_pin_power_meter_and_integration_method():
    _, ref = experiment(single(30))
    for key, mode in (
        ("integrator", "bsk-dop853-fixed-v1"),
        ("motor_work", "interval-positive-v1"),
    ):
        mission = single(90)
        mission["mission"][key] = mode
        with pytest.raises(ValueError, match="unpaired sweep mission"):
            matched(ref, experiment(mission)[1])
    # A missed deadline still has an energy reading, but no paired time.
    data = dict(axis="yaw", target_deg=150, cmg_s=75, saved_wh=0.12)
    summary = report([dict(data, earlier_s=None), dict(data, earlier_s=50)])
    assert "earlier s +50.00 (1 paired)" in summary
    assert "earlier and lower energy 1/2" in summary


def test_braking_preserves_hybrid_and_initial_conditions(tmp_path):
    previous = single(150)
    current = deepcopy(previous)
    current["mission"]["wheel_brake"] = {"mode": "stopping-distance-v1"}

    def write(name, doc, power):
        path = tmp_path / name
        with ZipFile(path, "w") as z:
            z.writestr("summary.json", json.dumps(doc))
            z.writestr("91/learned.json", name)
            z.writestr("91/cmg_learned.json", json.dumps({"power": power}))
        return doc, path

    old = write("original.zip", previous, 1.0)
    new = write("braking.zip", current, 1.0)
    check_brake_pair(old, new)
    assert index_originals([old[1]]) == {("yaw", 150): old[1]}
    with pytest.raises(ValueError, match="duplicate original target"):
        index_originals([old[1], old[1]])
    with pytest.raises(ValueError, match="expected early braking"):
        check_brake_pair(old, old)
    with pytest.raises(ValueError, match="hybrid data changed"):
        check_brake_pair(old, write("changed.zip", current, 1.1))
    current["cases"][0]["case"]["wheelSpeeds"][1] = 0
    with pytest.raises(ValueError, match="unpaired sweep cases"):
        check_brake_pair(old, new)
    current["mission"]["sample_s"] = 1
    with pytest.raises(ValueError, match="different original mission"):
        check_brake_pair(old, new)


def test_sweep_rejects_ambiguous_or_repeated_slews():
    for angle in (0, 40):
        doc = single(angle)
        if angle:
            doc["mission"]["target_deg"][0] = 1
        with pytest.raises(ValueError, match="one non-zero"):
            experiment(doc)
    doc = single(90)
    doc["mission"]["timeline"] *= 2
    with pytest.raises(ValueError, match="one slew"):
        experiment(doc)


def test_first_eligible_frame_is_not_necessarily_a_handover():
    frames = [
        dict(seconds=t, measured_error_deg=a, error_deg=a + 0.02, cmg_switch=s)
        for t, a, s in [
            (0, 30, None),
            (9.5, 25.1, None),
            (10, 24.98, None),
            (11, 25.02, "slew"),
            (21, 4.96, "fine"),
        ]
    ]
    alone = handover(frames[:3], 10)
    assert alone["initial_error_deg"] == 30.02
    assert alone["measured_at_eligible_deg"] == 24.98
    assert alone["takeover_s"] is None and alone["handback_s"] is None
    assert handover(frames[:1], 10)["eligible_s"] is None
    result = handover(frames, 10)
    assert result["eligible_s"] == 10
    assert result["takeover_s"] == 11 and result["handback_s"] == 21


def test_deltas_use_common_success_and_the_full_window():
    pair = dict(
        paired=1,
        left_paired_s=91,
        right_paired_s=72,
        window_s=180,
        left_elapsed_s=180,
        right_elapsed_s=180,
        left_stopped=False,
        right_stopped=False,
        left_total_wh=0.25,
        right_total_wh=0.125,
    )
    assert deltas(pair) == dict(earlier_s=19, saved_wh=0.125)
    assert deltas(
        dict(pair, paired=0, left_paired_s=None, right_paired_s=None)
    ) == dict(earlier_s=None, saved_wh=0.125)
    for changes in (
        dict(left_stopped=True),
        dict(right_elapsed_s=90),
        dict(left_elapsed_s=90, right_elapsed_s=90),
    ):
        assert deltas({**pair, **changes})["saved_wh"] is None
