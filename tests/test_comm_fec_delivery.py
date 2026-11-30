import pytest
from Basilisk.architecture import messaging

from subsystems.comm_data import fec_delivery
from subsystems.comm_data.installed_queues import InstalledStorageQueues, QueueRouting


def mock_packet_decoder(monkeypatch, errors=0):
    def decode(_sequence, _attempt, payload_bits, _profile, _ebn0, _rate, _time, *, capture_waveform):
        return {
            "post_fec_bit_errors": errors if isinstance(errors, int) else next(errors),
            "post_fec_bit_count": payload_bits,
            "bit_errors": 0,
            "bit_count": 256,
        }
    monkeypatch.setattr(fec_delivery, "decode_packet", decode)


class Storage:
    def __init__(self, available):
        payload = messaging.DataStorageStatusMsgPayload()
        payload.storageLevel = available
        self.storageUnitDataOutMsg = messaging.DataStorageStatusMsg().write(payload)


def test_failed_packet_retries_and_remains_queued_until_ack(monkeypatch):
    errors = [1, 1, 0]
    mock_packet_decoder(monkeypatch, iter(errors))
    # One QPSK 1/2 frame per second, at most one retry per transaction.
    link = [2, 1.0, True]
    downlink = fec_delivery.FecPacketDownlink(Storage(64), "payload", 128, (64, 1, 0, 1, 1, 0, 0, 256, 0, 0, False, 0, False), lambda: link)
    downlink.UpdateState(1_000_000_000)
    assert downlink.nodeDataOutMsg.read().baudRate == 0
    assert downlink.failed_attempts == 1 and downlink.dropped_packets == 0
    link[2] = False
    downlink.UpdateState(2_000_000_000)
    assert downlink.attempted_packets == 1
    link[2] = True
    downlink.UpdateState(3_000_000_000)
    assert downlink.retransmitted_packets == downlink.dropped_packets == 1
    assert downlink.nodeDataOutMsg.read().baudRate == 0
    downlink.UpdateState(4_000_000_000)
    assert downlink.nodeDataOutMsg.read().baudRate == -64
    assert downlink.downlinkOutMsg.read().cumulativeDeliveredBits == 64
    assert downlink.attempted_packets == downlink.failed_attempts + downlink.delivered_packets == 3
    assert downlink.post_fec_bit_errors == 2
    assert downlink.post_fec_bit_count == 3 * 64


def test_packet_can_span_multiple_integration_steps(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(256), "payload", 192, (256, 1, 0, 1, 1, 0, 0, 256, 0, 0, False, 0, False), lambda: (2, 10, True))
    downlink.UpdateState(1_000_000_000)
    assert downlink.attempted_packets == 0
    assert downlink.downlinkOutMsg.read().attemptedDataRate == pytest.approx(192)
    downlink.UpdateState(2_000_000_000)
    assert downlink.attempted_packets == 1
    assert downlink.nodeDataOutMsg.read().baudRate == -256


def test_acknowledged_packets_respect_shared_read_limit_and_round_robin(monkeypatch):
    mock_packet_decoder(monkeypatch)
    rows = [(4096, 1024, 1000, 64)] * 2
    routing = QueueRouting((1, 2), (4096, 4096), (0.5, 0.5), "round_robin", "drop_newest", 256)
    offered = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    queue = InstalledStorageQueues((rows, 0, 0), routing, "payload", offered, 1,
                                   rate_limits=(1000, 64))
    downlink = fec_delivery.FecPacketDownlink(queue, "payload", 384, (256, 1, 0, 1, 1, 0, 0, 256, 0, 0, False, 0, False), lambda: (2, 10, True))
    queue.addDataNodeToModel(downlink.nodeDataOutMsg)
    queue.Reset(0)
    for step in range(13):
        now = step * 1_000_000_000
        downlink.UpdateState(now)
        queue.UpdateState(now)
    assert queue.valid
    assert sum(state.downlinked_bits for state in queue.states) == downlink.delivered_bits == 768
    assert [state.downlinked_bits for state in queue.states] == [512, 256]


@pytest.mark.parametrize("errors,feedback_field", [(0, "ack"), (1, "nack")])
def test_feedback_waits_until_arrival(monkeypatch, errors, feedback_field):
    mock_packet_decoder(monkeypatch, errors)
    downlink = fec_delivery.FecPacketDownlink(Storage(64), "payload", 128, (64, 1, .25, .5, 1, 0, 0, 256, 0, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(1_000_000_000)
    assert downlink.attempted_packets == 1
    assert downlink.ack_count == downlink.nack_count == downlink.delivered_bits == 0
    downlink.UpdateState(1_500_000_000)
    assert getattr(downlink, f"first_{feedback_field}_time_s") == 1.25
    assert downlink.delivered_bits == (0 if errors else 64)
    assert downlink.retransmitted_packets == errors
    if errors:
        assert downlink.first_retransmission_time_s == 1.25


def test_timeout_retries_and_late_feedback_cannot_release_storage(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(64), "payload", 128, (64, 1, .75, .25, 1, 0, 0, 256, 0, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(1_000_000_000)
    downlink.UpdateState(2_500_000_000)
    assert downlink.first_timeout_time_s == downlink.first_retransmission_time_s == 1.25
    assert downlink.last_timeout_time_s == 2.5
    assert downlink.timeout_count == 2 and downlink.dropped_packets == 1
    assert downlink.ack_count == downlink.delivered_bits == 0


def test_feedback_lost_at_end_of_contact_times_out_without_sending(monkeypatch):
    mock_packet_decoder(monkeypatch)
    link = [2, 10, True]
    downlink = fec_delivery.FecPacketDownlink(Storage(64), "payload", 128, (64, 0, .25, .5, 1, 0, 0, 256, 0, 0, False, 0, False), lambda: link)
    downlink.UpdateState(1_000_000_000)
    link[2] = False
    downlink.UpdateState(1_300_000_000)
    link[2] = True
    downlink.UpdateState(1_500_000_000)
    assert downlink.first_timeout_time_s == 1.5 and downlink.dropped_packets == 1
    assert downlink.ack_count == downlink.retransmitted_packets == downlink.delivered_bits == 0


def test_selective_repeat_retries_only_failed_sequence(monkeypatch):
    mock_packet_decoder(monkeypatch, iter((1, 0, 0, 0)))
    storage = Storage(3 * 64)
    downlink = fec_delivery.FecPacketDownlink(storage, "payload", 1280, (64, 1, .5, 1, 3, 0, 0, 256, 0, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(850_000_000)
    assert downlink.peak_waiting_feedback_packets == 3
    assert downlink.ack_count == 2 and downlink.last_ack_sequence == 3
    assert downlink.last_nack_sequence == downlink.last_retransmission_sequence == 1
    assert downlink.first_retransmission_time_s == pytest.approx(.6)
    assert downlink.window_slots_used == 3  # The unresolved head still anchors the window.
    storage.storageUnitDataOutMsg.write(messaging.DataStorageStatusMsgPayload(storageLevel=64))
    downlink.UpdateState(1_250_000_000)
    assert downlink.last_ack_sequence == 1
    assert downlink.ack_count == 3 and downlink.delivered_bits == 3 * 64
    assert downlink.retransmitted_packets == 1 and downlink.attempted_packets == 4
    assert downlink.window_slots_used == 0


def test_each_packet_times_out_on_its_own_deadline(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(3 * 64), "payload", 1280, (64, 1, .75, .25, 3, 0, 0, 256, 0, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(400_000_000)
    assert downlink.timeout_count == downlink.retransmitted_packets == 1
    assert downlink.last_timeout_sequence == downlink.last_retransmission_sequence == 1
    assert downlink.first_retransmission_time_s == pytest.approx(.35)
    assert downlink.waiting_feedback_packets == 2
    downlink.UpdateState(570_000_000)
    assert downlink.timeout_count == 3 and downlink.last_timeout_sequence == 3
    assert downlink.ack_count == downlink.delivered_bits == 0


def test_ground_buffers_later_packets_until_failed_head_is_retried(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(3 * 64), "payload", 1280, (64, 1, .5, 1, 3, 1, 0, 256, 0, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(500_000_000)
    assert downlink.receiver.delivered_bits == 0
    assert downlink.receiver.buffered_packets == downlink.receiver.peak_buffered_packets == 2
    assert downlink.receiver.first_buffer_time_s == pytest.approx(.2)
    downlink.UpdateState(700_000_000)
    assert downlink.last_retransmission_sequence == 1
    assert downlink.receiver.first_delivery_time_s == pytest.approx(.7)
    assert downlink.receiver.last_delivered_sequence == 3
    assert downlink.receiver.delivered_bits == 3 * 64 and downlink.receiver.buffered_packets == 0
    assert downlink.ack_count == 1


def test_ack_loss_counts_duplicate_only_once_and_does_not_redeliver(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(64), "payload", 1280, (64, 1, .25, .5, 1, 0, 1, 256, 0, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(600_000_000)
    assert downlink.receiver.delivered_bits == 64 and downlink.receiver.lost_acks == 1
    assert downlink.ack_count == 0 and downlink.timeout_count == 1
    downlink.UpdateState(700_000_000)
    assert downlink.last_retransmission_sequence == 1 and downlink.receiver.duplicate_packets == 1
    assert downlink.receiver.first_duplicate_time_s == pytest.approx(.7)
    assert downlink.receiver.last_delivery_time_s == pytest.approx(.1)
    assert downlink.receiver.delivered_bits == 64
    assert downlink.ack_count == 0
    downlink.UpdateState(1_000_000_000)
    assert downlink.ack_count == 1
    assert downlink.receiver.delivered_bits == downlink.delivered_bits == 64


def test_exhausted_ack_loss_does_not_rename_received_payload(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(64), "payload", 1280, (64, 0, .25, .5, 1, 0, 1, 256, 0, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(2_000_000_000)
    assert downlink.dropped_packets == downlink.attempted_packets == 1
    assert downlink.delivered_bits == 0
    assert downlink.receiver.delivered_bits == 64 and downlink.receiver.skipped_packets == 0


def test_terminal_missing_packet_releases_ground_buffer():
    receiver = fec_delivery.GroundPacketReceiver(64)
    receiver.receive(2, .2)
    receiver.receive(2, .3)
    assert receiver.duplicate_packets == receiver.buffered_packets == 1
    assert receiver.delivered_packets == 0
    assert not receiver.abandon(1, .5)
    assert receiver.skipped_packets == receiver.delivered_packets == 1
    assert receiver.last_delivered_sequence == 2 and receiver.last_delivery_time_s == .5


def test_full_ground_buffer_keeps_old_packets_and_admits_next_packet():
    receiver = fec_delivery.GroundPacketReceiver(64, capacity=1)
    assert receiver.receive(2, .1) == "ack"
    assert receiver.receive(3, .2) == "nack"
    assert receiver.receive(2, .25) == "ack"
    assert receiver.buffered_packets == receiver.overflow_packets == receiver.duplicate_packets == 1
    assert receiver.first_overflow_time_s == .2
    assert receiver.receive(1, .3) == "ack"
    assert receiver.buffered_packets == 0 and receiver.delivered_packets == 2
    assert receiver.receive(3, .4) == "ack"
    assert receiver.delivered_packets == 3


def test_ground_timeout_is_per_gap_and_does_not_restart_for_later_arrivals():
    receiver = fec_delivery.GroundPacketReceiver(64, gap_wait_s=.2)
    receiver.receive(4, .1)
    receiver.receive(5, .2)
    assert receiver.gap_deadline == pytest.approx(.3)
    receiver.expire_gap()
    assert receiver.first_skip_time_s == pytest.approx(.3)
    assert receiver.gap_deadline == pytest.approx(.5)
    assert receiver.receive(1, .4) == "expired"
    assert receiver.duplicate_packets == receiver.delivered_packets == 0
    assert receiver.late_packets == receiver.gap_timeout_packets == 1
    assert receiver.receive(2, .45) == "ack"
    assert receiver.gap_deadline == pytest.approx(.65)
    receiver.expire_gap()
    assert receiver.delivered_packets == 3 and receiver.last_delivered_sequence == 5
    assert receiver.last_skip_time_s == pytest.approx(.65)


def test_receiver_gap_timer_advances_after_contact_ends(monkeypatch):
    mock_packet_decoder(monkeypatch)
    link = [2, 10, True]
    downlink = fec_delivery.FecPacketDownlink(Storage(128), "payload", 1280, (64, 1, .4, 1, 2, 0, 0, 2, .15, 1, False, 0, False),
                                             lambda: link)
    downlink.UpdateState(250_000_000)
    assert downlink.receiver.buffered_packets == 1
    link[2] = False
    downlink.UpdateState(450_000_000)
    assert downlink.receiver.first_skip_time_s == pytest.approx(.35)
    assert downlink.receiver.first_delivery_time_s == pytest.approx(.35)
    assert downlink.receiver.gap_timeout_packets == 1
    assert downlink.receiver.skipped_packets == downlink.receiver.delivered_packets == 1


def test_retransmitted_packet_arriving_after_ground_timeout_is_rejected(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(128), "payload", 1280, (64, 2, .4, 1, 2, 1, 0, 2, .15, 0, False, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(1_000_000_000)
    assert downlink.receiver.first_skip_time_s == pytest.approx(.35)
    assert downlink.receiver.first_late_time_s == pytest.approx(.6)
    assert downlink.receiver.last_late_sequence == 1
    assert downlink.receiver.late_packets == downlink.dropped_packets == 1
    assert downlink.receiver.duplicate_packets == 0
    assert downlink.ack_count == downlink.retransmitted_packets == 1
    assert downlink.delivered_bits == downlink.receiver.delivered_bits == 64


def test_receive_window_blocks_new_packets_until_ack_but_allows_retry(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(8 * 64), "payload", 1280,
                                             (64, 1, .5, 1, 4, 1, 0, 1, 0, 0, True, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(800_000_000)
    assert downlink.flow_paused and downlink.first_flow_pause_time_s == pytest.approx(.2)
    assert downlink.first_retransmission_time_s == pytest.approx(.6)
    assert downlink.last_retransmission_sequence == 1 and downlink.next_sequence == 3
    assert downlink.receiver.buffered_packets == 0 and downlink.receiver.delivered_packets == 2
    assert downlink.advertised_buffer_free_packets == 0
    assert downlink.receiver.peak_buffered_packets == 1 and downlink.receiver.overflow_packets == 0
    downlink.UpdateState(1_250_000_000)
    assert not downlink.flow_paused and downlink.next_sequence == 4
    assert downlink.first_flow_resume_time_s == pytest.approx(1.2)
    assert downlink.advertised_window_right_sequence == 4


def test_receiver_timeout_advertises_freed_window_without_data_ack(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(8 * 64), "payload", 1280,
                                             (64, 1, .5, 1, 4, 0, 0, 1, .15, 1, True, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(800_000_000)
    assert downlink.receiver.first_skip_time_s == pytest.approx(.35)
    assert downlink.flow_paused and downlink.advertised_window_right_sequence == 2
    downlink.UpdateState(900_000_000)
    assert downlink.first_flow_resume_time_s == pytest.approx(.85)
    assert downlink.advertised_window_right_sequence == 4
    assert downlink.ack_count == 1


def test_zero_cache_allows_in_order_send_after_lost_ack_exhausts_retries(monkeypatch):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(8 * 64), "payload", 1280,
                                             (64, 0, .25, .5, 4, 0, 1, 0, 0, 0, True, 0, False),
                                             lambda: (2, 10, True))
    downlink.UpdateState(1_000_000_000)
    assert downlink.first_flow_pause_time_s == pytest.approx(.1)
    assert downlink.first_flow_resume_time_s == pytest.approx(.85)
    assert downlink.receiver.delivered_packets == 2 and downlink.receiver.overflow_packets == 0
    assert downlink.dropped_packets == 1


@pytest.mark.parametrize("probe_interval", [0, 1.1])
def test_lost_reopening_advertisement_preserves_ack_and_requires_probe(monkeypatch, probe_interval):
    mock_packet_decoder(monkeypatch)
    downlink = fec_delivery.FecPacketDownlink(Storage(8 * 64), "payload", 1280,
                                             (64, 1, .5, 1, 4, 1, 0, 1, 0, 0, True, probe_interval, True),
                                             lambda: (2, 10, True))
    downlink.UpdateState(1_250_000_000)
    assert downlink.receiver.buffered_packets == 0 and downlink.receiver.delivered_packets == 2
    assert downlink.first_window_reopen_loss_time_s == pytest.approx(1.2)
    assert downlink.ack_count == 2 and downlink.flow_paused
    assert downlink.next_sequence == 3 and downlink.window_probe_count == 0
    downlink.UpdateState(1_900_000_000)
    assert downlink.receiver.overflow_packets == 0 and downlink.retransmitted_packets == 1
    if probe_interval:
        assert downlink.first_window_probe_time_s == pytest.approx(1.3)
        assert downlink.first_window_probe_reply_time_s == pytest.approx(1.8)
        assert downlink.first_flow_resume_time_s == pytest.approx(1.8)
        assert downlink.window_probe_count == downlink.window_probe_recovery_count == 1
        assert downlink.receiver.delivered_packets == 3
    else:
        assert downlink.flow_paused and downlink.receiver.delivered_packets == 2
        assert downlink.window_probe_count == downlink.flow_resume_count == 0


def test_probe_reply_lost_outside_contact_is_retried(monkeypatch):
    mock_packet_decoder(monkeypatch)
    link = [2, 10, True]
    downlink = fec_delivery.FecPacketDownlink(Storage(8 * 64), "payload", 1280,
                                             (64, 1, .5, 1, 4, 1, 0, 1, 0, 0, True, 1.1, True),
                                             lambda: link)
    downlink.UpdateState(1_400_000_000)
    assert downlink.window_probe_count == 1
    link[2] = False
    downlink.UpdateState(2_500_000_000)
    assert downlink.window_probe_count == 1 and downlink.window_probe_reply_count == 0
    assert downlink.flow_paused
    link[2] = True
    downlink.UpdateState(3_050_000_000)
    assert downlink.window_probe_count == 2 and downlink.window_probe_reply_count == 1
    assert downlink.last_window_probe_time_s == pytest.approx(2.5)
    assert downlink.first_flow_resume_time_s == pytest.approx(3)


def test_queue_switch_keeps_the_original_queue_until_ack(monkeypatch):
    mock_packet_decoder(monkeypatch)
    rows = [(1024, 1024, 0, 1024)] * 2
    routing = QueueRouting((1, 2), (1024, 1024), (0.5, 0.5), "strict_priority", "drop_newest")
    offered = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    queue = InstalledStorageQueues((rows, 0, 0), routing, "payload", offered, 1)
    downlink = fec_delivery.FecPacketDownlink(
        queue, "payload", 256, (64, 1, 2.25, 3, 8, 0, 0, 256, 0, 0, False, 0, False),
        lambda: (2, 10, True),
    )
    queue.addDataNodeToModel(downlink.nodeDataOutMsg)
    queue.Reset(0)

    def tick(second):
        now = second * 1_000_000_000
        downlink.UpdateState(now)
        queue.UpdateState(now)
        sent = [state.downlinked_bits for state in queue.states]
        assert sum(sent) == downlink.delivered_bits == downlink.removed_bits
        assert [state.stored_bits for state in queue.states] == [1024 - bits for bits in sent]
        assert queue.valid and queue.max_error_bits == 0
        return sent

    assert tick(1) == [0, 0]
    assert queue.waiting_acks == [2, 0]
    queue.request_queue(2)
    assert tick(2) == [0, 0]
    assert queue.waiting_acks == [2, 2]
    assert tick(3) == [64, 0]
    assert queue.waiting_acks == [1, 4]
    queue.request_queue(0)
    assert tick(4) == [128, 64]
    assert queue.waiting_acks == [2, 3]
    assert tick(5) == [128, 192]
    assert tick(6) == [192, 256]
    assert downlink.retransmitted_packets == downlink.dropped_packets == 0


def test_round_robin_schedules_new_packets_without_moving_pending_acknowledgements(monkeypatch):
    mock_packet_decoder(monkeypatch)
    rows = [(1024, 1024, 0, 1024)] * 2
    routing = QueueRouting((1, 2), (1024, 1024), (0.5, 0.5), "strict_priority", "drop_newest")
    offered = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    queue = InstalledStorageQueues((rows, 0, 0), routing, "payload", offered, 1)
    downlink = fec_delivery.FecPacketDownlink(
        queue, "payload", 256, (64, 1, 2.25, 3, 8, 0, 0, 256, 0, 0, False, 0, False),
        lambda: (2, 10, True),
    )
    queue.addDataNodeToModel(downlink.nodeDataOutMsg)
    queue.Reset(0)

    def tick(second):
        now = second * 1_000_000_000
        downlink.UpdateState(now)
        queue.UpdateState(now)
        sent = [state.downlinked_bits for state in queue.states]
        assert sent[0] + sent[1] == downlink.delivered_bits
        assert [state.stored_bits for state in queue.states] == [1024 - bits for bits in sent]
        assert queue.valid and queue.max_error_bits == 0
        return sent

    assert tick(1) == [0, 0]
    assert queue.waiting_acks == [2, 0]
    queue.request_queue(0, scheduler="round_robin")
    assert tick(2) == [0, 0]
    assert queue.scheduler_policy == 1 and queue.waiting_acks == [3, 1]
    assert tick(3) == [64, 0]
    assert tick(4) == [192, 0]
    first_round_robin = tick(5)
    assert first_round_robin[0] > 192 and first_round_robin[1] > 0
    assert queue.waiting_acks[1] > 0

    queue.request_queue(0)
    assert queue.scheduler_policy == 0
    tick(6)
    tick(7)
    settled = tick(8)
    assert settled[1] > first_round_robin[1]
    assert queue.waiting_acks[1] == 0
    assert tick(9)[1] == settled[1]
    assert downlink.retransmitted_packets == downlink.dropped_packets == 0


@pytest.mark.parametrize("queued", [False, True])
def test_storage_read_permission_preserves_existing_packet_acknowledgements(monkeypatch, queued):
    from subsystems.comm_data.installed_storage import InstalledStoragePartitions

    mock_packet_decoder(monkeypatch)
    rows = ((4096, 2048, 256, 256), (4096, 2048, 256, 256))
    offered = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    if queued:
        routing = QueueRouting((1, 2), (4096, 4096), (0.5, 0.5), "strict_priority", "drop_newest")
        storage = InstalledStorageQueues((rows, 0, 0), routing, "payload", offered, 1)
    else:
        storage = InstalledStoragePartitions((rows, 0, 0), "payload", offered)
    downlink = fec_delivery.FecPacketDownlink(
        storage, "payload", 256, (64, 1, 2.25, 3, 8, 0, 0, 256, 0, 0, False, 0, False),
        lambda: (2, 10, True),
    )
    storage.addDataNodeToModel(downlink.nodeDataOutMsg)
    storage.Reset(0)

    def tick(t):
        downlink.UpdateState(t * 1_000_000_000)
        storage.UpdateState(t * 1_000_000_000)
        assert storage.valid and storage.max_error_bits == 0
        assert storage.withdrawn_bits == downlink.delivered_bits
        return storage.partition_1_read_bits

    assert tick(1) == 0
    first_sequence = downlink.next_sequence
    assert first_sequence > 1
    storage.set_partition_permissions(1, read_enabled=False, write_enabled=False)
    offered.write(messaging.DataNodeUsageMsgPayload(baudRate=100))
    for t in range(2, 6):
        tick(t)
    assert storage.partition_1_read_bits > 0
    assert storage.partition_1_write_denied_bits == (200 if queued else 400)
    assert storage.partition_1_written_bits == 0
    assert storage.partition_2_written_bits == (200 if queued else 0)
    assert downlink.next_sequence > first_sequence if queued else downlink.next_sequence == first_sequence
    closed_read = storage.partition_1_read_bits
    tick(6)
    assert storage.partition_1_read_bits == closed_read
    storage.set_partition_permissions(1, read_enabled=True, write_enabled=True)
    for t in range(7, 12):
        tick(t)
    assert storage.partition_1_read_bits > closed_read
    assert storage.partition_1_written_bits > 0


@pytest.mark.parametrize("queued", [False, True])
def test_storage_fifo_range_caps_new_packet_admission_and_preserves_existing_acknowledgements(monkeypatch, queued):
    from subsystems.comm_data.installed_storage import InstalledStoragePartitions

    mock_packet_decoder(monkeypatch)
    rows = ((4096, 2048, 0, 256), (4096, 2048, 0, 256))
    offered = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    if queued:
        routing = QueueRouting((1, 2), (4096, 4096), (0.5, 0.5), "strict_priority", "drop_newest")
        storage = InstalledStorageQueues((rows, 0, 0), routing, "payload", offered, 1)
    else:
        storage = InstalledStoragePartitions((rows, 0, 0), "payload", offered)
    downlink = fec_delivery.FecPacketDownlink(
        storage, "payload", 256, (64, 1, 2.25, 3, 8, 0, 0, 256, 0, 0, False, 0, False),
        lambda: (2, 10, True),
    )
    storage.addDataNodeToModel(downlink.nodeDataOutMsg)
    storage.Reset(0)

    def tick(t):
        downlink.UpdateState(t * 1_000_000_000)
        storage.UpdateState(t * 1_000_000_000)
        assert storage.valid and storage.max_error_bits == 0
        assert storage.withdrawn_bits == downlink.delivered_bits

    tick(1)
    assert downlink.next_sequence == 3  # Two older packets await confirmation.
    with pytest.raises(ValueError, match="整包长度"):
        storage.set_read_range(1, 65)
    storage.set_read_range(1, 128)
    for t in range(2, 9):
        tick(t)
    assert storage.partition_1_range_limit_bits == 128
    assert storage.partition_1_range_remaining_bits == 0
    assert storage.partition_1_read_bits == 2 * 64 + 128
    assert storage.partition_1_read_bits + storage.states[0].stored_bits == 2048
    if queued:
        assert storage.partition_2_read_bits > 0
    storage.set_read_range(1, None)
    for t in range(9, 14):
        tick(t)
    assert storage.partition_1_read_bits > 256
