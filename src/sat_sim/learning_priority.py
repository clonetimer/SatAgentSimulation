"""Causal delivery-aware supervision of the frozen V5 local PPO actors.

Only the uploaded pass calendars, catalog and two existing wire messages are
shared. Neither an optimized plan nor the contact recorder is an input here.
"""

from itertools import permutations
from math import ceil, degrees, tanh

if __package__:
    from .learning_delivery import capacity, queue
    from .learning_protocol import AVAILABLE, Intent, Report, Round, bit, target_id
else:
    from learning_delivery import capacity, queue
    from learning_protocol import AVAILABLE, Intent, Report, Round, bit, target_id


FORMAT = "v5-delivery-2"


def tracked(frames):
    key = frames[-1]["target"]
    elapsed = 0
    if key:
        for f in reversed(frames):
            if f["target"] != key:
                break
            elapsed += f["duration_s"]
    return elapsed


def constrained(plans, values):
    """Use the unmodified actors when the entire catalog fits at upload."""
    bits = capacity(plans, dict.fromkeys(plans, 0))
    return bits < len(values) * next(iter(plans.values())).image_mbit


def partition(frame, budget, values, current):
    """Pick from an optimal complete subset of this satellite's backlog.

    A partial partition has its actual remaining service time. Skip a
    high-value partition which can no longer finish, unless nothing can
    finish. Filling the current pass must not displace greater future value.
    """
    pending = queue(frame, values)
    if len(pending) < 2:
        return pending[0] if pending else None
    rate = budget.rate_mbit_s
    available = int(budget.capacity(frame["seconds"]) // rate)
    durations = {k: ceil(frame["buffers"][k] / rate) for k in pending}
    # <= 15 full-image equivalents per vehicle. One best set per duration.
    best = {0: (0, 0, 0, ())}
    for k in pending:
        for duration, (value, high, count, jobs) in list(best.items()):
            end = duration + durations[k]
            if end <= available:
                offer = (
                    value + values[k],
                    high + (values[k] == 6),
                    count + 1,
                    jobs + (k,),
                )
                if end not in best or offer[:3] > best[end][:3]:
                    best[end] = offer
    take = max(best, key=lambda s: (*best[s][:3], -s))
    selected = best[take][-1]
    if not selected:
        return pending[0]
    return max(
        selected, key=lambda k: (durations[k] <= current, values[k], -durations[k])
    )


def grant(requests, reports, plans, values, now, rotation):
    """Reproduce the first grant of a small, deadline-aware service order.

    Each satellite advertises just one partition. Test <= 4! orders against
    the common clock. Tentative reservations are discarded at the next event.
    """
    if len(requests) < 2:
        return next(iter(requests), None)
    needs = {}
    for n in requests:
        p, r = plans[n], reports[n]
        duration = ceil(r.head_packets * p.packet_mbit / p.rate_mbit_s)
        after = sum(max(0, b - max(a, now + r.pass_s)) for a, b in p.windows)
        needs[n] = duration, after, values[target_id(r.head)]

    def rank(order):
        elapsed = gain = urgent = complete = high = 0
        for n in order:
            duration, after, value = needs[n]
            if elapsed + duration > reports[n].pass_s:
                break
            elapsed += duration
            gain += value
            urgent += value if after < duration else 0
            high += value == 6
            complete += 1
        first = order[0]
        duration, after, value = needs[first]
        left = reports[first].pass_s
        return (
            gain,
            urgent,
            high,
            complete,
            duration <= left + after,
            value,
            -duration,
            -left,
            -rotation[first],
        )

    return max(permutations(requests), key=rank)[0]


class PriorityRound(Round):
    """Local reconstruction of the lease, using unchanged 16+3 byte packets."""

    def __init__(self, now, tick, plans, values, messages):
        super().__init__(now, tick, plans, values, messages)
        names = sorted(plans)
        rotation = {n: (i - tick) % len(names) for i, n in enumerate(names)}
        requests = [n for n in names if self.reports[n].flags & AVAILABLE]
        self.radio = grant(requests, self.reports, plans, values, now, rotation)
        # Preserve the existing last-pass and aggregate capacity protections,
        # now applied to the winner of the deadline-aware service order.
        self.must = self.radio if self.must is not None else None
        self.order = sorted(
            names,
            key=lambda n: (
                n != self.radio,
                -(self.reports[n].flags >> 3),
                -values.get(target_id(self.reports[n].tracking), 0),
                rotation[n],
            ),
        )

    def allowed(self, name, intents, forecast, valid_tx):
        """Only defer a nonessential transmission for a deliverable urgent image."""
        indices, filters, service = super().allowed(name, intents, forecast, valid_tx)
        if name != self.radio or self.must is not None:
            return indices, filters, service
        # The radio owner has the first slot. Keep its grant unless a high
        # value acquisition can leave every queued packet enough later time.
        if 1 not in indices:
            raise ValueError("Granted radio is unavailable")
        keep = [1]
        stock = {
            n: r.packets * self.plans[n].packet_mbit for n, r in self.reports.items()
        }
        stock[name] += self.image
        need = sum(stock.values())
        after = {n: self.now + r.pass_s for n, r in self.reports.items()}
        for job in forecast["candidates"]:
            i, key = job["index"], job["target"]
            if i not in indices:
                continue
            releases = {**after, name: max(after[name], job["ready_s"])}
            if (
                self.values[key] == 6
                and self.reports[name].possible & bit(key)
                and supply(self.plans, releases, stock, self.now, float("inf")) >= need
            ):
                keep.append(i)
            else:
                filters[str(i)] = "reserve_delivery"
        return keep, filters, service


def acquisition(op, frame, tracked_s):
    """Estimate readiness from current pointing, allowing for settling once."""
    same = op["id"] == frame["target"]
    angle = degrees(op["angle_rad"])
    # Retain a settling allowance while far off-axis. Near the target, credit
    # the time already spent settling after interrupts on the other vehicles.
    delay = ceil(angle + 20)
    if same:
        delay -= min(tracked_s, max(0, 20 - int(angle)))
    return max(1, delay)


def margin_weight(slack):
    return min(1.0, max(0.0, 0.5 + slack / 60))


def rate(delay, slack, image_s, continued):
    # Expected complete tasks per decision period. Include the downlink time
    # so a nearly complete slew is valuable but has finite service cost.
    return margin_weight(slack) * 60 / (delay + image_s) * (1.25 if continued else 1)


def announce(packet, frame, trace, plan):
    """Encode a scalar scheduling bid in the five spare status flag bits.

    Rank the ready agent, without disclosing its attitude or candidate list.
    Lower three flags, the tracking ID and the two coverage masks are unchanged.
    """
    r = Report.decode(packet)
    best = 0
    for c in trace["forecast"]["candidates"]:
        if c["capacity_mbit"] < trace["forecast"]["queued_mbit"] + plan.image_mbit:
            continue
        op = frame["opportunities"][c["index"] - 2]
        delay = acquisition(op, frame, trace["tracked_s"])
        margin = ceil(op["closes_in_s"]) - delay
        merit = op["value"] * rate(
            delay,
            margin,
            plan.image_mbit / plan.rate_mbit_s,
            op["id"] == frame["target"],
        )
        best = max(best, merit)
    return r._replace(
        flags=r.flags | (min(31, round(31 * best / (best + 3))) << 3)
    ).encode()


def supply(plans, releases, stock, start, end):
    """Exact shared-link service for fixed releases by a small min cut.

    Each subset's packets must fit in the union of that subset's links.
    Identical integral bit rates make the cut bound attainable for divisible
    packet traffic. It is never counted as completed task value.
    """
    senders = [n for n in plans if stock[n]]
    result = sum(stock.values())
    for i in range(1, 1 << len(senders)):
        other = 0
        spans = []
        for j, n in enumerate(senders):
            if i & (1 << j):
                spans.extend(
                    (max(start, releases[n], a), min(end, b))
                    for a, b in plans[n].windows
                )
            else:
                other += stock[n]
        until, duration = start, 0
        for a, b in sorted(spans):
            duration += max(0, b - max(until, a))
            until = max(until, b)
        result = min(result, other + duration * plans[senders[0]].rate_mbit_s)
    return result


def booking(exchange, earlier):
    """Unsupplied service in the next connected interval of shared passes."""
    now = exchange.now
    spans = sorted(
        (max(a, now), b)
        for p in exchange.plans.values()
        for a, b in p.windows
        if b > now
    )
    if not spans:
        return None
    start, end = spans[0]
    for a, b in spans[1:]:
        if a > end:
            break
        end = max(end, b)
    rate = next(iter(exchange.plans.values())).rate_mbit_s
    stock = {
        n: exchange.reports[n].packets * p.packet_mbit
        for n, p in exchange.plans.items()
    }
    releases = exchange.starts.copy()
    for n, packet in earlier.items():
        action, delay = Intent.decode(packet)
        if target_id(action):
            releases[n] += delay
            stock[n] += exchange.image
    ready = supply(exchange.plans, releases, stock, start, end)
    return dict(
        start_s=start,
        end_s=end,
        unfilled_mbit=(end - start) * rate - ready,
        stock=stock,
        releases=releases,
        ready_mbit=ready,
    )


def fits(info, plans, name, ready):
    plan = plans[name]
    if not info or info["unfilled_mbit"] < plan.image_mbit or ready >= info["end_s"]:
        return False
    releases = {**info["releases"], name: ready}
    stock = dict(info["stock"])
    stock[name] += plan.image_mbit
    return supply(plans, releases, stock, info["start_s"], info["end_s"]) >= (
        info["ready_mbit"] + plan.image_mbit
    )


def priority_scores(name, frame, trace, exchange, earlier, indices, logits):
    """Rank admissible opportunities by marginal complete delivery value.

    A one-point swing is the value of the smallest task. Give the frozen
    actor that scale of influence rather than treating a softmax logit as
    mission value. Negative margin is a risk estimate, not a hard veto.
    """
    now = frame["seconds"]
    info = booking(exchange, earlier)
    jobs = {x["index"]: x for x in trace["forecast"]["candidates"]}
    plan = exchange.plans[name]
    image = plan.image_mbit
    remaining = (exchange.remaining - exchange.queued) / image
    taken = exchange.taken
    for packet in earlier.values():
        job = target_id(Intent.decode(packet).action)
        if job:
            remaining -= 1
            taken |= bit(job)
    # Don't consume the next contact for a job which cannot be acquired
    # until later. Keep later opportunities available to urgent tasks.
    high = sum(
        v == 6 and bool(bit(k) & exchange.possible & ~taken)
        for k, v in exchange.values.items()
    )
    # Reserve only the high-value targets which can reach this contact.
    # Late releases may need the last pass, but cannot use these seconds.
    before_end = 0
    if info:
        deadline = info["end_s"] - now - ceil(image / plan.rate_mbit_s)
        for op in frame["opportunities"]:
            if op["value"] != 6 or not bit(op["id"]) & exchange.possible & ~taken:
                continue
            earliest = (
                ceil(op["opens_in_s"]) + 20
                if op["opens_in_s"] > 0
                else acquisition(op, frame, trace["tracked_s"])
            )
            if earliest <= min(deadline, ceil(op["closes_in_s"])):
                before_end += 1
    ahead = exchange.order[len(earlier) + 1 :]
    held = {
        target_id(exchange.reports[n].tracking): exchange.reports[n].flags >> 3
        for n in ahead
        if exchange.reports[n].tracking
        and n != exchange.must
        and bit(target_id(exchange.reports[n].tracking)) & exchange.reports[n].possible
    }
    neutral = logits[indices.index(0)] if 0 in indices else max(logits)
    offers = []
    scores = []
    for index, actor in zip(indices, logits, strict=True):
        vote = tanh((actor - neutral) / 2)
        if index < 2:
            scores.append(vote)
            continue
        op = frame["opportunities"][index - 2]
        job = jobs[index]
        key = op["id"]
        track = key == frame["target"]
        # When an event interrupts the command, do not charge another
        # complete acquisition. Use the current angle rather than its start.
        eta = acquisition(op, frame, trace["tracked_s"])
        slack = ceil(op["closes_in_s"]) - eta
        # Allow up to one decision interval of error around the estimate.
        reliability = margin_weight(slack)
        ready = max(now + eta, job["ready_s"] - job["duration_s"] + eta)
        first = fits(info, exchange.plans, name, ready)
        value = op["value"]
        # If this image would displace an urgent job, wait for that job
        # unless this pass would otherwise expire with unused capacity.
        spare = first and info["unfilled_mbit"] >= (before_end + 1) * image
        displaced = 0 if value == 6 or high + 1 <= remaining or spare else 6
        # A tiny quantization difference must never interrupt a viable
        # track. A finite six-point opportunity cost alone can be outweighed
        # by a high-value target already near boresight.
        blocked = (
            key in held
            and not track
            and (slack < 0 or exchange.reports[name].flags >> 3 <= held[key] + 1)
        )
        worth = (value + int(first)) * rate(eta, slack, image / plan.rate_mbit_s, track)
        score = worth - displaced + vote * 0.5
        if first:
            score += reliability
        # If another satellite has an opportunity and only a routine image
        # is at stake, defer to the learned slew/charge choice at acquisition.
        if (
            value == 1
            and not track
            and not displaced
            and any(exchange.reports[n].possible & bit(key) for n in ahead)
        ):
            score = vote
        # Charge (score 0) is always available when observations are
        # allowed. Keep the candidate visible for the reservation audit.
        if blocked:
            score = -1.0
        offers.append(
            dict(
                index=index,
                target=key,
                delay_s=eta,
                ready_s=ready,
                slack_s=slack,
                fits_next=first,
                protected=key in held,
                blocked=blocked,
                displaced=displaced,
                value=round(score, 6),
            )
        )
        scores.append(score)
    trace["delivery"] = dict(
        booking=info,
        bids=offers,
        high_before_end=before_end,
        actor_index=indices[max(range(len(indices)), key=logits.__getitem__)],
    )
    return scores


def first_window(links):
    """First contiguous receiver opportunity, from the verification ledger."""
    spans = sorted((a, b) for rows in links.values() for a, b in rows if b > a)
    if not spans:
        return None
    start, end = spans[0]
    for a, b in spans[1:]:
        if a > end:
            break
        end = max(end, b)
    return start, end


def tally(record, window, links, values):
    """Reconstruct first-contact deliveries from actual 1 Hz storage changes.

    Link [a, b) can move packets in samples a+1 through b. A capture in
    sample a is already on board when the receiver opens. No partial credit.
    """
    start, end = window or (0, 0)
    ready, sent = [], []
    received = 0
    for name, m in record["members"].items():
        if not any(a < end and b > start for a, b in links[name]):
            continue
        for f, g in zip(m["frames"], m["frames"][1:]):
            if f["seconds"] >= end:
                break
            before = f["storage_mbit"]
            key = g["decision"].get("partition")
            remainder = f["buffers"].get(key, 0)
            for offset, stored in enumerate(g["storage_samples_mbit"], 1):
                at = f["seconds"] + offset
                if at > end:
                    break
                if stored > before and at <= start:
                    ready.append(g["target"])
                if stored < before:
                    if not key or at <= start:
                        raise ValueError("Unexpected first-contact transmission")
                    received += before - stored
                    remainder -= before - stored
                    if remainder == 0:
                        sent.append(key)
                before = stored
    final = record["frames"][-1]
    return dict(
        ready=ready,
        sent=sent,
        ready_count=len(ready),
        sent_count=len(sent),
        sent_value=sum(values[k] for k in sent),
        sent_mbit=received,
        high_count=sum(values[k] == 6 for k in final["completed"]),
        high_total=sum(v == 6 for v in values.values()),
        backlog_mbit=final["storage_mbit"],
    )


def comparison(pair):
    # This diagnostic runs after the simulations. Never pass truth contacts
    # or results from one branch to the other controller.
    links = pair["benchmark"]["bound"]["links"]
    span = first_window(links)
    values = {t["id"]: t["value"] for t in pair["case"]["targets"]}
    return dict(
        format=FORMAT,
        window=list(span) if span else None,
        active="delivery" in pair["learned"]["members"]["A"]["frames"][1]["decision"],
        **{k: tally(pair[k], span, links, values) for k in ("original", "learned")},
    )


def aggregate(pairs):
    from statistics import mean

    data = [p["delivery"] for p in pairs]
    result = dict(
        format=FORMAT,
        count=len(data),
        active=sum(r["active"] for r in data),
        with_contact=sum(r["window"] is not None for r in data),
    )
    for k in ("original", "learned"):
        result[k] = {
            field: mean(row[k][field] for row in data)
            for field in (
                "ready_count",
                "sent_count",
                "sent_value",
                "sent_mbit",
                "high_count",
                "high_total",
                "backlog_mbit",
            )
        }
    return result
