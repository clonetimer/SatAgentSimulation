from pathlib import Path

import pytest
import yaml

from sat_sim.capability_registry import get_adapter_for_capability, get_capability


@pytest.mark.parametrize("example", [
    "subsystem_propulsion_unified_native_nominal",
    "whole_spacecraft_unified_native_propulsion",
])
def test_installed_thruster_force_and_specific_impulse(example):
    spec = yaml.safe_load(Path("examples", example + ".yaml").read_text(encoding="utf8"))
    spec["simulation"].update(duration_s=6., step_s=.1, sample_s=.1)
    params = spec["parameters"].get("values", spec["parameters"])
    params.update(propulsion_thrust_n=1., propulsion_isp_s=200.,
                  pulse_schedule=[[1., 1., 0.], [3., 0., 1.]])
    if example.startswith("whole"):
        params.update(initial_soc=.9, propulsion_min_burn_soc=.05)
    contract = get_capability(spec["capability_id"]).data
    adapter = get_adapter_for_capability(spec["capability_id"])

    def run():
        assert not [i for i in adapter.validate(spec, contract) if i.severity == "error"]
        return adapter.run(spec, contract).trace_rows

    baseline = run()
    params["propulsion_thruster_1_thrust_n"] = 2.
    doubled = run()
    params["propulsion_thruster_1_isp_s"] = 400.
    efficient = run()
    for rows, second_force in ((baseline, 1.), (doubled, 2.), (efficient, 2.)):
        assert rows[14]["propulsion.thrust_force_n_0"] == pytest.approx(1.)
        assert rows[14]["propulsion.thrust_force_n_1"] == 0.
        assert rows[34]["propulsion.thrust_force_n_0"] == 0.
        assert rows[34]["propulsion.thrust_force_n_1"] == pytest.approx(second_force)

    def fuel_used(rows):
        return rows[28]["propulsion.fuel_mass_kg"] - rows[46]["propulsion.fuel_mass_kg"]

    assert fuel_used(doubled) > 0
    assert fuel_used(efficient) == pytest.approx(fuel_used(doubled) / 2)

@pytest.mark.parametrize(("minimum_width", "peak_force"), [(0.05, 1.), (1., 0.)])
def test_subsystem_minimum_pulse_width_changes_recorded_thrust(minimum_width, peak_force):
    from sat_sim.adapters.subsystem_propulsion_unified_native import propulsion_config
    from subsystems.propulsion.runner import run_propulsion_basilisk_scenario

    config = propulsion_config({
        "parameters": {"values": {"propulsion_min_pulse_s": minimum_width, "burn_on_time_s": .5}},
        "simulation": {"duration_s": 3., "step_s": .1},
    })
    _, rows = run_propulsion_basilisk_scenario(native_config=config)
    assert max(row.thrust_force_n for row in rows) == pytest.approx(peak_force)


def test_native_valve_cancels_short_pulse_and_keeps_a_retriggered_valve_open():
    from sat_sim.adapters.subsystem_propulsion_unified_native import propulsion_config
    from subsystems.propulsion.runner import run_propulsion_basilisk_scenario

    config = propulsion_config({
        "parameters": {"values": {
            "propulsion_thruster_0_valve_open_delay_s": .15,
            "propulsion_thruster_0_valve_close_delay_s": .25,
            "propulsion_thruster_1_valve_open_delay_s": .4,
            "pulse_schedule": [[.2, .2, .2], [.6, .2, 0.]],
        }},
        "simulation": {"duration_s": 1.5, "step_s": .05},
    })
    _, _, context = run_propulsion_basilisk_scenario(native_config=config, return_context=True)
    first = context.recorders["thruster_0"]
    by_time = {round(int(time_ns) / 1e9, 2): thrust for time_ns, thrust in zip(first.times(), first.thrustForce)}
    assert by_time[.3] == 0.
    assert [by_time[t] for t in (.55, .65, .7, .8, .95, 1.)] == pytest.approx([1.] * 6)
    assert by_time[1.15] == 0.
    assert max(context.recorders["thruster_1"].thrustForce) == 0.


def test_native_feed_preserves_tank_reserve_during_thrust_and_cutoff_ramp():
    from sat_sim.adapters.subsystem_propulsion_unified_native import propulsion_config
    from subsystems.propulsion.runner import run_propulsion_basilisk_scenario

    config = propulsion_config({
        "parameters": {"values": {
            "initial_propellant_kg": .1, "tank_unusable_residual_kg": .0995,
            "propulsion_thruster_0_thrust_fall_time_s": .2,
            "propulsion_thruster_1_thrust_n": 2.,
            "pulse_schedule": [[.2, 1., 0.], [1.6, 0., .4]],
        }},
        "simulation": {"duration_s": 2.4, "step_s": .05},
    })
    _, rows, context = run_propulsion_basilisk_scenario(native_config=config, return_context=True)
    assert rows[-1].fuel_mass_kg == pytest.approx(.0995, abs=1e-10)
    assert min(row.fuel_mass_kg for row in rows) >= .0995 - 1e-10
    assert max(row.thrust_force_n for row in rows) == pytest.approx(1.)
    assert all(row.thrust_force_n == 0. for row in rows if row.time_s >= 1.3)
    assert max(context.recorders["thruster_1"].thrustForce) == 0.
