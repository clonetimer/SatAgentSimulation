"""Event-resolved wheel/magnetic actuation on independently powered fleet hubs."""

import numpy as np
from .wheels import WheelSet
from .dynamics import Hold, Supply, body_matrix, limited


def eclipse_window(state, radius):
    """Circular osculating projection, inertial Sun +X. Seconds from this sample."""
    r = np.asarray(state["r_n_m"])
    v = np.asarray(state["v_n_m_s"])
    rr = np.linalg.norm(r)
    tangent = v - r * (v @ r / rr**2)
    speed = np.linalg.norm(tangent)
    x, y = r[0] / rr, tangent[0] / speed
    projection = np.hypot(x, y)
    edge = np.sqrt(max(0.0, 1 - (radius / rr) ** 2))
    period = float(2 * np.pi * rr / speed)
    if projection <= edge:
        return None, 0.0, period
    half = np.arccos(edge / projection)
    phase = np.arctan2(y, -x)
    entry = 0.0 if abs(phase) <= half else (-half - phase) % (2 * np.pi)
    return (
        float(entry * rr / speed),
        float((half - phase if not entry else 2 * half) * rr / speed),
        period,
    )


def schedule(prior, supply, dt):
    """Protect the eclipse exit reserve, recovering the initial SOC near solar noon."""
    if not prior:
        return False, 0.0
    entry = prior["entry_in_s"]
    if entry is None:
        return False, 0.0
    service = supply.service_w
    essential = supply.base_w + prior["aux_mean_w"]
    # Relative to the next sunlight midpoint. Margin for pointing and forecast errors.
    charge = max(0.0, supply.array_w - essential - service) * 0.95
    goal = (
        supply.initial_soc * supply.capacity_wh - charge * prior["day_s"] / 7200 + 0.25
    )
    exit_wh = max(supply.release * supply.capacity_wh, goal)
    remaining = prior["shadow_left_s"]
    reserve = exit_wh + remaining * essential / (0.95 * 3600)
    if prior["shadow"]:
        # Spend only the energy above the exit reserve. Latch until sunrise.
        defer = prior["deferred"] or prior["remaining_wh"] < reserve + service * dt / (
            0.95 * 3600
        )
    else:
        # Rebuild the pre-entry margin if the illuminated arc is insufficient.
        reserve = min(reserve, supply.capacity_wh - 0.05)
        defer = prior["remaining_wh"] + charge * entry / 3600 < reserve
    return bool(defer and not prior["protected"] and service > 0), float(reserve)


def update_balance(bus, z, energy, job_s):
    """Close the orbit budget at the northbound equator, independent of mission end."""
    # Keep headroom for the second half of daylight. Limit flexible energy
    # to three service slots, the release floor and a half-day of recharge.
    supply = bus.supply
    budget = min(
        3 * job_s * supply.service_w / 3420,
        max(0, supply.initial_soc - supply.release) * supply.capacity_wh,
        max(0, supply.array_w - supply.base_w - supply.service_w)
        * (bus.power or {}).get("day_s", 0)
        * 0.95
        / 7200,
    )
    target = supply.initial_soc * supply.capacity_wh - budget
    prior = getattr(bus, "node_sample", None)
    if prior is None:
        bus.orbits = 0
        bus.node_energy = None
        bus.trim = -budget
    elif prior[0] < 0 <= z:
        f = -prior[0] / (z - prior[0])
        bus.node_energy = prior[1] + f * (energy - prior[1])
        bus.orbits += 1
        # Compensate systematic pointing/auxiliary load forecast errors. Limit
        # adjustment to one task per orbit and keep essential reserves intact.
        correction = np.clip((target - bus.node_energy) * 0.55, -0.4, 0.4)
        bus.trim = float(np.clip(bus.trim + correction, -budget - 0.75, 1.5))
    bus.node_sample = (z, energy)


class Dispatch:
    """One preemptible, migratable service per bus. Assign from previous frame only."""

    def __init__(self, config, buses):
        self.config = config
        self.buses = buses
        self.pending = []
        self.done = dict.fromkeys(buses, 0)
        self.expired = self.released = 0
        self.reward = 0
        self.calendar = {}
        self.changes = {}
        self.finished = set()
        self.conflicts = {}

    def visible(self, a, b):
        r = self.positions[a]
        delta = self.positions[b] - r
        distance = float(np.linalg.norm(delta))
        closest = r + delta * np.clip(-float(r @ delta) / max(distance**2, 1e-12), 0, 1)
        return distance, bool(
            {a, b} != getattr(self, "blocked_pair", None)
            and distance <= 1000 * self.config.switch.link.range_km
            and np.linalg.norm(closest) > self.buses[a].env.radius
        )

    def prioritize(self, ordered, free, t, dt):
        """Use the published rotation, never future spacecraft measurements."""
        req = self.config.switch
        link = req.link
        batch = t // req.job_s
        self.guards = {}
        self.limited = set()
        for i, (key, bus) in enumerate(self.buses.items()):
            old = bus.power
            next_high = next(
                (
                    (batch + k) * req.job_s
                    for k in range(1, len(req.priorities) + 1)
                    if req.priorities[(batch + i + k) % len(req.priorities)] == 3
                    and (batch + k + 1) * req.job_s <= self.config.duration_s
                ),
                None,
            )
            guard = 0.0
            if next_high is not None and old["shadow"]:
                # Protect work that cannot be deferred to the sunlit arc.
                dark = max(0.0, t + old["shadow_left_s"] - next_high)
                critical = min(req.job_s, max(0.0, dark - (req.window_s - req.job_s)))
                if critical:
                    guard = (
                        critical * bus.supply.service_w
                        + link.tx_w * link.data_mbit / link.mbps
                    ) / 3420
                    if (
                        old["remaining_wh"]
                        < bus.reserve + guard + dt * bus.supply.service_w / 3420
                    ):
                        self.limited.add(key)
            self.guards[key] = next_high
            bus.priority_guard = dict(
                next_high_s=next_high, energy_wh=guard, held=key in self.limited
            )

        for j in ordered:
            left = j["left_s"]
            slack = max(0, j["deadline_s"] - t - left)
            progress = 1 - left / req.job_s
            urgency = req.job_s / (req.job_s + slack)
            j["score"] = (1, 1.4, 4)[j["priority"] - 1] + urgency + 4 * progress
        ordered.sort(key=lambda j: -j["score"])

    def path_to(self, src, dst, excluded, size, low, stop):
        """Shortest visible store-and-forward route; reserve full relay slots."""
        link = self.config.switch.link
        if self.visible(src, dst)[1]:
            return [src, dst]
        if not link.relay or size > link.cache_mbit:
            return None
        paths = [[src]]
        visited = set(excluded) | {src, dst}
        for path in paths:
            for peer, bus in self.buses.items():
                if peer in visited or bus.power["protected"]:
                    continue
                if low and (
                    peer in self.limited
                    or (self.guards[peer] is not None and self.guards[peer] < stop)
                ):
                    continue
                if self.visible(path[-1], peer)[1]:
                    visited.add(peer)
                    route = path + [peer]
                    if self.visible(peer, dst)[1]:
                        return route + [dst]
                    paths.append(route)
        return None

    def roll(self, ordered, t):
        """Rebuild non-overlapping processor calendars on each control tick."""
        req = self.config.switch
        for j in ordered:
            j.pop("slot", None)
            j.pop("conflict", None)
            weight = (1, 2, 4)[j["priority"] - 1]
            j["weight"] = weight
            progress = 1 - j["left_s"] / req.job_s
            slack = max(0, j["deadline_s"] - t - j["left_s"])
            j["utility"] = weight + 7 * progress + req.job_s / (slack + req.job_s)
        ordered.sort(key=lambda j: -j["utility"])

    def calendar_update(self, ordered, t, dt):
        before = {s["id"]: s for slots in self.calendar.values() for s in slots}
        self.conflicts = {k: 0 for k in self.buses}
        self.calendar = {k: [] for k in self.buses}
        self.changes = {k: [] for k in self.buses}
        for j in ordered:
            if j.get("conflict") is not None:
                self.conflicts[j["conflict"]] += 1
            slot = j.get("slot")
            if slot is None:
                continue
            key = slot["dst"]
            slots = self.calendar[key]
            if slots and slots[-1]["end_s"] > slot["start_s"]:
                raise RuntimeError("overlapping execution slots")
            slots.append(slot)
            old = before.pop(j["id"], None)
            if old and (old["dst"] != key or old["end_s"] != slot["end_s"]):
                self.changes[key].append(dict(action="move", id=j["id"], previous=old))
        for q, old in before.items():
            if q not in self.finished:
                self.changes[old["dst"]].append(
                    dict(action="cancel", id=q, previous=old)
                )
        self.slots = {k: s[0] for k, s in self.calendar.items() if s}

    def renew_slots(self, ordered, t, dt):
        """One outstanding inbound execution reservation per processor."""
        self.slots = {}
        for job in ordered:
            slot = job.get("slot")
            if not slot:
                continue
            left = job["left_s"]
            dst = slot["dst"]
            start = max(t, slot["start_s"])
            x = job.get("transfer")
            if x and x.get("arrival_s", np.inf) > t:
                start = max(start, t + dt)
            if start + left > job["deadline_s"]:
                del job["slot"]
                continue
            slot = job["slot"] = dict(slot, start_s=start, end_s=start + left)
            self.slots[dst] = slot
        # High-priority jobs retain preemption. Otherwise protect due bookings.
        ordered.sort(
            key=lambda j: (
                0
                if j["priority"] == 3
                and (
                    j["left_s"] < self.config.switch.job_s
                    or j["deadline_s"] - t <= j["left_s"] + dt
                )
                else 1
                if j.get("slot", {}).get("start_s", np.inf) <= t
                else 2
            )
        )

    def route_options(self, src, dst, path, t, dt, duration):
        """Compare immediate forwarding with the known end of a pair outage."""
        link = self.config.switch.link
        if not link.joint:
            if path:
                yield path, t
            return
        if path:
            yield path, t
        if (
            self.blocked_pair == {src, dst}
            and self.visible(src, dst)[0] <= link.range_km * 1000
        ):
            wait = link.pair_start_s + link.pair_span_s
            if wait + duration <= self.config.duration_s:
                yield [src, dst], wait

    def plan_links(self, ordered, free, t, dt):
        """Reserve both radios through the last bit and pre-stage queued work.

        Queue times are estimates, never permissions to run. The normal energy
        gate and measured arrival still decide execution on each step.
        """
        req = self.config.switch
        link = req.link
        reserved = set()
        ready = {}
        for key, bus in self.buses.items():
            old = bus.power
            wait = (
                0
                if key in free
                else max(dt, old["shadow_left_s"] if old["shadow"] else dt)
            )
            ready[key] = t + dt * np.ceil(wait / dt)
        self.waiting_radio = {}
        if link.rolling:
            self.roll(ordered, t)
        elif link.joint:
            self.renew_slots(ordered, t, dt)
        for job in ordered:
            x = job.get("transfer")
            if (
                x
                and link.joint
                and x["start_s"] > t
                and job["left_s"] <= job["deadline_s"] - t
            ):
                # Backfill the waiting interval with transfers that finish before it.
                for peer in x["path"]:
                    self.waiting_radio[peer] = x["start_s"]
                continue
            if (
                x
                and x.get("path")
                and (
                    job["left_s"] > job["deadline_s"] - t
                    or (not link.relay and set(x["path"]) == self.blocked_pair)
                )
            ):
                continue
            if x and "arrival_s" not in x:
                reserved.update(x.get("path", (job["owner"], x["dest"])))
            elif x and x.get("path") and x["hop"] + 1 < len(x["path"]) - 1:
                reserved.update(x["path"])
        self.reserved = reserved
        for job in ordered:
            src = job.get("holder", job["owner"])
            left = job["left_s"]
            deadline = job["deadline_s"]
            if t + left > deadline:
                continue
            x = job.get("transfer")
            if link.joint and job.get("slot"):
                slot = job["slot"]
                # Do not charge a booking twice in the local queue estimate.
                ready[slot["dst"]] = max(ready[slot["dst"]], slot["end_s"])
                continue
            if x:
                dst = x["dest"]
                arrival = x.get(
                    "arrival_s",
                    t + (x["size_mbit"] - x["sent_mbit"]) / link.mbps + link.latency_s,
                )
                if link.rolling:
                    if "arrival_s" not in x:
                        arrival = (
                            max(t, x["start_s"])
                            + (x["size_mbit"] - x["sent_mbit"]) / link.mbps
                            + link.latency_s
                            + self.visible(*x["path"][x["hop"] : x["hop"] + 2])[0]
                            / 299792458
                        )
                    for a, b in zip(
                        x["path"][x["hop"] + 1 :], x["path"][x["hop"] + 2 :]
                    ):
                        arrival += dt * np.ceil(
                            (
                                (x["size_mbit"] - x["prefix"].get(b, 0)) / link.mbps
                                + link.latency_s
                                + self.visible(a, b)[0] / 299792458
                            )
                            / dt
                        )
                    start = max(ready[dst], dt * np.ceil(arrival / dt))
                    if start + left <= deadline:
                        job["slot"] = dict(
                            id=job["id"],
                            dst=dst,
                            start_s=int(start),
                            end_s=int(start + left),
                            mode="relay" if len(x["path"]) > 2 else "direct",
                        )
                        ready[dst] = start + left
                    continue
                ready[dst] = max(ready[dst], dt * np.ceil(arrival / dt)) + left
                continue
            if link.rolling and ready[src] > t and src in free:
                job["conflict"] = src
            local = ready[src] + left
            # Keep current work local and avoid bouncing a migrated task back.
            best = None
            if (
                ready[src] > t
                and src not in reserved
                and "holder" not in job
                and not self.outage
                and not self.buses[src].power["protected"]
            ):
                size = link.data_mbit + (
                    link.checkpoint_mbit if left < req.job_s else 0
                )
                duration = size / link.mbps
                stop = t + dt * np.ceil(duration / dt)
                if t < link.outage_s < stop:
                    stop += link.span_s
                for dst in sorted(free - reserved - {src}):
                    # Keep jobs that fit locally. An incoming transfer can be
                    # queued after prior bookings if its deadline still fits.
                    if link.rolling and local <= deadline:
                        continue
                    if link.joint and not link.rolling and dst in self.slots:
                        continue
                    if link.value and job["priority"] < 3:
                        if src in self.limited or dst in self.limited:
                            continue
                        if any(
                            self.guards[k] is not None and self.guards[k] < stop
                            for k in (src, dst)
                        ):
                            continue
                    path = self.path_to(
                        src,
                        dst,
                        reserved,
                        size,
                        link.value and job["priority"] < 3,
                        stop,
                    )
                    for path, departure in self.route_options(
                        src, dst, path, t, dt, duration
                    ):
                        hops = len(path) - 1
                        distance = self.visible(src, path[1])[0]
                        arrival = departure + dt * np.ceil(
                            (duration + link.latency_s + distance / 299792458) / dt
                        )
                        if departure < link.outage_s < departure + duration:
                            arrival += link.span_s
                        for a, b in zip(path[1:], path[2:]):
                            arrival += dt * np.ceil(
                                (
                                    duration
                                    + link.latency_s
                                    + self.visible(a, b)[0] / 299792458
                                )
                                / dt
                            )
                        if link.joint and any(
                            self.waiting_radio.get(k, np.inf) < arrival for k in path
                        ):
                            continue
                        finish = max(ready[dst], arrival) + left
                        # Convert radio energy into equivalent service seconds.
                        service = self.buses[dst].supply.service_w
                        if service <= 0:
                            continue
                        gain = (
                            local
                            - finish
                            - hops * duration * (link.tx_w + link.rx_w) / service
                        )
                        if link.value:
                            # Price one radio slot more heavily for low-value work.
                            gain -= duration * 2 / job["score"]
                        if link.joint:
                            if (
                                departure > t
                                and job["priority"] < 3
                                and any(
                                    self.guards[k] is not None
                                    and self.guards[k] < departure + duration
                                    for k in path
                                )
                            ):
                                continue
                            # Reject a booking that cannot survive the eclipse reserve.
                            bus = self.buses[dst]
                            if (
                                bus.power["shadow"]
                                and finish <= t + bus.power["shadow_left_s"]
                            ):
                                available = bus.power["remaining_wh"] - bus.reserve
                                if (
                                    available * 3420
                                    < (finish - t) * service + duration * link.rx_w
                                ):
                                    continue
                            if local <= deadline:
                                # When local completion fits, charge the target for
                                # the full processor time displaced by this move.
                                gain -= left
                        # Charge a full replacement slot for consuming capacity
                        # that would otherwise be available to the next batch.
                        minimum_gain = req.job_s if link.rolling else dt
                        if finish <= deadline and gain >= minimum_gain:
                            choice = (
                                -gain,
                                -self.buses[dst].power["soc"]
                                - (
                                    0.2
                                    * self.buses[dst].env.fuel[dst]
                                    / max(
                                        self.buses[dst].env.specs[dst].propellant_kg,
                                        1e-9,
                                    )
                                    if link.lifetime
                                    else 0
                                ),
                                dst,
                                finish,
                                path,
                                departure,
                            )
                            if best is None or choice < best:
                                best = choice
            if best:
                cost, _, dst, finish, path, departure = best
                job["transfer"] = dict(
                    dest=dst,
                    size_mbit=size,
                    sent_mbit=0.0,
                    paused=False,
                    gain_s=float(-cost),
                    reserved_until_s=int(stop),
                    prefetch=bool(ready[dst] > t),
                )
                if link.relay or link.pair_span_s:
                    job["transfer"].update(
                        path=path, hop=0, start_s=t, prefix={}, reroutes=0
                    )
                if link.joint:
                    slot = dict(
                        id=job["id"],
                        dst=dst,
                        start_s=int(finish - left),
                        end_s=int(finish),
                        local_end_s=int(local),
                        dispatch_s=int(departure),
                        mode="wait"
                        if departure > t
                        else ("relay" if len(path) > 2 else "direct"),
                    )
                    self.slots[dst] = job["slot"] = slot
                    job["transfer"]["start_s"] = departure
                reserved.update(path)
                ready[dst] = finish
            elif local <= deadline:
                if link.rolling:
                    job["slot"] = dict(
                        id=job["id"],
                        dst=src,
                        start_s=int(ready[src]),
                        end_s=int(local),
                        mode="local" if src == job["owner"] else "received",
                    )
                ready[src] = local
        if link.rolling:
            self.calendar_update(ordered, t, dt)

    def route(self, job, free, t, dt):
        """Half-duplex. Freeze the source copy until the final bit arrives."""
        req = self.config.switch
        link = req.link
        src = job.get("holder", job["owner"])
        transfer = job.get("transfer")
        if transfer is None:
            if src in free:
                return src
            if link.aware:
                return None
            if not free or self.buses[src].power["protected"] or src in self.busy:
                return None
            size = link.data_mbit + (
                link.checkpoint_mbit if job["left_s"] < req.job_s else 0.0
            )
            for dest in sorted(
                free - self.busy, key=lambda k: (-self.buses[k].power["soc"], k)
            ):
                dist, visible = self.visible(src, dest)
                eta = t + dt * np.ceil(
                    (size / link.mbps + link.latency_s + dist / 299792458) / dt
                )
                if (
                    visible
                    and not self.outage
                    and eta + job["left_s"] <= job["deadline_s"]
                ):
                    transfer = job["transfer"] = dict(
                        dest=dest, size_mbit=size, sent_mbit=0.0, paused=False
                    )
                    break
            else:
                return None
        if link.joint and t < transfer["start_s"]:
            return None
        path = transfer.get("path")
        rerouted = False
        if path:
            h = transfer["hop"]
            if transfer.get("arrival_s", np.inf) <= t and h + 1 < len(path) - 1:
                h += 1
                transfer["hop"] = h
                del transfer["arrival_s"]
                transfer["sent_mbit"] = transfer["prefix"].get(path[h + 1], 0.0)
                transfer["paused"] = True
            src, dst = path[h : h + 2]
            if (
                link.relay
                and not self.outage
                and "arrival_s" not in transfer
                and not self.visible(src, dst)[1]
            ):
                alt = self.path_to(
                    src,
                    transfer["dest"],
                    (self.reserved - set(path)) | set(path[:h]),
                    transfer["size_mbit"],
                    job["priority"] < 3,
                    t + dt * np.ceil(transfer["size_mbit"] / link.mbps / dt),
                )
                if alt:
                    path = transfer["path"] = path[:h] + alt
                    self.reserved.update(path)
                    # Release partial copies at abandoned relays. Preserve the
                    # destination prefix even while a replacement hop is active.
                    for peer in set(transfer["prefix"]) - set(path):
                        del transfer["prefix"][peer]
                    dst = path[h + 1]
                    transfer["sent_mbit"] = transfer["prefix"].get(dst, 0.0)
                    transfer["paused"] = True
                    transfer["reroutes"] += 1
                    rerouted = True
            if "arrival_s" not in transfer:
                transfer["reserved_until_s"] = int(
                    t
                    + dt
                    * np.ceil(
                        (transfer["size_mbit"] - transfer["sent_mbit"]) / link.mbps / dt
                    )
                )
        else:
            dst = transfer["dest"]
        distance, visible = self.visible(src, dst)
        sent = transfer["sent_mbit"]
        arrived = transfer.get("arrival_s")
        bits = 0.0
        if arrived is not None:
            if arrived <= t:
                job["holder"] = dst
                del job["transfer"]
                return dst if dst in free else None
            status = "flight"
        elif self.outage or not visible:
            status = "outage" if self.outage else "blocked"
        elif any(self.buses[k].power["protected"] for k in (src, dst)):
            status = "protected"
        elif (
            path
            and len(path) > 2
            and job["priority"] < 3
            and not sent
            and (
                any(
                    k in self.limited
                    or (
                        self.guards[k] is not None
                        and self.guards[k] < transfer["reserved_until_s"]
                    )
                    for k in (src, dst)
                )
            )
        ):
            status = "guard"
        elif src in self.busy or dst in self.busy:
            status = "busy"
        else:
            self.busy.update((src, dst))
            bits = min(transfer["size_mbit"] - sent, dt * link.mbps)
            duration = bits / link.mbps
            self.buses[src].radio_w = link.tx_w * duration / dt
            self.buses[dst].radio_w = link.rx_w * duration / dt
            status = "resume" if transfer["paused"] and sent else "send"
            transfer["sent_mbit"] += bits
            if bits >= transfer["size_mbit"] - sent:
                transfer["arrival_s"] = (
                    t + duration + link.latency_s + distance / 299792458
                )
        transfer["paused"] = not bits and arrived is None
        event = dict(
            id=job["id"],
            src=src,
            dst=dst,
            range_m=distance,
            visible=visible,
            status=status,
            step_mbit=bits,
            sent_mbit=transfer["sent_mbit"],
            size_mbit=transfer["size_mbit"],
            arrival_s=transfer.get("arrival_s"),
        )
        if link.aware:
            event.update(
                {k: transfer[k] for k in ("gain_s", "reserved_until_s", "prefetch")}
            )
        if path:
            transfer["prefix"][dst] = transfer["sent_mbit"]
            final = transfer["dest"]
            event.update(
                path=path.copy(),
                hop=h,
                rerouted=rerouted,
                reroutes=transfer["reroutes"],
                start_s=transfer["start_s"],
                final_sent_mbit=transfer["prefix"].get(final, 0.0),
                delay_s=(
                    transfer["arrival_s"] - transfer["start_s"]
                    if dst == final and "arrival_s" in transfer
                    else None
                ),
            )
        for key in (src, dst):
            self.buses[key].transfers.append(event)
        return None

    def assign(self, end):
        req = self.config.switch
        dt = self.config.step_s
        t = end - dt
        shared = req.jobs == "shared"
        link = getattr(req, "link", None)
        self.blocked_pair = None
        if link and link.pair_start_s <= t < link.pair_start_s + link.pair_span_s:
            keys = list(self.buses)
            self.blocked_pair = {keys[link.pair_a - 1], keys[link.pair_b - 1]}
        self.slots = {}
        self.busy = set()
        self.outage = bool(link and link.outage_s <= t < link.outage_s + link.span_s)
        if end and t % req.job_s == 0:
            batch = t // req.job_s
            for i, key in enumerate(self.buses):
                self.released += 1
                priority = req.priorities[(batch + i) % len(req.priorities)]
                self.pending.append(
                    dict(
                        id=self.released,
                        owner=key,
                        priority=priority,
                        release_s=t,
                        deadline_s=min(t + req.window_s, self.config.duration_s),
                        left_s=req.job_s,
                    )
                )
        value = link and link.value
        previous = (
            {k: getattr(b, "job", None) for k, b in self.buses.items()}
            if value and end
            else {}
        )
        free = set()
        for key, bus in self.buses.items():
            old = bus.power
            bus.job = None
            bus.radio_w = 0.0
            bus.transfers = []
            if not old or old["protected"]:
                continue
            defer, reserve = schedule(old, bus.supply, dt)
            if shared:
                # Spend daylight surplus before curtailment. Keep enough for essential
                # loads, and recover initial energy at the final full orbit's noon.
                period = old["day_s"] + old["shadow_left_s"]
                if not old["shadow"]:
                    bus.final_night = (
                        self.config.duration_s - t - old["entry_in_s"]
                        < period + old["shadow_left_s"] + old["day_s"] / 2
                        if old["entry_in_s"] is not None
                        else False
                    )
                if old["shadow"]:
                    margin = 0.48 if getattr(bus, "final_night", True) else -1.0
                    if link and link.balanced:
                        margin = bus.trim
                    elif link and link.rolling:
                        # A long post-eclipse charge arc can repay one task of
                        # flexible energy. Never borrow from the release floor.
                        daylight = min(
                            old["day_s"],
                            max(0.0, self.config.duration_s - t - old["shadow_left_s"]),
                        )
                        spare = max(0.0, daylight - old["day_s"] / 2)
                        surplus = max(
                            0.0,
                            bus.supply.array_w
                            - bus.supply.base_w
                            - old["aux_mean_w"]
                            - bus.supply.service_w,
                        )
                        flexible = min(0.5, req.job_s * bus.supply.service_w / 3420)
                        margin = max(
                            -1.0 - flexible, margin - spare * surplus * 0.95 / 3600
                        )
                    reserve = max(
                        bus.supply.release * bus.supply.capacity_wh
                        + old["shadow_left_s"]
                        * (bus.supply.base_w + old["aux_mean_w"])
                        / 3420,
                        reserve + margin,
                    )
                    defer = (
                        old["remaining_wh"] < reserve + bus.supply.service_w * dt / 3420
                    )
                elif (
                    link
                    and link.rolling
                    and old["soc"] > bus.supply.release
                    and old["solar_w"]
                    >= bus.supply.base_w + bus.supply.service_w + old["aux_mean_w"]
                ):
                    defer = False
                elif old["soc"] > bus.supply.initial_soc:
                    defer = False
            bus.reserve = reserve
            if not defer:
                free.add(key)
        # Finish feasible jobs first within a priority, with earliest deadline first.
        ordered = sorted(
            self.pending,
            key=lambda j: (-j["priority"], j["deadline_s"], j["left_s"], j["id"]),
        )
        if link and link.rolling and not ordered:
            self.calendar_update([], t, dt)
        if link and link.aware and ordered:
            # Preserve useful progress when a new batch arrives.
            if value:
                self.prioritize(ordered, free, t, dt)
            else:
                ordered.sort(key=lambda j: j["left_s"] == req.job_s)
            self.plan_links(ordered, free, t, dt)
        for job in ordered:
            if not free and not link:
                break
            owner = job["owner"]
            if not shared and (owner not in free or t >= job["release_s"] + req.job_s):
                continue
            if shared and job["left_s"] > job["deadline_s"] - t:
                continue
            key = (
                None
                if link
                else (
                    owner
                    if owner in free
                    else max(free, key=lambda k: (self.buses[k].power["soc"], k))
                )
            )
            if link:
                key = self.route(job, free, t, dt)
                if key is None:
                    continue
            if value and job["priority"] < 3 and key in self.limited:
                continue
            if link and link.rolling and "slot" not in job:
                continue
            if link and link.joint and job.get("slot") and job["slot"]["start_s"] > t:
                continue
            free.remove(key)
            job["left_s"] -= dt
            resumed = job.pop("paused_at_s", None)
            self.buses[key].job = current = job.copy()
            if value:
                if resumed is not None:
                    current["resumed_from_s"] = resumed
                prior = previous.get(key)
                if (
                    prior
                    and prior["left_s"]
                    and prior["priority"] < 3
                    and job["priority"] == 3
                ):
                    for interrupted in self.pending:
                        if (
                            interrupted["id"] == prior["id"]
                            and t + interrupted["left_s"] <= interrupted["deadline_s"]
                        ):
                            interrupted["paused_at_s"] = t
                            current["preempted_id"] = prior["id"]
                            break
            if not job["left_s"]:
                self.done[owner] += 1
                self.reward += job.get("weight", 0)
                if link and link.rolling:
                    self.finished.add(job["id"])
        if link and link.relay:
            for bus in self.buses.values():
                bus.cache_mbit = 0.0
            for j in self.pending:
                x = j.get("transfer")
                if (
                    x
                    and j["deadline_s"] - end >= j["left_s"]
                    and not ("arrival_s" in x and x["hop"] + 2 == len(x["path"]))
                ):
                    for peer, amount in x["prefix"].items():
                        if peer != x["dest"]:
                            self.buses[peer].cache_mbit += amount
        self.expired += sum(
            1 for j in self.pending if j["left_s"] and j["deadline_s"] <= end
        )
        self.pending = [
            j for j in self.pending if j["left_s"] and j["deadline_s"] > end
        ]


class Bus:
    def __init__(self, env, name):
        self.env = env
        self.name = name
        cfg = Hold(wheels=True, unload=True, viscous=1e-6)
        self.bank = WheelSet(env.bodies[name], cfg, env.config.step_s)
        self.bank.native.ModelTag = name + "_wheels"
        env.sim.AddModelToTask("dynamics", self.bank.native, None, 110)
        req = env.config.switch
        self.supply = Supply(
            tracking=req.tracking, hinge=req.hinge, mount_deg=req.mount_deg
        )
        self.forecast = 0.0
        self.early = False
        self.preempt = False
        self.return_reserve = 0.0
        self.power = {}
        self.budget = 1.0
        self.events = []
        self.energy = np.zeros(3)

    def begin(self, state, slot=0, axis=None):
        self.events = []
        # Budget the commanded dipole, not actuator capacity. WheelSet retains
        # its momentum-dependent override and full authority above 75% speed.
        self.budget = 1.0
        if self.env.config.switch.adaptive_unload:
            charge = max(0.0, min(1.0, (self.power["soc"] - self.supply.trip) / 0.6))
            self.budget = 0.20 + charge * (0.15 if self.power["shadow"] else 0.35)
        if slot and self.env.config.switch.predictive:
            from .fleet_jets import MOMENTS

            env = self.env
            dt = env.config.step_s
            # Frozen orientation, nominal feed over the next ten minutes. No credit
            # for future unloading. Use the active nozzle during thrust steering.
            feed = env.plan.feed[env.index : env.index + 600 // dt, slot]
            mass = (
                env.specs[self.name].mass_kg
                - env.specs[self.name].propellant_kg
                + env.fuel[self.name]
            )
            if axis is None:
                body = feed @ env.command_axes.T @ body_matrix(state.sigma_BN)
                moments = np.abs(body) @ MOMENTS[:3]
            else:
                moments = np.linalg.norm(feed, axis=1)[:, None] * MOMENTS[axis]
            cfg = self.bank.cfg
            h = self.bank.speeds() * cfg.wheel_js
            self.forecast = float(
                np.max(abs(h + np.cumsum(moments, axis=0) * mass * dt))
            )
            # During the coming inertial return reserve the angular momentum
            # needed to brake the current slew and execute the shortest rotation.
            self.return_reserve = 0.0
            left = env.plan.end - env.index * dt
            if (
                env.config.switch.economy
                and 0 < left <= 780
                and env.index * dt >= env.plan.start
            ):
                s = np.array(state.sigma_BN)
                length = np.linalg.norm(s)
                rate = min(0.036, 0.2 * np.arctan(length))
                inertia = env.specs[self.name].mass_kg * np.array([0.1, 0.08, 0.06])
                self.return_reserve = float(
                    max(
                        abs(
                            inertia
                            * (
                                np.array(state.omega_BN_B)
                                + rate * s / max(length, 1e-12)
                            )
                        )
                    )
                )
                self.forecast += self.return_reserve
            ratio = self.forecast / (cfg.wheel_js * cfg.wheel_speed)
            self.early = bool(
                ratio >= cfg.start_fraction
                and not self.bank.active
                and max(abs(h)) < cfg.start_fraction * cfg.wheel_js * cfg.wheel_speed
            )
            self.preempt = self.early or (self.preempt and ratio > cfg.stop_fraction)
            self.budget = max(self.budget, min(1.0, (ratio - 0.37) / 0.38))
        self.mag = self.bank.unload(
            state.r_BN_N,
            body_matrix(state.sigma_BN),
            self.env.radius,
            budget=self.budget,
            early=getattr(self, "preempt", False),
        )

    def drive(self, torque, moment, stamp, end, omega):
        b = self.bank
        speed = b.speeds()
        c = b.cfg
        request = limited(torque - self.mag + np.cross(omega, c.wheel_js * speed), 0.06)
        drag = c.viscous * speed
        b.drive(
            drag - limited(drag - request, 0.06), (end - stamp) * 1e-9, stamp, omega
        )
        self.events.append(
            [end, *speed, *[d.u_current for d in b.devices], *b.clipped.tolist()]
        )
        self.env.forces[self.name].extTorquePntB_B = (self.mag + moment)[
            :, None
        ].tolist()

    def observe(self, state):
        b = self.bank
        c = b.cfg
        dt = self.env.config.step_s if self.events else 0
        rw = state["wheels"] = b.read(state["omega_bn_b_rad_s"], dt or 1)
        speed = np.array(rw["speed_rad_s"])
        watts = np.full(3, c.idle_w)
        if dt:
            events = np.asarray(self.events)
            speeds = np.vstack([events[:, 1:4], speed])
            spans = (
                np.diff(events[:, 0], prepend=(self.env.index - 1) * self.env.dt_ns)[
                    :, None
                ]
                * 1e-9
            )
            work = events[:, 4:7] * (speeds[:-1] + speeds[1:]) * 0.5 * spans
            watts += np.maximum(work, 0).sum(0) / (dt * c.efficiency)
            self.energy += watts * dt / 3600
            rw["speed_limited"] = events[:, 7:10].any(0).tolist()
            rw["saturated"] = (np.abs(speeds).max(0) >= c.wheel_speed - 1e-9).tolist()
        coil = float(b.dipole @ b.dipole) * c.coil_ohm / c.coil_am2_per_a**2
        rw.pop("mean_friction_nm")
        rw.update(
            events=self.events,
            forecast_nms=self.forecast,
            return_reserve_nms=self.return_reserve,
            early=self.early,
            dipole_budget=self.budget,
            power_w=watts.tolist(),
            energy_wh=self.energy.tolist(),
            coil_w=coil,
            load_w=float(watts.sum() + coil),
        )
        req = self.env.config.switch
        old = self.power
        supply = self.supply
        if req.drive_w is None:
            state["power"] = self.power = supply.advance(
                old, state, self.env.radius, dt
            )
            return
        drive = supply.illumination(old, state, dt)[0]
        motor = (
            req.drive_w
            * min(
                1.0, abs(drive - old.get("drive_deg", 0.0)) / (supply.slew_deg_s * dt)
            )
            if dt
            else 0.0
        )
        defer, reserve = schedule(old, supply, dt)
        defer = defer and req.schedule_service
        if req.jobs != "off":
            defer = bool(dt and not old["protected"] and not self.job)
            reserve = getattr(self, "reserve", reserve)
        model = supply.model_copy(
            update=dict(
                base_w=supply.base_w + motor + (self.radio_w if req.link else 0.0),
                service_w=0.0 if defer else supply.service_w,
            )
        )
        state["power"] = self.power = power = model.advance(
            old, state, self.env.radius, dt
        )
        if req.jobs != "off":
            d = self.env.dispatch
            power.update(
                job=self.job,
                completed=d.done[self.name],
                released=d.released,
                expired=d.expired,
                queued=len(d.pending),
            )
        entry, dark, period = eclipse_window(state, self.env.radius)
        aux = motor + rw["load_w"]
        if req.link:
            aux += self.radio_w
            if req.link.rolling:
                power.update(
                    slot_conflicts=d.conflicts.get(self.name, 0),
                    execution_slots=d.calendar.get(self.name, []),
                    booking_changes=d.changes.get(self.name, []),
                    reward=d.reward,
                )
            if req.link.joint:
                power["execution_slot"] = getattr(self.env.dispatch, "slots", {}).get(
                    self.name
                )
            if req.link.relay:
                power["cache_mbit"] = self.cache_mbit
            if req.link.value:
                power["priority_guard"] = getattr(self, "priority_guard", None)
            power.update(
                transfers=self.transfers,
                radio_w=self.radio_w,
                radio_wh=old.get("radio_wh", 0.0) + self.radio_w * dt / 3600,
                outage=self.env.dispatch.outage,
            )
        mean = old.get("aux_mean_w", aux)
        power.update(
            drive_w=motor,
            drive_wh=old.get("drive_wh", 0.0) + motor * dt / 3600,
            entry_in_s=entry,
            shadow_left_s=dark,
            day_s=old["day_s"] if power["shadow"] and old else period - dark,
            aux_mean_w=mean + dt / (120 + dt) * (aux - mean),
            reserve_wh=reserve,
            deferred=defer,
            scheduled_loss_s=old.get("scheduled_loss_s", 0) + dt * int(defer),
            protection_loss_s=old.get("protection_loss_s", 0)
            + dt * int(power["interval_protected"]),
        )
        if req.link and req.link.balanced:
            update_balance(self, state["r_n_m"][2], power["remaining_wh"], req.job_s)
            power["balance"] = dict(
                orbit=self.orbits, node_wh=self.node_energy, trim_wh=self.trim
            )
