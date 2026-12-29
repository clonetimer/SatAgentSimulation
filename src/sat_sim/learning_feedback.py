"""Causal ground-service estimates and ex-post assignment of fleet rewards.

Only a closed contact can update the forecast. Only fully received products
can shift credit to earlier actions. Neither operation writes native state.
"""

from math import ceil, degrees, fsum, isclose


def clip(value, low=0.0, high=1.0):
    return min(high, max(low, value))


def contacts(budgets):
    """Union of the two half-open, booked, visible intervals, in simulator ticks."""
    spans = []
    for a, b in sorted(span for budget in budgets.values() for span in budget.windows):
        if spans and spans[-1][1] >= a:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    return spans


class ServiceTracker:
    """One receiver per episode. Distinguish unused service from radio throughput."""

    def __init__(self, budgets):
        self.budgets = budgets
        unit = next(iter(budgets.values()))
        self.rate = unit.rate_mbit_s
        self.image = unit.image_mbit
        self.windows = contacts(budgets)
        self.bias = 0.0
        self.closed = 0
        self.bookings = {}
        self.sent = {}
        self.busy = {}

    def estimate(self, a, b, now, frames):
        """Bound supply by unexpired opportunities, queued data and local access."""
        ceiling = (b - a) * self.rate
        pending = set().union(*(f["captured"] for f in frames.values()))
        candidates = set()
        queued = local_limit = 0
        for n, f in frames.items():
            spans = [
                (max(a, u), min(b, v))
                for u, v in self.budgets[n].windows
                if u < b and a < v
            ]
            if not spans:
                continue
            size = sum(v - u for u, v in spans) * self.rate
            ready = min(size, f["storage_mbit"])
            queued += ready
            possible = 0
            for op in f["opportunities"]:
                if op["id"] in pending:
                    continue
                turn = degrees(op["angle_rad"]) if op["opens_in_s"] <= 0 else 0
                release = ceil(max(0, op["opens_in_s"]) + turn + 20)
                if release <= op["closes_in_s"] and now + release < spans[-1][1]:
                    candidates.add(op["id"])
                    possible += 1
            local_limit += min(size, ready + self.image * possible)
        raw = min(ceiling, local_limit, queued + self.image * len(candidates))
        # Learn a residual for realizable service, never derate the radio or
        # make an existing, drainable queue disappear after an idle pass.
        estimate = clip(raw + self.bias * ceiling, min(queued, ceiling), raw)
        return dict(
            at_s=now,
            begin_s=a,
            end_s=b,
            ceiling_mbit=ceiling,
            ready_mbit=min(queued, ceiling),
            uncorrected_mbit=raw,
            predicted_mbit=estimate,
            bias=self.bias,
        )

    def before(self, frames):
        now = next(iter(frames.values()))["seconds"]
        upcoming = None
        opened = []
        for a, b in self.windows[self.closed :]:
            if upcoming is None:
                upcoming = self.estimate(max(now, a), b, now, frames)
            # A single advance takes at most 60 seconds. Lock each forecast
            # once, before the pass, even when the next step crosses its start.
            if a > now + 120:
                break
            if a not in self.bookings:
                if a < now:
                    raise RuntimeError("Late shared contact forecast")
                self.bookings[a] = self.estimate(a, b, now, frames)
                opened.append(self.bookings[a])
                self.sent[a] = self.busy[a] = 0
        return dict(
            bias=self.bias, settled_count=self.closed, next=upcoming, issued=opened
        )

    def after(self, start, local):
        """Settle against actual per-second storage decrements, even across edges."""
        end = next(iter(local.values()))["seconds"]
        closed = []
        for a, b in self.windows[self.closed :]:
            if a >= end:
                break
            for f in local.values():
                changes = f["storage_samples_mbit"]
                if f["action"] != 2:
                    continue
                before = f["storage_mbit"] + f["downlinked_mbit"]
                for tick in range(int(max(start, a)), int(min(end, b))):
                    i = tick - int(start)
                    delta = (changes[i - 1] if i else before) - changes[i]
                    self.sent[a] += delta
                    self.busy[a] += int(delta > 0)
            if b > end:
                break
            booked = self.bookings[a]
            actual = self.sent[a]
            ceiling = booked["ceiling_mbit"]
            if not 0 <= actual <= self.busy[a] * self.rate <= ceiling:
                raise RuntimeError("Inconsistent receiver utilization")
            residual = actual - booked["predicted_mbit"]
            # Fixed-gain online correction. Idle seconds are counted separately
            # so a lack of ready images cannot be mistaken for a slower link.
            self.bias = clip(self.bias + 0.4 * residual / ceiling, -1.0, 0.0)
            closed.append(
                dict(
                    **booked,
                    actual_mbit=actual,
                    error_mbit=residual,
                    busy_s=self.busy[a],
                    idle_s=b - a - self.busy[a],
                    next_bias=self.bias,
                )
            )
            self.closed += 1
        return closed


def assign_team_credit(frames, members, jobs):
    """Split each existing delivery reward over the actual imaging and radio work.

    Only the uninterrupted acquisition ending in the native capture counts.
    The radio share follows bytes, including partial sends across contacts.
    This pass runs after the episode. No label is available to the actor.
    """
    values = {job["id"]: job["value"] for job in jobs}
    credits = [f["reward"] for f in frames]
    exposures = {}
    sends = {}
    moved = 0.0
    for i, frame in enumerate(frames[1:], 1):
        for n, member in members.items():
            history = member["frames"]
            f = history[i]
            if f["collected_mbit"]:
                key = f["target"]
                if not key or key in exposures or frame["owners"].get(key) != n:
                    raise ValueError("Missing or duplicate imaging owner")
                first = i
                while first > 1 and history[first - 1]["target"] == key:
                    first -= 1
                exposures[key] = (n, first, i, f["collected_mbit"])
            if f["downlinked_mbit"]:
                key = f["decision"]["partition"]
                sent = history[i - 1]["buffers"][key] - f["buffers"][key]
                if (
                    f["action"] != 2
                    or sent != f["downlinked_mbit"]
                    or exposures[key][0] != n
                ):
                    raise ValueError("Credit requires native partition evidence")
                sends.setdefault(key, []).append((i, sent))
        completed = sorted(set(frame["completed"]) - set(frames[i - 1]["completed"]))
        if sum(values[k] for k in completed) != frame["reward_terms"]["delivery"]:
            raise ValueError("Delivery reward does not match newly completed products")
        for key in completed:
            owner, first, capture, size = exposures[key]
            history = members[owner]["frames"]
            parts = sends[key]
            if (
                history[i]["buffers"][key]
                or parts[-1][0] != i
                or sum(bits for _, bits in parts) != size
            ):
                raise ValueError("Incomplete or late delivery credit")
            value = values[key]
            credits[i] -= value
            duration = history[capture]["seconds"] - history[first - 1]["seconds"]
            for j in range(first, capture + 1):
                credits[j] += value * 0.6 * history[j]["duration_s"] / duration
            for j, bits in parts:
                credits[j] += value * 0.4 * bits / size
            shifted = value * (1 - 0.4 * parts[-1][1] / size)
            moved += shifted
            frame.setdefault("credit_sources", []).append(
                dict(
                    target=key,
                    owner=owner,
                    first=first,
                    capture=capture,
                    transmissions=[j for j, _ in parts],
                    shifted=shifted,
                )
            )
    if not isclose(fsum(credits), fsum(f["reward"] for f in frames), abs_tol=1e-9):
        raise RuntimeError("Team reward was not conserved")
    for frame, credit in zip(frames, credits, strict=True):
        frame["training_credit"] = credit
    return dict(shifted=moved, total=fsum(credits))


def training_summary(record):
    """Retain episode diagnostics without retaining the native simulator."""
    actions = [f["decision"] for f in record["frames"][1:]]
    passes = [c for f in record["frames"] for c in f.get("contacts_closed", ())]
    return dict(
        credit=record["credit"],
        decisions=len(actions),
        forced=sum(
            (d["free_agents"] == 0 if "free_agents" in d else d["alternatives"] == 1)
            for d in actions
        ),
        offered=sum(d["service"]["choice_count"] > 0 for d in actions),
        borrowed=sum(d["service"]["borrowed_images"] > 0 for d in actions),
        contacts=len(passes),
        busy_s=sum(c["busy_s"] for c in passes),
        idle_s=sum(c["idle_s"] for c in passes),
        absolute_error_mbit=sum(abs(c["error_mbit"]) for c in passes),
        uncorrected_error_mbit=sum(
            abs(c["actual_mbit"] - c["uncorrected_mbit"]) for c in passes
        ),
    )
