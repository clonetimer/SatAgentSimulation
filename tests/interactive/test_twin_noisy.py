import pytest
from fastapi import HTTPException

from sat_sim.interactive import twin
from sat_sim.interactive.twin_attitude import SPEED, DRAG, REQUEST, SIGMA, ZERO
from sat_sim.interactive.twin_wheels import (
    CHANNELS, EARLY, KEYS, RATE, WheelProfile, measured,
)

START = (.00005, .0004, .00004, .0006, .00003, .0002, 4.5, 32.)
END = (.00014, .0016, .0001, .0014, .00006, .0006, 6., 36.)


def design(mode):
    return twin.Design(
        name="逐轮辨识", duration=12, wheel_tracking=mode,
        physical=dict(zip(KEYS, START)), simulation={},
        wheel_ramp=dict(start_s=4, end_s=10, **dict(zip(KEYS, END))),
    )


def test_packet_reproducibility_and_delay():
    from sat_sim.interactive.twin_noisy import Instruments, Measurement, NoisyWheelFit

    cfg = design("off")
    cfg.measurement = Measurement(delay_s=1)
    x = NoisyWheelFit(cfg, None)
    a = Instruments(cfg.measurement)
    raw = dict.fromkeys([*a.channels,*ZERO],1.)
    raw.update(dict.fromkeys(CHANNELS,999))
    for i in range(3):
        pair = dict(t=i/2,physical=raw,baseline=i)
        obs,b,c = x.received(pair,i+1)
        example,_ = a.sample(raw)
        assert pair["sample"]["raw"]==example
        if i==0:
            initial = example
        if i<2:
            assert obs is b is c is None
        else:
            assert b==0 and c==1 and pair["received"]["t"]==0
            assert set(obs).isdisjoint(CHANNELS)
            for k,v in initial.items():
                assert obs[k]==v-a.offsets[k]
    assert Instruments(Measurement(seed=7)).sample(raw)[0]!=initial


def test_sensor_mode_validation(tmp_path):
    from sat_sim.interactive.twin_noisy import Measurement
    from pydantic import ValidationError
    for kwargs in (dict(delay_s=.1),dict(speed_std=-1),dict(angle_bias_deg=float("inf"))):
        with pytest.raises(ValidationError):
            Measurement(**kwargs)
    store = twin.TwinStore(tmp_path)
    for patch in (dict(wheel_tracking=None,wheel_ramp=None),dict(duration=6)):
        with pytest.raises(HTTPException):
            store.save(design("continuous").model_copy(update=dict(measurement=Measurement(),**patch)))


@pytest.mark.parametrize("mode", ["off","once","continuous","auto","adaptive"])
def test_native_noisy_wheels(mode):
    pytest.importorskip("Basilisk")
    adaptive = mode == "adaptive"
    if adaptive:
        mode = "continuous"
    cfg = design("once" if mode=="auto" else mode)
    cfg.adaptive_wheels = adaptive
    if mode=="auto":
        cfg.simulation = twin.Domain(**dict(zip(KEYS,[(x+y)/2 for x,y in zip(START, END)])))

    def runtime(domain, profile):
        return twin.engine("wheeltrial", domain, cfg.duration, profile)

    from sat_sim.interactive.twin_noisy import Measurement, NoisyWheelFit
    cfg.measurement = Measurement()
    fit = NoisyWheelFit(cfg, runtime)
    history = []
    physical = runtime(cfg.physical, WheelProfile(cfg.physical, cfg.wheel_ramp))
    baseline = runtime(cfg.simulation, WheelProfile(cfg.simulation))
    try:
        for i in range(1,25):
            for p,b in zip(physical.advance_to(i*.5),baseline.advance_to(i*.5),strict=True):
                t = p["time_s"]
                pair = dict(t=t, baseline=twin.project(b), simulation=twin.project(b), physical=twin.project(p))
                fit.update(pair, rollback=mode=="continuous" and t==12)
                out, log = pair["simulation"], pair["calibration"]
                w = min(1,max(0,(t-4)/6))
                expected = [x+(y-x)*w for x,y in zip(START,END)]
                assert [p[c] for c in CHANNELS] == pytest.approx(expected)
                if t:
                    assert measured(p) == pytest.approx(expected,abs=1e-8)
                if t:
                    assert pair["received"]["t"]==t-.5
                    assert log["baseline_loss"]==pytest.approx(fit.loss(history[-1]["baseline"],pair["received"]["corrected"]))
                else:
                    assert log["baseline_loss"] is None
                if log["phase"]=="active":
                    assert [out[c] for c in CHANNELS]==pytest.approx([history[-1]["calibration"]["estimate"][k] for k in KEYS])
                    assert t>=4.5
                else:
                    assert out==pair["baseline"]
                history.append(pair)
        if adaptive:
            for wheel in (1,2,3):
                events = [e for f in history for e in f["calibration"]["wheel_changes"]
                          if e["wheel"] == wheel]
                assert [(e["change"], e["detected_s"]) for e in events] == [("start",5.),("stop",11.)]
                assert all(e["sample_s"]+.5 == e["detected_s"] == e["target_s"]-.5 for e in events)
            assert history[-1]["calibration"]["ci95"] == {}
        if mode!="off":
            assert log["confirmed_s"]==4.5
        if mode=="auto":
            assert log["phase"]=="automatic" and log["bad_frames"]==3
        if mode=="continuous":
            assert log["phase"]=="manual"
    finally:
        fit.close()
        physical.abort()
        baseline.abort()

def test_noisy_interval_and_real_sampling_ticks():
    pytest.importorskip("Basilisk")
    from sat_sim.interactive.twin_noisy import Measurement, NoisyWheelFit
    cfg = design("continuous")
    cfg.measurement = Measurement(seed=43, drop_pct=10, jitter_s=.1, drift_pct=50)
    def runtime(domain, profile):
        profile.jitter = True
        return twin.engine("jittertest",domain,cfg.duration,profile)
    fit = NoisyWheelFit(cfg,runtime)
    physical = runtime(cfg.physical,WheelProfile(cfg.physical,cfg.wheel_ramp))
    baseline = runtime(cfg.simulation,WheelProfile(cfg.simulation))
    history = []
    hits = dict.fromkeys(KEYS,0)
    active = 0
    try:
        for i in range(1,25):
            for p,b in zip(physical.advance_to(i*.5),baseline.advance_to(i*.5),strict=True):
                t = p["time_s"]
                pair = dict(t=t, baseline=twin.project(b), simulation=twin.project(b), physical=twin.project(p))
                previous = fit.intervals.copy()
                fit.update(pair)
                log = pair["calibration"]
                if history:
                    sample = history[-1]["sample"]
                    if sample["dropped"]:
                        assert pair["received"] is None and log["trial_loss"] is None
                        assert log["confidence"]==history[-1]["calibration"]["confidence"]
                    else:
                        assert pair["received"]["t"]==sample["t"]
                        assert sample["arrival_s"]<=t
                if log["phase"]=="active":
                    active+=1
                    assert log["previous_ci95"]==previous
                    for k,ch in zip(KEYS,CHANNELS):
                        lo,hi = log["ci95"][k]
                        center = log["applied"][k]
                        half = log["ci_scale"][k]*log["ci_factor"][k]
                        assert lo == pytest.approx(max(0. if k.startswith("rw") else .001,center-half))
                        if history and k in history[-1]["calibration"]["ci95"]:
                            old = history[-1]["calibration"]
                            if log["ci_age_s"][k]>old["ci_age_s"][k]+.4:
                                assert log["ci_scale"][k]>old["ci_scale"][k]
                        assert lo<=log["applied"][k]<=hi
                        hits[k]+=int(lo<=p[ch]<=hi)
                        assert log["coverage"][k]==[hits[k],active]
                else:
                    assert not log["ci95"]
                history.append(pair)
        assert active and log["dropped"]>0
        assert any(f["sample"]["t"]!=f["t"] for f in history)
    finally:
        fit.close()
        physical.abort()
        baseline.abort()


def test_total_loss_never_estimates():
    from sat_sim.interactive.twin_noisy import Measurement, NoisyWheelFit
    cfg=design("continuous")
    cfg.measurement=Measurement(drop_pct=100)
    fit=NoisyWheelFit(cfg,None)
    row=dict.fromkeys([*fit.instruments.channels,*ZERO,*CHANNELS],1.)
    for i in range(15):
        pair=dict(t=i*.5,physical=row,baseline=row,simulation=row)
        fit.update(pair)
        assert not pair["received"] and not pair["calibration"]["ci95"]
        assert not fit.proposal and fit.confidence is None


def test_seed_balanced_calibration_excludes_inactive():
    from sat_sim.interactive.twin_noisy import calibrated_factors

    def run(x, n):
        return [{"ci_scale":{}}]+[dict(ci_scale=dict.fromkeys(KEYS,2.),
                 parameter_errors=dict.fromkeys(KEYS,-2*x)) for _ in range(n)]

    runs = [run(x,1) for x in range(1,20)]
    with pytest.raises(ValueError):
        calibrated_factors(runs)
    # Even a much longer run still carries only one seed's weight.
    assert calibrated_factors(runs+[run(30,200)]) == dict.fromkeys(KEYS,19.)


def test_mc_requires_matching_independent_runs(tmp_path):
    from sat_sim.interactive.twin_noisy import Measurement
    cfg = design("continuous")
    cfg.measurement = Measurement(seed=100)
    cfg.mc_first = 100
    cfg.study_id = "a"*32
    store = twin.TwinStore(tmp_path)
    for seed in (99,100,129,160):
        cfg.measurement.seed = seed
        with pytest.raises(HTTPException):
            store.save(cfg)
    cfg.measurement.seed=130
    assert store.save(cfg)["state"]=="ready"
    cfg.measurement.seed=100
    with pytest.raises(HTTPException):
        store.save(cfg)


def test_frozen_interval_reference_and_holdout(tmp_path):
    import json
    from sat_sim.interactive.twin_noisy import Measurement

    cfg = design("continuous")
    cfg.measurement = Measurement(seed=100)
    cfg.mc_first = 100
    cfg.study_id = "a"*32
    store = twin.TwinStore(tmp_path)
    factors = {k: i+0.125 for i,k in enumerate(KEYS)}
    key = "b"*32
    with store.db() as db:
        db.execute("INSERT INTO tasks VALUES(?,?,?,?,?)", (key,cfg.model_dump_json(),"sealed",1,None))
        db.execute("INSERT INTO frames VALUES(?,?,?)",
                   (key,2*cfg.duration,json.dumps({"calibration":{"ci_factor":factors}})))
    cfg.mc_reference = key
    cfg.study_id = "c"*32
    cfg.physical.altitude_km = cfg.simulation.altitude_km = 900
    for first in (71, 100, 130, 159):
        cfg.mc_first = cfg.measurement.seed = first
        with pytest.raises(HTTPException):
            store.save(cfg)
    cfg.mc_first = cfg.measurement.seed = 160
    assert store.mc_factors(cfg) == factors
    assert store.save(cfg)["config"]["mc_reference"] == key
    cfg.measurement.seed = 190
    with pytest.raises(HTTPException):
        store.save(cfg)
    cfg.measurement.seed = 160
    cfg.study_id = "a"*32
    with pytest.raises(HTTPException):
        store.save(cfg)


def test_wheel_trend_removes_speed_and_handles_dropped_samples():
    from sat_sim.interactive.twin_noisy import WheelTrend, PROCESS

    trend = WheelTrend()
    changes = []
    for t in [.5,1,1.5,2,3,3.5,4,4.5]:
        speed = 5 + t
        c = 3e-5 + 8e-6*max(0,min(t-2,1.5))
        f = 2e-4
        predicted, _, q, event = trend.step(t,speed,c*speed+f,.1,(c,f),1e-9,t+1)
        if event:
            changes.append((event,t))
        if t == 3:
            assert q[0] > PROCESS[0]
            assert predicted[0] == pytest.approx(c+8e-6)
    assert changes == [("start",3),("stop",4)]
    assert predicted == pytest.approx((c,f))


def test_incremental_noisy_observer_matches_replay_across_rollback(tmp_path):
    pytest.importorskip("Basilisk")
    import json
    from contextlib import closing
    from sat_sim.interactive import twin_forecast as fc, twin_state
    from sat_sim.interactive.twin_noisy import Measurement

    cfg = design("continuous")
    cfg.adaptive_wheels = True
    cfg.measurement = Measurement(jitter_s=.1, drift_pct=1)
    store = twin.TwinStore(tmp_path)
    key = "observer"
    _, estimator, _ = twin.tracking_types(cfg)

    def engine(domain, profile):
        profile.jitter = True
        return twin.engine(key,domain,cfg.duration,profile)

    fit = estimator(cfg,engine)
    tape = fc.WheelTape(key)
    fit.factors = dict.fromkeys(KEYS,2.35)
    physical = engine(cfg.physical,WheelProfile(cfg.physical,cfg.wheel_ramp))
    baseline = engine(cfg.simulation,WheelProfile(cfg.simulation))
    frames = []
    try:
        with closing(store.db()) as db:
            for n in range(1,21):
                for p,b in zip(physical.advance_to(n*.5),baseline.advance_to(n*.5),strict=True):
                    t = p["time_s"]
                    pair = dict(sequence=len(frames),t=t,physical=twin.project(p),
                                simulation=twin.project(b),baseline=twin.project(b))
                    fit.update(pair,rollback=t==9)
                    if t:
                        tape.append(len(frames),fit)
                        db.execute("INSERT INTO wheel_inputs VALUES(?,?,?,?)",
                                   fc.journal_entry(key,len(frames),fit))
                    twin_state.observations(pair)
                    saved = json.dumps(pair)
                    db.execute("INSERT INTO frames VALUES(?,?,?)",(key,len(frames),saved))
                    frames.append(json.loads(saved))
    finally:
        fit.close()
        physical.abort()
        baseline.abort()

    def branch(i,warm=False,mode="incremental"):
        request = fc.Request(sequence=i,horizon=2,prepare_only=warm,startup=mode)
        return fc.project_case(cfg,frames[i],fc.Scenario(),2,store=store,key=key,request=request)

    try:
        # The full tape already contains future decisions and a rollback.
        # A command branch must stop reading the tape at its fork epoch.
        with closing(store.db()) as db:
            restored=fc.read_tape(db,key,19)
            assert tape.values[:20]==restored.values
            db.execute("UPDATE wheel_inputs SET data=X'00' WHERE task=? AND seq=19",(key,))
            with pytest.raises(ValueError,match="校验失败"):
                fc.read_tape(db,key,19)
            assert fc.read_tape(db,key,16).values==tape.values[:17]
        tape = store.snapshots.tape = restored
        for i in (16,19):
            for scenario in (fc.Scenario(),fc.Scenario(mode="downlink"),fc.Scenario(attitude=(4,2,1))):
                b = fc.wheel_spare(cfg,tape,i==16)
                fc.drive_spare(b,5)
                fc.drive_spare(b,11)
                store.snapshots.keep(b)

                def forecast(mode):
                    req = fc.Request(sequence=i,horizon=2,startup=mode)
                    return fc.project_case(cfg,frames[i],scenario,2,store=store,key=key,request=req)

                hot = forecast("incremental")
                assert hot["timing"]["rolling"] and hot["timing"]["native_chunks"]==3
                assert hot["timing"]["observer_replay_frames"]==0
                assert hot["calibration"]==frames[i]["calibration"]
                assert hot["rows"]==forecast("history")["rows"]
            rebuilt = branch(i)
            assert not rebuilt["timing"]["hit"] and rebuilt["timing"]["parameter_rebuild"]
            assert rebuilt["rows"]==branch(i,mode="history")["rows"]
        # A wave shares a single verified decision and never a mutable engine.
        for i in (16,19):
            for stop in (i-2,i,i-1):
                spare=fc.wheel_spare(cfg,tape,i==16)
                fc.drive_spare(spare,stop)
                store.snapshots.keep(spare)
            shared,pending=store.snapshots.claim(key,frames[i],4)
            assert [b.sequence for b in pending]==[i,i-1,i-2]
            assert len({id(b.runtime) for b in pending})==3
            assert store.snapshots.priority
            store.snapshots.release_wave()
            assert not store.snapshots.times(key)
            for n,mode in enumerate((None,"standby","observation","downlink")):
                scenario=fc.Scenario(mode=mode)
                req=fc.Request(sequence=i,horizon=2,startup="incremental")
                result=fc.project_case(cfg,frames[i],scenario,2,store=store,key=key,
                                       request=req,shared=shared,siblings=pending)
                assert result["timing"]["hit"]==(n<3)
                assert result["calibration"] is shared.calibration
                history=fc.project_case(cfg,frames[i],scenario,2,store=store,key=key,
                                        request=fc.Request(sequence=i,horizon=2))
                assert result["rows"]==history["rows"]
        store.snapshots.tape = None
        branch(5,True)
        assert branch(12,True)["timing"]["hit"]
        for i in (16,19):
            hot = branch(i)
            assert hot["timing"]["hit"]
            assert hot["calibration"] == frames[i]["calibration"]
            assert hot["rows"] == branch(i,mode="history")["rows"]
            assert not store.snapshots.times(key)
            if i==16:
                assert hot["calibration"]["ci95"]
                branch(i,True)
            else:
                assert hot["calibration"]["rollback_s"] == 9
        branch(12,True)
        frames[12]["calibration"]["updates"] += 1
        with pytest.raises(ValueError,match="辨识状态"):
            branch(12)
        frames[12]["calibration"]["updates"] -= 1

        # Live commits can outrun the background worker. Only committed epochs
        # may be cached, even with later rows already present in this fixture.
        import time
        store.active = key
        for i in (12,16,19):
            store.snapshots.publish(store,key,cfg,i)
            deadline = time.monotonic()+15
            expected = [(i-1)/2]*2+[i/2]*2
            while store.snapshots.times(key)!=expected and time.monotonic()<deadline:
                time.sleep(.02)
            assert store.snapshots.times(key)==expected
            assert store.snapshots.take(key,(i-2)/2) is None
            for j in (i-1,i):
                hot = branch(j)
                assert hot["timing"]["rolling"]
                assert hot["calibration"]==frames[j]["calibration"]
                assert hot["rows"]==branch(j,mode="history")["rows"]
        store.active = None
    finally:
        store.snapshots.close()


def test_long_wheel_run_preserves_native_step_and_excludes_batch(tmp_path):
    store = twin.TwinStore(tmp_path)
    long = design("continuous").model_copy(update={"duration":28800})
    assert store.save(long)["config"]["simulation"]["multi_pass"] is False
    for change in (dict(wheel_tracking="once"),dict(study_id="a"*32),
                   dict(source="a"*32),dict(stream=True)):
        with pytest.raises(HTTPException,match="3600"):
            store.save(long.model_copy(update=change))


def test_rolling_wave_hands_off_partial_refill():
    import threading
    from types import SimpleNamespace
    from sat_sim.interactive import twin_forecast as fc

    pool=fc.HotSnapshots()
    tape=pool.tape=fc.WheelTape("same")
    tape.values.extend([None]*50)
    frame=dict(sequence=50,simulation={},calibration=dict(phase="manual"))
    worker=SimpleNamespace(tape=tape,candidate=False,sequence=47)
    pool.inflight=(tape,False)

    def finish():
        # Grab the pool lock only after claim releases it to wait.
        with pool.handoff:
            pool.handoff.wait_for(lambda:pool.priority,timeout=.15)
            pool.entries.append(worker)
            pool.inflight=None
            pool.handoff.notify_all()

    thread=threading.Thread(target=finish)
    thread.start()
    try:
        shared,selected=pool.claim("same",frame,1)
        assert shared.sequence==50 and selected==[worker]
        assert pool.priority and not pool.entries
    finally:
        pool.release_wave()
        thread.join()
    assert not pool.priority


def test_rolling_reserves_wave_and_two_followups_before_rollback():
    from types import SimpleNamespace
    from sat_sim.interactive import twin_forecast as fc

    pool=fc.HotSnapshots()
    tape=pool.tape=fc.WheelTape("burst")
    tape.active=True
    tape.values.extend([None]*200)
    for lag,count in [(0,4),(2,2)]:
        for _ in range(count):
            old,candidate,stop=pool._reserve(tape,200)
            assert old is None and candidate and stop==200-lag
            pool.entries.append(SimpleNamespace(tape=tape,candidate=True,sequence=stop))
    assert pool._reserve(tape,200)==(None,False,188)
    old,candidate,stop=pool._reserve(tape,201)
    assert old.sequence==200 and candidate and stop==201


def test_short_branch_reuse_keeps_native_hits_separate():
    from sat_sim.interactive import twin_forecast as fc
    memo=fc.BranchResults()
    branch=dict(timing=dict(hit=True,from_s=5),rows=[dict(time_s=0)],receipts=[])
    key=("task",10,2,fc.Scenario(mode="standby").model_dump_json())
    memo.save(key,branch,"first")
    for different in (("other",*key[1:]),("task",11,*key[2:]),
                      ("task",10,3,key[3]),(*key[:3],fc.Scenario(mode="standby",at_s=1).model_dump_json())):
        assert memo.lookup(different) is None
    result=memo.lookup(key)
    assert not result["timing"]["hit"] and result["timing"]["reused_from"]=="first"
    result["rows"].clear()
    assert memo.lookup(key)["rows"]==branch["rows"]
    memo.budget=memo.size
    memo.save(("next",*key[1:]),branch,"second")
    assert memo.lookup(key) is None
    memo.save(key,dict(branch,receipts=[{"rejection":"failed"}]),"bad")
    assert memo.lookup(key) is None


def test_weak_candidate_and_automatic_rollback_replenish_full_wave():
    from types import SimpleNamespace
    from sat_sim.interactive import twin_forecast as fc
    pool=fc.HotSnapshots()
    tape=pool.tape=fc.WheelTape("rollback")
    trial=SimpleNamespace(phase="active",confidence=.9,trial=object(),
                          profile=SimpleNamespace(values=(0.,)*8))
    for seq in range(1,21):
        tape.append(seq,trial)
    pool.entries=[SimpleNamespace(tape=tape,candidate=True,sequence=20) for _ in range(fc.BURST)]
    pool.entries.extend(SimpleNamespace(tape=tape,candidate=False,sequence=20) for _ in range(fc.WAVE))
    assert pool._reserve(tape,20)==(None,False,18)
    tape.append(21,SimpleNamespace(phase="automatic",trial=None))
    assert not tape.active and tape.weak_ticks==0
    assert pool._reserve(tape,21)[1:]==(False,21)
    pool.ready=SimpleNamespace(wait=lambda seconds: waits.append(seconds))
    waits=[]
    pool.pacing(tape.key)
    assert waits==[.28]
