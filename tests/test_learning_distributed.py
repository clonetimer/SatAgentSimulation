"""P5.2 checks. Only the opt-in integration test needs BSK-RL or PyTorch."""

import os
from dataclasses import replace
from itertools import product

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sat_sim.learning_api import learning_router
from sat_sim.learning_protocol import (
    AVAILABLE,
    CAN_FINISH,
    LAST,
    PAYLOAD,
    Intent,
    Report,
    Round,
    Schedule,
    bit,
    intent,
    report,
)
from sat_sim.learning_reserve import PassBudget


def limits():
    return PassBudget(
        windows=[[0, 10], [20, 30]],
        battery_wh=80,
        rate_mbit_s=16,
        packet_mbit=4,
        image_mbit=160,
        transmit_w=50,
        observe_w=40,
        charge_w=70,
        shadow=(0, 0),
    )


def test_status_is_bounded_and_excludes_private_state():
    values = {"T1": 6, "T2": 1, "T24": 3}
    frame = dict(
        seconds=0,
        storage_mbit=144,
        buffers={"T1": 144, "T2": 0, "T24": 0},
        target="T24",
        captured=["T1"],
        soc=0.42,
        opportunities=[dict(id="T24", opens_in_s=-3, closes_in_s=80, angle_rad=0.0)],
    )
    forecast = dict(at_s=0, remaining_mbit=320, pass_s=10, reason="last_pass")
    message = report(frame, forecast, limits(), True, values)
    assert len(message) == 16
    decoded = Report.decode(message)
    assert decoded == Report(
        bit("T1"), bit("T24"), 36, 1, 36, 10, AVAILABLE | LAST | CAN_FINISH, 24
    )
    assert (
        report(
            dict(frame, soc=0.77, observation={"axis": [3, 2, 1]}, reward=400),
            dict(forecast, proposal=15, available_wh=52),
            limits(),
            True,
            values,
        )
        == message
    )
    candidate = dict(index=2, target="T24", ready_s=20)
    raw = intent(2, dict(forecast, candidates=[candidate]))
    assert Intent.decode(raw) == Intent(24, 20)
    assert len(raw) == 3 and PAYLOAD == 19
    assert Intent.decode(intent(1, forecast)) == Intent(255, 0)
    assert Intent.decode(intent(0, forecast)) == Intent(0, 0)


def test_replicated_token_breaks_ties_and_respects_last_pass():
    plans = {n: Schedule.upload(limits()) for n in "ABC"}
    values = {"T1": 1, "T2": 6, "T3": 6}
    messages = {
        n: Report(
            bit(f"T{i}"), 0, 40, i, 40, 10, AVAILABLE | LAST | CAN_FINISH, 0
        ).encode()
        for i, n in enumerate("ABC", 1)
    }
    r = Round(0, 0, plans, values, messages)
    assert r.radio == r.must == "B"
    assert Round(0, 2, plans, values, messages).radio == "C"
    inverse = Round(
        0, 0, dict(reversed(plans.items())), values, dict(reversed(messages.items()))
    )
    assert inverse.order == r.order
    assert r.remaining == 320 and r.queued == 480
    assert r.allowed("B", {}, dict(candidates=[]), True)[0] == [1]
    with pytest.raises(ValueError):
        r.allowed("C", {}, dict(candidates=[]), True)
    assert r.order == ["B", "A", "C"]
    assert r.allowed("A", {"B": Intent(255, 0).encode()}, dict(candidates=[]), True)[
        0
    ] == [0]


def test_disjoint_public_calendar_and_serial_claim_filters():
    plan = Schedule.upload(limits())
    plans = {"A": plan, "B": plan, "C": replace(plan, windows=((40, 50),))}
    values = {"T1": 6, "T2": 1, "T3": 3, "T4": 6, "T5": 1}
    empty = Report(0, 31, 0, 0, 0, 10, 0, 0)
    messages = {n: empty.encode() for n in plans}
    messages["B"] = empty._replace(captured=bit("T1")).encode()
    exchange = Round(0, 0, plans, values, messages)
    assert exchange.remaining == 480 and exchange.demand == 640
    assert exchange.reserve == 160
    forecast = dict(
        queued_mbit=0,
        candidates=[
            dict(index=i + 1, target=f"T{i}", ready_s=delay, capacity_mbit=qty)
            for i, (delay, qty) in enumerate(
                [(0, 320), (0, 320), (0, 120), (20, 160), (0, 320)], 1
            )
        ],
    )
    indices, blocked, service = exchange.allowed(
        "B", {"A": Intent(2, 20).encode()}, forecast, False
    )
    assert indices == [0, 5, 6] and blocked == {
        "2": "captured",
        "3": "claimed",
        "4": "local_capacity",
    }
    assert service["queued_mbit"] == 160
    # Overlapping ground bookings cannot be sold twice after two simultaneous slews.
    late = {"A": Intent(2, 20).encode(), "B": Intent(4, 20).encode()}
    indices, blocked, _ = exchange.allowed("C", late, forecast, False)
    assert indices == [0] and blocked["6"] == "shared_capacity"


def test_no_collision_or_double_grant_under_all_three_local_choices():
    plans = {n: Schedule.upload(limits()) for n in "ABC"}
    values = {"T1": 6, "T2": 1, "T3": 3}
    empty = Report(0, 7, 0, 0, 0, 10, 0, 0).encode()
    forecast = dict(
        at_s=0,
        queued_mbit=0,
        candidates=[
            dict(index=i + 1, target=f"T{i}", ready_s=0, capacity_mbit=320)
            for i in range(1, 4)
        ],
    )
    for tick in range(3):
        r = Round(0, tick, plans, values, dict.fromkeys(plans, empty))
        assert r.order[0] == "ABC"[tick]
        for desired in product([0, 2, 3, 4], repeat=3):
            earlier = {}
            for name, index in zip(r.order, desired, strict=True):
                allowed, _, _ = r.allowed(name, earlier, forecast, False)
                earlier[name] = intent(index if index in allowed else 0, forecast)
            actions = [Intent.decode(p).action for p in earlier.values()]
            chosen = [k for k in actions if k]
            assert len(set(chosen)) == len(chosen) <= 2


def test_distributed_api_guards(tmp_path, monkeypatch):
    monkeypatch.delenv("SAT_SIM_RL_PYTHON", raising=False)
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    client = TestClient(app)
    for invalid in (
        {"task": "cooperative", "fleet_size": 2},
        {"task": "distributed", "resource_course": True},
        {"task": "distributed", "feedback_course": True},
        {"task": "distributed", "fleet_size": 1},
        {"task": "distributed", "fleet_size": 5},
        {"task": "distributed", "episodes": 1000},
    ):
        assert client.post("/learning-v5", json=invalid).status_code == 422
    for size in (2, 3, 4):
        assert (
            client.post(
                "/learning-v5",
                json=dict(task="distributed", fleet_size=size, episodes=300),
            ).status_code
            == 503
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="opt-in native BSK-RL")
def test_distributed_native_archive(tmp_path):
    import subprocess

    if subprocess.run(
        [
            os.environ["SAT_SIM_RL_PYTHON"],
            "-I",
            "-c",
            "import importlib.util as u; exit(u.find_spec('sb3_contrib') is None)",
        ]
    ).returncode:
        pytest.skip("P5.2 requires sb3-contrib")
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    c = TestClient(app)
    url = "/learning-v5"
    response = c.post(
        url, json=dict(task="distributed", episodes=4, steps=10, fleet_size=3, seed=42)
    )
    assert response.status_code == 200, response.text[:180]
    trained = response.json()
    assert trained["mission"]["framework"]["agents"] == ["A", "B", "C"]
    assert trained["mission"]["framework"]["communication"] == "NoCommunication"
    assert trained["policy"]["weights"] != trained["policy"]["initial_weights"]
    assert trained["policy"]["central"]["source"] is None
    assert trained["policy"]["format"] == "v5-distributed-1"
    assert c.get(url + "/archives").json()[0]["fleet_size"] == 3
    endpoint = url + "/archives/" + trained["id"] + "/evaluate"
    for invalid in [
        dict(seed=43),
        dict(seed=1043),
        dict(seed=3160, comparison="v4_dispatch"),
    ]:
        assert c.post(endpoint, json=invalid).status_code == 422
    spec = dict(
        seed=31000, samples=[31000, 31031], pressure="heavy", comparison="centralized"
    )
    result = c.post(endpoint, json=spec)
    assert result.status_code == 200, result.text[:100]
    data = result.json()
    assert data == c.get(url + "/archives/" + data["id"]).json()
    assert (
        data["policy"] == trained["policy"] and data["training"] == trained["training"]
    )
    assert data["policy_source"] == trained["id"]
    for sample in (data, *data["holdouts"]):
        for branch in ("initial", "baseline", "learned"):
            run = sample[branch]
            assert run["frames"][-1]["seconds"] == 600
            assert run["score"] == pytest.approx(run["credit"]["total"])
            assert run["duplicate_images"] == 0
            for n, member in run["members"].items():
                assert (
                    member["frames"][0] == sample["baseline"]["members"][n]["frames"][0]
                )
            for i, frame in enumerate(run["frames"][1:], 1):
                local = [m["frames"][i] for m in run["members"].values()]
                assert sum(f["action"] == 2 for f in local) <= 1
                assert all(f["seconds"] == frame["seconds"] for f in local)
                if branch != "baseline":
                    assert frame["decision"]["payload_bytes"] == 57
                    for f in local:
                        d = f["decision"]
                        assert len(bytes.fromhex(d["intent_hex"])) == 3
                        assert len(bytes.fromhex(d["status_hex"])) == 16
                        assert d["index"] in d["options"]
