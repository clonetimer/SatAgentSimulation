from types import SimpleNamespace
import numpy as np
import pytest

from sat_sim.formation.timing import Timing
from sat_sim.formation.natural import preset
from sat_sim.formation.fleet import Fleet


def test_residence_and_cost():
    t = Timing(SimpleNamespace(timing_seed=None, step_s=5))
    states = {"sat2": {"propellant_kg": 2.0}}
    assert t.sample(states, 0, 0, 0.05, False)["score"] == 0
    for i in range(96):
        t.sample(states, 0.05, 0, 0.05, False)
    assert t.score == pytest.approx(1)
    states["sat2"]["propellant_kg"] -= 0.0001
    assert t.sample(states, 0.06, 2, 0.05, True)["reward"] == pytest.approx(
        -14 / 96 - 0.22
    )


@pytest.mark.parametrize(
    "guard",
    [
        dict(guard_override=True),
        dict(coast_ok=False),
        dict(guard_mode="avoid"),
        dict(released=True),
    ],
)
def test_timing_cannot_override_guard(guard):
    t = Timing(SimpleNamespace(timing_seed=0, step_s=5))
    diag = dict(
        coast_ok=True,
        guard_mode="hold",
        released=False,
        coast_pct=3,
        weekly_used_g=[1, 2, 3],
    )
    dv = np.ones((4, 3))
    info = {}
    t.dispatch(info, diag | guard, dv, 0.049, 0.05)
    assert info["burn"] and not info["eligible"]
    assert not t.policy.table
    t.policy.table["0:1:0"] = np.array([1.0, 0.0])
    t.dispatch(info, diag, dv, 0.049, 0.05)
    assert info["eligible"] and not info["burn"]
    t.settle(None, info)
    assert info["update"]["action"] == 0


def test_requires_budget_and_safety():
    cfg = preset("D", 604800).model_dump()
    with pytest.raises(ValueError):
        Fleet(**(cfg | dict(timing_seed=1)))


def test_two_orbits_and_lockout():
    t = Timing(SimpleNamespace(timing_seed=0, step_s=5))
    diag = dict(
        coast_ok=True,
        guard_mode="hold",
        released=False,
        coast_pct=3,
        weekly_used_g=[1, 2, 3],
    )

    def decide(peak):
        info = {}
        t.dispatch(info, diag, np.ones((4, 3)), peak, 0.05)
        return info

    assert not decide(0.05)["eligible"]
    t.policy.table["0:1:0"] = np.array([1.0, 0.0])
    assert not decide(0.049)["burn"]
    for _ in range(12):
        assert not decide(0.049)["eligible"]
    assert decide(0.049)["eligible"]
