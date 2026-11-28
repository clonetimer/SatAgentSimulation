"""Measured gain and RF compatibility for both antenna test and downlink."""
from bisect import bisect_left
from dataclasses import dataclass
import math


RF_RESPONSE_KEYS = (
    "transmit_band_hz", "receive_band_hz", "polarization", "peer_polarization",
    "polarization_offset_deg", "measured_pattern",
)


@dataclass(frozen=True)
class AntennaResponse:
    band_hz: tuple[float, float] | None
    power_coupling: float
    pattern: tuple[tuple[float, float], ...]

    def in_band(self, frequency_hz):
        return self.band_hz is None or (
            frequency_hz is not None and self.band_hz[0] <= frequency_hz <= self.band_hz[1]
        )

    @property
    def polarization_loss_db(self):
        return -10 * math.log10(self.power_coupling) if self.power_coupling else None

    def measured_gain(self, off_boresight_deg):
        """Interpolate inside the measured cut and report whether the angle is covered."""
        if not self.pattern:
            return None, True
        requested = abs(off_boresight_deg)
        angle = min(requested, self.pattern[-1][0])
        upper = max(1, bisect_left(self.pattern, (angle, -math.inf)))
        a, ga = self.pattern[upper - 1]
        b, gb = self.pattern[upper]
        return ga + (gb - ga) * (angle - a) / (b - a), requested <= self.pattern[-1][0]


def antenna_response(values, prefix="", *, receive=False):
    settings = {key: values[prefix + key] for key in RF_RESPONSE_KEYS if prefix + key in values}
    for key in ("transmit_band_hz", "receive_band_hz"):
        band = settings.get(key)
        if band is not None and (
            not isinstance(band, (list, tuple)) or len(band) != 2
            or not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in band)
            or band[0] > band[1]
        ):
            raise ValueError("请填写递增的正频率上下限")
    band = settings.get("receive_band_hz" if receive else "transmit_band_hz")
    pattern = settings.get("measured_pattern")
    if pattern is not None and (
        not isinstance(pattern, (list, tuple)) or len(pattern) < 2
        or not all(isinstance(row, (list, tuple)) and len(row) == 2 and
                   all(type(v) in (int, float) and math.isfinite(v) for v in row) for row in pattern)
        or not (pattern[0][0] == 0 and pattern[-1][0] <= 180)
        or not all(a[0] < b[0] for a, b in zip(pattern, pattern[1:]))
    ):
        raise ValueError("方向图至少两行，从 0° 开始按离轴角递增，每行为 [角度, 增益]")
    local, peer = settings.get("polarization"), settings.get("peer_polarization")
    offset = settings.get("polarization_offset_deg", 0.)
    if any(value is not None and value not in ("linear", "rhcp", "lhcp") for value in (local, peer)):
        raise ValueError("请选择线极化、右旋圆极化或左旋圆极化")
    if type(offset) not in (int, float) or not 0. <= offset <= 180.:
        raise ValueError("线极化夹角须在 0 至 180 度之间")
    coupling = 1.
    if local == peer == "linear":
        coupling = math.cos(math.radians(offset)) ** 2
    elif local and peer and local != peer:
        coupling = .5 if "linear" in (local, peer) else 0.
    return AntennaResponse(tuple(band) if band else None, coupling if coupling > 1e-12 else 0.,
                           tuple(tuple(row) for row in pattern) if pattern else ())
