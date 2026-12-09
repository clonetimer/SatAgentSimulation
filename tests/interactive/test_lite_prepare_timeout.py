"""Regression coverage for Lite session initialization failures and UI error parsing."""
from pathlib import Path

from fastapi.testclient import TestClient

from sat_sim.api import create_app

ROOT = Path(__file__).resolve().parents[2]


def test_prepare_timeout_returns_structured_json(monkeypatch, tmp_path):
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    import sat_sim.interactive.api as interactive_api
    from sat_sim.interactive.manager import InteractiveSessionManager

    monkeypatch.setattr(interactive_api, "build_persistent_runtime", lambda spec: (object(), 1.0))

    class TimedOutSession:
        def prepare(self):
            raise TimeoutError("interactive control timed out: prepare")

    monkeypatch.setattr(InteractiveSessionManager, "create", lambda self, spec, runtime, end_time_s: TimedOutSession())
    app = create_app(artifacts_root=tmp_path / "artifacts", runs_root=tmp_path / "runs", embedded_worker=False)
    payload = {
        "session_id": "timeout-test",
        "capability_id": "subsystem.eps.unified_native.v1",
        "task_spec": {"simulation": {"duration_s": 1.0, "solver": {"step_s": 0.5}},
                      "parameters": {"values": {}}, "outputs": {"telemetry_streams": []}},
        "quantum_s": 0.5, "paced": False, "max_sim_time_s": 1.0
    }
    with TestClient(app) as client:
        response = client.post("/interactive/sessions", json=payload)
    assert response.status_code == 504
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["detail"]["reason_code"] == "INTERACTIVE_PREPARE_TIMEOUT"
    assert response.json()["detail"]["session_id"] == "timeout-test"


def test_workbench_does_not_assume_error_response_is_json():
    js = (ROOT / "src/sat_sim/web/workbench-v2.js").read_text(encoding="utf-8")
    assert "const text=await response.text()" in js
    assert "服务返回 HTTP" in js
