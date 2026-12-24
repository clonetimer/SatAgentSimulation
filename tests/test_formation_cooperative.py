import numpy as np
import pytest

from sat_sim.formation.cooperative import Cooperative, burden
from sat_sim.formation.natural import preset
from sat_sim.formation.fleet import Fleet
from sat_sim.formation.geometry import SafetyStop


def config(seed=0):
    return Fleet(
        **(
            preset("D", 604800).model_dump()
            | dict(
                maintain=True,
                geometry_hold=True,
                geometry_fuel=True,
                weekly_budget=True,
                adaptive_burns=True,
                safety_first=True,
                cooperative=True,
                timing_seed=seed,
            )
        )
    )


def test_validates():
    with pytest.raises(ValueError):
        config(None)


def test_penalty():
    assert burden([4, 4, 4]) < burden([3, 4, 5])
    assert burden([3, 4, 5]) > burden([4, 4, 5])
    assert burden([3, 4, 5]) + 24 < burden([4, 4, 5]) + 26
    t = Cooperative(config())
    states = {i: dict(propellant_kg=2.0) for i in range(4)}
    t.sample(states, 0, 0, 0.05, False)
    states[1]["propellant_kg"] -= 0.001
    info = t.sample(states, 0.05, 1, 0.05, True)
    assert info["score"] == pytest.approx(1 / 96 - 2 - 0.01 - 7)


@pytest.mark.parametrize(
    "mode", ["valid", "blocked", "expensive", "emergency", "override"]
)
def test_reallocation(mode):
    t = Cooperative(config())
    t.used = np.array([0.0, 1.0, 2.0])
    dv = np.zeros((4, 3))
    dv[3, 0] = 0.001
    diag = dict(
        guard_mode="hold",
        released=False,
        weekly_used_g=t.used.tolist(),
        passive_min_m=450,
    )
    if mode == "override":
        diag["guard_override"] = True

    def solve(trial):
        assert mode != "override"
        if mode == "blocked":
            raise SafetyStop("blocked")
        trial["guard_mode"] = "hold" if mode != "emergency" else "avoid"
        candidate = np.zeros_like(dv)
        candidate[1, 0] = 0.02 if mode == "expensive" else 0.001
        return candidate, 0, 0

    info = {}
    t.coordinate(
        info,
        diag,
        dv,
        0.06,
        0.05,
        np.full(3, 90),
        np.tile(np.eye(3), (3, 1, 1)),
        np.full(3, 220),
        solve,
    )
    assert info["accepted"] == (mode == "valid")
    assert dv[1 if mode == "valid" else 3, 0] == 0.001
    if mode == "override":
        assert info["state"] is None


def test_lifetime_objective():
    from sat_sim.formation.lifetime import longevity

    fuel = np.full(3, 2000.0)
    assert longevity(7, np.zeros(3), fuel) == (None, 0)
    remaining, cost = longevity(7, np.array([10.0, 20.0, 12.0]), fuel)
    assert remaining == pytest.approx(693)
    assert cost > longevity(7, np.full(3, 14.0), fuel)[1]


def test_frozen_model_scope(tmp_path):
    import json
    from sat_sim.formation.lifetime import load_model, signature

    cfg = config(211).model_copy(update={"lifetime_model": "a" * 32})
    with pytest.raises(ValueError):
        load_model(tmp_path, cfg)
    (tmp_path / "models").mkdir()
    model = {"seeds": [17], "spec": signature(cfg.model_dump(mode="json"))}
    (tmp_path / "models" / ("a" * 32 + ".json")).write_text(json.dumps(model))
    assert load_model(tmp_path, cfg) == model
    for change in (dict(timing_seed=17), dict(natural_case="E")):
        with pytest.raises(ValueError):
            load_model(tmp_path, cfg.model_copy(update=change))
    for change in (
        dict(lifetime_model="../x"),
        dict(geometry_pct=6),
        dict(cooperative=False),
    ):
        with pytest.raises(ValueError):
            Fleet.model_validate(cfg.model_dump() | change)


def test_continuous_policy_is_frozen_and_protected():
    from sat_sim.formation.lifetime import Frozen

    t = Frozen(config(419))
    t.model = dict(coast=np.zeros(9), allocation=np.zeros((9, 3)))
    t.used = np.array([1.0, 0.0, 2.0])
    dv = np.zeros((4, 3))
    dv[3, 0] = 0.001
    diag = dict(
        guard_mode="hold",
        released=False,
        weekly_used_g=t.used.tolist(),
        passive_min_m=400,
    )
    requests = []

    def solve(trial):
        requests.append(trial["allocation_cap_ns"])
        raise SafetyStop("blocked")

    for protected in [False, False, True]:
        info = {}
        diag["guard_override"] = protected
        t.coordinate(
            info,
            diag,
            dv,
            0.05,
            0.05,
            np.ones(3) * 100,
            np.tile(np.eye(3), (3, 1, 1)),
            np.ones(3) * 220,
            solve,
        )
        assert info["assigned_ns"] == info["nominal_ns"]
        assert not info["accepted"] and t.q == {} and t.last is None
        if not protected:
            assert sum(info["request_ns"]) == pytest.approx(0.1)
    assert len(requests) == 2 and requests[0] != requests[1]
