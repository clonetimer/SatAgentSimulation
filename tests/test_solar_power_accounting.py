"""The same panel loss must only enter the conversion to electrical watts once."""

import math
from dataclasses import replace

import pytest

from components.fault_spec import FaultSpec
from components.solar_panel.builder import (
    apply_solar_panel_config_faults,
    build_nominal_solar_panel_config,
    compute_solar_power,
)
from components.solar_panel.faults import SolarPanelFaultType
from sat_sim.adapters.component_solar_panel import SolarPanelAdapter
from sat_sim.adapters.subsystem_eps_basic import EpsBasicAdapter
from subsystems.eps.builder import apply_eps_config_faults, build_nominal_eps_config, eps_config_to_basilisk_config


def _run(adapter, loss_pct, damage, light, cosine, fault=0.0):
    eps = isinstance(adapter, EpsBasicAdapter)
    level = "subsystem" if eps else "component"
    parameters = (
        {"battery_capacity_wh": 120, "initial_soc": 0.65, "solar_array_efficiency": 0.3,
         "solar_array_max_power_w": 100, "pdu_efficiency": 0.97}
        if eps else {"efficiency": 0.3, "max_power_w": 100}
    )
    spec = {
        "capability_id": adapter.capability_id, "task_type": level,
        "target": {"level": level, "name": "eps" if eps else "solar_panel",
                   "mode": "degradation" if damage or loss_pct else "fault" if fault else "nominal"},
        "simulation": {"duration_s": 3, "sample_s": 1},
        "parameters": {**parameters, "shadow_profile": [light],
                       "sun_vector_b": [cosine, math.sqrt(1 - cosine**2), 0.0]},
    }
    if damage or loss_pct:
        spec["degradations"] = {"eps": {"solar_panel": {
            "efficiency_loss_pct": loss_pct, "radiation_damage_factor": damage,
        }}}
    if fault:
        spec["faults"] = [{"fault_type": "solar_panel_failure", "target_type": "solar_panel",
                           "magnitude": fault, "onset_time_s": 0, "duration_s": 10}]
    assert not adapter.validate(spec)
    return adapter.run(spec).trace_rows


@pytest.mark.parametrize("loss_pct,damage,light,cosine,fault,ratio,watts", [
    (0, 0, 1, 1, 0, 1, 30),
    (20, 0, 1, 1, 0, 0.8, 24),
    (0, 0.2, 1, 1, 0, 0.8, 24),
    (20, 0.2, 1, 1, 0, 0.64, 19.2),
    (20, 0.2, 0.5, 0.5, 0, 0.64, 4.8),
    (20, 0.2, 0, 1, 0, 0.64, 0),
    (20, 0.2, 1, -1, 0, 0.64, 0),
    (100, 0, 1, 1, 0, 0, 0),
    (0, 1, 1, 1, 0, 0, 0),
    (0, 0, 1, 1, 0.2, 0.8, 24),
    (20, 0.2, 1, 1, 0.25, 0.48, 14.4),
])
def test_panel_and_bus_match_same_illumination_reference(loss_pct, damage, light, cosine, fault, ratio, watts):
    args = (loss_pct, damage, light, cosine, fault)
    panel = _run(SolarPanelAdapter(), *args)
    eps = _run(EpsBasicAdapter(), *args)
    assert len(panel) == len(eps) == 4
    for unit, grid in zip(panel, eps):
        assert unit["eps.solar.max_power_w"] == pytest.approx(100 * (1 - damage))
        assert unit["eps.solar.efficiency"] == pytest.approx(0.3 * (1 - loss_pct / 100))
        assert unit["eps.solar.array_power_w"] == pytest.approx(watts)
        assert grid["eps.solar.generated_power_w"] == pytest.approx(watts)
        assert grid["eps.solar.effective_power_ratio"] == pytest.approx(ratio)
        assert grid["eps.battery.net_power_w"] + grid["eps.loads.served_power_w"] == pytest.approx(watts * 0.97)


@pytest.mark.parametrize("kind", list(SolarPanelFaultType))
@pytest.mark.parametrize("magnitude", [0, 0.2, 1])
def test_partial_panel_fault_in_builders_and_native_power_bridge(kind, magnitude):
    spec = FaultSpec(fault_type=kind, onset_time_s=0, duration_s=-1, magnitude=magnitude)
    nominal = build_nominal_solar_panel_config(max_power_w=100, efficiency=0.3)
    direct = build_nominal_solar_panel_config(max_power_w=100, efficiency=0.3, fault_specs=[spec])
    compatibility = apply_solar_panel_config_faults(nominal, [spec])
    eps = apply_eps_config_faults(replace(build_nominal_eps_config(), solar_panel=nominal), [spec])
    assert direct == compatibility == eps.solar_panel
    normal = (1, 0, 0)
    assert compute_solar_power(direct, normal, normal, 1) == pytest.approx(30 * (1 - magnitude))
    assert eps_config_to_basilisk_config(eps).solar_power_w == pytest.approx(30 * (1 - magnitude))
