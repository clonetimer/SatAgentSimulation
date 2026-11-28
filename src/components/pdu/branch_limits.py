"""Power-limit parsing and deterministic per-branch allocation."""
import math


BRANCH_NAMES = ("bus", "adcs", "payload", "comm", "heater")


def branch_limits(values, key="branch_power_limits_w", *, installed=False):
    limits = values.get(key, {})
    if not isinstance(limits, dict):
        raise ValueError("支路功率上限须按支路填写")
    for branch, limit in limits.items():
        if installed and branch not in BRANCH_NAMES:
            raise ValueError(f"未知装机配电支路 {branch}")
        if type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0:
            raise ValueError("各支路功率上限须为不小于 0 的有限数值")
    return limits


def admitted_power(requested, limit):
    return min(requested, limit) if limit is not None else requested
