"""V5 is optional and must not force the workbench to import BSK-RL."""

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
        {"episodes": 10},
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
