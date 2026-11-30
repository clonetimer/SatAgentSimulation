"""Work-conserving queue scheduling against the native downlink's actual drain."""
import math

from components.data_queue.multi_queue import SCHEDULERS, allocate_downlink, overflow_losses
from components.onboard_storage.builder import OnboardStorageState
from .configuration import QueueRouting, normalize_queue_weights, queue_routing  # noqa: F401
from .installed_storage import InstalledStoragePartitions


QUEUE_POLICY_FIELDS = (
    ("comm.data_queue.selection_available", "queue_selection_available"),
    ("comm.data_queue.requested_queue", "requested_queue"),
    ("comm.data_queue.active_queue", "active_queue"),
    ("comm.data_queue.scheduler_policy", "scheduler_policy"),
    ("comm.data_queue.routing_override", "routing_override"),
)


QUEUE_COUNTERS = ("queue_bits", "downlinked_bits", "rejected_bits", "evicted_bits", "priority", "write_fraction")


def queue_counter_fields(count, packet_mode=False):
    counters = (*QUEUE_COUNTERS, "assembly_bits", "downlinked_packets") if packet_mode else QUEUE_COUNTERS
    fields = tuple((f"comm.data_queue.stream_{index}.{counter}", f"queue_{index}_{counter}")
                   for index in range(1, count + 1) for counter in counters)
    if packet_mode:
        fields += (("comm.data_queue.packet_delivered_bps", "packet_delivered_bps"),
                   ("comm.data_queue.link_serviced_bps", "link_serviced_bps"))
    fields += tuple((f"comm.data_queue.stream_{index}.waiting_ack_packets", f"queue_{index}_waiting_ack_packets")
                    for index in range(1, count + 1))
    return fields + QUEUE_POLICY_FIELDS


class InstalledStorageQueues(InstalledStoragePartitions):
    """Each FIFO is backed by one partition; only the selected receiver's drain is served."""

    def __init__(self, settings, routing, data_name, offered_msg, step_s, *, full_disk_policy=None, rate_limits=None):
        self.routing = routing
        super().__init__(settings, data_name, offered_msg, full_disk_policy=full_disk_policy,
                         rate_limits=rate_limits, step_s=step_s)

    @property
    def partition_read_limit_bps(self):
        return sum(row[3] for row in self.rows)

    @property
    def queue_selection_available(self):
        return len(self.rows)

    @property
    def scheduler_policy(self):
        if self.active_queue:
            return 2
        return int(self.active_scheduler == "round_robin")

    def request_queue(self, queue, *, scheduler="strict_priority"):
        if not 0 <= queue <= len(self.rows):
            raise ValueError(f"当前会话仅配置了 {len(self.rows)} 条下传队列")
        if scheduler not in SCHEDULERS:
            raise ValueError("请选择优先级调度或轮询调度")
        if queue and scheduler != "strict_priority":
            raise ValueError("轮询调度需要启用自动选择队列")
        self.requested_queue = queue
        self.pending_scheduler = scheduler
        if self.acknowledged_packet_bits:
            # The radio keeps the old packets; only new reservations see this policy.
            self.active_queue = queue
            self.active_scheduler = self.pending_scheduler

    def request_routing(self, *, priorities=None, weights=None, restore=False):
        if restore:
            new_priorities, new_weights = self.routing.priorities, self.routing.weights
        else:
            if not isinstance(priorities, (list, tuple)) or not isinstance(weights, (list, tuple)):
                raise ValueError("请同时填写各队列的优先级和分流权重")
            if len(priorities) != len(self.rows) or len(weights) != len(self.rows):
                raise ValueError(f"须为已配置的 {len(self.rows)} 条队列分别填写优先级和权重")
            if any(type(priority) is not int or not 1 <= priority <= 4 for priority in priorities):
                raise ValueError("下传优先级须为 1 至 4 的整数")
            new_priorities = tuple(priorities)
            new_weights = normalize_queue_weights(weights)
        self.pending_priorities = new_priorities
        self.weights = new_weights
        self.routing_override = not restore
        if self.acknowledged_packet_bits:
            self.priorities = new_priorities

    def _eligible_packet_offer(self):
        return [self.read_allowance(index - 1, bits)
                if self.read_permissions[index - 1] and self.active_queue in (0, index) else 0.0
                for index, bits in enumerate(self.offer, 1)]

    @property
    def packet_admission_slots(self):
        offered = sum(self._eligible_packet_offer())
        return int(min(offered, self.packet_offer_budget) // self.acknowledged_packet_bits)

    def reserve_packet(self):
        """Choose and reserve the original queue once, when a sequence is assigned."""
        packet = self.acknowledged_packet_bits
        available = self._eligible_packet_offer()
        served, self.packet_cursor = allocate_downlink(
            available, packet, self.priorities, self.active_scheduler, self.packet_cursor, packet,
        )
        index = served.index(packet)
        self.offer[index] -= packet
        self.packet_offer_budget -= packet
        self.reserved_bits[index] += packet
        self.consume_read_range(index, packet)
        self._use_packet_read_credit(index, packet)
        self._use_packet_read_credit("total", packet)
        return index

    def acknowledge_packet(self, index):
        self.confirmed_bits[index] += self.acknowledged_packet_bits

    def release_packet(self, index):
        self.reserved_bits[index] -= self.acknowledged_packet_bits

    def record_waiting_acks(self, queues):
        self.waiting_acks = [0] * len(self.rows)
        for index in queues:
            self.waiting_acks[index] += 1

    def _readable(self, balances):
        if self.acknowledged_packet_bits:
            self.offer = [self._packet_read_offer(max(0.0, balance - reserved), row[3], index)
                          for index, (balance, reserved, row) in enumerate(
                              zip(balances, self.reserved_bits, self.rows, strict=True))]
            self.packet_offer_budget = self._packet_read_offer(sum(self.offer), self.max_read_bps, "total")
            return self.packet_admission_slots * self.acknowledged_packet_bits, self.storageCapacity
        balances = [balance if self.read_permissions[index - 1] and self.active_queue in (0, index) else 0.0
                    for index, balance in enumerate(balances, 1)]
        balances = [self.read_allowance(index, balance) for index, balance in enumerate(balances)]
        if self.routing.packet_bits:
            balances = [max(0.0, self._complete_bits(balance) - progress)
                        for balance, progress in zip(balances, self.packet_progress, strict=True)]
        self.offer = [min(balance, row[3] * self.step_s)
                      for balance, row in zip(balances, self.rows, strict=True)]
        self.readable_bits = min(sum(self.offer), self.max_read_bps * self.step_s)
        return self.readable_bits, self.storageCapacity

    def _reset_state(self, now):
        super()._reset_state(now)
        self.requested_queue = self.active_queue = 0
        self.pending_scheduler = self.active_scheduler = self.routing.scheduler
        self.priorities = self.pending_priorities = self.routing.priorities
        self.weights = self.routing.weights
        self.routing_override = False
        self.initial_bits = sum(row[1] for row in self.rows)
        self.packet_progress = [0.0] * len(self.rows)
        self.reserved_bits = [0] * len(self.rows)
        self.confirmed_bits = [0] * len(self.rows)
        self.waiting_acks = [0] * len(self.rows)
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
            self.priorities, "round_robin", next_cursor, packet,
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
        previous_withdrawn = self.withdrawn_bits
        if self.acknowledged_packet_bits:
            served = self.confirmed_bits
            self.confirmed_bits = [0] * len(self.rows)
            for index, amount in enumerate(served):
                self.reserved_bits[index] -= amount
            self.link_serviced_bps = sum(served) / dt
        else:
            requested = max(0.0, -self.drain_msg.read().baudRate) * dt if self.drain_msg is not None else 0.0
            if requested > self.readable_bits + 1e-6:
                self.valid = False
            requested = min(requested, self.readable_bits)
            if self.routing.packet_bits and self.active_scheduler == "round_robin":
                served = self._round_robin_packet_service(requested)
            else:
                served, _ = allocate_downlink(self.offer, requested, self.priorities, self.active_scheduler)
        if self.routing.packet_bits and not self.acknowledged_packet_bits:
            self.link_serviced_bps = sum(served) / dt
            # Storage retains an in-flight packet until every bit is delivered.
            # A link interruption discards the transmission progress, leaving the packet queued.
            progress = [prior + current if requested > 0.0 else 0.0
                        for prior, current in zip(self.packet_progress, served, strict=True)]
            served = [self._complete_bits(bits) for bits in progress]
            self.packet_progress = [max(0.0, bits - complete)
                                    for bits, complete in zip(progress, served, strict=True)]
        previous_total = sum(queue.stored_bits for queue in self.states)
        arrivals = [offered * weight for weight in self.weights]
        write_demand = []
        for index, (arrived, row) in enumerate(zip(arrivals, self.rows, strict=True)):
            enabled = self.write_permissions[index]
            if not enabled:
                self.write_denied_bits[index] += arrived
            write_demand.append(min(arrived, row[2] * dt) if enabled else 0.0)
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
            packet = self.acknowledged_packet_bits or self.routing.packet_bits
            if packet and evicted:
                # In-flight data still occupies storage and cannot be overwritten before feedback.
                evictable = max(0.0, old - self.reserved_bits[index])
                whole_bits = math.floor((evictable + 1e-7) / packet) * packet
                evicted = min(whole_bits, math.ceil((evicted - 1e-7) / packet) * packet)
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
            if not self.acknowledged_packet_bits and removed:
                self.consume_read_range(index, removed)
            self.withdrawn_bits += removed
        self.offered_bits += offered
        self.steps += 1
        self.packet_delivered_bps = (self.withdrawn_bits - previous_withdrawn) / dt
        current_total = sum(queue.stored_bits for queue in self.states)
        lost = sum(queue.overflow_bits for queue in self.states)
        self.max_error_bits = max(self.max_error_bits, abs(
            current_total - self.initial_bits - self.offered_bits + self.withdrawn_bits + lost
        ))
        self.priorities = self.pending_priorities
        self._publish_counters()
        # Serve the offer already published to the radio before advertising the new selection.
        if (self.active_queue, self.active_scheduler) != (self.requested_queue, self.pending_scheduler):
            self.packet_progress = [0.0] * len(self.rows)
            self.active_queue = self.requested_queue
            self.active_scheduler = self.pending_scheduler
        self._publish(now, (current_total - previous_total) / dt)

    def _publish_counters(self):
        for index, queue in enumerate(self.states, 1):
            setattr(self, f"queue_{index}_priority", self.priorities[index - 1])
            setattr(self, f"queue_{index}_write_fraction", self.weights[index - 1])
            setattr(self, f"queue_{index}_queue_bits", queue.stored_bits)
            setattr(self, f"queue_{index}_downlinked_bits", queue.downlinked_bits)
            setattr(self, f"queue_{index}_rejected_bits", queue.overflow_bits - queue.overwritten_bits)
            setattr(self, f"queue_{index}_evicted_bits", queue.overwritten_bits)
            setattr(self, f"queue_{index}_waiting_ack_packets", self.waiting_acks[index - 1])
            if self.routing.packet_bits:
                setattr(self, f"queue_{index}_assembly_bits",
                        max(0.0, queue.stored_bits - self._complete_bits(queue.stored_bits)))
                setattr(self, f"queue_{index}_downlinked_packets",
                        queue.downlinked_bits / self.routing.packet_bits)

    def recorder(self, period):
        names = tuple(name for _, name in queue_counter_fields(len(self.states), self.routing.packet_bits is not None))
        return self.logger((*self._counter_names(), *names), period)
