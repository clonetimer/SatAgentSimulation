from __future__ import annotations

from fastapi.testclient import TestClient

from sat_sim.api import create_app


def test_interactive_workbench_assets_are_feature_complete(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
    )
    with TestClient(app) as client:
        index = client.get("/").text
        css = client.get("/assets/styles.css").text
        javascript = client.get("/assets/app.js").text
        catalog = client.get("/interactive/commands/catalog").json()

    assert 'id="interactiveNavButton"' in index
    assert 'id="interactiveView"' in index
    assert 'id="interactiveTelemetryChart"' in index
    assert 'id="interactiveTelemetryObject"' in index
    assert 'id="interactiveCommandTarget"' in index
    assert 'id="interactiveCommandForm"' in index
    assert 'id="interactiveAckList"' in index
    assert '<option value="whole_spacecraft.unified_native.v1" selected>整星（推荐）</option>' in index
    assert '高级：分系统独立调试' in index
    assert 'body[data-active-view="interactive"]' in css
    assert ".interactive-status-strip" in css
    assert "@media (max-width: 760px)" in css
    assert "new WebSocket" in javascript
    assert "sat-auth." in javascript
    assert "/interactive/sessions" in javascript
    assert "targets: ['whole_spacecraft', 'subsystem.adcs', 'subsystem.eps', 'subsystem.comm_data']" in javascript
    assert "telemetryGroups" in javascript
    assert "renderInteractiveCommandTargets" in javascript
    assert "confirm('确认停止当前实时会话并归档？')" in javascript
    assert len(catalog["commands"]) == 15
    assert all(command["parameter_schema"]["additionalProperties"] is False for command in catalog["commands"])



def test_simplified_workbench_v2_entry_exposes_payload_remote_controls(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client:
        alias = client.get("/assets/workbench-v2.htm", follow_redirects=False)
        page = client.get("/assets/workbench-v2.html")
        command_ui = client.get("/assets/live-object-view.js")
        scene_ui = client.get("/assets/live-scenes.js")
        catalog = client.get("/interactive/commands/catalog").json()
        auth_status = client.get("/auth/status").json()

    assert alias.status_code == 307
    assert alias.headers["location"] == "/assets/workbench-v2.html"
    assert page.status_code == 200
    assert "live-object-view.js" in page.text
    assert command_ui.status_code == scene_ui.status_code == 200
    assert "payload.observation.set" in command_ui.text
    assert "payload.data_rate.set" in command_ui.text
    assert "payload.generated_bps" in command_ui.text
    assert "data.cumulative_admitted_bits" in scene_ui.text

    commands = {item["operation"]: item for item in catalog["commands"]}
    assert {"payload.observation.set", "payload.data_rate.set"} <= set(commands)
    assert commands["payload.observation.set"]["target"] == "whole_spacecraft"
    assert commands["payload.observation.set"]["required_role"] == "operator"
    assert commands["payload.observation.set"]["parameter_schema"]["properties"]["enabled"]["type"] == "boolean"
    rate = commands["payload.data_rate.set"]["parameter_schema"]["properties"]["rate_bps"]
    assert rate["minimum"] == 0
    assert rate["maximum"] == 1_000_000_000

    for operation in ("thermal.heater.configure", "thermal.heater.control.set"):
        assert commands[operation]["target"] == "whole_spacecraft"
        assert commands[operation]["required_role"] == "operator"
        assert operation in command_ui.text
    fault_operations = {"adcs.fault.inject", "eps.fault.inject", "comm_data.fault.inject"}
    assert fault_operations <= set(commands)
    assert all(commands[operation]["required_role"] == "fault_operator" for operation in fault_operations)
    assert "fault_operator" in auth_status["auth"]["principal"]["roles"]
    assert "json('/auth/status')" in command_ui.text
    assert "roles.includes('fault_operator')" in command_ui.text
    assert "确认在故障试验工况中注入故障" in command_ui.text
    assert "actor_role:operation.endsWith('.fault.inject')?'fault_operator':'operator'" in command_ui.text


def test_disabled_feature_keeps_realtime_navigation_hidden(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("SAT_SIM_INTERACTIVE_ENABLED", raising=False)
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
    )
    with TestClient(app) as client:
        assert client.get("/interactive/sessions").status_code == 404
        index = client.get("/").text
    assert 'id="interactiveNavButton" class="nav-button hidden"' in index
