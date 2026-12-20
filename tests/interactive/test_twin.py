import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sat_sim.interactive import twin


class Clock:
    def __init__(self, cfg, offset=0):
        self.x = cfg.temperature_c
        self.last = -1
        self.offset = offset

    def advance_to(self, t):
        start = self.last + 1
        self.last = int(t*2)
        return [{"time_s": i/2 + self.offset, "thermal.battery_temp_c": self.x + i}
                for i in range(start, self.last+1)]

    def abort(self):
        pass


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(twin, "engine", lambda key, cfg, duration: Clock(cfg))
    store = twin.TwinStore(tmp_path)
    app = FastAPI()
    app.include_router(twin.twin_router(store))
    with TestClient(app) as http:
        yield http
    store.shutdown()


def save(client, **changes):
    args = dict(name="双域", duration=2, physical={"temperature_c": 9}, simulation={"temperature_c": 13})
    res = client.post("/twins", json={**args, **changes})
    assert res.status_code == 200, res.text
    return "/twins/" + res.json()["id"]


def wait(client, path, state):
    for _ in range(200):
        result = client.get(path).json()
        if result["task"]["state"] == state:
            return result
        time.sleep(.015)
    pytest.fail(str(result["task"]))


def test_pair_step_history_and_persistence(client, tmp_path):
    path = save(client)
    assert client.post(path+"/start").is_success
    wait(client, path, "running")
    assert client.post(path+"/pause").is_success
    n = client.get(path).json()["task"]["last"]
    assert client.post(path+"/step").json()["last"] == n + 1
    assert client.get(path+"?after="+str(n)).json()["frames"][0]["t"] == (n+1)*.5
    assert client.post(path+"/resume").is_success
    original = wait(client, path, "sealed")["frames"]
    assert len(original) == 5
    key = path.split("/")[-1]
    copied = save(client, source=key, simulation={"temperature_c": 21})
    client.post(copied+"/start")
    wait(client, copied, "running")
    client.post(copied+"/stop")
    pairs = wait(client, copied, "sealed")["frames"]
    for row in pairs:
        assert row["physical"] == original[row["sequence"]]["physical"]
        assert row["simulation"]["thermal.battery_temp_c"] == 21 + row["sequence"]
    assert twin.TwinStore(tmp_path).get(key)["last"] == 4


def test_reject_skew_no_fabricated_pairs(client, monkeypatch):
    monkeypatch.setattr(twin, "engine", lambda key, cfg, duration: Clock(cfg, .1 if key.startswith("s") else 0))
    path = save(client)
    client.post(path+"/start")
    assert not wait(client, path, "interrupted")["frames"]
    assert client.post(path+"/step").status_code == 409
    assert client.post("/twins", json=dict(name="越界", duration=2, physical={"soc_percent": 101},
                                          simulation={})).status_code == 422


def test_power_fit_uses_only_enabled_draw_and_checks_next_sample():
    class Actuator:
        commands = []

        def apply_command(self, command):
            self.commands.append(command)

        def take_command_rejections(self):
            return {}

    model = Actuator()
    fit = twin.HeaterFit()

    def sample(i, draw, enabled=1, rating=12):
        pair = dict(sequence=i, t=i*.5,
                    physical={twin.DRAW: draw, twin.RATING: 99, "thermal.heater.heater_on": 1,
                              "eps.pdu.heater_enabled": enabled},
                    simulation={twin.RATING: rating, "thermal.heater.setpoint_k": 285,
                                "thermal.heater.hysteresis_k": 4})
        return fit.update(pair, model, "sim", 5)

    assert sample(0, 65)["samples"] == 0
    assert sample(1, 65, enabled=0)["samples"] == 0
    assert sample(2, 0)["samples"] == 0
    assert sample(3, 63)["samples"] == 1
    assert sample(4, 67)["samples"] == 2
    assert not model.commands
    assert sample(5, 65)["requested_w"] == 65
    assert model.commands[0].parameters == dict(circuit="battery", power_w=65, setpoint_k=285, hysteresis_k=4)
    assert sample(6, 65)["rejected"]
    assert sample(7, 65)["requested_w"] == 65
    assert sample(8, 65, rating=65)["confirmed_s"] == 4
    assert len(model.commands) == 2


def test_no_fit_for_legacy_physical_frames(client):
    path = save(client)
    client.post(path+"/start")
    wait(client, path, "sealed")
    payload = dict(name="校准", source=path.split("/")[-1], duration=2, physical={},
                   simulation={}, calibrate_heater=True)
    assert client.post("/twins", json=payload).status_code == 422


def test_recording_clock_and_validation(client, tmp_path):
    from sat_sim.interactive.twin_recording import POSITION, ATTITUDE
    headers = ",".join(["time_s",*POSITION,*ATTITUDE,"thermal.battery_temp_c"])
    rows = [f"{100+i/2},6878137,0,0,1,0,0,0,{33+i}" for i in range(5)]

    def upload(data):
        return client.post("/twins/recordings",json=dict(name="test.csv",text="\n".join([headers,*data])))

    for bad in (rows[:2]+rows[3:],rows[:1]+rows,rows[:-1]+[rows[-1].replace("37","NaN")]):
        assert upload(bad).status_code == 422
    assert client.get("/twins/recordings").json() == []
    rec = upload(rows).json()
    assert upload(rows).json() == rec
    assert rec["frames"] == 5 and not rec["wheel"]
    assert twin.TwinStore(tmp_path).recordings() == [rec]
    path = save(client,recording=rec["id"])
    assert client.post(path+"/start").is_success
    frames = wait(client,path,"sealed")["frames"]
    assert len(frames) == 5
    for i,f in enumerate(frames):
        assert f["source_time_s"] == 100+f["t"] == 100+i/2
        assert f["physical"]["thermal.battery_temp_c"] == 33+i
        assert f["simulation"]["thermal.battery_temp_c"] == 13+i


def test_stream_clock_reorder_gap_and_replay(client):
    from sat_sim.interactive.twin_recording import POSITION, ATTITUDE
    path = save(client,stream=True)
    endpoint = path+"/telemetry"
    client.post(path+"/start")
    wait(client,path,"running")
    def send(seq,t):
        values = dict(zip((*POSITION,*ATTITUDE),(6878137,t,0,(-1)**seq,0,0,0)))
        return client.post(endpoint,json=dict(sequence=seq,time_s=t,values=values))
    assert send(0,101).json()["next_seq"] == 1
    assert send(2,102.2).json()["reordered"] == 1
    assert send(2,102.2).json()["duplicates"] == 1
    assert send(2,102.3).status_code == 409
    assert send(1,103).status_code == 422
    assert client.post(path+"/pause").is_success
    assert client.post(path+"/step").status_code == 409
    assert send(1,101.8).json()["next_seq"] == 3
    assert client.post(path+"/step").is_success
    assert send(3,103).is_success
    assert client.post(path+"/resume").is_success
    result = wait(client,path,"sealed")
    assert len(result["frames"])==5
    assert result["frames"][1]["source_sequences"] == [0,1]
    for r in result["frames"]:
        assert r["physical"][POSITION[1]] == pytest.approx(101+r["t"])
        assert abs(r["physical"][ATTITUDE[0]]) == pytest.approx(1)
    assert [p["sequence"] for p in client.get(endpoint).json()["packets"]] == [0,1,2,3]
