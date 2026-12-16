"""Regression cases from the energy/thermal audit, including sub-frame events."""
from __future__ import annotations
from copy import deepcopy

import pytest

from sat_sim.adapters.component_source_native_misc import (
    HeaterAdapter, PduAdapter, PowerSinkAdapter, RadiatorAdapter, ThermalNodeAdapter,
)
from sat_sim.adapters.subsystem_thermal_basic_lumped import ThermalBasicLumpedAdapter
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import InteractiveSessionSpec
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec


def _spec(model, *, sample=1., duration=10., step=1., faults=(), degradations=(), **parameters):
    level = model.capability_id.split(".")[0]
    return {
        "task_type": level, "capability_id": model.capability_id,
        "target": {"level": level, "name": model.target_name,
                   "mode": "fault" if faults else "degradation" if degradations else "nominal"},
        "simulation": {"sample_s": sample, "duration_s": duration, "solver": {"step_s": step}},
        "parameters": parameters,
        "modifiers": {"faults": list(faults), "degradations": list(degradations)},
    }


def _event(name, start, duration, **params):
    return {"modifier_type": name, "start_s": start, "duration_s": duration, "parameters": params}


@pytest.mark.parametrize("model", [
    PowerSinkAdapter(), PduAdapter(), ThermalNodeAdapter(), HeaterAdapter(),
    RadiatorAdapter(), ThermalBasicLumpedAdapter(),
])
@pytest.mark.parametrize("duration,sample,expected", [
    (10., 3., [0., 3., 6., 9., 10.]), (.3, .1, [0., .1, .2, .3]), (.2, 1., [0., .2]),
])
def test_final_sample_truncates_to_the_requested_stop(model, duration, sample, expected):
    rows = model.run(_spec(model, sample=sample, duration=duration)).trace_rows
    assert [r["time_s"] for r in rows] == expected
    assert [r["sample_index"] for r in rows] == list(range(len(expected)))


def test_interruption_clock_and_integral_independent_of_sample_rate():
    model = PowerSinkAdapter()
    for sample in (1., .5, .25, 2., 3.):
        result = model.run(_spec(model, sample=sample, base_w=10., faults=[_event("intermittent_load", 1., 4.)]))
        rows = {r["time_s"]: r for r in result.trace_rows}
        if 2. in rows:
            assert rows[2.]["eps.power_sink.demand_w"] == 10.
        assert rows[10.]["eps.power_sink.energy_wh"] == pytest.approx(80. / 3600.)
        assert result.summary["qoi"]["eps.power_sink.mean_demand_w"] == pytest.approx(8.)


def test_load_switching_phase_and_startup_overlap():
    model = PowerSinkAdapter()
    catalog = capability_form_schema(model.capability_id)["event_catalog"]["faults"]
    form = next(e for e in catalog if e["effect"] == "intermittent_load")
    assert form["default_event"]["parameters"] == {"period_s": 2., "duty_cycle": .5, "phase_s": 0.}
    fault = _event("intermittent_load", 0., 2., period_s=1., duty_cycle=.25, phase_s=.25)
    spec = _spec(model, duration=2., sample=2., faults=[fault], startup_duration_s=.8, startup_power_w=20.)
    assert not model.validate(spec)
    rows = model.run(spec).trace_rows
    # Open during 0.75 to 1 s and 1.75 to 2 s.
    assert rows[0]["eps.power_sink.demand_w"] == 20.
    assert rows[-1]["eps.power_sink.energy_wh"] == pytest.approx((20. + 10.) * .75 / 3600.)
    for key, invalid in (("period_s", 0.), ("duty_cycle", 1.1), ("phase_s", -1.)):
        bad = _spec(model, faults=[_event("intermittent_load", 1., 4., **{key: invalid})])
        assert any(issue.severity == "error" for issue in model.validate(bad))


@pytest.mark.parametrize("effect", ["thermal_resistance_growth", "heat_capacity_drift"])
def test_node_degradation_observable_at_both_endpoints_but_integrated_only_inside(effect):
    model = ThermalNodeAdapter()
    run = model.run(_spec(model, degradations=[_event(effect, 1., 1., loss_fraction=.2)]))
    rows = run.trace_rows
    assert [r["label.degradation_active"] for r in rows[:4]] == [False, True, True, False]
    temperature = [r["thermal.node.temp_k"] for r in rows]
    assert temperature[1] == pytest.approx(301.)
    assert temperature[2] != pytest.approx(301.9)
    assert temperature[3] == pytest.approx(temperature[2] + (310. - temperature[2]) / 10.)


@pytest.mark.parametrize("sample", [.25, .75, 1., 3., 10.])
def test_changing_sampling_does_not_split_the_solver_step(sample):
    model = ThermalNodeAdapter()
    result = model.run(_spec(model, sample=sample, step=.4))
    assert result.trace_rows[-1]["thermal.node.temp_k"] == pytest.approx(310. - 10. * .96 ** 25)


def test_live_command_starts_at_the_last_read_even_inside_solver_step():
    model = ThermalNodeAdapter()
    spec = _spec(model, step=2., sample=.5)
    injected = []
    spec["_sampled_live_faults"] = {"raw": injected}
    samples = model.iter_samples(spec, 1, [0., .5, 1.])
    assert next(samples)["thermal.node.temp_k"] == 300.
    assert next(samples)["thermal.node.temp_k"] == pytest.approx(300.5)
    injected.append(_event("thermal_runaway", .5, 1., severity=.5))
    assert next(samples)["thermal.node.temp_k"] == pytest.approx(300.5 + .05 * (330. - 300.5))


def test_lumped_model_observes_timed_degradation_and_restores_configured_factor():
    model = ThermalBasicLumpedAdapter()
    spec = _spec(model, duration=4., radiator_degradation_factor=.9,
                 degradations=[_event("radiator_degradation_factor", 1., 1., factor=.4)])
    assert not model.validate(spec)
    rows = model.run(spec).trace_rows
    assert [row["thermal.radiator.degradation_factor"] for row in rows] == [.9, .4, .4, .9, .9]
    # The end-frame indication is inclusive. Radiator energy for [2,3) uses
    # the restored .9 setting at the temperature achieved at the 2 s boundary.
    joules = [r["thermal.radiator.energy_wh"] * 3600. for r in rows]
    assert joules[2] - joules[1] == pytest.approx(rows[1]["thermal.radiator.rejected_heat_w"])
    assert joules[3] - joules[2] == pytest.approx(rows[2]["thermal.radiator.rejected_heat_w"] * .9 / .4)


def test_lumped_model_splits_short_failures_eclipses_and_partial_last_step():
    model = ThermalBasicLumpedAdapter()
    def run(sample):
        return model.run(_spec(
            model, sample=sample, duration=10., step=.4,
            heater_power_w=20., heater_setpoint_c=30., eclipse_start_s=2.13, eclipse_duration_s=.28,
            faults=[_event("heating_or_rejection_failure", .2, .35)],
            degradations=[_event("radiator_degradation_factor", 4.25, .25, factor=.3)],
        ))
    coarse = run(3.)
    fine = run(.25)
    assert coarse.summary["qoi.thermal.heater_energy_wh"] == pytest.approx(20. * 9.65 / 3600.)
    for field in ["thermal.node.bus_temp_c", "thermal.node.battery_temp_c",
                  "thermal.heater.energy_wh", "thermal.radiator.energy_wh"]:
        for row in coarse.trace_rows:
            assert row[field] == pytest.approx(fine.trace_rows[int(row["time_s"] * 4)][field], abs=1e-11)
    assert coarse.summary["qoi.thermal.radiator_energy_wh"] == coarse.trace_rows[-1]["thermal.radiator.energy_wh"]


def test_pdu_remembers_an_unobserved_trip_and_waits_for_branch_recovery():
    model = PduAdapter()
    for sample in (1., .25):
        rows = model.run(_spec(
            model, sample=sample, step=3., duration=2., loads_w={"comm": 10.},
            pdu_restore_delay_s=.75, faults=[_event("channel_trip", .2, .3, branch="comm")],
        )).trace_rows
        assert not rows[int(1 / sample)]["eps.pdu.comm_enabled"]
        assert rows[-1]["eps.pdu.comm_enabled"]
        if sample == .25:
            assert rows[5]["eps.pdu.comm_enabled"]


def test_heater_hysteresis_remembers_subsample_switching():
    model = HeaterAdapter()
    for sample in (1., .1):
        rows = model.run(_spec(model, sample=sample, duration=1., initial_heater_on=True, node_temp_k=285.,
                               faults=[_event("stuck_off", .2, .3)])).trace_rows
        assert rows[0]["thermal.heater.heater_on"]
        assert not rows[-1]["thermal.heater.heater_on"]


@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("model,kind,effect,fields", [
    (ThermalBasicLumpedAdapter(), "degradation", "radiator_degradation_factor",
     ("thermal.radiator.degradation_factor", "thermal.radiator.energy_wh",
      "thermal.node.bus_temp_c", "event.active_degradation_ids")),
    (PowerSinkAdapter(), "fault", "intermittent_load", ("eps.power_sink.demand_w", "eps.power_sink.energy_wh")),
])
def test_form_to_runtime_agrees_with_offline_sample_clock(model, kind, effect, fields, continuous):
    schema = capability_form_schema(model.capability_id)
    form = deepcopy(schema["default_form"])
    form["simulation"].update(duration_s=10., sample_s=1., step_s=.2, solver={"step_s": .2})
    form["model"]["target"]["mode"] = kind
    event = next(e["default_event"] for e in schema["event_catalog"][kind + "s"] if e["effect"] == effect)
    form["events"][kind + "s"] = [dict(event, start_s=1., end_s=5.)]
    task = normalize_form_task_spec(form)
    spec = to_runtime_task_spec(task)
    assert not [issue for issue in model.validate(spec) if issue.severity == "error"]
    offline = model.run(spec).trace_rows
    runtime, _ = build_persistent_runtime(InteractiveSessionSpec(
        session_id="thermal_clock", capability_id=model.capability_id, task_spec=task,
        continuous=continuous, quantum_s=1.,
    ), supervised=False)
    runtime.prepare()
    try:
        live = [row for t in range(1, 11) for row in runtime.advance_to(t)]
        for a, b in zip(offline, live, strict=True):
            for field in ("time_s", *fields):
                assert a[field] == b[field]
            if kind == "degradation":
                assert a["event.active_degradation_ids"] == ([event["id"]] if 1. <= a["time_s"] <= 5. else [])
            else:
                assert (a["eps.power_sink.demand_w"] == 0.) == (a["time_s"] in [1., 3.])
    finally:
        runtime.abort()
