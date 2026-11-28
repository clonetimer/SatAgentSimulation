"""Elapsed powered startup time for a commanded transmitter."""
import math


STARTUP_KEY = "rf_transmitter_startup_delay_s"
STARTUP_QUANTITIES = ("startup_requested", "startup_powered", "startup_ready", "startup_elapsed_s")


def transmitter_startup_delay(values):
    seconds = values.get(STARTUP_KEY)
    if seconds is None:
        return None
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError("发射机启动延时须为非负有限数")
    return float(seconds)


class TransmitterStartup:
    def __init__(self, delay_s=0.0):
        self.delay_s = delay_s
        self.reset()

    def reset(self):
        self.powered_since = None

    def update(self, now, requested, power_available):
        powered = bool(requested and power_available)
        if not powered:
            self.powered_since = None
            return (bool(requested), False, False, 0.0)
        if self.powered_since is None:
            self.powered_since = now
        elapsed_s = (now - self.powered_since) / 1_000_000_000
        return (True, True, elapsed_s >= self.delay_s, elapsed_s)


def startup_trace(log, index):
    return {
        f"comm.transmitter.{name}": (float(getattr(log, name)[index]) if name.endswith("_s")
                                    else bool(getattr(log, name)[index]))
        for name in STARTUP_QUANTITIES
    }
