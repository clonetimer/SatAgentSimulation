import pytest

pytest.importorskip("Basilisk")
from Basilisk.utilities import SimulationBaseClass, simIncludeRW, simIncludeGravBody
from Basilisk.simulation import spacecraft, reactionWheelStateEffector
from sat_sim.interactive.twin_native import checkpoint, restore_plant, schedule_state
from types import SimpleNamespace
from Basilisk.architecture import messaging


def make():
    s = SimulationBaseClass.SimBaseClass()
    p = s.CreateNewProcess("p")
    t = s.CreateNewTask("t", 100000000)
    p.addTask(t)
    sc = spacecraft.Spacecraft()
    sc.hub.mHub = 100.0
    sc.hub.IHubPntBc_B = [[30.0, 0.0, 0.0], [0.0, 40.0, 0.0], [0.0, 0.0, 50.0]]
    sc.hub.r_CN_NInit = [[7000000.0], [0.0], [0.0]]
    sc.hub.v_CN_NInit = [[0.0], [7500.0], [0.0]]
    sc.hub.omega_BN_BInit = [[0.02], [-0.01], [0.003]]
    g = simIncludeGravBody.gravBodyFactory()
    g.createEarth().isCentralBody = True
    g.addBodiesTo(sc)
    f = simIncludeRW.rwFactory()
    for i in range(3):
        f.create(
            "Honeywell_HR16",
            [float(j == i) for j in range(3)],
            maxMomentum=50.0,
            Omega=100.0 * (i + 1),
        )
    rw = reactionWheelStateEffector.ReactionWheelStateEffector()
    f.addToSpacecraft("rw", rw, sc)
    command = messaging.ArrayMotorTorqueMsg()
    rw.rwMotorCmdInMsg.subscribeTo(command)
    s.AddModelToTask("t", rw, 2)
    s.AddModelToTask("t", sc, 1)
    s.InitializeSimulation()
    return s, sc, rw, f, g, command


def step(a, n):
    s, sc, rw = a[:3]
    msg = messaging.ArrayMotorTorqueMsgPayload()
    msg.motorTorque = [0.003, -0.002, 0.001] if n % 2 else [-0.001, 0.002, 0.003]
    a[-1].write(msg, s.TotalSim.CurrentNanos)
    s.ConfigureStopTime(n * 500000000)
    s.ExecuteSimulation()
    q = SimpleNamespace(save_native=True, save_schedule=True)
    checkpoint(q, s, sc, rw)
    return schedule_state(s), q.native[1]


@pytest.mark.parametrize("origin", [21, 127, 1200])
def test_direct_native_jump(origin):
    import json

    a = make()
    c, data = step(a, origin)
    b = make()
    step(b, 0)
    with pytest.raises(ValueError):
        restore_plant(*b[:3], dict(c, ticks=[0] * 8), data)
    restore_plant(*b[:3], json.loads(json.dumps(c)), data)
    assert b[1].CallCounts < a[1].CallCounts
    for i in range(origin + 1, origin + 21):
        assert step(a, i) == step(b, i)


@pytest.mark.parametrize("energy,dual,ack", [
    (False, False, False), (True, False, False), (True, True, False),
    (True, True, True), (True, True, "gap"),
])
def test_automatic_feedback_jump_preserves_native_history(energy, dual, ack, monkeypatch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, LOOP, ANGLE

    from sat_sim.interactive.twin_energy import FIELDS

    domain = Domain(
        rw_viscous_friction_nms=0.00005,
        controller_k=4.5,
        dual_queue=dual, ack_queue=bool(ack),
        temperature_c=10.3 if energy else 16.85,
        battery_heater_power_w=100,
    )

    if ack == "gap":
        # Only in this test, hold packet 32 for retry and let 33 arrive first.
        native = Domain.native
        monkeypatch.setattr(Domain, "native", lambda d: {
            **native(d), "downlink_fail_first_sequence": 32,
            "downlink_lose_first_ack_sequence": 31,
        })
    source = DrivenWheelProfile(domain)
    source.save_native = source.save_schedule = True
    source.save_energy = energy
    source.native_hook = twin_native.checkpoint
    original = engine(uuid4().hex, domain, 20, source)
    try:
        start = original.advance_to(10.5)
        if ack == "gap":
            assert start[-1]["comm.ground_rx.buffered_packets"] > 0
        restored = DrivenWheelProfile(domain)
        restored.jump_data = source.native[1]
        restored.jump_hook = twin_native.jump
        restored.restore_energy = energy
        branch = engine(uuid4().hex, domain, 20, restored)
        try:
            assert not branch.advance_to(10.5)
            assert restored.jumped
            expected = original.advance_to(12.5)
            actual = branch.advance_to(12.5)
            assert len(expected) == len(actual) == 4
            if ack == "gap":
                assert actual[-1]["comm.fec.timeout_count"] > 0
                assert actual[-1]["comm.fec.retransmitted_packets"] >= 2
                assert actual[-1]["comm.ground_rx.buffered_packets"] == 0
            for x, y in zip(actual, expected, strict=True):
                if energy:
                    # Already inside the deadband. Cold initialization would turn it off.
                    assert x["thermal.heater.heater_on"] == 1
                    assert x["thermal.battery_temp_c"] > 10.35
                    if dual:
                        for k in y:
                            if k.startswith(("comm.data_queue.", "comm.fec.", "comm.ground_rx.", "data.")):
                                assert x[k] == y[k], k
                        if ack:
                            assert y["comm.fec.waiting_feedback_packets"] > 0
                    for key in FIELDS:
                        assert x[key] == pytest.approx(y[key], abs=1e-10), key
                for key in ("time_s", ANGLE, *LOOP):
                    assert x.get(key) == y.get(key), key
        finally:
            branch.abort()
    finally:
        original.abort()


@pytest.mark.parametrize("epoch", [2.5, 19., 24., 50., 58.])
def test_radio_jump(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, HISTORY_FIELDS
    d = Domain(dual_queue=True, ack_queue=True, radio_pass=True)
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, d, 100, a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex, d, 100, b)
        try:
            branch.advance_to(epoch)
            assert b.jumped
            for x, y in zip(branch.advance_to(epoch+8), main.advance_to(epoch+8), strict=True):
                for key in HISTORY_FIELDS:
                    assert x.get(key) == y.get(key), (epoch, x["time_s"], key)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch", [14., 15., 15.5, 16., 20.5, 30., 41., 45.5, 48.])
def test_transfer_jump(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native, twin_propulsion
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile
    d = Domain(short_transfer=True, propellant_kg=1, initial_pointing_error_deg=.2)
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, d, 100, a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex, d, 100, b)
        try:
            branch.advance_to(epoch)
            assert b.jumped
            predicted = branch.advance_to(60.)
            expected = main.advance_to(60.)
            assert predicted[-1]["transfer.phase"] == 5
            assert predicted[-1]["propulsion.impulse_ns"] == pytest.approx(36.)
            for x,y in zip(predicted,expected,strict=True):
                for key in twin_propulsion.FIELDS:
                    assert x[key] == y[key], (epoch,x["time_s"],key)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch,cancel", [(t, False) for t in (3., 7., 10., 14., 19., 24.)] + [(10., True)])
def test_mission_restore(epoch, cancel):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, MISSION_FIELDS
    commands = [(6, "pause"), (8, "standby"), (12, "resume")]
    if cancel:
        commands[1:1] = [(6.5, "pause"), (7, "cancel")]
    d = Domain(
        timeline=[(1, "observation"), (10, "downlink"), (16, "standby")],
        commands=commands,
    )
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex,d,100,a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex,d,100,b)
        try:
            branch.advance_to(epoch)
            assert b.mission.snapshot() == a.mission.snapshot()
            predicted = branch.advance_to(26.)
            expected = main.advance_to(26.)
            assert predicted[-1]["mission.timeline.status"] == (5 if cancel else 4)
            assert predicted[-1]["mission.commands.rejected"] == (2 if cancel else 0)
            assert b.mission.snapshot() == a.mission.snapshot()
            assert predicted[-1]["mission.commands.executed"] == 3
            assert b.mission.rows == (((1., 1), (10., 2), (16., 0)) if cancel else ((1., 1), (16., 2), (22., 0)))
            for x,y in zip(predicted,expected,strict=True):
                for k in MISSION_FIELDS:
                    assert x[k] == pytest.approx(y[k], abs=1e-6, rel=0), (epoch,x["time_s"],k)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch", [3., 8., 12., 13., 16., 21.])
def test_wheel_event_restore(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, EVENT_FIELDS, ANGLE
    d = Domain(wheel_events=[
        dict(kind="motor", wheel=1, start=6, duration=6),
        dict(kind="drag", wheel=2, start=4, duration=16, rise=10, peak=.0001),
        dict(kind="jam", wheel=3, start=15, duration=2),
    ])
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex,d,100,a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex,d,100,b)
        try:
            branch.advance_to(epoch)
            clock = round(epoch * 1e9)
            assert b.injection.snapshot(clock) == a.injection.snapshot(clock)
            predicted = branch.advance_to(26.)
            expected = main.advance_to(26.)
            for x, y in zip(predicted, expected, strict=True):
                t = x["time_s"]
                assert x["label.fault_active"] == (6 <= t < 12 or 15 <= t < 17)
                assert x["label.degradation_active"] == (4 <= t < 20)
                drag = .0001 * min(1, (t-4)/10) if 4 <= t < 20 else 0
                assert x["adcs.rw.effective_drag_nms_1"] == pytest.approx(drag)
                for k in (*EVENT_FIELDS, ANGLE, "adcs.control.applied_torque_nm_0"):
                    if k in y:
                        assert x[k] == pytest.approx(y[k], abs=1e-9), (t, k)
        finally:
            branch.abort()
    finally:
        main.abort()


def test_twin_event_hold_and_snapshot_guard():
    from sat_sim.interactive.twin_events import WheelEvent, WheelEvents

    plan = [WheelEvent(kind="drag", wheel=1, start=1, rise=2, peak=.001)]
    source = WheelEvents(plan)
    clock = 2_000_000_000
    source.apply(clock)
    saved = source.snapshot(clock)
    branch = WheelEvents(plan)
    branch.restore(clock, saved)
    branch.apply(200 * clock)
    state = branch.snapshot(200 * clock)["events"][0]
    assert state["active"] and state["remaining"] is None
    assert state["progress"] == 1 and state["drag"] == .001
    assert source.snapshot(clock) == saved
    incompatible = WheelEvents([plan[0].model_copy(update={"duration": 3.})])
    with pytest.raises(ValueError, match="不一致"):
        incompatible.restore(clock, saved)


@pytest.mark.parametrize("epoch", [3., 8., 12., 13., 16., 21.])
def test_sensor_event_restore(epoch):
    from math import radians
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, SENSOR_FIELDS, ANGLE
    held = epoch == 12.
    d = Domain(wheel_events=[dict(kind="motor", wheel=1, start=9, duration=6)] if held else [],
               sensor_events=[
        dict(kind="star", start=6, duration=None if held else 8),
        dict(kind="gyro", start=10, duration=None if held else 10, axis="y", bias=.15),
    ])
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex,d,100,a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex,d,100,b)
        try:
            branch.advance_to(epoch)
            clock = round(epoch * 1e9)
            assert b.injection.snapshot(clock) == a.injection.snapshot(clock)
            predicted = branch.advance_to(26.)
            expected = main.advance_to(26.)
            for x, y in zip(predicted, expected, strict=True):
                t = x["time_s"]
                assert x["adcs.star_tracker.valid"] == int(not (t >= 6 and (held or t < 14)))
                assert x["adcs.sensor.gyro_bias_rad_s_y"] == pytest.approx(
                    radians(.15) if t >= 10 and (held or t < 20) else 0.)
                if held:
                    assert "adcs.sensor.star_remaining_s" not in x
                    assert x["adcs.rw.event_active_0"] == int(9 <= t < 15)
                for k in (*SENSOR_FIELDS, ANGLE, "adcs.control.applied_torque_nm_0"):
                    if not (held and k.endswith("_remaining_s")):
                        assert x[k] == pytest.approx(y[k], abs=1e-9), (t, k)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch", [3., 8., 10., 13., 16., 22.])
def test_vector_event_restore(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, VECTOR_FIELDS, ANGLE
    d = Domain(sensor_events=[
        dict(kind="sun", start=6, duration=6),
        dict(kind="mag", start=9, duration=6),
        dict(kind="sun_drift", start=4, duration=15, rise=10, bias=1),
        dict(kind="mag_drift", start=5, duration=16, rise=12, axis="y", bias=2),
    ])
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex,d,100,a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex,d,100,b)
        try:
            branch.advance_to(epoch)
            clock = round(epoch * 1e9)
            assert b.injection.snapshot(clock) == a.injection.snapshot(clock)
            if epoch == 10:
                history = b.injection.snapshot(clock)["vectors"]["history"]
                assert history["sun"][0] == 5_900_000_000
                assert history["mag"][0] == 8_900_000_000
            predicted = branch.advance_to(26.)
            expected = main.advance_to(26.)
            for x, y in zip(predicted, expected, strict=True):
                t = x["time_s"]
                assert x["adcs.sun_sensor.valid"] == int(not 6 <= t < 12)
                assert x["adcs.magnetometer.valid"] == int(not 9 <= t < 15)
                assert x["adcs.sensor.sun_bias_deg"] == pytest.approx(
                    min(1., (t-4)/10) if 4 <= t < 19 else 0.)
                assert x["adcs.sensor.mag_bias_ut"] == pytest.approx(
                    2*min(1., (t-5)/12) if 5 <= t < 21 else 0.)
                raw = x["adcs.magnetometer.raw_tesla_y"]
                assert x["adcs.magnetometer.tesla_y"] == pytest.approx(
                    0 if 9 <= t < 15 else raw + x["adcs.sensor.mag_bias_ut"]*1e-6, abs=1e-14)
                for k in (*VECTOR_FIELDS, ANGLE):
                    assert x[k] == pytest.approx(y[k], abs=1e-11, rel=0), (t, k)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch", [2., 6., 10., 14., 18., 24.])
def test_power_event_restore(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, EPS_FIELDS, twin_energy
    d = Domain(power_events=[
        dict(kind="solar", start=3, duration=17, rise=5, percent=97),
        dict(kind="capacity", start=4, duration=18, rise=10, percent=15),
        dict(kind="resistance", start=5, duration=18, rise=10, percent=100),
        dict(kind="trip", start=8, duration=5, branch="payload", delay=3),
    ])
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex,d,100,a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex,d,100,b)
        try:
            branch.advance_to(epoch)
            clock = round(epoch * 1e9)
            assert b.eps_events.snapshot(clock) == a.eps_events.snapshot(clock)
            predicted = branch.advance_to(26.)
            expected = main.advance_to(26.)
            for x, y in zip(predicted, expected, strict=True):
                t = x["time_s"]
                assert x["eps.restore_wait_s"] == pytest.approx(16-t if 13<=t<16 else 0)
                assert x["eps.battery_capacity_ratio"] == pytest.approx(
                    1-.15*min(1.,(t-4)/10) if 4 <= t < 22 else 1.)
                assert x["eps.internal_resistance_ohm"] == pytest.approx(
                    .08*(1+min(1.,(t-5)/10)) if 5 <= t < 23 else .08)
                assert x["eps.pdu.payload_enabled"] == int(not 8 <= t < 16), t
                if 8 <= t < 20:
                    assert x["eps.discharge_w"] > 0
                if t >= 20:
                    assert x["eps.charge_w"] > 0
                assert x["eps.net_power_w"] == pytest.approx(
                    x["eps.solar_array_power_w"] - x["eps.branch.total_power_w"] - x["eps.internal_loss_w"])
                for k in (*EPS_FIELDS, *twin_energy.FIELDS):
                    if k in y:
                        assert x[k] == pytest.approx(y[k], abs=1e-8, rel=0), (t, k)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("soc", [62, 70])
def test_power_trip_without_degradation(soc):
    from uuid import uuid4
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile
    from sat_sim.interactive import twin_native

    d = Domain(soc_percent=soc, power_events=[dict(kind="trip", branch="comm", start=1, duration=2, delay=2)])
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, d, 10, a)
    try:
        main.advance_to(4.)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex, d, 10, b)
        try:
            branch.advance_to(4.)
            for x, y in zip(branch.advance_to(7.), main.advance_to(7.), strict=True):
                assert x["eps.internal_loss_w"] == 0
                assert x["eps.pdu.comm_enabled"] == y["eps.pdu.comm_enabled"] == (soc >= 65 and x["time_s"] >= 5)
                assert x["eps.battery_energy_j"] == pytest.approx(y["eps.battery_energy_j"],abs=1e-8)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch",[6.,14.])
def test_thermal_event_restore(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, TH_FIELDS, twin_energy
    d = Domain(temperature_c=7, battery_heater_power_w=65, thermal_events=[
        dict(kind="heater",start=4,duration=5),
        dict(kind="radiator",deployment="deploy",start=3,duration=18,rise=5),
        dict(kind="conductance",start=6,duration=16,rise=8),
        dict(kind="probe",start=12,duration=5,bias=12),
    ])
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex,d,100,a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex,d,100,b)
        try:
            branch.advance_to(epoch)
            clock = round(epoch * 1e9)
            assert b.thermal_events.snapshot(clock) == a.thermal_events.snapshot(clock)
            predicted = branch.advance_to(26.)
            expected = main.advance_to(26.)
            for x, y in zip(predicted, expected, strict=True):
                t = x["time_s"]
                assert x["thermal.heater.heater_on"] == int(not (4<=t<9 or 12<=t<17))
                assert x["thermal.radiator_w"] > 0
                assert x["thermal.radiator_ratio"] == pytest.approx(
                    1-.4*min(1.,(t-3)/5) if 3 <= t < 21 else 1.)
                assert x["thermal.battery_link_w_k"] == pytest.approx(
                    .5*(1-.4*min(1.,(t-6)/8)) if 6 <= t < 22 else .5)
                assert x["thermal.probe_c"] == pytest.approx(
                    x["thermal.battery_temp_k"] - 273.15 + x["thermal.probe_bias_c"])
                assert x["thermal.probe_bias_c"] == (12 if 12<=t<17 else 0)
                for k in (*TH_FIELDS, *twin_energy.FIELDS):
                    if k in y:
                        assert x[k] == pytest.approx(y[k], abs=1e-8, rel=0), (t, k)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch,combined", [(8., False), (11., False), (15., False), (16., True)])
def test_comm_event_jump(epoch, combined):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, HISTORY_FIELDS
    options = dict(dual_queue=True, ack_queue=True, radio_pass=True, comm_events=[
        dict(kind="tx_loss", start=6, rise=4, duration=13, percent=75),
        dict(kind="outage", start=9, duration=4),
        dict(kind="storage", start=12, duration=6, partition="1"),
    ])
    if combined:
        options.update(
            short_transfer=True, propellant_kg=1, initial_pointing_error_deg=.2,
            power_events=[dict(kind="trip", branch="comm", start=8, duration=5, delay=3)],
            wheel_events=[dict(kind="jam", wheel=3, start=15, duration=2)],
            prop_events=[dict(kind="valve_closed", start=17, duration=1.5)],
        )
    d = Domain(**options)
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, d, 100, a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex, d, 100, b)
        try:
            branch.advance_to(epoch)
            assert b.jumped
            for x, y in zip(branch.advance_to(epoch+8), main.advance_to(epoch+8), strict=True):
                t = x["time_s"]
                if combined:
                    for key in ("adcs.pointing_error_deg", "label.power_safe_mode_engaged",
                                "eps.pdu.comm_enabled", "propulsion.burn_permitted", "propulsion.total_thrust_n"):
                        assert x[key] == y[key], (t, key)
                assert x["comm.partition_1.readable"] == int(not 12<=t<18)
                if 9<=t<13:
                    assert not x["comm.link_budget.link_active"]
                for key in HISTORY_FIELDS:
                    assert x.get(key) == y.get(key), (epoch, x["time_s"], key)
        finally:
            branch.abort()
    finally:
        main.abort()


def test_comm_event_preserves_original_permissions():
    from types import SimpleNamespace
    from sat_sim.interactive.twin_comm_events import CommEvent, CommEvents

    plan = [CommEvent(kind="storage", start=0, duration=3, access="both", partition="both")]
    events = CommEvents(plan)
    events.storage = SimpleNamespace(read_permissions=[False, True], write_permissions=[True, False])
    events.apply(0)
    saved = events.snapshot(0)
    assert events.storage.read_permissions == events.storage.write_permissions == [False, False]
    branch = CommEvents(plan)
    branch.storage = events.storage
    branch.restore(0, saved)
    branch.apply(3_000_000_000)
    assert branch.storage.read_permissions == [False, True]
    assert branch.storage.write_permissions == [True, False]
    with pytest.raises(ValueError):
        branch.restore(3_000_000_000, saved)


@pytest.mark.parametrize("epoch", [16., 18., 42.])
def test_prop_event_jump(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native, twin_propulsion
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile
    from sat_sim.interactive.twin_prop_events import FIELDS
    d = Domain(prop_events=[
        dict(kind="thrust_loss",start=15,duration=6,rise=2,percent=30),
        dict(kind="valve_closed",start=17,duration=1.5),
        dict(kind="isp_loss",start=39,duration=5,rise=2,percent=20),
        dict(kind="leak",start=16,duration=27,grams_s=.5),
    ],short_transfer=True, propellant_kg=1, initial_pointing_error_deg=.2)
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, d, 100, a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex, d, 100, b)
        try:
            branch.advance_to(epoch)
            assert b.jumped
            predicted = branch.advance_to(60.)
            expected = main.advance_to(60.)
            assert predicted[-1]["transfer.phase"] == 5
            assert predicted[-1]["propulsion.impulse_ns"] == pytest.approx(24.956,abs=.002)
            assert predicted[-1]["propulsion.isp_s"] == 200.
            by_time = {x["time_s"]:x for x in expected}
            if epoch < 18:
                assert by_time[18]["propulsion.total_thrust_n"] == 0
                assert 0 < by_time[19]["propulsion.total_thrust_n"] < by_time[20]["propulsion.total_thrust_n"]
                assert by_time[18]["propulsion.impulse_ns"] == by_time[17]["propulsion.impulse_ns"]
                assert by_time[18]["propulsion.burned_kg"] == by_time[17]["propulsion.burned_kg"]
            if epoch < 42:
                assert by_time[42]["propulsion.isp_s"] == 160
                assert by_time[42]["propulsion.total_thrust_n"] == pytest.approx(4)
                assert by_time[44]["propulsion.burned_kg"]-by_time[42]["propulsion.burned_kg"] == pytest.approx(8/(160*9.80665),rel=1e-4)
            assert predicted[-1]["propulsion.leaked_kg"] == pytest.approx(.0135)
            for x,y in zip(predicted,expected,strict=True):
                assert x["propulsion.burned_kg"] + x["propulsion.leaked_kg"] == pytest.approx(x["propulsion.propellant_used_kg"],abs=1e-9)
                for key in (*FIELDS,*twin_propulsion.FIELDS):
                    assert x[key] == y[key], (epoch,x["time_s"],key)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("epoch", [8., 10., 16., 21.])
def test_payload_event_jump(epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile, HISTORY_FIELDS
    d = Domain(timeline=[(0,"standby"),(1,"observation"),(15,"standby"),(18,"observation"),(28,"standby")],
               initial_pointing_error_deg=.2, payload_events=[
        dict(kind="shutdown",start=9,duration=3),
        dict(kind="rate_loss",start=4,duration=18,rise=3,percent=40),
        dict(kind="angle_bias",start=6,duration=17,bias_deg=.5),
        dict(kind="drop",start=7,duration=18,every=3),
    ])
    a = DrivenWheelProfile(d)
    a.save_native = a.save_schedule = a.save_energy = True
    a.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, d, 100, a)
    try:
        main.advance_to(epoch)
        b = DrivenWheelProfile(d)
        b.jump_data = a.native[1]
        b.jump_hook = twin_native.jump
        b.restore_energy = True
        branch = engine(uuid4().hex, d, 100, b)
        try:
            branch.advance_to(epoch)
            assert b.jumped
            for x, y in zip(branch.advance_to(29.), main.advance_to(29.), strict=True):
                assert x["data.storage_bits"] + x["comm.cumulative_delivered_bits"] == pytest.approx(
                    x["payload.cumulative_bits"], abs=1e-5)
                if 9<=x["time_s"]<12 or 15<=x["time_s"]<18:
                    assert not x["payload.active"]
                if x["time_s"] in (12.5,18.5):
                    assert x["payload.active"] and x["payload.generated_bps"] > 0
                    assert x["payload.last_error_deg"] == .5
                if x["time_s"] == 29.:
                    assert x["payload.dropped_frames"] == 15
                    assert x["payload.frame_count"] == 81
                    assert x["payload.last_error_deg"] == 0
                for key in (*HISTORY_FIELDS, "payload.generated_bps"):
                    if key=="comm.cumulative_delivered_bits":
                        assert x[key] == pytest.approx(y[key],abs=1e-5)
                        continue
                    assert x.get(key) == y.get(key), (epoch, x["time_s"], key)
        finally:
            branch.abort()
    finally:
        main.abort()


def test_history_reader_releases_lock_between_native_steps(tmp_path):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace
    from sat_sim.interactive.twin_forecast import history_frames

    path = tmp_path / "frames.sqlite"
    store = SimpleNamespace(db=lambda: sqlite3.connect(path, timeout=0))
    with closing(store.db()) as writer:
        writer.execute("CREATE TABLE frames(task, seq, pair)")
        writer.executemany("INSERT INTO frames VALUES ('a', ?, ?)", [(i, str(i)) for i in range(70)])
        writer.commit()
        rows = history_frames(store, "a", -1, 65)
        assert next(rows) == 0
        writer.execute("INSERT INTO frames VALUES ('b', 0, '0')")
        writer.commit()
        assert list(rows) == list(range(1, 66))


@pytest.mark.parametrize("strategy,epoch", [("continue", 16.), ("delay", 23.), ("continue", 24.)])
def test_recovery_keeps_interlock_and_resumes_once(strategy, epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile

    domain = Domain(short_transfer=True, propellant_kg=1, initial_pointing_error_deg=.2,
                    recovery_policy=strategy,
                    wheel_events=[dict(kind="jam", wheel=3, start=15, duration=2)],
                    prop_events=[dict(kind="valve_closed", start=17, duration=1.5)])
    profile = DrivenWheelProfile(domain)
    profile.save_native = profile.save_schedule = profile.save_energy = True
    profile.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, domain, 100, profile)
    try:
        prefix = main.advance_to(epoch)
        restored = DrivenWheelProfile(domain)
        restored.jump_data = profile.native[1]
        restored.jump_hook = twin_native.jump
        restored.restore_energy = True
        branch = engine(uuid4().hex, domain, 100, restored)
        try:
            branch.advance_to(epoch)
            expected = [row for i in range(int(epoch*2)+1,121) for row in main.advance_to(i/2)]
            predicted = branch.advance_to(60.)
            rows = [*prefix, *expected]
            assert any(x["transfer.phase"] == 10 for x in rows)
            start = rows[-1]["transfer.retry_start"]
            ready = rows[-1]["transfer.retry_ready"]
            assert ready >= 18.5 and start >= ready + (6 if strategy == "delay" else 1)
            assert rows[-1]["transfer.phase"] == 5
            assert all(x["propulsion.total_thrust_n"] == 0 for x in rows if 17 <= x["time_s"] < start)
            for x, y in zip(predicted, expected, strict=True):
                for key in ("transfer.retry_start", "transfer.first_start_s", "transfer.remaining_delta_v_m_s", "transfer.phase", "propulsion.total_thrust_n",
                            "propulsion.propellant_used_kg", "transfer.position_error_m"):
                    assert x[key] == pytest.approx(y[key], abs=1e-8)
        finally:
            branch.abort()
    finally:
        main.abort()


@pytest.mark.parametrize("policy,epoch", [("continue", 16.), ("continue", 28.), ("delay", 33.)])
def test_repeated_transfer_recovery(policy, epoch):
    from uuid import uuid4
    from sat_sim.interactive import twin_native, twin_propulsion
    from sat_sim.interactive.twin import Domain, engine
    from sat_sim.interactive.twin_forecast import DrivenWheelProfile

    domain = Domain(short_transfer=True, propellant_kg=1, initial_pointing_error_deg=.2,
                    repeated_recovery=True, recovery_policy=policy,
                    wheel_events=[dict(kind="jam", wheel=3, start=15, duration=2)],
                    prop_events=[dict(kind="valve_closed", start=27.5, duration=3)])
    profile = DrivenWheelProfile(domain)
    profile.save_native = profile.save_schedule = profile.save_energy = True
    profile.native_hook = twin_native.checkpoint
    main = engine(uuid4().hex, domain, 100, profile)
    try:
        prefix = main.advance_to(epoch)
        restored = DrivenWheelProfile(domain)
        restored.jump_data = profile.native[1]
        restored.jump_hook = twin_native.jump
        restored.restore_energy = True
        branch = engine(uuid4().hex, domain, 100, restored)
        try:
            branch.advance_to(epoch)
            expected = [row for i in range(int(epoch*2)+1, 121) for row in main.advance_to(i/2)]
            predicted = branch.advance_to(60.)
            rows = {r["time_s"]: r for r in (*prefix, *expected)}
            assert rows[16]["transfer.retry_reason"] == 1
            assert rows[27.5]["transfer.retry_reason"] == 3
            assert rows[28]["transfer.retry_attempt"] == 2
            assert rows[28]["transfer.retry_ready"] == -1
            assert rows[60]["transfer.retry_attempt"] == 2
            assert rows[60]["transfer.retry_ready"] >= 31.4
            start = rows[60]["transfer.retry_start"]
            assert start >= rows[60]["transfer.retry_ready"] + (6 if policy == "delay" else 1)
            assert all(r["propulsion.total_thrust_n"] == 0 for t,r in rows.items() if 28 <= t < start)
            assert rows[60]["transfer.phase"] == 5
            for x,y in zip(predicted, expected, strict=True):
                for key in (*twin_propulsion.RETRY_FIELDS, *twin_propulsion.FIELDS):
                    assert x[key] == pytest.approx(y[key], abs=1e-8), (x["time_s"], key)
        finally:
            branch.abort()
    finally:
        main.abort()
