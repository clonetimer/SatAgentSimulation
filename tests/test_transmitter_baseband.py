import numpy as np
import pytest

from components.transmitter import fec
from components.transmitter.baseband import PREFIX, SAMPLES_PER_SYMBOL, SYMBOLS, add_waveform_observations, observe_symbols


def test_convolutional_encoder_impulse_response_and_puncturing():
    information = np.array([1, 0, 0])
    mother = fec.puncture_mask(18, fec.RATE_HALF)
    punctured = fec.puncture_mask(12, fec.RATE_THREE_QUARTERS)
    expected = np.array([1, 1, 0, 1, 0, 0, 1, 1, 1, 1, 1, 0, 1, 1, 0, 0, 0, 0])
    np.testing.assert_array_equal(fec.encode(information, mother), expected)
    sent = fec.encode(information, punctured)
    np.testing.assert_array_equal(sent, expected[punctured.ravel()])
    soft_bits = (1 - 2 * sent).astype(float)
    soft_bits[0] *= -0.1
    np.testing.assert_array_equal(fec.decode(soft_bits, punctured), information)


@pytest.mark.parametrize("profile,bits_per_symbol,information_bits", [(1, 1, 58), (2, 2, 122), (3, 2, 186)])
def test_coherent_baseband_round_trip(profile, bits_per_symbol, information_bits):
    strong = observe_symbols(profile, 40, np.random.default_rng(42))
    weak = observe_symbols(profile, -12, np.random.default_rng(42))
    assert strong[PREFIX + "tx_i"] == weak[PREFIX + "tx_i"]
    assert strong[PREFIX + "tx_q"] == weak[PREFIX + "tx_q"]
    assert len(strong[PREFIX + "rx_i"]) == SYMBOLS * SAMPLES_PER_SYMBOL
    assert len(strong[PREFIX + "constellation_i"]) == SYMBOLS
    assert len(set(zip(strong[PREFIX + "tx_i"], strong[PREFIX + "tx_q"]))) == 2 ** bits_per_symbol
    assert strong[PREFIX + "bit_count"] == SYMBOLS * bits_per_symbol
    assert strong[PREFIX + "post_fec_bit_count"] == information_bits
    assert strong[PREFIX + "ber"] == 0 < weak[PREFIX + "ber"]
    assert weak[PREFIX + "ber"] == weak[PREFIX + "bit_errors"] / weak[PREFIX + "bit_count"]
    assert strong[PREFIX + "post_fec_ber"] == 0 < weak[PREFIX + "post_fec_ber"]
    assert weak[PREFIX + "post_fec_ber"] == weak[PREFIX + "post_fec_bit_errors"] / information_bits


@pytest.mark.parametrize("profile", [1, 2, 3])
def test_soft_decoding_reduces_errors_at_moderate_loss(profile):
    frames = [observe_symbols(profile, 3, np.random.default_rng(seed)) for seed in range(16)]
    assert sum(row[PREFIX + "post_fec_ber"] for row in frames) < sum(row[PREFIX + "ber"] for row in frames)


def test_inactive_link_does_not_publish_a_constellation_or_zero_ber():
    frame = {"time_s": 12, "comm.link_budget.link_active": True,
             "comm.transmitter.modcod_profile": 2, "comm.transmitter.modcod_rate_bps": 10_000,
             "comm.link_budget.predicted_ebn0_db": 1}
    inactive = dict(frame, **{"comm.link_budget.link_active": False})
    rows = [frame, inactive]
    summary = add_waveform_observations(rows)
    assert frame[PREFIX + "sample_rate_hz"] == 40_000
    assert PREFIX + "ber" not in inactive
    assert PREFIX + "post_fec_ber" not in inactive
    assert summary["frames"] == 1 and summary["ber"] == frame[PREFIX + "ber"]
    assert summary["post_fec_ber"] == frame[PREFIX + "post_fec_ber"]
