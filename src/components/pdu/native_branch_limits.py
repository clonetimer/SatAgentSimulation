"""Apply the configured output budget to the power messages seen by the spacecraft."""
from Basilisk.architecture import messaging, sysModel

from .branch_limits import admitted_power

TRACE_FIELDS = ("limit_w", "requested_power_w", "delivered_power_w", "limited_power_w")


def branch_power_trace(recorders, index):
    row = {}
    total_limited = 0.
    for key, recorder in recorders.items():
        if not key.startswith("branch_limit_"):
            continue
        branch = key.removeprefix("branch_limit_")
        for quantity in TRACE_FIELDS:
            row[f"eps.pdu.{branch}_{quantity}"] = float(getattr(recorder, quantity)[index])
        total_limited += row[f"eps.pdu.{branch}_limited_power_w"]
    if row:
        row["eps.pdu.branch_limited_power_w"] = total_limited
    return row


class BranchPowerLimiter(sysModel.SysModel):
    def __init__(self, branch, limit):
        super().__init__()
        self.ModelTag = f"pdu_{branch}_power_limiter"
        self.limit = float(limit) if limit is not None else None
        self.limit_w = float(self.limit) if self.limit is not None else float("inf")
        self.nodes = []
        self.requested_power_w = self.delivered_power_w = self.limited_power_w = 0.

    def attach(self, source, *, apply=None):
        out = messaging.PowerNodeUsageMsg() if apply is None else source
        self.nodes.append((source, out, apply))
        return out

    def UpdateState(self, now):
        self.limit_w = float(self.limit) if self.limit is not None else float("inf")
        powers = [float(source.read().netPower) for source, _, _ in self.nodes]
        self.requested_power_w = sum(max(0., -power) for power in powers)
        self.delivered_power_w = admitted_power(self.requested_power_w, self.limit)
        self.limited_power_w = self.requested_power_w - self.delivered_power_w
        # Split the available power in proportion to the loads on this branch.
        share = self.delivered_power_w / self.requested_power_w if self.requested_power_w else 1.
        for power, (_, out, apply) in zip(powers, self.nodes, strict=True):
            delivered = power * share if power < 0. else power
            if apply is None:
                payload = messaging.PowerNodeUsageMsgPayload()
                payload.netPower = delivered
                out.write(payload, now, self.moduleID)
            else:
                apply(now, -delivered)

    def recorder(self, period):
        return self.logger(TRACE_FIELDS, period)
