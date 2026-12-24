"""V4 P0 acceptance: native timestamps, independent states and durable telemetry."""

import math
import sqlite3

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from sat_sim.formation.api import formation_router
from sat_sim.formation.archive import read_archive, run_archive
from sat_sim.formation.dynamics import Formation, FormationEnv, Satellite


def client(path):
    app = FastAPI()
    app.include_router(formation_router(path))
    return TestClient(app)


def test_invalid_grid_and_missing_run(tmp_path):
    with client(tmp_path) as api:
        assert api.get("/formations").json() == []
        for body in [
            {"step_s": 0},
            {"duration_s": 3},
            {"duration_s": 86400, "step_s": 1},
            {"chief": {"altitude_km": -10}},
            {"deputy": {"mass_kg": 0}},
        ]:
            assert api.post("/formations", json=body).status_code == 422
        assert api.get("/formations/" + "0" * 32).status_code == 404
        # Multi-orbit reconfiguration includes the endpoint at index 604800.
        uri = "/formations/" + "0" * 32 + "/telemetry"
        assert api.get(uri, params={"offset": 15000}).status_code == 404
        assert api.get(uri, params={"offset": 48000}).status_code == 404
        assert api.get(uri, params={"offset": 172800}).status_code == 404
        assert api.get(uri, params={"offset": 604800}).status_code == 404
        assert api.get(uri, params={"offset": 604802}).status_code == 404
        # D/E 90-day runs extend the endpoint to 1,555,200.
        assert api.get(uri, params={"offset": 1555201}).status_code == 422
        assert not list(tmp_path.iterdir())
    with pytest.raises(ValidationError):
        Satellite(phase_deg=float("nan"))


def test_action_affects_only_target_and_resets():
    pytest.importorskip("Basilisk")
    env = FormationEnv(
        Formation(duration_s=4, deputy=Satellite(mass_kg=80, spin_deg_s=0.5))
    )
    with pytest.raises(RuntimeError):
        env.observe()
    try:
        assert env.done
        initial = env.reset()
        assert not env.done
        assert initial["relative"]["range_rate_m_s"] is None
        free = env.step()
        assert env.reset() == initial
        for invalid in ([2, 0, 0], [0, 0], [float("nan"), 0, 0]):
            with pytest.raises(ValueError):
                env.apply_action("chief", invalid)
        env.apply_action("deputy", [1, 0, 0])
        forced = env.step()
        assert forced["chief"] == free["chief"]
        assert forced["deputy"]["v_n_m_s"][0] - free["deputy"]["v_n_m_s"][
            0
        ] == pytest.approx(0.025, abs=1e-7)
        assert forced["deputy"]["sigma_bn"][2] == pytest.approx(
            math.tan(math.radians(1) / 4)
        )
        assert env.step()["deputy"]["force_n"] == [0, 0, 0]
        assert env.done
        with pytest.raises(RuntimeError):
            env.apply_action("chief", [0, 0, 0])
        with pytest.raises(RuntimeError):
            env.step()
    finally:
        env.close()


def single(spec, dt, duration):
    # Separate native scheduler and a recorder instead of the V4 subscriber path.
    from Basilisk.simulation import spacecraft
    from Basilisk.utilities import SimulationBaseClass, simIncludeGravBody

    sim = SimulationBaseClass.SimBaseClass()
    sim.SetProgressBar(False)
    process = sim.CreateNewProcess("independent")
    process.addTask(sim.CreateNewTask("orbit", dt * 10**9))
    sc = spacecraft.Spacecraft()
    sc.ModelTag = "single"
    factory = simIncludeGravBody.gravBodyFactory()
    earth = factory.createEarth()
    earth.isCentralBody = True
    factory.addBodiesTo(sc)
    r, v = spec.initial(earth.radEquator, earth.mu)
    sc.hub.mHub = spec.mass_kg
    sc.hub.IHubPntBc_B = np.eye(3).tolist()
    sc.hub.r_CN_NInit = r[:, None].tolist()
    sc.hub.v_CN_NInit = v[:, None].tolist()
    sim.AddModelToTask("orbit", sc)
    record = sc.scStateOutMsg.recorder()
    sim.AddModelToTask("orbit", record)
    sim.InitializeSimulation()
    sim.ConfigureStopTime(duration * 10**9)
    sim.ExecuteSimulation()
    return record.times().copy(), record.r_BN_N.copy(), record.v_BN_N.copy()


@pytest.mark.parametrize("offset", [0, 1])
def test_full_orbit(tmp_path, offset):
    pytest.importorskip("Basilisk")
    cfg = Formation(
        deputy=Satellite(altitude_km=500 + offset, phase_deg=-0.1, mass_kg=80)
    )
    with client(tmp_path) as api:
        response = api.post("/formations", json=cfg.model_dump())
        assert response.status_code == 201, response.text
        meta = response.json()
    root = "/formations/" + meta["id"]
    # Reopen in a different app instance. Check both independent streams and joined frames.
    with client(tmp_path) as api:
        assert api.get(root).json() == meta == api.get("/formations").json()[0]

        def fetch(stream):
            frames = []
            for start in range(0, meta["frame_count"], 1000):
                result = api.get(
                    root + "/telemetry",
                    params=dict(stream=stream, offset=start, limit=1000),
                )
                assert result.status_code == 200
                frames.extend(result.json()["frames"])
            return frames

        frames = fetch("all")
        for name in ("chief", "deputy", "relative"):
            assert fetch(name) == [
                dict(seq=f["seq"], time_ns=f["time_ns"], **{name: f[name]})
                for f in frames
            ]
    assert len(frames) == 3001
    t = np.arange(3001) * 2
    error = {}
    for role in ("chief", "deputy"):
        spec = getattr(cfg, role)
        stamps, pos, vel = single(spec, 2, 6000)
        assert np.array_equal(t * 10**9, stamps)
        assert np.array_equal(stamps, [f[role]["time_ns"] for f in frames])
        r = np.array([f[role]["r_n_m"] for f in frames])
        v = np.array([f[role]["v_n_m_s"] for f in frames])
        np.testing.assert_allclose(r, pos, atol=1e-8, rtol=0)
        np.testing.assert_allclose(v, vel, atol=1e-10, rtol=0)
        a = meta["earth_radius_m"] + spec.altitude_km * 1000
        n = math.sqrt(meta["earth_mu_m3_s2"] / a**3)
        phase = math.radians(spec.phase_deg) + n * t
        i = math.radians(spec.inclination_deg)

        def unit(u):
            return np.column_stack(
                (np.cos(u), np.sin(u) * math.cos(i), np.sin(u) * math.sin(i))
            )

        error[role] = np.max(np.linalg.norm(r - a * unit(phase), axis=1))
        assert error[role] < 0.001
        assert (
            np.max(np.linalg.norm(v - a * n * unit(phase + np.pi / 2), axis=1))
            < 0.000001
        )
        if role == "chief":
            a0, n0 = a, n
    angle = phase - n0 * t
    expected = np.column_stack(
        (a * np.cos(angle) - a0, a * np.sin(angle), np.zeros(len(t)))
    )
    velocity = (
        a
        * (n - n0)
        * np.column_stack((-np.sin(angle), np.cos(angle), np.zeros(len(t))))
    )
    observed = [f["relative"] for f in frames]
    np.testing.assert_allclose(
        [x["r_rtn_m"] for x in observed], expected, atol=0.001, rtol=0
    )
    np.testing.assert_allclose(
        [x["v_rtn_m_s"] for x in observed], velocity, atol=1e-6, rtol=0
    )
    np.testing.assert_allclose(
        [x["range_m"] for x in observed],
        np.linalg.norm(expected, axis=1),
        atol=0.001,
        rtol=0,
    )
    print(meta["id"], offset, error, observed[0]["range_m"], observed[-1]["range_m"])


def test_rollback_and_timestamp_guard(tmp_path, monkeypatch):
    pytest.importorskip("Basilisk")
    path = tmp_path / "formation.sqlite3"
    cfg = Formation(duration_s=2)
    meta = run_archive(path, cfg)

    def fail(self):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(FormationEnv, "step", fail)
    with pytest.raises(RuntimeError):
        run_archive(path, cfg)
    assert read_archive(path) == [meta]
    with sqlite3.connect(path) as db:
        db.execute("UPDATE telemetry SET time_ns=0 WHERE seq=1 AND stream='deputy'")
    db.close()
    with pytest.raises(ValueError):
        read_archive(path, meta["id"], "all")


def test_hold_limit_and_exhaustion():
    cfg = Formation.model_validate(
        {
            "duration_s": 10,
            "hold": {
                "enabled": True,
                "propellant_kg": 0.0001,
                "target_rtn_m": [0.0, -12000.0, 200.0],
            },
        }
    )
    e = FormationEnv(cfg)
    try:
        initial = e.reset()
        assert initial["relative"]["error_rtn_m"][2] == pytest.approx(-200)
        with pytest.raises(ValueError):
            e.apply_action("deputy", [0, 0, 0])
        first = e.step()
        assert first["relative"]["thrust_n"] == pytest.approx(
            0.0001 * 220 * 9.80665 / 2
        )
        assert first["deputy"]["mass_kg"] == pytest.approx(79.9999)
        assert e.observe() == first
        assert e.step()["relative"]["thrust_n"] == pytest.approx(0)
        assert e.reset() == initial
    finally:
        e.close()
    for bad in (
        {"target_rtn_m": [0, 0]},
        {"max_thrust_n": 2},
        {"propellant_kg": 80},
        {"isp_s": 0},
    ):
        with pytest.raises(ValidationError):
            Formation.model_validate({"hold": bad})


def test_fixed_jet_dynamics_and_reset():
    cfg = Formation.model_validate(
        {
            "duration_s": 60,
            "deputy": {"mass_kg": 80, "altitude_km": 501, "phase_deg": -0.1},
            "hold": {"enabled": True, "layout": "fixed"},
        }
    )
    env = FormationEnv(cfg)
    try:
        first = env.reset()
        assert first["relative"]["pointing_deg"] is None
        frames = [env.step() for _ in range(30)]
        assert frames[0]["relative"]["pointing_deg"] > 80
        assert frames[-1]["relative"]["pointing_deg"] < 2
        assert frames[-1]["relative"]["thrust_n"] > 0.95
        assert any(abs(f["relative"]["jet_torque_nm"][2]) > 1e-6 for f in frames)
        assert env.reset() == first
        assert env.step() == frames[0]
    finally:
        env.close()


def test_jet_edges_and_shared_tank():
    from sat_sim.formation.dynamics import Hold
    from sat_sim.formation.valves import Jet, fire

    cfg = Hold(layout="fixed", pulsed=True)
    pair = [Jet(), Jet()]
    a, b = fire(pair, 0, 2, [0.025, 0.0125], cfg, 20)
    assert a["ignition_s"] == 0.04
    np.testing.assert_allclose(
        a["profile"], [[0, 0], [0.04, 0], [0.12, 0.5], [0.13, 0.5], [0.19, 0], [2, 0]]
    )
    assert a["impulse_ns"] == pytest.approx(0.04)
    assert b["impulse_ns"] == 0
    a, b = fire(pair, 2, 2, [0.0, 0.0125], cfg, 20)
    assert b["width_s"] == 0.1 and b["first_s"] == 2.04
    pair = [Jet(), Jet()]
    fire(pair, 0, 2, [0.5, 0.5], cfg, 20)
    a, b = fire(pair, 2, 2, [0.0, 0.5], cfg, 20)
    assert a["impulse_ns"] == pytest.approx(0.03)
    assert b["impulse_ns"] == pytest.approx(1.0)
    assert b["ignition_s"] is None
    a, b = fire([Jet(), Jet()], 0, 2, [0.5, 0.5], cfg, 0.01)
    assert a["impulse_ns"] == b["impulse_ns"] == pytest.approx(0.005)
    assert a["profile"][-1][1] == 0


def test_event_convergence(monkeypatch):
    from sat_sim.formation import valves

    original = valves.segments
    cfg = Formation.model_validate(
        dict(
            duration_s=500,
            deputy=dict(mass_kg=80, altitude_km=501, phase_deg=-0.1),
            hold=dict(
                enabled=True, layout="fixed", pulsed=True, event_integration=True
            ),
        )
    )

    def simulate(n):
        monkeypatch.setattr(valves, "segments", lambda records: original(records, n))
        env = FormationEnv(cfg)
        try:
            env.reset()
            return [env.step()["relative"] for _ in range(250)]
        finally:
            env.close()

    coarse, fine = simulate(8), simulate(16)
    for key, tol in [
        ("error_m", 0.01),
        ("pointing_deg", 0.01),
        ("fuel_used_kg", 0.00001),
        ("peak_ripple_rad_s", 0.00001),
    ]:
        delta = max(abs(a[key] - b[key]) for a, b in zip(coarse, fine))
        print(key, delta)
        assert delta < tol
    assert max(f["peak_ripple_rad_s"] for f in coarse) > 1e-5
    for f in coarse:
        times = {s[0] for s in f["events"]}
        for v in f["valves"]:
            assert all(round(t * 1e9) in times for t, _ in v["profile"])


def test_native_wheel_limits_and_reset():
    cfg = Formation.model_validate(
        dict(
            duration_s=60,
            deputy=dict(mass_kg=80, altitude_km=501, phase_deg=-0.1),
            hold=dict(
                enabled=True,
                layout="fixed",
                pulsed=True,
                event_integration=True,
                wheels=True,
                wheel_speed=180.0,
                wheel_limit_nm=0.05,
            ),
        )
    )
    env = FormationEnv(cfg)
    try:
        first = env.reset()
        assert first["deputy"]["wheels"]["speed_rad_s"] == [0.0] * 3
        frames = [env.step() for _ in range(30)]
        wheels = [f["deputy"]["wheels"] for f in frames]
        assert any(any(w["torque_limited"]) for w in wheels)
        assert any(any(w["speed_limited"]) for w in wheels)
        assert not any(wheels[-1]["speed_limited"])
        for w in wheels:
            assert max(map(abs, w["motor_nm"])) <= 0.050000001
            assert np.max(np.abs(w["event_speed_rad_s"])) < 180
        assert env.reset() == first
        assert env.step() == frames[0]
    finally:
        env.close()


@pytest.mark.parametrize("unload", [False, True])
def test_magnetic_wheel_energy(unload):
    cfg = Formation.model_validate(
        dict(
            duration_s=80,
            deputy=dict(mass_kg=80, altitude_km=501, phase_deg=-0.1),
            hold=dict(
                enabled=True,
                layout="fixed",
                pulsed=True,
                event_integration=True,
                wheels=True,
                viscous=1e-6,
                unload=unload,
            ),
        )
    )
    env = FormationEnv(cfg)
    try:
        initial = env.reset()
        prev = initial["deputy"]["wheels"]
        active = False
        switches = []
        for i in range(40):
            f = env.step()
            import json

            json.dumps(f, allow_nan=False)
            assert env.observe() == f
            w = f["deputy"]["wheels"]
            speed = np.asarray(w["speed_rad_s"])
            old = np.asarray(prev["speed_rad_s"])
            motor = np.asarray(w["motor_nm"])
            enabled = unload and (max(abs(old)) > 40 if active else max(abs(old)) >= 80)
            if enabled != active:
                switches.append(2 * i)
            active = enabled
            assert w["unloading"] == active
            h = old * 0.002
            m = np.array(w["dipole_am2"])
            tau = np.cross(m, w["field_b_t"])
            assert np.linalg.norm(m) <= 10.0000001
            assert tau @ h <= 1e-14
            np.testing.assert_allclose(tau, w["magnetic_nm"], atol=1e-12)
            np.testing.assert_allclose(w["friction_nm"], -1e-6 * speed, atol=1e-8)
            power = (
                0.4 + (np.maximum(motor * old, 0) + np.maximum(motor * speed, 0)) / 1.6
            )
            np.testing.assert_allclose(w["power_w"], power)
            np.testing.assert_allclose(w["energy_wh"], prev["energy_wh"] + power / 1800)
            coil = 2 * (m @ m) / 100
            assert w["coil_w"] == pytest.approx(coil)
            assert w["coil_wh"] == pytest.approx(prev["coil_wh"] + coil / 1800)
            assert w["load_w"] == pytest.approx(sum(power) + coil)
            assert w["battery_left_wh"] == pytest.approx(
                prev["battery_left_wh"] - w["load_w"] / 1800
            )
            assert w["soc"] == pytest.approx(w["battery_left_wh"] / 40)
            heat = power - motor * (speed + old) / 2 + 1e-6 * (speed**2 + old**2) / 2
            np.testing.assert_allclose(w["heat_w"], heat)
            t = np.array(w["wheel_c"])
            flow = 0.18 * (t - w["plate_c"])
            np.testing.assert_allclose(
                90 * (t - prev["wheel_c"]), heat - flow, atol=1e-10
            )
            assert 450 * (w["plate_c"] - prev["plate_c"]) == pytest.approx(
                coil + sum(flow) - 0.6 * (w["plate_c"] - 20), abs=1e-9
            )
            prev = w
        assert len(switches) >= 2 if unload else not switches
        assert env.reset() == initial
    finally:
        env.close()


def test_supply_switch_and_limits():
    from sat_sim.formation.dynamics import Supply

    cfg = Supply(
        initial_soc=0.301,
        capacity_wh=1,
        base_w=5,
        service_w=4,
        array_w=100,
        release=0.32,
    )
    dark = {"r_n_m": [-7000000, 0, 0]}
    sun = {"r_n_m": [7000000, 0, 0]}
    init = cfg.advance(None, dark, 6378137, 0)
    assert init["shadow"] and not init["protected"]
    low = cfg.advance(init, sun, 6378137, 2)
    assert low["protected"] and low["service_w"] == 4
    assert low["solar_w"] == 100 and low["interval_solar_w"] == 0
    recovered = cfg.advance(low, sun, 6378137, 2)
    assert not recovered["protected"] and recovered["service_w"] == 0
    full = cfg.advance(recovered, sun, 6378137, 100)
    assert full["soc"] == 1 and full["curtailed_w"] > 0
    empty = cfg.advance(dict(full, solar_w=0), dark, 6378137, 1000)
    assert empty["soc"] == 0 and empty["unmet_w"] > 0
    with pytest.raises(ValidationError):
        Supply(trip=0.4, release=0.3)


def test_dual_power_preserves_wheels_and_releases_thrust():
    env = FormationEnv(
        Formation.model_validate(
            dict(
                duration_s=40,
                chief=dict(supply=dict(initial_soc=0.9)),
                deputy=dict(
                    altitude_km=501,
                    phase_deg=-0.1,
                    mass_kg=80,
                    supply=dict(initial_soc=0.29, capacity_wh=1, release=0.31),
                ),
                hold=dict(
                    enabled=True,
                    layout="fixed",
                    wheels=True,
                    event_integration=True,
                    pulsed=True,
                ),
            )
        )
    )
    try:
        initial = env.reset()
        frames = [env.step() for _ in range(20)]
        assert env.observe() == frames[-1]
        assert initial["deputy"]["power"]["protected"]
        assert not any(f["chief"]["power"]["protected"] for f in frames)
        for f in frames:
            p = f["deputy"]["power"]
            assert p["soc"] == f["deputy"]["wheels"]["soc"]
            assert p["adcs_w"] > 0
            if p["interval_protected"]:
                assert not f["relative"]["thrust_n"]
        assert frames[-1]["relative"]["thrust_n"] > 0
        assert env.reset() == initial
    finally:
        env.close()


def test_panel_geometry_and_slew():
    from sat_sim.formation.dynamics import Supply
    from math import tan, radians

    state = dict(sigma_bn=[0.0, 0.0, 0.0], r_n_m=[2.0, 0.0, 0.0])
    fixed = Supply(tracking="fixed", mount_deg=120)
    assert fixed.advance(None, state, 1, 0)["solar_w"] == 0
    panel = Supply(
        tracking="single", hinge="Y", mount_deg=60, travel_deg=45, slew_deg_s=2
    )
    a = panel.advance(None, state, 1, 0)
    assert a["solar_w"] == pytest.approx(13)
    b = panel.advance(a, state, 1, 10)
    assert b["drive_deg"] == -20
    assert b["incidence_deg"] == pytest.approx(40)
    assert panel.advance(b, state, 1, 20)["drive_deg"] == -45
    state["sigma_bn"] = [0.0, tan(radians(15)), 0.0]
    z = Supply(tracking="single")
    power = z.advance(None, state, 1, 0)
    assert power["blocked_fraction"] == pytest.approx(1 / 6)
    assert power["solar_w"] == pytest.approx(26 * 5 / 12)
    state["r_n_m"] = [-2.0, 0.0, 0.0]
    assert z.advance(power, state, 1, 2)["solar_w"] == 0


def test_energy_hold_and_recovery():
    settings = dict(
        enabled=True,
        layout="fixed",
        energy_aware=True,
        pulsed=True,
        event_integration=True,
        wheels=True,
    )
    with pytest.raises(ValueError):
        Formation.model_validate(dict(hold=settings))
    env = FormationEnv(
        Formation.model_validate(
            dict(
                duration_s=40,
                hold=settings,
                deputy=dict(
                    altitude_km=501,
                    phase_deg=-0.1,
                    mass_kg=80,
                    supply=dict(
                        tracking="single", initial_soc=0.29, capacity_wh=1, release=0.31
                    ),
                ),
            )
        )
    )
    try:
        f = env.reset()
        limited = False
        for _ in range(20):
            p = f["deputy"]["power"]
            f = env.step()
            rel = f["relative"]
            e = rel["energy"]
            assert e["sun_hold"] == p["protected"]
            if p["protected"]:
                assert rel["direction_n"] == [1, 0, 0] and rel["thrust_n"] == 0
            else:
                assert rel["direction_n"] == e["formation_n"]
                limited |= 0 < e["limit_n"] < 1
        assert limited and not e["sun_hold"]
    finally:
        env.close()


def test_recovery_terminal_conditions_and_budget():
    from sat_sim.formation.recovery import plan, transition

    n = 0.001107
    target = np.array([990.0, -12006.0, 0.0])
    x = target + [410.0, -147.0, 0.0]
    v = [1.675, -0.91, 0.0]
    mode, cost, end, profile = plan(n, x, v, target, 3600, 2, 0.0126, 32)
    assert mode == "return" and cost < 32
    width = end / len(profile)
    terminal = transition(n, end) @ np.r_[x, v]
    for i, acc in enumerate(profile):
        assert np.linalg.norm(acc) <= 0.0126
        terminal += transition(n, end - (i + 0.5) * width)[:, 3:] @ acc * width
    np.testing.assert_allclose(terminal, np.r_[target, [0.0] * 3], atol=1e-7)
    for fuel in [0.0, 1.0]:
        mode, cost, end, profile = plan(n, x, v, target, 100, 2, 0.0126, fuel)
        assert mode == "mitigate" and cost <= fuel + 1e-10 and end == 100


def test_pursuit_reserve_and_delta_v():
    opts = dict(
        enabled=True,
        layout="fixed",
        energy_aware=True,
        recovery=True,
        pulsed=True,
        event_integration=True,
        wheels=True,
        propellant_kg=0.001,
    )
    env = FormationEnv(
        Formation.model_validate(
            dict(
                duration_s=400,
                hold=opts,
                deputy=dict(
                    altitude_km=501,
                    phase_deg=-0.1,
                    mass_kg=80,
                    supply=dict(
                        tracking="single", initial_soc=0.29, capacity_wh=1, release=0.31
                    ),
                ),
            )
        )
    )
    try:
        env.reset()
        frames = [env.step()["relative"] for _ in range(200)]
        assert any(z["recovery"]["mode"] == "mitigate" for z in frames)
        assert frames[-1]["recovery"]["mode"] == "reserve"
        assert frames[-1]["fuel_left_kg"] == pytest.approx(0.00005)
        assert frames[-1]["delta_v_m_s"] == pytest.approx(
            220 * 9.80665 * math.log(80 / (80 - 0.00095))
        )
        assert frames[-1]["thrust_n"] == 0
    finally:
        env.close()


def test_rolling_prediction_accounts_for_shadow_slew_and_valve():
    from sat_sim.formation.dynamics import Supply, Hold
    from sat_sim.formation.valves import Jet
    from sat_sim.formation.recovery import forecast

    state = dict(
        r_n_m=[6900000, 0, 0],
        v_n_m_s=[0, 7600, 0],
        power=dict(soc=0.8, protected=False, solar_w=26.0, adcs_w=1.0),
    )
    panel = Supply(tracking="single")
    cfg = Hold(enabled=True, layout="fixed", pulsed=True, open_s=0.04)
    jets = [Jet(), Jet()]

    def compute():
        return forecast(
            state,
            panel,
            cfg,
            jets,
            6378136.6,
            0.0011,
            2,
            3600,
            np.array([1.0, 0.0, 0.0]),
            100,
        )

    limits, info = compute()
    assert 1700 < info["eclipse_in_s"] < 1900 and info["min_soc"] < 0.8
    along = np.array([1.0, 0.0, 0.0])
    assert 0 < limits(2, along)[0] < 2
    assert limits(2, -along)[0] == 0
    state["power"]["soc"] = 0.301
    low, _ = compute()
    assert low(2, along)[0] < limits(2, along)[0]
    assert jets[0].level == 0 and jets[0].carry == 0
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(rolling=True)))


def test_preposition_gap_and_coast():
    from sat_sim.formation.dynamics import Supply
    from sat_sim.formation.recovery import predict_gap, coast_target, transition

    state = dict(
        r_n_m=[0.0, 6900000.0, 0.0],
        v_n_m_s=[-7600.0, 0.0, 0.0],
        power=dict(soc=0.44, adcs_w=1.2),
    )
    panel = Supply(tracking="single", release=0.31)
    n = 0.001107
    gap = predict_gap(state, panel, 6378136.6, n, 2, 1200)
    assert 1200 < gap["entry_s"] < gap["trip_s"] < gap["exit_s"] < gap["release_s"]
    assert all(value % 2 == 0 for value in gap.values())
    state["power"]["soc"] = 0.9
    assert predict_gap(state, panel, 6378136.6, n, 2, 1200) is None
    state["power"]["soc"] = 0.44
    assert predict_gap(state, Supply(array_w=0), 6378136.6, n, 2, 1200) is None
    target = np.array([990.0, -12006.0, 0.0])
    for duration in [460, 1160]:
        coast = coast_target(n, target, duration)
        phi = transition(n, duration)
        unprepared = phi @ np.r_[target, [0.0] * 3]
        assert np.linalg.norm((phi @ coast)[:3] - target) < np.linalg.norm(
            unprepared[:3] - target
        )
        assert np.linalg.norm((phi @ coast)[3:]) < np.linalg.norm(unprepared[3:])
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(preposition=True)))


def test_preposition_safety_screen():
    from sat_sim.formation.recovery import coast_target, screen

    target = np.array([990.0, -12006.0, 0.0])
    n = 0.001107
    goal = coast_target(n, target, 1068)

    def check(limit, minimum):
        return screen(n, target, np.zeros(3), target, goal, 1986, 1068, limit, minimum)

    nominal, ok = check(1000, 11000)
    np.testing.assert_allclose(nominal, goal)
    assert not ok["conflict"]
    _, avoid = check(500, 11850)
    assert avoid["nominal_min_m"] < 11850 <= avoid["predicted_min_m"]
    assert avoid["predicted_peak_m"] < 500 and not avoid["conflict"]
    _, bounded = check(430, 10000)
    assert bounded["predicted_peak_m"] <= 430 < bounded["nominal_peak_m"]
    _, unsafe = check(1, 13000)
    assert unsafe["conflict"]
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(safety=True)))
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(min_range_m=0)))


def test_delayed_navigation_seed_packets_and_control():
    hold = dict(
        enabled=True,
        layout="fixed",
        energy_aware=True,
        recovery=True,
        rolling=True,
        preposition=True,
        safety=True,
        navigation=True,
        nav_delay_s=4,
        nav_seed=42,
    )
    params = dict(
        duration_s=20,
        hold=hold,
        deputy=dict(
            altitude_km=501, phase_deg=-0.1, mass_kg=80, supply=dict(tracking="single")
        ),
    )

    def run():
        env = FormationEnv(Formation.model_validate(params))
        try:
            start = env.reset()
            assert start == env.observe()
            frames = [start] + [env.step() for _ in range(10)]
            assert env.reset() == start
            return frames
        finally:
            env.close()

    first = run()
    fixes = [f["relative"]["navigation"] for f in first]
    assert [p["source_seq"] for p in fixes] == [max(i - 2, 0) for i in range(11)]
    assert fixes[0]["orbit_fixes"] == fixes[2]["orbit_fixes"]
    assert fixes[0]["estimate"] != fixes[2]["estimate"]
    assert first == run()
    hold["nav_seed"] = 73
    other = run()
    assert first[0]["deputy"] == other[0]["deputy"]
    assert first[1]["relative"]["direction_n"] != other[1]["relative"]["direction_n"]
    hold["nav_delay_s"] = 3
    with pytest.raises(ValidationError):
        Formation.model_validate(params)


def test_jet_scatter_geometry_history_and_reserve():
    from sat_sim.formation.valves import Jet, Scatter, fire, wrench
    from sat_sim.formation.dynamics import Hold

    config = Hold(pulsed=True, layout="fixed", event_integration=True)

    def run(c):
        pair = [Jet(), Jet()]
        scatter = Scatter(c)
        return [
            fire(pair, t, 2, [0.2, 0.2], c, room, scatter)
            for t, room in [(0, 10.0), (2, 10.0), (4, 0.05)]
        ]

    records = run(config)
    assert records == run(config)
    assert records != run(config.model_copy(update={"jet_seed": 18}))
    for j in range(2):
        h, k = [row[j]["hardware"] for row in records[:2]]
        assert h["axis_b"] == k["axis_b"] and h["gain"] == k["gain"]
        assert h["open_s"] != k["open_s"]
        assert records[0][j]["ignition_s"] == pytest.approx(h["open_s"])
        assert np.linalg.norm(h["axis_b"]) == pytest.approx(1)
        assert max(u for t, u in records[0][j]["profile"]) == pytest.approx(
            0.5 * h["gain"]
        )
    assert sum(rec["impulse_ns"] for rec in records[-1]) == pytest.approx(0.05)
    force, moment = wrench(records[0], [0.2, 0.3], 0.25)
    vectors = [
        np.array(rec["hardware"]["axis_b"]) * f
        for rec, f in zip(records[0], [0.2, 0.3])
    ]
    np.testing.assert_allclose(force, sum(vectors))
    np.testing.assert_allclose(moment, np.cross([0, 0.25, 0], vectors[0] - vectors[1]))
    nominal = config.model_copy(
        update=dict(
            axis_deg=0.0, thrust_pct=0.0, open_ms=0.0, close_ms=0.0, rise_ms=0.0
        )
    )
    base = fire([Jet(), Jet()], 0, 2, [0.2, 0.2], nominal, 10.0)
    assert [v["profile"] for v in run(nominal)[0]] == [v["profile"] for v in base]
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(scatter=True)))


def test_identification_uses_completed_plateau_and_freezes_in_forecast():
    from sat_sim.formation.valves import Jet, Scatter, fire
    from sat_sim.formation.dynamics import Hold

    cfg = Hold(
        pulsed=True,
        layout="fixed",
        event_integration=True,
        scatter=True,
        compensate=True,
    )
    pair = [Jet(), Jet()]
    plant = Scatter(cfg)
    rows = fire(pair, 0, 2, [0.25] * 2, cfg, 10, plant)
    assert rows[0]["width_s"] == rows[1]["width_s"]
    for j, row in zip(pair, rows):
        assert j.samples == 1
        assert j.estimate == pytest.approx(row["hardware"]["gain"])
        np.testing.assert_allclose(j.axis, row["hardware"]["axis_b"])
    future = fire(pair, 2, 2, [0.25] * 2, cfg, 10)
    assert all(j.samples == 1 for j in pair)
    assert future[0]["width_s"] != future[1]["width_s"]
    for j, row in zip(pair, future):
        assert max(u for _, u in row["profile"]) == pytest.approx(0.5 * j.estimate)
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(compensate=True)))


def test_v4_paired_seeds_only_change_noise_and_control():
    from sat_sim.formation.paired import configs

    reference = Formation()
    original = reference.model_dump()
    seeds = set()
    for batch in range(6):
        group = list(configs(reference, batch))
        assert len(group) == 10 and group == list(configs(reference, batch))
        for off, on in zip(group[::2], group[1::2]):
            assert not off.hold.compensate and on.hold.compensate
            assert off.hold.model_copy(update={"compensate": True}) == on.hold
            seed = (off.hold.nav_seed, off.hold.jet_seed)
            seeds.update(seed)
            assert (
                off.hold.model_copy(
                    update=dict(
                        nav_seed=reference.hold.nav_seed,
                        jet_seed=reference.hold.jet_seed,
                    )
                )
                == reference.hold
            )
    assert len(seeds) == 60
    assert reference.model_dump() == original


def test_proactive_centered_valves_and_disjoint_seed_sets():
    from sat_sim.formation.paired import configs
    from sat_sim.formation.valves import Jet, Scatter, fire
    from sat_sim.formation.dynamics import Hold

    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(proactive=True)))
    cfg = Hold(
        proactive=True,
        compensate=True,
        scatter=True,
        pulsed=True,
        layout="fixed",
        event_integration=True,
    )
    pair = [Jet(estimate=0.98), Jet(estimate=1.02)]
    scatter = Scatter(cfg)
    for t, requests in [
        (0, [0.001, 0]),
        (2, [0.25, 0.22]),
        (4, [0.5, 0.5]),
        (6, [0, 0]),
    ]:
        a, b = fire(pair, t, 2, requests, cfg, 10, scatter)
        assert bool(a["width_s"]) == bool(b["width_s"])
        assert a["hardware"]["offset_s"] + a["width_s"] / 2 == pytest.approx(
            b["hardware"]["offset_s"] + b["width_s"] / 2
        )
        assert pair[0].carry == pair[1].carry
        if t in (2, 4):
            assert a["hardware"]["open_s"] != b["hardware"]["open_s"]
            assert all(cfg.min_pulse_s <= u["width_s"] <= 2 for u in (a, b))
        else:
            assert not a["width_s"]

    def keys(c):
        return [
            (x.hold.nav_seed, x.hold.jet_seed) for i in range(6) for x in configs(c, i)
        ]

    current = keys(Formation().model_copy(update=dict(hold=cfg)))
    assert keys(Formation())[::2] == current[:30]
    assert len(set(sum(current, ()))) == 120


def test_hard_constraints_check_segments_and_reject_infeasible_return():
    from sat_sim.formation.recovery import certified, clearance, plan, constrained_goal

    near, peak = clearance(np.array([[-2.0, 0, 0], [2.0, 0, 0]]), np.zeros(3))
    assert near == 0 and peak == 2
    n = 0.0011
    target = np.array([990.0, -12050.0, 0])
    goal, record = constrained_goal(
        n, target, np.zeros(3), target, 1800, 820, 500, 11850
    )
    assert not record["conflict"] and record["predicted_peak_m"] <= 500
    assert record["predicted_min_m"] >= 11850 and goal.shape == (6,)
    assert not certified(
        n, np.r_[target, [0, 10, 0]], np.zeros((10, 3)), 10, target, (500, 11850)
    )
    mode, *_ = plan(
        n, target, np.zeros(3), target, 240, 2, 0.012, 20, constraints=(500, 13000)
    )
    assert mode == "infeasible"
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(hard=True)))


def test_stress_120_independent_streams_and_fixed_target():
    from sat_sim.formation.paired import stress_configs

    base = Formation()
    target = [1000.0, -12000.0, 0.0]
    old = {
        int(x)
        for root in (20261222, 20270123)
        for s in np.random.SeedSequence(root).spawn(30)
        for x in s.generate_state(2) % 2147483648
    }
    seen = set()
    for b in range(12):
        level, kind = divmod(b, 4)
        trials = list(stress_configs(base, b, target))
        assert len(trials) == 10
        for i, c in enumerate(trials):
            assert c.hold.target_rtn_m == target
            assert c.chief == base.chief
            delta = (
                (1 if i % 2 else -1) * [0.05, 0.15, 0.30][level]
                if kind in (0, 3)
                else 0
            )
            assert c.deputy.altitude_km == pytest.approx(
                base.deputy.altitude_km + delta
            )
            ref = base.hold.model_dump()
            ref.update(
                target_rtn_m=target, nav_seed=c.hold.nav_seed, jet_seed=c.hold.jet_seed
            )
            for key in (
                ["position_sigma_m", "velocity_sigma_m_s", "range_sigma_m"]
                if kind in (1, 3)
                else []
            ):
                ref[key] *= [1.5, 2, 3][level]
            for key in (
                ["thrust_pct", "axis_deg", "open_ms", "close_ms", "rise_ms"]
                if kind in (2, 3)
                else []
            ):
                ref[key] *= [1.5, 2, 3][level]
            assert c.hold.model_dump() == ref
            seen.update([c.hold.nav_seed, c.hold.jet_seed])
    assert len(seen) == 240 and not seen & old


def test_degraded_retry_matches_original_streams():
    from sat_sim.formation.paired import stress_configs

    base = Formation()
    target = [1000.0, -12000.0, 0.0]
    all_cases = [c for b in range(12) for c in stress_configs(base, b, target)]
    assert list(stress_configs(base, -1, target)) == [
        all_cases[i - 1] for i in (65, 68, 73, 104, 109, 111, 114, 116, 118, 120)
    ]
    with pytest.raises(ValueError):
        Formation.model_validate(dict(hold=dict(degrade=True)))


def test_degraded_clearance_first():
    from sat_sim.formation.recovery import constrained_goal

    target = np.array([1000.0, -12000.0, 0.0])
    args = (0.00111, target, np.zeros(3), target, 800, 1200, 500, 11850)
    _, before = constrained_goal(*args)
    _, after = constrained_goal(*args, degrade=True)
    assert before["conflict"] and after["conflict"]
    assert after["predicted_min_m"] >= before["predicted_min_m"]


def test_hill_state_against_basilisk():
    from sat_sim.formation.dynamics import relative
    from Basilisk.utilities.orbitalMotion import rv2hill

    rc = np.array([6878e3, 0.0, 0.0])
    vc = np.array([0.0, 6400.0, 4100.0])
    rd = rc + [1000.0, -12000.0, 400.0]
    vd = vc + [10.0, 0.7, -0.3]
    f = relative(dict(r_n_m=rc, v_n_m_s=vc), dict(r_n_m=rd, v_n_m_s=vd))
    pos, vel = rv2hill(rc, vc, rd, vd)
    np.testing.assert_allclose(f["r_rtn_m"], pos, atol=1e-8)
    np.testing.assert_allclose(f["v_rtn_m_s"], vel, atol=1e-10)


def test_long_horizon_retry_streams():
    from sat_sim.formation.paired import stress_configs

    base = Formation()
    target = [1000.0, -12000.0, 0.0]
    trials = list(stress_configs(base, -2, target))
    assert trials == [
        list(stress_configs(base, i // 10, target))[i % 10] for i in (108, 110, 113)
    ]
    with pytest.raises(ValidationError):
        Formation.model_validate(dict(hold=dict(extended=True)))


@pytest.mark.parametrize("scenario", ["basic", "pointing"])
def test_bsk_tutorial_shared_plant(scenario):
    from sat_sim.formation.tutorial import TutorialEnv
    from sat_sim.formation.dynamics import Tutorial

    with pytest.raises(ValidationError):
        Tutorial(scenario=scenario, controller="official", step_s=2)

    def run(controller):
        env = TutorialEnv(Tutorial(scenario=scenario, controller=controller))
        try:
            result = [env.reset()]
            result.extend(env.step() for _ in range(20))
            return result
        finally:
            env.close()

    official, custom = run("official"), run("v4")
    for i, (a, b) in enumerate(zip(official, custom, strict=True)):
        assert a["time_ns"] == b["time_ns"] == i * 100000000
        for key in ["r_rtn_m", "v_rtn_m_s"]:
            np.testing.assert_allclose(
                a["relative"][key], b["relative"][key], atol=1e-8
            )
        assert np.linalg.norm(b["deputy"]["command_nm"]) <= 0.06000001
        assert np.isfinite(b["deputy"]["pointing_deg"])
        if scenario == "pointing":
            assert a["chief"]["pointing_deg"] is None
            if i:
                np.testing.assert_allclose(
                    a["deputy"]["applied_nm"], official[i - 1]["deputy"]["command_nm"]
                )
    assert official[-1]["deputy"]["command_nm"] != custom[-1]["deputy"]["command_nm"]


@pytest.mark.parametrize("controller", ["official", "v4"])
def test_mean_feedback_shared_j2(controller):
    from sat_sim.formation.dynamics import MeanStudy, FormationEnv

    study = MeanStudy(scenario="mean", controller=controller)
    env = FormationEnv(study.plant(), study)
    try:
        initial = env.reset()["relative"]
        assert initial["error_m"] == pytest.approx(1000)
        assert len(initial["mean_error_m_pq_deg"]) == 6
        frame = env.step()
        rel = frame["relative"]
        force = np.array(rel["request_n"])
        np.testing.assert_allclose(
            frame["deputy"]["force_n"], force / max(1, np.linalg.norm(force))
        )
        assert rel["thrust_n"] == pytest.approx(
            0.382885 if controller == "official" else 1, abs=1e-5
        )
        assert rel["fuel_used_kg"] == pytest.approx(
            2 * rel["thrust_n"] / (220 * 9.80665)
        )
    finally:
        env.close()


@pytest.mark.parametrize("scenario", ["basic", "pointing"])
@pytest.mark.parametrize("controller", ["official", "v4"])
def test_shared_torque_cap(scenario, controller):
    from sat_sim.formation.dynamics import Tutorial
    from sat_sim.formation.tutorial import TutorialEnv

    env = TutorialEnv(Tutorial(scenario=scenario, controller=controller, matched=True))
    try:
        env.reset()
        # Relative pointing starts in free attitude before the FSW mode transition.
        for _ in range(20):
            start = env.step()["deputy"]
        raw = np.asarray(start["raw_command_nm"])
        assert np.linalg.norm(raw) > 0.06
        np.testing.assert_allclose(
            start["command_nm"], raw * 0.06 / np.linalg.norm(raw)
        )
        np.testing.assert_allclose(
            env.step()["deputy"]["applied_nm"], start["command_nm"], atol=1e-12
        )
    finally:
        env.close()


@pytest.mark.parametrize("scenario", ["basic", "pointing"])
def test_braking_convergence(scenario):
    from sat_sim.formation.dynamics import Tutorial
    from sat_sim.formation.tutorial import TutorialEnv

    env = TutorialEnv(
        Tutorial(scenario=scenario, controller="braking", matched=True, duration_s=1500)
    )
    roles = ("deputy",) if scenario == "pointing" else ("chief", "deputy")
    try:
        f = env.reset()
        for i in range(1, 15001):
            previous, f = f, env.step()
            for role in roles:
                x = f[role]
                assert np.linalg.norm(x["applied_nm"]) <= 0.060000001
                assert (
                    np.linalg.norm(
                        np.subtract(x["applied_nm"], previous[role]["command_nm"])
                    )
                    < 1e-10
                )
                if i >= 13000:
                    assert x["pointing_deg"] <= 1 and x["rate_error_deg_s"] <= 0.01
        if scenario == "pointing":
            assert np.linalg.norm(f["deputy"]["omega_bn_b_rad_s"]) > 0.0005
            assert not any(f["chief"]["applied_nm"])
    finally:
        env.close()


def test_reconfiguration_official_schedule_and_pointing_gate():
    from sat_sim.formation.dynamics import Reconfiguration
    from sat_sim.formation.reconfig import ReconfigEnv

    study = Reconfiguration(scenario="reconfig")
    env = ReconfigEnv(study.plant())
    try:
        initial = env.reset()
        assert initial["relative"]["maneuver"]["stage"] == "coast"
        assert env.config.hold.torque_nm == 0.06
        assert env.config.hold.wheels and env.config.hold.event_integration
        assert [b["center_s"] for b in env.burns] == pytest.approx(
            [4465.042, 7090.691, 10205.810], abs=0.01
        )
        assert [b["width_s"] for b in env.burns] == pytest.approx(
            [125.8305, 165.2034, 18.6813], abs=0.001
        )
        # The first close/ramp-down crosses the next integer second.
        assert env.reference(4529)[0] == 1 and env.reference(4530)[0] == 0
        # Force an early, misaligned window. No propellant may flow.
        env.burns = [dict(env.burns[0], center_s=1.0, width_s=2.0)]
        assert not env.observe()["relative"]["maneuver"]["ready"]
        assert env.step()["relative"]["fuel_used_kg"] == 0.0
        env.reset()
        # Move the first planned burn earlier, keeping the full lead time.
        env.burns = [dict(env.burns[0], center_s=400.0, width_s=2.5)]
        ignition = []
        for _ in range(650):
            previous = env.observe()
            frame = env.step()
            rel = frame["relative"]
            assert np.linalg.norm(rel["actuator_nm"]) <= 0.060000001
            if rel["thrust_n"]:
                assert previous["relative"]["maneuver"]["ready"]
                assert 0 < rel["thrust_n"] <= 1.00000001
            if rel["valves"][0]["ignition_s"] is not None:
                ignition.append(rel["valves"][0]["ignition_s"])
        assert ignition == pytest.approx([398.79])
        assert rel["fuel_used_kg"] == pytest.approx(2.48 / (220 * 9.80665))
        assert rel["maneuver"]["stage"] == "coast"
    finally:
        env.close()


def test_terminal_reconfiguration_reacquires_and_holds():
    from sat_sim.formation.dynamics import Reconfiguration
    from sat_sim.formation.reconfig import ReconfigEnv, correction

    study = Reconfiguration(scenario="reconfig", terminal=True)
    env = ReconfigEnv(study.plant(), terminal=study.terminal)
    try:
        f = env.reset()
        count = 0
        for i in range(1, 12001):
            previous = f
            f = env.step()
            rel = f["relative"]
            if rel["thrust_n"]:
                assert previous["relative"]["maneuver"]["ready"]
                assert rel["thrust_n"] <= 1.0000001
            assert np.linalg.norm(rel["actuator_nm"]) <= 0.060000001
            if i >= 11400:
                assert rel["error_m"] < 1
                assert rel["speed_error_m_s"] < 0.001
                assert rel["thrust_n"] == 0.0
                count += 1
        assert count == 601
        assert [b.get("kind") for b in env.burns[3:]] == ["intercept", "brake"]
        assert env.burns[-1]["planned_at_s"] > env.burns[-2]["center_s"]
        assert 0.1435 < rel["fuel_used_kg"] < 0.16
        assert correction(env.mu, f, env.config.hold) is None
        # A new outward drift inside the position limit must re-arm correction.
        rel["error_v_rtn_m_s"] = [0.005, 0.0, 0.0]
        assert correction(env.mu, f, env.config.hold)["kind"] == "intercept"
    finally:
        env.close()


def test_reconfig_long_grid_is_isolated():
    from sat_sim.formation.dynamics import Reconfiguration

    base = Reconfiguration(scenario="reconfig")
    extended = Reconfiguration(
        scenario="reconfig", terminal=True, j2=True, duration_s=48000
    )
    assert not base.j2 and base.plant().duration_s == 12000
    assert extended.plant().duration_s == 48000
    week = Reconfiguration(
        scenario="reconfig", j2=True, terminal=True, duration_s=604800
    ).plant()
    assert (
        week.step_s == 1
        and week.duration_s == 604800
        and week.hold == base.plant().hold
    )
    long_run = Reconfiguration(
        scenario="reconfig", j2=True, terminal=True, duration_s=172800
    )
    assert long_run.plant().duration_s == 172800
    assert long_run.plant().step_s == 1 and long_run.plant().hold == base.plant().hold
    with pytest.raises(ValidationError):
        Reconfiguration(scenario="reconfig", duration_s=172801)
    with pytest.raises(ValidationError):
        Formation(step_s=1, duration_s=172800)
    assert base.plant().hold == extended.plant().hold
    with pytest.raises(ValidationError):
        Formation(step_s=1, duration_s=48000)
    with pytest.raises(ValidationError):
        Reconfiguration(scenario="reconfig", duration_s=48001)


def test_reconfig_j2_native_orbits_and_rtn_rate():
    from sat_sim.formation.dynamics import Reconfiguration
    from sat_sim.formation.reconfig import ReconfigEnv, orbit, TARGET, transition

    study = Reconfiguration(scenario="reconfig", j2=True, terminal=True)
    env = ReconfigEnv(study.plant(), j2=study.j2, terminal=study.terminal)
    try:
        start = env.reset()
        assert env.metadata()["j2_coeff"] == pytest.approx(0.00108263538655)
        for i in range(1, 101):
            f = env.step()
            if i == 98:
                left = f["relative"]
            if i == 99:
                center = f["relative"]
        for role, delta in [
            ("chief", [0] * 6),
            ("deputy", env.metadata()["deputy"]["initial_difference"]),
        ]:
            r0 = orbit(env.mu, delta, 100)[0]
            assert np.linalg.norm(f[role]["r_n_m"] - r0) > 1
        assert (
            np.linalg.norm(env.ref.state(100)[:3] - orbit(env.mu, TARGET, 100)[0]) > 1
        )
        for name, v in [
            ("r_rtn_m", "v_rtn_m_s"),
            ("target_rtn_m", "target_v_rtn_m_s"),
            ("error_rtn_m", "error_v_rtn_m_s"),
        ]:
            numerical = np.subtract(f["relative"][name], left[name]) / 2
            np.testing.assert_allclose(center[v], numerical, atol=3e-6, rtol=0)
        assert (
            np.linalg.norm(
                transition(env.mu, 0, 240, env.ref) - transition(env.mu, 0, 240)
            )
            > 1e-5
        )
        assert (
            env.reset()["relative"]["target_rtn_m"] == start["relative"]["target_rtn_m"]
        )
    finally:
        env.close()


def test_hold_decisions_and_minimum_pulse():
    from sat_sim.formation.dynamics import Reconfiguration
    from sat_sim.formation.reconfig import ReconfigEnv, correction

    study = Reconfiguration(scenario="reconfig", terminal=True, j2=True)
    env = ReconfigEnv(study.plant(), terminal=True, j2=True)
    try:
        f = env.reset()
        hold = env.config.hold
        rel = f["relative"]
        rel.update(error_rtn_m=[0.0, 0.0, 0.0], error_v_rtn_m_s=[0.0, 0.0, 0.0])
        check = {}
        assert correction(env.mu, f, hold, ref=env.ref, decision=check) is None
        assert check["action"] == "coast" and max(check["distance_m"]) == 0
        for speed in (0.0001, 0.002):
            rel["error_v_rtn_m_s"] = [0.0, speed, 0.0]
            check = {}
            burn = correction(
                env.mu, f, hold, brake_epoch=240, ref=env.ref, decision=check
            )
            if speed < 0.001:
                assert burn is None and check["action"] == "below_minimum"
                assert check["requested_width_s"] < hold.min_pulse_s
            else:
                assert burn["width_s"] == check["requested_width_s"] >= hold.min_pulse_s
                assert check["action"] == "brake"
        check = {}
        assert (
            correction(env.mu, f, hold, ref=env.ref, decision=check)["kind"]
            == "intercept"
        )
        assert max(check["distance_m"]) > 0.65 and check["distance_m"][0] == 0
    finally:
        env.close()


def test_seven_day_continuous_j2_reference():
    """36-digit Taylor reference at daily and worst-case epochs, no resets."""
    from sat_sim.formation.reconfig import OblateReference

    ref = OblateReference(398600436000000.0, 6378136.6, 0.0010826353865466185, 604800)
    # Generated independently by docs/engineering/formation-v4/check_reference.py
    # using trajectory() with the same elements and 30 and 60 s Taylor steps.
    times = np.array(
        [86400, 172800, 259200, 345600, 432000, 518400, 572400, 595653, 595657, 604800]
    )
    expected = np.array(
        [
            [
                7213688.804679955,
                -1571426.2738653226,
                -12543352.613912456,
                -251.05834819532927,
                4259.499764601129,
                564.0989239588782,
            ],
            [
                -1595230.4737401353,
                -10020550.409872916,
                2127086.949216731,
                2400.765658055168,
                -3933.7217319241136,
                -4408.053084879123,
            ],
            [
                6916286.070777092,
                909339.9193519568,
                -11879711.723846842,
                -715.5685771911151,
                4291.536050532973,
                1639.737376160231,
            ],
            [
                -446077.3060645477,
                -11782125.520083513,
                -720334.2765032881,
                2497.8033422264743,
                -2023.760379519576,
                -4574.138537120385,
            ],
            [
                6391873.9006650895,
                3344920.947968138,
                -10504266.880100021,
                -1273.6270924508801,
                4078.9296761097157,
                2837.3404691262917,
            ],
            [
                674096.1991908633,
                -12525286.343198793,
                -3535256.7009939672,
                2449.8484711274077,
                -523.4675969534035,
                -4319.929777010358,
            ],
            [
                -1444096.906782869,
                5515449.081451286,
                3630996.928961891,
                -3939.260375454161,
                -5959.015645693429,
                5538.817002326438,
            ],
            [
                -2483347.916467655,
                3487015.1139180744,
                5023278.363206489,
                -3179.6906703887016,
                -7749.44039373939,
                3786.6146301813965,
            ],
            [
                -2496039.1667973204,
                3455978.900745647,
                5038369.039993237,
                -3165.922822749937,
                -7768.63755262313,
                3758.709863149903,
            ],
            [
                5564214.5059038345,
                5551449.554074244,
                -8342921.228526532,
                -1972.933619589575,
                3482.8895610623326,
                4156.85273295599,
            ],
        ]
    )
    diff = ref.state(times).T - expected
    assert np.linalg.norm(diff[:, :3], axis=1).max() < 1e-4
    assert np.linalg.norm(diff[:, 3:], axis=1).max() < 1e-7


@pytest.mark.parametrize("maintain", [False, True])
def test_triangle_shared_clock_and_independent_control(maintain):
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", maintain=maintain))
    try:
        first = env.reset()
        assert first["relative"]["max_error_m"] == pytest.approx(10)
        for i in range(1, 301):
            f = env.step()
            assert f["seq"] == i
            for member in ("chief", "deputy", "third"):
                sc = f[member]
                assert sc["time_ns"] == f["time_ns"] == i * 2 * 10**9
                assert np.linalg.norm(sc["force_n"]) <= (
                    0.5000001 if maintain and member != "chief" else 0
                )
            ab, ac, bc = [
                f["relative"]["edges"][k]
                for k in ("chief-deputy", "chief-third", "deputy-third")
            ]
            for key in ("r_rtn_m", "v_rtn_m_s", "target_rtn_m", "error_rtn_m"):
                np.testing.assert_allclose(
                    np.subtract(ac[key], ab[key]), bc[key], atol=1e-8
                )
        if maintain:
            assert f["relative"]["max_error_m"] < 1
        else:
            assert f["relative"]["max_error_m"] > 100
    finally:
        env.close()


@pytest.mark.parametrize("drive", ["jets", "ideal"])
def test_triangle_j2_control(drive):
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", j2=True, drive=drive))
    try:
        previous = env.reset()
        assert env.j2_coeff > 0
        for step in range(1, 351):
            f = env.step()
            for role in ("deputy", "third"):
                s = f[role]
                assert np.linalg.norm(s["torque_nm"]) <= 0.06000001
                assert len(s["jets"]) == (6 if drive == "jets" else 0)
                impulse = (sum(j["impulse_ns"] for j in s["jets"])
                           if drive == "jets" else 2 * np.linalg.norm(s["force_n"]))
                assert previous[role]["mass_kg"] - s["mass_kg"] == pytest.approx(
                    impulse / (220 * 9.80665), abs=1e-12
                )
                if step >= 300:
                    assert s["pointing_deg"] < 0.001
            if step >= 110:
                assert f["relative"]["max_error_m"] < 1
            previous = f
        assert f["third"]["fuel_used_kg"] > f["deputy"]["fuel_used_kg"] > 0
    finally:
        env.close()


@pytest.mark.parametrize("offset", [0, 5])
def test_triangle_event_moment(offset):
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", j2=True, drive="events", offset_mm=offset))
    try:
        env.reset()
        for i in range(4):
            frame = env.step()
            for name in ("deputy", "third"):
                x = frame[name]
                times = [row[0] for row in x["samples"]]
                assert times == sorted(set(times))
                assert times[-1] == frame["time_ns"]
                assert np.linalg.norm(x["torque_nm"]) <= 0.06000001
                assert x["samples"][-1][4:] == x["omega_bn_b_rad_s"]
                if i == 0:
                    assert times[0] == 40_000_000
                    assert (np.linalg.norm(x["offset_impulse_nms"]) > 0) == bool(offset)
                    assert x["impulse_ns"] == pytest.approx(sum(j["impulse_ns"] for j in x["jets"]))
    finally:
        env.close()


def test_triangle_centered_pulses_and_limited_feedforward():
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", j2=True, drive="events",
                               offset_mm=5, compensate_events=True))
    try:
        env.reset()
        for i in range(401):
            frame = env.step()
            for role in ("deputy", "third"):
                x = frame[role]
                control = np.array(x["segment_control_nm"])
                times = np.array([row[0] for row in x["samples"]])
                dt = np.diff(times, prepend=i * 2_000_000_000) / 1e9
                assert np.linalg.norm(control, axis=1).max() <= 0.060000001
                if i >= 300:
                    np.testing.assert_allclose(
                        dt @ control + x["offset_impulse_nms"],
                        2 * np.array(x["torque_nm"]), atol=1e-10,
                    )
                    assert x["pointing_deg"] < 0.001
            if i >= 300:
                assert frame["relative"]["max_error_m"] < 0.03
    finally:
        env.close()


@pytest.mark.parametrize("mode", ["wheels", "unload"])
def test_triangle_native_banks(mode):
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", j2=True, drive="events",
                               wheel_mode=mode, compensate_events=True))
    try:
        first = env.reset()
        assert env.banks["deputy"].native is not env.banks["third"].native
        assert "wheels" not in first["chief"]
        active = False
        for _ in range(15):
            frame = env.step()
            for name in ("deputy", "third"):
                state = frame[name]
                rw = state["wheels"]
                active |= rw["unloading"]
                assert len(state["samples"]) == len(state["wheel_events"])
                assert np.linalg.norm(rw["dipole_am2"]) <= 10.000001
                assert sum(rw["loss_j"]) > 0
                np.testing.assert_allclose(rw["momentum_nms"], np.array(rw["speed_rad_s"]) * .002)
                np.testing.assert_allclose(np.add(rw["mean_motor_nm"],rw["mean_friction_nm"]),
                                           -np.array(rw["actual_nm"]), atol=1e-10)
        assert active == (mode == "unload")
        assert frame["deputy"]["wheels"]["speed_rad_s"] != frame["third"]["wheels"]["speed_rad_s"]
    finally:
        env.close()


def test_triangle_independent_supply_and_heat():
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    cfg = Triangle.model_validate(dict(scenario="triangle", drive="events", j2=True,
        wheel_mode="unload", compensate_events=True, supplies=[
            dict(array_w=11.0, initial_soc=.2),dict(array_w=23.0),dict(array_w=35.0)]))
    env = TriangleEnv(cfg)
    try:
        state = env.reset()
        assert state["chief"]["power"]["protected"]
        assert "wheels" not in state["chief"]
        for i in range(12):
            prev, state = state, env.step()
            for name, watts in zip(("chief","deputy","third"),(11,23,35)):
                p = state[name]["power"]
                assert p["solar_w"] == watts
                assert p["protected"] == (name=="chief")
                rw = state[name].get("wheels")
                if rw:
                    assert p["adcs_w"] == pytest.approx(sum(rw["power_w"])+rw["coil_w"])
                    assert min(rw["wheel_c"]) > 20
                else:
                    assert p["adcs_w"] == 0
                assert p["remaining_wh"] == pytest.approx(
                    prev[name]["power"]["remaining_wh"]+p["battery_w"]/1800)
        assert state["third"]["wheels"]["wheel_c"] != state["deputy"]["wheels"]["wheel_c"]
    finally:
        env.close()


def test_triangle_budget_uses_shadow_energy_and_speed():
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", j2=True, drive="events",
                               wheel_mode="adaptive", compensate_events=True))
    try:
        initial = env.reset()
        state = initial["third"]
        bank = env.banks["third"]
        def budget(soc, sun, speed):
            bank.speeds = lambda: np.array([speed, 0., 0.])
            row = dict(state, power=dict(state["power"], soc=soc, solar_w=sun))
            return env.unload_budget("third", row, bank, {})
        assert budget(.90, 26., 100.) > budget(.30, 26., 100.)
        assert budget(.90, 0., 100.) == pytest.approx(.06)
        assert budget(.30, 0., 310.) == 1.
        del bank.speeds
        for _ in range(12):
            frame = env.step()
            for name in ("deputy", "third"):
                sc = frame[name]
                assert np.linalg.norm(sc["wheels"]["dipole_am2"]) <= 10*sc["unload_plan"]["budget"]+1e-10
                assert sc["wheels"]["coil_w"] <= 2.000001
    finally:
        env.close()


def test_triangle_day_service_and_tank_cutoff():
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", duration_s=86400,
                               drive="events", wheel_mode="adaptive",
                               schedule_service=True, compensate_events=True, j2=True))
    try:
        initial = env.reset()
        env.mass["third"] = 78.00001
        first = env.step()
        assert first["third"]["fuel_empty"]
        assert first["third"]["impulse_ns"] == pytest.approx(.00001*220*9.80665)
        assert env.step()["third"]["impulse_ns"] == 0
        assert initial["deputy"]["power"]["scheduled_loss_s"] == 0
        prev = env.frame["deputy"]
        prev["power"].update(shadow=True,solar_w=0,remaining_wh=30.,soc=.75)
        prev["r_n_m"] = [-6800000.,0.,0.]
        prev["v_n_m_s"] = [0.,-7600.,0.]
        frame = env.step()
        power = frame["deputy"]["power"]
        assert power["deferred"] and power["scheduled_loss_s"] == 2
        assert power["protection_loss_s"] == 0
        assert frame["chief"]["power"]["service_w"] == 5
        assert env.step()["deputy"]["power"]["service_w"] == 5
    finally:
        env.close()


@pytest.mark.parametrize("coordinated,predictive", [(False,False), (True,False), (True,True)])
def test_triangle_periodic_reference(coordinated,predictive):
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env = TriangleEnv(Triangle(scenario="triangle", geometry="periodic", j2=True,
        drive="events", wheel_mode="adaptive", compensate_events=True,
        schedule_service=True, duration_s=604800, coordinated=coordinated,fuel_predictive=predictive))
    try:
        state = env.reset()
        assert state["relative"]["max_error_m"] == pytest.approx(10)
        n = np.sqrt(env.mu / (env.radius + 500000)**3)
        for t in [*np.linspace(0., 2*np.pi/n, 17), 604800.]:
            refs = []
            for role in ("deputy", "third"):
                r,v,a,roe = env.reference(role,t)
                refs.append(r)
                assert roe[:2] == [0,0]
                assert np.linalg.norm(r) == pytest.approx(1000)
                np.testing.assert_allclose(v, (env.reference(role,t+.01)[0]-
                                            env.reference(role,t-.01)[0])/.02, atol=1e-8)
                np.testing.assert_allclose(a, [3*n*n*r[0]+2*n*v[1],-2*n*v[0],-n*n*r[2]],atol=1e-12)
            assert np.linalg.norm(refs[0]-refs[1]) == pytest.approx(1000)
        for i in range(330):
            f = env.step()
            if i >= 300:
                assert f["relative"]["max_error_m"] <= .03
                for edge in f["relative"]["edges"].values():
                    assert abs(edge["range_m"]-1000) <= edge["error_m"]+1e-9
        if predictive:
            for key in ("deputy","third"):
                assert f[key]["predictive_phase"] == "predict"
        assert f["third"]["fuel_used_kg"] < .01
    finally:
        env.close()


def test_triangle_coupled_error_and_relative_rate():
    from sat_sim.formation.triangle import joint_correction, Triangle

    assert not Triangle(scenario="triangle").coordinated

    def edge(dx, dv):
        return dict(error_m=abs(dx), error_rtn_m=[dx, 0, 0],
                    v_rtn_m_s=[dv, 1, 0], target_v_rtn_m_s=[0, 1, 0])

    def plan(a, b, vel=0.0):
        return joint_correction({"chief-deputy": edge(a, -vel),
                                 "chief-third": edge(b, vel),
                                 "deputy-third": edge(b-a, 2*vel)})

    # Common displacement inside guard does not need relative correction.
    assert not np.any(plan(.005, .005)["deputy"])
    base = plan(-.009, .009)
    outward = plan(-.009, .009, .0001)
    assert outward["deputy"][0] > base["deputy"][0] > 0
    np.testing.assert_allclose(outward["third"], -outward["deputy"])
    np.testing.assert_allclose(plan(.009, -.009)["deputy"], base["third"])
    assert not np.any(plan(-5, 5)["third"])


def test_triangle_fuel_coast_and_pulse():
    from sat_sim.formation.triangle import fuel_plan

    names = ("deputy", "third")
    frame = {name: {"sigma_bn": [0,0,0]} for name in names}
    edges = {"chief-"+name: dict(error_rtn_m=[0.,0.,0.],v_rtn_m_s=[1.,0.,0.],
                                target_v_rtn_m_s=[1.,0.,0.]) for name in names}
    frame["relative"] = dict(edges=edges)

    def plan():
        return fuel_plan(frame, np.eye(3), {k: np.zeros(3) for k in names},
                         dict.fromkeys(names, 80.), 2.)

    assert all(not v.any() for v in plan().values())
    for name, sign in zip(names, (1,-1)):
        e = edges["chief-"+name]
        e["error_rtn_m"][0] = .009*sign
        e["v_rtn_m_s"][0] += .0005*sign
    actions = plan()
    assert actions["deputy"][0] < 0
    np.testing.assert_allclose(actions["deputy"], -actions["third"])
    assert np.linalg.norm(actions["third"])*2 == pytest.approx(.05000001)


def test_triangle_delayed_fixes():
    from sat_sim.formation.triangle import Triangle, TriangleEnv
    from sat_sim.formation.triangle_navigation import TriangleNavigation, fuse

    assert Triangle(scenario="triangle").triangle_nav is None
    with pytest.raises(ValueError):
        TriangleNavigation(delay_s=3)
    raw = np.array([[10.,0,0,0,0,0],[0,10.,0,0,0,0]])
    updated = fuse(raw, np.array([10.,10.,14.]), TriangleNavigation())
    assert np.linalg.norm(updated[1]-updated[0]) < np.sqrt(200.)
    config = Triangle(scenario="triangle",geometry="periodic",j2=True,maintain=True,
                      coordinated=True,fuel_predictive=True,triangle_nav={"delay_s":4})
    env = TriangleEnv(config)
    try:
        start = env.reset()
        rel = start["relative"]
        packet = rel["triangle_nav"]
        assert packet["source_seq"] == 0
        assert env.guidance["max_error_m"] != rel["max_error_m"]
        held = env.step()["relative"]["triangle_nav"]
        assert held["ranges_m"] == packet["ranges_m"]
        assert held["estimate_rtn"] != packet["estimate_rtn"]
        assert env.step()["relative"]["triangle_nav"]["source_seq"] == 0
        arrived = env.step()["relative"]["triangle_nav"]
        assert arrived["source_seq"] == 1
        assert arrived["ranges_m"] != packet["ranges_m"]
        e = env.guidance["edges"]
        np.testing.assert_allclose(e["chief-third"]["error_rtn_m"]-e["chief-deputy"]["error_rtn_m"],
                                   e["deputy-third"]["error_rtn_m"],atol=1e-10)
    finally:
        env.close()


def test_triangle_zero_noise_fix():
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    env=TriangleEnv(Triangle(scenario="triangle",geometry="periodic",triangle_nav={
        "range_mm":0,"position_mm":0,"velocity_mm_s":0,"delay_s":0}))
    try:
        env.reset()
        for _ in range(6):
            frame=env.step()
            for k,x in env.guidance["edges"].items():
                assert x["error_m"]==pytest.approx(frame["relative"]["edges"][k]["error_m"],abs=1e-9)
    finally:
        env.close()


def test_triangle_scattered_nozzles():
    from sat_sim.formation.triangle import JetBank, JetScatter, NOZZLES, VALVE, area
    c = JetScatter()
    a, b = (JetBank(c, s) for s in np.random.SeedSequence(c.seed).spawn(2))
    assert not np.allclose(a.axes, b.axes)
    assert not np.allclose(a.gain, b.gain)
    np.testing.assert_allclose(np.linalg.norm(a.axes, axis=1), 1)
    for k in range(6):
        points, first = a.fire(k, 0., 2., .12, .7, [])
        _, second = a.fire(k, 2., 2., .12, .7, [])
        assert first["axis_b"] == second["axis_b"]
        assert first["gain"] == second["gain"]
        assert np.all(np.subtract(first["timing_s"],second["timing_s"]) != 0)
        op, close, rise, fall = first["timing_s"]
        assert points[1][0] == pytest.approx(.7+op)
        assert points[-2][0] == pytest.approx(.7+.12+close+fall)
        assert max(f for _,f in points) == pytest.approx(.5*a.gain[k])
        assert area(points) == pytest.approx(.5*a.gain[k]*(.12+close-op+(fall-rise)/2))
    zero = JetBank(JetScatter(thrust_pct=0, axis_deg=0, open_ms=0, close_ms=0, rise_ms=0, fall_ms=0), 17)
    np.testing.assert_array_equal(zero.axes, NOZZLES)
    points, _ = zero.fire(1,0.,2.,.12,0.,[])
    assert area(points) == pytest.approx(VALVE.min_pulse_s*.5)


def test_triangle_scatter_combined():
    from sat_sim.formation.triangle import Triangle, TriangleEnv
    def run(scatter):
        e=TriangleEnv(Triangle(scenario="triangle", geometry="periodic",j2=True,
             drive="events", wheel_mode="adaptive", compensate_events=True, coordinated=True,
             fuel_predictive=True, schedule_service=True, triangle_nav={}, jet_scatter=scatter))
        try:
            e.reset()
            return e.step()
        finally:
            e.close()
    base, perturbed, repeat = run(None), run({}), run({})
    first = base["relative"]["triangle_nav"]
    second = perturbed["relative"]["triangle_nav"]
    for field in ("source_seq", "ranges_m", "raw_rtn"):
        assert first[field] == second[field]
    # One tick of actual impulse has already propagated the same delayed fix.
    assert first["estimate_rtn"] != second["estimate_rtn"]
    for name in ("deputy","third"):
        d=perturbed[name]
        assert d["jets"] == repeat[name]["jets"]
        assert d["impulse_ns"] != pytest.approx(base[name]["impulse_ns"])
        assert d["fuel_used_kg"] == pytest.approx(d["impulse_ns"]/(220*9.80665))
        assert d["r_n_m"] != base[name]["r_n_m"]
        assert d["offset_impulse_nms"] != base[name]["offset_impulse_nms"]


def test_triangle_radio_timing_and_recovery():
    from sat_sim.formation.triangle import Triangle, TriangleEnv
    c=Triangle(scenario="triangle", geometry="periodic", j2=True, triangle_nav={
        "links":{"loss_pct":0,"start_s":10,"duration_s":6,"link":"chief-third"}})
    e=TriangleEnv(c)
    try:
        frames=[e.reset()]+[e.step() for _ in range(11)]
        fixes=[f["relative"]["triangle_nav"] for f in frames]
        radio=[x["links"] for x in fixes]
        assert radio[4]["source_seq"]==[2,1,2]
        assert [r["status"][1] for r in radio[5:11]]==["down"]*3+["wait"]*2+["rx"]
        assert radio[9]["source_seq"]==[7,1,7]
        assert radio[10]["source_seq"]==[8,7,8]
        assert radio[10]["ranges_m"][1]==fixes[8]["ranges_m"][1]
    finally:
        e.close()


def test_triangle_radio_lost_samples_never_enter_guidance():
    from sat_sim.formation.triangle import Triangle, TriangleEnv
    c=Triangle(scenario="triangle",geometry="periodic",triangle_nav={"links":{"loss_pct":100}})
    e=TriangleEnv(c)
    try:
        first=e.reset()["relative"]["triangle_nav"]
        for _ in range(6):
            fix=e.step()["relative"]["triangle_nav"]
        assert fix["links"]["source_seq"]==[0]*3
        assert fix["links"]["status"]==["loss"]*3
        assert fix["links"]["ranges_m"]==first["ranges_m"]
        assert fix["estimate_rtn"]!=first["estimate_rtn"]
        assert not any(p["valid"].any() for p in e.receiver.queue)
    finally:
        e.close()


def test_triangle_radio_compact_history_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("V4_RADIO_WORKERS", "1")
    with client(tmp_path) as api:
        response = api.post("/formations", json={
            "scenario": "triangle", "geometry": "periodic", "duration_s": 6000,
            "triangle_nav": {"links": {"start_s": 10, "duration_s": 6}},
        })
        assert response.status_code == 201, response.text
        rid = response.json()["id"]
    monkeypatch.delenv("V4_RADIO_WORKERS")
    with client(tmp_path) as api:
        assert api.get("/formations").json()[0]["id"] == rid
        assert api.get("/formations?offset=1").json() == []
        frames = api.get(f"/formations/{rid}/telemetry?offset=5&limit=2").json()["frames"]
        assert frames[0]["relative"]["triangle_nav"]["links"]["status"] == ["down"] * 3
        assert frames[1]["seq"] == 6


def test_triangle_long_radio_delay_keeps_sensor_delay_separate():
    from sat_sim.formation.triangle import Triangle, TriangleEnv
    from sat_sim.formation.triangle_navigation import Crosslinks, TriangleNavigation

    assert Crosslinks(delay_1_s=600).delay_1_s == 600
    for delay in (-2, 11, 602):
        with pytest.raises(ValidationError):
            Crosslinks(delay_2_s=delay)
    with pytest.raises(ValidationError):
        TriangleNavigation(delay_s=20)
    env = TriangleEnv(Triangle(scenario="triangle", geometry="periodic", triangle_nav={
        "delay_s": 2, "links": {"delay_1_s": 20, "delay_2_s": 22, "delay_12_s": 20, "loss_pct": 0}}))
    try:
        env.reset()
        packets = [env.step()["relative"]["triangle_nav"] for _ in range(13)]
        assert packets[10]["links"]["status"] == ["wait"] * 3
        assert packets[11]["links"]["source_seq"] == [1, 0, 1]
        assert packets[12]["links"]["source_seq"] == [2, 1, 2]
        assert packets[12]["links"]["ranges_m"][1] == packets[1]["ranges_m"][1]
    finally:
        env.close()


def test_triangle_guard_does_not_consume_missing_measurements():
    from sat_sim.formation.triangle_navigation import Receiver, TriangleNavigation

    config = TriangleNavigation(links={"resilient": True, "loss_pct": 100})
    def traces(offset):
        receiver = Receiver(config, 2, lambda r: np.zeros(3))
        for i in range(30):
            state, _, radio = receiver.exchange(
                i, np.array([7e6, 0, 0]), np.zeros((2, 3)),
                np.ones((2, 6)) * (offset if i else 1),
                np.ones(3) * (offset if i else 1), np.eye(3), np.zeros(3), np.zeros((2, 3)),
            )
        assert radio["guard"]["mode"] == "degraded"
        assert radio["source_seq"] == [0, 0, 0]
        return state
    assert np.array_equal(traces(0), traces(1000))


def test_triangle_guard_coast_and_reacquisition():
    from sat_sim.formation.triangle import Triangle, TriangleEnv

    c = Triangle(scenario="triangle", geometry="periodic", drive="events", j2=True,
                 coordinated=True, fuel_predictive=True, compensate_events=True,
                 triangle_nav={"links": {"loss_pct": 0, "resilient": True,
                     "start_s": 800, "duration_s": 600}})
    env = TriangleEnv(c)
    try:
        env.reset()
        modes = []
        for _ in range(800):
            f = env.step()
            guard = f["relative"]["triangle_nav"]["links"]["guard"]
            if not modes or guard["mode"] != modes[-1]:
                modes.append(guard["mode"])
            if f["seq"] == 400:
                before = guard["sigma_m"]
            if f["seq"] == 699:
                assert all(a > b for a, b in zip(guard["sigma_m"], before))
                peak = guard["sigma_m"]
                assert guard["reserve_m"] > 0
        assert modes == ["normal", "degraded", "recovering", "normal"]
        assert guard["reserve_m"] == 0
        assert max(guard["sigma_m"]) < 0.002
        assert all(a < b for a, b in zip(guard["sigma_m"], peak))
    finally:
        env.close()


def test_triangle_predictor_and_guard_are_independent():
    from sat_sim.formation.triangle_navigation import Receiver, TriangleNavigation

    def replay(guard, predictor):
        links = dict(start_s=80, duration_s=100, loss_pct=20, resilient=guard)
        if predictor is not None:
            links["improved_predictor"] = predictor
        rx = Receiver(TriangleNavigation(links=links), 2, lambda r: np.zeros(3))
        rng = np.random.default_rng(71)
        results, margins = [], []
        for i in range(160):
            raw = rng.normal(size=(2, 6)) * 1e-4
            raw[0, 0] += 1000
            raw[1, 1] += 1000
            state, _, radio = rx.exchange(
                i, np.array([7e6, 0, 0]), np.zeros((2, 3)), raw,
                np.array([1000, 1000, 1000 * 2**0.5]), np.eye(3), np.zeros(3),
                np.zeros((2, 3)),
            )
            assert ("guard" in radio) == guard
            results.append(state)
            margins.append(radio.get("guard", {}).get("reserve_m", 0))
        return np.array(results), margins

    original, off = replay(False, None)
    guard_only, guard = replay(True, False)
    predictor_only, no_guard = replay(False, True)
    combined, both = replay(True, None)
    assert np.array_equal(original, guard_only)
    assert np.array_equal(predictor_only, combined)
    assert not np.array_equal(original, predictor_only)
    assert off == no_guard and not any(off)
    assert guard == both and max(guard) > 0


def test_radio_library_reconnect_without_restarting(tmp_path):
    import json
    from uuid import uuid4

    rid = uuid4().hex
    external = tmp_path / "external"
    local = tmp_path / "radio"
    (tmp_path / "radio-library.txt").write_text(str(external), encoding="utf-8")
    with client(tmp_path) as api:
        assert api.get("/formations").json() == []
        for store in (local, external):
            store.mkdir()
            db = sqlite3.connect(store / f"{rid}.sqlite3")
            with db:
                db.execute("CREATE TABLE runs(id TEXT,metadata TEXT)")
                db.execute("INSERT INTO runs VALUES(?,?)", (rid,json.dumps(
                    dict(id=rid,created="2026",location=store.name))))
            db.close()
        assert len(api.get("/formations").json()) == 1
        assert api.get(f"/formations/{rid}").json()["location"] == "external"
        external.rename(tmp_path / "offline")
        assert api.get(f"/formations/{rid}").json()["location"] == "radio"
        local.rename(tmp_path / "hidden")
        assert api.get(f"/formations/{rid}").status_code == 404
        (tmp_path / "offline").rename(external)
        assert api.get(f"/formations/{rid}").json()["location"] == "external"
