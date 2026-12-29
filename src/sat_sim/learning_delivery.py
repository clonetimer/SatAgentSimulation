"""Two spacecraft, a single receiver. All decisions use pre-action telemetry."""

from math import ceil, degrees


def capacity(budgets, starts):
    """Remaining usable service, counting simultaneous passes only once."""
    windows = sorted(
        (max(starts[n], a), b)
        for n, budget in budgets.items()
        for a, b in budget.windows
        if b > starts[n]
    )
    # Both flight units have the same bitrate and integral packets per tick.
    unit = next(iter(budgets.values()))
    if (
        any(
            (b.rate_mbit_s, b.packet_mbit) != (unit.rate_mbit_s, unit.packet_mbit)
            for b in budgets.values()
        )
        or unit.rate_mbit_s % unit.packet_mbit
    ):
        raise ValueError("Shared receiver requires identical whole-packet rates")
    end = seconds = 0
    for a, b in windows:
        seconds += max(0, b - max(end, a))
        end = max(end, b)
    return seconds * unit.rate_mbit_s


def queue(frame, values):
    """Finish high-value images first. Resume the shortest remainder within a class."""
    return sorted(
        (key for key, size in frame["buffers"].items() if size > 0),
        key=lambda k: (-values[k], frame["buffers"][k], k),
    )


def reserve_high(frames, budgets, unseen, values, free, image):
    """Pack urgent releases from latest to earliest into the remaining passes.

    An image that cannot be ready until after a booking never reserves that
    booking. This is a rolling estimate, not a credit for future observations.
    """
    release = {}
    for n, f in frames.items():
        for op in f["opportunities"]:
            k = op["id"]
            if k not in unseen or values[k] != 6:
                continue
            # Same acquisition estimate as the local pass budget for an open
            # opportunity. For a future one use the 20 s settling lower bound.
            delay = max(0, op["opens_in_s"]) + 20
            if op["opens_in_s"] <= 0:
                delay += degrees(op["angle_rad"])
            at = f["seconds"] + ceil(delay)
            if delay <= op["closes_in_s"] and budgets[n].capacity(at) >= image:
                release[k] = min(at, release.get(k, at))
    reserved = 0
    for at in sorted(release.values(), reverse=True):
        if reserved + image <= min(free, capacity(budgets, dict.fromkeys(frames, at))):
            reserved += image
    return reserved


def shared_choices(fleet, pairs, trace, must, *, tracker=None):
    """Reserve only one radio at a time and check projected two-star demand."""
    budgets = fleet.budgets
    frames = {n: v.run.frames[-1] for n, v in fleet.locals.items()}
    names = tuple(frames)
    now = frames[names[0]]["seconds"]
    jobs = fleet.case["targets"]
    values = {t["id"]: t["value"] for t in jobs}
    queues = {n: queue(f, values) for n, f in frames.items()}
    remaining = capacity(budgets, dict.fromkeys(names, now))
    stored = sum(f["storage_mbit"] for f in frames.values())
    future = capacity(budgets, {n: now + trace[n]["forecast"]["pass_s"] for n in names})
    pending = set().union(*(f["captured"] for f in frames.values()))
    unseen = {
        o["id"]
        for f in frames.values()
        for o in f["opportunities"]
        if o["id"] not in pending
    }
    image = budgets[names[0]].image_mbit
    demand = stored + image * len(unseen)
    limited = demand > remaining
    reserve = (
        reserve_high(frames, budgets, unseen, values, remaining - stored, image)
        if limited
        else 0
    )
    # Do not give away a scarce pass while data awaits delivery. Decide
    # between senders using *their own* access and the real partition sizes.
    available = [n for n in names if trace[n]["valid"][1] and queues[n]]

    def priority(n):
        forecast = trace[n]["forecast"]
        key = queues[n][0]
        size = frames[n]["buffers"][key]
        budget = budgets[n]
        return (
            budget.capacity(now) >= size,
            values[key],
            forecast["pass_s"] * budget.rate_mbit_s >= size,
            -size,
            -forecast["pass_s"],
            forecast["queued_value"],
        )

    if available and (must or demand > future):
        must = max(available, key=priority)
    if must:
        pairs = [p for p in pairs if p[names.index(must)] == 1]
    # A spacecraft cannot transmit during its own slew. Each local candidate
    # already passed its own capacity bound. The union bound additionally
    # catches double booking of the other spacecraft's overlapping access.
    ready = {
        n: {c["index"]: c["ready_s"] for c in trace[n]["forecast"]["candidates"]}
        for n in names
    }
    feasible = []
    for pair in pairs:
        new = sum(i >= 2 for i in pair)
        if not new:
            feasible.append(pair)
            continue
        starts = {n: ready[n].get(i, now) for n, i in zip(names, pair)}
        lower = sum(
            i >= 2 and values[frames[n]["opportunities"][i - 2]["id"]] < 6
            for n, i in zip(names, pair)
        )
        if tracker is None and lower and stored + reserve + image * lower > remaining:
            continue
        if stored + image * new <= capacity(budgets, starts):
            feasible.append(pair)
    info = dict(
        at_s=now,
        remaining_mbit=remaining,
        queued_mbit=stored,
        after_pass_mbit=future,
        demand_mbit=demand,
        limited=limited,
        high_reserve_mbit=reserve,
        excluded=len(pairs) - len(feasible),
        next_partition={n: q[0] if q else None for n, q in queues.items()},
    )
    if tracker is not None:
        # Predictions for as-yet unobserved jobs may be overruled. The native
        # masks, last-pass rule and physical capacity bounds above still apply.
        info["outlook"] = tracker.before(frames)
        info["image_mbit"] = image
    return feasible, must, info


def select_partition(satellite, message, frame, target, rate):
    """Expose the selected partition to the native transmitter for this command.

    Only its input message is gated. The real StorageUnit, access checks, rate,
    packet size, power and all the telemetry recorders remain native.
    """
    raw = satellite.dynamics.storageUnit.storageUnitDataOutMsg.read()
    size = frame["buffers"][target]
    if size <= 0 or target not in raw.storedDataName:
        raise ValueError("Empty or missing downlink partition")
    for i, name in enumerate(raw.storedDataName):
        if name != target:
            raw.storedData[i] = 0.0
    message.write(raw, int(frame["seconds"] * 1e9))
    return ceil(size / rate)
