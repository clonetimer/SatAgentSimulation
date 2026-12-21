"""Decision replay uses only the forecast rows and the saved limits."""
from types import SimpleNamespace

import pytest

from sat_sim.interactive.twin_advice import assess


def case(start, end, error, used, interrupt=True):
    rows = []
    for t in (16, 27.5, 28, 44, 48.5, 60):
        blocked = interrupt and t >= 27.5
        rows.append({
            "native_time_s": t, "eps.battery_soc": .6, "thermal.battery_temp_c": 16,
            "label.power_safe_mode_engaged": 0, "data.storage_bits": 1, "data.storage_capacity_bits": 10,
            "propulsion.fuel_mass_kg": 1 - used*(t-16)/44,
            "transfer.phase": 10 if not start or t == 16 else 5 if t >= end else 6 if blocked and t <= 28 else 2,
            "transfer.retry_start": start if start and t > 16 else -1,
            "transfer.retry_attempt": 2 if blocked else 1, "transfer.retry_reason": 3,
            "transfer.retry_interrupted": 27.5 if blocked else 15.8,
            "transfer.position_error_m": error, "transfer.velocity_error_m_s": .001,
        })
    return dict(rows=rows, receipts=[])


@pytest.fixture
def inputs():
    limits = SimpleNamespace(fuel=.1, cold=0, hot=45, soc=30, storage=90)
    return [case(None, None, 10, .014, False), case(21.4, 44, .12, .033),
            case(26.4, 48.5, 3.7, .035)], limits


@pytest.mark.parametrize("lo,hi,chosen", [(16,60,1), (25,60,2), (16,42,0), (21.4,44,1)])
def test_window_and_single_transition(inputs, lo, hi, chosen):
    result = assess(*inputs, lo, hi)
    assert result["chosen"] == chosen
    assert result["plans"][1]["events"] == [{"time":27.5, "reason":3}]
    assert not result["plans"][0]["events"]


def test_reserve_and_interruption_priority(inputs):
    cases, limits = inputs
    cases[2] = case(26.4, 48.5, 3.7, .035, False)
    assert assess(cases, limits, 16, 60)["chosen"] == 2
    limits.fuel = .965
    assert assess(cases, limits, 16, 60)["chosen"] == 1
    limits.fuel = .97
    assert assess(cases, limits, 16, 60)["chosen"] == 0


def test_paired_risk(inputs):
    from sat_sim.interactive.twin_risk import Risk, evaluate
    cases, limits = inputs
    def run(**kwargs):
        advice = assess(cases, limits, 16, 60)
        evaluate(Risk(samples=5, **kwargs), advice, limits, lambda draw: cases)
        return advice
    result = run()
    assert run() == result
    assert run(seed=2)["risk"]["trials"] != result["risk"]["trials"]
    stop, immediate, delayed = result["risk"]["stats"]
    assert immediate["probability"] == 1 and immediate["probability_ci"][0] < .6
    assert immediate["fuel_g"] == pytest.approx([33,33])
    assert immediate["mean_ci_m"] == pytest.approx([.12,.12])
    assert not stop["repeat"] and delayed["repeat"] == 1
    assert run(tolerance_m=.01)["chosen"] == 0
    cases[1]["rows"][-1]["transfer.position_error_m"] = 8
    assert run()["chosen"] == 2


def test_risk_changes_only_future(inputs):
    from sat_sim.interactive.twin_risk import perturb
    from sat_sim.interactive.twin_prop_events import PropEvents, PropEvent
    events = [PropEvent(kind="valve_closed", start=t, duration=4) for t in (0,14,20)]
    profile = SimpleNamespace(prop_events=PropEvents(events))
    before = profile.prop_events.state(16)["propulsion.rating_n"]
    perturb(profile,16,dict(duration_factor=1.5,loss_fraction=.2,settling_s=2,bias_kg=-.005))
    assert [e.duration for e in profile.prop_events.plan] == [4,5,6]
    assert all(e.duration == 4 for e in events)
    assert profile.prop_events.state(16)["propulsion.rating_n"] == pytest.approx(before*.8)
    assert profile.extra_settle_s == 2 and profile.fuel_bias == -.005


def test_branch_telemetry_archive(tmp_path, inputs):
    import sqlite3
    from fastapi import HTTPException
    from sat_sim.interactive.twin_forecast import save_samples, load_sample
    store = SimpleNamespace(db=lambda: sqlite3.connect(tmp_path / "sample.db", isolation_level=None))
    db = store.db()
    db.executescript("""
        CREATE TABLE forecasts (id TEXT PRIMARY KEY, task TEXT, state TEXT);
        CREATE TABLE forecast_samples (forecast TEXT, trial INTEGER, strategy INTEGER, payload BLOB,
                                      PRIMARY KEY(forecast,trial,strategy));
        INSERT INTO forecasts VALUES ('abc','task1','running');
    """)
    cases, _ = inputs
    save_samples(store, "abc", 1, {"bias_kg": .01}, cases)
    with pytest.raises(HTTPException):
        load_sample(store, "task1", "abc", 1, 0)
    db.execute("UPDATE forecasts SET state='done'")
    db.close()
    for i in range(3):
        sample = load_sample(store, "task1", "abc", 1, i)
        assert sample["draw"]["bias_kg"] == .01
        assert sample["rows"] == cases[i]["rows"]
    for task, trial, strategy in [("task2",1,0), ("task1",2,0), ("task1",1,3)]:
        with pytest.raises(HTTPException) as exc:
            load_sample(store, task, "abc", trial, strategy)
        assert exc.value.status_code == 404


def test_individual_recovery_substitutions(inputs):
    from copy import deepcopy
    from sat_sim.interactive.twin_risk import Risk, substitutions
    cases, limits = inputs
    advice = assess(cases, limits, 16, 60)
    fields = ["duration_factor", "loss_fraction", "bias_kg", "settling_s"]
    success = dict(draw=dict.fromkeys(fields, 0.))
    failure = dict(draw=dict.fromkeys(fields, .1), plans=[{}, {}, {"error_m": 5.}])

    def simulate(draw):
        changed = [field for field in fields if draw[field] == 0.]
        assert len(changed) == 1
        branches = deepcopy(cases)
        end = branches[2]["rows"][-1]
        end["transfer.position_error_m"] = [4.8, 4., 5., 6.5][fields.index(changed[0])]
        return branches

    result = substitutions(Risk(tolerance_m=4.2), advice, limits, 2, success, failure, simulate)
    assert [v["improvement_m"] for v in result] == pytest.approx([-1.5, 1., .2, 0.])
    assert [v["plan"]["passed"] for v in result] == [False, True, False, False]
    assert failure["draw"] == dict.fromkeys(fields, .1)
    advice["deadline"] = 42
    late = substitutions(Risk(tolerance_m=4.2), advice, limits, 2, success, failure, simulate)
    assert not late[1]["plan"]["passed"]
    assert "超出完成时限" in late[1]["plan"]["reasons"]


def test_pair_interactions_and_gate(inputs):
    from copy import deepcopy
    from itertools import combinations
    from sat_sim.interactive.twin_risk import FACTORS, Risk, substitutions
    cases, limits = inputs
    advice = assess(cases, limits, 16, 60)
    success = dict(draw=dict.fromkeys(FACTORS, 0.))
    failure = dict(draw=dict.fromkeys(FACTORS, .1), plans=[{}, {}, {"error_m": 5.}])
    effects = dict(zip(FACTORS, [.5, .2, -.1, .0], strict=True))

    def simulate(draw):
        changed = tuple(key for key in FACTORS if not draw[key])
        extra = {FACTORS[:2]: .4, FACTORS[2:]: -.3}.get(changed, 0.)
        branches = deepcopy(cases)
        branches[2]["rows"][-1]["transfer.position_error_m"] = (
            5 - sum(effects[k] for k in changed) - extra)
        return branches

    args = Risk(tolerance_m=4.2), advice, limits, 2, success, failure, simulate
    singles = substitutions(*args)
    pairs = substitutions(*args, singles=singles)
    assert len(pairs) == 6
    assert {item["factors"] for item in pairs} == set(combinations(FACTORS, 2))
    assert pairs[0]["plan"]["passed"]
    assert pairs[0]["interaction_m"] == pytest.approx(.4)
    assert sorted(item["interaction_m"] for item in pairs) == pytest.approx([-.3,0,0,0,0,.4])
    assert all(list(item["draw"].values()).count(0.) == 2 for item in pairs)
    assert sum(item["plan"]["passed"] for item in pairs) == 1
    advice["deadline"] = 42
    assert not substitutions(*args, singles=singles)[0]["plan"]["passed"]


def test_high_order_recovery_decomposition(inputs):
    from copy import deepcopy
    from sat_sim.interactive.twin_risk import FACTORS, Risk, substitutions
    cases, limits = inputs
    advice = assess(cases, limits, 16, 60)
    success = dict(draw=dict.fromkeys(FACTORS, 0.))
    failure = dict(draw=dict.fromkeys(FACTORS, .1), plans=[{}, {}, {"error_m": 5.}])

    def simulate(draw):
        count = sum(value == 0 for value in draw.values())
        branches = deepcopy(cases)
        # Each single contributes .1, each pair -.01, each triple .02, fourth -.03.
        branches[2]["rows"][-1]["transfer.position_error_m"] = [5., 4.9, 4.81, 4.71, 4.61][count]
        return branches

    args = Risk(tolerance_m=4.65), advice, limits, 2, success, failure, simulate
    records = []
    for order, expected in enumerate((4, 6, 4, 1), 1):
        group = substitutions(*args, singles=records, order=order)
        assert len(group) == expected
        records.extend(group)
    assert len({item["factor"] for item in records}) == 15
    for item in records[10:14]:
        assert not item["plan"]["passed"]
        assert item["interaction_m"] == pytest.approx(.02)
    full = records[-1]
    assert full["draw"] == success["draw"]
    assert full["plan"]["passed"]
    assert full["single_sum_m"] == pytest.approx(.4)
    assert full["pair_sum_m"] == pytest.approx(-.06)
    assert full["triple_sum_m"] == pytest.approx(.08)
    assert full["fourth_m"] == pytest.approx(-.03)
    assert full["improvement_m"] == pytest.approx(.39)


def test_global_sensitivity_orthogonal_interactions():
    import random
    from sat_sim.interactive.twin_risk import FACTORS, Risk, sensitivity
    rng = random.Random(18)
    observations = []
    for _ in range(30):
        a,b,c,d = [rng.uniform(-1,1) for _ in FACTORS]
        draw = dict(zip(FACTORS, [1+.3*a,.05*(1+b),.005*c,1+d], strict=True))
        observations.append(dict(draw=draw,error_m=20+2*a*3**.5+3*b*c+9*a*b*c*d))
    result = sensitivity(Risk(),observations)
    assert result["orders"] == pytest.approx([4/6,1/6,0,1/6])
    assert result["q2"] == pytest.approx(1.)
    assert result["factors"][0]["total"] == pytest.approx(5/6)
    assert result["factors"][0]["first"] == 1
    assert result["repeats"] == 500
    assert "message" in sensitivity(Risk(samples=5),observations[:5])
    assert "message" in sensitivity(Risk(),[observations[0]]*30)


@pytest.mark.parametrize("n", [30, 120])
def test_sensitivity_modes_fit_the_default_model_separately(n):
    import random
    import numpy as np
    from sat_sim.interactive.twin_risk import FACTORS, Risk, sensitivity_report
    rng = random.Random(2027)
    obs = []
    for _ in range(n):
        a, b, c, d = [rng.uniform(-1,1) for _ in FACTORS]
        draw = dict(zip(FACTORS, [1+.3*a,.05*(1+b),.005*c,1+d], strict=True))
        obs.append(dict(draw=draw, error_m=5+a+b*c+2*a*b*d))
    full = sensitivity_report(Risk(samples=n),obs)
    primary = full["primary"]
    assert len(primary["terms"]) == 10 and len(full["terms"]) == 15
    assert primary["orders"][2:] == [0.,0.]
    assert primary["rmse_m"] > full["rmse_m"]
    assert full["rmse_m"] < 1e-10
    assert sum(primary["orders"]) == pytest.approx(1.)
    assert full["orders"][2] == pytest.approx(4/16)
    assert full["order_ranges"][2] == pytest.approx([.25,.25])
    assert np.isfinite(primary["q2"])
    assert primary["size"] == int(.8*n)
    assert primary["repeats"] == 500


def test_sensitivity_keeps_low_order_when_full_fit_is_too_small():
    import random
    from sat_sim.interactive.twin_risk import FACTORS, Risk, sensitivity_report
    rng = random.Random(8)
    obs = []
    for _ in range(18):
        a,b,c,d = [rng.uniform(-1,1) for _ in FACTORS]
        draw = dict(zip(FACTORS, [1+.3*a,.05*(1+b),.005*c,1+d], strict=True))
        obs.append(dict(draw=draw,error_m=5+a+b*c))
    result = sensitivity_report(Risk(samples=18),obs)
    assert "message" in result
    assert result["primary"]["q2"] == pytest.approx(1.)


def test_extend_reuses_exact_prefix_and_rng_stream(inputs):
    from copy import deepcopy
    from sat_sim.interactive.twin_risk import evaluate, Risk
    cases, limits = inputs
    calls = []

    def simulate(draw):
        calls.append(draw)
        return cases

    def estimate(n, prefix=()):
        advice = assess(cases, limits, 16, 60)
        evaluate(Risk(samples=n, seed=2027), advice, limits, simulate, prefix=prefix)
        return advice

    quick = estimate(30)
    saved = deepcopy(quick)
    calls.clear()
    extended = estimate(120, quick["risk"]["trials"])
    assert calls == [t["draw"] for t in extended["risk"]["trials"][30:]]
    assert len(calls) == 90 and quick == saved
    assert extended == estimate(120)
    saved["risk"]["trials"][0]["draw"]["bias_kg"] += .01
    with pytest.raises(ValueError, match="随机序列"):
        estimate(120, saved["risk"]["trials"])


def test_reuse_checks_all_frames_before_copy(tmp_path, inputs):
    import sqlite3
    from sat_sim.interactive.twin_forecast import copy_quick_trials, save_samples
    from sat_sim.interactive.twin_risk import Risk, evaluate

    cases, limits = inputs
    for c in cases:
        events = c["rows"]
        c["rows"] = []
        for k in range(89):
            t = 16 + k*.5
            row = max((r for r in events if r["native_time_s"] <= t),key=lambda r:r["native_time_s"])
            c["rows"].append(dict(row, native_time_s=t, time_s=k*.5))
    for branch in cases[1:]:
        branch["rows"][0] = cases[0]["rows"][0].copy()
    store = SimpleNamespace(db=lambda: sqlite3.connect(tmp_path/"trials.db",isolation_level=None))
    db = store.db()
    db.execute("CREATE TABLE forecast_samples(forecast,trial,strategy,payload,PRIMARY KEY(forecast,trial,strategy))")
    advice = assess(cases, limits, 16, 60)
    evaluate(Risk(),advice,limits,lambda draw:cases)
    original = dict(advice=advice, cases=cases, limits=vars(limits).copy())
    for j,trial in enumerate(advice["risk"]["trials"],1):
        save_samples(store, "quick", j, trial["draw"], cases)
    frame = dict(t=16,simulation=cases[0]["rows"][0])
    args = original,SimpleNamespace(risk=Risk(samples=120)),SimpleNamespace(model_dump=lambda:vars(limits),**vars(limits)),frame
    assert len(copy_quick_trials(store,"quick","full",*args)) == 30
    db.execute("DELETE FROM forecast_samples WHERE forecast='quick' AND trial=30 AND strategy=2")
    with pytest.raises(ValueError, match="第 30 轮"):
        copy_quick_trials(store,"quick","bad",*args)
    assert db.execute("SELECT count(*) FROM forecast_samples WHERE forecast='full'").fetchone()[0] == 90
    assert db.execute("SELECT count(*) FROM forecast_samples WHERE forecast='bad'").fetchone()[0] == 0
    db.close()


def test_pair_keeps_identical_draws_distinct_and_retries_on_worker_loss(monkeypatch):
    from concurrent.futures import Future
    from sat_sim.interactive import twin_forecast as fc

    first, second = {}, {}
    future = Future()
    pool = SimpleNamespace(submit=lambda *args: future, shutdown=lambda **kw: None)
    monkeypatch.setattr(fc, "_risk_trial", lambda draw: draw)
    pair = fc._TrialPair(pool)
    pair.prefetch(second)
    future.set_result("worker")
    assert pair.simulate(first) is first
    assert pair.simulate(second) == "worker"
    assert pair.completed == 1
    future = Future()
    pair.prefetch(second)
    future.set_exception(fc.BrokenProcessPool())
    assert pair.simulate(second) is second
    assert pair.fallback and pair.completed == 1
    pair.prefetch(first)
    assert pair.simulate(first) is first


def test_risk_small_host_stays_serial(monkeypatch):
    from sat_sim.interactive import twin_forecast as fc
    monkeypatch.setattr("os.cpu_count", lambda: 1)
    with fc.ExitStack() as stack:
        assert fc._risk_pool(stack) is None


@pytest.mark.parametrize("mode,gib,cpus,width", [
    ("auto", 3, 8, 1), ("auto", 4, 8, 2), ("auto", 6, 8, 3),
    ("low", 8, 8, 1), ("balanced", 8, 8, 2), ("high", 8, 8, 3),
    ("high", 5, 8, 2), ("high", 8, 1, 1),
])
def test_compute_limits(mode, gib, cpus, width):
    from sat_sim.interactive.twin_forecast import _compute_plan
    assert _compute_plan(mode, gib * 2**30, cpus)["parallelism"] == width
