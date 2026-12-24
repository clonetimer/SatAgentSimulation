import numpy as np
import pytest
from sat_sim.formation.geometry import coast, lengths, SafetyStop
from sat_sim.formation.natural import A, N
from sat_sim.formation.safe_hold import supervise, swept
from sat_sim.formation.minfuel import WEEK_G


def test_between_samples():
    assert swept(np.array([[[-10.0, 99, 0]]]), np.array([[10.0, 99, 0]])) == 99


def approach(budget, gap=180.0):
    r = np.array([[A, 0.0, 0], [A, gap, 0], [A, 2000.0, 0], [A, -1500.0, 0]])
    v = np.tile([0.0, A * N, 0.0], (4, 1))
    v[1, 1] -= 0.05
    diag = {}
    dv, _, _ = supervise(
        r,
        v,
        coast(r, v, 60)[0],
        lengths("ring", 1000),
        0.05,
        np.full(3, 90.0),
        np.zeros(3),
        np.full(3, 220.0),
        np.full(3, 0.2),
        np.tile(np.eye(3), (3, 1, 1)),
        np.full(3, 2.0),
        budget,
        diag,
        "ring",
    )
    return dv, diag


def test_separate():
    dv, d = approach(np.zeros(3))
    assert d["guard_mode"] == "separate"
    assert d["guard_clearance_m"] > d["passive_min_m"]
    assert np.linalg.norm(dv[1]) > 0
    assert np.all(abs(dv).sum(1) * 90 <= 0.8800001)


def test_no_borrowing():
    dv, d = approach(np.full(3, WEEK_G))
    assert not dv.any() and d["guard_mode"] == "drift"
    with pytest.raises(SafetyStop):
        approach(np.full(3, WEEK_G), 130.0)


@pytest.mark.parametrize("t", [5022240, 5022720])
def test_r0_event(t):
    """Independent decisions on E archive 844f892feaff432aa14fcfa05a03473d."""
    import json
    from pathlib import Path
    from sat_sim.formation.dynamics import body_matrix
    from sat_sim.formation.safe_hold import verify_slot

    fixture = json.loads(
        (Path(__file__).parent / "fixtures/v4_r0_event.json").read_text()
    )[str(t)]
    states = np.array(fixture["state"])
    r = states[:, :3]
    v = states[:, 3:6]
    m = states[1:, 9]
    fuel = states[1:, 10]
    rot = np.array([body_matrix(a) for a in states[1:, 6:9]])
    remaining = 1000 * (2 - fuel) - 1000 * (2 - np.array(fixture["fuel7"]))
    diag = {}
    target = lengths("ring", 1000)
    limit = np.full(3, 0.2)
    dv, _, _ = supervise(
        r,
        v,
        coast(r, v, 190)[0],
        target,
        0.05,
        m,
        2 - fuel,
        np.full(3, 220.0),
        limit,
        rot,
        fuel,
        remaining,
        diag,
        "ring",
    )
    assert diag["guard_mode"] == "advance"
    assert not dv[0].any()
    q = np.einsum("sji,sj->si", rot, dv[1:] * m[:, None])
    assert np.all(remaining + abs(q).sum(1) / (0.22 * 9.80665) <= WEEK_G + 1e-9)
    path = verify_slot(r, v, q, m, rot, limit, 96 if t == 5022720 else 192)
    assert abs(np.linalg.norm(path, axis=2) / target - 1).max() <= 0.05
