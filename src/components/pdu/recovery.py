"""Branch recovery policy shared by the component and installed PDU models."""
from dataclasses import dataclass
import math


BRANCHES = ("adcs", "heater", "comm", "payload")
POLICY_FIELDS = ("pdu_initial_off_branches", "pdu_restore_order", "pdu_restore_delay_s")


@dataclass(frozen=True)
class RecoveryPolicy:
    initial_off: tuple[str, ...]
    order: tuple[str, ...]
    delay_s: float


def recovery_policy(values):
    if not any(values.get(key) is not None for key in POLICY_FIELDS):
        return None
    states = []
    for key in POLICY_FIELDS[:2]:
        branches = values.get(key, [])
        if not isinstance(branches, (list, tuple)) or any(branch not in BRANCHES for branch in branches):
            raise ValueError(f"{key}：支路须为姿控、加热器、通信或载荷")
        if len(set(branches)) != len(branches):
            raise ValueError(f"{key}：同一支路只能选择一次")
        states.append(tuple(branches))
    delay = values.get(POLICY_FIELDS[2], 0.0)
    if type(delay) not in (int, float) or not math.isfinite(delay) or delay < 0:
        raise ValueError("恢复延时须为有限非负数值")
    initial_off, order = states
    return RecoveryPolicy(initial_off, order + tuple(branch for branch in BRANCHES if branch not in order), delay)


class BranchRecovery:
    def __init__(self, policy: RecoveryPolicy):
        self.policy = policy
        self.off = set(policy.initial_off)
        self.waiting_branch = None
        self.ready_since = None
        self.start_s = None

    def update(self, time_s, tripped, can_restore):
        if self.start_s is None:
            self.start_s = time_s
        self.off.update(tripped)
        for branch in self.policy.order:
            if branch not in self.off or not can_restore(branch):
                continue
            if self.waiting_branch != branch:
                self.waiting_branch = branch
                self.ready_since = time_s
            if time_s <= self.start_s or time_s - self.ready_since + 1e-9 < self.policy.delay_s:
                return
            self.off.remove(branch)
            self.waiting_branch = None
        # A new eligibility window begins once there is a recoverable branch.
        self.ready_since = None
        self.waiting_branch = None
