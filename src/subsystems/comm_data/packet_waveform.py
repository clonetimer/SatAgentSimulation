"""Capture a selected business packet from the link's actual decode path."""
from bisect import bisect_left

import numpy as np

from components.transmitter.baseband import PREFIX, SAMPLES_PER_SYMBOL, SYMBOLS, observe_symbols
from components.transmitter.fec import TAIL_BITS
from components.transmitter.modcod import PROFILES, WAVEFORM_KEY


ATTEMPTS_FIELD = PREFIX + "packet_attempts"
ARRAY_FIELDS = ("tx_i", "tx_q", "rx_i", "rx_q", "constellation_i", "constellation_q")
BER_FIELDS = ("bit_errors", "bit_count", "post_fec_bit_errors", "post_fec_bit_count")
PACKET_FIELDS = ("packet_sequence", "attempt", "packet_tx_end_s")


def selected_waveform_packet(values):
    if not values.get(WAVEFORM_KEY):
        return None
    sequence = values.get("downlink_waveform_packet_sequence", 1)
    if type(sequence) is not int or sequence < 1:
        raise ValueError("记录的业务包序号须为正整数")
    return sequence


def decode_packet(sequence, attempt, packet_bits, profile, ebn0, rate, time, *, capture_waveform=True):
    # The traffic model stores quantities of data. Give each packet a
    # repeatable payload, and use independent channel noise on each attempt.
    payload = np.random.default_rng([sequence, 0]).integers(0, 2, packet_bits)
    noise = np.random.default_rng([sequence, attempt])
    efficiency = PROFILES[profile - 1][1]
    frame_bits = int(SYMBOLS * efficiency) - TAIL_BITS
    result = dict.fromkeys(BER_FIELDS, 0)
    if capture_waveform:
        result.update({
            "packet_sequence": sequence, "attempt": attempt, "packet_tx_end_s": time, "profile": profile,
            "sample_rate_hz": SAMPLES_PER_SYMBOL * rate / efficiency,
            "frame_count": (packet_bits + frame_bits - 1) // frame_bits,
            **{key: [] for key in ARRAY_FIELDS},
        })
    for offset in range(0, packet_bits, frame_bits):
        frame = observe_symbols(profile, ebn0, noise, payload[offset:offset + frame_bits],
                                capture_waveform=capture_waveform)
        if capture_waveform:
            for key in ARRAY_FIELDS:
                result[key].extend(frame[PREFIX + key])
        for key in BER_FIELDS:
            result[key] += frame[PREFIX + key]
    result["ber"] = result["bit_errors"] / result["bit_count"]
    result["post_fec_ber"] = result["post_fec_bit_errors"] / result["post_fec_bit_count"]
    return result


def attach_packet_waveforms(rows, sequence, attempts):
    """Keep every attempt, even when several complete between telemetry samples."""
    indices = set()
    if rows and attempts:
        times = [row["time_s"] for row in rows]
        for record in attempts:
            index = min(bisect_left(times, record["packet_tx_end_s"] - 1e-12), len(rows) - 1)
            row = rows[index]
            row.setdefault(ATTEMPTS_FIELD, []).append(record)
            for key in (*PACKET_FIELDS, *BER_FIELDS, "ber", "post_fec_ber"):
                row[PREFIX + key] = record[key]
            indices.add(index)
    return {"scope": "business_packet", "packet_sequence": sequence,
            "attempt_count": len(attempts), "row_indices": sorted(indices)}
