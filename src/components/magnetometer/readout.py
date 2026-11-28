"""Shared sensor-axis readout model for bench and installed magnetometers."""

import math


def installed_readout_settings(values, unit):
    def setting(name, default):
        key = "magnetometer_" + name
        return values.get("second_" + key, values.get(key, default)) if unit == 2 else values.get(key, default)

    limit = setting("measurement_range_t", None)
    resolution = setting("resolution_t", 0.)
    noise = setting("noise_std_t", 0.)
    seed = setting("noise_seed", 0)
    if any(type(value) not in (float, int) or not math.isfinite(value) or value < 0
           for value in (resolution, noise, *(() if limit is None else (limit,)))):
        raise ValueError(f"{unit} 号磁强计的量程、分辨率和噪声须为有限非负数")
    if type(seed) is not int or seed < 0:
        raise ValueError(f"{unit} 号磁强计的噪声种子须为非负整数")
    if limit is None and not resolution and not noise:
        return None
    # An explicit seed reproduces the bench sequence. A spare with inherited
    # settings should not generate the same noise as the primary.
    if unit == 2 and "second_magnetometer_noise_seed" not in values:
        seed = f"magnetometer-2:{seed}"
    return math.inf if limit is None else limit, resolution, noise, seed


def condition_magnetic_field(field_t, *, limit_t, resolution_t, noise_std_t, generator):
    if noise_std_t:
        field_t = [value + generator.gauss(0.0, noise_std_t) for value in field_t]
    measured = [max(-limit_t, min(limit_t, value)) for value in field_t]
    if resolution_t:
        measured = [max(-limit_t, min(limit_t, round(value / resolution_t) * resolution_t))
                    for value in measured]
    return measured
