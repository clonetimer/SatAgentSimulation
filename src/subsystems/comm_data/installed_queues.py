"""Work-conserving queue scheduling against the native downlink's actual drain."""
from dataclasses import dataclass
import math

from components.data_queue.multi_queue import (
    OVERFLOW_POLICIES, SCHEDULERS, allocate_downlink, overflow_losses,
)
from components.onboard_storage.builder import OnboardStorageState
from .installed_storage import InstalledStoragePartitions


@dataclass(frozen=True)
class QueueRouting:
    priorities: tuple
    capacities: tuple
    weights: tuple
    scheduler: str
    overflow: str
    packet_bits: int | None = None


def queue_routing(values, partitions):
    streams = values.get("storage_queue_routes")
    packet_bits = values.get("storage_queue_packet_size_bits")
    if streams is None:
        if packet_bits is not None:
            raise ValueError("设置固定包长前须配置下传队列")
        return None
    if packet_bits is not None and (type(packet_bits) is not int or packet_bits <= 0):
        raise ValueError("固定包长须为正整数")
    if partitions is None or not isinstance(streams, (list, tuple)) or len(streams) != len(partitions[0]):
        raise ValueError("请先配置分区，每个分区须对应一条队列")
    priorities, capacities, weights = [], [], []
    for row, partition in zip(streams, partitions[0], strict=True):
        if (not isinstance(row, (list, tuple)) or len(row) != 3
                or not all(type(value) in (int, float) and math.isfinite(value) for value in row)
                or row[0] not in (1, 2, 3, 4) or not partition[1] <= row[1] <= partition[0]
                or not 0 <= row[2] <= 100):
            raise ValueError("优先级须为 1 至 4，队列容量须在分区初始占用和分区容量之间，载荷分流权重须为 0 至 100")
        priorities.append(row[0])
        capacities.append(row[1])
        weights.append(row[2])
    total = sum(weights)
    if total <= 0:
        raise ValueError("至少一条队列的载荷分流权重须大于 0")
    scheduler = values.get("storage_queue_scheduler", "strict_priority")
    overflow = values.get("storage_queue_overflow_policy", "drop_newest")
    if scheduler not in SCHEDULERS or overflow not in OVERFLOW_POLICIES:
        raise ValueError("未知的下传调度或溢出策略")
    return QueueRouting(tuple(priorities), tuple(capacities), tuple(weight / total for weight in weights),
                        scheduler, overflow, packet_bits)


QUEUE_COUNTERS = ("queue_bits", "downlinked_bits", "rejected_bits", "evicted_bits")


def queue_counter_fields(count, packet_mode=False):
    counters = (*QUEUE_COUNTERS, "assembly_bits", "downlinked_packets") if packet_mode else QUEUE_COUNTERS
    fields = tuple((f"comm.data_queue.stream_{index}.{counter}", f"queue_{index}_{counter}")
                   for index in range(1, count + 1) for counter in counters)
    if packet_mode:
        fields += (("comm.data_queue.packet_delivered_bps", "packet_delivered_bps"),
                   ("comm.data_queue.link_serviced_bps", "link_serviced_bps"))
    return fields


class InstalledStorageQueues(InstalledStoragePartitions):
    """Each FIFO is backed by one partition; only the selected receiver's drain is served."""

    def __init__(self, settings, routing, data_name, offered_msg, step_s, *, full_disk_policy=None, rate_limits=None):
        self.routing = routing
        super().__init__(settings, data_name, offered_msg, full_disk_policy=full_disk_policy,
                         rate_limits=rate_limits, step_s=step_s)

    @property
    def partition_read_limit_bps(self):
        return sum(row[3] for row in self.rows)

    def _readable(self, balances):
        if self.acknowledged_packet_bits:
            self.offer = [self._packet_read_offer(balance, row[3], index)
                          for index, (balance, row) in enumerate(zip(balances, self.rows, strict=True))]
            self.readable_bits = self._packet_read_offer(sum(self.offer), self.max_read_bps, "total")
            return self.readable_bits, self.storageCapacity
        if self.routing.packet_bits:
            balances = [max(0.0, self._complete_bits(balance) - progress)
                        for balance, progress in zip(balances, self.packet_progress, strict=True)]
        self.offer = [min(balance, row[3] * self.step_s)
                      for balance, row in zip(balances, self.rows, strict=True)]
        self.readable_bits = min(sum(self.offer), self.max_read_bps * self.step_s)
        return self.readable_bits, self.storageCapacity

    def _reset_state(self, now):
        super()._reset_state(now)
        self.initial_bits = sum(row[1] for row in self.rows)
        self.packet_progress = [0.0] * len(self.rows)
        self.packet_cursor = 0
        self.packet_delivered_bps = self.link_serviced_bps = 0.0
        self._publish_counters()

    def _complete_bits(self, bits):
        packet = self.routing.packet_bits
        return math.floor((bits + 1e-7) / packet) * packet

    def _round_robin_packet_service(self, budget):
        """Finish in-flight frames, grant whole slots, then start the next frame."""
        packet = self.routing.packet_bits
        available = list(self.offer)
        served = [0.0] * len(available)
        next_cursor = self.packet_cursor
        for offset in range(len(available)):
            index = (self.packet_cursor + offset) % len(available)
            progress = self.packet_progress[index]
            if not progress:
                continue
            amount = min(budget, available[index], packet - progress)
            served[index] = amount
            available[index] -= amount
            budget -= amount
            if self._complete_bits(progress + amount):
                next_cursor = (index + 1) % len(available)
        complete, self.packet_cursor = allocate_downlink(
            [self._complete_bits(bits) for bits in available], self._complete_bits(budget),
            self.routing.priorities, "round_robin", next_cursor, packet,
        )
        budget = max(0.0, budget - sum(complete))
        for offset in range(len(available)):
            index = (self.packet_cursor + offset) % len(available)
            tail = min(budget, max(0.0, available[index] - complete[index]))
            served[index] += complete[index] + tail
            budget -= tail
        return served

    def UpdateState(self, now):
        dt = (now - self.previous_time) * 1e-9
        self.previous_time = now
        if dt <= 0:
            self._publish(now, 0.0)
            return
        offered = max(0.0, self.offered_msg.read().baudRate) * dt
        requested = max(0.0, -self.drain_msg.read().baudRate) * dt if self.drain_msg is not None else 0.0
        if self.acknowledged_packet_bits:
            requested = round(requested / self.acknowledged_packet_bits) * self.acknowledged_packet_bits
        if requested > self.readable_bits + 1e-6:
            self.valid = False
        requested = min(requested, self.readable_bits)
        if self.acknowledged_packet_bits:
            served, self.packet_cursor = allocate_downlink(
                self.offer, requested, self.routing.priorities, self.routing.scheduler,
                self.packet_cursor, self.acknowledged_packet_bits,
            )
        elif self.routing.packet_bits and self.routing.scheduler == "round_robin":
            served = self._round_robin_packet_service(requested)
        else:
            served, _ = allocate_downlink(self.offer, requested, self.routing.priorities, self.routing.scheduler)
        previous_withdrawn = self.withdrawn_bits
        if self.acknowledged_packet_bits:
            self.link_serviced_bps = sum(served) / dt
            self._use_packet_read_credit("total", sum(served))
            for index, amount in enumerate(served):
                self._use_packet_read_credit(index, amount)
        elif self.routing.packet_bits:
            self.link_serviced_bps = sum(served) / dt
            # Storage retains an in-flight packet until every bit is delivered.
            # A link interruption discards the transmission progress, leaving the packet queued.
            progress = [prior + current if requested > 0.0 else 0.0
                        for prior, current in zip(self.packet_progress, served, strict=True)]
            served = [self._complete_bits(bits) for bits in progress]
            self.packet_progress = [max(0.0, bits - complete)
                                    for bits, complete in zip(progress, served, strict=True)]
        previous_total = sum(queue.stored_bits for queue in self.states)
        arrivals = [offered * weight for weight in self.routing.weights]
        write_demand = [min(arrived, row[2] * dt) for arrived, row in zip(arrivals, self.rows, strict=True)]
        total_demand = sum(write_demand)
        total_write = min(total_demand, self.max_write_bps * dt)
        write_scale = total_write / total_demand if total_demand else 1.0
        self.write_limited_bits += total_demand - total_write
        for index, (queue, removed) in enumerate(zip(self.states, served, strict=True)):
            old = max(0.0, queue.stored_bits - removed)
            arrived = arrivals[index]
            passed = write_demand[index] * write_scale
            policy = self.routing.overflow
            if self.full_disk_policy is not None and self.routing.capacities[index] == self.rows[index][0]:
                policy = "drop_oldest" if self.full_disk_policy == "overwrite_oldest" else "drop_newest"
            capacity = self.routing.capacities[index]
            rejected, evicted = overflow_losses(old, passed, capacity, policy)
            if self.routing.packet_bits and evicted:
                packet = self.routing.packet_bits
                evicted = min(self._complete_bits(old), math.ceil((evicted - 1e-7) / packet) * packet)
                rejected = max(0.0, old + passed - evicted - capacity)
                if evicted:
                    self.packet_progress[index] = 0.0
            self.states[index] = OnboardStorageState(
                stored_bits=max(0.0, old + passed - rejected - evicted),
                overflow_bits=queue.overflow_bits + arrived - passed + rejected + evicted,
                downlinked_bits=queue.downlinked_bits + removed,
                overwritten_bits=queue.overwritten_bits + evicted,
            )
            self._track_initial(index, queue, self.states[index])
            self.admitted_bits += passed - rejected
            self.withdrawn_bits += removed
        self.offered_bits += offered
        self.steps += 1
        self.packet_delivered_bps = (self.withdrawn_bits - previous_withdrawn) / dt
        current_total = sum(queue.stored_bits for queue in self.states)
        lost = sum(queue.overflow_bits for queue in self.states)
        self.max_error_bits = max(self.max_error_bits, abs(
            current_total - self.initial_bits - self.offered_bits + self.withdrawn_bits + lost
        ))
        self._publish_counters()
        self._publish(now, (current_total - previous_total) / dt)

    def _publish_counters(self):
        for index, queue in enumerate(self.states, 1):
            setattr(self, f"queue_{index}_queue_bits", queue.stored_bits)
            setattr(self, f"queue_{index}_downlinked_bits", queue.downlinked_bits)
            setattr(self, f"queue_{index}_rejected_bits", queue.overflow_bits - queue.overwritten_bits)
            setattr(self, f"queue_{index}_evicted_bits", queue.overwritten_bits)
            if self.routing.packet_bits:
                setattr(self, f"queue_{index}_assembly_bits",
                        max(0.0, queue.stored_bits - self._complete_bits(queue.stored_bits)))
                setattr(self, f"queue_{index}_downlinked_packets",
                        queue.downlinked_bits / self.routing.packet_bits)

    def recorder(self, period):
        names = tuple(name for _, name in queue_counter_fields(len(self.states), self.routing.packet_bits is not None))
        return self.logger((*self._counter_names(), *names), period)
