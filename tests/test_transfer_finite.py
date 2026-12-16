"""Compare actual archived mass, force, and inertial state with independent propagation."""

import math

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scipy.integrate import solve_ivp

from sat_sim.orbit.transfer_api import create_transfer_router

URL = "/workbench/orbit-transfers"
HEAVY_BURN = dict(
    spacecraft_mass_kg=20.0,
    propulsion_thrust_n=50.0,
    propulsion_isp_s=350.0,
    propulsion_initial_propellant_kg=5.0,
    propulsion_tank_capacity_kg=6.0,
)


def client(tmp_path):
    app = FastAPI()
    app.include_router(create_transfer_router(tmp_path))
    return TestClient(app)


def verify(record):
    p, frames, result = record["plan"], record["frames"], record["arrival"]
    engine = p["engine"]
    fuel = engine["propulsion_initial_propellant_kg"]
    dry = engine["spacecraft_mass_kg"]
    thrust = engine["propulsion_thrust_n"] * engine["propulsion_thruster_count"]
    flow = thrust / (9.80665 * engine["propulsion_isp_s"])
    y = np.r_[p["initial_position_m"], p["initial_velocity_m_s"], dry + fuel]
    times = np.array([f["time_s"] for f in frames])
    assert min(np.diff(times)) > 0
    assert all(f["sequence"] == i for i, f in enumerate(frames))
    assert frames[result["sequence"]]["time_s"] == p["flight_time_s"]
    fired = [0.0, 0.0]
    consumed = 0.0
    at = 0.0
    for f, nxt in zip(frames, frames[1:]):
        v = f["values"]
        dt = nxt["time_s"] - f["time_s"]
        idx = v["transfer.burn_index"]
        assert v["propulsion.fuel_mass_kg"] == pytest.approx(fuel - consumed, abs=1e-9)
        assert v["propulsion.mass.total_kg"] == pytest.approx(
            dry + fuel - consumed, abs=1e-9
        )
        if idx:
            assert v["propulsion.total_thrust_n"] == thrust
            fired[idx - 1] += dt
            consumed += flow * dt
        else:
            assert not v["propulsion.total_thrust_n"]
        if nxt["values"]["transfer.burn_index"] != idx:
            force = np.array([v["propulsion.force_n_" + axis] for axis in "xyz"])
            assert np.linalg.norm(force) == pytest.approx(thrust if idx else 0.0)

            def rhs(t, s):
                return np.r_[
                    s[3:6],
                    -p["earth_mu_m3_s2"] * s[:3] / np.linalg.norm(s[:3]) ** 3
                    + force / s[6],
                    -flow if idx else 0.0,
                ]

            y = solve_ivp(
                rhs, (at, nxt["time_s"]), y, rtol=1e-12, atol=1e-11, max_step=8.0
            ).y[:, -1]
            at = nxt["time_s"]
            for k, axis in enumerate("xyz"):
                assert abs(y[k] - nxt["values"]["orbit.position_m_" + axis]) < 0.001
                assert (
                    abs(y[k + 3] - nxt["values"]["orbit.velocity_m_s_" + axis]) < 1e-6
                )
    assert at == p["flight_time_s"]
    assert math.dist(y[:3], p["target_position_m"]) < 0.001
    assert math.dist(y[3:6], p["target_velocity_m_s"]) < 1e-6
    assert consumed == pytest.approx(p["propellant_used_kg"])
    assert fired == pytest.approx([b["duration_s"] for b in p["burns"]])
    assert result["position_error_m"] < 0.001 and result["velocity_error_m_s"] < 1e-6
    return dict(
        duration_s=fired,
        consumed_kg=consumed,
        end_kg=fuel - consumed,
        independent_position_error_m=math.dist(y[:3], p["target_position_m"]),
        arrival=result,
    )


@pytest.mark.parametrize(
    "method,altitude,engine",
    [
        ("hohmann", 505000, {}),
        ("hohmann", 900000, HEAVY_BURN),
        ("lambert", 900000, HEAVY_BURN),
    ],
)
def test_burn_execution(tmp_path, method, altitude, engine):
    c = client(tmp_path)
    req = dict(
        method=method,
        initial_altitude_m=500000,
        target_altitude_m=altitude,
        engine=engine,
    )
    if method == "lambert":
        req.update(flight_time_s=2000, target_phase_deg=10)
    preview = c.post(URL + "/check", json=req)
    assert preview.status_code == 200 and c.get(URL).json() == []
    run = c.post(URL, json=req)
    assert run.status_code == 201
    archive = c.get(URL + "/" + run.json()["archive_id"] + "/original").json()
    assert archive == run.json() and archive["plan"] == preview.json()["plan"]
    verify(archive)


@pytest.mark.parametrize(
    "engine",
    [
        {},
        {"propulsion_initial_propellant_kg": 2},
        {"propulsion_initial_propellant_kg": 3},
        {"tank_unusable_residual_kg": 1},
        {**HEAVY_BURN, "propulsion_thrust_n": 0.01},
        {**HEAVY_BURN, "propulsion_thrust_n": 5},
    ],
)
def test_refuse_unsuitable_engine(tmp_path, engine):
    c = client(tmp_path)
    req = dict(
        method="hohmann",
        initial_altitude_m=500000,
        target_altitude_m=900000,
        engine=engine,
    )
    for suffix in ["/check", ""]:
        assert c.post(URL + suffix, json=req).status_code == 422
    assert c.get(URL).json() == []


@pytest.mark.parametrize("step", [0.25, 0.5, 1.0])
@pytest.mark.parametrize("method", ["hohmann", "lambert"])
def test_whole_clock_correction(tmp_path, method, step):
    pytest.importorskip("Basilisk")
    data = dict(
        method=method,
        initial_altitude_m=500000,
        target_altitude_m=900000,
        engine=HEAVY_BURN,
        whole=True,
        step_s=step,
        solar_panel_structure_conductance_w_k=4.0,
    )
    if method == "lambert":
        data.update(flight_time_s=2000.0, target_phase_deg=10.0)
    response = client(tmp_path).post(URL + "/check", json=data)
    assert response.status_code == 200, response.text
    p = response.json()["plan"]
    assert p["step_s"] == p["command_step_s"] == step
    t = 0.0
    state = np.r_[p["initial_position_m"], p["initial_velocity_m_s"], 25.0]

    def advance(end, force):
        nonlocal t, state

        def rhs(_, y):
            gravity = -p["earth_mu_m3_s2"] * y[:3] / np.linalg.norm(y[:3]) ** 3
            return np.r_[
                y[3:6], gravity + force / y[6], -np.linalg.norm(force) / (350 * 9.80665)
            ]

        if end > t:
            state = solve_ivp(
                rhs, (t, end), state, method="DOP853", rtol=1e-12, atol=1e-12
            ).y[:, -1]
            t = end

    for b in p["burns"]:
        start = b["time_s"] - p["departure_s"]
        assert start % step == 0
        advance(start, np.zeros(3))
        full, tail = divmod(b["duration_s"], step)
        force = 100 * np.array(b["delta_v_m_s"]) / b["magnitude_m_s"]
        advance(start + full * step, force)
        if tail:
            advance(t + step, force * tail / step)
    advance(p["flight_time_s"], np.zeros(3))
    angle = (t - p["flight_time_s"]) * math.sqrt(
        p["earth_mu_m3_s2"] / math.hypot(*p["target_position_m"]) ** 3
    )
    c, s = math.cos(angle), math.sin(angle)
    rot = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])
    assert math.dist(state[:3], rot @ p["target_position_m"]) < 0.001
    assert math.dist(state[3:6], rot @ p["target_velocity_m_s"]) < 1e-6
    assert state[6] == pytest.approx(20 + p["remaining_kg"], abs=1e-8)


@pytest.mark.parametrize("method", ["hohmann", "lambert"])
def test_inclined_transfer_and_archived_elements(tmp_path, method):
    pytest.importorskip("Basilisk")
    data = dict(
        method=method,
        initial_altitude_m=500000,
        target_altitude_m=900000,
        initial_inclination_deg=5.0,
        target_inclination_deg=5.2,
        initial_raan_deg=10.0,
        target_raan_deg=10.0,
        engine=HEAVY_BURN,
    )
    if method == "lambert":
        data.update(target_raan_deg=10.1, flight_time_s=2000.0, target_phase_deg=10.0)
    response = client(tmp_path).post(URL, json=data)
    assert response.status_code == 201, response.text[:300]
    d = response.json()
    assert d["arrival"]["position_error_m"] < 0.001
    v = d["frames"][d["arrival"]["sequence"]]["values"]
    assert v["orbit.inclination_deg"] == pytest.approx(5.2, abs=1e-6)
    assert v["orbit.raan_deg"] == pytest.approx(data["target_raan_deg"], abs=1e-6)


def test_whole_event_stops_on_measured_attitude_error(tmp_path):
    pytest.importorskip("Basilisk")
    data = dict(
        method="lambert",
        initial_altitude_m=500000,
        target_altitude_m=900000,
        flight_time_s=2000.0,
        target_phase_deg=10.0,
        engine=HEAVY_BURN,
        step_s=1.0,
        whole=True,
        solar_panel_structure_conductance_w_k=4.0,
        event=dict(kind="closed", burn=2, unit=1),
    )
    response = client(tmp_path).post(URL, json=data)
    assert response.status_code == 201, response.text[:300]
    d = response.json()
    assert d["arrival"]["phase"] == 10
    b = d["plan"]["burns"][1]
    assert 0 < b["actual_duration_s"] < b["duration_s"]
    assert b["actual_impulse_ns"] == pytest.approx(
        b["actual_propellant_kg"] * 350 * 9.80665
    )
    rows = [f["values"] for f in d["frames"] if f["values"]["transfer.event_active"]]
    assert rows[0]["propulsion.thrust_force_n_1"] == pytest.approx(50.0)
    assert all(row["propulsion.thrust_force_n_0"] == 0 for row in rows)
    assert rows[-1]["propulsion.total_thrust_n"] == 0
