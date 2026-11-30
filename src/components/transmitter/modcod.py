"""Rate-level modulation/coding profiles for the installed RF models."""
from dataclasses import dataclass
import math


PROFILES = ((1, 0.5), (2, 1.0), (3, 1.5))
MODCOD_KEYS = frozenset("rf_modcod_" + name for name in (
    "mode", "profile", "symbol_rate", "bpsk_half_db", "qpsk_half_db", "qpsk_three_quarter_db", "upgrade_margin_db",
))
WAVEFORM_KEY = "rf_waveform_enabled"
FEC_DELIVERY_KEY = "rf_fec_delivery_enabled"
MODCOD_QUANTITIES = ("modcod_profile", "modcod_rate_bps", "modcod_requested_profile")


@dataclass(frozen=True)
class ModcodSettings:
    mode: str
    profile: int
    symbols_per_second: float
    required_db: tuple
    upgrade_margin_db: float


def modcod_settings(values):
    mode = values.get("rf_modcod_mode", "legacy")
    if mode == "legacy":
        if values.get(WAVEFORM_KEY):
            raise ValueError("记录调制波形需要选择固定档位或自适应档位")
        if values.get(FEC_DELIVERY_KEY):
            raise ValueError("业务纠错需要选择固定档位或自适应档位")
        return None
    if mode not in ("fixed", "adaptive"):
        raise ValueError("调制编码模式须为固定档位或自适应")
    profile = values.get("rf_modcod_profile", 3)
    if type(profile) is not int or not 1 <= profile <= len(PROFILES):
        raise ValueError("请选择有效的调制编码档位")
    symbol_rate = values.get("rf_modcod_symbol_rate", 200_000.0)
    upgrade = values.get("rf_modcod_upgrade_margin_db", 2.0)
    required = tuple(values.get("rf_modcod_" + key, default) for key, default in (
        ("bpsk_half_db", 0.0), ("qpsk_half_db", 4.0), ("qpsk_three_quarter_db", 8.0),
    ))
    if any(type(x) not in (int, float) or not math.isfinite(x) for x in (symbol_rate, upgrade, *required)):
        raise ValueError("符号率和门限须为有限数值")
    if symbol_rate <= 0 or not 0 <= upgrade <= 100 or not all(-100 <= x <= 100 for x in required):
        raise ValueError("符号率须大于 0，升档余量须在 0 至 100 dB 之间，各档所需 Eb/N₀ 须在 −100 至 100 dB 之间")
    return ModcodSettings(mode, profile, symbol_rate, required, upgrade)


@dataclass(frozen=True)
class ModcodDecision:
    profile: int
    rate_bps: float
    ebn0_db: float | None
    margin_db: float | None


class ModcodController:
    def __init__(self, settings, link_threshold):
        self.settings = settings
        self.link_threshold = link_threshold
        self.current = 0
        self.requested_profile = settings.profile if settings.mode == "fixed" else 0

    def request_profile(self, profile):
        if (not isinstance(profile, (int, float)) or isinstance(profile, bool)
                or not 0 <= profile <= len(PROFILES) or int(profile) != profile):
            raise ValueError("请选择有效的调制编码档位")
        self.requested_profile = int(profile)

    def evaluate(self, rate_ceiling, estimate_ebn0):
        config = self.settings
        minimum = self.link_threshold.minimum_margin_db
        required = self.link_threshold.required_ebn0_db
        options = {}
        fixed = self.requested_profile
        ceiling = fixed or config.profile
        for profile, efficiency in PROFILES[:ceiling]:
            if fixed and profile != fixed:
                continue
            rate = min(rate_ceiling, config.symbols_per_second * efficiency)
            ebn0 = estimate_ebn0(rate) if rate > 0.0 else None
            floor = config.required_db[profile - 1]
            if required is not None:
                floor = max(floor, required)
            margin = ebn0 - floor if ebn0 is not None and math.isfinite(ebn0) else None
            options[profile] = ModcodDecision(profile, rate, ebn0, margin)

        available = [item for item in options.values() if item.margin_db is not None and item.margin_db >= minimum]
        previous = self.current
        if not available:
            self.current = 0
            diagnostic = options[min(options)]
            return ModcodDecision(0, 0.0, diagnostic.ebn0_db, diagnostic.margin_db)
        if fixed:
            chosen = available[0]
        else:
            viable = {item.profile: item for item in available}
            if previous in viable:
                chosen = viable[previous]
            elif previous:
                chosen = max((item for item in available if item.profile < previous),
                             key=lambda item: item.profile, default=available[0])
            else:
                chosen = available[0]
            for item in available:
                if item.profile > chosen.profile and item.margin_db >= minimum + config.upgrade_margin_db:
                    chosen = item
        self.current = chosen.profile
        return chosen


def modcod_trace(log, index):
    return {
        "comm.transmitter.modcod_profile": int(log.modcod_profile[index]),
        "comm.transmitter.modcod_rate_bps": float(log.modcod_rate_bps[index]),
        "comm.transmitter.modcod_requested_profile": int(log.modcod_requested_profile[index]),
    }
