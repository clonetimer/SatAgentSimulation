import math

import pytest

from sat_sim.interactive import twin, twin_state as st, twin_forecast as fc
from sat_sim.interactive.twin_health import Health, Limits


def test_state_gain_discrete_hold_missing_and_quaternion_sign():
    sim = {st.SOC:.5, "mission.mode_code":1, **dict(zip(st.ATTITUDE,[1.,0.,0.,0.]))}
    obs = {st.SOC:.8, "mission.mode_code":2, **dict(zip(st.ATTITUDE,[-1.,0.,0.,0.]))}
    pair = dict(simulation=sim,physical=obs)
    a = pair["analysis"] = st.analyze(pair,None,.5)
    assert a["state"][st.SOC] == pytest.approx(.65)
    assert a["state"]["mission.mode_code"] == 2
    assert a["innovation"]["angle_deg"] == 0
    assert st.vector(a["state"],st.ATTITUDE) == [1.,0.,0.,0.]
    b = st.analyze(dict(simulation={st.SOC:.55},physical={}),pair,1.)
    assert b["state"][st.SOC] == pytest.approx(.70)
    assert not b["observed"]
    assert obs[st.SOC] == .8 and sim[st.SOC] == .5


def test_missing_or_delayed_wheel_cannot_use_truth():
    k = st.WHEELS[0]
    raw = "adcs.rw.actual_speed_rad_s_0"
    pair = dict(sample={},physical={k:9000},simulation={k:10,raw:10})
    assert st.analyze(pair,None,1.)["state"][k] == 10
    pair["received"] = dict(corrected={raw:4},candidate={raw:3})
    assert st.analyze(pair,None,1.)["state"][k] == 11


def test_health_threshold_interruption_plateau():
    h = Health(Limits())
    def update(i,soc):
        return h.update(dict(t=i*.5,physical={} if soc is None else {st.SOC:soc},
                             simulation={st.SOC:.9}))
    for i in range(6):
        result=update(i,.4-.01*i)
        assert bool(result["residuals"]) == (i>=2)
    assert result["trends"]["soc"]["remaining_s"] == pytest.approx(2.5)
    for i in range(6,10):
        result=update(i,.35)
    assert result["trends"]["soc"]["status"] == "stable"
    assert update(10,None) == dict(residuals=[],trends={})
    assert update(11,.31)["trends"]["soc"]["status"] == "learning"
    assert update(12,.29)["trends"]["soc"]["remaining_s"] == 0


def test_three_orbits():
    from sat_sim.orbit.medium import EARTH_MU_M3_S2 as mu
    r = 6878137.
    state = dict(zip((*st.POSITION,*st.VELOCITY),[r,0,0,0,math.sqrt(mu/r),0]))
    arc=fc.long_arc(state,3)
    assert len(arc["rows"])==541
    assert arc["rows"][-1]["position_m"] == pytest.approx([r,0,0],abs=.01)
    assert arc["rows"][-1]["time_s"] == pytest.approx(3*arc["period"])


def test_independent_native_commands_and_seed():
    pytest.importorskip("Basilisk")
    cfg=twin.Design(name="测试",duration=8,physical={"propellant_kg":1.2},simulation={})
    engine=twin.engine("tc-test",cfg.physical,8)
    try:
        row=twin.project(list(engine.advance_to(4))[-1])
    finally:
        engine.abort()
    pair=dict(physical=row,simulation=row)
    pair["analysis"]=st.analyze(pair,None,1.)
    baseline=fc.project_case(cfg,pair,fc.Scenario(),4)
    alternate=fc.project_case(cfg,pair,fc.Scenario(mode="downlink",attitude=(10,0,0),heater_w=20),4)
    assert len(alternate["receipts"])==3
    assert not any(x["rejection"] for x in alternate["receipts"])
    assert baseline["summary"]["generated"]>alternate["summary"]["generated"]
    for case in (baseline,alternate):
        assert len(case["rows"])==9
        for k in (*st.POSITION,*st.VELOCITY,*st.ATTITUDE,*st.OMEGA,*st.WHEELS,st.SOC,st.BATTERY,st.FUEL,st.STORAGE):
            assert case["rows"][0][k]==pytest.approx(row[k],abs=1e-6)

def test_calibrated_capacity_trend_resets_on_rollback():
    health = Health(Limits(capacity=100))
    for i in range(7):
        pair = dict(t=i*.5, physical={}, simulation={}, calibration=dict(
            group="power",phase="active",mode="continuous",
            applied=dict(battery_capacity_wh=120-i,solar_efficiency=.25)))
        data=health.update(pair)
    assert data["trends"]["capacity"]["remaining_s"] == pytest.approx(7)
    pair["calibration"]["phase"]="manual"
    assert not health.update(pair)["trends"]
    pair["calibration"]["phase"]="active"
    assert health.update(pair)["trends"]["capacity"]["status"]=="learning"


def test_native_history_replays_queue_clock_and_control_without_future_rows():
    pytest.importorskip("Basilisk")
    cfg=twin.Design(name="双队列",duration=15,physical={},simulation={"dual_queue":True})
    runtime=twin.engine("queue-reference",cfg.simulation,cfg.duration)
    try:
        rows=runtime.advance_to(10)
    finally:
        runtime.abort()
    prefix=[dict(t=row["time_s"],sequence=i,physical={},simulation=twin.project(row))
            for i,row in enumerate(rows[:14])]
    frame=prefix[-1]
    frame["analysis"]=st.analyze(frame,None,1.)
    warm=fc.project_case(cfg,frame,fc.Scenario(),3,prefix)
    cold=fc.project_case(cfg,frame,fc.Scenario(),3)
    assert warm["rows"][0]["native_time_s"]==6.5
    assert cold["rows"][0]["native_time_s"]==0
    assert cold["rows"][0]["comm.cumulative_delivered_bits"]!=warm["rows"][0]["comm.cumulative_delivered_bits"]
    for i,row in enumerate(warm["rows"]):
        assert row["time_s"]==i*.5
        ref=rows[13+i]
        assert row["native_time_s"]==ref["time_s"]
        for k in ("adcs.imu_1.sample_time_s","comm.data_queue.stream_1.queue_bits",
                  "comm.data_queue.stream_2.downlinked_packets","comm.data_queue.stream_2.assembly_bits",
                  "adcs.control.applied_torque_nm_0",fc.ANGLE,"orbit.eclipse_factor",st.SOC,st.STORAGE):
            assert row[k]==pytest.approx(ref[k],abs=1e-10)
    alt=fc.project_case(cfg,frame,fc.Scenario(mode="downlink"),3,prefix)
    assert alt["receipts"][0]["native_time_s"]==7
    assert alt["rows"][2]["mission.mode_code"]==2
    assert alt["rows"][0]==warm["rows"][0]
    assert alt["summary"]["generated"]<warm["summary"]["generated"]
    with pytest.raises(ValueError,match="历史帧不连续"):
        fc.project_case(cfg,frame,fc.Scenario(),2,prefix[1:])
    frame["simulation"][st.STORAGE]+=100
    with pytest.raises(ValueError,match="与归档不一致"):
        fc.project_case(cfg,frame,fc.Scenario(),2,prefix)


def test_incremental_barrier_reuses_only_uncommanded_native_worker():
    pytest.importorskip("Basilisk")
    from types import SimpleNamespace
    cfg=twin.Design(name="快照",duration=120,physical={"multi_pass":True},
                    simulation={"multi_pass":True,"dual_queue":True})
    runtime=twin.engine("barrier-reference",cfg.simulation,cfg.duration)
    try:
        rows=runtime.advance_to(100)
    finally:
        runtime.abort()
    store=SimpleNamespace(snapshots=fc.HotSnapshots())

    def branch(sec,mode="incremental",warm=False,case=None,key="test"):
        seq=sec*2
        request=fc.Request(startup=mode,sequence=seq,horizon=4,prepare_only=warm)
        frame=dict(sequence=seq,t=sec,simulation=twin.project(rows[seq]))
        return fc.project_case(cfg,frame,case or fc.Scenario(),4,store=store,key=key,request=request)

    try:
        warm=branch(80,warm=True)
        assert warm["timing"]["replayed_s"]==80
        assert store.snapshots.times("test")==[80]
        assert store.snapshots.take("test",79) is None
        assert store.snapshots.take("other",80) is None
        cold=branch(88,"history")
        assert not cold["timing"]["hit"]
        hot=branch(88)
        assert hot["timing"]["hit"] and hot["timing"]["replayed_s"]==8
        assert hot["rows"]==cold["rows"]
        assert hot["rows"][0]["comm.radio.selected_station"]==1
        assert hot["rows"][-1]["comm.radio.selected_station"]==2
        assert store.snapshots.times("test")==[92]
        taken=branch(92,case=fc.Scenario(mode="downlink"))
        assert taken["timing"]["hit"] and taken["timing"]["replayed_s"]==0
        assert taken["receipts"][0]["native_time_s"]==92.5
        assert not store.snapshots.times("test")
        restored=branch(92)
        assert not restored["timing"]["hit"]
        assert restored["rows"][-1]["mission.mode_code"]!=taken["rows"][-1]["mission.mode_code"]
    finally:
        store.snapshots.close()
    assert not store.snapshots.times("test")


def test_snapshot_pool_bound_and_eviction():
    from types import SimpleNamespace
    pool=fc.HotSnapshots()
    dropped=[]
    for i in range(6):
        runtime=SimpleNamespace(current_time_s=i,abort=lambda n=i:dropped.append(n))
        pool.keep(fc.Barrier("test",str(i),runtime,None))
    assert dropped==[0,1]
    b=pool.take("test",4.5)
    assert b.session=="4"
    b.runtime.abort()
    pool.close()
    assert sorted(dropped)==list(range(6))
