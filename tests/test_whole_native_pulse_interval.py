"""Check actual native force, fuel withdrawal and orbit against a coast and an independent ODE."""

import numpy as np
import pytest
from scipy.integrate import solve_ivp

from sat_sim.bsk_engine.unified_native import (
    UnifiedNativeRuntime,
    UnifiedRuntimeConfig,
    WHOLE_UNIFIED_CAPABILITY_ID,
)

values = dict(
    propulsion_enabled=True,
    orbit_radius_m=6878137.0,
    eccentricity=0.0,
    inclination_deg=0.0,
    initial_pointing_error_deg=0.0,
    initial_body_rate_x_rad_s=0.0,
    initial_body_rate_y_rad_s=0.0,
    initial_body_rate_z_rad_s=0.0,
    propulsion_burn_start_s=1.0,
    propulsion_burn_on_time_s=1.0,
)


def run(values, duration=3.0, step=0.1, sample=0.5):
    return (
        UnifiedNativeRuntime(
            UnifiedRuntimeConfig(
                capability_id=WHOLE_UNIFIED_CAPABILITY_ID,
                duration_s=duration,
                step_s=step,
                sample_s=sample,
                adcs_only=False,
                values=values,
                events=(),
            )
        )
        .run()
        .trace_rows
    )


def speed(row):
    return np.array([row["orbit.velocity_m_s_" + a] for a in "xyz"])


def check_interval(step):
    rows = run(values, 3.0, step, step)
    base = run(dict(values, propulsion_burn_start_s=4.0), 3.0, step, step)
    force = np.array([r["propulsion.total_thrust_n"] for r in rows])
    ts = np.array([r["time_s"] for r in rows])
    # Samples report the force over (t-dt,t]. Check both time edges independently of fuel mass.
    powered = ts[force > 0]
    assert powered[0] - step == pytest.approx(1.0)
    assert powered[-1] == pytest.approx(2.0)
    assert len(powered) * step == pytest.approx(1.0)
    impulse = float(force @ np.diff(ts, prepend=0.0))
    assert impulse == pytest.approx(2.0)
    flow = 2 / (9.80665 * 200)
    for t, r, c in zip(ts, rows, base, strict=True):
        assert c["propulsion.propellant_used_kg"] == 0
        assert r["propulsion.propellant_used_kg"] == pytest.approx(
            flow * max(0, min(t - 1, 1)), abs=2.0e-12
        )
    dv = speed(rows[round(2.5 / step)]) - speed(base[round(2.5 / step)])
    r = values["orbit_radius_m"]
    mu = r * float(speed(base[0]) @ speed(base[0]))

    def integrate(f):
        state = np.r_[r, 0.0, 0.0, speed(base[0]), 101.0]
        for a, b, thrust in [(0.0, 1.0, 0.0), (1.0, 2.0, f), (2.0, 2.5, 0.0)]:

            def rhs(t, y):
                return np.r_[
                    y[3:6],
                    -mu * y[:3] / np.linalg.norm(y[:3]) ** 3
                    + np.array([thrust / y[6], 0.0, 0.0]),
                    -thrust / (9.80665 * 200),
                ]

            state = solve_ivp(
                rhs, (a, b), state, method="DOP853", rtol=1e-13, atol=1e-13
            ).y[:, -1]
        return state[3:6]

    reference = integrate(2.0) - integrate(0.0)
    np.testing.assert_allclose(dv, reference, atol=1e-9, rtol=0.0)
    keys = [
        "time_s",
        "propulsion.total_thrust_n",
        "propulsion.fuel_mass_kg",
        "propulsion.propellant_used_kg",
        "orbit.velocity_m_s_x",
        "attitude.truth.pointing_error_deg",
    ]
    return dict(
        step_s=step,
        start_s=float(powered[0] - step),
        end_s=float(powered[-1]),
        duration_s=len(powered) * step,
        impulse_ns=impulse,
        used_kg=rows[-1]["propulsion.propellant_used_kg"],
        dv_m_s=dv.tolist(),
        independent_dv_m_s=reference.tolist(),
        frames=[
            dict(
                **{k: row[k] for k in keys},
                velocity=speed(row).tolist(),
                coast_velocity=speed(c).tolist(),
            )
            for row, c in zip(rows, base, strict=True)
        ],
    )


@pytest.mark.parametrize("step", [0.1, 0.05, 0.025])
def test_native_pulse(step):
    check_interval(step)


@pytest.mark.parametrize("width", [0.05, 0.175, 0.575])
def test_partial_pulse(width):
    rows = run(dict(values, propulsion_burn_on_time_s=width), step=0.1, sample=0.1)
    assert sum(row["propulsion.total_thrust_n"] * 0.1 for row in rows) == pytest.approx(
        width * 2
    )
    assert rows[-1]["propulsion.propellant_used_kg"] == pytest.approx(
        width * 2 / (9.80665 * 200), abs=1e-12
    )


if __name__ == "__main__":
    import json
    from pathlib import Path

    results = [check_interval(s) for s in (0.1, 0.05, 0.025)]
    Path("reports/transfer_native_pulse_fixed_20261216.json").write_text(
        json.dumps(dict(settings=values, results=results), indent=2)
    )
    for r in results:
        print({k: v for k, v in r.items() if k != "frames"})
