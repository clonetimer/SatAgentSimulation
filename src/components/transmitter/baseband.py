"""Short normalized I/Q observations of the selected downlink mode."""
from functools import lru_cache
import math

import numpy as np

from . import fec
from .modcod import PROFILES


SYMBOLS = 128
SAMPLES_PER_SYMBOL = 4
PREFIX = "comm.waveform."


@lru_cache(maxsize=3)
def _frame_mask(profile, bits_per_symbol):
    pattern = fec.RATE_THREE_QUARTERS if profile == 3 else fec.RATE_HALF
    return fec.puncture_mask(SYMBOLS * bits_per_symbol, pattern)


def observe_symbols(profile, ebn0_db, rng, payload=None, *, capture_waveform=True,
                    residual_offset_hz=0., symbol_rate_hz=None):
    """Transmit and decode one convolutionally encoded frame."""
    bits_per_symbol = 1 if profile == 1 else 2
    information_bits_per_symbol = PROFILES[profile - 1][1]
    mask = _frame_mask(profile, bits_per_symbol)
    size = len(mask) - fec.TAIL_BITS
    if payload is None:
        information = rng.integers(0, 2, size)
    else:
        information = np.zeros(size, dtype=payload.dtype)
        information[:len(payload)] = payload
    payload_size = size if payload is None else len(payload)
    bits = fec.encode(information, mask).reshape(SYMBOLS, bits_per_symbol)
    symbols = (1.0 - 2.0 * bits[:, 0]).astype(complex)
    if bits_per_symbol == 2:
        symbols = (symbols + 1j * (1.0 - 2.0 * bits[:, 1])) / math.sqrt(2.0)
    tx = np.repeat(symbols, SAMPLES_PER_SYMBOL)
    if residual_offset_hz:
        if not (symbol_rate_hz and math.isfinite(symbol_rate_hz) and symbol_rate_hz > 0
                and math.isfinite(residual_offset_hz)):
            raise ValueError("频偏必须有限，符号率必须为正")
        # Each short burst is phase aligned at its beginning. The residual
        # offset, after any receiver correction, rotates the baseband samples.
        cycles_per_sample = residual_offset_hz / (SAMPLES_PER_SYMBOL * symbol_rate_hz)
        tx *= np.exp(2j * np.pi * cycles_per_sample * np.arange(tx.size))
    # A rectangular matched filter averages those samples. Scale the input
    # noise so decision-point Es/N0 uses the nominal code rate in the link
    # budget. Short-frame termination bits are excluded from the BER payload.
    esn0 = information_bits_per_symbol * 10.0 ** (max(-300.0, min(300.0, ebn0_db)) / 10.0)
    noise_std = math.sqrt(SAMPLES_PER_SYMBOL / (2.0 * esn0))
    rx = tx + noise_std * (rng.standard_normal(tx.size) + 1j * rng.standard_normal(tx.size))
    decisions = rx.reshape(SYMBOLS, SAMPLES_PER_SYMBOL).mean(axis=1)
    soft_bits = decisions.real.reshape(-1, 1)
    if bits_per_symbol == 2:
        soft_bits = np.column_stack((soft_bits, decisions.imag))
    errors = int(np.count_nonzero(bits != (soft_bits < 0)))
    recovered = fec.decode(soft_bits.ravel(), mask)
    post_errors = int(np.count_nonzero(information[:payload_size] != recovered[:payload_size]))
    result = {
        PREFIX + "bit_errors": errors, PREFIX + "bit_count": bits.size, PREFIX + "ber": errors / bits.size,
        PREFIX + "post_fec_bit_errors": post_errors, PREFIX + "post_fec_bit_count": payload_size,
        PREFIX + "post_fec_ber": post_errors / payload_size,
    }
    if capture_waveform:
        result.update({
            PREFIX + "tx_i": tx.real.tolist(), PREFIX + "tx_q": tx.imag.tolist(),
            PREFIX + "rx_i": rx.real.tolist(), PREFIX + "rx_q": rx.imag.tolist(),
            PREFIX + "constellation_i": decisions.real.tolist(), PREFIX + "constellation_q": decisions.imag.tolist(),
        })
    return result


def add_waveform_observations(rows):
    """Sample the recorded link; preserve its data rate and queue accounting."""
    frames = errors = bits = 0
    post_errors = post_bits = 0
    for row in rows:
        profile = row.get("comm.transmitter.modcod_profile", 0)
        ebn0_db = row.get("comm.link_budget.predicted_ebn0_db")
        rate = row.get("comm.transmitter.modcod_rate_bps", 0)
        if (not row.get("comm.link_budget.link_active") or not profile or not rate
                or ebn0_db is None or not math.isfinite(ebn0_db)):
            continue
        tick = round(row["time_s"] * 1e9)
        rng = np.random.default_rng(tick)
        row.update(observe_symbols(profile, ebn0_db, rng))
        row[PREFIX + "sample_rate_hz"] = SAMPLES_PER_SYMBOL * rate / PROFILES[profile - 1][1]
        frames += 1
        errors += row[PREFIX + "bit_errors"]
        bits += row[PREFIX + "bit_count"]
        post_errors += row[PREFIX + "post_fec_bit_errors"]
        post_bits += row[PREFIX + "post_fec_bit_count"]
    return {
        "frames": frames, "bit_errors": errors, "bit_count": bits, "ber": errors / bits if bits else None,
        "post_fec_bit_errors": post_errors, "post_fec_bit_count": post_bits,
        "post_fec_ber": post_errors / post_bits if post_bits else None,
        "scope": "diagnostic_short_frames_coherent_awgn_with_fec",
    }
