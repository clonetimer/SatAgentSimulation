"""Installed drive faults must reach the physical actuator and the vehicle."""
from copy import deepcopy
from functools import lru_cache

import pytest

from sat_sim.bsk_engine.installed_drives import CMG_EFFECTS, DRIVE_EFFECTS
from sat_sim.capability_registry import get_adapter_for_capability
from sat_sim.execution_planner import plan_task_spec
from sat_sim.form_schema import capability_form_schema
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec

ADCS = "subsystem.adcs_unified_native.v1"
WHOLE = "whole_spacecraft.unified_native.v1"


def drive_task(cap, primary, effect=None, unit=2):
    schema = capability_form_schema(cap)
    form = deepcopy(schema["default_form"])
    form["simulation"].update(duration_s=4., sample_s=.5, step_s=.1, solver={"step_s": .1})
    form["parameters"]["values"]["active_attitude_actuator"] = primary
    if effect:
        kind = DRIVE_EFFECTS[effect]
        form["model"]["target"]["mode"] = kind
        e = next(x["default_event"] for x in schema["event_catalog"][kind+"s"] if x["effect"] == effect)
        form["events"][kind+"s"] = [dict(e, start_s=1., end_s=2., parameters={**e["parameters"], "unit": unit})]
    return normalize_form_task_spec(form)


@lru_cache(None)
def run(cap, primary, effect=None):
    task = drive_task(cap, primary, effect)
    plan = plan_task_spec(task)
    assert plan.ok, plan
    return get_adapter_for_capability(cap).run(to_runtime_task_spec(task)).trace_rows


@pytest.mark.parametrize("cap", [ADCS, WHOLE])
@pytest.mark.parametrize("effect,kind", DRIVE_EFFECTS.items())
def test_installed_drive_propagation(cap, effect, kind):
    cmg = effect in CMG_EFFECTS
    primary = "cmg_pyramid" if cmg else "magnetic_bars"
    prefix = "adcs.cmg." if cmg else "adcs.magnetic_bars."
    output = prefix + ("gimbal_rate_rad_s_1" if cmg else "dipole_am2_y")
    limit = prefix + ("drive_limit_rad_s_" if cmg else "drive_limit_am2_")
    ratio = 0. if effect in ("adcs_cmg_gimbal_stuck", "adcs_mtb_coil_open") else .3
    base = run(cap, primary)
    rows = run(cap, primary, effect)
    assert len(base) == len(rows) == 9
    for row, ref in zip(rows, base):
        active = 1. <= row["time_s"] <= 2.
        assert bool(row[f"event.active_{kind}_ids"]) == active
        assert row[prefix + kind + "_active_1"] == active
        assert not row[prefix + kind + "_active_0"]
        assert row[limit+"0"] == ref[limit+"0"]
        assert row[limit+"1"] == pytest.approx(ref[limit+"1"] * (ratio if active else 1.))
        if active and not ratio:
            assert row[output] == 0
    assert rows[1][output] == base[1][output] != 0
    assert rows[5][output] != 0
    if not ratio or not cmg:
        assert rows[-1]["adcs.pointing_error_deg"] != base[-1]["adcs.pointing_error_deg"]


@pytest.mark.parametrize("primary,unit", [("wheels", 2), ("magnetic_bars", 4)])
def test_reject_uninstalled_bar(primary, unit):
    assert not plan_task_spec(drive_task(WHOLE, primary, "adcs_mtb_coil_open", unit)).ok
