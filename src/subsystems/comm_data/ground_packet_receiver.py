"""Receive one logical downlink stream across ground contacts."""
import math

COUNTERS = (
    "buffered_packets", "peak_buffered_packets", "duplicate_packets", "delivered_packets",
    "delivered_bits", "skipped_packets", "lost_acks", "overflow_packets", "gap_timeout_packets",
    "late_packets",
)
DETAILS = (
    "first_delivery_time_s", "last_delivery_time_s", "first_buffer_time_s",
    "first_duplicate_time_s", "last_delivered_sequence",
    "first_overflow_time_s", "first_skip_time_s", "last_skip_time_s", "last_skipped_sequence",
    "first_late_time_s", "last_late_sequence",
)


class GroundPacketReceiver:
    def __init__(self, packet_bits, capacity=256, gap_wait_s=0.0):
        self.packet_bits = packet_bits
        self.capacity = capacity
        self.gap_wait_s = gap_wait_s
        self.next_sequence = 1
        self.highest_seen = 0
        self.gap_sequence = 0
        self.gap_deadline = math.inf
        self.buffer = set()
        self.abandoned = set()
        self.skipped = set()
        for key in COUNTERS:
            setattr(self, key, 0)
        for key in DETAILS:
            setattr(self, key, -1)

    def advertise_window(self):
        """The next in-order packet does not require an out-of-order slot."""
        return self.next_sequence + self.capacity, self.capacity - len(self.buffer)

    def receive(self, sequence, time):
        if sequence in self.skipped or sequence in self.abandoned:
            self.late_packets += 1
            self.last_late_sequence = sequence
            if self.first_late_time_s < 0:
                self.first_late_time_s = time
            return "expired"
        if sequence < self.next_sequence or sequence in self.buffer:
            self.duplicate_packets += 1
            if self.first_duplicate_time_s < 0:
                self.first_duplicate_time_s = time
            return "ack"
        self.highest_seen = max(self.highest_seen, sequence)
        if sequence != self.next_sequence and len(self.buffer) >= self.capacity:
            self.overflow_packets += 1
            if self.first_overflow_time_s < 0:
                self.first_overflow_time_s = time
            self._update_gap(time)
            return "nack"
        self.buffer.add(sequence)
        if sequence != self.next_sequence and self.first_buffer_time_s < 0:
            self.first_buffer_time_s = time
        self._drain(time)
        return "ack"

    def abandon(self, sequence, time):
        """Advance past an exhausted gap. Return whether the packet had arrived."""
        if sequence in self.skipped or sequence in self.abandoned:
            return False
        if sequence < self.next_sequence or sequence in self.buffer:
            return True
        self.abandoned.add(sequence)
        self._drain(time)
        return False

    def expire_gap(self):
        self.gap_timeout_packets += 1
        self.abandon(self.next_sequence, self.gap_deadline)

    def _update_gap(self, time):
        if self.gap_wait_s and self.next_sequence <= self.highest_seen:
            if self.gap_sequence != self.next_sequence:
                self.gap_sequence = self.next_sequence
                self.gap_deadline = time + self.gap_wait_s
        else:
            self.gap_sequence = 0
            self.gap_deadline = math.inf

    def _drain(self, time):
        while self.next_sequence in self.buffer or self.next_sequence in self.abandoned:
            if self.next_sequence in self.buffer:
                self.buffer.remove(self.next_sequence)
                self.delivered_packets += 1
                self.delivered_bits += self.packet_bits
                self.last_delivered_sequence = self.next_sequence
                if self.first_delivery_time_s < 0:
                    self.first_delivery_time_s = time
                self.last_delivery_time_s = time
            else:
                self.abandoned.remove(self.next_sequence)
                self.skipped.add(self.next_sequence)
                self.skipped_packets += 1
                self.last_skipped_sequence = self.next_sequence
                self.last_skip_time_s = time
                if self.first_skip_time_s < 0:
                    self.first_skip_time_s = time
            self.next_sequence += 1
        self.buffered_packets = len(self.buffer)
        self.peak_buffered_packets = max(self.peak_buffered_packets, self.buffered_packets)
        self._update_gap(time)
