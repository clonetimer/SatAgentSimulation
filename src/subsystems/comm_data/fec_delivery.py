"""Packet delivery driven by decoded payload bits from the baseband channel."""
from collections import deque
from dataclasses import dataclass
import heapq
import math

from Basilisk.architecture import messaging, sysModel
from components.transmitter.baseband import SYMBOLS
from components.transmitter.fec import TAIL_BITS
from components.transmitter.modcod import FEC_DELIVERY_KEY, PROFILES
from .ground_packet_receiver import COUNTERS as RECEIVER_COUNTERS, DETAILS as RECEIVER_DETAILS, GroundPacketReceiver
from .packet_waveform import decode_packet, selected_waveform_packet


COUNTERS = (
    "pre_fec_bit_errors", "pre_fec_bit_count",
    "post_fec_bit_errors", "post_fec_bit_count", "attempted_packets", "retransmitted_packets",
    "failed_attempts", "dropped_packets", "delivered_packets", "delivered_bits",
    "ack_count", "nack_count", "timeout_count",
    "window_slots_used", "waiting_feedback_packets", "peak_waiting_feedback_packets",
    "flow_paused", "flow_pause_count", "flow_resume_count",
    "window_probe_count", "window_probe_reply_count", "window_probe_recovery_count",
    "window_reopen_loss_count",
)
EVENTS = ("ack", "nack", "timeout", "retransmission")
TIMED_EVENTS = (*EVENTS, "flow_pause", "flow_resume", "window_probe", "window_probe_reply", "window_reopen_loss")
TIMES = tuple(f"{span}_{event}_time_s" for event in TIMED_EVENTS for span in ("first", "last"))
SEQUENCES = tuple(f"last_{event}_sequence" for event in EVENTS)
FLOW_WINDOW = ("advertised_buffer_free_packets", "advertised_window_right_sequence")


@dataclass
class Packet:
    sequence: int
    retries: int = 0
    resolved: bool = False


def delivery_settings(values, queue_packets=None):
    packet = queue_packets or values.get("downlink_packet_size_bits", 256)
    retries = values.get("downlink_max_retransmissions", 10)
    if values.get(FEC_DELIVERY_KEY):
        selected_waveform_packet(values)
        if type(packet) not in (int, float) or not math.isfinite(packet) or packet < 1 or int(packet) != packet:
            raise ValueError("业务纠错的分包长度须为正整数")
        if type(retries) is not int or retries < 0:
            raise ValueError("业务纠错的最大重传次数须为非负整数")
        delay = values.get("downlink_feedback_delay_s", 0.0)
        timeout = values.get("downlink_retransmission_timeout_s", 1.0)
        if not all(type(value) in (int, float) and math.isfinite(value) for value in (delay, timeout)):
            raise ValueError("确认延时与重传超时须为有限数值")
        if delay < 0 or timeout <= 0:
            raise ValueError("确认延时须大于等于零，重传超时须大于零")
        window = values.get("downlink_window_size", 1)
        if type(window) is not int or not 1 <= window <= 256:
            raise ValueError("下传窗口大小须为 1 至 256 个包")
        first_failure = values.get("downlink_fail_first_sequence", 0)
        ack_loss = values.get("downlink_lose_first_ack_sequence", 0)
        if not all(type(value) is int and value >= 0 for value in (first_failure, ack_loss)):
            raise ValueError("故障包序号须为非负整数，0 表示关闭")
        capacity = values.get("downlink_ground_buffer_packets", 256)
        gap_wait = values.get("downlink_ground_gap_wait_s", 0.0)
        missing = values.get("downlink_missing_sequence", 0)
        if type(capacity) is not int or not 0 <= capacity <= 256:
            raise ValueError("地面乱序缓存上限须为 0 至 256 个包")
        if type(gap_wait) not in (int, float) or not math.isfinite(gap_wait) or gap_wait < 0:
            raise ValueError("缺包等待超时须为非负有限数值，0 表示关闭")
        if type(missing) is not int or missing < 0:
            raise ValueError("持续丢失包序号须为非负整数，0 表示关闭")
        flow_control = values.get("downlink_ground_flow_control", False)
        if type(flow_control) is not bool:
            raise ValueError("地面接收流控须为启用或关闭")
        probe_interval = values.get("downlink_window_probe_interval_s", 0.0)
        drop_reopen = values.get("downlink_drop_first_window_reopen", False)
        if (type(probe_interval) not in (int, float) or not math.isfinite(probe_interval)
                or (probe_interval != 0 and probe_interval < 0.000001)):
            raise ValueError("零窗口探测间隔须为 0 或至少 0.000001 秒")
        if type(drop_reopen) is not bool:
            raise ValueError("首次恢复窗口通告丢失须为启用或关闭")
        if not flow_control and (probe_interval or drop_reopen):
            raise ValueError("零窗口探测和通告丢失工况须先启用地面接收流控")
        return (int(packet), retries, delay, timeout, window, first_failure, ack_loss, capacity,
                gap_wait, missing, flow_control, probe_interval, drop_reopen)
    return None


def delivery_trace(log, index, backlog):
    result = {f"comm.fec.{key}": int(getattr(log, key)[index]) for key in COUNTERS}
    for key in TIMES:
        time = float(getattr(log, key)[index])
        result[f"comm.fec.{key}"] = time if time >= 0 else None
    for key in SEQUENCES:
        sequence = int(getattr(log, key)[index])
        result[f"comm.fec.{key}"] = sequence if sequence > 0 else None
    for key in FLOW_WINDOW:
        value = int(getattr(log, key)[index])
        result[f"comm.fec.{key}"] = value if value >= 0 else None
    bits = result["comm.fec.post_fec_bit_count"]
    result["comm.fec.post_fec_ber"] = result["comm.fec.post_fec_bit_errors"] / bits if bits else None
    bits = result["comm.fec.pre_fec_bit_count"]
    result["comm.fec.pre_fec_ber"] = result["comm.fec.pre_fec_bit_errors"] / bits if bits else None
    result["comm.fec.backlog_bits"] = backlog
    for key in (*RECEIVER_COUNTERS, *RECEIVER_DETAILS):
        value = getattr(log, f"ground_{key}")[index]
        result[f"comm.ground_rx.{key}"] = (float(value) if key.endswith("_time_s") else int(value)) if value >= 0 else None
    return result


class FecPacketDownlink(sysModel.SysModel):
    """Own ACK/retry accounting and send only acknowledged payload to storage."""

    def __init__(self, storage, data_name, request_bps, settings, link, *, available_rate=None, waveform_packet=None):
        super().__init__()
        self.ModelTag = "fecPacketDownlink"
        self.storage = storage
        self.reader = getattr(storage, "readStorageOutMsg", storage.storageUnitDataOutMsg)
        self.data_name = data_name
        self.request_bps = request_bps
        (self.packet_bits, self.retries, self.feedback_delay, self.timeout, self.window_size,
         self.first_failure, self.ack_loss, self.ground_capacity, self.ground_gap_wait,
         self.missing_sequence, self.flow_control, self.probe_interval, self.drop_reopen) = settings
        if hasattr(storage, "readStorageOutMsg"):
            storage.acknowledged_packet_bits = self.packet_bits
        self.link = link
        self.available_rate = available_rate
        self.waveform_packet = waveform_packet
        self.nodeDataOutMsg = messaging.DataNodeUsageMsg()
        self.downlinkOutMsg = messaging.DownlinkHandlingMsg()
        self.Reset(0)

    def setBitRateRequest(self, rate):
        self.request_bps = rate

    def getBitRateRequest(self):
        return self.request_bps

    def getPacketSizeBits(self):
        return self.packet_bits

    def getMaxRetransmissions(self):
        return self.retries

    def recorder(self, period):
        return self.logger((*COUNTERS, *TIMES, *SEQUENCES, *FLOW_WINDOW,
                            *(f"ground_{key}" for key in (*RECEIVER_COUNTERS, *RECEIVER_DETAILS))), period)

    def Reset(self, now):
        self.previous = now
        self.window = deque()
        self.ready = deque()
        self.feedback = []
        self.window_updates = deque()
        self.retry_window_update = False
        self.probe_due = math.inf
        self.sending = None
        self.next_sequence = 1
        self.unresolved = 0
        self.unsettled_acks = 0
        self.removed_bits = 0
        self.retained_received_packets = 0
        self.receiver = GroundPacketReceiver(self.packet_bits, self.ground_capacity, self.ground_gap_wait)
        self.progress = 0.0
        self.inflight_profile = 0
        self.air_bits = 0.0
        self.packet_waveforms = []
        for key in COUNTERS:
            setattr(self, key, 0)
        for key in TIMES:
            setattr(self, key, -1.0)
        for key in SEQUENCES:
            setattr(self, key, 0)
        right, free = self.receiver.advertise_window() if self.flow_control else (-1, -1)
        self.advertised_window_right_sequence = right
        self.advertised_buffer_free_packets = free
        self._publish_receiver()

    def _publish_receiver(self):
        for key in (*RECEIVER_COUNTERS, *RECEIVER_DETAILS):
            setattr(self, f"ground_{key}", getattr(self.receiver, key))

    def _record(self, event, time, packet=None):
        first = f"first_{event}_time_s"
        if getattr(self, first) < 0:
            setattr(self, first, time)
        setattr(self, f"last_{event}_time_s", time)
        if packet is not None:
            setattr(self, f"last_{event}_sequence", packet.sequence)

    def _apply_window(self, advertisement, time, *, probe_reply=False):
        if advertisement is None:
            return
        right, free = advertisement
        if (self.drop_reopen and not probe_reply and not self.window_reopen_loss_count
                and self.flow_paused and right >= self.next_sequence > self.advertised_window_right_sequence):
            # Suppress the opening advertisement without suppressing an accompanying data ACK.
            self.window_reopen_loss_count += 1
            self._record("window_reopen_loss", time)
            return
        if right > self.advertised_window_right_sequence:
            self.advertised_window_right_sequence = right
            self.advertised_buffer_free_packets = free
        elif right == self.advertised_window_right_sequence:
            self.advertised_buffer_free_packets = min(self.advertised_buffer_free_packets, free)
        if self.flow_paused and self.next_sequence <= self.advertised_window_right_sequence:
            self.flow_paused = 0
            self.probe_due = math.inf
            self.flow_resume_count += 1
            self.window_probe_recovery_count += int(probe_reply)
            self._record("flow_resume", time)

    def _notify_window_change(self, time):
        if self.flow_control:
            advertisement = self.receiver.advertise_window()
            if advertisement[0] > self.advertised_window_right_sequence:
                self.window_updates.append((time + self.feedback_delay, advertisement, False))

    def _probe_window(self, time):
        self.window_probe_count += 1
        self._record("window_probe", time)
        self.probe_due = time + self.probe_interval
        self.window_updates.append((time + self.feedback_delay, self.receiver.advertise_window(), True))

    def _resolve(self, packet):
        packet.resolved = True
        self.unresolved -= 1
        while self.window and self.window[0].resolved:
            self.window.popleft()

    def _receive(self, active):
        time, _, event, deadline, packet, advertisement = heapq.heappop(self.feedback)
        if event != "timeout" and not active:
            heapq.heappush(self.feedback, (deadline, packet.sequence, "timeout", deadline, packet, None))
            return 0, 0
        feedback = "nack" if event == "expired" else event
        self._record(feedback, time, packet)
        setattr(self, feedback + "_count", getattr(self, feedback + "_count") + 1)
        if event == "ack":
            self._apply_window(advertisement, time)
            self._resolve(packet)
            self.unsettled_acks += 1
            return 1, 0
        if event != "expired" and packet.retries < self.retries:
            packet.retries += 1
            self.ready.append(packet)
            return 0, 0
        if self.receiver.abandon(packet.sequence, time):
            # An unconfirmed copy remains in storage, but cannot be offered under a new
            # sequence after it has already reached the ground.
            self.retained_received_packets += 1
        self._notify_window_change(time)
        self._resolve(packet)
        return 0, 1

    def _next_packet(self, slots, cursor):
        if self.ready:
            packet = self.ready.popleft()
            self.retransmitted_packets += 1
            self._record("retransmission", cursor, packet)
            return packet
        if len(self.window) < self.window_size and self.unresolved < slots:
            if self.flow_control and self.next_sequence > self.advertised_window_right_sequence:
                if not self.flow_paused:
                    self.flow_paused = 1
                    self.flow_pause_count += 1
                    self._record("flow_pause", cursor)
                    if self.probe_interval:
                        self.probe_due = cursor + self.probe_interval
                return None
            packet = Packet(self.next_sequence)
            self.next_sequence += 1
            self.window.append(packet)
            self.unresolved += 1
            return packet
        return None

    def UpdateState(self, now):
        cursor = self.previous * 1e-9
        end = now * 1e-9
        dt = (now - self.previous) * 1e-9
        self.previous = now
        profile, ebn0, active = self.link()
        rate = max(0.0, self.available_rate() if self.available_rate else self.request_bps)
        active = bool(active and profile and math.isfinite(ebn0) and rate > 0)
        if active and self.retry_window_update:
            self.retry_window_update = False
            self._notify_window_change(cursor)
        available = max(0.0, float(self.reader.read().storageLevel))
        slots = int((available + 1e-7) // self.packet_bits)
        total = max(0.0, float(self.storage.storageUnitDataOutMsg.read().storageLevel))
        unretired_slots = int((total + 1e-7) // self.packet_bits) - self.retained_received_packets
        if self.inflight_profile != profile or not active:
            self.progress = 0.0
            self.inflight_profile = profile
        used = delivered = failed = dropped = attempts = 0
        count = errors = pre_count = pre_errors = 0
        removed = min(slots, self.unsettled_acks)
        self.unsettled_acks -= removed
        slots -= removed
        if active:
            steps = int(SYMBOLS * PROFILES[profile - 1][1])
            frame_bits = steps - TAIL_BITS
            frames = math.ceil(self.packet_bits / frame_bits)
            air_packet = frames * steps
        while True:
            next_feedback = self.feedback[0][0] if self.feedback else math.inf
            next_update = self.window_updates[0][0] if self.window_updates else math.inf
            gap_deadline = self.receiver.gap_deadline
            sendable_slots = min(slots, unretired_slots - removed - self.unsettled_acks)
            next_probe = (max(cursor, self.probe_due)
                          if active and self.flow_paused and sendable_slots > self.unresolved else math.inf)
            if gap_deadline <= min(cursor, end, next_feedback, next_update):
                self.receiver.expire_gap()
                self._notify_window_change(gap_deadline)
                continue
            if next_update <= min(cursor, end, next_feedback):
                time, advertisement, probe_reply = self.window_updates.popleft()
                if active:
                    if probe_reply:
                        self.window_probe_reply_count += 1
                        self._record("window_probe_reply", time)
                    self._apply_window(advertisement, time, probe_reply=probe_reply)
                elif not probe_reply:
                    self.retry_window_update = True
                continue
            if next_feedback <= min(cursor, end, next_update) + 1e-12:
                confirmed, exhausted = self._receive(active)
                delivered += confirmed
                dropped += exhausted
                if confirmed and slots:
                    self.unsettled_acks -= 1
                    removed += 1
                    slots -= 1
                if exhausted and self.retained_received_packets:
                    unretired_slots = (int((total + 1e-7) // self.packet_bits)
                                       - self.retained_received_packets)
                continue
            if next_probe <= min(cursor, end, next_update, next_feedback, gap_deadline):
                self._probe_window(next_probe)
                continue
            if end - cursor <= 1e-12:
                break
            if active and self.sending is None and slots:
                self.sending = self._next_packet(sendable_slots, cursor)
                if self.sending is None and self.flow_paused and sendable_slots > self.unresolved:
                    next_probe = max(cursor, self.probe_due)
            boundary = min(end, next_feedback, gap_deadline, next_update, next_probe)
            if not active or self.sending is None or not slots:
                cursor = boundary
                continue
            portion = min((boundary - cursor) * rate, air_packet - self.progress)
            used += portion
            cursor += portion / rate
            self.progress += portion
            if self.progress + 1e-7 < air_packet:
                cursor = boundary
                continue
            self.progress = 0.0
            attempts += 1
            packet = self.sending
            capture = packet.sequence == self.waveform_packet
            decoded = decode_packet(packet.sequence, packet.retries + 1, self.packet_bits,
                                    profile, ebn0, rate, cursor, capture_waveform=capture)
            bit_errors = decoded["post_fec_bit_errors"]
            count += decoded["post_fec_bit_count"]
            pre_count += decoded["bit_count"]
            pre_errors += decoded["bit_errors"]
            errors += bit_errors
            arrival = cursor + self.feedback_delay
            deadline = cursor + self.timeout
            failed_decode = (bool(bit_errors) or packet.sequence == self.missing_sequence
                             or (packet.sequence == self.first_failure and not packet.retries))
            failed += int(failed_decode)
            feedback = "nack"
            ack_lost = False
            if not failed_decode:
                feedback = self.receiver.receive(packet.sequence, cursor)
                ack_lost = (feedback == "ack" and packet.sequence == self.ack_loss
                            and self.receiver.lost_acks == 0)
                self.receiver.lost_acks += int(ack_lost)
            if capture:
                decoded["receiver_feedback"] = feedback
                self.packet_waveforms.append(decoded)
            event = feedback if arrival <= deadline and not ack_lost else "timeout"
            event_time = deadline if event == "timeout" else arrival
            advertisement = self.receiver.advertise_window() if event == "ack" and self.flow_control else None
            heapq.heappush(self.feedback, (event_time, packet.sequence, event, deadline, packet, advertisement))
            self.peak_waiting_feedback_packets = max(self.peak_waiting_feedback_packets, len(self.feedback))
            self.sending = None
        self.window_slots_used = len(self.window)
        self.waiting_feedback_packets = len(self.feedback)
        self._publish_receiver()
        self.air_bits += used
        self.delivered_packets += delivered
        self.delivered_bits += delivered * self.packet_bits
        self.removed_bits += removed * self.packet_bits
        self.attempted_packets += attempts
        self.failed_attempts += failed
        self.dropped_packets += dropped
        self.post_fec_bit_count += count
        self.post_fec_bit_errors += errors
        self.pre_fec_bit_count += pre_count
        self.pre_fec_bit_errors += pre_errors

        status = messaging.DownlinkHandlingMsgPayload()
        status.linkActive = int(active)
        status.dataName = self.data_name
        status.packetSizeBits = self.packet_bits
        status.maxRetransmissions = self.retries
        status.timeStep = dt
        status.availableDataBits = available
        status.estimatedRemainingDataBits = max(0., available - removed * self.packet_bits)
        status.bitRateRequest = rate
        if dt > 0:
            status.attemptedDataRate = used / dt
            status.deliveredDataRate = delivered * self.packet_bits / dt
            status.droppedDataRate = dropped * self.packet_bits / dt
        status.ber = errors / count if count else 0.0
        status.per = failed / attempts if attempts else 0.0
        status.cumulativeAttemptedBits = self.air_bits
        status.cumulativeDeliveredBits = self.delivered_bits
        status.cumulativeRemovedBits = self.removed_bits
        status.cumulativeDroppedBits = self.dropped_packets * self.packet_bits
        status.storageRemovalRate = removed * self.packet_bits / dt if dt > 0 else 0.0
        status.ebN0_dB = ebn0 if active else 0.0
        self.downlinkOutMsg.write(status, now, self.moduleID)
        node = messaging.DataNodeUsageMsgPayload()
        node.dataName = self.data_name
        node.baudRate = -status.storageRemovalRate
        self.nodeDataOutMsg.write(node, now, self.moduleID)
