"""V4 paired fixed jets. Times in seconds, profiles in absolute simulation time."""

from dataclasses import dataclass
import numpy as np


class Scatter:
    """One hardware realization per jet, separate stream from navigation."""

    def __init__(self, cfg):
        self.rng = np.random.default_rng(cfg.jet_seed)
        self.devices = []
        for _ in range(2):
            gain = 1 + float(np.clip(self.rng.normal(), -3, 3)) * cfg.thrust_pct / 100
            y, z = np.tan(
                np.radians(np.clip(self.rng.normal(size=2), -3, 3) * cfg.axis_deg)
            )
            axis = np.array([1.0, y, z])
            self.devices.append(
                dict(gain=gain, axis_b=(axis / np.linalg.norm(axis)).tolist())
            )

    def pulse(self, cfg, device):
        record = dict(device)
        for key, std in [
            ("open_s", cfg.open_ms),
            ("close_s", cfg.close_ms),
            ("rise_s", cfg.rise_ms),
        ]:
            record[key] = max(
                0.0,
                getattr(cfg, key)
                + float(np.clip(self.rng.normal(), -3, 3)) * std / 1000,
            )
        record["open_s"] = min(record["open_s"], cfg.min_pulse_s + record["close_s"])
        return record


def wrench(records, jets, arm):
    a, b = (np.asarray(rec["hardware"]["axis_b"]) * f for rec, f in zip(records, jets))
    return a + b, np.array([arm * (a[2] - b[2]), 0.0, arm * (b[0] - a[0])])


def area(points):
    return sum((b - a) * (u + v) / 2 for (a, u), (b, v) in zip(points, points[1:]))


def truncate(points, end):
    out = [points[0]]
    for (a, u), (b, v) in zip(points, points[1:]):
        if b <= end:
            out.append([b, v])
        elif a < end:
            out.append([end, u + (v - u) * (end - a) / (b - a)])
            break
        else:
            break
    return out


@dataclass
class Jet:
    level: float = 0.0
    until: float = -1.0
    carry: float = 0.0
    impulse: float = 0.0
    estimate: float = 1.0
    axis: tuple = (1.0, 0.0, 0.0)
    samples: int = 0
    first: float | None = None

    def profile(self, t, dt, request, cfg, hardware=None, scatter=None, schedule=None):
        peak = cfg.max_thrust_n / 2
        if not cfg.pulsed:
            return [[t, request], [t + dt, request]], None
        # Pulse-width modulator. Pay back impulse error on later commands.
        demand = request * dt + self.carry
        width = (
            min(dt, demand / peak)
            if request > 0 and demand >= peak * cfg.min_pulse_s
            else 0.0
        )
        if cfg.compensate and width:
            loss = (
                cfg.open_s - cfg.close_s + (cfg.rise_s - cfg.fall_s) / 2
                if self.until < t
                else -cfg.close_s - cfg.fall_s / 2
            )
            width = min(
                dt, max(cfg.min_pulse_s, demand / (peak * self.estimate) + loss)
            )
        offset = 0.0
        if schedule is not None:
            width, offset = schedule
            if hardware is not None:
                hardware.update(offset_s=offset)
        points = [[t, self.level]]
        if width and scatter:
            hardware.update(scatter.pulse(cfg, hardware))
            cfg = cfg.model_copy(
                update={k: hardware[k] for k in ("open_s", "close_s", "rise_s")}
            )

        def ramp(end, on):
            a, u = points[-1]
            if end <= a:
                return
            target = peak if on else 0.0
            span = abs(target - u) / peak * (cfg.rise_s if on else cfg.fall_s)
            if span > end - a:
                points.append([end, u + (target - u) * (end - a) / span])
            else:
                if u != target:
                    points.append([a + span, target])
                if points[-1][0] < end:
                    points.append([end, target])

        start = t + offset + cfg.open_s
        if width and self.until >= t:
            # A new command before the valve seats cancels pending closure.
            start = t
        ramp(min(t + dt, self.until), True)
        if width:
            ramp(start, False)
            self.until = t + offset + width + cfg.close_s
            ramp(min(self.until, t + dt), True)
        ramp(t + dt, False)
        self.carry = (
            max(
                -peak * dt,
                min(
                    peak * cfg.min_pulse_s,
                    demand
                    - area(points) * (hardware["gain"] if hardware else self.estimate),
                ),
            )
            if request
            else 0.0
        )
        return points, width


def synchronize(pair, dt, requests, cfg):
    # Common impulse carry avoids an isolated pulse at the minimum width.
    peak = cfg.max_thrust_n / 2
    demand = sum(requests) * dt + sum(j.carry for j in pair)
    scale = peak * sum(j.estimate for j in pair)
    if not sum(requests) or demand < scale * cfg.min_pulse_s:
        return [(0.0, 0.0)] * 2
    loss = cfg.open_s - cfg.close_s + (cfg.rise_s - cfg.fall_s) / 2
    limit = dt - cfg.close_s - 3 * cfg.close_ms / 1000 - 1e-6
    width = min(limit, max(cfg.min_pulse_s, demand / scale + loss))
    trim = (
        (requests[1] / pair[1].estimate - requests[0] / pair[0].estimate)
        * dt
        / (2 * peak)
    )
    bound = min(
        # Keep pulses concentric but allow differential yaw unloading before saturation.
        0.05 * dt if cfg.degrade else 0.45 * min(cfg.rise_s, cfg.fall_s),
        limit - width,
        width - cfg.min_pulse_s,
    )
    trim = max(-bound, min(bound, trim))
    return [(width + s * trim, (abs(trim) - s * trim) / 2) for s in (-1, 1)]


def fire(pair, t, dt, requests, cfg, available_ns, scatter=None, *, timing=None):
    hardware = [d.copy() for d in scatter.devices] if scatter else [None, None]
    plan = (
        timing
        if timing is not None
        else (synchronize(pair, dt, requests, cfg) if cfg.proactive else [None, None])
    )
    profiles, widths = zip(
        *(
            jet.profile(t, dt, f, cfg, h, scatter, schedule)
            for jet, f, h, schedule in zip(pair, requests, hardware, plan)
        )
    )
    if scatter or cfg.compensate:
        # Forecasts only have the estimates saved at the planning boundary.
        profiles = [
            [[t, u * (h["gain"] if h else jet.estimate)] for t, u in profile]
            for profile, h, jet in zip(profiles, hardware, pair)
        ]
    # A shared tank cuts off both jets at the same instant.
    if sum(map(area, profiles)) > available_ns:
        lo, hi = t, t + dt
        for _ in range(55):
            mid = (lo + hi) / 2
            if sum(area(truncate(p, mid)) for p in profiles) > available_ns:
                hi = mid
            else:
                lo = mid
        profiles = [truncate(p, lo) + [[lo, 0.0], [t + dt, 0.0]] for p in profiles]
        for jet in pair:
            jet.until = -1.0
            jet.carry = 0.0
    records = []
    for jet, p, width, h in zip(pair, profiles, widths, hardware):
        ignition = next(
            (
                a
                for (a, u), (b, v) in zip(p, p[1:])
                if b > a and v > 0 and (u == 0 or (a == t and jet.level == 0))
            ),
            None,
        )
        if jet.first is None:
            jet.first = ignition
        jet.level = p[-1][1] / h["gain"] if h else p[-1][1] / jet.estimate
        impulse = area(p)
        jet.impulse += impulse
        if cfg.compensate and h:
            # Virtual individual thrust stand: completed pulse vector and flat-top force.
            if impulse > 0:
                vector = np.array(h["axis_b"]) * impulse
                jet.axis = tuple((vector / np.linalg.norm(vector)).tolist())
            plateau = max(
                (u for (a, u), (b, v) in zip(p, p[1:]) if b > a and u == v and u > 0),
                default=0,
            )
            if plateau:
                jet.samples += 1
                jet.estimate += (
                    plateau * 2 / cfg.max_thrust_n - jet.estimate
                ) / jet.samples
            h.update(estimate=jet.estimate, estimate_axis=jet.axis, samples=jet.samples)
        records.append(
            dict(
                **({"hardware": h} if h else {}),
                width_s=width,
                profile=p,
                ignition_s=ignition,
                first_s=jet.first,
                impulse_ns=impulse,
                total_ns=jet.impulse,
            )
        )
    if cfg.proactive:
        common = (pair[0].carry + pair[1].carry) / 2
        pair[0].carry = pair[1].carry = common
    return records


def segments(records, subdivisions=8):
    """Union of valve knots and ramp subdivisions, snapped to native nanoseconds."""
    profiles = [r["profile"] for r in records]
    knots = {round(t * 1e9) for p in profiles for t, _ in p}
    grid = set(knots)
    for p in profiles:
        for (a, u), (b, v) in zip(p, p[1:]):
            if u != v:
                grid.update(
                    round((a + (b - a) * i / subdivisions) * 1e9)
                    for i in range(1, subdivisions)
                )
    knots.update(
        round((a + b) * 0.5e9)
        for p in profiles
        for (a, u), (b, v) in zip(p, p[1:])
        if u != v
    )
    grid.update(knots)
    previous = [0.0] * len(records)
    start = min(grid)
    for end in sorted(grid)[1:]:
        # Integrate the original profiles, even for coincident rounded edges.
        cumulative = [
            r["impulse_ns"]
            if end == round(r["profile"][-1][0] * 1e9)
            else area(truncate(r["profile"], end / 1e9))
            for r in records
        ]
        dt = (end - start) / 1e9
        yield (
            end,
            dt,
            [(x - y) / dt for x, y in zip(cumulative, previous)],
            end in knots,
        )
        previous = cumulative
        start = end
