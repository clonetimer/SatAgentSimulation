"""Separation, latching, authority and reward/replay regressions for V5 RL-F."""

import json
import os
from zipfile import ZipFile

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim import learning_autonomy as task
from sat_sim import learning_autonomy_api as api
from sat_sim import learning_autonomy_hierarchy as h
from sat_sim import learning_autonomy_joint as joint
from sat_sim import learning_autonomy_energy as energy
from sat_sim.learning_api import learning_router
from scripts import validate_v5_autonomy as audit


def actor(stage, actions):
    schema = joint.SCHEMA if stage == "joint" else task.schema(stage)
    sizes = list(map(len, schema["actions"]))
    dims = [len(schema["features"]), 48, 48, sum(sizes)]
    layers = [
        dict(weight=np.zeros((b, a)).tolist(), bias=[0.0] * b)
        for a, b in zip(dims, dims[1:])
    ]
    for idx, action in enumerate(actions):
        layers[-1]["bias"][sum(sizes[:idx]) + action] = 1.0
    if stage == "joint":
        return dict(version=joint.VERSION, schema=schema, layers=layers)
    return dict(stage=stage, format=task.FORMAT, schema=schema, layers=layers)


def pilot():
    levels = dict(A=[1], B=[1, 1], C=[1, 0, 0], D=[0, 0], E=[0])
    team = {s: dict(actor=actor(s, x)) for s, x in levels.items()}
    return joint.JointCoordinator(actor("F", [7]), team, actor("joint", [1, 1]))


def test_optional_charge_latch_does_not_displace_burn_service_or_reserve():
    p = pilot()
    x = np.zeros(26, np.float32)
    x[9] = 0.8
    x[18:20] = 1.0
    assert p.choose(x) == [5]
    assert p.current["joint"]["new_option"]
    assert p.current["joint"]["base"] == 7
    # Same opportunity, different proposal. The held option avoids a reversal.
    p.preview(x)
    assert p.project(x, [0, 0]) == [5]
    assert not p.current["joint"]["new_option"]
    x[9] = 0.55
    assert p.choose(x) == [7] and p.tracking is None
    x[9] = 0.8
    x[15] = 0.2
    assert p.choose(x) == [6]
    x[17] = 1.0
    assert p.choose(x) == [7]
    x[17] = 0.0
    p.select["E"] = lambda obs: [4]
    assert p.choose(x) == [4]
    x[19] = 0
    p.select["F"] = lambda obs: [6]
    assert p.choose(x) == [6]
    x[9] = 0.22
    assert p.choose(x) == [7] and p.current["reason"] == "reserve"


@pytest.mark.parametrize("rate", [0, -0.019, -0.10, 0.071])
@pytest.mark.parametrize("power", [0, 1, 2])
def test_joint_positive_drive_stays_inside_legacy_authority(rate, power):
    error, omega = np.array([0.5, 0, 0]), np.array([rate, 0, 0])
    votes = dict(A=[1], B=[1, 0], C=[1, 0, power], D=[0, 0])
    peak = h.wheel_reference(votes, error, omega)
    assert 0 <= peak <= np.radians(2) * 10
    for phase in range(4):
        votes["B"][1] = phase
        g = h.wheel_reference(votes, error, omega)
        firm = joint.drive(g, votes, error, omega, 1)
        eco = joint.drive(g, votes, error, omega, 2)
        assert 0 <= eco <= g <= firm <= peak + 1e-12
        if phase == 2:
            assert firm == eco == 0
        if rate <= -0.1:
            assert g == eco


def test_joint_rejects_client_models_and_unpinned_inputs():
    basis = dict(settings=dict(stage="F", delta_km=1), samples=[1001])
    experts = {s: s.lower() * 32 for s in "ABCDE"}
    for req in (
        dict(source="a" * 32, training_seed=12, episodes=30),
        dict(source="../other"),
        dict(actor=actor("joint", [0, 0])),
        dict(training_seed=2, episodes=3),
    ):
        with pytest.raises(ValidationError):
            api.Repeat(**basis, experts=experts, joint=req)
    with pytest.raises(ValidationError):
        api.Repeat(**basis, joint=dict(training_seed=12, episodes=30))
    model = actor("joint", [1, 2])
    x = np.zeros(len(joint.FEATURES))
    assert joint.actor(model)(x) == [1, 2]
    with pytest.raises(ValueError, match="frozen actor"):
        audit.hierarchy.check_network("joint", model, [x], [[1, 0]])
    model["layers"][1]["weight"][0][1] = float("inf")
    with pytest.raises(ValueError, match="coefficients"):
        joint.actor(model)


def teacher_archives(root, *, short_burn=False):
    """Known, small, frozen policy fixtures. Only the joint PPO will be trained here."""
    refs = {}
    for s in "ABCDEF":
        key = refs[s] = s.lower() * 32
        policy = actor(s, [0] * len(task.HEADS[s]))
        if s == "F":
            policy = actor(s, [7])
        if s == "E" and short_burn:
            policy = actor(s, [1])
        prior = actor(s, [0] * len(task.HEADS[s]))
        settings = dict(stage=s, delta_km=1.0)
        data = dict(
            task="autonomy",
            stage=s,
            id=key,
            format=task.FORMAT,
            training=[0.0] * 4,
            training_seed=68,
            seed=199,
            steps=180,
            mission=dict(stage=s),
            policy_source=None,
            cases=[dict(seed=199)],
            settings=settings,
            training_settings=settings,
            policy=dict(
                prior=prior,
                ppo=policy,
                seed=68,
                algorithm="PPO",
                actor_change=2**0.5 if s == "F" else 1.0,
                steps=4 * 180,
                settings=dict(batch_size=180),
            ),
        )
        (root / (key + ".json")).write_text(json.dumps(data))
        with ZipFile(root / (key + ".zip"), "w") as z:
            z.writestr("summary.json", json.dumps(data))
    return refs


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs BSK-RL environment"
)
def test_joint_training_archive_and_frozen_holdout(tmp_path):
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    http = TestClient(app)
    refs = teacher_archives(tmp_path)
    url = "/learning-v5/archives/"
    main = url + refs.pop("F") + "/autonomy"
    base = dict(settings=dict(stage="F", delta_km=1.0), samples=[451], experts=refs)
    train = dict(episodes=4, training_seed=350)
    for invalid in (
        dict(samples=[354]),
        dict(joint=train | dict(training_seed=65)),
        dict(joint=train | dict(training_seed=199)),
    ):
        assert (
            http.post(main, json={**base, "joint": train, **invalid}).status_code == 422
        )
    r = http.post(main, json=base | dict(joint=train))
    assert r.status_code == 200, r.text[:300]
    data = r.json()
    assert data["joint"]["source"] is None
    weights = data["joint"]["actor"]
    assert data["joint"]["actor_change"] > 0
    key = data["id"]
    training = []
    rows = audit.verify(tmp_path / (key + ".zip"), training_rows=training)
    assert len(training) == 8 and len(rows) == 4
    assert all(x["frames"] == 7201 for x in training + rows)
    fixed = base | dict(joint=dict(source=key))
    for n in (68, 199, 350, 352, 451):
        assert http.post(main, json=fixed | dict(samples=[n])).status_code == 422
    r = http.post(main, json=fixed | dict(samples=[599]))
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["joint"] == dict(data["joint"], source=key)
    assert d["joint"]["actor"] == weights
    assert set(d["evaluation"]) == set(task.COOPERATIVE)
    replay = tmp_path / (d["id"] + ".zip")
    checked = audit.verify(replay)
    assert checked[-1]["attitude_steps"] == 1800
    with ZipFile(replay) as z:
        assert len(z.namelist()) == 5
        assert (
            z.read("599/joint.json")
            == http.get(url + d["id"] + "/autonomy/599/joint").content
        )
    # Prior evaluation archives cannot masquerade as training sources.
    assert (
        http.post(
            main, json=fixed | dict(samples=[600], joint=dict(source=d["id"]))
        ).status_code
        == 422
    )
    data["joint"]["actor"]["layers"][0]["bias"][0] += 0.05
    (tmp_path / (key + ".json")).write_text(json.dumps(data))
    assert http.post(main, json=fixed | dict(samples=[600])).status_code == 422
    assert not list(tmp_path.glob("*.partial"))


def reserve_pilot(*, action=2, launch=1.0, daylight=1.0):
    # Deterministic expert votes exercise the boundary before native regressions.
    team = {
        s: dict(actor=actor(s, [action if s == "E" else 0] * len(task.HEADS[s])))
        for s in "ABCDE"
    }
    actor_q = {
        "weights": {
            k: [v] + [0.0] * (len(energy.FEATURES) - 1)
            for k, v in (("launch", launch), ("daylight", daylight))
        }
    }
    return energy.ReserveCoordinator(
        actor("F", [7]), team, actor("joint", [1, 0]), actor_q
    )


def sunlit():
    x = np.zeros(26, np.float32)
    x[7] = x[10] = x[12] = 1
    x[9] = 0.40
    x[18:20] = 1.0
    return x


def test_energy_delays_only_the_first_opportunity_and_never_commands_a_burn():
    p = reserve_pilot()
    x = sunlit()
    assert p.choose(x) == [7]
    decision = p.current["energy"]
    assert (
        decision["stage"] == "launch" and decision["bank"] and decision["proposed"] == 2
    )
    assert decision["value"] == 1 and 0 < decision["entry_s"] < 2000
    x[7] = 0.99
    assert p.choose(x) == [2]
    assert not p.current["energy"]["bank"]
    x[9] = 0.23
    assert p.choose(x) == [7] and p.current["reason"] == "reserve"
    for k, val in [(10, 0.0), (19, 0.24), (18, 0.24)]:
        x = sunlit()
        x[k] = val
        p = reserve_pilot()
        out = p.choose(x)
        assert out == [p.current["energy"]["proposed"]]
        assert p.current["energy"]["stage"] is None
    assert reserve_pilot(launch=-1.0).choose(sunlit()) == [2]


def test_sun_start_keeps_steering_direction_and_energy_authority():
    # A controller that permits half power on the local request only.
    p = reserve_pilot()
    p.select["C"] = lambda state: [1, 0, 1 if state[0] < 0 else 2]
    q = np.array([0.6, 0.3, -0.2])
    omega = np.zeros(3)
    x = sunlit()
    p.choose(x)

    def step(t=4, rate=omega, charge=0.35, solar=0):
        gain = p.steer(q, rate, np.zeros(3), t, 1.2, charge, solar)
        entry = p.current["attitude"][-1]
        return gain, entry.get("sun_step")

    assert step() == (0.0, None)  # Old model, exact direct behaviour.
    p.segmented = True
    gain, log = step()
    assert log["applied"] and log["vote"][2] == 1 and log["direct_gain"] == 0
    increment = q / np.linalg.norm(q) * np.tan(np.radians(8) / 4)
    np.testing.assert_allclose(q * gain, 0.5 * increment)
    assert step(t=0)[1] is None
    assert step(charge=0.249)[1] is None
    assert step(solar=22)[1] is None
    assert step(rate=np.radians([0, 0, 0.5]))[1] is None
    p.select["B"] = lambda state: [1, 2]  # no intervention in braking
    assert step() == (0.0, None)
    p.select["B"] = lambda state: [1, 0]
    p.select["C"] = lambda state: [1, 0, 2]
    gain, log = step()
    assert gain == 0 and not log["applied"]
    x[10] = 0.0
    p.choose(x)
    assert step()[1] is None


def test_shadow_start_only_on_sun_command_facing_away_and_above_reserve():
    p = reserve_pilot(action=0)
    p.prepoint = p.segmented = True
    p.select["C"] = lambda state: [1, 0, 1 if state[0] < 0 else 2]
    x = sunlit()
    x[10] = 0.0
    x[9] = 0.35

    def step(charge=0.35):
        choice = p.choose(x)
        p.steer(np.array([0.7, 0.0, 0.0]), np.zeros(3), np.zeros(3), 4, 1.2, charge, 0)
        return choice, p.current["attitude"][-1].get("sun_step")

    x[22] = 0.5
    assert step() == ([7], None)
    x[22] = 0.05
    assert step(0.24) == ([7], None)
    choice, start = step()
    assert choice == [7] and start["applied"] and start["vote"][2] == 1
    p.select["C"] = lambda state: [1, 0, 2]
    assert not step()[1]["applied"]
    x[19] = 0.0
    p.select["F"] = lambda obs: [6]
    assert step() == ([6], None)


def test_energy_releases_charge_on_service_and_retains_fixed_rule_control():
    x = sunlit()
    x[9] = 0.65
    p = reserve_pilot(action=0)
    assert p.choose(x) == [7] and p.current["energy"]["stage"] == "daylight"
    assert p.choose(x) == [7] and p.current["energy"]["stage"] is None
    p.select["F"] = lambda obs: [6]
    x[19] = 0.0
    assert p.choose(x) == [6] and not p.bank
    x[19] = 1.0
    p.select["F"] = lambda obs: [7]
    assert p.choose(x) == [5] and p.current["energy"]["stage"] is None
    assert reserve_pilot(action=0, daylight=-0.1).choose(x) == [5]
    x[9] = 0.57
    assert p.choose(x) == [7] and p.current["joint"]["tracking"] is None


def test_energy_scenario_and_training_contract():
    cfg = dict(initial_soc=0.45, eclipse_lead_s=320, first_s=1200, spacing_s=160)
    spec = dict(stage="F", delta_km=1.0, energy=cfg)
    req = dict(
        settings=spec,
        samples=[81002],
        experts={s: s.lower() * 32 for s in "ABCDE"},
        joint=dict(source="1" * 32),
        energy=dict(episodes=4, training_seed=71002),
    )
    assert api.Repeat(**req).settings.energy.initial_soc == 0.45
    for method in ("step", "early"):
        trial = api.Scenario(**(spec | dict(energy=cfg | dict(sun_start=method))))
        assert all(
            x["energy"]["sun_start"] == method
            for x in energy.curriculum(18, 12, trial.model_dump(exclude_none=True))
        )
    for diff in (
        dict(initial_soc=0.29),
        dict(blocks=3),
        dict(blocks=True),
        dict(sun_start="force"),
        dict(turn_budget="measured"),
        dict(turn_budget="recovery"),
        dict(turn_budget="current"),
        dict(blocks=2, turn_budget="force"),
        dict(override_w=11),
        dict(eclipse_lead_s=4801),
        dict(first_s=None),
        dict(spacing_s=119),
        dict(first_s=3600, spacing_s=180),
    ):
        with pytest.raises(ValidationError):
            api.Scenario(**(spec | dict(energy=cfg | diff)))
    for diff in (
        dict(joint=None),
        dict(joint=req["energy"]),
        dict(energy=None),
        dict(energy=dict(actor={})),
        dict(settings=dict(stage="F", delta_km=1.0)),
        dict(settings=spec | dict(stage="E")),
    ):
        with pytest.raises(ValidationError):
            api.Repeat(**(req | diff))
    with pytest.raises(ValidationError):
        api.Train(settings=spec, samples=[654], episodes=4, training_seed=901)


@pytest.mark.parametrize("method", ["measured", "recovery", "current"])
def test_continuous_campaign_repeats_windows_but_keeps_one_physical_store(method):
    g = energy.g
    cfg = dict(
        initial_soc=0.38,
        eclipse_lead_s=340,
        blocks=2,
        first_s=1200,
        spacing_s=160,
        turn_budget=method,
    )
    cases = energy.curriculum(18, 12, dict(delta_km=1.0, energy=cfg))
    for trial in cases:
        scenario = trial["energy"]
        assert scenario["blocks"] == 2
        assert scenario["turn_budget"] == method
        targets, stations = g.mission_windows(scenario)
        assert len(targets) == 6 and stations == (4200, 6720, 11400, 13920)
        assert tuple(i + 7200 for i in targets[:3]) == targets[3:]
        assert list(targets) == audit.energy.epochs(scenario)
    assert g.STORAGE_MB == 72 and g.RESERVE == 0.25
    assert g.mission_windows({}) == (g.T_OBS, g.T_DOWN)


def test_shadow_slew_budget_only_defers_before_a_later_campaign():
    x = sunlit()
    x[7], x[9], x[10], x[11], x[12], x[18], x[22] = (
        0.94,
        0.29,
        0,
        0.4,
        -0.917,
        0.65,
        0.99,
    )
    assert energy.return_reserve(x, 5, 7200) is None
    for action in (0, 1, 2, 3, 4, 6, 7):
        assert energy.return_reserve(x, action, 14400) is None
    hold = energy.return_reserve(x, 5, 14400)
    assert 0.20 < hold["projected_soc"] < 0.25
    for changes in ({9: 0.72}, {7: 0.48}, {10: 1.0}, {22: 0.3}, {13: 1, 20: 0.99}):
        y = x.copy()
        for i, value in changes.items():
            y[i] = value
        assert energy.return_reserve(y, 5, 14400) is None


def slow_departure():
    obs = sunlit()
    obs[7], obs[9], obs[10], obs[11], obs[12], obs[18], obs[22] = (
        0.95,
        0.303,
        0,
        0.72,
        -0.694,
        394 / 600,
        1,
    )
    start = obs.copy()
    obs[9], obs[18] = 0.2994, 354 / 600
    obs[22], obs[20] = (1 + np.cos(np.radians([11.36, 79.17]))) / 2
    return start, obs


def test_return_budget_measures_departure_only_and_resets_in_light():
    start, obs = slow_departure()
    track = energy.ReturnTracker()
    assert track.estimate(start, 5, 14400) is None
    estimate = track.estimate(obs, 5, 14400)
    assert np.degrees(estimate["rate_rad_s"]) == pytest.approx(0.284, abs=1e-5)
    assert 440 < estimate["budget_s"] < 445
    assert energy.return_reserve(obs, 5, 14400) is None
    assert energy.return_reserve(obs, 5, 14400, estimate)["projected_soc"] < 0.25
    track.defer(estimate)
    obs[22] = 1
    assert track.estimate(obs, 5, 14400) == dict(estimate, carried=True)
    assert not estimate["carried"]
    obs[10] = 0.1
    assert track.estimate(obs, 7, 14400) is None
    obs[10] = 0
    assert track.estimate(obs, 5, 14400) is None
    obs[22], obs[20] = (1 + np.cos(np.radians([37.69, 52.85]))) / 2
    fast = track.estimate(obs, 5, 14400)
    assert 160 <= fast["budget_s"] < 165
    assert energy.return_reserve(obs, 5, 14400, fast) is None
    for k in (0, 1, 2, 3, 4, 6, 7):
        assert track.estimate(obs, k, 14400) is None
        assert energy.return_reserve(obs, k, 14400, estimate) is None
    assert track.estimate(obs, 5, 7200) is None


def test_archive_reconstructs_shadow_budget_and_rejects_altered_decisions():
    start, obs = slow_departure()
    track = energy.ReturnTracker()
    track.estimate(start, 5, 14400)
    estimate = track.estimate(obs, 5, 14400)
    record = dict(
        energy=dict(actor=dict(weights={})),
        mission=dict(duration_s=14400),
        settings=dict(energy=dict(turn_budget="measured")),
    )
    proposal = dict(proposed=5, stage=None, bank=False)
    held = dict(
        proposal,
        bank=True,
        turn_estimate=estimate,
        return_reserve=energy.return_reserve(obs, 5, 14400, estimate),
    )

    def replay(log):
        checker = audit.energy.Decisions(record)
        assert checker.check_step(start.tolist(), 5, False, False, proposal) == 5
        assert checker.check_step(obs.tolist(), 5, False, False, log) == 7
        return checker

    checker = replay(held)
    carried = dict(held, turn_estimate=dict(estimate, carried=True))
    assert checker.check_step(obs.tolist(), 5, False, False, carried) == 7
    light = obs.tolist()
    light[10] = 0.1
    assert checker.check_step(light, 5, False, False, proposal) == 5
    with pytest.raises(ValueError, match="turn estimate presence"):
        checker.check_step(obs.tolist(), 5, False, False, carried)
    with pytest.raises(ValueError, match="turn estimate presence"):
        replay(proposal)
    with pytest.raises(ValueError, match="stale slew estimate"):
        replay(carried)
    with pytest.raises(ValueError, match="budget for return"):
        replay(dict(held, turn_estimate=dict(estimate, budget_s=160)))
    with pytest.raises(ValueError, match="post-turn reserve"):
        replay(
            dict(held, return_reserve=dict(held["return_reserve"], projected_soc=0.30))
        )


def test_shadow_recovery_needs_energy_risk_and_sustained_loss_of_drive():
    # Two consecutive views of a target well outside the field of view.
    # A normal return at the measured rate would still pass the budget.
    old = sunlit()
    old[7], old[9], old[10], old[11], old[12] = 0.92, 0.3255, 0, 0.075, -0.997
    old[13] = 1
    old[18] = 0
    old[20] = 0.63
    old[22] = (1 + np.cos(np.radians(72.6))) / 2
    now = old.copy()
    now[22] = (1 + np.cos(np.radians(81.1))) / 2
    prior = [{"votes": {"C": [1, 0, 2]}}] * 10

    def evaluate(x, votes, enabled=True, *, current=False):
        tracker = energy.ReturnTracker(recovery=enabled, current=current)
        assert tracker.estimate(old, 5, 14400) is None
        estimate = tracker.estimate(x, 5, 14400)
        return tracker, estimate, tracker.keep_sun(x, estimate, votes)

    assert evaluate(now, prior, False)[2] is None
    assert evaluate(now, prior[:-1])[2] is None
    assert evaluate(now, prior[1:] + [{"votes": {"C": [1, 0, 1]}}])[2] is None
    for i, value in ((9, 0.6), (22, 0.63), (10, 0.2), (7, 0.499)):
        x = now.copy()
        x[i] = value
        assert evaluate(x, prior)[2] is None
    tracker, estimate, hold = evaluate(now, prior)
    assert energy.return_reserve(now, 5, 14400, estimate) is None
    assert hold["projected_soc"] < 0.25
    assert hold["recovery"]["projected_angle_deg"] == pytest.approx(89.6, abs=1e-4)
    assert hold["recovery"]["projected_sun_w"] < 23.2
    tracker.defer(estimate)
    assert tracker.estimate(now, 2, 14400) is None
    assert tracker.estimate(now, 6, 14400) is None
    in_view = now.copy()
    in_view[13] = in_view[20] = 1
    assert tracker.estimate(in_view, 5, 14400) is None
    carried = tracker.estimate(now, 5, 14400)
    assert tracker.keep_sun(now, carried, [])["recovery"]["carried"]
    assert tracker.estimate(sunlit(), 7, 14400) is None
    assert tracker.exposure is None and tracker.held is None

    # Independently reconstruct the trigger from the previous ten C votes.
    report = dict(
        energy=dict(actor=dict(weights={})),
        mission=dict(duration_s=14400),
        settings=dict(energy=dict(turn_budget="recovery")),
    )
    proposal = dict(proposed=5, stage=None, bank=False)
    held = dict(proposal, bank=True, turn_estimate=estimate, return_reserve=hold)

    def check(log, votes):
        checker = audit.energy.Decisions(report)
        assert checker.check_step(old.tolist(), 5, False, False, proposal) == 5
        return checker.check_step(now.tolist(), 5, False, False, log, votes)

    assert check(held, prior) == 7
    with pytest.raises(ValueError, match="unauthorized recovery"):
        check(held, prior[1:])
    fake = dict(hold, recovery=dict(hold["recovery"], projected_sun_w=100.0))
    with pytest.raises(ValueError, match="recovery power"):
        check(dict(held, return_reserve=fake), prior)

    # A single older grant and a current grant are different inputs, even
    # with identical vote counts. Do not change the older archive semantics.
    grant = {"votes": {"C": [1, 0, 1]}}
    expired = [grant] + prior[1:]
    active = prior[:-1] + [grant]
    assert evaluate(now, expired)[2] is None
    assert evaluate(now, active, current=True)[2] is None
    assert evaluate(now, expired[1:], current=True)[2] is None
    _, _, fresh = evaluate(now, expired, current=True)
    assert fresh["recovery"]["restricted_steps"] == 9
    guarded = dict(held, return_reserve=fresh)
    report["settings"]["energy"]["turn_budget"] = "current"
    assert check(guarded, expired) == 7
    with pytest.raises(ValueError, match="unauthorized recovery"):
        check(guarded, active)
    with pytest.raises(ValueError, match="interval count"):
        check(guarded, prior)
    for i, value in ((9, 0.6), (22, 0.63), (10, 0.2), (7, 0.499)):
        x = now.copy()
        x[i] = value
        assert evaluate(x, expired, current=True)[2] is None


def test_energy_fitted_values_use_paired_causal_decisions_and_fold_exclusion():
    rng = np.random.default_rng(33)
    trials = []
    for _ in range(6):
        features = rng.normal(size=(3, len(energy.FEATURES))).tolist()
        choices = {
            a + b: dict(launch=features[0], daylight=features[int(a) + 1])
            for a in "01"
            for b in "01"
        }
        trials.append(
            dict(
                decisions=choices,
                utilities={p: float(rng.normal() * 3) for p in choices},
            )
        )
    actual = energy.fit(trials)["weights"]
    alternate = audit.energy.refit(trials)
    for k in actual:
        np.testing.assert_allclose(actual[k], alternate[k], rtol=1e-10)
    for row in trials:
        row["utilities"] = {k: v + 17.0 for k, v in row["utilities"].items()}
    invariant = energy.fit(trials)["weights"]
    for k in actual:
        np.testing.assert_allclose(actual[k], invariant[k], rtol=1e-10)


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs BSK-RL environment"
)
def test_energy_rollouts_and_frozen_web_reruns(tmp_path):
    app = FastAPI()
    app.include_router(learning_router(tmp_path))
    http = TestClient(app)
    refs = teacher_archives(tmp_path, short_burn=True)
    prefix = "/learning-v5/archives/"
    main = prefix + refs.pop("F") + "/autonomy"
    base = dict(settings=dict(stage="F", delta_km=1.0), samples=[445], experts=refs)
    r = http.post(main, json=base | dict(joint=dict(episodes=4, training_seed=342)))
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    fixed = base | dict(
        joint=dict(source=j["id"]),
        samples=[600],
        settings=dict(
            stage="F",
            delta_km=-1.0,
            energy=dict(
                initial_soc=0.42, eclipse_lead_s=320, first_s=1120, spacing_s=120
            ),
        ),
    )
    req = fixed | dict(energy=dict(episodes=4, training_seed=540))
    for bad in (
        dict(samples=[541]),
        dict(samples=[445]),
        dict(energy=dict(episodes=4, training_seed=344)),
        dict(energy=dict(episodes=4, training_seed=198)),
    ):
        assert http.post(main, json=req | bad).status_code == 422
    response = http.post(main, json=req)
    assert response.status_code == 200, response.text[:300]
    model = response.json()
    key = model["id"]
    assert model["joint"] == dict(j["joint"], source=j["id"])
    assert not model["energy"]["source"] and len(model["energy"]["history"]) == 4
    assert set(model["evaluation"]) == set(task.ENERGY)
    trained = []
    rows = audit.verify(tmp_path / (key + ".zip"), training_rows=trained)
    assert len(rows) == 4 and 8 <= len(trained) <= 16
    assert all(r["peak_light_residual"] < 1e-7 for r in rows + trained)
    assert all(r["frames"] == r["elapsed_s"] + 1 for r in rows + trained)
    trial = fixed | dict(energy=dict(source=key))
    for sample in (68, 199, 345, 445, 540, 541, 544, 600):
        assert http.post(main, json=trial | dict(samples=[sample])).status_code == 422
    result = http.post(
        main,
        json=trial
        | dict(
            samples=[633],
            settings=dict(
                stage="F",
                delta_km=1.0,
                energy=dict(initial_soc=0.35, eclipse_lead_s=50),
            ),
        ),
    )
    assert result.status_code == 200, result.text[:300]
    d = result.json()
    assert d["energy"] == dict(model["energy"], source=key)
    assert d["mission"]["target_epochs_s"] == [1280, 3160, 5440]
    path = tmp_path / (d["id"] + ".zip")
    assert len(audit.verify(path)) == 4
    with ZipFile(path) as z:
        for branch in task.ENERGY:
            assert (
                z.read("633/" + branch + ".json")
                == http.get(prefix + d["id"] + "/autonomy/633/" + branch).content
            )
    assert (
        http.post(
            main, json=trial | dict(samples=[640], energy=dict(source=d["id"]))
        ).status_code
        == 422
    )
    extended = http.post(
        main,
        json=trial
        | dict(
            samples=[680],
            settings=dict(
                stage="F",
                delta_km=-1.0,
                energy=dict(
                    initial_soc=0.60,
                    eclipse_lead_s=500,
                    sun_start="step",
                    turn_budget="recovery",
                    first_s=1200,
                    spacing_s=160,
                    blocks=2,
                ),
            ),
        ),
    )
    assert extended.status_code == 200, extended.text[:300]
    follow = extended.json()
    assert follow["energy"] == d["energy"] and follow["mission"]["duration_s"] == 14400
    assert follow["mission"]["storage_mb"] == 72 and follow["steps"] == 360
    assert len(follow["mission"]["target_epochs_s"]) == 6
    continuous = tmp_path / (follow["id"] + ".zip")
    rows = audit.verify(continuous)
    assert len(rows) == 4 and all(r["frames"] == 14401 or r["stopped"] for r in rows)
    assert all(r["peak_soc_residual"] < 1e-9 for r in rows)
    long = next(row for row in rows if not row["stopped"])
    assert long["full_shadows"] >= 2
    # Changing just the first frame of the second block must fail the
    # independent energy balance, even if the aggregate still matches.
    with ZipFile(continuous) as z:
        trace = json.loads(z.read("680/" + long["arm"] + ".json"))
    assert long["soc_7200"] == trace["frames"][7200]["soc"]
    trace["frames"][7200]["soc"] -= 0.001
    with pytest.raises(ValueError, match="battery state"):
        audit.orbit(
            follow,
            follow["cases"][0],
            long["arm"],
            trace,
            lambda k: np.asarray([f[k] for f in trace["frames"]]),
        )
    model["energy"]["actor"]["weights"]["launch"][0] += 0.5
    model["energy"]["sha256"] = h.fingerprint(model["energy"]["actor"])
    with pytest.raises(ValueError, match="Energy policy mismatch"):
        api.validate_energy(model["energy"], model["settings"])
    (tmp_path / (key + ".json")).write_text(json.dumps(model))
    assert http.post(main, json=trial | dict(samples=[640])).status_code == 422
    assert not list(tmp_path.glob("*.partial"))
