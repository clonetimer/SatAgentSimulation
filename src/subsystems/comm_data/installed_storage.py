"""Installed storage partitions connected to the payload and native downlink."""
from dataclasses import replace
import math
from sys import float_info

from Basilisk.architecture import messaging, sysModel

from components.onboard_storage.builder import OnboardStorageState, initial_data_after_transfer, step_onboard_storage
from components.onboard_storage.schemas import OnboardStorageConfig


def partition_settings(values):
    rows = values.get("storage_partitions")
    if rows is None:
        return None
    if not isinstance(rows, (list, tuple)) or not 2 <= len(rows) <= 4:
        raise ValueError("请配置 2 至 4 个存储分区")
    for row in rows:
        if (not isinstance(row, (list, tuple)) or len(row) != 4
                or not all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in row)
                or not 0 < row[0] or row[1] > row[0]):
            raise ValueError("分区容量须大于 0，初始占用须在容量内，读写上限须为非负有限数")
    write = values.get("storage_write_partition", 1)
    read = values.get("storage_read_partition", 1)
    if any(type(index) is not int or not 1 <= index <= len(rows) for index in (write, read)):
        raise ValueError("读写分区编号须对应已配置的分区")
    return tuple(tuple(float(x) for x in row) for row in rows), write - 1, read - 1


def storage_policy(values):
    policy = values.get("storage_full_disk_policy")
    if policy is not None and policy not in ("drop_newest", "overwrite_oldest"):
        raise ValueError("请选择拒绝新数据或覆盖最早数据")
    return policy


def storage_rate_limits(values):
    limits = tuple(values.get(f"storage_max_{kind}_rate_bps") for kind in ("write", "read"))
    if any(type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0
           for limit in limits if limit is not None):
        raise ValueError("存储总读写速率上限须为非负有限数")
    if any(limit is not None for limit in limits):
        return tuple(float(limit) if limit is not None else math.inf for limit in limits)
    return None


def installed_storage_settings(values):
    settings = partition_settings(values)
    limits = storage_rate_limits(values)
    if settings is not None or (storage_policy(values) is None and limits is None):
        return settings
    capacity = float(values.get("storage_capacity_bits", 6.0e9))
    initial = float(values.get("initial_storage_bits", 0.))
    if not (math.isfinite(capacity) and 0. < capacity and 0. <= initial <= capacity):
        raise ValueError("初始占用须在存储容量内")
    # An interval cannot admit or withdraw more than the scheduled source can supply.
    return ((capacity, initial, float_info.max, float_info.max),), 0, 0


STORAGE_COUNTERS = ("written_bits", "read_bits", "rejected_bits", "overwritten_bits",
                    "initial_remaining_bits", "initial_downlinked_bits")
STORAGE_TOTAL_FIELDS = (("comm.storage.total_written_bits", "admitted_bits"),
                        ("comm.storage.total_read_bits", "withdrawn_bits"),
                        ("comm.storage.total_write_limited_bits", "write_limited_bits"))


def storage_counter_fields(count):
    return tuple((f"comm.storage.partition_{index}.{counter}", f"partition_{index}_{counter}")
                 for index in range(1, count + 1) for counter in STORAGE_COUNTERS)


class InstalledStoragePartitions(sysModel.SysModel):
    """Update per-partition occupancy from the in-task data-node messages."""

    def __init__(self, settings, data_name, offered_msg, *, full_disk_policy=None, rate_limits=None, step_s=1.0):
        super().__init__()
        self.ModelTag = "installedStoragePartitions"
        self.rows, self.write_partition, self.read_partition = settings
        self.storageCapacity = sum(row[0] for row in self.rows)
        self.data_name = data_name
        self.offered_msg = offered_msg
        self.full_disk_policy = full_disk_policy
        self.max_write_bps, self.max_read_bps = rate_limits or (math.inf, math.inf)
        self.step_s = step_s
        self.acknowledged_packet_bits = None
        self.drain_msg = None
        self.storageUnitDataOutMsg = messaging.DataStorageStatusMsg()
        self.readStorageOutMsg = messaging.DataStorageStatusMsg()
        self.base = OnboardStorageConfig(capacity_bits=self.storageCapacity)
        self._reset_state(0)

    @property
    def read_limit_bps(self):
        return min(self.partition_read_limit_bps, self.max_read_bps)

    @property
    def partition_read_limit_bps(self):
        return self.rows[self.read_partition][3]

    def addDataNodeToModel(self, message):
        self.drain_msg = message

    def Reset(self, now):
        self._reset_state(now)
        self._publish(now, 0.0)

    def _reset_state(self, now):
        self.previous_time = now
        self.packet_read_credit = {}
        self.last_credit_tick = None
        self.acknowledged_readable_bits = 0.0
        self.states = [OnboardStorageState(stored_bits=row[1]) for row in self.rows]
        self.initial_remaining = [row[1] for row in self.rows]
        self.initial_downlinked = [0.] * len(self.rows)
        self._publish_partition_counters()
        self.offered_bits = self.admitted_bits = self.withdrawn_bits = self.steps = 0
        self.write_limited_bits = 0.0
        self.evicted_bits = 0.
        self.max_error_bits = 0.0
        self.valid = True

    def UpdateState(self, now):
        dt = (now - self.previous_time) * 1e-9
        self.previous_time = now
        net = 0.0
        if dt > 0:
            offered = max(0.0, self.offered_msg.read().baudRate) * dt
            partition_write = min(offered, self.rows[self.write_partition][2] * dt)
            admitted_request = min(partition_write, self.max_write_bps * dt)
            self.write_limited_bits += partition_write - admitted_request
            requested_read = max(0.0, -self.drain_msg.read().baudRate) * dt if self.drain_msg is not None else 0.0
            if self.acknowledged_packet_bits:
                requested_read = round(requested_read / self.acknowledged_packet_bits) * self.acknowledged_packet_bits
            read_budget = (self.acknowledged_readable_bits if self.acknowledged_packet_bits
                           else self.read_limit_bps * dt)
            if requested_read > read_budget + 1e-6:
                self.valid = False
            read = min(requested_read, read_budget)
            if self.acknowledged_packet_bits:
                self._use_packet_read_credit(self.read_partition, read)
            for index in {self.write_partition, self.read_partition}:
                previous = self.states[index]
                write = admitted_request if index == self.write_partition else 0.0
                drain = min(read, previous.stored_bits) if index == self.read_partition else 0.0
                state = step_onboard_storage(
                    previous, replace(self.base, capacity_bits=self.rows[index][0]), write, drain,
                    overwrite_oldest=self.full_disk_policy == "overwrite_oldest",
                )
                self.states[index] = state
                self._track_initial(index, previous, state)
                evicted = state.overwritten_bits - previous.overwritten_bits
                if index == self.write_partition:
                    self.admitted_bits += write - (state.overflow_bits - previous.overflow_bits) + evicted
                self.evicted_bits += evicted
                self.withdrawn_bits += drain
                net += state.stored_bits - previous.stored_bits
            self.offered_bits += offered
            self.max_error_bits = max(self.max_error_bits, abs(sum(s.stored_bits for s in self.states)
                                      - (sum(row[1] for row in self.rows) + self.admitted_bits
                                         - self.withdrawn_bits - self.evicted_bits)))
            self.steps += 1
        self._publish(now, net / dt if dt else 0.0)

    def _publish(self, now, net):
        self._publish_partition_counters()
        balances = [state.stored_bits for state in self.states]
        total = messaging.DataStorageStatusMsgPayload(
            storageLevel=sum(balances), storageCapacity=self.storageCapacity, currentNetBaud=net,
        )
        for index, balance in enumerate(balances, 1):
            total.storedDataName.push_back(f"partition_{index}")
            total.storedData.push_back(balance)
        self.refresh_packet_credit = now != self.last_credit_tick
        self.last_credit_tick = now
        readable, read_capacity = self._readable(balances)
        self.acknowledged_readable_bits = readable
        read_status = messaging.DataStorageStatusMsgPayload(
            storageLevel=readable, storageCapacity=read_capacity,
        )
        read_status.storedDataName.push_back(self.data_name)
        read_status.storedData.push_back(readable)
        self.storageUnitDataOutMsg.write(total, now, self.moduleID)
        self.readStorageOutMsg.write(read_status, now, self.moduleID)

    def _readable(self, balances):
        if self.acknowledged_packet_bits:
            return self._packet_read_offer(balances[self.read_partition], self.read_limit_bps,
                                           self.read_partition), self.rows[self.read_partition][0]
        return min(balances[self.read_partition], self.max_read_bps * self.step_s), self.rows[self.read_partition][0]

    def _packet_read_offer(self, bits, max_rate, key):
        """Carry the sub-packet read allowance across integration steps."""
        packet = self.acknowledged_packet_bits
        whole = math.floor((bits + 1e-7) / packet) * packet
        if not math.isfinite(max_rate):
            return whole
        allowance = self.packet_read_credit.get(key, 0.0)
        if self.refresh_packet_credit:
            per_step = max_rate * self.step_s
            allowance = min(per_step + packet, allowance + per_step)
            self.packet_read_credit[key] = allowance
        budget = math.floor((allowance + 1e-7) / packet) * packet
        return min(whole, budget)

    def _use_packet_read_credit(self, key, bits):
        if key in self.packet_read_credit:
            self.packet_read_credit[key] = max(0.0, self.packet_read_credit[key] - bits)

    def recorder(self, period):
        return self.logger(self._counter_names(), period)

    def _track_initial(self, index, previous, updated):
        remaining, sent = initial_data_after_transfer(previous, updated, self.initial_remaining[index])
        self.initial_remaining[index] = remaining
        self.initial_downlinked[index] += sent

    def _publish_partition_counters(self):
        for index, state in enumerate(self.states, 1):
            initial = self.rows[index - 1][1]
            written = (state.stored_bits - initial) + state.downlinked_bits + state.overwritten_bits
            setattr(self, f"partition_{index}_written_bits", max(0.0, written))
            setattr(self, f"partition_{index}_read_bits", state.downlinked_bits)
            setattr(self, f"partition_{index}_rejected_bits", state.overflow_bits - state.overwritten_bits)
            setattr(self, f"partition_{index}_overwritten_bits", state.overwritten_bits)
            setattr(self, f"partition_{index}_initial_remaining_bits", self.initial_remaining[index - 1])
            setattr(self, f"partition_{index}_initial_downlinked_bits", self.initial_downlinked[index - 1])

    def _counter_names(self):
        return ("steps", "offered_bits", "admitted_bits", "withdrawn_bits", "write_limited_bits", "max_error_bits", "valid",
                *(attr for _, attr in storage_counter_fields(len(self.rows))))
