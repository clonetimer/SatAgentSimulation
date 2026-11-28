"""Configuration and startup demand shared by installed power loads."""
from dataclasses import dataclass
import math
from typing import Mapping


BRANCHES = ("off", "bus", "adcs", "payload", "comm", "heater")
MODES = ("standby", "observation", "downlink", "safe", "nominal")


@dataclass(frozen=True)
class InstalledPowerLoad:
    branch: str
    base_w: float
    mode_power_w: Mapping[str, float]
    startup_power_w: float
    startup_duration_s: float

    def demand(self, mode):
        if mode == "standby":
            return self.mode_power_w.get("standby", self.mode_power_w.get("nominal", self.base_w))
        if mode == "nominal":
            return self.mode_power_w.get("nominal", self.mode_power_w.get("standby", self.base_w))
        return self.mode_power_w.get(mode, self.base_w)


def startup_demand(nominal_w, startup_w, startup_duration_s, elapsed_s, interval_s):
    """Average startup and steady demand over a partially occupied tick."""
    remaining = max(0., startup_duration_s - elapsed_s)
    fraction = min(1., remaining / interval_s) if interval_s > 0. else float(remaining > 0.)
    return nominal_w + fraction * (startup_w - nominal_w)


def installed_load(values):
    branch = values.get("power_sink_branch", "off")
    base = values.get("power_sink_base_w", 10.)
    nominal = values.get("power_sink_nominal_power_w", base)
    modes = values.get("power_sink_mode_power_w", {})
    startup = values.get("power_sink_startup_power_w")
    duration = values.get("power_sink_startup_duration_s", 0.)
    if branch not in BRANCHES:
        raise ValueError("功率负载须接入有效配电支路")
    if branch == "off":
        return None
    if not isinstance(modes, Mapping) or any(mode not in MODES for mode in modes):
        raise ValueError("装机功率表支持待机、观测、数传、安全和标称模式")
    for value in (base, nominal, duration, *modes.values(), *((startup,) if startup is not None else ())):
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("负载功率和启动持续时间须为有限非负数")
    if duration and startup is None:
        raise ValueError("设置启动持续时间时须同时设置启动功率")
    return InstalledPowerLoad(branch, base, {"nominal": nominal, **modes}, startup or 0., duration)
