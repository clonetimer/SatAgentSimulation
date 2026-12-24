"""V4 independent multi-spacecraft propagation and replay."""

import math
from itertools import permutations

import numpy as np

import pytest
from pydantic import ValidationError

from sat_sim.formation.archive import read_archive, run_archive
from sat_sim.formation.fleet import Fleet, Layout, Member, rtn_axes
from sat_sim.formation.reshape import Plan, separation


def config(n):
    return dict(
        scenario="fleet",
        duration_s=20,
        step_s=5,
        satellites=[
            dict(
                name=f"S{i}",
                altitude_km=500 + i,
                phase_deg=360 * i / n,
                mass_kg=100 + i,
            )
            for i in range(n)
        ],
    )


@pytest.mark.parametrize("n", [2, 4, 9])
def test_shared_task_independent_streams(tmp_path, n):
    path = tmp_path / "fleet.sqlite3"
    meta = run_archive(path, Fleet(**config(n), j2=n == 4))
    key = meta["id"]
    assert len(meta["members"]) == n
    rows = read_archive(path, key, "all")["frames"]
    assert len(rows) == 5
    for i, role in enumerate(meta["members"]):
        states = read_archive(path, key, role)["frames"]
        assert math.hypot(*rows[0][role]["r_n_m"]) == pytest.approx(
            meta["earth_radius_m"] + 1000 * (500 + i), abs=1e-6
        )
        for seq, frame in enumerate(rows):
            assert states[seq][role] == frame[role]
            assert frame[role]["time_ns"] == seq * 5_000_000_000
            if i:
                edge = frame["relative"]["edges"]["chief-" + role]
                assert math.dist(
                    frame[role]["r_n_m"], frame["chief"]["r_n_m"]
                ) == pytest.approx(edge["range_m"])
                assert math.hypot(*edge["r_rtn_m"]) == pytest.approx(edge["range_m"])
    with pytest.raises(KeyError):
        read_archive(path, key, "sat999")


def test_invalid_fleet():
    raw = config(4)
    raw["satellites"][2]["name"] = "S0"
    for invalid in (
        raw,
        config(1),
        config(2) | {"duration_s": 16},
        config(10) | {"duration_s": 86400},
    ):
        with pytest.raises(ValidationError):
            Fleet(**invalid)


@pytest.mark.parametrize(
    "kind,n",
    [
        ("train", 5),
        ("parallel", 4),
        ("triangle", 3),
        ("diamond", 4),
        ("ring", 6),
        ("helix", 8),
        ("walker", 12),
    ],
)
def test_layout_initial_geometry(kind, n, tmp_path):
    spec = Layout(
        kind=kind,
        count=n,
        altitude_km=500,
        inclination_deg=51.6,
        scale_km=1,
        planes=3,
        phasing=1,
    )
    raw = config(n)
    for member, initial in zip(raw["satellites"], spec.generate(), strict=True):
        member.update(initial)
    raw["satellites"][0]["mass_kg"] = 105
    fleet = Fleet(**raw, layout=spec)
    path = tmp_path / "fleet.db"
    meta = run_archive(path, fleet)
    f = read_archive(path, meta["id"], "all")["frames"][0]
    assert meta["config"]["satellites"][0]["mass_kg"] == 105
    points = [f[name]["r_n_m"] for name in meta["members"]]
    for name, r in zip(meta["members"], points):
        a = 1 / (
            2 / math.hypot(*r)
            - math.hypot(*f[name]["v_n_m_s"]) ** 2 / meta["earth_mu_m3_s2"]
        )
        assert abs(a - meta["earth_radius_m"] - 500000) < 1e-5
    if kind in ("ring", "triangle", "train"):
        for j in range(n - 1):
            assert math.dist(points[j], points[j + 1]) == pytest.approx(1000, abs=0.5)
    elif kind == "diamond":
        assert math.dist(points[0], points[2]) == pytest.approx(1000, abs=0.5)
        assert math.dist(points[1], points[3]) == pytest.approx(2000 / 3, abs=0.5)
    elif kind == "walker":
        assert fleet.satellites[4].raan_deg == pytest.approx(120)
        assert fleet.satellites[4].phase_deg == pytest.approx(30)
    elif kind == "parallel":
        assert math.dist(points[0], points[1]) == pytest.approx(
            math.hypot(1000, 200), abs=0.5
        )
    else:
        assert math.dist(points[0], points[4]) == pytest.approx(
            math.hypot(2000, 16000 / 7), abs=1
        )


def test_bad_walker_spacing():
    with pytest.raises(ValidationError):
        Layout(
            kind="walker",
            count=7,
            planes=3,
            altitude_km=500,
            inclination_deg=51,
            scale_km=1,
        )


def test_fleet_control_budget_and_nominal_target(tmp_path):
    layout = Layout(
        kind="ring", count=5, altitude_km=500, inclination_deg=51.6, scale_km=1
    )
    specs = [
        dict(name=f"Craft{i}", **params) for i, params in enumerate(layout.generate())
    ]
    for member in specs[1:]:
        member["phase_deg"] -= 0.0001
    specs[1].update(propellant_kg=0)
    specs[2].update(propellant_kg=0.00001, isp_s=200)
    specs[3].update(thrust_limit_n=0.05, isp_s=250)
    specs[4].update(thrust_limit_n=0.08, isp_s=300)
    db = tmp_path / "runs.db"

    def run(hold):
        sim = Fleet(
            scenario="fleet",
            layout=layout,
            satellites=specs,
            j2=True,
            duration_s=600,
            step_s=5,
            maintain=hold,
        )
        meta = run_archive(db, sim)
        return read_archive(db, meta["id"], "all", limit=121)["frames"]

    coast, held = run(False), run(True)
    assert len(held) == len(coast) == 121
    assert held[0]["relative"]["max_error_m"] > 10
    assert held[1]["sat3"]["propellant_kg"] == pytest.approx(0)
    assert held[1]["sat3"]["thrust_n"] > 0
    assert held[1]["sat4"]["thrust_n"] == pytest.approx(0.05)
    assert held[1]["sat5"]["thrust_n"] == pytest.approx(0.08)
    for i, (f, h) in enumerate(zip(coast, held)):
        assert h["chief"] == f["chief"]
        assert h["sat2"]["thrust_n"] == 0
        if i > 1:
            assert h["sat3"]["thrust_n"] < 1e-12
        for j in range(1, 5):
            role = f"sat{j + 1}"
            edge = "chief-" + role
            assert (
                f["relative"]["edges"][edge]["target_rtn_m"]
                == h["relative"]["edges"][edge]["target_rtn_m"]
            )
            assert f[role]["thrust_n"] == 0
            state = h[role]
            assert state["propellant_kg"] >= 0
            assert state["thrust_n"] <= specs[j].get("thrust_limit_n", 0.2) + 1e-10
            if i:
                impulse = math.hypot(*state["force_n"]) * 5
                assert state["impulse_ns"] == pytest.approx(
                    held[i - 1][role]["impulse_ns"] + impulse
                )
                used = impulse / (specs[j].get("isp_s", 220) * 9.80665)
                assert held[i - 1][role]["mass_kg"] - state["mass_kg"] == pytest.approx(
                    used, abs=1e-10
                )
    for role in ["sat4", "sat5"]:
        assert held[-1]["relative"]["edges"]["chief-" + role]["error_m"] < 0.03


def test_walker_phase_uses_local_tangent(tmp_path):
    layout = Layout(
        kind="walker",
        count=6,
        altitude_km=500,
        inclination_deg=51.6,
        scale_km=1,
        planes=3,
        phasing=1,
    )
    members = [dict(name=f"S{i}", **row) for i, row in enumerate(layout.generate())]
    members[1]["phase_deg"] += 0.01
    fleet = Fleet(
        scenario="fleet",
        duration_s=10,
        step_s=5,
        j2=True,
        layout=layout,
        satellites=members,
        maintain=True,
    )
    db = tmp_path / "walker.db"
    meta = run_archive(db, fleet)
    frames = read_archive(db, meta["id"], "all")["frames"]
    a, b = [f["sat2"] for f in frames[:2]]
    assert 0 < b["thrust_n"] <= 0.2
    assert sum(x * y for x, y in zip(a["v_n_m_s"], b["force_n"])) > 0
    assert abs(sum(x * y for x, y in zip(a["r_n_m"], b["force_n"]))) < 1e-6


def transition(a, b):
    layout = Layout(
        kind=a, count=4, scale_km=1.0, altitude_km=500, inclination_deg=51.6
    )
    members = [
        Member(name=str(i), mass_kg=[105, 91, 92, 93][i], **x)
        for i, x in enumerate(layout.generate())
    ]
    return Fleet(
        layout=layout,
        scenario="fleet",
        maintain=True,
        satellites=members,
        duration_s=18000,
        step_s=5,
        j2=True,
        switch=dict(kind=b, scale_km=1.0, earliest_s=300, clearance_m=100.0),
    )


@pytest.mark.parametrize(
    "a,b", list(permutations(["train", "triangle", "diamond", "ring"], 2))
)
def test_moving_transition(a, b):
    c = transition(a, b)
    radius, mu = 6378136.6, 3.986004418e14
    dest = [Member(name=str(i), **x) for i, x in enumerate(c.destination().generate())]
    plan = Plan(c, c.satellites, dest, radius, mu)
    assert 300 <= plan.start < plan.end < c.duration_s
    for t, members in [
        (0, c.satellites),
        (plan.start, c.satellites),
        (plan.end, dest),
        (c.duration_s, dest),
    ]:
        states = [
            s.model_copy(
                update={
                    "phase_deg": s.phase_deg
                    + math.degrees(
                        t * math.sqrt(mu / (radius + 1000 * s.altitude_km) ** 3)
                    )
                }
            ).initial(radius, mu)
            for s in members
        ]
        pos = np.array([z[0] for z in states])
        np.testing.assert_allclose(
            (pos - pos[0]) @ rtn_axes(*states[0]).T,
            plan.path[t // 5],
            atol=1e-6,
            rtol=0,
        )
    assert separation(plan.path[:-1], plan.path[1:]) >= 100
    for t in range(plan.end, plan.end + 35, 5):
        i = t // 5
        if t == plan.end:
            plan.previous = plan.final[i - 1]
        z = plan.check(i, plan.final[i])
        assert (z["phase"] == "holding") == (t == plan.end + 30)
    with pytest.raises(ValueError, match="安全门限"):
        plan.check(i + 1, np.zeros((4, 3)))


def test_unsafe_crossing():
    x = np.array([[100.0, 0, 0], [-100.0, 0, 0]])
    assert separation(x, -x) == 0
    c = transition("triangle", "diamond")
    c = c.model_copy(
        update={"switch": c.switch.model_copy(update={"clearance_m": 2000})}
    )
    dest = [Member(name=str(i), **g) for i, g in enumerate(c.destination().generate())]
    with pytest.raises(ValueError, match="安全距离"):
        Plan(c, c.satellites, dest, 6378136.6, 3.986004418e14)


def test_stage_sequence_validation():
    c = transition("train", "triangle").model_dump()
    c["switch"]["following"] = ["diamond", "ring", "train"]
    assert Fleet(**c).switch.hold_s == 120
    for bad in [["triangle"], ["diamond", "diamond"], ["walker"]]:
        c["switch"]["following"] = bad
        with pytest.raises(ValidationError):
            Fleet(**c)


def test_fleet_valve_quantization_and_bus():
    from sat_sim.formation.fleet_jets import schedule
    from sat_sim.formation.valves import segments

    demand = np.array([0.7, -0.5, 0.6])
    assert not schedule(5, 5, demand, 0.2, 0.001)
    assert not schedule(5, 5, demand * 0.01, 0.2, 1)
    for fuel in [0.5, 1.0]:
        pulses = schedule(5, 5, demand, 0.2, fuel)
        assert [b["nozzle"] for b in pulses] == [0, 4, 2]
        stop = 5
        for b in pulses:
            assert stop <= b["open_s"] < b["stop_s"] <= 10 + 1e-10
            stop = b["stop_s"]
        total = 0
        for _, span, levels, _ in segments(pulses, subdivisions=2):
            assert sum(levels) <= 0.200001
            total += sum(levels) * span
        assert total <= fuel + 1e-9
        assert total == pytest.approx(sum(b["impulse_ns"] for b in pulses))


def test_economy_guidance_axis_and_return():
    from types import SimpleNamespace
    from sat_sim.formation.fleet_jets import steer

    c = transition("train", "triangle").model_dump()
    c["switch"]["economy"] = True
    with pytest.raises(ValidationError):
        Fleet(**c)
    c["switch"]["pulsed"] = True
    cfg = Fleet(**c)
    env = SimpleNamespace(
        config=cfg,
        plan=SimpleNamespace(
            start=300,
            end=1000,
            feed=np.array([[[0.0, 0.0, 0.0], [-0.001, 0.0001, 0.0]]]),
        ),
        primary={},
        index=0,
        stage=0,
        command_axes=np.eye(3),
        specs={"sat2": cfg.satellites[1]},
    )

    def command(t):
        return steer(
            env,
            "sat2",
            1,
            np.eye(3),
            SimpleNamespace(sigma_BN=[0, 0, 0]),
            np.zeros(3),
            t,
        )

    assert command(299)[1] is None
    torque, axis, angle = command(300)
    assert (
        axis == 3
        and torque[2] < 0
        and angle == pytest.approx(math.degrees(math.atan(0.1)))
    )
    env.plan.feed[0, 1] = [0.0, 0.001, 0.0]
    assert command(600)[1] == 3
    assert command(820)[1] is None
    env.stage = 1
    assert command(600)[1] == 1


@pytest.mark.parametrize("single", [False, True, "scheduled"])
def test_fleet_wheel_event_power_archive(tmp_path, single):
    cfg = transition("triangle", "diamond").model_dump()
    cfg.update(duration_s=3600, step_s=5)
    cfg["switch"].update(earliest_s=0, wheel_power=True)
    with pytest.raises(ValidationError):
        Fleet(**cfg)
    cfg["switch"].update(pulsed=True, economy=True)
    if single:
        cfg["switch"].update(
            tracking="single", mount_deg=12.0, hinge="Y", predictive=True
        )
        with pytest.raises(ValidationError):
            Fleet(**cfg)
        cfg["switch"]["adaptive_unload"] = True
    if single == "scheduled":
        cfg["switch"].update(drive_w=2.0, schedule_service=True, maneuver_window_s=3500)
    db = tmp_path / "wheels.sqlite3"
    meta = run_archive(db, Fleet(**cfg))
    assert (
        meta["fleet_supply"]["trip"] == 0.3
        and meta["fleet_wheels"]["wheel_js"] == 0.002
    )
    data = read_archive(db, meta["id"], "all", limit=721)["frames"]
    assert len(data) == 721
    if single:
        assert meta["fleet_supply"]["hinge"] == "Y"
        assert data[0]["chief"]["power"]["solar_w"] == pytest.approx(
            26 * math.cos(math.radians(12))
        )
        assert data[1]["chief"]["power"]["drive_deg"] == -10
        assert any(r["sat2"]["wheels"]["return_reserve_nms"] > 0 for r in data)
        assert any(r["sat2"]["power"]["blocked_fraction"] > 0 for r in data)
        assert any(r[k]["wheels"]["early"] for r in data for k in meta["members"])
    if single == "scheduled":
        entry = next(i for i, r in enumerate(data) if r["chief"]["power"]["shadow"])
        assert abs(data[entry - 120]["chief"]["power"]["entry_in_s"] - 600) < 10
        assert data[-1]["chief"]["power"]["scheduled_loss_s"] > 0
    assert data[-1]["chief"]["wheels"]["speed_rad_s"] == [0, 0, 0]
    assert any(row["sat2"]["wheels"]["unloading"] for row in data)
    assert any(len(row["sat3"]["wheels"]["events"]) > 1 for row in data)
    for role in meta["members"]:
        for prev, row in zip(data, data[1:]):
            bus = row[role]
            w = bus["wheels"]
            p = bus["power"]
            assert w["events"][-1][0] == bus["time_ns"]
            assert w["events"][0][1:4] == pytest.approx(
                prev[role]["wheels"]["speed_rad_s"]
            )
            assert w["momentum_nms"] == pytest.approx(
                np.array(w["speed_rad_s"]) * 0.002
            )
            assert p["adcs_w"] == pytest.approx(sum(w["power_w"]) + w["coil_w"])
            if single == "scheduled":
                old = prev[role]["power"]
                assert p["drive_w"] == pytest.approx(
                    abs(p["drive_deg"] - old["drive_deg"]) / 5
                )
                assert (
                    p["scheduled_loss_s"] == old["scheduled_loss_s"] + 5 * p["deferred"]
                )
                assert p["service_w"] == (0 if p["deferred"] else 5)
                assert p["load_w"] == pytest.approx(
                    10 + p["service_w"] + p["drive_w"] + p["adcs_w"]
                )
            else:
                assert p["load_w"] == pytest.approx(15 + p["adcs_w"])
            assert p["remaining_wh"] == pytest.approx(
                prev[role]["power"]["remaining_wh"] + p["battery_w"] * 5 / 3600
            )


@pytest.mark.parametrize("shared", [True, False])
def test_job_priority_window_and_migration(shared):
    from types import SimpleNamespace
    from sat_sim.formation.fleet_power import Dispatch
    from sat_sim.formation.dynamics import Supply

    settings = SimpleNamespace(
        job_s=10, window_s=20, priorities=[3, 1], jobs="shared" if shared else "local"
    )
    config = SimpleNamespace(step_s=5, duration_s=30, switch=settings)
    a, b = [
        SimpleNamespace(
            power=dict(
                protected=False,
                entry_in_s=None,
                shadow=False,
                soc=0.95,
                day_s=5600,
                shadow_left_s=0,
            ),
            supply=Supply(),
        )
        for _ in range(2)
    ]
    d = Dispatch(config, dict(chief=a, sat2=b))
    a.power["protected"] = True
    d.assign(5)
    assert a.job is None
    assert b.job["id"] == (1 if shared else 2)
    a.power["protected"] = False
    d.assign(10)
    if shared:
        assert a.job["id"] == 1 and a.job["left_s"] == 0
        assert b.job["id"] == 2 and b.job["left_s"] == 5
    d.assign(15)
    if shared:
        assert a.job["id"] == 2 and b.job["id"] == 4
    else:
        assert a.job["id"] == 3 and b.job["id"] == 4
    a.power["protected"] = b.power["protected"] = True
    d.assign(20)
    assert d.expired == (0 if shared else 1)
    d.assign(25)
    d.assign(30)
    assert d.expired + sum(d.done.values()) == 6 and not d.pending


def test_transfer_checkpoint_visibility_and_arrival():
    from types import SimpleNamespace
    from sat_sim.formation.fleet_power import Dispatch
    from sat_sim.formation.reshape import TaskLink

    link = TaskLink(data_mbit=12, checkpoint_mbit=4, mbps=2, range_km=2, latency_s=1)
    config = SimpleNamespace(switch=SimpleNamespace(link=link, job_s=30))
    buses = {
        k: SimpleNamespace(
            power=dict(soc=0.9, protected=False),
            env=SimpleNamespace(radius=6378137),
            transfers=[],
        )
        for k in "abc"
    }
    d = Dispatch(config, buses)
    d.positions = {
        k: np.array([7000000.0, y, 0]) for k, y in zip("abc", [0, 1000, 3000])
    }
    d.busy = set()
    d.outage = False
    job = dict(owner="a", id=1, left_s=25, deadline_s=100)
    assert d.route(job, {"c"}, 0, 5) is None and "transfer" not in job
    assert d.route(job, {"b"}, 0, 5) is None
    assert job["transfer"]["sent_mbit"] == 10
    assert buses["a"].radio_w == 2 and buses["b"].radio_w == 1
    other = dict(owner="c", id=2, left_s=25, deadline_s=100)
    assert d.route(other, {"b"}, 0, 5) is None and "transfer" not in other
    d.busy.clear()
    d.outage = True
    assert d.route(job, {"b"}, 5, 5) is None
    assert job["transfer"]["sent_mbit"] == 10
    d.outage = False
    d.positions["b"][1] = 2500
    assert d.route(job, {"b"}, 10, 5) is None
    assert buses["a"].transfers[-1]["status"] == "blocked"
    d.positions["b"][1] = 1000
    assert d.route(job, {"b"}, 15, 5) is None
    assert buses["a"].transfers[-1]["status"] == "resume"
    assert buses["a"].radio_w == pytest.approx(1.2)
    assert job["transfer"]["arrival_s"] == pytest.approx(19 + 1000 / 299792458)
    assert d.route(job, {"b"}, 20, 5) == "b"
    config.switch.link = link.model_copy(update=dict(range_km=20000))
    d.positions["b"] = -d.positions["a"]
    assert not d.visible("a", "b")[1]


def test_aware_transfer_benefit_reservation_and_prefetch():
    from types import SimpleNamespace
    from sat_sim.formation.fleet_power import Dispatch
    from sat_sim.formation.reshape import TaskLink

    link = TaskLink(aware=True, outage_s=10, span_s=5)
    settings = SimpleNamespace(link=link, job_s=300)
    buses = {
        key: SimpleNamespace(
            power=dict(protected=False, shadow=False, soc=0.9),
            env=SimpleNamespace(radius=6378137),
            supply=SimpleNamespace(service_w=5),
            transfers=[],
        )
        for key in "ab"
    }
    d = Dispatch(SimpleNamespace(switch=settings), buses)
    d.positions = {
        k: np.array([6900000.0, i * 1000.0, 0.0]) for i, k in enumerate(buses)
    }
    jobs = [
        dict(id=i, owner=key, left_s=left, deadline_s=900)
        for i, (key, left) in enumerate(
            [("a", 300), ("b", 100), ("a", 300), ("a", 300)]
        )
    ]
    d.outage = False
    d.plan_links(jobs, set(buses), 0, 5)
    x = jobs[2]["transfer"]
    assert x["prefetch"] and x["dest"] == "b" and x["reserved_until_s"] == 25
    assert x["gain_s"] == 188
    assert "transfer" not in jobs[3]
    for t in range(0, 30, 5):
        d.busy = set()
        d.outage = t == 10
        d.plan_links(jobs, set(buses), t, 5)
        assert "transfer" not in jobs[3] or t >= 25
        assert d.route(jobs[2], set(buses), t, 5) is None
    assert d.route(jobs[2], set(buses), 30, 5) == "b"
    # An excessive radio bill or missed deadline must veto the transfer.
    settings.link = link.model_copy(update=dict(tx_w=100))
    fresh = [jobs[0], dict(id=5, owner="a", left_s=300, deadline_s=900)]
    d.plan_links(fresh, set(buses), 0, 5)
    assert "transfer" not in fresh[1]
    settings.link = link
    fresh[1]["deadline_s"] = 325
    d.plan_links(fresh, set(buses), 0, 5)
    assert "transfer" not in fresh[1]


def test_value_preemption_checkpoint_and_reserve():
    from types import SimpleNamespace as S
    from sat_sim.formation.fleet_power import Dispatch, Supply
    from sat_sim.formation.reshape import TaskLink

    req = S(
        link=TaskLink(aware=True, value=True),
        jobs="shared",
        job_s=30,
        window_s=90,
        priorities=[1, 3],
    )
    config = S(switch=req, duration_s=150, step_s=5)
    a = S(
        power=dict(
            protected=False,
            entry_in_s=None,
            shadow=False,
            soc=0.95,
            day_s=5600,
            shadow_left_s=0,
        ),
        supply=Supply(),
    )
    d = Dispatch(config, dict(a=a))
    d.assign(5)
    a.power["protected"] = True
    for end in range(10, 30, 5):
        d.assign(end)
    a.power["protected"] = False
    d.assign(30)
    assert a.job["left_s"] == 20
    d.assign(35)
    assert a.job["id"] == 2 and a.job["preempted_id"] == 1
    for end in range(40, 70, 5):
        d.assign(end)
    assert a.job["id"] == 1 and a.job["resumed_from_s"] == 30 and a.job["left_s"] == 15
    a.reserve = 20
    a.power.update(shadow=True, remaining_wh=20.01, shadow_left_s=200)
    d.prioritize([], {"a"}, 65, 5)
    assert a.priority_guard["held"] and a.priority_guard["next_high_s"] == 90
    assert a.priority_guard["energy_wh"] == pytest.approx((30 * 5 + 40) / 3420)
    with pytest.raises(ValueError):
        TaskLink(value=True)


def test_high_priority_radio_window():
    from types import SimpleNamespace as S
    from sat_sim.formation.fleet_power import Dispatch, Supply
    from sat_sim.formation.reshape import TaskLink

    req = S(
        link=TaskLink(aware=True, value=True),
        job_s=300,
        window_s=900,
        priorities=[1, 3],
    )
    buses = {
        k: S(
            power=dict(protected=False, shadow=False, soc=0.95),
            supply=Supply(),
            env=S(radius=6378137),
        )
        for k in "ab"
    }
    d = Dispatch(S(switch=req, duration_s=900), buses)
    d.positions = {
        k: np.array([6900000.0, i * 1000.0, 0.0]) for i, k in enumerate(buses)
    }
    d.outage = False
    for t, allowed in [(285, False), (280, True)]:
        jobs = [
            dict(id=i, priority=1, owner="a", left_s=300, deadline_s=900)
            for i in (1, 2)
        ]
        d.prioritize(jobs, set(buses), t, 5)
        d.plan_links(jobs, set(buses), t, 5)
        assert ("transfer" in jobs[1]) == allowed


@pytest.mark.parametrize("chain", [True, False])
def test_relay_store_forward_and_repair(chain):
    from types import SimpleNamespace as S
    from sat_sim.formation.fleet_power import Dispatch, Supply
    from sat_sim.formation.reshape import TaskLink

    link = TaskLink(aware=True, value=True, relay=True, range_km=1.1 if chain else 5)
    req = S(link=link, job_s=300)
    buses = {
        k: S(
            power=dict(protected=False, shadow=False, soc=0.95),
            supply=Supply(),
            transfers=[],
            env=S(radius=6378137),
        )
        for k in "abcd"
    }
    d = Dispatch(S(switch=req), buses)
    d.positions = {
        k: np.array([6900000.0, i * 1000.0, 0.0]) for i, k in enumerate(buses)
    }
    d.outage = False
    d.blocked_pair = None
    assert d.path_to("a", "d", set(), 40, False, 20) == list("abcd" if chain else "ad")
    if chain:
        assert not d.path_to("a", "d", {"b"}, 40, False, 20)
        assert not d.path_to("a", "d", set(), 129, False, 20)
    jobs = [
        dict(id=i, priority=3, owner="a", left_s=300, deadline_s=900, score=5)
        for i in (1, 2)
    ]
    d.plan_links(jobs, {"a", "d"}, 0, 5)
    job = jobs[1]
    for t in range(0, 80, 5):
        if not chain and t == 10:
            d.blocked_pair = {"a", "d"}
        d.busy = set()
        for b in buses.values():
            b.transfers = []
        result = d.route(job, set(buses), t, 5)
        if result:
            assert result == "d" and job["holder"] == "d"
            assert t == (75 if chain else 50)
            break
        ev = next(b.transfers[0] for b in buses.values() if b.transfers)
        if chain:
            assert ev["hop"] == t // 25
        elif t == 10:
            assert ev["rerouted"] and ev["path"] == list("abd")
            assert ev["final_sent_mbit"] == 20
        elif not chain and t == 35:
            assert ev["status"] == "resume" and ev["sent_mbit"] == 30
    else:
        pytest.fail("destination did not receive data")


def test_relay_drops_abandoned_partial_cache():
    from types import SimpleNamespace as S
    from sat_sim.formation.fleet_power import Dispatch
    from sat_sim.formation.reshape import TaskLink

    link = TaskLink(value=True, aware=True, relay=True)
    buses = {
        k: S(power=dict(protected=False), env=S(radius=6378137), transfers=[])
        for k in "abc"
    }
    d = Dispatch(S(switch=S(link=link)), buses)
    d.positions = {
        k: np.array([6900000.0, i * 1000.0, 0.0]) for i, k in enumerate(buses)
    }
    d.blocked_pair = {"a", "b"}
    d.busy = set()
    d.reserved = set(buses)
    d.outage = False
    x = dict(
        dest="c",
        path=list("abc"),
        hop=0,
        start_s=0,
        size_mbit=40,
        sent_mbit=10,
        prefix={"b": 10, "c": 20},
        reroutes=1,
        gain_s=100,
        prefetch=True,
        paused=False,
    )
    d.route(dict(owner="a", priority=3, id=1, transfer=x), set(buses), 15, 5)
    assert x["path"] == ["a", "c"] and x["prefix"] == {"c": 30}
    assert buses["c"].transfers[0]["status"] == "resume"


@pytest.mark.parametrize(
    "span,deadline,mode", [(10, 500, "wait"), (200, 500, "relay"), (10, 900, None)]
)
def test_joint_bookings(span, deadline, mode):
    from types import SimpleNamespace as S
    from sat_sim.formation.fleet_power import Dispatch, Supply
    from sat_sim.formation.reshape import TaskLink

    link = TaskLink(
        aware=True,
        value=True,
        relay=True,
        joint=True,
        pair_a=1,
        pair_b=3,
        pair_span_s=span,
    )
    req = S(link=link, job_s=300)
    buses = {
        key: S(
            power=dict(protected=False, soc=0.9, shadow=False),
            supply=Supply(),
            transfers=[],
            env=S(radius=6378137),
        )
        for key in "abc"
    }
    d = Dispatch(S(switch=req, duration_s=900), buses)
    d.positions = {
        k: np.array([6900000.0, i * 1000.0, 0.0]) for i, k in enumerate(buses)
    }
    d.blocked_pair = {"a", "c"}
    d.outage = False
    d.busy = set()
    jobs = [
        dict(id=i, priority=3, score=5, owner="a", left_s=300, deadline_s=deadline)
        for i in (1, 2, 3)
    ]
    if mode is None:
        jobs = jobs[:2]
    d.plan_links(jobs, {"a", "c"}, 0, 5)
    if mode is None:
        assert not d.slots and not any("transfer" in j for j in jobs)
        return
    slot = d.slots["c"]
    assert slot["id"] == 2 and slot["mode"] == mode and "transfer" not in jobs[2]
    assert slot["start_s"] == (35 if mode == "wait" else 50)
    assert slot["end_s"] == slot["start_s"] + 300
    j = jobs[1]
    for t in range(0, slot["start_s"], 5):
        if t >= span:
            d.blocked_pair = None
        d.busy = set()
        assert d.route(j, {"c"}, t, 5) is None
        if t < slot["dispatch_s"]:
            assert not d.busy
    assert d.route(j, {"c"}, slot["start_s"], 5) == "c"
    # A delayed processor slides the booking, not the archived prior slot.
    d.renew_slots([j], slot["start_s"] + 5, 5)
    assert d.slots["c"]["end_s"] == slot["end_s"] + 5
    d.renew_slots([j], deadline - 295, 5)
    assert not d.slots and "slot" not in j


def test_rolling_calendar_moves_cancels_and_preserves_old_frames():
    from types import SimpleNamespace as S
    from sat_sim.formation.fleet_power import Dispatch, Supply
    from sat_sim.formation.reshape import TaskLink

    link = TaskLink(aware=True, value=True, relay=True, joint=True, rolling=True)
    req = S(link=link, job_s=30, jobs="shared", priorities=[1, 2, 3], window_s=90)
    a = S(
        power=dict(
            protected=False,
            entry_in_s=None,
            shadow=False,
            soc=0.95,
            day_s=5600,
            shadow_left_s=0,
            solar_w=26,
            aux_mean_w=1,
        ),
        supply=Supply(),
    )
    d = Dispatch(S(switch=req, duration_s=180, step_s=5), dict(a=a))
    d.outage = False

    def task(q, priority):
        return dict(
            id=q, priority=priority, owner="a", left_s=30, release_s=0, deadline_s=90
        )

    jobs = [task(1, 1), task(2, 2), task(3, 3)]
    d.plan_links(jobs, {"a"}, 0, 5)
    first = d.calendar["a"]
    assert [(x["id"], x["start_s"], x["end_s"]) for x in first] == [
        (3, 0, 30),
        (2, 30, 60),
        (1, 60, 90),
    ]
    assert d.conflicts["a"] == 2
    jobs.append(task(4, 3))
    d.plan_links(jobs, {"a"}, 5, 5)
    assert [x["id"] for x in d.calendar["a"]] == [3, 4]
    assert {(x["action"], x["id"]) for x in d.changes["a"]} == {
        ("cancel", 2),
        ("cancel", 1),
        ("move", 3),
    }
    assert first[0]["start_s"] == 0
    bad = [
        dict(id=i, slot={"id": i, "dst": "a", "start_s": 5, "end_s": 35})
        for i in (1, 2)
    ]
    with pytest.raises(RuntimeError, match="overlapping"):
        d.calendar_update(bad, 5, 5)
    with pytest.raises(ValueError):
        TaskLink(rolling=True)


def test_rolling_reward_only_counts_completed_jobs():
    from types import SimpleNamespace as S
    from sat_sim.formation.fleet_power import Dispatch, Supply
    from sat_sim.formation.reshape import TaskLink

    req = S(
        link=TaskLink(aware=True, value=True, relay=True, joint=True, rolling=True),
        job_s=10,
        jobs="shared",
        priorities=[3, 2, 1],
        window_s=20,
    )
    a = S(
        power=dict(
            protected=False,
            entry_in_s=None,
            shadow=False,
            soc=0.95,
            day_s=5600,
            shadow_left_s=0,
            solar_w=26,
            aux_mean_w=1,
        ),
        supply=Supply(),
    )
    d = Dispatch(S(switch=req, duration_s=30, step_s=5), dict(a=a))
    for step, reward in enumerate([0, 4, 4, 6, 6, 7], start=1):
        d.assign(step * 5)
        assert d.reward == reward and not d.changes["a"]


def test_task_link_config_validation():
    cfg = transition("triangle", "diamond").model_dump()
    cfg["switch"].update(
        earliest_s=0,
        drive_w=2,
        schedule_service=True,
        tracking="single",
        wheel_power=True,
        pulsed=True,
        economy=True,
        link={},
    )
    with pytest.raises(ValidationError):
        Fleet(**cfg)
    cfg["switch"]["jobs"] = "shared"
    Fleet(**cfg)
    for link in [dict(mbps=0), dict(outage_s=3), dict(tx_w=-1)]:
        with pytest.raises(ValidationError):
            Fleet(**{**cfg, "switch": {**cfg["switch"], "link": link}})


def test_long_orbit_energy_feedback():
    from types import SimpleNamespace
    from sat_sim.formation.fleet_power import update_balance

    bus = SimpleNamespace(
        supply=SimpleNamespace(
            initial_soc=0.9,
            capacity_wh=40,
            service_w=5,
            release=0.35,
            array_w=26,
            base_w=10,
        ),
        power={"day_s": 0},
    )
    update_balance(bus, 0, 36, 300)
    update_balance(bus, 1, 37, 300)
    update_balance(bus, -1, 34, 300)
    assert bus.orbits == 0 and bus.node_energy is None
    update_balance(bus, 3, 38, 300)
    assert bus.orbits == 1 and bus.node_energy == 35 and bus.trim == pytest.approx(0.4)
    for _ in range(8):
        update_balance(bus, -1, 39, 300)
        update_balance(bus, 0, 38, 300)
        update_balance(bus, 1, 37, 300)
    assert bus.orbits == 9 and bus.trim == pytest.approx(-0.75)
    bus.node_sample = None
    bus.power["day_s"] = 3600
    update_balance(bus, 0, 36, 300)
    assert bus.trim == pytest.approx(-3 * 300 * 5 / 3420)
    bus.node_sample = None
    bus.supply.initial_soc = 0.36
    update_balance(bus, 0, 14.4, 300)
    assert bus.trim == pytest.approx(-0.4)


def test_long_run_requires_balanced_rolling():
    cfg = transition("triangle", "diamond").model_dump()
    cfg.update(duration_s=604800, step_s=5)
    link = dict(aware=True, value=True, relay=True, joint=True, rolling=True)
    cfg["switch"].update(
        jobs="shared",
        earliest_s=0,
        drive_w=2,
        schedule_service=True,
        tracking="single",
        wheel_power=True,
        pulsed=True,
        economy=True,
        link=link,
    )
    with pytest.raises(ValidationError):
        Fleet(**cfg)
    link.update(balanced=True)
    assert Fleet(**cfg).switch.link.balanced
    link.update(rolling=False)
    with pytest.raises(ValidationError):
        Fleet(**cfg)


def test_predictive_coast_and_minimum_impulse():
    from sat_sim.formation.fleet_jets import holding_impulse, schedule
    from sat_sim.formation.triangle import VALVE

    def command(x, v):
        return holding_impulse(
            np.array([x, 0.0, 0.0]),
            np.array([v, 0.0, 0.0]),
            90.0,
            0.2,
            0.03,
            0.001,
            5.0,
        )

    assert not command(0.005, 0.0).any()
    assert not command(0.008, -0.0001).any()
    # Incoming velocity almost cancels position error; a whole bit would overshoot.
    assert not command(0.0095, -0.00015).any()
    assert command(0.008, 0.0001)[0] < 0
    impulse = command(0.0095, 0.0)
    assert impulse[0] == pytest.approx(-0.2 * VALVE.min_pulse_s)
    assert np.allclose(command(-0.0095, 0.0), -impulse)
    assert command(0.001, 0.0005)[0] < impulse[0]
    pulses = schedule(0.0, 5.0, impulse, 0.2, 1.0)
    assert len(pulses) == 1 and pulses[0]["nozzle"] == 3
    assert pulses[0]["impulse_ns"] == pytest.approx(abs(impulse[0]))
    assert not schedule(0.0, 5.0, impulse, 0.2, 0.019)


def test_roe_requires_j2_train():
    cfg = transition("ring", "train").model_dump()
    cfg["switch"].update(pulse_guard=True, roe_hold=True, pulsed=True, economy=True)
    assert Fleet(**cfg).switch.roe_hold
    with pytest.raises(ValidationError):
        Fleet(**{**cfg, "j2": False})
    cfg["switch"]["following"] = ["triangle"]
    with pytest.raises(ValidationError):
        Fleet(**cfg)


def test_roe_circular_reference_and_drift():
    from sat_sim.formation.fleet_roe import ChiefFrame

    mu = 398600436000000.0
    r = 6878136.6
    n = math.sqrt(mu / r**3)
    v = np.array([0.0, r * n, 0.0])
    chief = ChiefFrame(np.array([r, 0.0, 0.0]), v, np.eye(3), mu, 6378136.6, 0.0)
    phase = 2000 / r
    offset = r * np.array([math.cos(phase) - 1, math.sin(phase), 0.0])
    vref = r * n * np.array([-math.sin(phase), math.cos(phase), 0.0])
    state = chief.reference(offset, np.zeros(3), vref)
    assert np.linalg.norm(state.required) < 1e-12
    assert np.linalg.norm(state.elements) < 1e-8
    assert not state.impulse(np.eye(3), 91, 0.2, 0.03, 0.001, 5).any()
    # Pure semi-major axis offset induces secular along-track drift.
    dx = np.array([0.01, 0.0, 0.0])
    shifted = chief.reference(offset, dx, vref + np.array([0.0, -0.005 * n, 0.0]))
    np.testing.assert_allclose(
        shifted.coast(40)[0], [0.01, -1.5 * n * 0.01 * 40, 0.0], atol=1e-8
    )


def test_roe_j2_reference_against_independent_propagation():
    from sat_sim.formation.fleet_roe import ChiefFrame

    r = np.array([5e6, 2e6, 4.3e6])
    v = np.array([-4000.0, -2900.0, 6000.0])
    frame = ChiefFrame(r, v, rtn_axes(r, v), 398600436000000.0, 6378136.6, 0.00108263)
    offset = np.array([-0.29, -2000.0, 0.0])

    # Differentiate the reference in inertial space without using spin or curvature.
    def displacement(h):
        a = frame.gravity(r)
        x = r + v * h + 0.5 * a * h * h
        speed = v + 0.5 * h * (a + frame.gravity(x))
        return rtn_axes(x, speed).T @ offset

    h = 0.2
    acc = (displacement(h) + displacement(-h) - 2 * displacement(0)) / h**2
    expected = frame.axes @ (
        frame.gravity(r) + acc - frame.gravity(r + displacement(0))
    )
    state = frame.reference(offset, np.zeros(3), v)
    assert np.linalg.norm(expected) > 1e-7
    np.testing.assert_allclose(state.required, expected, atol=1e-9)


def test_predictive_hold_requires_economy():
    cfg = transition("ring", "train").model_dump()
    cfg["switch"].update(pulse_guard=True, pulsed=True)
    with pytest.raises(ValidationError):
        Fleet(**cfg)
    cfg["switch"]["economy"] = True
    assert Fleet(**cfg).switch.pulse_guard


def test_lifetime_rank_and_policy():
    from sat_sim.formation.fleet import rank_seats
    from sat_sim.formation.reshape import TaskLink

    with pytest.raises(ValidationError):
        TaskLink(lifetime=True)
    cfg = transition("ring", "train")
    dest = [
        Member(name=str(i), **x) for i, x in enumerate(cfg.destination().generate())
    ]
    args = cfg, cfg.satellites, dest, 6378136.6, 398600436000000.0
    ranked = rank_seats(*args)
    assert len(ranked) == 24
    assert sorted(item[2] for item in ranked) == list(permutations(range(4)))
    assert ranked == sorted(ranked)
    assert ranked == rank_seats(*args)
    cfg.satellites[-1] = cfg.satellites[-1].model_copy(update=dict(propellant_kg=0.15))
    assert rank_seats(*args)[0][0] > ranked[0][0]


def test_shared_job_archive(tmp_path):
    cfg = transition("triangle", "diamond").model_dump()
    cfg.update(duration_s=4500, step_s=5)
    cfg["switch"].update(
        jobs="shared",
        earliest_s=0,
        drive_w=2,
        schedule_service=True,
        tracking="single",
        wheel_power=True,
        pulsed=True,
        economy=True,
    )
    db = tmp_path / "dispatch.sqlite3"
    meta = run_archive(db, Fleet(**cfg))
    frames = read_archive(db, meta["id"], "all", limit=901)["frames"]
    work = {}
    for j, row in enumerate(frames[1:], 1):
        seen = set()
        for key in meta["members"]:
            p = row[key]["power"]
            job = p["job"]
            assert p["service_w"] == (5 if job else 0)
            if job:
                idx = job["id"]
                assert job["release_s"] < j * 5 <= job["deadline_s"]
                assert idx not in seen
                seen.add(idx)
                work[idx] = work.get(idx, 0) + 5
                assert work[idx] + job["left_s"] == 300
        completed = sum(row[key]["power"]["completed"] for key in meta["members"])
        assert completed == sum(x == 300 for x in work.values())
        assert completed + p["expired"] + p["queued"] == p["released"]
    assert p["queued"] == 0 and p["released"] == 60


def test_job_settings_validation():
    cfg = transition("triangle", "diamond").model_dump()
    cfg.update(duration_s=3600, step_s=5)
    cfg["switch"].update(jobs="shared", earliest_s=0)
    with pytest.raises(ValidationError):
        Fleet(**cfg)
    cfg["switch"].update(
        pulsed=True,
        wheel_power=True,
        tracking="single",
        schedule_service=True,
        drive_w=2,
    )
    Fleet(**cfg)
    for entry in [
        dict(window_s=299),
        dict(job_s=301),
        dict(window_s=901),
        dict(priorities=[]),
        dict(priorities=[4]),
    ]:
        with pytest.raises(ValidationError):
            Fleet(**{**cfg, "switch": {**cfg["switch"], **entry}})


def test_fleet_eclipse_prediction_and_service_resume():
    from sat_sim.formation.fleet_power import eclipse_window, schedule
    from sat_sim.formation.dynamics import Supply

    # A terminator orbit misses the cylindrical shadow.
    assert eclipse_window(dict(r_n_m=[0, 7000000, 0], v_n_m_s=[0, 0, 7500]), 6378137)[
        :2
    ] == (None, 0)
    supply = Supply()
    state = dict(
        entry_in_s=0,
        aux_mean_w=1.2,
        day_s=3500,
        shadow_left_s=1000,
        shadow=True,
        remaining_wh=32.0,
        protected=False,
        deferred=False,
    )
    assert schedule(state, supply, 5)[0]
    state.update(deferred=True, remaining_wh=40.0)
    assert schedule(state, supply, 5)[0]
    state.update(shadow=False, entry_in_s=3500, shadow_left_s=2100)
    assert not schedule(state, supply, 5)[0]
    state.update(entry_in_s=30, remaining_wh=36.0)
    assert schedule(state, supply, 5)[0]
    state.update(protected=True)
    assert not schedule(state, supply, 5)[0]


def test_fleet_coil_budget_does_not_disable_momentum_override():
    from types import SimpleNamespace
    from sat_sim.formation.fleet_power import Bus
    from sat_sim.formation.wheels import WheelSet
    from sat_sim.formation.dynamics import Supply, Hold

    bus = Bus.__new__(Bus)
    bus.env = SimpleNamespace(
        config=SimpleNamespace(switch=SimpleNamespace(adaptive_unload=True)),
        radius=6378136.6,
    )
    bus.supply = Supply()
    bank = bus.bank = WheelSet.__new__(WheelSet)
    bank.cfg = Hold(wheels=True, unload=True, viscous=1e-6)
    bank.active = False
    bank.devices = [SimpleNamespace(Omega=x) for x in (100, 0, 0)]
    state = SimpleNamespace(r_BN_N=[6878136.6, 0, 0], sigma_BN=[0, 0, 0])
    bus.power = dict(soc=0.31, shadow=True)
    bus.begin(state)
    low = np.linalg.norm(bank.dipole)
    bus.power = dict(soc=0.9, shadow=False)
    bus.begin(state)
    assert 0 < low < np.linalg.norm(bank.dipole) < bank.cfg.dipole_am2
    bank.devices[0].Omega = 320
    bus.power = dict(soc=0.31, shadow=True)
    bus.begin(state)
    assert np.linalg.norm(bank.dipole) == pytest.approx(bank.cfg.dipole_am2)
    assert bus.mag[0] < 0


@pytest.mark.parametrize("case", list("ABCDEFGH"))
def test_natural_archive(tmp_path, case):
    from sat_sim.formation.natural import preset

    cfg = preset(case, 300)
    assert Fleet.model_validate_json(cfg.model_dump_json()) == cfg
    assert cfg.j2 == (case != "A")
    assert cfg.maintain == (case == "F")
    assert [s.mass_kg for s in cfg.satellites] == [105, 91, 92, 93]
    path = tmp_path / "flight.sqlite3"
    meta = run_archive(path, cfg)
    rows = read_archive(path, meta["id"], "all")["frames"]
    assert len(rows) == 61
    if case in "ABFGH":
        assert rows[0]["relative"]["max_error_m"] < 1e-6
    if case == "A":
        assert max(x["relative"]["max_error_m"] for x in rows) < 1e-5
    if case != "F":
        assert all(
            f[key]["propellant_kg"] == 2 and f[key]["impulse_ns"] == 0
            for f in rows
            for key in meta["members"]
        )
    else:
        assert any(rows[-1][key]["impulse_ns"] > 0 for key in meta["members"])


def test_natural_time_shift():
    from sat_sim.formation.natural import preset, A, N, R, MU, rhs
    from scipy.integrate import solve_ivp

    cfg = preset("C", 300)
    for s, d in zip(cfg.satellites[1:], [-2000, -1000, 1000], strict=True):
        x = solve_ivp(
            rhs,
            (0, -d / (A * N)),
            np.concatenate(s.initial(R, MU)),
            rtol=1e-12,
            atol=1e-10,
        ).y[:, -1]
        np.testing.assert_allclose(
            x, np.concatenate(cfg.satellites[0].initial(R, MU)), rtol=0, atol=1e-6
        )


@pytest.mark.parametrize("case", ["G", "H"])
def test_matched_rates_and_initial_geometry(case):
    from sat_sim.formation.natural import preset, R, MU, secular_rates

    cfg = preset(case, 604800)
    states = np.array([np.concatenate(m.initial(R, MU)) for m in cfg.satellites])
    for s, initial in zip(states, cfg.layout.generate(), strict=True):
        r, v = Member(name="template", **initial).initial(R, MU)
        np.testing.assert_allclose(s[:3], r, rtol=0, atol=1e-6)
        assert abs(np.dot(s[3:] - v, r) / np.linalg.norm(r)) < 1e-8
    rates = secular_rates(states)
    assert abs(rates[1:] - rates[0]).max() < 1e-15
    with pytest.raises(ValidationError):
        Fleet.model_validate({**cfg.model_dump(), "maintain": True})


@pytest.mark.parametrize("case", ["D", "E"])
def test_rotation_invariant_geometry(case):
    from sat_sim.formation.natural import preset
    from sat_sim.formation.geometry import Geometry, predict

    cfg = preset(case, 1200)
    assert cfg.geometry_pct == 5
    geom = Geometry(cfg)
    points = (
        np.array([[0, 0, 0], [500, 0, 0], [1000, 0, 0], [500, 500 * np.sqrt(3), 0]])
        if case == "D"
        else np.array([[1000, 0, 0], [0, 1000, 0], [-1000, 0, 0], [0, -1000, 0]])
    )

    def measure(x):
        return geom.sample({i: {"r_n_m": r} for i, r in enumerate(x)}, 0)["error_pct"]

    assert measure(points) < 1e-9
    assert measure(points[:, [1, 2, 0]] + 777) < 1e-9
    assert measure(1.06 * points) == pytest.approx(6)
    r, v = map(
        np.array,
        zip(*(s.initial(6378136.6, 398600436000000.0) for s in cfg.satellites)),
    )
    dv, err, gap = predict(r, v, geom.target, 0.05)
    assert err < 0.05 and gap > 100 and not dv.any()
    v[1] += np.array([0.3, 0.2, 0])
    dv, err, _ = predict(r, v, geom.target, 0.05)
    assert err > 0.05 and dv.any() and not dv[0].any()


@pytest.mark.parametrize("case", ["D", "E"])
def test_geometry_hold_archive(tmp_path, case):
    from sat_sim.formation.natural import preset

    cfg = Fleet.model_validate(
        dict(preset(case, 300).model_dump(), geometry_hold=True, maintain=True)
    )
    db = tmp_path / "test.sqlite3"
    run = run_archive(db, cfg)
    frames = read_archive(db, run["id"], "all")["frames"]
    for row in frames:
        g = row["relative"]["geometry"]
        assert g["shots"] == 0 and g["pass_pct"] == 100 and not g["correction"]
        assert g["swept_min_m"] > 100
    with pytest.raises(ValidationError):
        Fleet.model_validate(dict(cfg.model_dump(), geometry_pct=0))


def test_two_orbit_allocation_uses_each_members_fuel():
    from sat_sim.formation.geometry import lengths, coast
    from sat_sim.formation.minfuel import optimize, STEPS
    from sat_sim.formation.natural import preset, R, MU

    cfg = preset("E", 604800)
    r, v = map(np.array, zip(*(s.initial(R, MU) for s in cfg.satellites)))
    target = lengths("ring", 1000)

    def command(spent, window=None):
        future, _ = coast(r, v, STEPS)
        used = np.array(spent)
        mass = np.arange(91.0, 94.0) - used
        dv, _, _ = optimize(
            r,
            v,
            future,
            target,
            0.05,
            mass,
            used,
            np.full(3, 220.0),
            np.full(3, 0.2),
            np.tile(np.eye(3), (3, 1, 1)),
            2 - used,
            window=window,
        )
        assert not dv[0].any()
        return abs(dv[1:] * mass[:, None]).sum(1)

    assert not command([0, 0, 0]).any()
    v[2, 1] += 0.004
    balanced = command([0, 0, 0])
    assert balanced[0] == pytest.approx(balanced[1], abs=1e-6)
    assert balanced[0] > 0.02
    assert command([0, 0.1, 0])[1] == 0
    assert command([0.1, 0, 0])[0] == 0
    assert not command([2, 2, 2]).any()
    capped = command([0.04] * 3, np.array([38.32, 0.0, 0.0]))
    assert capped[0] == 0 and capped[1] > 0
    assert not command([0.04] * 3, np.full(3, 38.32)).any()


def test_fuel_mode_requires_geometry(tmp_path):
    from sat_sim.formation.natural import preset

    raw = preset("D", 300).model_dump()
    with pytest.raises(ValidationError):
        Fleet.model_validate(dict(raw, geometry_fuel=True))
    cfg = Fleet.model_validate(
        dict(raw, geometry_hold=True, geometry_fuel=True, maintain=True)
    )
    db = tmp_path / "test.sqlite3"
    run = run_archive(db, cfg)
    assert run["config"]["geometry_fuel"]
    frames = read_archive(db, run["id"], "all")["frames"]
    assert frames[0]["relative"]["geometry"]["forecast_pct"] < 5
    assert frames[-1]["relative"]["geometry"]["shots"] == 0


@pytest.mark.parametrize("case", ["D", "E"])
def test_continuous_month_uses_original_geometry(case):
    from sat_sim.formation.natural import preset
    from sat_sim.formation.geometry import CLEARANCE

    cfg = preset(case, 2592000)
    original = preset(case, 604800)
    assert cfg.satellites == original.satellites and cfg.layout == original.layout
    assert cfg.duration_s // cfg.step_s + 1 == 518401
    assert cfg.geometry_pct == 5 and CLEARANCE == 100
    assert cfg.maintain and cfg.geometry_fuel and cfg.geometry_hold and cfg.j2
    for change in (
        {"geometry_fuel": False},
        {"step_s": 1},
        {"duration_s": 2592005},
        {"natural_case": "A"},
    ):
        with pytest.raises(ValidationError):
            Fleet.model_validate(cfg.model_dump() | change)


def test_week_budget_keeps_boundary_slot():
    from sat_sim.formation.minfuel import WEEK, INTERVAL, RollingFuel

    ledger = RollingFuel()
    ledger.usage(0, np.zeros(3))
    first = np.array([0.2, 0.3, 0.4])
    ledger.usage(INTERVAL, first)
    total = first + 1
    np.testing.assert_allclose(ledger.usage(WEEK, total), total)
    np.testing.assert_allclose(ledger.usage(WEEK + INTERVAL, total), np.ones(3))


def test_window_peak_inside_pulse():
    from scripts.audit_v4_geometry import peak_window

    # Sliding a 1 s window across a 2 s triangular pulse peaks at 1.5 s.
    assert peak_window([[(0, 0), (1, 1), (2, 0)]], 2, 1) == pytest.approx(
        (1, 0.75, 1.5)
    )


def test_weekly_budget_requires_minfuel():
    from sat_sim.formation.natural import preset

    raw = preset("D", 604800).model_dump()
    with pytest.raises(ValueError, match="滚动七天"):
        Fleet.model_validate(dict(raw, weekly_budget=True))


def test_adaptive_dispatch_limits_each_deputy_independently():
    from sat_sim.formation.minfuel import sparse_dispatch, balance_weight

    original = np.array([[0.1, -0.08, 0.06], [0.04, -0.03, 0.0], [0.0, 0.049, -0.051]])
    bits = np.full(3, 0.02)
    triangle = sparse_dispatch(original, bits, "triangle")
    ring = sparse_dispatch(original, bits, "ring")
    assert balance_weight("triangle") > balance_weight("ring")
    np.testing.assert_allclose(triangle[0], [0.1, -0.08, 0])
    assert triangle[1, 0] == 0.04
    np.testing.assert_allclose(ring[1:], [[0, 0, 0], [0, 0, -0.051]])
    assert np.all(abs(triangle) <= abs(original))
    assert original[0, 2] == 0.06


def test_adaptive_requires_weekly_budget():
    from sat_sim.formation.natural import preset

    meta = preset("E", 2592000).model_dump()
    with pytest.raises(ValueError, match="滚动七天"):
        Fleet.model_validate(dict(meta, adaptive_burns=True))
    assert Fleet.model_validate(
        dict(meta, weekly_budget=True, adaptive_burns=True)
    ).adaptive_burns


@pytest.mark.parametrize("case", ["D", "E"])
def test_quarter_changes_only_runtime(case):
    from sat_sim.formation.natural import preset

    cfg = preset(case, 7776000)
    assert cfg.model_dump() == preset(case, 2592000).model_dump() | dict(
        duration_s=7776000, weekly_budget=True, adaptive_burns=True
    )
    assert cfg.duration_s // cfg.step_s + 1 == 1555201
    for k in ("j2", "weekly_budget", "adaptive_burns"):
        with pytest.raises(ValidationError):
            Fleet.model_validate(cfg.model_dump() | {k: False})


def test_quarter_safety_stop_keeps_complete_frames(tmp_path, monkeypatch):
    from sat_sim.formation.natural import preset
    from sat_sim.formation.geometry import SafetyStop
    from sat_sim.formation.fleet import FleetEnv

    def reset(self):
        self.readers = ["chief", "sat2", "sat3", "sat4"]
        self.buses = {}
        self.mu = 1
        self.radius = 1
        self.j2 = True
        return dict(
            seq=0,
            time_ns=0,
            relative={},
            **{key: dict(time_ns=0, propellant_kg=2) for key in self.readers},
        ) | {"relative": {"geometry": {"pass_pct": 100, "shots": 0}}}

    def stop(self):
        raise SafetyStop("test")

    monkeypatch.setattr(FleetEnv, "reset", reset)
    monkeypatch.setattr(FleetEnv, "step", stop)
    monkeypatch.setattr(FleetEnv, "close", lambda self: None)
    db = tmp_path / "stop.sqlite3"
    meta = run_archive(db, preset("E", 7776000))
    assert meta["frame_count"] == 1 and meta["stop_s"] == 5
    assert meta["stop_reason"] == "test"
    assert (
        read_archive(db, meta["id"], "all")["frames"][0]["sat2"]["propellant_kg"] == 2
    )


def test_quarter_archive_final_offset(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sat_sim.formation.api import formation_router

    app = FastAPI()
    app.include_router(formation_router(tmp_path))
    with TestClient(app) as api:
        uri = "/formations/00000000000000000000000000000000/telemetry"
        # Missing archive returns 404 after successful query validation.
        assert api.get(uri, params={"offset": 1555200}).status_code == 404
        assert api.get(uri, params={"offset": 1555201}).status_code == 422
        assert api.get("/formations/natural/E/quarter").json()["duration_s"] == 7776000
        assert api.get("/formations/natural/A/quarter").status_code == 422
