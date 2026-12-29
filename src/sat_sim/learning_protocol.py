"""Bounded V5 flight messages and the deterministic, replicated reservation protocol.

The uploaded target catalogue, pass calendar, clock and agent identities are
static common inputs. No peer observation, model output or critic value rides
on this bus. Slots imply the origin and epoch, with reliable delivery within
one decision tick. Wire lengths count the application payload, not RF framing.
"""

from dataclasses import dataclass
from math import ceil, degrees
from struct import Struct
from typing import NamedTuple

if __package__:
    from .learning_delivery import capacity, queue
else:
    from learning_delivery import capacity, queue


STATUS = Struct("!IIHBBHBB")
INTENT = Struct("!BH")
PAYLOAD = STATUS.size + INTENT.size
RADIO = 255
AVAILABLE, LAST, CAN_FINISH = 1, 2, 4


def bit(key):
    return 1 << (int(key[1:]) - 1)


def target_id(code):
    return f"T{code}" if 0 < code < RADIO else None


@dataclass(frozen=True)
class Schedule:
    """Pre-flight public data only. No references to satellites or state histories."""

    windows: tuple
    rate_mbit_s: float
    packet_mbit: float
    image_mbit: float

    @classmethod
    def upload(cls, budget):
        return cls(
            tuple(map(tuple, budget.windows)),
            budget.rate_mbit_s,
            budget.packet_mbit,
            budget.image_mbit,
        )


class Report(NamedTuple):
    captured: int
    possible: int
    packets: int
    head: int
    head_packets: int
    pass_s: int
    flags: int
    tracking: int

    def encode(self):
        return STATUS.pack(*self)

    @classmethod
    def decode(cls, packet):
        return cls(*STATUS.unpack(packet))


class Intent(NamedTuple):
    action: int  # 0 rest, 1..32 target number, 255 radio
    delay_s: int

    def encode(self):
        return INTENT.pack(*self)

    @classmethod
    def decode(cls, packet):
        return cls(*INTENT.unpack(packet))


def report(frame, forecast, budget, valid_tx, values, *, head=None):
    """Generate the sole pre-decision announcement from this vehicle's own data."""
    backlog = queue(frame, values)
    key = head if head is not None else (backlog[0] if backlog else None)
    if key is not None and key not in backlog:
        raise ValueError("Cannot offer an empty partition")
    size = frame["buffers"][key] if key else 0
    queued, head_packets = (
        v / budget.packet_mbit for v in (frame["storage_mbit"], size)
    )
    if int(queued) != queued or int(head_packets) != head_packets:
        raise ValueError("Status must refer to whole packets")
    flags = AVAILABLE if key and valid_tx else 0
    if forecast["reason"] == "last_pass":
        flags |= LAST
    if key and forecast["remaining_mbit"] >= size:
        flags |= CAN_FINISH
    # Only one bit per target. This does not carry pointing, the time of
    # access, payload scores, energy, or the contents of individual buffers.
    possible = tracking = 0
    for op in frame["opportunities"]:
        delay = 20 + max(0, op["opens_in_s"])
        if op["opens_in_s"] <= 0:
            delay += degrees(op["angle_rad"])
        if (
            delay <= op["closes_in_s"]
            and budget.capacity(frame["seconds"] + ceil(delay)) >= budget.image_mbit
        ):
            possible |= bit(op["id"])
        if frame["target"] == op["id"] and op["id"] not in frame["captured"]:
            tracking = int(op["id"][1:])
    return Report(
        sum(bit(t) for t in frame["captured"]),
        possible,
        int(queued),
        int(key[1:]) if key else 0,
        int(head_packets),
        int(forecast["pass_s"]),
        flags,
        tracking,
    ).encode()


class Round:
    """Each agent derives the same slot order and radio grant from received bytes."""

    def __init__(self, now, tick, plans, values, messages):
        names = sorted(plans)
        if set(names) != set(messages):
            raise ValueError("Incomplete reservation round")
        self.plans = plans
        self.reports = reports = {n: Report.decode(messages[n]) for n in names}
        self.now = now
        self.values = values
        self.image = unit = plans[names[0]].image_mbit
        self.queued = sum(r.packets * plans[n].packet_mbit for n, r in reports.items())
        self.starts = dict.fromkeys(names, now)
        self.remaining = capacity(plans, self.starts)
        self.future = capacity(plans, {n: now + r.pass_s for n, r in reports.items()})
        self.possible = self.taken = 0
        for r in reports.values():
            self.possible |= r.possible
            self.taken |= r.captured
        self.possible &= ~self.taken
        self.demand = self.queued + unit * self.possible.bit_count()
        self.limited = self.demand > self.remaining
        self.reserve = self.reserve_for(self.possible, self.remaining - self.queued)
        # Rotate ties on the public decision counter, not satellite attitude
        # or hidden ordering in the host environment.
        rotation = {n: (i - tick) % len(names) for i, n in enumerate(names)}

        def rank(n):
            r = reports[n]
            size = r.head_packets * plans[n].packet_mbit
            return (
                bool(r.flags & CAN_FINISH),
                values[target_id(r.head)],
                r.pass_s * plans[n].rate_mbit_s >= size,
                -size,
                -r.pass_s,
                -rotation[n],
            )

        requests = [n for n in names if reports[n].flags & AVAILABLE]
        self.radio = max(requests, key=rank, default=None)
        urgent = (
            any(r.flags & LAST for r in reports.values()) or self.demand > self.future
        )
        self.must = self.radio if urgent else None
        self.order = sorted(
            names,
            key=lambda n: (
                n != self.radio,
                -values.get(target_id(reports[n].tracking), 0),
                rotation[n],
            ),
        )

    def reserve_for(self, bits, available):
        if not self.limited:
            return 0
        high = sum(v == 6 and bool(bits & bit(k)) for k, v in self.values.items())
        return max(0, min(high, int(available // self.image))) * self.image

    def allowed(self, name, intents, forecast, valid_tx):
        """Admit only local choices consistent with earlier reservation slots."""
        if list(intents) != self.order[: self.order.index(name)]:
            raise ValueError("Missing or out-of-order reservation")
        starts = self.starts.copy()
        reserved = 0
        for origin, raw in intents.items():
            action, delay = Intent.decode(raw)
            if key := target_id(action):
                reserved |= bit(key)
                starts[origin] += delay
        occupied = self.queued + reserved.bit_count() * self.image
        remaining = capacity(self.plans, starts)
        protected = self.reserve_for(self.possible & ~reserved, remaining - occupied)
        indices = [0]
        if name == self.radio and valid_tx:
            indices.append(1)
        filters = {}
        for cost in forecast["candidates"]:
            i = cost["index"]
            mask = bit(cost["target"])
            if self.taken & mask:
                reason = "captured"
            elif reserved & mask:
                reason = "claimed"
            elif cost["capacity_mbit"] < forecast["queued_mbit"] + self.image:
                reason = "local_capacity"
            else:
                starts[name] = cost["ready_s"]
                if occupied + self.image <= capacity(self.plans, starts):
                    indices.append(i)
                    continue
                reason = "shared_capacity"
            filters[str(i)] = reason
        if self.must == name:
            if 1 not in indices:
                raise ValueError("Granted radio is unavailable")
            indices = [1]
        return (
            indices,
            filters,
            dict(
                remaining_mbit=remaining,
                queued_mbit=occupied,
                high_reserve_mbit=protected,
                limited=self.limited,
                image_mbit=self.image,
            ),
        )


def intent(index, forecast):
    if index < 2:
        return Intent(RADIO if index else 0, 0).encode()
    item = next(c for c in forecast["candidates"] if c["index"] == index)
    return Intent(
        int(item["target"][1:]), int(item["ready_s"] - forecast["at_s"])
    ).encode()
