"""Fixed-capacity FIFO queues sharing a single downlink budget."""
from dataclasses import dataclass


SCHEDULERS = ("strict_priority", "round_robin")
OVERFLOW_POLICIES = ("drop_newest", "drop_oldest")
MAX_QUEUES = 4


@dataclass(frozen=True)
class QueueConfig:
    priority: int
    capacity_bits: float
    initial_bits: float
    generated_bps: float


@dataclass(frozen=True)
class QueueState:
    bits: float
    assembly_bits: float = 0.0
    sent_bits: float = 0.0
    rejected_bits: float = 0.0
    evicted_bits: float = 0.0


@dataclass(frozen=True)
class MultiQueueState:
    queues: tuple[QueueState, ...]
    next_queue: int = 0
    slot_progress_bits: float = 0.0


def initialize(configs, packet_bits):
    queues = []
    for config in configs:
        residual = config.initial_bits % packet_bits if packet_bits else 0.0
        queues.append(QueueState(config.initial_bits - residual, residual))
    return MultiQueueState(tuple(queues))


def allocate_downlink(available, budget, priorities, scheduler, cursor=0, quantum=None):
    sent = [0.0] * len(available)
    if scheduler == "strict_priority":
        for index in sorted(range(len(available)), key=priorities.__getitem__):
            sent[index] = min(available[index], budget)
            budget -= sent[index]
        return sent, cursor

    order = [(cursor + offset) % len(available) for offset in range(len(available))]
    active = [index for index in order if available[index] > 0]
    while budget > 0 and active:
        share = budget / len(active)
        if quantum:
            share = (share // quantum) * quantum
            if not share:
                for index in active[:int(budget // quantum)]:
                    sent[index] += quantum
                    cursor = (index + 1) % len(available)
                break
        spent = 0.0
        for index in active:
            amount = min(share, available[index] - sent[index])
            sent[index] += amount
            spent += amount
            if amount and quantum:
                cursor = (index + 1) % len(available)
        budget -= spent
        active = [index for index in active if available[index] > sent[index]]
        if spent <= 0 or (not quantum and budget <= 1e-9):
            break
    return sent, cursor


def overflow_losses(old, new, capacity, policy):
    excess = max(0.0, old + new - capacity)
    evicted = min(old, excess if policy == "drop_oldest" else max(0.0, excess - new))
    return excess - evicted, evicted


def step(state, configs, scheduler, overflow, dt, downlink_bps, capacity_ratio, packet_bits,
         *, reverse_priority=False):
    """Assemble arrivals, serve in FIFO order, then apply each queue's capacity.

    Packet scheduling grants complete packet slots on the shared link. A
    fraction of a slot carries forward only while packets remain queued.
    Continuous round robin shares bandwidth equally among nonempty queues.
    """
    incoming = []
    assembly = []
    for config, queue in zip(configs, state.queues, strict=True):
        bits = config.generated_bps * dt + queue.assembly_bits
        residual = bits % packet_bits if packet_bits else 0.0
        incoming.append(bits - residual)
        assembly.append(residual)
    budget = downlink_bps * dt + state.slot_progress_bits
    slot_progress = budget % packet_bits if packet_bits else 0.0
    priorities = [config.priority * (-1 if reverse_priority else 1) for config in configs]
    sent, cursor = allocate_downlink(
        [queue.bits + arrived for queue, arrived in zip(state.queues, incoming, strict=True)],
        budget - slot_progress, priorities, scheduler, state.next_queue, packet_bits,
    )
    result = []
    for config, queue, arrived, residual, served in zip(
        configs, state.queues, incoming, assembly, sent, strict=True,
    ):
        old = max(0.0, queue.bits - served)
        new = max(0.0, arrived - max(0.0, served - queue.bits))
        capacity = config.capacity_bits * capacity_ratio
        if packet_bits:
            capacity = (capacity // packet_bits) * packet_bits
        rejected, evicted = overflow_losses(old, new, capacity, overflow)
        result.append(QueueState(
            bits=max(0.0, old + new - rejected - evicted),
            assembly_bits=residual,
            sent_bits=queue.sent_bits + served,
            rejected_bits=queue.rejected_bits + rejected,
            evicted_bits=queue.evicted_bits + evicted,
        ))
    return MultiQueueState(tuple(result), cursor, slot_progress if any(q.bits for q in result) else 0.0)
