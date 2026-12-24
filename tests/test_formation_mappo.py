import numpy as np
import pytest
from sat_sim.formation.mappo import MultiAgent, local_inputs, update
from sat_sim.formation.fleet import Fleet
from sat_sim.formation.natural import preset


def cfg(**kw):
    return Fleet.model_validate(
        preset("D", 86400).model_dump()
        | dict(
            maintain=True,
            geometry_hold=True,
            geometry_fuel=True,
            weekly_budget=True,
            adaptive_burns=True,
            safety_first=True,
            cooperative=True,
            timing_seed=127,
            mappo="train",
        )
        | kw
    )


def test_locality():
    r = np.array([[0.0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]])
    fuel = np.arange(3.0)
    obs = local_inputs(r, r, fuel, np.ones(6))
    fuel[0] += 1
    assert np.array_equal(obs[1:], local_inputs(r, r, fuel, np.ones(6))[1:])


def test_separate():
    for kw in [
        dict(mappo="eval"),
        dict(mappo_source="a" * 32),
        dict(geometry_pct=6),
        dict(lifetime_model="a" * 32),
        dict(cooperative=False),
    ]:
        with pytest.raises(ValueError):
            cfg(**kw)
    train = MultiAgent(cfg())
    ev = cfg(mappo="eval", mappo_source="a" * 32, timing_seed=521)
    with pytest.raises(ValueError):
        MultiAgent(ev, train.export())
    train.updates = 1
    test = MultiAgent(ev, train.export())
    assert not test.actor.flags.writeable and test.export()["critic"] is None


def test_gae_and_actor():
    rng = np.random.default_rng(31)
    actor = np.zeros(8)
    critic = np.zeros(25)
    path = []
    for i in range(24):
        x = rng.normal(size=(3, 8))
        path.append(
            (x, np.r_[1.0, x.ravel()], rng.normal(size=3), np.zeros(3), i / 24, 1)
        )
    update(actor, critic, path, 0.0)
    assert 0 < np.linalg.norm(actor) <= 0.090001
    assert np.linalg.norm(critic) > 0


def test_eval_actor_only_and_seeded():
    saved = {"algorithm": "mappo-v1", "actor": [0.05] * 8, "updates": 1}

    def act(seed, change):
        a = MultiAgent(
            cfg(mappo="eval", mappo_source="e" * 32, timing_seed=seed), saved
        )
        a.states = {
            k: dict(r_n_m=r, v_n_m_s=[0.0, 0.0, 0.0])
            for k, r in enumerate(
                [
                    [0.0, 0.0, 0.0],
                    [500.0, 0.0, 0.0],
                    [1000.0, 0.0, 0.0],
                    [500.0, 866.0, 0.0],
                ]
            )
        }
        a.used[0] += change
        a.critic.fill(np.nan)
        info = {}
        _, request, _ = a.decide(info, np.ones(3), False)
        assert np.isclose(request.sum(), 3) and np.all(request > 0)
        assert a.updates == 0 and not a.path and a.previous_action is None
        return info["local_action"]

    sample = act(211, 0.0)
    assert act(211, 0.0) == sample
    assert act(211, 5.0)[1:] == sample[1:]
    assert act(211, 5.0)[0] != sample[0]
    assert act(307, 0.0) != sample


def test_terminal_rollout():
    a = MultiAgent(cfg())
    x = np.ones((3, 8))
    state = np.ones(25)
    a.slot = 10
    a.score = 3.0
    a.previous_action = (x, state, np.ones(3) * 0.1, np.zeros(3), 1.0, 7.0)
    log = {}
    a.settle_batch(log, None)
    assert log["team_return"] == 2.0
    assert log["mappo_update"]["batch"] == 1
    assert not a.path and a.updates == 1 and a.previous_action is None


def test_continue_model():
    old = MultiAgent(cfg())
    old.updates = 2
    old.actor[:] = 0.2
    old.critic[:] = 0.1
    nxt = MultiAgent(
        cfg(mappo="resume", mappo_source="1" * 32, timing_seed=743, agent_link={}),
        old.export(),
    )
    assert np.array_equal(nxt.actor, old.actor)
    assert np.array_equal(nxt.critic, old.critic)
    assert nxt.actor.flags.writeable and nxt.export()["training_seeds"] == [127, 743]
    assert nxt.decisions == 0 and not nxt.path


def test_packet_latency_and_outage():
    from sat_sim.formation.mappo import Links

    a = Links(cfg(agent_link=dict(delay_steps=2, loss_pct=0, outage_s=600)))
    states = {i: {"r_n_m": [i, 0, 0], "v_n_m_s": [0, 0, 0]} for i in range(4)}
    for t in range(43180, 43815, 5):
        log = {}
        a.step(states, t, log)
        if t == 43195:
            assert not log["stale"] and log["rx_s"] == [43185] * 6
        if 43200 <= t < 43810:
            assert log["stale"] and log["rx_s"] == [43185] * 6
    assert not log["stale"] and log["rx_s"] == [43800] * 6
    assert log["lost"] == 0


def test_lost_packets_do_not_leak_truth():
    a = MultiAgent(cfg(agent_link=dict(loss_pct=100)))
    states = {i: {"r_n_m": [i, 0, 0], "v_n_m_s": [0, 0, 0]} for i in range(4)}
    info = {}
    a.links.step(states, 0, info)
    dv = np.zeros((4, 3))
    dv[2, 0] = 0.001
    diag = dict(guard_mode="hold", released=False, passive_min_m=450, coast_ok=True)
    a.coordinate(
        info,
        diag,
        dv,
        0.03,
        0.05,
        np.ones(3) * 100,
        np.tile(np.eye(3), (3, 1, 1)),
        np.ones(3) * 220,
        None,
    )
    assert info["lost"] == 6 and info["fallback"] == "stale"
    assert info["assigned_ns"] == info["nominal_ns"] and a.decisions == 0


def test_autonomous_requires_evaluation():
    with pytest.raises(ValueError, match="冻结评估"):
        cfg(agent_link={"autonomous": True})


def test_distributed_packets_and_caps():
    from sat_sim.formation.distributed import command

    def trial(offset, budget, stale=False):
        a = MultiAgent(cfg(agent_link=dict(delay_steps=0, loss_pct=0)))
        r = np.array([[6900000.0, i * 1000.0, 0.0] for i in range(4)])
        v = np.tile([0.0, 7600.0, 0.0], (4, 1))
        states = {i: dict(r_n_m=r[i], v_n_m_s=v[i]) for i in range(4)}
        a.links.step(states, 43200 if stale else 0, {})
        a.links.dr[-1, 0] += offset  # edge between deputies 3 and 4
        info = {}
        out = command(
            a,
            info,
            60 if stale else 0,
            r,
            v,
            np.full(3, 100.0),
            np.tile(np.eye(3), (3, 1, 1)),
            np.full(3, 220.0),
            np.full(3, 0.2),
            np.full(3, 2.0),
            np.full(3, budget),
            95,
        )
        return out, info

    assert trial(0, 0, True)[0] is None
    assert not trial(0, 38.32)[0].any()
    dv, info = trial(0, 0)
    assert dv.any()
    altered, other = trial(500, 0)
    assert np.array_equal(dv[1], altered[1])
    assert info["local_peak_pct"][0] == other["local_peak_pct"][0]
    assert info["local_peak_pct"] != other["local_peak_pct"]


def test_vector_cost_and_cap():
    from sat_sim.formation.intent import decode, penalize

    z = np.array([[1.4, -2.0, 0.0], [0.1, 0.9, -0.8], [2.0, 0.5, 0.6]])
    q = decode(z, np.ones(3) * 0.2, np.array([0.04, 0.08, 0.01]))
    assert np.array_equal(q[0], [0, -0.04, 0]) and not q[1:].any()
    assert penalize(q, -q, "stale") == pytest.approx((0.04, 1, 0.255))
    assert penalize(q, q, None) == pytest.approx((0, 1, 0.025))


def test_axis_training_roundtrip():
    link = dict(autonomous=True, direct=True)
    a = MultiAgent(cfg(agent_link=link))
    rng = np.random.default_rng(9)
    before = a.actor.copy()
    for i in range(24):
        x = rng.normal(size=(3, 3, 5))
        mu = x @ a.actor
        a.path.append((x, np.r_[1.0, x.ravel()], rng.normal(mu, 0.35), mu, i / 24, 1))
    a.settle_batch({}, None)
    assert not np.allclose(a.actor, before)
    frozen = cfg(agent_link=link, mappo="eval", mappo_source="1" * 32, timing_seed=823)
    b = MultiAgent(frozen, a.export())
    assert np.array_equal(a.actor, b.actor) and not b.actor.flags.writeable
    with pytest.raises(ValueError):
        MultiAgent(frozen, dict(a.export(), algorithm="mappo-v1"))


def test_neighbor_intent_visibility():
    from sat_sim.formation.intent import features

    a = MultiAgent(
        cfg(agent_link=dict(autonomous=True, direct=True, delay_steps=0, loss_pct=0))
    )
    r = np.array([[6900000.0, i * 1000.0, 0.0] for i in range(4)])
    v = np.tile([0.0, 7600.0, 0.0], (4, 1))
    a.links.step({i: dict(r_n_m=r[i], v_n_m_s=v[i]) for i in range(4)}, 480, {})
    a.tx = (480, np.eye(3) * 0.03)
    a.links.last[3] = 475
    _, inbox = features(a, 480, r, v, np.tile(np.eye(3), (3, 1, 1)), 5)
    assert not inbox[0, 1].any() and not inbox[1, 0].any()
    assert inbox[2, 0, 0] == 0.03 and not inbox[2, 2].any()
