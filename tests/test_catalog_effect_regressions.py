from dataclasses import replace
import json
import math

import pytest

from components.fuel_tank.model import initialize_fuel_tank, step_fuel_tank
from components.fuel_tank.schemas import FuelTankConfig
from components.sun_sensor.builder import measure_sun_sensor
from components.sun_sensor.schemas import SunSensorConfig
from sat_sim.form_schema import capability_form_schema


def test_replay_reads_settings_from_archived_module_summary(tmp_path):
    from fastapi.testclient import TestClient
    from sat_sim.api import create_app

    results = tmp_path / "runs" / "example" / "results"
    results.mkdir(parents=True)
    client = TestClient(
        create_app(
            runs_root=results.parent.parent,
            artifacts_root=tmp_path / "artifacts",
            embedded_worker=False,
            auth_mode="disabled",
        )
    )
    route = "/runs/example/telemetry"
    assert client.get(route).json()["runtime_settings"] == {}
    summary = {
        "downlink_configuration": {"packet_size_bits": 320, "frequency_loss": False}
    }
    (results / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    assert client.get(route).json()["runtime_settings"] == {
        "downlink_configuration.packet_size_bits": 320,
        "downlink_configuration.frequency_loss": False,
    }


def test_constant_tank_leak_adds_to_outlet_flow_and_stops_at_empty():
    tank = FuelTankConfig(initial_mass_kg=2.0, leak_rate_kg_s=0.1)
    initial = initialize_fuel_tank(tank)
    partial = step_fuel_tank(initial, tank, 0.05, 10.0)
    assert partial.propellant_mass_kg == pytest.approx(0.5)
    assert step_fuel_tank(partial, tank, 0.0, 10.0).propellant_mass_kg == 0.0


def test_sun_sensor_response_to_boresight_and_field_of_view():
    sensor = SunSensorConfig()
    direction = (0.6, 0.8, 0.0)
    assert measure_sun_sensor(direction, 0.5, sensor).intensity == pytest.approx(0.3)
    outside = measure_sun_sensor(
        direction, 0.5, replace(sensor, fov_rad=math.radians(20))
    )
    assert not outside.valid and outside.intensity == 0.0
    aligned = measure_sun_sensor(direction, 0.5, replace(sensor, n_hat_b=direction))
    assert aligned.valid and aligned.intensity == pytest.approx(0.5)


def test_native_solar_form_selects_native_model_and_static_inputs():
    from sat_sim.execution_planner import plan_task_spec
    from sat_sim.unified_agent import normalize_form_task_spec

    schema = capability_form_schema(
        "component.solar_panel.v1", physics_backend="basilisk_native"
    )
    values = schema["default_form"]["parameters"]["values"]
    assert values["physics_backend"] == "basilisk_native"
    paths = {f["path"] for f in schema["fields"]}
    assert "parameters.values.sun_vector_b" in paths
    assert "parameters.values.sun_vector_profile_b" not in paths
    assert plan_task_spec(normalize_form_task_spec(schema["default_form"])).ok


@pytest.mark.parametrize(
    ("device", "parameter", "value"),
    [
        ("star_tracker", "drift_rate_mrp_s", [0.001, 0.0, 0.0]),
        ("battery", "charge_efficiency", 0.85),
        ("battery", "power_profile_w", [3.0, 6.0]),
    ],
)
def test_native_preflight_rejects_inapplicable_settings(device, parameter, value):
    from sat_sim.capability_registry import get_adapter_for_capability
    from sat_sim.task_models import to_runtime_task_spec
    from sat_sim.unified_agent import normalize_form_task_spec

    cap = f"component.{device}.v1"
    form = capability_form_schema(cap, physics_backend="basilisk_native")[
        "default_form"
    ]
    form["parameters"]["values"][parameter] = value
    runtime = to_runtime_task_spec(normalize_form_task_spec(form))
    assert any(
        i.severity == "error" and i.path.endswith(parameter)
        for i in get_adapter_for_capability(cap).validate(runtime)
    )
