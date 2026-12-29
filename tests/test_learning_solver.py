"""V5 only: receiver proofs, score denominators and isolated reassessment."""

import json
import os
import subprocess
import sys
from copy import deepcopy
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sat_sim.learning_api import learning_router
from sat_sim.learning_bounds import (
    FORMAT,
    compress,
    describe,
    expand,
    metrics,
    ratio,
    solve_bound,
)
from sat_sim.learning_planner import (
    NativePlanner,
    summarize_benchmark,
    union_access,
    verify_access,
)


def test_shared_visible_ticks_are_not_reused_per_station_or_spacecraft():
    a = {"A": [[[0, 3], [5, 9]], [[2, 5]]], "B": [[[1, 9]]]}
    access = union_access(a, 10)
    assert access == {"A": [[0, 9]], "B": [[1, 9]]}
    assert compress(expand([[0, 2], [5, 8]], 9)) == [[0, 2], [5, 8]]
    with pytest.raises(ValueError):
        expand([[1, 5], [4, 7]], 10)
    jobs = [{"id": "early", "value": 1}, {"id": "late", "value": 6}]
    case = dict(targets=jobs, pressure=dict(slots_s=[[1, 6], [11, 16]]))
    hw = dict(
        rate_mbit_s=16, image_mbit=160, packet_mbit=4, battery_wh=80, floor_soc=0.35
    )
    member = dict(pass_budget=hw, targets=[dict(j, start_s=0, end_s=8) for j in jobs])
    inputs = describe(
        case, {"A": member, "B": member}, {"A": [[0, 17]], "B": [[0, 17]]}, 16
    )
    bounds = solve_bound(*inputs, 16)
    assert bounds["links"]["A"] == bounds["links"]["B"] == [[1, 6], [11, 16]]
    for kind in ["score", "count"]:
        assert bounds[kind]["count"] == 1
        assert list(bounds[kind]["assigned"]) == ["late"]
        assert bounds[kind]["net"] == pytest.approx(5.9)
    hw["rate_mbit_s"] = 24
    with pytest.raises(ValueError, match="hardware"):
        describe(case, {"A": member, "B": member}, access, 16)


@pytest.mark.parametrize(
    ("visibility", "start", "count"),
    [
        ({"A": [[0, 10]], "B": [[10, 21]]}, 0, 0),  # cannot migrate a partition
        ({"A": [[1, 6], [16, 21]], "B": []}, 0, 1),  # incomplete then resumed
        ({"A": [[0, 21]], "B": []}, 11, 0),  # only 9 seconds after release
        ({"A": [[0, 21]], "B": []}, 10, 1),  # final tick is usable
        ({"A": [], "B": []}, 0, 0),
    ],
)
def test_complete_read_needs_the_owner_after_acquisition(visibility, start, count):
    bound = solve_bound({"a": 3}, {("A", "a"): (start, 20)}, visibility, {"a": 20}, 21)
    assert bound["count"]["count"] == count
    assert bound["score"]["net"] == (3 if count else -0.3)
    assert bound["observable"] == ["a"]


def test_count_and_value_optima_can_have_different_assignments():
    # A can't use tick 10 for both completing the early read and acquiring
    # the high-value image. B can acquire its own image during A's read.
    bound = solve_bound(
        {"early": 1, "late": 6, "other": 1},
        {("A", "early"): (0, 1), ("A", "late"): (10, 11), ("B", "other"): (10, 11)},
        {"A": [[1, 21]], "B": [[11, 21]]},
        {"early": 1, "late": 11, "other": 11},
        21,
    )
    assert bound["count"]["count"] == 2
    assert bound["count"]["assigned"] == {"early": "A", "other": "B"}
    assert bound["score"]["assigned"] == {"late": "A"}
    assert bound["score"]["net"] == 5.8
    for solution in (bound["count"], bound["score"]):
        assert not {"other", "late"} <= set(solution["assigned"])


def test_offline_witness_and_online_loss_are_disjoint(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from validate_v5_solver import split_losses

    row = dict(
        targets=20,
        observable=19,
        capacity_s=95,
        pooled=8,
        upper=7,
        lower=6,
        net_lower=16,
        inaccessible=1,
        physical_min=13,
        traditional_done=3,
        central_done=4,
        local_done=4,
        traditional_reward=8,
        central_reward=7,
        local_reward=9,
    )
    other = dict(row, local_done=5, central_reward=10)
    split_losses(row, [row, other])
    assert (row["receiver_loss"], row["release_loss"], row["owner_loss"]) == (10, 1, 1)
    assert row["offline_extra"] == 1 and row["local_online_recoverable"] == 1
    assert row["offline_reward_extra"] == 6 and row["local_online_regret"] == 1
    split_losses(row, [row])
    assert row["offline_extra"] == 2 and row["local_online_recoverable"] == 0
    with pytest.raises(AssertionError):
        split_losses(dict(row, pooled=10), [row])


def test_optimistic_ratios_not_clipped_or_divided_by_zero():
    assert ratio(-1, 2, 4) == [-0.5, -0.25]
    assert ratio(0, 0, 0) is None
    assert ratio(0.0, -3, 4) is None
    assert ratio(1, 2, 2) == [0.5, 0.5]
    bound = solve_bound(
        {"absent": 6, "miss": 1, "later": 3},
        {},
        {"A": []},
        {"absent": 0, "miss": 10, "later": 61},
        60,
    )
    assert bound["observable"] == []
    assert bound["score"]["net"] == -0.25


def test_ledger_separates_coverage_capacity_and_unresolved_gap():
    bound = dict(
        observable=["a", "b", "c", "d"], count=dict(count=3), score=dict(net=7)
    )

    def record(done, images, score):
        return dict(
            terminated=False,
            score=score,
            frames=[dict(completed=list(done), captured=list(images), reward=score)],
        )

    case = dict(targets=list("abcde"))
    p = dict(
        case=case,
        traditional=record("a", "abc", 1),
        baseline=record("ab", "ab", 3),
        learned=record("b", "bd", 4),
        planner=record("c", "ac", 2),
    )
    result = metrics(p, bound)
    assert (
        result["inaccessible"] == result["capacity_loss"] == result["unresolved"] == 1
    )
    assert (
        result["count"]["witness"] == "baseline"
        and result["net"]["witness"] == "learned"
    )
    traditional = result["scores"]["traditional"]
    assert traditional["observation"] == 0.75
    assert traditional["observed_delivery"] == 0.25
    assert traditional["delivery"] == [1 / 3, 0.5]
    assert traditional["attainment"] == [1 / 7, 0.25]
    assert traditional["recoverable"] == 1 and traditional["regret"] == 3
    for key, s in result["scores"].items():
        assert (
            s["done"] + s["recoverable"] + result["physical_min"] + result["unresolved"]
            == 5
        )
    other = {
        k: record("", "", 0) for k in ("traditional", "baseline", "learned", "planner")
    }
    other["case"] = case
    blank = metrics(other, dict(observable=[], count=dict(count=0), score=dict(net=0)))
    batch = summarize_benchmark([{"benchmark": {"result": r}} for r in (blank, result)])
    assert batch["scores"]["traditional"]["delivery"] == traditional["delivery"]
    assert batch["scores"]["traditional"]["valid"]["observation"] == 1
    assert batch["exact"] == {"count": 1, "net": 1}
    for field, bad in [("score", 8), ("terminated", True)]:
        invalid = deepcopy(p)
        invalid["learned"][field] = bad
        with pytest.raises(ValueError):
            metrics(invalid, bound)
    with pytest.raises(ValueError):
        metrics(p, dict(bound, count=dict(count=1)))


def test_contacts_verify_each_actual_second_and_station():
    f0 = dict(seconds=0, observation=dict(access=[1]), storage_mbit=32)
    f1 = dict(
        seconds=2,
        observation=dict(access=[0]),
        downlinked_mbit=16,
        storage_samples_mbit=[16, 16],
    )
    pair = {"test": {"members": {"A": {"frames": [f0, f1]}}}}
    stations = {"A": [[[0, 1]]]}
    verify_access(pair, ["test"], stations, {"A": [[0, 1]]}, 2)
    with pytest.raises(RuntimeError, match="receiver"):
        verify_access(pair, ["test"], stations, {"A": [[1, 2]]}, 2)
    with pytest.raises(RuntimeError, match="history"):
        verify_access(pair, ["test"], {"A": [[[0, 3]]]}, {"A": [[0, 2]]}, 2)
    with pytest.raises(ValueError, match="train"):
        NativePlanner({"score": {"assigned": {}}}, "score").choose(None, training=True)


def test_bounds_contain_every_feasible_schedule_in_tiny_environments():
    # Exhaust all placements of up to three one-tick observations. For a
    # fixed placement, a work-conserving shared server suffices for one
    # spacecraft (all images have the same final deadline).
    rng = np.random.default_rng(356)
    values = dict(a=1, b=3, c=6)
    for _ in range(15):
        slots = rng.random(26) < 0.88
        windows = {}
        for k in values:
            start = int(rng.integers(0, 18))
            windows["A", k] = start, start + int(rng.integers(1, 5))
        deadline = {k: b for (_, k), (_, b) in windows.items()}
        b = solve_bound(values, windows, {"A": compress(slots)}, deadline, 26)
        for choice in product(*[(-1, *range(a, end)) for a, end in windows.values()]):
            capture = set(choice) - {-1}
            if len(capture) != sum(t >= 0 for t in choice):
                continue
            queue = 0
            for t, available in enumerate(slots):
                if t in capture:
                    queue += 10
                elif available and queue:
                    queue -= 1
            if queue:
                continue
            assert len(capture) <= b["count"]["count"]
            realized = sum(
                (1 if t >= 0 else -0.25) * v
                for v, t in zip(values.values(), choice, strict=True)
            )
            assert realized <= b["score"]["net"] + 1e-9


def test_solver_reassessment_is_opt_in_and_never_sends_another_policy(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SAT_SIM_RL_PYTHON", sys.executable)
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    c = TestClient(app)
    url = "/learning-v5"
    assert (
        c.post(url, json={"task": "distributed", "with_solver": True}).status_code
        == 422
    )
    source = dict(
        id="d" * 32,
        task="distributed",
        seed=45,
        fleet_size=2,
        version="1.4.0",
        training=[0] * 4,
        steps=10,
        policy=dict(p4={"episodes": 4}, weights=[3]),
    )
    path = tmp_path / (source["id"] + ".json")
    path.write_text(json.dumps(source))
    route = url + "/archives/" + source["id"] + "/evaluate"
    for bad in (
        {"seed": 46},
        {"seed": 1046},
        {"seed": 4970, "samples": [4970, 4970]},
        {"seed": 5900, "comparison": "v4_dispatch"},
        {"seed": 5090, "with_solver": "true"},
    ):
        assert c.post(route, json=dict({"with_solver": True}, **bad)).status_code == 422
    observations = []

    def worker(cmd, **kwargs):
        assert cmd[4] == "0" and cmd[6] == "distributed" and "--solver" in cmd
        payload = json.loads(kwargs["input"])
        assert payload["policy"] == source["policy"]
        observations.append(payload["references"])
        result = dict(
            id="",
            task="distributed",
            seed=int(cmd[3]),
            fleet_size=2,
            version="1.4.0",
            comparison="centralized",
            pressure="normal",
            steps=10,
            training=[],
            evaluation=dict(optimization={"count": 1}),
            policy=payload["policy"],
            baseline={"baseline": True},
            learned={"student": True},
            holdouts=[],
            benchmark=dict(format=FORMAT, access={}, bound={}),
            case={"seed": int(cmd[3])},
            planner={"frames": [{}]},
            traditional={"frames": [{}]},
        )
        return SimpleNamespace(returncode=0, stdout=json.dumps(result).encode())

    monkeypatch.setattr(subprocess, "run", worker)
    spec = dict(seed=7000, samples=[7000], comparison="centralized", with_solver=True)
    first = c.post(route, json=spec).json()
    assert (
        first["policy_source"] == source["id"]
        and first["training"] == source["training"]
    )
    second = c.post(route, json=spec).json()
    assert second["id"] != first["id"] and second["solver_source"] == first["id"]
    assert observations[0] is None
    assert set(observations[1][0]) == {
        "access",
        "bound",
        "case",
        "format",
        "planner",
        "traditional",
    }
    assert c.post(route, json=dict(spec, seed=7001, samples=[7001])).status_code == 200
    assert observations[2] is None
    assert c.get(url + "/archives/" + second["id"]).json() == second
    assert json.loads(path.read_text()) == source
    other = dict(source, id="c" * 32, task="ppo", fleet_size=None)
    (tmp_path / (other["id"] + ".json")).write_text(json.dumps(other))
    assert (
        c.post(url + "/archives/" + other["id"] + "/evaluate", json=spec).status_code
        == 422
    )
    archived = set(tmp_path.glob("*.json"))
    # Wrong number of samples, even if the native process returned a success.
    rejected = c.post(route, json=dict(spec, samples=[7000, 7001]))
    assert rejected.status_code == 500 and "未归档" in rejected.json()["detail"]

    def failed(*args, **kwargs):
        return SimpleNamespace(returncode=1, stderr=b"Uncertified V5 relaxation")

    monkeypatch.setattr(subprocess, "run", failed)
    rejected = c.post(route, json=spec)
    assert rejected.status_code == 500 and "上界" in rejected.json()["detail"]
    assert set(tmp_path.glob("*.json")) == archived
    assert not c.get(url + "/progress").json()["busy"]


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_V5_FROZEN_REPLAY") or not os.getenv("SAT_SIM_RL_PYTHON"),
    reason="Requires a prior P5.2 independent evaluation and the V5 interpreter",
)
def test_solver_native_frozen_run(tmp_path):
    """No training even when run outside the regular long native test suite."""
    previous = Path(os.environ["SAT_SIM_V5_FROZEN_REPLAY"])
    ref = json.loads(previous.read_text(encoding="utf8"))
    assert ref.get("policy_source") and "initial" in ref
    (tmp_path / (ref["id"] + ".json")).write_bytes(previous.read_bytes())
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    client = TestClient(app)
    path = "/learning-v5/archives/"
    spec = dict(
        seed=ref["seed"],
        samples=[ref["seed"]],
        comparison="centralized",
        pressure=ref["pressure"],
        with_solver=True,
    )
    original = None
    for _ in range(2):
        response = client.post(path + ref["id"] + "/evaluate", json=spec)
        assert response.status_code == 200, response.text[:200]
        result = response.json()
        assert "initial" not in result
        assert result == client.get(path + result["id"]).json()
        for k in ("training", "policy", "policy_source", "case", "baseline", "learned"):
            assert result[k] == ref[k]
        assert result["benchmark"]["format"] == FORMAT
        if original is None:
            assert "solver_source" not in result
            original = result
        else:
            assert result["solver_source"] == original["id"]
            for k in ("benchmark", "traditional", "planner", "volume", "evaluation"):
                assert result.get(k) == original.get(k)
