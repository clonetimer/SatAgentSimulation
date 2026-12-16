"""The feed uses physical pressure only. Sensor readout is a separate channel."""
import pytest

from sat_sim.adapters.component_source_native_misc import FuelTankAdapter
from sat_sim.interactive.sampled_component_runtime import SampledComponentRuntime


TANK = "propulsion.fuel_tank."
MASS = TANK + "propellant_mass_kg"
PRESSURE = TANK + "true_pressure_pa"
READING = TANK + "pressure_pa"
FLOW = TANK + "supplied_mass_flow_kg_s"
SUPPLIED = TANK + "cumulative_supplied_mass_kg"
LEAKED = TANK + "cumulative_leaked_mass_kg"


def _spec(sample=1.0):
    return {
        "task_type": "component", "capability_id": FuelTankAdapter.capability_id,
        "target": {"name": "fuel_tank", "level": "component", "mode": "degradation"},
        "simulation": {"duration_s": 12.0, "sample_s": sample},
        "parameters": {"mass_flow_kg_s": 0.01, "initial_mass_kg": 2.0, "capacity_kg": 3.0},
        "modifiers": {"degradations": [{
            "id": "decay", "effect": "pressure_decay", "start_s": 4.0, "end_s": 10.0,
            "parameters": {"loss_fraction": 0.36},
        }]},
    }


def _nominal_pressure(mass):
    return 150000 + (2500000 - 150000) * mass / 3


def test_tank_declining_supply_and_pressure_instrument_are_independent():
    spec = _spec()
    adapter = FuelTankAdapter()
    original = adapter.run({**spec, "modifiers": {}}).trace_rows
    decay_only = adapter.run(spec).trace_rows
    spec["modifiers"]["faults"] = [{
        "id": "sensor", "effect": "pressure_sensor_fault", "start_s": 5.0, "end_s": 8.0,
        "parameters": {"reading_ratio": 0.5},
    }]
    rows = adapter.run(spec).trace_rows
    for t, row in enumerate(rows):
        assert row[PRESSURE] == decay_only[t][PRESSURE]
        assert row[FLOW] == decay_only[t][FLOW]
        assert row[MASS] == decay_only[t][MASS]
        assert row[READING] == row[PRESSURE] * (0.5 if 5 <= t < 8 else 1)
        assert row[TANK + "commanded_mass_flow_kg_s"] == 0.01
        assert row[SUPPLIED] + row[LEAKED] + row[MASS] == pytest.approx(2.0)
        if 4 <= t <= 10:
            assert row["event.active_degradation_ids"] == ["decay"]
            assert row[PRESSURE] == pytest.approx(_nominal_pressure(row[MASS]) * 0.64)
            assert row[FLOW] == pytest.approx(0.008)
        else:
            assert not row["event.active_degradation_ids"]
            assert row[PRESSURE] == pytest.approx(_nominal_pressure(row[MASS]))
            assert row[FLOW] == original[t][FLOW]
    # The last visible degradation frame does not add another second of loss.
    assert rows[12][MASS] == pytest.approx(original[12][MASS] + 0.012)
    assert rows[12][PRESSURE] > original[12][PRESSURE]


@pytest.mark.parametrize("sample", [1, 0.5, 0.25, 0.1])
def test_subsample_ramp_saturation_and_recovery_preserve_integrated_mass(sample):
    spec = _spec(sample)
    spec["modifiers"]["degradations"][0].update(
        start_s=2.05, end_s=8.15, parameters={"rate_per_s": 0.2, "max_fraction": 0.75},
    )
    spec["modifiers"]["faults"] = [{
        "id": "leak", "effect": "leak", "start_s": 3.12, "end_s": 4.87,
        "parameters": {"leak_rate_kg_s": 0.003},
    }]
    rows = FuelTankAdapter().run(spec).trace_rows
    ramp = 2 / (3 * 0.2) * (1 - 0.25 ** 1.5)
    expected = 0.01 * (2.05 + ramp + (8.15 - 2.05 - 3.75) * 0.5 + (12 - 8.15))
    assert rows[-1][SUPPLIED] == pytest.approx(expected, abs=1e-11)
    assert rows[-1][LEAKED] == pytest.approx(0.003 * 1.75)
    assert rows[-1][MASS] == pytest.approx(2 - expected - 0.003 * 1.75)
    live = SampledComponentRuntime(FuelTankAdapter.capability_id, spec, spec["parameters"], 12, sample, False)
    live.prepare()
    streamed = [row for stop in (3, 8, 12) for row in live.advance_to(stop)]
    live.finalize()
    for row, reference in zip(streamed, rows, strict=True):
        for field in ("time_s", FLOW, MASS, PRESSURE, READING, SUPPLIED, LEAKED, "event.active_degradation_ids"):
            assert row[field] == reference[field]


def test_tank_cannot_supply_from_reserve_or_without_pressure():
    spec = _spec()
    spec["modifiers"]["degradations"][0].update(start_s=0, end_s=2, parameters={"loss_fraction": 1.0})
    spec["parameters"].update(initial_mass_kg=0.15, unusable_residual_kg=0.115)
    rows = FuelTankAdapter().run(spec).trace_rows
    assert rows[2][MASS] == 0.15
    assert rows[2][PRESSURE] == rows[2][FLOW] == 0.0
    assert rows[3][FLOW] == 0.01
    assert rows[-1][SUPPLIED] == pytest.approx(0.035)
    assert rows[-1][MASS] == pytest.approx(0.115)
    assert rows[-1][FLOW] == 0.0
