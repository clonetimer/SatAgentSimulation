import csv
import json

from Basilisk.architecture import messaging
import pytest

from sat_sim.dataset_writer import write_trace_csv, write_jsonl
from subsystems.comm_data.fec_delivery import COUNTERS, FecPacketDownlink, delivery_settings
from subsystems.comm_data.packet_waveform import ARRAY_FIELDS, ATTEMPTS_FIELD, attach_packet_waveforms, decode_packet


@pytest.mark.parametrize("ebn0,feedback", [(30, "ack"), (-8, "nack")])
def test_business_packet_waveform_drives_receiver_feedback(ebn0, feedback):
    class Storage:
        storageUnitDataOutMsg = messaging.DataStorageStatusMsg().write(
            messaging.DataStorageStatusMsgPayload(storageLevel=256))

    settings = delivery_settings({"rf_fec_delivery_enabled": True, "rf_waveform_enabled": True})
    link = FecPacketDownlink(Storage(), "payload", 384, settings, lambda: (2, ebn0, True), waveform_packet=1)
    link.UpdateState(1_000_000_000)
    attempt, = link.packet_waveforms
    assert attempt["packet_sequence"] == attempt["attempt"] == 1
    assert attempt["post_fec_bit_count"] == link.post_fec_bit_count == 256
    assert attempt["post_fec_bit_errors"] == link.post_fec_bit_errors
    assert attempt["receiver_feedback"] == feedback
    assert (link.receiver.delivered_bits == 256) == (feedback == "ack")
    assert len(attempt["rx_i"]) == 1536 and len(attempt["constellation_i"]) == 384


def test_same_packet_payload_and_all_attempts_survive_both_exports(tmp_path):
    attempts = [decode_packet(7, number, 256, 2, 10, 384, time)
                for number, time in [(1, .1), (2, .2)]]
    first, second = attempts
    assert first["tx_i"] == second["tx_i"] and first["tx_q"] == second["tx_q"]
    assert first["rx_i"] != second["rx_i"]
    rows = [{"time_s": 0}, {"time_s": 1}]
    manifest = attach_packet_waveforms(rows, 7, attempts)
    assert manifest["row_indices"] == [1] and manifest["attempt_count"] == 2
    assert rows[1]["comm.waveform.packet_sequence"] == 7
    jsonl = write_jsonl(tmp_path / "telemetry.jsonl", rows)
    assert json.loads(jsonl.read_text().splitlines()[1])[ATTEMPTS_FIELD] == attempts
    output = write_trace_csv(tmp_path / "telemetry.csv", rows)
    with output.open(newline="") as file:
        row = list(csv.DictReader(file))[1]
    metadata = json.loads(row[ATTEMPTS_FIELD])
    for index, attempt in enumerate(metadata, 1):
        for key in ARRAY_FIELDS:
            prefix = f"comm.waveform.attempt_{index}.{key}."
            columns = sorted((column for column in row if column.startswith(prefix)),
                             key=lambda column: int(column.rsplit(".", 1)[1]))
            attempt[key] = [sample for column in columns for sample in json.loads(row[column])]
    assert metadata == attempts


def test_noisy_link_decodes_every_packet_identically_with_or_without_capture():
    class Storage:
        storageUnitDataOutMsg = messaging.DataStorageStatusMsg().write(
            messaging.DataStorageStatusMsgPayload(storageLevel=16 * 256))

    settings = delivery_settings({"rf_fec_delivery_enabled": True, "downlink_max_retransmissions": 1})
    links = [FecPacketDownlink(Storage(), "payload", 3840, settings, lambda: (2, 1.4, True),
                               waveform_packet=sequence)
             for sequence in (None, 7)]
    baseline, recorded = links
    for link in links:
        link.UpdateState(2_000_000_000)
    assert [getattr(baseline, key) for key in COUNTERS] == [getattr(recorded, key) for key in COUNTERS]
    assert baseline.pre_fec_bit_errors > baseline.post_fec_bit_errors > 0
    assert baseline.retransmitted_packets > 0
    assert baseline.post_fec_bit_count == baseline.attempted_packets * 256
    assert baseline.receiver.delivered_bits == recorded.receiver.delivered_bits > 0
    assert not baseline.packet_waveforms
    assert {attempt["packet_sequence"] for attempt in recorded.packet_waveforms} == {7}
