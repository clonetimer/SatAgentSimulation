import math
import pytest
from sat_sim.formation.fleet import Fleet, Layout
from sat_sim.formation.learning import LearningFleet
from sat_sim.formation.archive import read_archive, run_archive


def fleet(n=2, scale=1, episodes=4):
    layout = Layout(
        count=n, kind="train", altitude_km=500, inclination_deg=51.6, scale_km=scale
    )
    sats = [dict(name=str(j), **x) for j, x in enumerate(layout.generate())]
    sats[1]["phase_deg"] += 0.00004
    return Fleet(
        scenario="fleet",
        maintain=True,
        layout=layout,
        satellites=sats,
        learning=dict(episodes=episodes),
        duration_s=150,
        step_s=5,
        j2=True,
    )


def test_multi_action():
    env = LearningFleet(fleet(3))
    try:
        env.reset()
        with pytest.raises(ValueError):
            env.step({"sat2": 2})
        f = env.step({"sat2": 0, "sat3": 2})
        assert f["sat2"]["thrust_n"] == 0
        env.reset()
        assert 0 < env.step({"sat2": 2, "sat3": 0})["sat2"]["thrust_n"] <= 0.200001
    finally:
        env.close()


def test_guard(tmp_path):
    with pytest.raises(ValueError, match="安全距离"):
        run_archive(tmp_path / "unsafe", fleet(scale=0.05))


def test_frozen_archive(tmp_path):
    path = tmp_path / "rl"
    meta = run_archive(path, fleet())
    assert len(meta["learning"]["scores"]) == 4
    rows = read_archive(path, meta["id"], "all")["frames"]
    for prev, f in zip(rows, rows[1:]):
        log = f["relative"]["learning"]
        a = log["actions"]["sat2"]
        assert (
            a["source_state"]
            == prev["relative"]["learning"]["observation"]["sat2"]["state"]
        )
        assert a["force_n"] == f["sat2"]["force_n"]
        assert sum(a["terms"].values()) == pytest.approx(log["reward"])
        assert math.isfinite(log["score"])
    assert log["done"]


def test_baseline(tmp_path):
    cfg = fleet(episodes=0)
    path = tmp_path / "compare"

    def frames(c):
        return read_archive(path, run_archive(path, c)["id"], "all")["frames"]

    for a, b in zip(
        frames(cfg), frames(cfg.model_copy(update={"learning": None})), strict=True
    ):
        assert a["sat2"] == b["sat2"]


@pytest.mark.parametrize("method", ["q", "ppo"])
def test_reload(tmp_path, method):
    from sat_sim.formation.fleet import Learning

    path = tmp_path / "rl1"
    cfg = fleet(3).model_copy(
        update={"learning": Learning(method=method, task="precision")}
    )
    meta = run_archive(path, cfg)

    def load(task):
        return run_archive(
            path,
            cfg.model_copy(
                update={
                    "learning": Learning(
                        method=method, task=task, episodes=0, model_id=meta["id"]
                    )
                }
            ),
        )

    other = load("precision")
    assert other["learning"]["scores"] == []
    assert (
        read_archive(path, meta["id"], "all")["frames"]
        == read_archive(path, other["id"], "all")["frames"]
    )
    with pytest.raises(ValueError):
        load("economy")
    if method == "ppo":
        assert any(any(row) for row in meta["learning"]["policy"]["actor"])


def test_reward():
    from sat_sim.formation.ppo import task_reward

    obs = dict(error_m=0.02, rate_rtn_m_s=[0.002, 0, 0], fuel_kg=1.999)

    def terms(task):
        return task_reward(task, obs, dict(fuel_kg=2), 5)

    assert terms("precision")["tracking"] < 0.5
    assert terms("economy")["tracking"] > 0.5
    assert terms("economy")["fuel"] < terms("precision")["fuel"]
    obs["rate_rtn_m_s"] = [0, 0, 0]
    assert terms("precision")["tracking"] > 0.5
