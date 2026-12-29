"""V5 is optional and must not force the workbench to import BSK-RL."""

import json
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sat_sim.learning_api import learning_router


def client(root):
    app = FastAPI()
    app.include_router(learning_router(root))
    return TestClient(app)


def test_disabled_and_limits(tmp_path, monkeypatch):
    monkeypatch.delenv("SAT_SIM_RL_PYTHON", raising=False)
    api = client(tmp_path)
    assert api.get("/learning-v5").json() == {"enabled": False, "latest": None}
    assert api.post("/learning-v5", json={}).status_code == 503
    for spec in [
        {"seed": -1},
        {"steps": 999},
        {"task": "unknown"},
        {"episodes": 10},
        {"task": "joint", "episodes": 300},
        {"task": "ppo", "episodes": 500},
        {"task": "cooperative", "episodes": 300},
        {"task": "cooperative", "episodes": 1000, "feedback_course": True},
        {"task": "cooperative", "resource_course": True, "feedback_course": True},
        {"task": "dynamic", "feedback_course": True},
        {"python": "override"},
    ]:
        assert api.post("/learning-v5", json=spec).status_code == 422
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="Requires isolated BSK-RL"
)
def test_matched_archive(tmp_path):
    api = client(tmp_path)
    result = api.post("/learning-v5", json={"seed": 42})
    assert result.status_code == 200
    data = result.json()
    assert data == api.get("/learning-v5").json()["latest"]
    assert len(data["training"]) == 4
    assert data["baseline"]["frames"][0] == data["learned"]["frames"][0]
    for strategy in ["baseline", "learned"]:
        record = data[strategy]
        frames = record["frames"]
        assert [f["seconds"] for f in frames] == list(range(0, 601, 60))
        assert sum(f["reward"] for f in frames) == record["score"]
        assert all(f["action"] in (0, 1) for f in frames[1:])
        assert all(0 <= f["soc"] <= 1 and 0 <= f["angle"] <= 180 for f in frames)

    replay_path = "/learning-v5/archives/" + data["id"]
    for start in [43, 12]:
        # Either the first seed or a later evaluation seed intersects 43..46.
        assert (
            api.post(replay_path + "/evaluate", json={"seed": start}).status_code == 422
        )
    repeat = api.post(replay_path + "/evaluate", json={"seed": 42}).json()
    assert repeat["id"] != data["id"]
    assert repeat["policy_source"] == data["id"]
    for field in (
        "evaluation",
        "training",
        "policy",
        "baseline",
        "learned",
        "holdouts",
    ):
        assert data[field] == repeat[field]
    assert api.get(replay_path).json() == data

    pairs = [data, *data["holdouts"]]
    assert len(pairs) == data["evaluation"]["count"] == 10
    assert [p["seed"] for p in pairs] == [42, *range(73, 82)]
    gains = []
    for pair in pairs:
        assert pair["baseline"]["frames"][0] == pair["learned"]["frames"][0]
        gains.append(pair["learned"]["score"] - pair["baseline"]["score"])
    summary = data["evaluation"]
    assert summary["mean_gain"] == pytest.approx(sum(gains) / len(gains))
    assert summary["wins"] == sum(v > 1e-9 for v in gains)
    assert summary["losses"] == sum(v < -1e-9 for v in gains)
    assert summary["ties"] == sum(abs(v) <= 1e-9 for v in gains)


def test_archive_without_training_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("SAT_SIM_RL_PYTHON", raising=False)
    api = client(tmp_path)
    # Legacy pointing evaluations have no task discriminator.
    record = {"id": "a" * 32, "training": [1.0, 2.0], "seed": 42, "steps": 10}
    (tmp_path / (record["id"] + ".json")).write_text(json.dumps(record))
    (tmp_path / "in_progress.tmp").write_text("{")
    history = api.get("/learning-v5/archives").json()
    assert len(history) == 1
    assert history[0]["task"] == "pointing"
    assert history[0]["episodes"] == 2
    assert api.get("/learning-v5").json()["latest"] == record
    assert api.get("/learning-v5?include_latest=false").json() == {
        "enabled": False,
        "latest": None,
    }
    download = api.get("/learning-v5/archives/" + record["id"])
    assert download.headers["content-type"] == "application/json"
    assert download.content == (tmp_path / (record["id"] + ".json")).read_bytes()
    assert download.json() == record
    assert api.get("/learning-v5/archives/" + "b" * 32).status_code == 404
    assert api.get("/learning-v5/archives/not-an-id").status_code == 404
    path = "/learning-v5/archives/" + record["id"] + "/evaluate"
    assert api.post(path, json={"seed": 10}).status_code == 422
    assert api.post(path, json={"seed": 12, "policy": {}}).status_code == 422


def test_archive_listing_reuses_only_unchanged_files(tmp_path, monkeypatch):
    key = "c" * 32
    path = tmp_path / (key + ".json")
    record = {"id": key, "training": [1.0], "seed": 42, "steps": 10}
    path.write_text(json.dumps(record))
    url = "/learning-v5/archives"
    expected = client(tmp_path).get(url).json()
    assert len(expected) == 1
    index = tmp_path / ".v5-list-v1.cache"
    assert index.is_file()
    reads = []
    read = type(path).read_text

    def count_reads(file, *args, **kwargs):
        if file == path:
            reads.append(file)
        return read(file, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", count_reads)
    # A new router has an empty in-memory cache.
    api = client(tmp_path)
    assert api.get(url).json() == expected and not reads
    path.write_text(json.dumps(dict(record, seed=12345)))
    assert api.get(url).json()[0]["seed"] == 12345 and reads == [path]
    index.write_text("{")
    assert client(tmp_path).get(url).json()[0]["seed"] == 12345
    assert reads == [path, path]
    path.unlink()
    assert api.get(url).json() == []
    assert api.get(url + "/" + key).status_code == 404


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="Requires isolated BSK-RL"
)
def test_survey_telemetry_and_scoring(tmp_path):
    api = client(tmp_path)
    response = api.post(
        "/learning-v5", json={"task": "survey", "steps": 60, "seed": 42}
    )
    assert response.status_code == 200
    data = response.json()
    assert data == api.get("/learning-v5/archives/" + data["id"]).json()
    assert (
        data["task"] == api.get("/learning-v5/archives").json()[0]["task"] == "survey"
    )
    assert len(data["mission"]["stations"]) == 3
    assert data["policy"] and all(
        len(values) == 3 for values in data["policy"].values()
    )
    pairs = [data, *data["holdouts"]]
    assert [p["seed"] for p in pairs] == [42, *range(73, 82)]
    for pair in pairs:
        assert pair["baseline"]["frames"][0] == pair["learned"]["frames"][0]
    for key in ("baseline", "learned"):
        contacts = set()
        totals = []
        histories = [p[key]["frames"] for p in pairs]
        for pair, frames in zip(pairs, histories, strict=True):
            assert frames[0]["storage_mbit"] == 0
            assert sum(f["reward"] for f in frames) == pytest.approx(pair[key]["score"])
            delivered = stored = 0.0
            for before, f in zip(frames, frames[1:], strict=False):
                contacts.update(f["visible"])
                assert before["seconds"] < f["seconds"] <= before["seconds"] + 60
                assert f["action"] in (0, 1, 2)
                if before["soc"] < 0.35:
                    assert f["action"] == 0
                if f["action"] == 2:
                    assert before["visible"] and before["storage_mbit"] > 0
                assert not f["collected_mbit"] or f["action"] == 1
                assert not f["downlinked_mbit"] or f["action"] == 2
                assert 0 <= f["storage_mbit"] <= 2400
                assert 0 <= f["collected_mbit"] <= 240
                assert 0 <= f["downlinked_mbit"] <= 960
                delivered += f["downlinked_mbit"]
                stored += f["collected_mbit"]
                assert f["total_downlinked_mbit"] == delivered
                assert f["storage_mbit"] == stored - delivered
                assert f["reward"] == pytest.approx(sum(f["reward_terms"].values()))
                assert f["reward_terms"]["delivery"] == pytest.approx(
                    f["downlinked_mbit"] / 240
                )
                assert f["reward_terms"]["low_soc"] == pytest.approx(
                    -10 * max(0, 0.35 - f["soc"])
                )
            totals.append(delivered)
        assert contacts == {1, 2, 3}
        assert sum(totals) > 0
        assert data["evaluation"][key]["mean_downlinked_mbit"] == pytest.approx(
            sum(totals) / len(pairs)
        )
        assert data["evaluation"][key]["minimum_soc"] == min(
            f["soc"] for h in histories for f in h
        )


def check_target_record(data):
    dynamic = data["task"] == "dynamic"
    pairs = [data, *data["holdouts"]]
    assert len(pairs) == data["evaluation"]["count"]
    if not dynamic:
        assert len(pairs) == 10
    for pair in pairs:
        assert pair["baseline"]["frames"][0] == pair["learned"]["frames"][0]
    branches = ["baseline", "learned"]
    branches.extend(k for k in ("p1", "p2", "p3", "reserved") if k in data)
    for key in branches:
        scores = []
        sent = []
        rates = []
        urgent = []
        soc = []
        for pair in pairs:
            targets = pair["case"]["targets"] if dynamic else data["mission"]["targets"]
            jobs = {t["id"]: t for t in targets}
            high = {k for k, t in jobs.items() if t["priority"] == 3}
            record = pair[key]
            frames = record["frames"]
            if dynamic:
                check_dynamic_path(pair, key, jobs, data["steps"] * 60)
            assert record["image_score"] == sum(
                jobs[k]["value"] for k in frames[-1]["captured"]
            )
            for frame in frames:
                state = frame["observation"]
                assert state["r_BN_N"] == frame["position"]
                assert state["battery_charge_fraction"] == frame["soc"]
                assert state["storage_level"] == frame["storage_mbit"] * 1e6
                assert [i for i, v in enumerate(state["access"], 1) if v] == frame[
                    "visible"
                ]
            captured = set()
            complete = set()
            total = reward = 0
            soc.extend(f["soc"] for f in frames)
            for prev, f in zip(frames, frames[1:], strict=False):
                assert f["image_reward"] == sum(
                    jobs[k]["value"] for k in set(f["captured"]) - captured
                )
                assert sum(f["buffers"].values()) == f["storage_mbit"]
                assert 0 <= f["soc"] <= 1
                duration = f["seconds"] - prev["seconds"]
                if not dynamic or key == "baseline":
                    assert duration == 60
                if prev["soc"] < 0.35:
                    assert f["action"] == 0
                if f["target"]:
                    t = jobs[f["target"]]
                    assert (
                        f["action"] == 1
                        and t["start_s"] <= prev["seconds"] < t["end_s"]
                    )
                if "p2" in pair and key == "learned":
                    decision = f["decision"]
                    idx = decision["index"]
                    probs = decision["probabilities"]
                    enabled = prev["soc"] >= 0.35
                    valid = [
                        True,
                        enabled and bool(prev["visible"]) and prev["storage_mbit"] > 0,
                    ]
                    valid.extend(
                        enabled
                        and t["start_s"] <= prev["seconds"] < t["end_s"]
                        and name not in captured
                        and prev["storage_mbit"] + 160 <= 2400
                        for name, t in jobs.items()
                    )
                    assert valid == decision["valid"]
                    assert sum(probs) == pytest.approx(1)
                    assert all(
                        p >= 0 and (ok or p == 0)
                        for p, ok in zip(probs, valid, strict=True)
                    )
                    assert idx == probs.index(max(probs))
                    assert data["mission"]["ppo_actions"][idx] == (
                        f["target"] or {0: "charge", 2: "downlink"}[f["action"]]
                    )
                if "p1" in pair or "p2" in pair or dynamic:
                    assert frames[0] == pair["baseline"]["frames"][0]
                    assert (
                        len(f["mrp_norm"])
                        == len(f["wheel_w"])
                        == (duration if f["target"] else 0)
                    )
                    moving = [
                        w
                        for err, w in zip(f["mrp_norm"], f["wheel_w"], strict=True)
                        if err > f["mrp_limit"]
                    ]
                    assert len(moving) == f["slew_s"]
                    assert sum(moving) / 3600 == pytest.approx(f["slew_wh"])
                    if (
                        not dynamic
                        and key == ("p2" if "p2" in pair else "learned")
                        and f["target"]
                    ):
                        choice = max(f["candidates"], key=lambda c: c["score"])
                        assert choice["id"] == f["target"]
                        assert choice["window_s"] == t["end_s"] - prev["seconds"]
                gain = tx = rx = 0
                for name, t in jobs.items():
                    change = f["buffers"][name] - prev["buffers"][name]
                    if change > 0:
                        assert (
                            name == f["target"]
                            and name not in captured
                            and change == 160
                        )
                        captured.add(name)
                        rx += change
                    if change < 0:
                        assert f["action"] == 2 and prev["visible"] and name in captured
                        tx -= change
                        if not f["buffers"][name]:
                            assert name not in complete
                            complete.add(name)
                            gain += t["value"]
                    if (
                        prev["seconds"] < t["end_s"] <= f["seconds"]
                        and name not in captured
                    ):
                        gain -= t["value"] * 0.25
                    if f is frames[-1] and f["buffers"][name]:
                        gain -= t["value"] * 0.1
                total += tx
                assert f["collected_mbit"] == rx and f["downlinked_mbit"] == tx
                assert f["total_downlinked_mbit"] == total
                assert (
                    set(f["completed"]) == complete and set(f["captured"]) == captured
                )
                gain -= 10 * max(0, 0.35 - f["soc"]) + 0.25 * (
                    f["action"] == 2 and not tx
                )
                assert f["reward"] == pytest.approx(gain)
                assert sum(f["reward_terms"].values()) == pytest.approx(gain)
                reward += gain
            if key in ("learned", "reserved") and data["mission"].get("pretraining"):
                # Rebuild the transfer of training credit from physical buffer deltas.
                credits = [f["reward"] for f in frames]
                for name in complete:
                    attempts = [i for i, f in enumerate(frames) if f["target"] == name]
                    paid = next(
                        i
                        for i in range(1, len(frames))
                        if frames[i - 1]["buffers"][name]
                        and not frames[i]["buffers"][name]
                    )
                    assert max(attempts) < paid
                    share = jobs[name]["value"] * 0.5
                    credits[paid] -= share
                    for i in attempts:
                        credits[i] += share / len(attempts)
                assert [f["training_credit"] for f in frames[1:]] == pytest.approx(
                    credits[1:]
                )
                assert sum(credits) == pytest.approx(reward)
            assert record["score"] == pytest.approx(reward)
            scores.append(reward)
            sent.append(total)
            rates.append(len(complete) / len(jobs))
            urgent.append(len(complete & high) / len(high))
        metrics = data["evaluation"][key]
        if "p1" in data or "p2" in data or dynamic:
            for name in ("slew_s", "slew_wh"):
                assert metrics[name] == pytest.approx(
                    sum(f[name] for pair in pairs for f in pair[key]["frames"][1:])
                    / len(pairs)
                )
        for name, values in dict(
            score=scores,
            mean_downlinked_mbit=sent,
            completion=rates,
            high_completion=urgent,
        ).items():
            assert metrics[name] == pytest.approx(sum(values) / len(pairs))
        assert metrics["minimum_soc"] == min(soc)
        if dynamic:
            assert metrics["end_soc"] == pytest.approx(
                sum(pair[key]["frames"][-1]["soc"] for pair in pairs) / len(pairs)
            )


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="Requires isolated BSK-RL"
)
@pytest.mark.parametrize("task", ["targets", "joint"])
def test_target_windows_and_frozen_policy(tmp_path, task):
    api = client(tmp_path)
    data = api.post("/learning-v5", json={"task": task, "steps": 30}).json()
    assert data["mission"]["framework"]["action"] == "Image"
    assert data["mission"]["framework"]["satellite"] == "ImagingSatellite"
    check_target_record(data)
    frozen = api.post(
        "/learning-v5/archives/" + data["id"] + "/evaluate", json={"seed": 7500}
    ).json()
    assert frozen["policy"] == data["policy"]
    assert frozen["mission"] == data["mission"]
    check_target_record(frozen)


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="Requires isolated BSK-RL"
)
def test_ppo_archive_and_frozen_evaluation(tmp_path):
    import subprocess

    python = os.environ["SAT_SIM_RL_PYTHON"]
    if subprocess.run(
        [
            python,
            "-I",
            "-c",
            "import importlib.util as u; exit(u.find_spec('sb3_contrib') is None)",
        ]
    ).returncode:
        pytest.skip("P3 requires sb3-contrib")
    api = client(tmp_path)
    response = api.post(
        "/learning-v5", json={"task": "ppo", "steps": 10, "episodes": 4}
    )
    assert response.status_code == 200, response.text[:200]
    data = response.json()
    assert data["mission"]["algorithm"] == "MaskablePPO"
    assert len(data["training"]) == 4
    assert len(data["policy"]["ppo"]["weights"]["action_net.bias"]) == 6
    check_target_record(data)
    path = "/learning-v5/archives/" + data["id"]
    assert api.get(path).json() == data
    assert api.post(path + "/evaluate", json={"seed": 43}).status_code == 422
    replay = api.post(path + "/evaluate", json={"seed": 42}).json()
    assert replay["policy_source"] == data["id"]
    for key in (
        "policy",
        "training",
        "mission",
        "evaluation",
        "baseline",
        "p2",
        "learned",
        "holdouts",
    ):
        assert replay[key] == data[key]


def test_packaged_v5_keeps_support_data_local_to_the_worker(tmp_path, monkeypatch):
    import subprocess

    runtime = tmp_path / "v5"
    runtime.mkdir()
    python = runtime / "python.exe"
    python.touch()
    (runtime / "SUPPORT-DATA.json").write_text("{}")
    monkeypatch.setenv("BSK_SUPPORT_DATA_CACHE", "main-cache")
    monkeypatch.setenv("SAT_SIM_RL_PYTHON", str(python))

    def worker(args, **kwargs):
        assert args[:2] == [str(python), "-I"]
        assert kwargs["env"]["BSK_SUPPORT_DATA_CACHE"] == str(runtime.resolve())
        assert os.environ["BSK_SUPPORT_DATA_CACHE"] == "main-cache"
        result = dict(seed=42, task="pointing", steps=10, training=[1] * 4)
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode())

    monkeypatch.setattr(subprocess, "run", worker)
    response = client(tmp_path / "state").post("/learning-v5", json={})
    assert response.status_code == 200
    assert os.environ["BSK_SUPPORT_DATA_CACHE"] == "main-cache"


def test_ppo_checkpoint_isolation(tmp_path, monkeypatch):
    import subprocess
    import sys

    monkeypatch.setenv("SAT_SIM_RL_PYTHON", sys.executable)
    api = client(tmp_path)

    def fake_worker(args, **kwargs):
        assert args[-2:] == ["30", "ppo"]
        assert kwargs["timeout"] >= 600
        assert api.get("/learning-v5/progress").json()["busy"]
        base = dict(seed=42, task="ppo", steps=30)
        payload = dict(
            base,
            training=[1] * 1000,
            policy={"key": 2},
            checkpoint=dict(base, training=[1] * 300, policy={"key": 1}),
        )
        return subprocess.CompletedProcess(args, 0, json.dumps(payload).encode())

    monkeypatch.setattr(subprocess, "run", fake_worker)
    result = api.post(
        "/learning-v5", json=dict(task="ppo", episodes=1000, steps=30)
    ).json()
    assert not api.get("/learning-v5/progress").json()["busy"]
    checkpoint = api.get("/learning-v5/archives/" + result["checkpoint_id"]).json()
    assert checkpoint["training_seed"] == result["training_seed"] == 42
    assert checkpoint["training"] == result["training"][:300]
    assert checkpoint["policy"] != result["policy"]
    for record in [checkpoint, result]:
        path = "/learning-v5/archives/" + record["id"] + "/evaluate"
        for n in [42 + len(record["training"]), 42 - 30]:
            assert api.post(path, json={"seed": n}).status_code == 422


def test_credit_only_follows_fully_delivered_partitions():
    from sat_sim.learning_target import assign_credit

    targets = [dict(id="A", value=6), dict(id="B", value=1)]
    frames = [
        dict(target=None, completed=[], reward=0),
        dict(target="A", completed=[], reward=0),
        dict(target="A", completed=[], reward=-0.1),
        dict(target="B", completed=[], reward=0),
        dict(
            target=None, completed=[], reward=0, action=2, buffers={"A": 80, "B": 160}
        ),
        dict(
            target=None, completed=["A"], reward=6, action=2, buffers={"A": 0, "B": 160}
        ),
        dict(target=None, completed=["A"], reward=-0.1),
    ]
    before = [f["reward"] for f in frames]
    credits = assign_credit(frames, targets)
    assert credits == pytest.approx([1.5, 1.4, 0, 0, 3, -0.1])
    assert before == [f["reward"] for f in frames]
    assert sum(credits) == pytest.approx(sum(before))
    frames[5]["buffers"]["A"] = 80
    with pytest.raises(ValueError):
        assign_credit(frames, targets)


def check_dynamic_path(pair, key, jobs, limit):
    """Reconstruct event clocks, eligibility and buffer changes from raw frames."""
    import math

    case = pair["case"]
    assert case["seed"] == pair["seed"] and case["level"] == 3
    assert 605 <= case["orbit"]["altitude_km"] <= 680
    assert 61 <= case["orbit"]["inclination_deg"] <= 69
    frames = pair[key]["frames"]
    assert frames[0] == pair["baseline"]["frames"][0]
    assert frames[0]["soc"] == pytest.approx(case["initial_soc"])
    assert frames[-1]["seconds"] == limit and not pair[key]["terminated"]
    for t in jobs.values():
        assert [math.ceil(x) for x in t["access_s"]] == [t["start_s"], t["end_s"]]
        if t["city"]:
            assert sum(map(ord, t["city"])) % 3 == 0
    for prev, f in zip(frames, frames[1:]):
        now = prev["seconds"]
        dt = f["duration_s"]
        assert 0 < dt <= 60 and f["seconds"] == now + dt
        assert f["storage_start_s"] == now + 1
        raw = f["storage_samples_mbit"]
        assert len(raw) == dt and raw[-1] == f["storage_mbit"]
        if f["collected_mbit"]:
            assert f["target"] and f["collected_mbit"] == 160
            capture = next(
                now + i for i, x in enumerate(raw, 1) if x > prev["storage_mbit"]
            )
            assert capture == f["capture_s"] <= jobs[f["target"]]["end_s"]
            if key != "baseline":
                assert capture == f["seconds"]
        else:
            assert "capture_s" not in f
        if f["event"] == "open":
            assert f["action"] == 0 and any(
                j["start_s"] == f["seconds"] for j in jobs.values()
            )
        elif f["event"] == "close":
            assert f["target"] and jobs[f["target"]]["end_s"] == f["seconds"]
        elif f["event"] == "empty":
            assert f["action"] == 2 and not raw[-1] and prev["storage_mbit"]
        elif f["event"] == "capture":
            assert f["collected_mbit"] == 160
        elif f["event"] == "end":
            assert f is frames[-1]
        else:
            assert f["event"] == "interval" and dt == 60
        ordered = sorted(
            (
                j
                for j in jobs.values()
                if j["id"] not in prev["captured"] and j["end_s"] > now
            ),
            key=lambda j: j["access_s"][1],
        )
        opp = prev["opportunities"]
        # Equal deadlines near the horizon can have either insertion order.
        assert {o["id"] for o in opp} == {j["id"] for j in ordered}
        assert [o["closes_in_s"] for o in opp] == pytest.approx(
            [j["access_s"][1] - now for j in ordered]
        )
        for o in opp:
            j = jobs[o["id"]]
            assert o["opens_in_s"] == pytest.approx(j["access_s"][0] - now)
            assert o["value"] == j["value"] and 0 <= o["angle_rad"] <= math.pi
        slots = [o["id"] for o in opp] if key in ("learned", "reserved") else list(jobs)
        ok = prev["soc"] >= 0.35
        mask = [True, ok and bool(prev["visible"]) and bool(prev["storage_mbit"])]
        mask.extend(
            ok
            and j not in prev["captured"]
            and jobs[j]["start_s"] <= now < jobs[j]["end_s"]
            and prev["storage_mbit"] + 160 <= 2400
            for j in slots
        )
        mask.extend([False] * (len(jobs) - len(slots)))
        decision = f["decision"]
        assert decision["valid"] == mask
        probs = decision["probabilities"]
        assert sum(probs) == pytest.approx(1)
        assert all(
            p >= 0 and (valid or not p) for valid, p in zip(mask, probs, strict=True)
        )
        proposal = probs.index(max(probs))
        i = decision["index"]
        assert mask[i]
        if key == "reserved":
            plan = decision["forecast"]
            assert proposal == plan["proposal"]
            if proposal != i:
                assert plan["reason"] not in ("policy", "low_soc")
            assert plan["at_s"] == now
            budget = pair["pass_budget"]
            assert budget["rate_mbit_s"] == 16 and budget["battery_wh"] == 80
            assert budget["transmit_w"] == pytest.approx(22 + 15 + 3 * 0.4)
            assert plan["available_wh"] == pytest.approx((prev["soc"] - 0.35) * 80)
            periods = budget["windows"]
            assert all(0 <= a < b <= limit for a, b in periods)
            assert all(
                first[1] < second[0] for first, second in zip(periods, periods[1:])
            )

            def capacity(after):
                return 16 * sum(max(b - max(after, a), 0) for a, b in periods)

            assert plan["remaining_mbit"] == capacity(now)
            assert plan["pass_s"] == sum(b - now for a, b in periods if a <= now < b)
            pending = sum(prev["buffers"].values())
            assert pending == plan["queued_mbit"]
            assert plan["reserve_wh"] == pytest.approx(
                math.ceil(pending / 16) * 38.2 / 3600
            )
            assert plan["queued_value"] == sum(
                t["value"] for k, t in jobs.items() if prev["buffers"][k]
            )
            assert [c["index"] for c in plan["candidates"]] == [
                j for j in range(2, len(mask)) if mask[j]
            ]
            for c in plan["candidates"]:
                assert c["target"] == slots[c["index"] - 2]
                assert c["reserve_wh"] == pytest.approx(
                    math.ceil((pending + 160) / 16) * 38.2 / 3600
                )
                assert c["capacity_mbit"] == capacity(c["ready_s"])
                cost = sum(
                    o["value"]
                    for o in opp
                    if o["id"] != c["target"] and o["closes_in_s"] <= c["duration_s"]
                )
                if c["capacity_mbit"] < pending:
                    cost += plan["queued_value"]
                assert c["opportunity_cost"] == cost
        else:
            assert proposal == i and "forecast" not in decision
        assert f["action"] == ((0, 2)[i] if i < 2 else 1)
        assert f["target"] == (slots[i - 2] if i >= 2 else None)


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="Requires isolated BSK-RL"
)
def test_dynamic_course_and_unseen_orbits(tmp_path):
    import subprocess

    python = os.environ["SAT_SIM_RL_PYTHON"]
    if subprocess.run(
        [
            python,
            "-I",
            "-c",
            "import importlib.util as u; exit(u.find_spec('sb3_contrib') is None)",
        ]
    ).returncode:
        pytest.skip("P4 requires sb3-contrib")
    api = client(tmp_path)
    response = api.post(
        "/learning-v5", json={"task": "dynamic", "steps": 10, "episodes": 4}
    )
    assert response.status_code == 200, response.text[:200]
    data = response.json()
    assert data["policy"]["curriculum"]["levels"] == [0, 1, 1, 2]
    assert data["policy"]["reference"]["episodes"] == 4
    check_target_record(data)
    path = "/learning-v5/archives/" + data["id"]
    assert api.get(path).json() == data
    for seed in (42, 44, 1043):
        assert api.post(path + "/evaluate", json={"seed": seed}).status_code == 422
    replay = api.post(path + "/evaluate", json={"seed": 34000}).json()
    assert replay["policy_source"] == data["id"]
    assert replay["policy"] == data["policy"] and replay["training"] == data["training"]
    assert replay["case"] != data["case"]
    pairs = [replay, *replay["holdouts"]]
    assert {p["case"]["distribution"] for p in pairs} == {"city", "clustered"}
    assert any(
        f["event"] == "capture" and f["duration_s"] < 60
        for p in pairs
        for f in p["learned"]["frames"][1:]
    )
    check_target_record(replay)
    assert "reserved" in replay and len(pairs) == 10
    for samples in [
        [34000, 34000],
        [34001],
        [34000, 43],
        [34000, 1043],
        [34000, True],
        [34000] * 11,
    ]:
        assert (
            api.post(
                path + "/evaluate", json=dict(seed=34000, samples=samples)
            ).status_code
            == 422
        )
    seeds = [34000, 44031]
    selected = api.post(
        path + "/evaluate", json=dict(seed=seeds[0], samples=seeds)
    ).json()
    assert [selected["seed"], selected["holdouts"][0]["seed"]] == seeds
    assert selected["policy"] == data["policy"]
    for key in ("case", "p3", "baseline", "learned", "reserved", "pass_budget"):
        assert selected[key] == replay[key]
    check_target_record(selected)


def test_pass_capacity_and_shadow():
    from sat_sim.learning_reserve import contact_union, PassBudget

    windows = contact_union([(40, 105), (6.5, 29.9), (0, 10), (35, 43), (98, 113)], 100)
    assert windows == [[0, 29], [35, 100]]
    model = PassBudget(windows, 80, 16, 4, 160, 38.2, 68.2, 36, (130, 210))
    assert model.capacity(9) == (20 + 65) * 16
    assert model.capacity(31) == 65 * 16
    assert model.capacity(100) == 0
    assert model.tx_wh(164) == pytest.approx(11 * 38.2 / 3600)
    assert model.ready_at(0, 0) == 0
    assert (
        model.ready_at(0, 0.2) == 220
    )  # 120 s acquisition, 10 s sun, 80 s shadow, 10 s sun


def test_p4_pass_reservation_and_opportunity_cost():
    from sat_sim.learning_reserve import PassBudget
    from dataclasses import replace

    model = PassBudget([[0, 300]], 80, 16, 4, 160, 38.2, 68.2, 36, (500, 800))
    targets = [dict(id=f"T{i}", value=v, start_s=0) for i, v in enumerate([6, 1, 6], 1)]
    f = dict(
        seconds=0,
        storage_mbit=160,
        buffers=dict(T1=160, T2=0, T3=0),
        opportunities=[
            dict(id="T3", closes_in_s=25, value=6, angle_rad=0.01),
            dict(id="T2", closes_in_s=100, value=1, angle_rad=1),
        ],
        soc=0.8,
        target="T1",
        collected_mbit=160,
    )
    valid = [True, True, True, True, False]
    i, plan = model.decide([f], targets, valid, 3)
    assert i == 2 and plan["reason"] == "opportunity"
    assert plan["candidates"][1]["opportunity_cost"] == 6
    i, plan = replace(model, windows=[[0, 60]]).decide([f], targets, valid, 3)
    assert i == 1 and plan["reason"] == "last_pass"
    # There is enough clock time but not enough energy to capture and recharge.
    i, plan = replace(model, windows=[[0, 200]]).decide(
        [dict(f, soc=0.3501)], targets, valid, 3
    )
    assert i == 1 and plan["reason"] == "protect_delivery"
    assert plan["candidates"][1]["opportunity_cost"] == 12
    i, plan = model.decide([dict(f, soc=0.33)], targets, [True] + [False] * 4, 0)
    assert i == 0 and plan["reason"] == "low_soc"
    i, plan = replace(model, windows=[]).decide(
        [f], targets, [True, False, True, True, False], 2
    )
    assert i == 0 and plan["reason"] == "reserve"


def check_receiver_service(sats, jobs, record, i):
    """Rebuild shared capacity and the chosen partition from pre-action frames."""
    service = record["frames"][i]["decision"]["service"]
    prior = {n: m["frames"][i - 1] for n, m in sats.items()}
    start = int(prior["A"]["seconds"])
    assert service["at_s"] == start
    queued = sum(f["storage_mbit"] for f in prior.values())
    assert service["queued_mbit"] == queued
    seconds, later = set(), set()
    transmitters = []
    for n, m in sats.items():
        frame = m["frames"][i]
        ready = start + frame["decision"]["forecast"]["pass_s"]
        for a, b in m["pass_budget"]["windows"]:
            seconds.update(range(max(start, a), b))
            later.update(range(int(max(ready, a)), b))
        buffers = prior[n]["buffers"]
        key = min(
            (k for k, size in buffers.items() if size),
            key=lambda k: (-jobs[k]["value"], buffers[k], k),
            default=None,
        )
        assert service["next_partition"][n] == key
        if frame["action"] == 2:
            transmitters.append(n)
            assert key == service["target"] == frame["decision"]["partition"]
            assert buffers[key] - frame["buffers"][key] == frame["downlinked_mbit"]
    assert transmitters == ([service["sender"]] if "sender" in service else [])
    assert service["remaining_mbit"] == len(seconds) * 16
    assert service["after_pass_mbit"] == len(later) * 16
    assert service["limited"] == (service["demand_mbit"] > len(seconds) * 16)
    reserve = service["high_reserve_mbit"]
    assert 0 <= reserve <= max(0, len(seconds) * 16 - queued) and reserve % 160 == 0


def check_cooperative_pair(pair, horizon):
    """Audit the native store, timestamps and unique credit independently of the summary."""
    jobs = {t["id"]: t for t in pair["case"]["targets"]}
    urgent = {n for n, t in jobs.items() if t["priority"] == 3}
    fleet = pair["learned"]
    limits = pair["case"].get("pressure")
    a, b = (fleet["members"][k] for k in ("A", "B"))
    assert a["targets"] == pair["case"]["targets"]
    comparison = pair["baseline"]
    if "members" in comparison:
        initial = dict(fleet["frames"][0])
        assert initial.pop("training_credit", 0) == 0
        assert comparison["frames"][0] == initial
        assert comparison["deadlines"] == fleet["deadlines"]
        for n, member in fleet["members"].items():
            other = comparison["members"][n]
            for field in ("targets", "orbit", "pass_budget"):
                assert member[field] == other[field]
            assert member["frames"][0] == other["frames"][0]
    else:
        assert a["frames"][0] == comparison["frames"][0]
    assert a["frames"][0]["position"] != b["frames"][0]["position"]
    assert a["frames"][0]["soc"] == b["frames"][0]["soc"]
    assert a["orbit"]["phase_deg"] - b["orbit"]["phase_deg"] == pytest.approx(4)
    for branch in ("baseline", "learned"):
        r = pair[branch]
        sats = r.get(
            "members", {"A": dict(targets=list(jobs.values()), frames=r["frames"])}
        )
        if limits:
            from math import ceil

            slots = limits["slots_s"]
            assert sum(b - a for a, b in slots) == limits["receiver_s"]
            edges = {s for slot in slots for s in slot}
            assert edges <= {f["seconds"] for f in r["frames"]}
            for sat in sats.values():
                for a, b in sat["pass_budget"]["windows"]:
                    assert any(c <= a < b <= d for c, d in slots)
                for job in sat["targets"]:
                    physical = job["physical_access_s"]
                    if physical is None:
                        assert job["access_s"] is None
                        continue
                    a, b = physical
                    x, y = job["access_s"]
                    assert x + y == pytest.approx(a + b)
                    assert y - x == pytest.approx((b - a) * limits["window_fraction"])
                    assert (job["start_s"], job["end_s"]) == (ceil(x), ceil(y))
                for f in sat["frames"]:
                    assert f["receiver_open"] == any(
                        a <= f["seconds"] < b for a, b in slots
                    )
        deadlines = {
            k: max(sat["targets"][i]["end_s"] for sat in sats.values())
            for i, k in enumerate(jobs)
        }
        owners, done, total, points = {}, set(), 0, 0.0
        for i, frame in enumerate(r["frames"]):
            local = [sat["frames"][i] for sat in sats.values()]
            now = frame["seconds"]
            assert all(f["seconds"] == now for f in local)
            assert all(
                f["soc"] == f["observation"]["battery_charge_fraction"] for f in local
            )
            assert frame["soc"] == min(f["soc"] for f in local)
            assert frame["storage_mbit"] == sum(f["storage_mbit"] for f in local)
            if i == 0:
                assert now == frame["storage_mbit"] == 0
                continue
            assert sum(f["action"] == 2 for f in local) <= 1
            active = [f["target"] for f in local if f["target"]]
            assert len(active) == len(set(active))
            start = r["frames"][i - 1]["seconds"]
            assert 0 < now - start <= 60
            if "members" in r:
                assert frame["decision"]["pair"] == [
                    f["decision"]["index"] for f in local
                ]
                link = frame["decision"]["protected_link"]
                if link:
                    assert sats[link]["frames"][i]["action"] == 2
                if "service" in frame["decision"]:
                    check_receiver_service(sats, jobs, r, i)
                if branch == "baseline":
                    assert "probability" not in frame["decision"]
                    assert frame["decision"]["utility"] == pytest.approx(
                        sum(
                            j["utility"]
                            for f in local
                            for j in f["decision"]["queue"]
                            if j["index"] == f["decision"]["index"]
                        )
                    )
            reward = 0.0
            for name, sat in sats.items():
                f = sat["frames"][i]
                prev = sat["frames"][i - 1]
                d = f["decision"]
                assert d["valid"][d["index"]]
                if limits:
                    if not prev["receiver_open"]:
                        assert not d["valid"][1] and f["action"] != 2
                    if f["action"] == 2:
                        assert any(a <= start < now <= b for a, b in slots)
                    if branch == "learned":
                        probs = d["probabilities"]
                        assert len(probs) == len(d["valid"]) == len(jobs) + 2
                        assert sum(probs) == pytest.approx(1)
                        assert all(p == 0 for p, v in zip(probs, d["valid"]) if not v)
                if branch == "baseline" and "members" in r:
                    assert (
                        "probabilities" not in d and d["forecast"]["proposal"] is None
                    )
                    if f["target"]:
                        assert any(j["id"] == f["target"] for j in d["queue"])
                    for j in d["queue"]:
                        p = jobs[j["id"]]["priority"]
                        left, duration = j["left_s"], j["duration_s"]
                        slack = max(0, j["deadline_s"] - start - left)
                        assert j["utility"] == pytest.approx(
                            (1, 2, 4)[p - 1]
                            + 7 * (1 - left / duration)
                            + duration / (duration + slack)
                        )
                if f["target"]:
                    assert prev["opportunities"][d["index"] - 2]["id"] == f["target"]
                    assert f["target"] not in owners
                else:
                    assert d["index"] == int(f["action"] == 2)
                if prev["soc"] < 0.35:
                    assert f["action"] == 0
                if f["action"] == 2:
                    assert prev["visible"] and prev["storage_mbit"] > 0
                samples = f["storage_samples_mbit"]
                assert f["storage_start_s"] == start + 1 and len(samples) == now - start
                assert samples[-1] == f["storage_mbit"] == sum(f["buffers"].values())
                assert f["storage_mbit"] == f["observation"]["storage_level"] / 1e6
                changes = [
                    v - u for u, v in zip([prev["storage_mbit"], *samples], samples)
                ]
                assert all(-16 <= delta <= 0 or delta == 160 for delta in changes)
                assert sum(max(v, 0) for v in changes) == f["collected_mbit"]
                sent = sum(max(-v, 0) for v in changes)
                assert sent == f["downlinked_mbit"] and (not sent or f["action"] == 2)
                assert (
                    f["total_downlinked_mbit"] == prev["total_downlinked_mbit"] + sent
                )
                total += sent
                for task in sat["targets"]:
                    key = task["id"]
                    left, right = prev["buffers"][key], f["buffers"][key]
                    if right > left:
                        assert key == f["target"] and key not in owners
                        assert (
                            right - left == 160
                            and task["start_s"]
                            <= start
                            < f["capture_s"]
                            <= task["end_s"]
                        )
                        assert start + 1 + changes.index(160) == f["capture_s"]
                        owners[key] = name
                    if left > right:
                        assert owners[key] == name
                        if not right:
                            assert key not in done
                            done.add(key)
                            reward += jobs[key]["value"]
                reward -= 10 * max(0, 0.35 - f["soc"])
                reward -= 0.25 * int(f["action"] == 2 and not sent)
                reward -= 0.1 * int(f["storage_mbit"] >= 2400)
            assert set(frame["captured"]) == owners.keys()
            assert set(frame["completed"]) == done
            assert total == frame["total_downlinked_mbit"]
            assert total + frame["storage_mbit"] == 160 * len(owners)
            if "members" in r:
                assert frame["owners"] == owners
            for key, t in jobs.items():
                if key not in owners and start < deadlines[key] <= now:
                    reward -= t["value"] * 0.25
                if now == horizon and key in owners and key not in done:
                    reward -= t["value"] * 0.1
            assert reward == pytest.approx(frame["reward"])
            points += reward
        assert all(len(x["frames"]) == len(r["frames"]) for x in sats.values())
        assert r["frames"][-1]["seconds"] == horizon and not r["terminated"]
        assert points == pytest.approx(r["score"])
        assert (
            len(owners) == r["images"]
            and r["duplicate_images"] == r["duplicate_rate"] == 0
        )
        assert len(done) / len(jobs) == r["completion"]
        assert len(done & urgent) / len(urgent) == r["high_completion"]


def test_shared_capacity_and_priority():
    from types import SimpleNamespace

    from sat_sim.learning_delivery import capacity, queue, reserve_high
    from sat_sim.learning_pressure import course

    def budget(a, b):
        return SimpleNamespace(
            windows=[(a, b)],
            rate_mbit_s=16,
            packet_mbit=4,
            capacity=lambda t: 16 * max(0, b - max(a, t)),
        )

    passes = dict(A=budget(10, 40), B=budget(20, 50))
    assert capacity(passes, dict(A=0, B=0)) == 640
    assert capacity(passes, dict(A=30, B=45)) == 240
    assert capacity(passes, dict(A=40, B=50)) == 0
    values = dict(X=6, Y=6, Z=1)
    assert queue({"buffers": dict(X=160, Y=32, Z=4)}, values) == ["Y", "X", "Z"]
    frames = dict.fromkeys(
        "AB",
        dict(
            seconds=0,
            opportunities=[dict(id=k, opens_in_s=20, closes_in_s=60) for k in values],
        ),
    )
    assert reserve_high(frames, passes, set(values), values, 640, 160) == 160
    assert reserve_high(frames, passes, set(values), values, 159, 160) == 0
    assert [course(i, 30) for i in range(30)] == (
        ["normal"] * 3 + ["light"] * 6 + ["medium"] * 9 + ["heavy"] * 12
    )


def test_p5_duplicate_credit_and_joint_deadline():
    from sat_sim.learning_team import team_frame

    jobs = [dict(id="T1", value=6), dict(id="T2", value=1)]
    deadlines = dict(T1=30, T2=90)

    def pair(t, delivered):
        frame = dict(
            seconds=t,
            soc=0.5,
            visible=[],
            captured=["T1"],
            completed=["T1"] if delivered else [],
            event="interval",
            reward_terms=dict(low_soc=0, full=0, idle_transmission=0, failure=0),
        )
        return dict(A=frame, B=frame)

    a = team_frame(pair(50, False), jobs, deadlines, dict(seconds=0, completed=[]))
    assert a["duplicates"] == 1 and a["reward"] == 0
    b = team_frame(pair(80, True), jobs, deadlines, a)
    assert b["reward"] == 6
    assert team_frame(pair(100, True), jobs, deadlines, b)["reward"] == -0.25


def test_p5_invalid_reference_and_seed_overlap(tmp_path, monkeypatch):
    import sys

    monkeypatch.setenv("SAT_SIM_RL_PYTHON", sys.executable)
    api = client(tmp_path)
    key = "0" * 32
    stub = dict(
        id=key,
        task="cooperative",
        steps=30,
        training=[0] * 4,
        seed=42,
        policy={"p4": {"episodes": 300}},
    )
    (tmp_path / (key + ".json")).write_text(json.dumps(stub))
    url = "/learning-v5"
    for task in ("dynamic", "cooperative"):
        assert api.post(url, json=dict(task=task, p4_id=key)).status_code == 422
    for value in (
        dict(seed=42),
        dict(seed=133),
        dict(seed=1044),
        dict(seed=34000, samples=[34000, 200]),
    ):
        assert (
            api.post(url + "/archives/" + key + "/evaluate", json=value).status_code
            == 422
        )
    assert api.get(url + "/progress").json()["busy"] is False
    endpoint = url + "/archives/" + key + "/evaluate"
    for pressure, comparison in [
        ("medium", None),
        ("heavy", "p4"),
        ("bogus", "v4_dispatch"),
    ]:
        assert (
            api.post(
                endpoint,
                json=dict(seed=34000, comparison=comparison, pressure=pressure),
            ).status_code
            == 422
        )
    assert (
        api.post(endpoint, json=dict(seed=34000, comparison="unknown")).status_code
        == 422
    )
    stub["task"] = "dynamic"
    (tmp_path / (key + ".json")).write_text(json.dumps(stub))
    assert (
        api.post(endpoint, json=dict(seed=34000, comparison="v4_dispatch")).status_code
        == 422
    )


def test_v4_dispatch_variable_duration_and_progress():
    from types import SimpleNamespace
    from sat_sim.learning_dispatch import imaging_queue

    view = SimpleNamespace(
        targets=[dict(id="T1", priority=1), dict(id="T2", priority=3)],
        run=SimpleNamespace(
            frames=[
                dict(target=None),
                dict(
                    target="T1",
                    duration_s=35,
                    opportunities=[dict(closes_in_s=130), dict(closes_in_s=150)],
                ),
            ]
        ),
    )
    forecast = dict(
        at_s=35,
        candidates=[
            dict(target="T1", index=2, duration_s=10),
            dict(target="T2", index=3, duration_s=20),
        ],
    )
    first, second = imaging_queue(view, forecast, {2, 3})
    assert first["id"] == "T1" and first["duration_s"] == 45 and first["left_s"] == 10
    assert second["id"] == "T2" and second["duration_s"] == 20
    view.run.frames[-1]["target"] = None
    assert imaging_queue(view, forecast, {2, 3})[0]["id"] == "T2"
    assert [j["id"] for j in imaging_queue(view, forecast, {2})] == ["T1"]


def test_receiver_booking_edges_and_station_gaps():
    from sat_sim import learning_pressure as limits

    slots = limits.constraints("heavy", 1800)["slots_s"]
    assert slots == [[399, 429], [1011, 1041], [1659, 1689]]
    assert limits.booked_passes(
        [[20, 410], [417, 600], [800, 1011], [1650, 1800]], slots
    ) == [[399, 410], [417, 429], [1659, 1689]]
    assert limits.next_boundary(slots, 380, 60) == 19
    assert limits.next_boundary(slots, 399, 60) == 30
    assert limits.next_boundary(slots, 400, 5) == 5
    assert limits.receiver_open(slots, 399) and not limits.receiver_open(slots, 429)


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="opt-in native BSK-RL")
def test_cooperative_native_and_frozen(tmp_path):
    import subprocess

    if subprocess.run(
        [
            os.environ["SAT_SIM_RL_PYTHON"],
            "-I",
            "-c",
            "import importlib.util as u; exit(u.find_spec('sb3_contrib') is None)",
        ]
    ).returncode:
        pytest.skip("P5 requires sb3-contrib")
    api = client(tmp_path)
    url = "/learning-v5"
    spec = dict(task="cooperative", episodes=4, steps=10, seed=42)
    response = api.post(url, json=spec)
    assert response.status_code == 200, response.text[:160]
    data = response.json()
    assert data["mission"]["framework"]["environment"] == "ConstellationTasking"
    assert data["policy"]["p4"]["episodes"] == len(data["training"]) == 4
    for pair in [data, *data["holdouts"]]:
        check_cooperative_pair(pair, 600)
    selected = [34031, 44031, 54038]
    path = url + "/archives/" + data["id"]
    frozen = api.post(
        path + "/evaluate", json=dict(seed=selected[0], samples=selected)
    ).json()
    assert data["policy"] == frozen["policy"]
    assert data["training"] == frozen["training"]
    assert frozen["policy_source"] == data["id"]
    assert api.get(url + "/archives/" + frozen["id"]).json() == frozen
    for seed, pair in zip(selected, [frozen, *frozen["holdouts"]], strict=True):
        assert pair["seed"] == seed
        check_cooperative_pair(pair, 600)
    response = api.post(
        path + "/evaluate",
        json=dict(seed=selected[0], samples=selected, comparison="v4_dispatch"),
    )
    assert response.status_code == 200, response.text[:150]
    paired = response.json()
    assert paired["policy"] == data["policy"] and paired["training"] == data["training"]
    assert paired["comparison"] == "v4_dispatch"
    assert paired["policy_source"] == data["id"]
    assert api.get(url + "/archives/" + paired["id"]).json() == paired
    assert api.get(url + "/archives").json()[0]["comparison"] == "v4_dispatch"
    for old, new in zip(
        [frozen, *frozen["holdouts"]], [paired, *paired["holdouts"]], strict=True
    ):
        assert old["case"] == new["case"] and old["learned"] == new["learned"]
        assert set(new["baseline"]["members"]) == {"A", "B"}
        check_cooperative_pair(new, 600)
    original = paired["case"]
    previous = original["targets"]
    for level, count, fraction, seconds in [
        ("light", 8, 0.75, 240),
        ("medium", 12, 0.5, 150),
        ("heavy", 16, 0.25, 90),
    ]:
        response = api.post(
            path + "/evaluate",
            json=dict(
                seed=selected[0],
                samples=selected[:1],
                comparison="v4_dispatch",
                pressure=level,
            ),
        )
        assert response.status_code == 200, response.text[:150]
        result = response.json()
        assert (
            result["pressure"]
            == api.get(url + "/archives").json()[0]["pressure"]
            == level
        )
        assert (
            result["policy"] == data["policy"]
            and result["training"] == data["training"]
        )
        assert api.get(url + "/archives/" + result["id"]).json() == result
        case = result["case"]
        for key in ("orbit", "stations", "initial_soc", "seed"):
            assert case[key] == original[key]
        assert case["pressure"]["window_fraction"] == fraction
        assert case["pressure"]["receiver_s"] == seconds
        assert len({(t["lat"], t["lon"]) for t in case["targets"]}) == count
        for t, old in zip(case["targets"], previous):
            assert all(
                t[k] == old[k] for k in ("id", "lat", "lon", "priority", "value")
            )
            assert t["physical_access_s"] == old.get(
                "physical_access_s", old["access_s"]
            )
        previous = case["targets"]
        check_cooperative_pair(result, 600)
    response = api.post(url, json=dict(spec, resource_course=True))
    assert response.status_code == 200, response.text[:150]
    trained = response.json()
    assert trained["policy"]["format"] == "v5-cooperative-2"
    assert [r["profile"] for r in trained["policy"]["curriculum"]] == [
        "normal",
        "light",
        "medium",
        "heavy",
    ]
    assert trained["policy"]["p4"] == data["policy"]["p4"]
    response = api.post(
        url + "/archives/" + trained["id"] + "/evaluate",
        json=dict(
            seed=selected[0],
            samples=selected[:1],
            comparison="v4_dispatch",
            pressure="heavy",
        ),
    )
    assert response.status_code == 200, response.text[:150]
    new = response.json()
    assert new["policy"] == trained["policy"]
    assert new["training"] == trained["training"]
    assert new["benchmark_id"] == result["id"]
    assert (
        new["previous"] == result["learned"] and new["baseline"] == result["baseline"]
    )
    assert new["evaluation"]["previous"] == result["evaluation"]["learned"]
    assert new == api.get(url + "/archives/" + new["id"]).json()
    check_cooperative_pair(new, 600)
    response = api.post(url, json=dict(spec, feedback_course=True))
    assert response.status_code == 200, response.text[:150]
    learned = response.json()
    policy = learned["policy"]
    assert policy["format"] == "v5-cooperative-3"
    assert policy["p4"] == data["policy"]["p4"]
    assert policy["weights"] != policy["initial_weights"]
    for index, row in enumerate(policy["curriculum"]):
        assert row["credit"]["total"] == pytest.approx(learned["training"][index])
        assert 0 <= row["borrowed"] <= row["offered"] <= row["decisions"]
    response = api.post(
        url + "/archives/" + learned["id"] + "/evaluate",
        json=dict(
            seed=selected[0],
            samples=selected[:1],
            comparison="v4_dispatch",
            pressure="heavy",
        ),
    )
    assert response.status_code == 200, response.text[:150]
    rerun = response.json()
    assert rerun["benchmark_id"] == new["id"]
    assert rerun["policy_source"] == learned["id"]
    assert rerun["previous"] == new["learned"]
    assert rerun["baseline"] == new["baseline"]
    assert rerun["policy"] == policy
    assert rerun["training"] == learned["training"]
    assert rerun == api.get(url + "/archives/" + rerun["id"]).json()
    assert api.get(url + "/archives").json()[0]["feedback"]
    for branch in ("initial", "learned"):
        check_cooperative_pair(dict(rerun, learned=rerun[branch]), 600)
        branch_data = rerun[branch]
        assert sum(
            f["training_credit"] for f in branch_data["frames"]
        ) == pytest.approx(branch_data["score"])
        assert branch_data["frames"][1]["decision"]["service"]["outlook"]["bias"] == 0
        assert all(
            c["at_s"] <= c["begin_s"] < c["end_s"] <= f["seconds"]
            for f in branch_data["frames"]
            for c in f.get("contacts_closed", [])
        )
