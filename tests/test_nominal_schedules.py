from pathlib import Path

import pytest
import yaml

from sat_sim.capability_registry import get_adapter_for_capability, get_capability
from sat_sim.nominal_schedule import schedule_rows


@pytest.mark.parametrize("rows", [
    [[1, 1, 0], [1.5, .1, 0]],
    [[.15, 0, 1]],
    [[1, 0, 0]],
    [[1, 1]],
    [[9, 0, 2]],
])
def test_invalid_pulses_are_rejected(rows):
    with pytest.raises(ValueError):
        schedule_rows({"pulse_schedule": rows}, "pulse_schedule", 10, .1)


def test_integrated_timeline_preserves_concurrent_pulses_and_skips_safe_burn():
    spec = yaml.safe_load(Path("examples/whole_spacecraft_unified_native_propulsion.yaml").read_text(encoding="utf8"))
    spec["simulation"].update(duration_s=7., step_s=.1, sample_s=.1)
    spec["parameters"]["values"].update(
        pulse_schedule=[[1., 1.5, 0.], [2., 0., .5], [5., .5, .5]],
        mission_schedule=[[1, 1], [3, 2], [4, 3]],
        initial_soc=.9, propulsion_min_burn_soc=.05,
    )
    capability = spec["capability_id"]
    adapter = get_adapter_for_capability(capability)
    contract = get_capability(capability).data
    assert not [issue for issue in adapter.validate(spec, contract) if issue.severity == "error"]
    rows = adapter.run(spec, contract).trace_rows
    for index, mode, firing in [(12, 1, (True, False)), (22, 1, (True, True)),
                                (32, 2, (False, False)), (52, 3, (False, False))]:
        assert rows[index]["mission.mode_code"] == mode
        assert tuple(rows[index][f"propulsion.thrust_force_n_{unit}"] > 0 for unit in range(2)) == firing
