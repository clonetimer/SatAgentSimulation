"""Common admission rule for standalone and installed RF links."""
from dataclasses import dataclass
import math

INSTALLED_MARGIN_KEYS = frozenset(("rf_required_ebn0_db", "rf_required_margin_db"))


@dataclass(frozen=True)
class LinkMargin:
    required_ebn0_db: float | None
    minimum_margin_db: float

    def evaluate(self, ebn0_db: float | None) -> tuple[float | None, bool]:
        if self.required_ebn0_db is None:
            return None, True
        if ebn0_db is None or not math.isfinite(ebn0_db):
            return None, False
        margin = ebn0_db - self.required_ebn0_db
        return margin, margin >= self.minimum_margin_db


def link_margin_settings(values, prefix=""):
    required = values.get(prefix + "required_ebn0_db")
    minimum = values.get(prefix + "required_margin_db")
    minimum = 0.0 if minimum is None else minimum
    if required is not None and (
        type(required) not in (int, float) or not math.isfinite(required) or not -100 <= required <= 100
    ):
        raise ValueError("所需 Eb/N₀ 须在 −100 至 100 dB 之间")
    if type(minimum) not in (int, float) or not math.isfinite(minimum) or minimum < 0:
        raise ValueError("最低链路余量须为非负有限数")
    if required is None and minimum > 0:
        raise ValueError("设置最低链路余量时须同时填写所需 Eb/N₀")
    return LinkMargin(required, minimum)


def ebn0_from_cnr(cnr, bandwidth_hz, bit_rate_bps):
    """Convert receiver C/N to predicted Eb/N0 at the requested bit rate."""
    if all(math.isfinite(value) and value > 0 for value in (cnr, bandwidth_hz, bit_rate_bps)):
        return 10.0 * (math.log10(cnr) + math.log10(bandwidth_hz) - math.log10(bit_rate_bps))
    return None


def margin_trace(log, index):
    row = {"comm.link_budget.margin_ok": bool(log.margin_ok[index]),
           "comm.link_budget.link_active": bool(log.link_active[index])}
    for name in ("predicted_ebn0_db", "margin_db"):
        value = float(getattr(log, name)[index])
        row[f"comm.link_budget.{name}"] = value if math.isfinite(value) else None
    return row
