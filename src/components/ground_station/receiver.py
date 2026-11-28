"""Per-station receive settings and in-band power for the analytical link."""
from collections.abc import Mapping
import math

RECEIVER_KEY = "rf_station_receivers"
RECEIVER_FIELDS = ("frequency_hz", "bandwidth_hz", "gain_dbi", "noise_temp_k")


def receiver_overrides(values, station_count):
    entries = values.get(RECEIVER_KEY, {})
    if not isinstance(entries, Mapping):
        raise ValueError("接收设备须按地面站编号设置")
    stations = [{} for _ in range(station_count)]
    for key, settings in entries.items():
        if key not in {str(n) for n in range(1, station_count + 1)} or not isinstance(settings, Mapping):
            raise ValueError("接收设备须对应已配置的地面站")
        for name, value in settings.items():
            if (name not in RECEIVER_FIELDS or type(value) not in (int, float) or not math.isfinite(value)
                    or value <= (9 if name == "gain_dbi" else 0)):
                raise ValueError("接收频率、带宽、噪声温度须为正数，接收天线增益须大于 9 dBi")
        stations[int(key) - 1] = dict(settings)
    return tuple(stations)


def passband_fraction(tx_hz, tx_width, rx_hz, rx_width):
    """Fraction of a flat transmit spectrum inside the receiver passband."""
    offset = abs(tx_hz - rx_hz)
    overlap = min(tx_width, rx_width, (tx_width + rx_width) / 2 - offset)
    return max(0.0, overlap / tx_width)
