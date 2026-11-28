"""Terminated rate-1/2 convolutional code with optional rate-3/4 puncturing."""

import numpy as np

try:
    from numba import njit
except ModuleNotFoundError as exc:
    if exc.name != "numba":
        raise

    def njit(*, cache=False):
        return lambda function: function


TAIL_BITS = 6
GENERATORS = (0o171, 0o133)
RATE_HALF = np.ones((1, 2), dtype=bool)
# Each row selects the transmitted generator outputs for one trellis step.
RATE_THREE_QUARTERS = np.array([[True, True], [False, True], [True, False]])

_STATES = np.arange(1 << TAIL_BITS)
_PREDECESSORS = np.column_stack((_STATES >> 1, (_STATES >> 1) | (1 << (TAIL_BITS - 1))))
_REGISTERS = (_PREDECESSORS << 1) | (_STATES[:, None] & 1)
_OUTPUT_BITS = np.array([
    [(register & generator).bit_count() & 1 for generator in GENERATORS]
    for register in range(1 << (TAIL_BITS + 1))
])
_BRANCH_SIGNS = 1 - 2 * _OUTPUT_BITS[_REGISTERS]


def puncture_mask(channel_bits, pattern):
    """Use only complete puncturing periods in a diagnostic frame."""
    periods, remainder = divmod(channel_bits, int(pattern.sum()))
    if remainder:
        raise ValueError("Frame length must contain complete puncturing periods")
    return np.tile(pattern, (periods, 1))


def encode(information, mask):
    """Encode from state zero and append six zero bits to return to state zero."""
    return _encode_terminated(information)[mask]


@njit(cache=True)
def _encode_terminated(information):
    state = 0
    coded = np.empty((len(information) + TAIL_BITS, 2), dtype=np.int64)
    for index in range(len(coded)):
        bit = information[index] if index < len(information) else 0
        register = (state << 1) | int(bit)
        coded[index] = _OUTPUT_BITS[register]
        state = register & ((1 << TAIL_BITS) - 1)
    return coded


def decode(soft_bits, mask):
    """Decode signed soft observations by maximum correlation; punctures are erasures."""
    observations = np.zeros(mask.shape)
    observations[mask] = soft_bits
    return _viterbi(observations)


@njit(cache=True)
def _viterbi(observations):
    scores = np.full(len(_STATES), -np.inf)
    next_scores = np.empty_like(scores)
    scores[0] = 0
    survivors = np.empty((len(observations), len(_STATES)), dtype=np.uint8)
    for index, sample in enumerate(observations):
        for state in range(len(_STATES)):
            first, second = _PREDECESSORS[state]
            signs = _BRANCH_SIGNS[state]
            a = scores[first] + (signs[0, 0] * sample[0] + signs[0, 1] * sample[1])
            b = scores[second] + (signs[1, 0] * sample[0] + signs[1, 1] * sample[1])
            if b > a:
                survivors[index, state] = second
                next_scores[state] = b
            else:
                survivors[index, state] = first
                next_scores[state] = a
        scores, next_scores = next_scores, scores

    recovered = np.empty(len(observations), dtype=np.int64)
    state = 0
    for index in range(len(recovered) - 1, -1, -1):
        recovered[index] = state & 1
        state = survivors[index, state]
    return recovered[:-TAIL_BITS]
