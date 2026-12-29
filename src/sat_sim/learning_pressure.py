"""P5.1 mission constraints. Times are seconds, reservations are half-open."""

from math import ceil


# Extra targets, fraction of each physical window, seconds per receiver booking.
PROFILES = {"light": (4, 0.75, 80), "medium": (8, 0.50, 50), "heavy": (12, 0.25, 30)}


def course(index, episodes):
    """Train on progressively smaller bookings, independent of the held-out orbits."""
    # 30 episodes: 3 normal, 6 light, 9 medium, 12 heavy.
    return ("normal", "light", "medium", "heavy")[
        sum(10 * index >= episodes * n for n in (1, 3, 6))
    ]


def constraints(profile, horizon):
    extra, keep, length = PROFILES[profile]
    slots = []
    for phase in (0.23, 0.57, 0.93):
        start = min(horizon - length, round(phase * horizon) - length // 2)
        slots.append([start, start + length])
    return dict(
        profile=profile,
        additional_targets=extra,
        window_fraction=keep,
        receiver_s=3 * length,
        slots_s=slots,
    )


def narrow_windows(opportunities, fraction):
    """Keep the central interval for imaging and re-sort BSK-RL's close-time index."""
    physical = {}
    for opportunity in opportunities:
        if opportunity["type"] != "target":
            continue
        start, end = opportunity["window"]
        physical[opportunity["object"].name] = [float(start), float(end)]
        inset = (end - start) * (1 - fraction) / 2
        opportunity["window"] = (start + inset, end - inset)
    opportunities.sort(key=lambda o: o["window"][1])
    return physical


def booked_passes(windows, slots):
    return [
        [max(a, c), min(b, d)]
        for a, b in windows
        for c, d in slots
        if max(a, c) < min(b, d)
    ]


def receiver_open(slots, t):
    return any(a <= t < b for a, b in slots)


def next_boundary(slots, t, interval):
    return min([interval, *(ceil(s - t) for span in slots for s in span if s > t)])
