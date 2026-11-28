"""Realtime ticks must keep the same component state and profile ordering as offline runs."""
import pytest

from sat_sim.interactive.sampled_component_runtime import SAMPLED_ADAPTERS, SampledComponentRuntime


@pytest.mark.parametrize("capability_id", sorted(SAMPLED_ADAPTERS))
@pytest.mark.parametrize("continuous", [False, True])
def test_component_ticks_match_offline_rows(capability_id, continuous):
    params = {
        "component.battery.v1": {"capacity_wh": 160, "initial_soc": 0.6},
        "component.solar_panel.v1": {"max_power_w": 100},
        "component.data_queue.v1": {"generated_profile_bps": [400, 800, 200]},
    }.get(capability_id, {})
    runtime = SampledComponentRuntime(capability_id, {}, params, 2, 0.25, continuous)
    expected = runtime.adapter.run(runtime.spec).trace_rows
    runtime.prepare()
    try:
        rows = []
        for end_time in (0.5, 1.0, 1.5, 2.0):
            runtime.advance_to(end_time)
            rows.extend(runtime.read_delta())
            assert not runtime.read_delta()
        assert tuple(rows) == expected
        if continuous:
            assert runtime.advance_to(2.5)[-1]["time_s"] == 2.5
        else:
            with pytest.raises(ValueError):
                runtime.advance_to(2.5)
    finally:
        runtime.abort()
