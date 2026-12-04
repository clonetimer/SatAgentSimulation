import json
import math

import pytest

from sat_sim.orbit.medium import EARTH_MU_M3_S2, EARTH_RADIUS_M
from sat_sim.orbit.transfer import run_transfer


@pytest.mark.parametrize("initial,target", [(500_000, 900_000), (900_000, 500_000)])
def test_hohmann_two_signed_impulses_then_achieves_circular_target(initial, target):
    result = run_transfer("hohmann", initial, target)
    plan, frames, arrival = result["plan"], result["frames"], result["arrival"]
    r1, r2 = EARTH_RADIUS_M + initial, EARTH_RADIUS_M + target
    mu = EARTH_MU_M3_S2
    a = (r1 + r2) / 2
    assert plan["flight_time_s"] == pytest.approx(math.pi * math.sqrt(a**3 / mu))
    dv1 = math.sqrt(mu * (2/r1 - 1/a)) - math.sqrt(mu/r1)
    dv2 = math.sqrt(mu/r2) - math.sqrt(mu * (2/r2 - 1/a))
    assert plan["burns"][0]["delta_v_m_s"] == pytest.approx([0., dv1, 0.])
    assert plan["burns"][1]["delta_v_m_s"] == pytest.approx([0., -dv2, 0.])
    assert plan["total_delta_v_m_s"] == pytest.approx(abs(dv1) + abs(dv2))
    assert arrival["position_error_m"] < .02
    assert arrival["velocity_error_m_s"] < 1e-4

    assert all(later["time_s"] > earlier["time_s"] for earlier, later in zip(frames, frames[1:]))
    assert [frame["sequence"] for frame in frames] == list(range(len(frames)))
    burns = [frame for frame in frames if frame["values"]["transfer.burn_index"]]
    assert [frame["time_s"] for frame in burns] == [0., plan["flight_time_s"]]
    assert burns[-1]["values"]["orbit.position_m_x"] == pytest.approx(arrival["position_m"][0])
    assert burns[-1]["values"]["orbit.velocity_m_s_y"] == pytest.approx(arrival["velocity_m_s"][1])
    coast = frames[-1]["values"]
    assert coast["transfer.burn_index"] == 0
    assert coast["orbit.semi_major_axis_m"] == pytest.approx(r2, abs=.05)
    assert coast["orbit.eccentricity"] < 1e-8


def test_hohmann_equal_radii_have_zero_impulses():
    result = run_transfer("hohmann", 500_000, 500_000)
    assert result["plan"]["total_delta_v_m_s"] == 0
    assert result["arrival"]["position_error_m"] < .02


def test_lambert_targets_the_moving_body_and_applies_the_planned_arrival_impulse():
    pytest.importorskip("Basilisk")
    result = run_transfer("lambert", 500_000, 900_000, 2000., 10.)
    json.dumps(result, allow_nan=False)
    plan, arrival = result["plan"], result["arrival"]
    radius = EARTH_RADIUS_M + 900_000
    angle = math.radians(10) + 2000 * math.sqrt(EARTH_MU_M3_S2 / radius**3)
    target = [radius * math.cos(angle), radius * math.sin(angle), 0.]
    assert plan["target_position_m"] == pytest.approx(target)
    assert arrival["position_error_m"] == pytest.approx(math.dist(arrival["position_m"], target))
    assert arrival["position_error_m"] < .02
    assert arrival["velocity_error_m_s"] < 1e-4
    assert arrival["velocity_m_s"] == pytest.approx([
        value + impulse for value, impulse in zip(arrival["velocity_before_burn_m_s"],
                                                  plan["burns"][1]["delta_v_m_s"], strict=True)
    ])
    assert 0 < arrival["minimum_transfer_altitude_m"] < 500_000
    assert result["frames"][-1]["time_s"] > arrival["time_s"]


def test_transfer_rejects_a_lambert_arc_intersecting_earth_despite_positive_endpoint_altitudes():
    pytest.importorskip("Basilisk")
    with pytest.raises(ValueError, match="与地球参考面相交"):
        run_transfer("lambert", 500_000, 500_000, 600., 52.)


@pytest.mark.parametrize("method,initial,target,duration", [
    ("invalid", 500000, 900000, None),
    ("hohmann", 0, 900000, None),
    ("hohmann", 500000, float("inf"), None),
    ("hohmann", 500000, 900000, -1),
    ("lambert", 500000, 900000, None),
])
def test_transfer_rejects_invalid_inputs(method, initial, target, duration):
    with pytest.raises(ValueError):
        run_transfer(method, initial, target, duration)
