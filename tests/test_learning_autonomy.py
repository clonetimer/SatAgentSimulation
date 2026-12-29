"""V5 RL-A to RL-F. The ordinary tests run without Basilisk, torch or SB3."""

import copy
import json
import os
from zipfile import ZipFile

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import numpy as np
from pydantic import ValidationError
import pytest

from sat_sim import learning_autonomy as task
from sat_sim import learning_autonomy_api as api
from sat_sim import learning_autonomy_hierarchy as hierarchy
from sat_sim import learning_autonomy_guidance as guidance
from sat_sim.learning_api import learning_router
from scripts import replay_v5_autonomy_controls as isolate
from scripts import validate_v5_autonomy as audit
from scripts import validate_v5_autonomy_history as comparison


def scenario(stage):
    if stage in "EF":
        return dict(stage=stage, delta_km=1)
    item = dict(stage=stage, targets_deg=[[0, 0, 150]], window_s=120, profile="normal")
    if stage == "C":
        item.update(initial_soc=0.35)
    if stage == "D":
        item.update(fault=dict(wheel=3, start_s=16, end_s=100))
    return item


@pytest.mark.parametrize("stage", task.STAGES)
def test_schema_and_deterministic_action_heads(stage):
    spec = api.Train(
        training_seed=2025, episodes=4, samples=[6060], settings=scenario(stage)
    )
    assert api.inputs(spec, None)["settings"] == scenario(stage)
    desc = task.schema(stage)
    groups = desc["actions"]
    dims = [len(desc["features"]), 48, 48, sum(map(len, groups))]
    layers = [
        dict(weight=np.zeros((b, a)), bias=np.arange(b)) for a, b in zip(dims, dims[1:])
    ]
    policy = dict(format=task.FORMAT, stage=stage, schema=desc, layers=layers)
    obs = np.zeros(dims[0])
    actor = task.actor(policy, stage)
    assert task.decision(stage, actor(obs)) == [g[-1] for g in groups]
    audit.hierarchy.check_network(stage, policy, [obs], [actor(obs)])
    with pytest.raises(ValueError, match="frozen actor"):
        audit.hierarchy.check_network(stage, policy, [obs], [[0] * len(groups)])
    with pytest.raises(ValueError, match="action head"):
        audit.hierarchy.check_network(stage, policy, [obs], [[*actor(obs), 0]])
    with pytest.raises(ValueError, match="observation"):
        actor(np.full_like(obs, np.nan))
    with pytest.raises(ValueError, match="Invalid decision"):
        task.decision(stage, [-1] * len(groups))
    with pytest.raises(ValueError, match="Invalid decision"):
        task.decision(stage, [True] * len(groups))
    with pytest.raises(ValueError, match="contract"):
        task.actor(policy, "B" if stage == "A" else "A")
    layers[1]["bias"] = np.full(48, np.inf)
    with pytest.raises(ValueError, match="coefficients"):
        task.actor(policy, stage)


@pytest.mark.parametrize(
    "stage,change",
    [
        ("A", dict(profile="wat")),
        ("A", dict(targets_deg=[[0, 91, 90]])),
        ("B", dict(initial_soc=0.7)),
        ("B", dict(targets_deg=[])),
        ("C", dict(initial_soc=0.29)),
        ("C", dict(initial_soc=float("nan"))),
        ("C", dict(wheel_share=0)),
        ("D", dict(fault=dict(wheel=4, start_s=8, end_s=12))),
        ("D", dict(fault=dict(wheel=1, start_s=10, end_s=36))),
        ("D", dict(fault=dict(wheel=1, start_s=100, end_s=100))),
        ("D", dict(fault=dict(wheel=1, start_s=100, end_s=120))),
        ("E", dict(delta_km=0.3)),
        ("F", dict(delta_km=-2.1)),
        ("F", dict(targets_deg=[[0, 1, 2]])),
    ],
)
def test_reject_misplaced_parameters_and_invalid_windows(stage, change):
    with pytest.raises(ValidationError):
        api.Scenario(**(scenario(stage) | change))


def test_holdout_validation_without_native_environment():
    s = scenario("B")
    for numbers in ([], [False], [1] * 2, list(range(11))):
        with pytest.raises(ValidationError):
            api.Repeat(settings=s, samples=numbers)
    for n in range(13):
        with pytest.raises(HTTPException, match="训练"):
            api.inputs(
                api.Train(
                    settings=s, samples=[117 + n], training_seed=117, episodes=12
                ),
                None,
            )
    for kwargs in (
        dict(task="momentum"),
        dict(stage="D"),
        dict(policy_source="1" * 32),
    ):
        parent = dict(task="autonomy", stage="B", format=task.FORMAT) | kwargs
        with pytest.raises(HTTPException, match="训练归档"):
            api.inputs(api.Repeat(settings=s, samples=[99]), parent)


def test_work_penalty_is_not_paid_twice_and_energy_scarcity_matters():
    terms = dict(
        tracking=-1, holding=-0.4, energy=-0.1, damping=-0.1, rods=-0.02, cmg=-0.05
    )
    assert task.stage_reward("A", terms, 0.002, 0.75, 0)["wheel_work"] == 0
    assert (
        task.stage_reward("A", terms, 0.10, 0.75, 0)["wheel_work"]
        < task.stage_reward("A", terms, 0.01, 0.75, 0)["wheel_work"]
        < 0
    )
    assert (
        task.stage_reward("C", terms, 0.04, 0.32, 0)["reserve"]
        < task.stage_reward("C", terms, 0.04, 0.8, 0)["reserve"]
    )
    assert task.stage_reward("B", terms, 0.04, 0.32, 0)["agility"] == pytest.approx(
        -0.28
    )
    assert task.stage_reward("D", terms, 0.04, 0.32, 0.5)[
        "continuity"
    ] == pytest.approx(-0.7)
    assert "continuity" not in terms
    # Net storage is priced once, using the charge at the start of the step.
    low = task.stage_reward("C", terms, 0.02, 0.351, 0, previous_soc=0.35)
    high = task.stage_reward("C", terms, 0.02, 0.801, 0, previous_soc=0.8)
    assert "reserve" not in low and low["balance"] == pytest.approx(1.08)
    assert low["balance"] == pytest.approx(3 * high["balance"])
    assert (
        task.stage_reward("C", terms, 0.02, 0.35, 0, previous_soc=0.35)["balance"] == 0
    )
    assert (
        task.stage_reward("C", terms, 0.02, 0.34, 0, previous_soc=0.35)["balance"] < 0
    )


@pytest.mark.parametrize("episodes", [4, 12, 30])
def test_orbit_course_separates_the_requested_target_from_transfer_practice(episodes):
    changes = guidance.orbit_deltas(4201, -1.37, episodes)
    assert changes == guidance.orbit_deltas(4201, -1.37, episodes)
    assert changes != guidance.orbit_deltas(4202, -1.37, episodes)
    assert len(changes) == episodes
    assert all(d == -1.37 for d in changes[::3])
    assert all(0.5 <= d <= 2 for d in changes[1::3])
    assert all(-2 <= d <= -0.5 for d in changes[2::3])
    assert task.curriculum_for("A") is None and task.curriculum_for("D") is None
    assert task.curriculum_for("C") == task.PHASE_CURRICULUM


@pytest.mark.parametrize("stage", ["E", "F"])
def test_synthetic_coverage_of_high_circular_injections_and_partial_delivery(stage):
    x, y = guidance.orbit_examples(np.random.default_rng(1210), stage, 8192)
    assert x.shape == (8192, len(task.schema(stage)["features"]))
    assert np.all(np.isfinite(x))
    # Large changes with nearly circular initial orbits must have a useful
    # direction. The current pointing activity can override thrust in F.
    for sign, choice in ((1, 2), (-1, 4)):
        first = (sign * x[:, 0] > 1.5) & (x[:, 6] < 0.1)
        assert np.count_nonzero(first) > 80
        assert np.count_nonzero(first & (y[:, 0] == choice)) > 60
    if stage == "F":
        assert np.allclose(x[:, 15] + x[:, 17], x[:, 16])
        residual = (x[:, 15] > 0) & (x[:, 15] < 1 / 3) & (x[:, 19] == 0)
        assert np.count_nonzero(residual) > 30
        assert np.all(y[residual, 0] == 6)


def test_mission_clock_preserves_telemetry_and_resolves_short_windows_and_residual_data():
    x = np.zeros((3, len(task.schema("F")["features"])), dtype=np.float32)
    x[:, 15] = np.array([0.0, 3.0, 48.0]) / guidance.STORAGE_MB
    x[:, 18:20] = np.array([[0, 120], [4, 20], [300, 1]]) / 600.0
    raw = x.copy()
    model = task.mission_features(x)
    np.testing.assert_array_equal(x, raw)
    np.testing.assert_array_equal(model[:, :-3], x)
    np.testing.assert_allclose(
        model[:, -3:], [[1, 0, 0], [0.9, 0.5, 0.25], [0, 0.975, 1]], atol=1e-6
    )
    np.testing.assert_array_equal(task.mission_features(x[1]), model[1])
    assert model.dtype == np.float32


def test_mission_input_isolation_keeps_raw_observations_and_checkpoint():
    width = len(task.schema("F")["features"])
    raw = np.arange(2 * (width + 3)).reshape(2, -1)
    first = {"weight": raw.tolist(), "bias": [1, 2]}
    source = {"stage": "F", "feature_map": task.MISSION_MAP, "layers": [first, {}]}
    for windows in (True, False):
        for ready in (True, False):
            clone = isolate.mission_actor(source, windows, ready)
            expected = raw.copy()
            if not windows:
                expected[:, width : width + 2] = 0
            if not ready:
                expected[:, width + 2] = 0
            assert clone["layers"][0] == {"weight": expected.tolist(), "bias": [1, 2]}
            assert source["layers"][0]["weight"] == raw.tolist()
    with pytest.raises(ValueError, match="decision-window"):
        isolate.mission_actor(dict(source, feature_map=None), True, True)


def test_capture_and_delivery_are_independent_gates():
    wanted = dict(stage="F", capacity_wh=80)
    frames = [
        dict(
            seconds=j,
            inside=True,
            soc=0.7,
            solar_w=0,
            thrust_n=0,
            error_deg=0,
            rate_dps=0,
            axis_error_m=0,
            radial_error_m=0,
            ecc_amplitude_m=0,
            fuel_used_g=0,
            fuel_left_g=2000,
            dv_mps=0,
            generated_mb=72,
            delivered_mb=71.7,
            backlog_mb=0.3,
            full_deliveries=2,
        )
        for j in range(121)
    ]

    def summary():
        return guidance.summarize(wanted, frames, [dict(cumulative=3)], None)

    assert summary()["orbit_success"] and not summary()["success"]
    frames[-1].update(delivered_mb=72, backlog_mb=0, full_deliveries=3)
    assert summary()["success"] and summary()["captured_s"] == 0
    frames[0]["inside"] = False
    assert not summary()["orbit_success"] and not summary()["success"]
    v = guidance.score_terms(
        "F", 120, 0, 0, 2, 1, True, True, 0, 0.3, 0, 0.36, 0.1, 20, False
    )
    assert v["fuel"] < 0 and v["data"] > 0 and not v["delivery"]
    assert v["reserve"] < 0 and v["power"] < 0
    for delta, expected in ((-1000, 4), (1000, 2), (0, 0)):
        vec = guidance.orbit_obs(delta, 0, 0, 7200, 2, 0.6, 1, 0.2)
        assert guidance.reference(vec) == expected
        vec[9] = 0.23
        assert guidance.reference(vec) == 0
        assert guidance.reference([*vec, *([0] * 13)]) == 7


def test_aggregate_pairs_only_common_legs():
    def row(a, b):
        return dict(
            success=b is not None,
            passed=1 + int(b is not None),
            leg_count=2,
            stopped=False,
            legs=[dict(settled_s=t) for t in [a, b]],
        )

    metrics = task.aggregate(
        "A", [dict(rule=row(50, 100), prior=row(51, None), ppo=row(52, 70))]
    )
    assert metrics["rule"]["matched_s"] == 50 and metrics["ppo"]["matched_s"] == 52
    assert metrics["prior"]["common_legs"] == 1 and metrics["prior"]["passed"] == 1


def test_holdout_cohorts_split_profiles_count_shared_seeds_and_exclude_training():
    def trial(source, seed, profile="normal"):
        settings = scenario("A")
        row = dict(
            success=True,
            stopped=False,
            passed=1,
            leg_count=1,
            legs=[dict(settled_s=40)],
        )
        report = dict(
            stage="A",
            training_seed=seed,
            policy_source=source,
            training_settings=settings,
            settings=settings | dict(profile=profile),
            training=[0.1] * 4,
            policy={},
            packages={"bsk-rl": "1.4.0"},
            cases=[dict(seed=500, **{arm: row for arm in task.ARMS})],
        )
        traces = [
            dict(
                arm=a,
                frames=241,
                decisions=30,
                changed_vs_prior=3,
                comparable_score=-1,
                solar_wh=1,
                load_wh=1.1,
                net_wh=-0.1,
                clipped_wh=0,
            )
            for a in task.ARMS
        ]
        return report, traces

    runs = [
        trial(None, 10),
        trial("first", 10),
        trial("second", 20),
        trial("second", 20, "preloaded"),
    ]
    stats = audit.group_holdouts(runs)
    assert len(stats) == 6
    normal, high = [s for s in stats if s["arm"] == "ppo"]
    assert normal["unique_holdouts"] == 1 and normal["count"] == 2
    assert normal["training_seeds"] == "10 20"
    assert normal["net_wh"] == -0.1
    assert normal["sequences_changed"] == 2 and normal["changed_vs_prior"] == 6
    assert high["success"] == 1 and high["frames"] == 241
    assert high["training_settings"] != high["settings"]
    with pytest.raises(ValueError, match="duplicate training"):
        audit.group_holdouts(runs + [trial("another_archive", 20)])


@pytest.mark.parametrize(
    "stage,control,expected",
    [("B", [1, 2], [1, 0]), ("C", [1, 3, 2], [1, 3, 0]), ("D", [1, 2], [1, 0])],
)
def test_fixed_schedule_ablation_changes_only_one_channel(stage, control, expected):
    original = control.copy()
    disabled = isolate.disable(stage, control)
    assert disabled == expected and control == original
    assert task.decision(stage, disabled)[0] == "cmg"


def test_wheel_load_ablation_only_masks_the_actor_input():
    measurement = np.arange(len(task.ATT_OBS), dtype=np.float32) + 1
    original = measurement.copy()
    masked = isolate.mask_wheel_load(measurement)
    np.testing.assert_array_equal(
        np.flatnonzero(masked != measurement), [task.ATT_OBS.index("wheel_load")]
    )
    assert masked[task.ATT_OBS.index("wheel_load")] == 0
    np.testing.assert_array_equal(measurement, original)


def test_curriculum_pairs_require_identical_reference_and_concurrent_legs(tmp_path):
    paths = {}
    trials = []
    for idx, version in enumerate(["initial", "current"]):
        run = dict(
            legs=[dict(settled_s=32.5), dict(settled_s=61)], passed=2, leg_count=2
        )
        case = dict(seed=123, **{a: copy.deepcopy(run) for a in task.ARMS})
        case["ppo"]["legs"][0]["settled_s"] = 30 - idx
        if idx == 0:
            case["ppo"]["legs"][1]["settled_s"] = None
            case["ppo"]["passed"] = 1
        report = dict(
            id=version,
            training_seed=10,
            training=[0.0] * 4,
            stage="C",
            packages={},
            policy_source="frozen",
            mission=dict(initial_soc=0.5),
            training_settings=scenario("C"),
            settings=scenario("C"),
            cases=[case],
            policy=dict(curriculum=task.PHASE_CURRICULUM) if idx else {},
        )
        rows = [
            dict(
                arm=a, seed=123, total_wh=2, solar_wh=1, net_wh=-1, comparable_score=4.5
            )
            for a in task.ARMS
        ]
        paths[version] = tmp_path / (version + ".zip")
        with ZipFile(paths[version], "w") as z:
            z.writestr(
                "123/rule.json",
                json.dumps(
                    dict(
                        frames=[{"soc": 0.5}],
                        actions=[dict(choice=[0, 0, 0], observation=[0], reward=idx)],
                    )
                ),
            )
        trials.append((report, rows))
    (pair,) = audit.curriculum_pairs(trials, paths)
    assert pair["common_legs"] == 1
    assert pair["ppo_v1_settled_s"] == 30 and pair["ppo_v2_settled_s"] == 29
    with pytest.raises(ValueError, match="unmatched"):
        audit.curriculum_pairs(trials[:1], paths)
    with ZipFile(paths["current"], "w") as z:
        z.writestr("123/rule.json", json.dumps(dict(frames=[{"soc": 0.6}])))
    with pytest.raises(ValueError, match="reference physics"):
        audit.curriculum_pairs(trials, paths)


def test_saved_inventory_rejects_duplicates_and_wrong_files(tmp_path):
    key = "c" * 32
    bundle = tmp_path / f"v5-autonomy-{key}.zip"
    summary = dict(
        stage="F",
        id=key,
        policy={},
        training_seed=221,
        policy_source=None,
        training=[],
        cases=[dict(seed=550)],
        settings=scenario("F"),
    )
    with ZipFile(bundle, "w") as z:
        z.writestr("summary.json", json.dumps(summary))
    row = audit.inventory(bundle, summary, [dict(frames=5, decisions=1)])
    index = tmp_path / "archives.csv"
    audit.write_table(index, [row])
    assert audit.indexed_archives(index, tmp_path)[0] == [bundle]
    audit.write_table(index, [row, row])
    with pytest.raises(ValueError, match="duplicate archive"):
        audit.indexed_archives(index, tmp_path)
    audit.write_table(index, [row | dict(sha256="f" * 64)])
    with pytest.raises(ValueError, match="digest mismatch"):
        audit.indexed_archives(index, tmp_path)
    audit.write_table(index, [row | dict(archive="../bad")])
    with pytest.raises(ValueError, match="invalid archive id"):
        audit.indexed_archives(index, tmp_path)


def test_history_repricing_keeps_the_control_trace_fixed():
    old = dict(
        seed=20,
        frames=[dict(seconds=0, wheel_w=[1, 2, 3])],
        actions=[dict(terms={"tracking": -1}, reward=-1, cumulative=-1)],
    )
    new = copy.deepcopy(old)
    new["actions"][0].update(
        terms={"tracking": -1, "wheel_work": -0.5}, reward=-1.5, cumulative=-1.5
    )
    new["frames"][0]["extra_field"] = 10
    comparison.same_control(old, new)
    new["actions"][0]["terms"]["tracking"] = -2
    with pytest.raises(ValueError, match="base reward"):
        comparison.same_control(old, new)
    new["frames"][0]["wheel_w"][0] += 1
    with pytest.raises(ValueError, match="fixed threshold frame"):
        comparison.same_control(old, new)


def client(root):
    app = FastAPI()
    app.include_router(learning_router(root))
    return TestClient(app)


def test_no_worker_no_publication_and_no_cross_family_zip(tmp_path, monkeypatch):
    monkeypatch.delenv("SAT_SIM_RL_PYTHON", raising=False)
    http = client(tmp_path)
    req = dict(training_seed=5, settings=scenario("C"), samples=[15], episodes=4)
    assert http.post("/learning-v5/autonomy", json=req).status_code == 503
    assert not list(tmp_path.glob("*.zip"))
    for name, family in (("a", "autonomy"), ("b", "momentum")):
        path = tmp_path / (name * 32 + ".json")
        path.write_text(json.dumps({"task": family}))
        with ZipFile(path.with_suffix(".zip"), "w") as z:
            z.writestr("summary.json", path.read_bytes())
        uri = "/learning-v5/archives/" + path.stem
        assert http.get(uri + "/" + family + ".zip").status_code == 200
        if family != "autonomy":
            assert http.get(uri + "/autonomy/7/ppo/contrast").status_code == 404
        assert (
            http.get(
                uri + ("/momentum.zip" if family == "autonomy" else "/autonomy.zip")
            ).status_code
            == 404
        )


def test_same_observation_contrast_is_read_only_and_rejects_changed_actions(tmp_path):
    # Only the PPO trajectory exists here. The prior actor responds to feature
    # zero, while the PPO head always requests a wheel by the tie-breaking rule.
    width = len(task.schema("A")["features"])
    weights = []
    for n, m in [(width, 48), (48, 48), (48, 2)]:
        w = np.zeros((m, n))
        w[0 if m == 48 else 1, 0] = 1
        weights.append(dict(weight=w.tolist(), bias=[0.0] * m))
    prior = dict(format=task.FORMAT, stage="A", schema=task.schema("A"), layers=weights)
    ppo = copy.deepcopy(prior)
    ppo["layers"][-1]["weight"][1][0] = 0
    key = "e" * 32
    path = tmp_path / (key + ".json")
    bundle = path.with_suffix(".zip")
    report = dict(
        task="autonomy",
        stage="A",
        id=key,
        cases=[dict(seed=3)],
        policy=dict(prior=prior, ppo=ppo),
        steps=2,
    )
    path.write_text(json.dumps(report), encoding="utf8")
    trace = dict(
        seed=3,
        stage="A",
        strategy="ppo",
        actions=[
            dict(
                observation=[x] + [0.0] * (width - 1),
                seconds=4 * i,
                choice=[0],
                commands=["rw"],
            )
            for i, x in enumerate((-0.5, 0.5))
        ],
    )

    def save():
        with ZipFile(bundle, "w") as z:
            z.writestr("summary.json", path.read_bytes())
            z.writestr("3/ppo.json", json.dumps(trace))

    save()
    original = bundle.read_bytes()
    http = client(tmp_path)
    uri = f"/learning-v5/archives/{key}/autonomy/3/ppo/contrast"
    assert http.get(uri).json() == {
        "steps": 2,
        "changes": [{"step": 1, "prior": ["cmg"]}],
    }
    assert bundle.read_bytes() == original
    trace["actions"][0].update(choice=[1], commands=["cmg"])
    save()
    assert http.get(uri).status_code == 409
    assert http.get(uri.removesuffix("/contrast")).json() == trace


def tamper(path, member, patch):
    other = path.with_name("changed.zip")
    with ZipFile(path) as src, ZipFile(other, "w") as dst:
        for name in src.namelist():
            b = src.read(name)
            if name == member:
                obj = json.loads(b)
                patch(obj)
                b = json.dumps(obj)
            dst.writestr(name, b)
    return other


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs separate BSK-RL")
@pytest.mark.parametrize("stage", task.STAGES)
def test_actor_response_end_to_end(stage, tmp_path):
    http = client(tmp_path)
    base = "/learning-v5"
    req = dict(training_seed=1402, episodes=4, samples=[5403], settings=scenario(stage))
    reply = http.post(base + "/autonomy", json=req)
    assert reply.status_code == 200, reply.text[:250]
    first = reply.json()
    assert first["policy"]["actor_change"] > 0 and not first["policy_source"]
    assert first["policy"]["steps"] == first["steps"] * 4
    if stage in ("B", "C"):
        assert first["mission"]["curriculum"] == task.PHASE_CURRICULUM
        assert first["policy"]["curriculum"] == task.PHASE_CURRICULUM
    if stage in "EF":
        assert first["mission"]["curriculum"] == task.ORBIT_CURRICULUM
        for branch in ("prior", "ppo"):
            assert first["policy"][branch].get("feature_map") == (
                task.MISSION_MAP if stage == "F" else None
            )
        assert first["policy"]["training_deltas_km"] == pytest.approx(
            guidance.orbit_deltas(1402, 1, 4), abs=1e-10
        )
        assert (
            first["mission"]["target_axis_m"]
            == first["mission"]["initial_axis_m"] + 1000
        )
    uri = base + "/archives/" + first["id"]
    repeat = dict(settings=copy.deepcopy(req["settings"]), samples=[6403])
    for n in (1403, 5403):
        assert (
            http.post(uri + "/autonomy", json=repeat | dict(samples=[n])).status_code
            == 422
        )
    assert http.post(uri + "/evaluate", json={"seed": 6403}).status_code == 422
    assert http.get(uri + "/momentum.zip").status_code == 404
    if stage in "EF":
        repeat["settings"]["delta_km"] = -1
    elif stage == "D":
        repeat["settings"]["fault"].update(wheel=1, start_s=8)
        repeat["settings"]["targets_deg"] = [[120, 0, 0]]
    elif stage == "C":
        repeat["settings"]["initial_soc"] = 0.45
    elif stage == "A":
        repeat["settings"]["profile"] = "preloaded"
    reply = http.post(uri + "/autonomy", json=repeat)
    assert reply.status_code == 200, reply.text[:250]
    second = reply.json()
    assert (
        second["policy_source"] == first["id"] and second["policy"] == first["policy"]
    )
    assert (
        first["settings"] == second["training_settings"]
        and second["settings"] == repeat["settings"]
    )
    if stage in "EF":
        assert (
            second["mission"]["target_axis_m"]
            == second["mission"]["initial_axis_m"] - 1000
        )
        assert (
            second["policy"]["training_deltas_km"]
            == first["policy"]["training_deltas_km"]
        )
    assert http.get(base + "/progress").json()["busy"] is False
    records = http.get(base + "/archives").json()
    assert len(records) == 2 and all(item["stage"] == stage for item in records)
    expected = {r["id"]: r["settings"] for r in (first, second)}
    assert {r["id"]: r["scenario"] for r in records} == expected
    assert all(r["curriculum"] == first["policy"].get("curriculum") for r in records)
    folder = tmp_path / "export"
    folder.mkdir()
    for report in [first, second]:
        key = report["id"]
        prefix = base + "/archives/" + key
        assert http.get(prefix).json() == report
        zipfile = folder / ("v5-autonomy-" + key + ".zip")
        data = http.get(prefix + "/autonomy.zip")
        assert data.status_code == 200
        zipfile.write_bytes(data.content)
        rows = audit.verify(zipfile)
        assert len(rows) == 3
        manifest = audit.inventory(zipfile, report, rows)
        assert manifest["frames"] == sum(row["frames"] for row in rows)
        assert len(manifest["sha256"]) == 64
        cohorts = audit.group_holdouts([(report, rows)])
        assert len(cohorts) == (0 if report is first else 3)
        assert http.get(prefix + "/autonomy/50/ppo").status_code == 404
        assert http.get(prefix + "/autonomy/50/ppo/contrast").status_code == 404
        with ZipFile(zipfile) as z:
            for arm in task.ARMS:
                label = str(report["seed"]) + "/" + arm
                raw = http.get(prefix + "/autonomy/" + label)
                assert raw.content == z.read(label + ".json")
                trace = raw.json()
                assert len(trace["actions"]) == report["steps"]
                if arm == "ppo":
                    pick = task.actor(report["policy"]["prior"], stage)
                    changes = [
                        dict(step=i, prior=task.decision(stage, pick(a["observation"])))
                        for i, a in enumerate(trace["actions"])
                        if pick(a["observation"]) != a["choice"]
                    ]
                    assert http.get(
                        prefix + "/autonomy/" + label + "/contrast"
                    ).json() == dict(steps=report["steps"], changes=changes)
                if stage == "C":
                    assert all(
                        "balance" in a["terms"] and "reserve" not in a["terms"]
                        for a in trace["actions"]
                    )
                if stage == "D":
                    outage = report["settings"]["fault"]
                    off = [f for f in trace["frames"] if f["offline_wheel"]]
                    assert off[0]["seconds"] == outage["start_s"]
                    assert off[-1]["seconds"] + 0.5 == outage["end_s"]
                    assert all(f["motor_nm"][outage["wheel"] - 1] == 0 for f in off)
                if stage in "EF":
                    assert len(trace["frames"]) == 7201 and len(trace["actions"]) == 180
    assert (
        http.post(
            base + "/archives/" + second["id"] + "/autonomy",
            json=repeat | dict(samples=[6404]),
        ).status_code
        == 422
    )
    member = "6403/ppo.json"
    if stage == "A":
        changed = tamper(zipfile, member, lambda tr: tr["frames"][8].update(total_wh=9))
        with pytest.raises(ValueError, match="integral of power"):
            audit.verify(changed)
    elif stage == "B":
        changed = tamper(
            zipfile, member, lambda tr: tr["actions"][0].update(commands=["fine"])
        )
        with pytest.raises(ValueError, match="action names"):
            audit.verify(changed)
    elif stage == "F":
        changed = tamper(
            zipfile, member, lambda tr: tr["actions"][0].update(cumulative=9)
        )
        with pytest.raises(ValueError, match="episode reward"):
            audit.verify(changed)


def test_hierarchy_requires_distinct_training_archives_and_rl_f():
    ids = {s: s.lower() * 32 for s in hierarchy.EXPERTS}
    base = dict(settings=scenario("F"), samples=[6000])
    assert api.Repeat(**base, experts=ids).experts == ids
    for invalid in (
        {},
        ids | dict(E=ids["A"]),
        ids | dict(E="../other"),
        ids | dict(F="f" * 32),
        ids | dict(A={"layers": []}),
    ):
        with pytest.raises(ValidationError):
            api.Repeat(**base, experts=invalid)
    with pytest.raises(ValidationError):
        api.Repeat(settings=scenario("E"), samples=[6000], experts=ids)
    with pytest.raises(ValidationError):
        api.Train(**base, training_seed=46, episodes=4, experts=ids)


def test_hierarchy_reserves_and_reference_are_distinct_from_thrust():
    x = np.zeros(len(task.schema("F")["features"]))
    x[18:20] = 1
    assert hierarchy.combine(x, 5, 4) == (7, "reserve")
    x[9] = 0.7
    assert hierarchy.combine(x, 4, 0) == (0, "coast")
    assert hierarchy.combine(x, 7, 0) == (7, "idle")
    assert hierarchy.combine(x, 4, 1) == (1, "orbit")
    assert hierarchy.combine(x, 4, 4) == (4, "agree")
    x[14] = 1
    assert hierarchy.combine(x, 4, 0) == (0, "coast")
    x[15] = 0.03
    assert hierarchy.combine(x, 4, 0) == (6, "resume")
    assert hierarchy.combine(x, 4, 4) == (4, "agree")
    assert hierarchy.combine(x, 7, 0) == (7, "idle")
    x[9] = 0.2
    assert hierarchy.combine(x, 4, 0) == (7, "reserve")
    x[9] = 0.7
    x[14] = 0
    assert hierarchy.combine(x, 4, 0) == (0, "coast")
    assert hierarchy.combine(x, 6, 1) == (6, "acquire")
    x[21] = 1
    assert hierarchy.combine(x, 6, 1) == (1, "transit")
    x[19] = np.float32(40 / 600)
    assert hierarchy.combine(x, 6, 1) == (6, "window")
    x[18] = 120 / 600
    assert hierarchy.combine(x, 3, 3) == (5, "prepoint")
    assert hierarchy.combine(x, 3, 3, True) == (3, "agree")


def test_wheel_projection_only_modulates_drive():
    votes = {"A": [0], "B": [1, 0], "C": [1, 0, 0], "D": [1, 2]}
    error = np.array([0.5, 0, 0])
    omega = np.zeros(3)
    assert hierarchy.wheel_reference(votes, error, omega) == 1
    votes["A"][0] = 1
    assert hierarchy.wheel_reference(votes, error, omega) == pytest.approx(
        np.radians(2) * 10
    )
    votes["C"][2] = 2
    assert hierarchy.wheel_reference(votes, error, omega) == 0
    # Braking demand is never reduced to save power.
    omega[0] = -0.08
    assert hierarchy.wheel_reference(votes, error, omega) == pytest.approx(
        np.radians(2) * 10
    )
    votes["B"][1] = 2
    assert hierarchy.wheel_reference(votes, error, omega) == 0
    assert hierarchy.wheel_reference(votes, np.zeros(3), omega) == 0


@pytest.mark.skipif(not os.getenv("SAT_SIM_RL_PYTHON"), reason="needs separate BSK-RL")
def test_hierarchy_end_to_end(tmp_path):
    http = client(tmp_path)
    base = "/learning-v5"
    refs = {}
    for stage in "ABCDEF":
        launched = http.post(
            base + "/autonomy",
            json=dict(
                training_seed=1502,
                episodes=4,
                samples=[4400 + ord(stage)],
                settings=scenario(stage),
            ),
        )
        assert launched.status_code == 200, launched.text[:250]
        refs[stage] = launched.json()["id"]
    primary = refs.pop("F")
    post = base + "/archives/" + primary + "/autonomy"
    job = dict(experts=refs, samples=[6424], settings=dict(stage="F", delta_km=-2))
    for invalid in (
        job | dict(samples=[4400 + ord("C")]),
        job | dict(experts=refs | dict(A=refs["D"], D=refs["A"])),
        job | dict(experts=refs | dict(A="0" * 32)),
    ):
        assert http.post(post, json=invalid).status_code == 422
    assert len(http.get(base + "/archives").json()) == 6
    result = http.post(post, json=job)
    assert result.status_code == 200, result.text[:200]
    d = result.json()
    assert d["policy_source"] == primary
    assert {k: v["id"] for k, v in d["hierarchy"]["experts"].items()} == refs
    assert set(d["evaluation"]) == set(task.COMBINED)
    uri = base + "/archives/" + d["id"] + "/autonomy"
    assert http.get(uri + "/6424/prior").status_code == 404
    assert http.get(post + "/4470/hierarchy").status_code == 404
    assert next(
        item for item in http.get(base + "/archives").json() if item["id"] == d["id"]
    )["hierarchy"]
    path = tmp_path / (d["id"] + ".zip")
    rows = audit.verify(path)
    assert rows[-1]["attitude_steps"] == 1800
    with ZipFile(path) as z:
        for arm in task.COMBINED:
            raw = http.get(uri + "/6424/" + arm)
            assert raw.content == z.read("6424/" + arm + ".json")
            assert sum(
                sum(f["wheel_w"]) for f in raw.json()["frames"][1:]
            ) / 3600 == pytest.approx(d["cases"][0][arm]["attitude_wh"])
    changed = tamper(
        path,
        "6424/hierarchy.json",
        lambda tr: tr["actions"][7]["arbitration"].update(orbit=88),
    )
    with pytest.raises(ValueError, match="frozen actor"):
        audit.verify(changed)
    changed = tamper(
        path,
        "6424/hierarchy.json",
        lambda tr: tr["actions"][7]["arbitration"].update(reason="wrong"),
    )
    with pytest.raises(ValueError, match="arbitration"):
        audit.verify(changed)
    changed = tamper(
        path, "6424/hierarchy.json", lambda tr: tr["frames"][281].update(request_s=281)
    )
    with pytest.raises(ValueError, match="request clock"):
        audit.verify(changed)
    changed = tamper(
        path,
        "6424/hierarchy.json",
        lambda tr: tr["actions"][0]["arbitration"]["attitude"][0]["votes"].update(
            C=[0, 0, 99]
        ),
    )
    with pytest.raises(ValueError, match="frozen actor"):
        audit.verify(changed)
    expert = tmp_path / (refs["E"] + ".json")
    drift = json.loads(expert.read_bytes())
    drift["policy"]["ppo"]["layers"][0]["bias"][0] += 1
    expert.write_text(json.dumps(drift), encoding="utf-8")
    assert http.post(post, json=job).status_code == 422
    assert len(http.get(base + "/archives").json()) == 7
