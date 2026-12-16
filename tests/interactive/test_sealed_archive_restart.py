"""Sealed workbench sessions must remain readable after the API process restarts."""

import time

import pytest
from fastapi.testclient import TestClient

from sat_sim.api import create_app


@pytest.fixture(autouse=True)
def _interactive_enabled(monkeypatch):
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    monkeypatch.delenv("SAT_SIM_SUPERVISED_NATIVE_RUNTIME", raising=False)


def _client(root):
    return TestClient(create_app(
        artifacts_root=root / "artifacts", runs_root=root / "runs", embedded_worker=False,
    ))


def _wait_for(client, path, predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        detail = client.get(path).json()
        assert detail["state"] not in {"FAILED", "ABORTED"}, detail
        if predicate(detail):
            return detail
        time.sleep(0.02)
    pytest.fail(f"Timed out waiting for {path}: {detail}")


def _whole_spec(session_id, continuous):
    fields = ["payload.generated_bps", "event.active_fault_ids", "label.fault_active"]
    preview = [{
        "key": "initial_soc", "level": "单机", "device": "蓄电池",
        "name": "初始荷电状态", "value": 0.8, "display": "80%", "source": "override",
    }]
    return {
        "session_id": session_id, "capability_id": "whole_spacecraft.unified_native.v1",
        "continuous": continuous, "paced": continuous, "rate": 5.0,
        "max_sim_time_s": 3.0, "quantum_s": 0.5, "configuration_preview": preview,
        "task_spec": {
            "simulation": {"duration_s": 3.0, "sample_s": 0.5, "solver": {"step_s": 0.1}},
            "parameters": {"values": {"initial_soc": 0.8}},
            "outputs": {"telemetry_streams": [{
                "stream_id": "whole.fast", "sample_s": 0.5, "fields": fields,
            }]},
        },
    }


def _run_and_seal(client, path, continuous):
    assert client.post(path + "/control", json={"action": "start"}).status_code == 200
    if continuous:
        _wait_for(client, path, lambda row: row["sim_time_s"] >= 2)
        assert client.post(path + "/control", json={"action": "stop"}).status_code == 200
    sealed = _wait_for(client, path, lambda row: row["archive_status"] == "SEALED")
    assert sealed["state"] == "COMPLETED"
    return sealed


@pytest.mark.parametrize("continuous", [False, True], ids=["finite", "continuous"])
def test_sealed_whole_session_reopens_read_only(tmp_path, continuous):
    session_id = "continuous-replay" if continuous else "finite-replay"
    path = "/interactive/sessions/" + session_id
    spec = _whole_spec(session_id, continuous)
    if continuous:
        spec["telemetry_segment_max_bytes"] = 64 * 1024
    fields = spec["task_spec"]["outputs"]["telemetry_streams"][0]["fields"]
    history = path + "/telemetry-history/whole.fast?start_s=0&end_s=2&fields=" + ",".join(fields)
    with _client(tmp_path) as client:
        created = client.post("/interactive/sessions", json=spec)
        assert created.status_code == 201, created.text
        command = {
            "command_id": "payload-off", "session_id": session_id,
            "session_revision": created.json()["revision"],
            "operation": "session.fault.inject", "target": "whole_spacecraft",
            "parameters": {"effect": "payload_instrument_off", "duration_s": 0.5},
            "actor_id": "test", "actor_role": "fault_operator", "execute_at_sim_time_s": 0.5,
        }
        submitted = client.post(path + "/commands", json=command)
        assert submitted.status_code == 202 and submitted.json()["state"] == "QUEUED", submitted.text
        sealed = _run_and_seal(client, path, continuous)
        if continuous:
            segments = tmp_path / "artifacts" / "interactive_sessions" / session_id / "telemetry_segments"
            assert any(segments.glob("*.jsonl"))
        config = client.get(path + "/configuration-preview").json()
        assert config["rows"] == spec["configuration_preview"]
        fault, = config["faults"]
        assert fault["command_id"] == command["command_id"]
        assert fault["effect"] == "payload_instrument_off"
        receipts = client.get(path + "/commands?command_id=payload-off").json()
        ack = receipts["acks"][-1]
        assert fault["ack_state"] == ack["state"] == "ACKED"
        assert fault["ack_time_s"] == ack["sim_time_s"] == 0.5
        original = client.get(history).json()
        assert original["exact_original_samples"]
        active = [
            frame for frame in original["frames"]
            if fault["event_id"] in frame["values"]["event.active_fault_ids"]
        ]
        assert active and all(frame["values"]["payload.generated_bps"] == 0 for frame in active)
        assert not original["frames"][-1]["values"]["label.fault_active"]

    with _client(tmp_path) as restarted:
        sessions = restarted.get("/interactive/sessions").json()["sessions"]
        assert [row["session_id"] for row in sessions] == [session_id]
        detail = restarted.get(path).json()
        for key in ("state", "archive_status", "continuous", "sim_time_s", "telemetry_streams", "telemetry_catalog", "updated_at"):
            assert sessions[0][key] == detail[key] == sealed[key]
        assert not detail["worker_alive"]
        assert restarted.get(path + "/configuration-preview").json() == config
        assert restarted.get(path + "/commands?command_id=payload-off").json() == receipts
        assert restarted.get(history).json() == original
        assert restarted.get(history.replace("whole.fast", "runtime.trace")).status_code == 404
        assert restarted.post(path + "/control", json={"action": "start"}).status_code == 409
        new_command = {
            **command, "command_id": "second-off", "session_revision": detail["revision"],
            "execute_at_sim_time_s": detail["sim_time_s"] + 0.5,
        }
        assert restarted.post(path + "/commands", json=new_command).status_code == 409
        assert restarted.get(path + "/commands").json() == receipts


@pytest.mark.parametrize("damage", ["malformed-seal", "missing-final-frame"])
def test_damaged_archive_does_not_hide_valid_sibling(tmp_path, damage):
    with _client(tmp_path) as client:
        for session_id in ("valid", "damaged"):
            continuous = session_id == "damaged" and damage == "missing-final-frame"
            created = client.post("/interactive/sessions", json=_whole_spec(session_id, continuous))
            assert created.status_code == 201, created.text
            _run_and_seal(client, "/interactive/sessions/" + session_id, continuous)

    workspace = tmp_path / "artifacts" / "interactive_sessions" / "damaged"
    if damage == "malformed-seal":
        (workspace / "run_bundle" / "SEALED.json").write_text("{", encoding="utf-8")
    else:
        # A complete-row truncation leaves a valid hash chain with a stale tail.
        log = workspace / "telemetry.jsonl"
        rows = log.read_bytes().splitlines(keepends=True)
        assert len(rows) > 1
        log.write_bytes(b"".join(rows[:-1]))

    with _client(tmp_path) as restarted:
        sessions = restarted.get("/interactive/sessions").json()["sessions"]
        assert [row["session_id"] for row in sessions] == ["valid"]
        assert restarted.get("/interactive/sessions/damaged").status_code == 404


def test_maneuver_history_single_verified_window(tmp_path):
    session_id = "maneuver-history"
    path = "/interactive/sessions/" + session_id
    spec = _whole_spec(session_id, False)
    fields = ["orbit.position_m_" + k for k in "xyz"] + [
        "attitude.truth.quaternion_BN_q" + str(i) for i in range(4)
    ]
    spec["task_spec"]["outputs"]["telemetry_streams"][0]["fields"] = fields
    url = path + "/telemetry-history/whole.fast"
    query = dict(start_s=0, end_s=3, fields=",".join(fields), max_rows=1001, maneuver=True)

    with _client(tmp_path) as client:
        assert client.post("/interactive/sessions", json=spec).status_code == 201
        assert client.get(url, params=query).status_code == 409
        _run_and_seal(client, path, False)
        for invalid in (dict(maneuver=False), dict(max_rows=1002), dict(end_s=61),
                        dict(fields="orbit.unrecorded")):
            assert client.get(url, params={**query, **invalid}).status_code == 422
        result = client.get(url, params=query)
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["exact_original_samples"]
        assert data["frame_count"] == 7
        assert set(data["frames"][0]["values"]) == set(fields)
        for group in (fields[:3], fields[3:]):
            subset = dict(query, maneuver=False, fields=",".join(group))
            rows = client.get(url, params=subset).json()["frames"]
            for original, merged in zip(rows, data["frames"], strict=True):
                assert original == {**merged, "values": {k: merged["values"][k] for k in group}}

    with _client(tmp_path) as client:
        assert client.get(url, params=query).json() == data
