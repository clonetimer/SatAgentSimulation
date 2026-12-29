"""Causal P4 decision supervisor. No training, native state mutation or score terms."""

from dataclasses import dataclass
from math import ceil, degrees, floor


def contact_union(windows, end_s):
    """Single transmitter, one-second simulation ticks, half-open time intervals."""
    merged = []
    for start, end in sorted(windows):
        start, end = max(0, ceil(start)), min(end_s, floor(end))
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


@dataclass(frozen=True)
class PassBudget:
    windows: list
    battery_wh: float
    rate_mbit_s: float
    packet_mbit: float
    image_mbit: float
    transmit_w: float
    observe_w: float
    charge_w: float
    shadow: tuple
    floor_soc: float = 0.35
    interval_s: int = 60
    acquisition_s: int = 120

    @classmethod
    def from_env(cls, env):
        sat = env.native.satellite
        args = sat.sat_args
        limit = env.steps * 60
        windows = contact_union(
            (o["window"] for o in sat.opportunities if o["type"] == "ground_station"),
            limit,
        )
        # V5 horizons are shorter than one orbit. The first transition may be an exit.
        entry, exit_ = map(float, sat.trajectory.next_eclipse(0))
        shadow = (entry, exit_) if entry < exit_ else (0, exit_)
        idle = (
            -args["basePowerDraw"] + len(sat.dynamics.rwPowerList) * args["rwBasePower"]
        )
        return cls(
            windows,
            args["batteryStorageCapacity"] / 3600,
            -args["transmitterBaudRate"] / 1e6,
            -args["transmitterPacketSize"] / 1e6,
            env.image_size,
            idle - args["transmitterPowerDraw"],
            # Gross observation planning allowance includes 15 W for moving wheels.
            idle - args["instrumentPowerDraw"] + 15,
            max(0, 1361 * args["panelArea"] * args["panelEfficiency"] - idle),
            shadow,
        )

    def capacity(self, after):
        # Never bank fractional packets across a loss of contact.
        return sum(
            floor(max(0, end - max(start, after)) * self.rate_mbit_s / self.packet_mbit)
            * self.packet_mbit
            for start, end in self.windows
        )

    def tx_wh(self, mbit):
        return ceil(mbit / self.rate_mbit_s) * self.transmit_w / 3600

    def ready_at(self, start, deficit_wh):
        if deficit_wh <= 0:
            return start
        enter, leave = self.shadow
        # Allow one solar acquisition manoeuvre before relying on charging.
        start += self.acquisition_s
        if not self.charge_w:
            return max([start, *(b for _, b in self.windows)])
        need = ceil(3600 * deficit_wh / self.charge_w)
        if start < leave and start + need > enter:
            need += leave - max(start, enter)
        return start + need

    def decide(self, frames, targets, mask, proposal):
        f = frames[-1]
        now, stored = f["seconds"], f["storage_mbit"]
        free_wh = (f["soc"] - self.floor_soc) * self.battery_wh
        queued_value = sum(t["value"] for t in targets if f["buffers"][t["id"]] > 0)
        pending = f["opportunities"]
        remaining = self.capacity(now)
        current = next((b - now for a, b in self.windows if a <= now < b), 0)
        wait = min(
            [
                self.interval_s,
                *(t["start_s"] - now for t in targets if t["start_s"] > now),
            ]
        )
        info = dict(
            at_s=now,
            proposal=proposal,
            pass_s=current,
            remaining_mbit=remaining,
            queued_mbit=stored,
            available_wh=free_wh,
            reserve_wh=self.tx_wh(stored),
            queued_value=queued_value,
            candidates=[],
        )

        def take(index, reason):
            if not mask[index]:
                raise RuntimeError("P4 supervisor selected an unavailable action")
            info["reason"] = reason
            return index, info

        for i, item in enumerate(pending, 2):
            if not mask[i]:
                continue
            # Estimate remaining slew, settle and one capture from this angle only.
            duration = min(
                ceil(item["closes_in_s"]), ceil(20 + degrees(item["angle_rad"]))
            )
            cost = self.observe_w * duration / 3600
            required = stored + self.image_mbit
            reserve = self.tx_wh(required)
            ready = self.ready_at(now + duration, cost + reserve - free_wh)
            capacity = self.capacity(ready)
            expiring = sum(
                o["value"]
                for o in pending
                if o != item and o["closes_in_s"] <= duration
            )
            loss = expiring + (queued_value if capacity < stored else 0)
            info["candidates"].append(
                dict(
                    index=i,
                    target=item["id"],
                    duration_s=duration,
                    observe_wh=cost,
                    reserve_wh=reserve,
                    ready_s=ready,
                    capacity_mbit=capacity,
                    opportunity_cost=loss,
                    net_value=(item["value"] if capacity >= required else 0) - loss,
                )
            )

        if f["soc"] < self.floor_soc:
            return take(0, "low_soc")
        if mask[1] and self.capacity(now + wait) < stored:
            return take(1, "last_pass")
        # A rule-based dispatcher needs only the physical estimates and gates.
        if proposal is None:
            info["reason"] = "dispatch"
            return None, info
        choices = info["candidates"]

        def budget(n):
            return (
                self.acquisition_s + n * self.interval_s
            ) * self.observe_w / 3600 + self.tx_wh(stored + n * self.image_mbit)

        info["batch_wh"] = budget(len(pending)) if pending else self.tx_wh(stored)
        if (
            proposal == 1
            and choices
            and f["collected_mbit"]
            and free_wh < info["batch_wh"]
        ):
            # Interrupting an observation sequence costs a fresh acquisition.
            # Defer only if an urgent image fits now and a later pass alone
            # can still drain the entire batch after all image windows close.
            after_batch = now + ceil(max(o["closes_in_s"] for o in pending))
            if self.capacity(after_batch) >= stored + len(pending) * self.image_mbit:
                best = max(choices, key=lambda c: c["net_value"])
                if (
                    best["net_value"] >= max(t["value"] for t in targets)
                    and best["observe_wh"] + best["reserve_wh"] <= free_wh
                ):
                    return take(best["index"], "batch")
        if proposal < 2:
            return take(proposal, "policy")

        candidate = next(c for c in choices if c["index"] == proposal)
        # Pack the remaining windows by deadline. Before beginning a sequence
        # we can still charge without throwing away a partially completed slew.
        if not stored and not any(p["target"] for p in frames):
            priority = max(x["value"] for x in pending)
            urgent = [o for o in pending if o["value"] == priority]
            protected = urgent if free_wh < budget(len(urgent)) else pending
            slack = min(
                o["closes_in_s"] - self.acquisition_s - j * self.interval_s
                for j, o in enumerate(protected, 1)
            )
            info.update(slack_s=slack, protected=[o["id"] for o in protected])
            in_shadow = self.shadow[0] <= now < self.shadow[1]
            if (
                free_wh < info["batch_wh"]
                and wait <= slack
                and self.charge_w
                and not in_shadow
                and self.capacity(now + wait + self.acquisition_s)
                >= len(protected) * self.image_mbit
            ):
                return take(0, "prepare")

        # Do not start another capture at the expense of an undeliverable
        # backlog. When closing windows compete, keep the more valuable option.
        if (
            candidate["capacity_mbit"] < stored + self.image_mbit
            or candidate["net_value"] < 0
        ):
            best = max(choices, key=lambda c: c["net_value"])
            if best["net_value"] > max(0, candidate["net_value"]):
                return take(best["index"], "opportunity")
            if mask[1]:
                return take(1, "protect_delivery")
            if candidate["capacity_mbit"] < stored + self.image_mbit:
                return take(0, "reserve")
        return take(proposal, "policy")
