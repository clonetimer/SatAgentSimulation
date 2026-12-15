"""Per-unit losses operate on live samples before native attitude fusion."""
from pathlib import Path

import numpy as np
import pytest
import yaml

from sat_sim.capability_registry import get_adapter_for_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import Telecommand
from sat_sim.interactive.unified_runtime import UnifiedPersistentRuntime
from sat_sim.bsk_engine.unified_native import _config

LEVELS = ["subsystem_adcs", "whole_spacecraft"]
EFFECTS = {"imu": "adcs_imu_unit_loss", "star": "adcs_star_unit_dropout"}


def loss(sensor, unit, start=.5, end=1.):
    return {"effect": EFFECTS[sensor], "id": f"{sensor}-{unit}", "start_s": start,
            "end_s": end, "parameters": {"unit": unit}}


def task(level, *faults, **params):
    path = Path("examples", f"{level}_unified_native_nominal.yaml")
    spec = yaml.safe_load(path.read_text(encoding="utf8"))
    values = spec["parameters"].get("values", spec["parameters"])
    values.update(installed_imus=2, installed_star_trackers=2, gyro_base_noise_std_rad_s=0.,
                  second_imu_gyro_bias_rad_s_x=.04, second_star_tracker_noise_std_arcsec=500.,
                  fusion_imu_units="both", fusion_star_units="both")
    values.update(params)
    spec["target"]["mode"] = "fault"
    spec["simulation"].update(duration_s=2.5, step_s=.1, sample_s=.1)
    spec["modifiers"]["faults"] = list(faults)
    return get_adapter_for_capability(spec["capability_id"]), spec


@pytest.mark.parametrize("level", LEVELS)
def test_numbered_loss_cuts_only_the_failed_measurement_and_restores(level):
    model, spec = task(level, *(loss(sensor, unit, start, end)
                               for sensor in EFFECTS for unit, start, end in [(1, .5, 1.), (2, 1.5, 2.)]))
    assert not [issue for issue in model.validate(spec) if issue.severity == "error"]
    rows = model.run(spec).trace_rows
    assert rows[-1]["time_s"] == 2.5
    for row in rows[1:]:
        t = row["time_s"]
        blocked = 1 if .5 <= t <= 1. else 2 if 1.5 <= t <= 2. else 0
        for kind in EFFECTS:
            prefix = "adcs.sensor_route." + kind + "."
            assert row[prefix + "fault_mask"] == blocked
            assert row[prefix + "used_mask"] == 3 ^ blocked
            assert row[prefix + "enabled_mask"] == 3
            assert row[prefix + "preferred"] == 0
            if blocked:
                assert row[prefix + f"fault_active_{blocked}"]
                assert f"{kind}-{blocked}" in row["event.active_fault_ids"]
        first, second = row["adcs.sensor.raw_gyro_rad_s_x"], row["adcs.imu_2.gyro_rad_s_x"]
        assert second - first == pytest.approx(.04, abs=1e-8)
        expected = second if blocked == 1 else first if blocked == 2 else (first + second) / 2.
        assert row["adcs.sensor.gyro_measured_rad_s_x"] == pytest.approx(expected)
        assert row["adcs.fusion.estimated_omega_BN_B_x"] == pytest.approx(expected)
        assert row["adcs.sensor.imu_sample_valid"] and row["adcs.star_tracker.valid"]
        if blocked:
            key = "adcs.star_tracker_2.q" if blocked == 1 else "adcs.star_tracker.raw_q"
            source = [row[key + str(axis)] for axis in range(4)]
            output = [row["adcs.star_tracker.q" + str(axis)] for axis in range(4)]
            assert abs(np.dot(source, output)) == pytest.approx(1., abs=1e-10)


@pytest.mark.parametrize("level", LEVELS)
def test_all_inputs_unavailable_reaches_the_estimator(level):
    model, spec = task(level, *(loss(kind, unit) for kind in EFFECTS for unit in (1, 2)))
    rows = model.run(spec).trace_rows
    for row in rows[1:]:
        valid = not .5 <= row["time_s"] <= 1.
        for kind in EFFECTS:
            assert row[f"adcs.sensor_route.{kind}.used_mask"] == (3 if valid else 0)
        assert row["adcs.sensor.imu_sample_valid"] == row["adcs.star_tracker.valid"] == valid
        assert row["adcs.fusion.body_rate_valid"] == valid


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("kind", EFFECTS)
@pytest.mark.parametrize("unit", [0, False, 2, 1.25, None])
def test_reject_nonexistent_or_invalid_units(level, kind, unit):
    model, spec = task(level, loss(kind, unit), installed_imus=1, installed_star_trackers=1,
                       fusion_imu_units="first", fusion_star_units="first")
    assert any("装机" in issue.message for issue in model.validate(spec) if issue.severity == "error")
    with pytest.raises(ValueError, match="装机"):
        model.run(spec)


@pytest.mark.parametrize("level", LEVELS)
def test_contract_rejects_zero_tracking_units_and_presents_one_based_selector(level):
    model, spec = task(level, loss("star", 1), installed_star_trackers=0, fusion_star_units="installed")
    assert any("未装机" in issue.message for issue in model.validate(spec))
    catalog = capability_form_schema(model.capability_id)["event_catalog"]["faults"]
    for name in EFFECTS.values():
        event = next(e for e in catalog if e["effect"] == name)
        assert event["default_event"]["parameters"] == {"unit": 1}


@pytest.mark.parametrize("level", LEVELS)
def test_command_preferences_survive_faults_without_reenabling_disabled_spare(level):
    model, spec = task(level, *(loss(kind, 2, .8, 1.6) for kind in EFFECTS))
    runtime = UnifiedPersistentRuntime(_config(spec, model.capability_id, level == "subsystem_adcs"))
    def send(action, unit):
        for kind in EFFECTS:
            runtime.apply_command(Telecommand(
                command_id=f"{kind}-{action}", session_id="test", session_revision=1,
                operation="adcs.sensor.route.set", target="subsystem.adcs",
                actor_id="test", actor_role="operator", execute_at_sim_time_s=.5,
                parameters={"sensor": kind, "unit": unit, "action": action}))
    try:
        runtime.prepare()
        runtime.advance_to(.5)
        send("prefer", 2)
        before = runtime.advance_to(.7)[-1]
        lost = runtime.advance_to(1.)[-1]
        send("disable", 1)
        unavailable = runtime.advance_to(1.5)[-1]
        after = runtime.advance_to(2.)[-1]
        for kind in EFFECTS:
            prefix = f"adcs.sensor_route.{kind}."
            rows = [before, lost, unavailable, after]
            assert [r[prefix + "preferred"] for r in rows] == [2, 2, 2, 2]
            assert [r[prefix + "enabled_mask"] for r in rows] == [3, 3, 2, 2]
            assert [r[prefix + "used_mask"] for r in rows] == [2, 1, 0, 2]
            assert [r[prefix + "fault_mask"] for r in rows] == [0, 2, 2, 0]
    finally:
        runtime.finalize()
