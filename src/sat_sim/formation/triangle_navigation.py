"""Delayed relative navigation for V4 triangles, with the chief as known reference."""

from collections import deque
from typing import Annotated, Literal

import numpy as np
from pydantic import Field

from .dynamics import Settings, axes


Delay = Annotated[int, Field(ge=0, le=600, multiple_of=2)]


class Crosslinks(Settings):
    resilient: bool = False
    improved_predictor: bool | None = None

    @property
    def filtered_feedback(self):
        # Old archives used a single switch for both functions.
        return (
            self.resilient
            if self.improved_predictor is None
            else self.improved_predictor
        )

    delay_1_s: Delay = 2
    delay_2_s: Delay = 4
    delay_12_s: Delay = 2
    loss_pct: float = Field(5, ge=0, le=100)
    seed: int = Field(73, ge=0, le=2147483647)
    start_s: int = Field(259200, ge=0, le=604800, multiple_of=2)
    duration_s: int = Field(60, ge=0, le=604800, multiple_of=2)
    link: Literal["all", "chief-deputy", "chief-third", "deputy-third"] = "all"


class TriangleNavigation(Settings):
    links: Crosslinks | None = None
    range_mm: float = Field(3, ge=0, le=1000)
    position_mm: float = Field(5, ge=0, le=1000)
    velocity_mm_s: float = Field(0.05, ge=0, le=100)
    delay_s: Literal[0, 2, 4, 6, 8, 10] = 2
    seed: int = Field(42, ge=0, le=2147483647)


ROLES = ("deputy", "third")
KEYS = ("chief-deputy", "chief-third", "deputy-third")
LINKS = np.array([[1.0, 0.0], [0.0, 1.0], [-1.0, 1.0]])


def fuse(raw, ranges, c, valid=None):
    # Linearized weighted least squares for two relative vectors and all three ranges.
    pos = raw[:, :3].copy()
    if c.position_mm:
        diffs = LINKS @ pos
        lengths = np.linalg.norm(diffs, axis=1)
        unit = diffs / np.maximum(lengths[:, None], 1e-12)
        h = (LINKS[:, :, None] * unit[:, None, :]).reshape(3, 6)
        if valid is not None:
            h = h * valid[:, None]
        s = h @ h.T + np.eye(3) * max((c.range_mm / c.position_mm) ** 2, 1e-12)
        pos += (h.T @ np.linalg.solve(s, ranges - lengths)).reshape(2, 3)
    return pos


class Receiver:
    def __init__(self, c, dt, gravity):
        self.c, self.dt, self.gravity = c, dt, gravity
        self.rng = np.random.default_rng(c.seed)
        self.queue = deque(maxlen=1 + c.delay_s // dt)
        if c.links:
            links = c.links
            self.radio = np.random.default_rng(links.seed)
            self.lag = (
                np.array([links.delay_1_s, links.delay_2_s, links.delay_12_s]) // dt
            )
            self.queue = deque(maxlen=1 + c.delay_s // dt + int(max(self.lag)))
            self.last = [0] * 3
            self.last_ranges = [0.0] * 3
        self.solution = None
        self.epoch = -1

    def propagate(self, state, old, new):
        # Relative velocity Verlet, with observed thrust as a midpoint impulse.
        p, v = state

        def differential(r, x):
            return np.array([self.gravity(r + d) for d in x]) - self.gravity(r)

        half = v + 0.5 * (self.dt * differential(old, p) + new["dv"])
        pos = p + self.dt * half
        return pos, half + 0.5 * (self.dt * differential(new["r"], pos) + new["dv"])

    def filtered(self, prior, item):
        """Relative ECI [p1,p2,v1,v2]. Only delivered observations are used."""
        c, dt = self.c, self.dt
        b = item["basis"]
        rp = max(1e-12, (c.position_mm * 0.001) ** 2)
        rv = max(1e-16, (c.velocity_mm_s * 0.001) ** 2)
        if item["seq"] == 0:
            return (*item["initial"], np.diag([rp] * 6 + [rv] * 6))
        p, v, P = prior["filter"]
        old, r = prior["r"], item["r"]

        # Simpson velocity quadrature and first moment of measured impulse.
        def diff(center, x):
            return np.array([self.gravity(center + y) for y in x]) - self.gravity(
                center
            )

        a = diff(old, p)
        g = self.gravity(old)
        mid = (old + r) / 2 - g * dt**2 / 8
        am = diff(mid, p + v * (dt / 2) + a * (dt**2 / 8))
        x = (
            p
            + v * dt
            + (a + 2 * am) * (dt**2 / 6)
            + item["dv"] * (dt / 2)
            + item["shift"]
        )
        u = v + (a + 4 * am + diff(r, x)) * (dt / 6) + item["dv"]
        # First-order gravity gradient for covariance, J2 in state propagation.
        grad = (3 * np.outer(old, old) / (old @ old) - np.eye(3)) * (
            np.linalg.norm(g) / np.linalg.norm(old)
        )
        F = np.eye(12)
        F[:6, 6:] = dt * np.eye(6)
        F[6:9, :3] = F[9:, 3:6] = dt * grad
        P = F @ P @ F.T
        P.flat[::13] += np.array([1e-14] * 6 + [1e-15] * 6) * dt
        ok = item["valid"]
        if not ok.any():
            return x, u, P
        H = []
        res = []
        var = []
        wx, wy, wz = item["omega"]
        spin = np.array([[0, -wz, wy], [wz, 0, -wx], [-wy, wx, 0]])
        for k in np.flatnonzero(ok[:2]):
            h = np.zeros((6, 12))
            h[:3, 3 * k : 3 * k + 3] = h[3:, 6 + 3 * k : 9 + 3 * k] = b
            h[3:, 3 * k : 3 * k + 3] = -b @ spin
            H.extend(h)
            res.extend(item["raw"][k] - np.r_[b @ x[k], b @ (u[k] - spin @ x[k])])
            var.extend([rp] * 3 + [rv] * 3)
        for k in np.flatnonzero(ok):
            delta = LINKS[k] @ x
            norm = max(np.linalg.norm(delta), 1e-9)
            H.append(np.r_[np.outer(LINKS[k], delta / norm).ravel(), np.zeros(6)])
            res.append(item["ranges"][k] - norm)
            var.append(max(1e-12, (c.range_mm * 0.001) ** 2))
        H = np.asarray(H)
        PH = P @ H.T
        K = np.linalg.solve(H @ PH + np.diag(var), PH.T).T
        dx = K @ res
        P = P - K @ PH.T
        return x + dx[:6].reshape(2, 3), u + dx[6:].reshape(2, 3), (P + P.T) * 0.5

    def supervise(self, P, seq):
        # Three-dimensional RMS scale for each baseline, including cross-covariance.
        s = P[:3, :3]
        t = P[3:6, 3:6]
        sigma = np.sqrt(
            np.maximum(
                0, [np.trace(x) for x in (s, t, s + t - P[:3, 3:6] - P[3:6, :3])]
            )
        )
        age = (seq - min(self.last)) * self.dt
        if not seq:
            self.phase = "normal"
            self.good = 0
        risk = float(max(sigma))
        nominal = self.c.delay_s + int(max(self.lag)) * self.dt
        if age >= nominal + 20 or (seq > 60 and risk >= 0.004):
            self.phase = "degraded"
            self.good = 0
        elif self.phase != "normal":
            if age <= nominal + 8 and risk < 0.002:
                self.good += self.dt
                self.phase = "recovering" if self.good < 30 else "normal"
            else:
                self.good = 0
                self.phase = "degraded"
        mix = 0.0 if self.phase == "normal" else 1.0 - self.good / 30
        return dict(
            mode=self.phase,
            sigma_m=sigma.tolist(),
            age_s=int(age),
            reserve_m=mix * min(0.009, max(0.003, 2 * risk)),
        )

    def exchange(self, seq, r, dv, raw, ranges, basis, omega, shift):
        """Replay only the fixed-lag window when asynchronous observations arrive."""
        c = self.c
        link = c.links
        if len(self.queue) == self.queue.maxlen:
            if link.resilient or link.filtered_feedback:
                self.anchor = self.queue[0]
            if not link.filtered_feedback:
                self.solution = self.queue[0]["state"]
            self.last_r = self.queue[0]["r"]
        self.queue.append(
            dict(
                seq=seq,
                r=r,
                dv=dv,
                shift=shift,
                raw=raw,
                ranges=ranges,
                basis=basis,
                omega=omega,
                initial=(
                    fuse(raw, ranges, c) @ basis,
                    raw[:, 3:] @ basis + np.cross(omega, fuse(raw, ranges, c) @ basis),
                )
                if seq == 0
                else None,
                valid=np.zeros(3, dtype=bool),
            )
        )
        sensor = c.delay_s // self.dt
        source = self.queue[max(0, len(self.queue) - 1 - sensor)]
        now = seq * self.dt
        draw = self.radio.random(3)
        status = []
        replay = 0
        for k, key in enumerate(KEYS):
            down = (
                link.link in ("all", key)
                and link.start_s <= now < link.start_s + link.duration_s
            )
            if not seq:
                self.last_ranges[k] = float(ranges[k])
                self.queue[0]["valid"][k] = True
            if seq > sensor:
                source.setdefault("sent", [False] * 3)[k] = (
                    not down and draw[k] >= link.loss_pct / 100
                )
            age = sensor + int(self.lag[k])
            code = "down" if down else "wait"
            if seq > age and not down:
                packet = self.queue[-1 - age]
                # A blackout flushes packets still in flight.
                flushed = (
                    link.link in ("all", key)
                    and link.duration_s > 0
                    and now - int(self.lag[k]) * self.dt
                    < link.start_s + link.duration_s
                    <= now
                )
                if flushed:
                    code = "wait"
                elif packet["sent"][k]:
                    replay = max(replay, age)
                    code = "rx"
                    packet["valid"][k] = True
                    self.last[k] = packet["seq"]
                    self.last_ranges[k] = float(packet["ranges"][k])
                else:
                    code = "loss"
            status.append(code)
        telemetry = dict(
            status=status, source_seq=self.last.copy(), ranges_m=self.last_ranges.copy()
        )
        if link.resilient or link.filtered_feedback:
            # Recompute from the oldest changed epoch, never assimilate twice.
            i = len(self.queue) - 1 - replay
            prior = self.queue[i - 1] if i else getattr(self, "anchor", None)
            for j in range(i, len(self.queue)):
                packet = self.queue[j]
                packet["filter"] = self.filtered(prior, packet)
                prior = packet
            x, u, P = prior["filter"]
            # For guard-only trials the auxiliary filter supplies risk only.
            # The original observer below retains its own history and feedback.
            if link.resilient:
                telemetry["guard"] = self.supervise(P, seq)
            if link.filtered_feedback:
                return (x, u), source, telemetry
        state = self.solution
        prev = getattr(self, "last_r", None)
        for packet in self.queue:
            if packet["seq"] == 0:
                state = packet["initial"]
            else:
                state = self.propagate(state, prev, packet)
                ok = packet["valid"]
                if ok.any():
                    p, v = state
                    b = packet["basis"]
                    obs = packet["raw"].copy()
                    obs[~ok[:2], :3] = (p @ b.T)[~ok[:2]]
                    pos = fuse(obs, packet["ranges"], c, ok) @ b
                    vel = obs[:, 3:] @ b + np.cross(packet["omega"], pos)
                    state = (
                        p + (0.09 if c.position_mm else 1.0) * (pos - p),
                        v
                        + (0.12 if c.velocity_mm_s else 1.0) * (vel - v) * ok[:2, None],
                    )
            packet["state"] = state
            prev = packet["r"]
        return state, source, telemetry

    def sample(self, frame, spin):
        c = self.c
        edges = frame["relative"]["edges"]
        seq = frame["seq"]
        r, v, h, basis = axes(frame["chief"])
        omega = spin(r, v, h, basis)
        raw = np.array([edges[k]["r_rtn_m"] + edges[k]["v_rtn_m_s"] for k in KEYS[:2]])
        raw += (
            self.rng.normal(size=(2, 6))
            * np.array([c.position_mm] * 3 + [c.velocity_mm_s] * 3)
            * 0.001
        )
        ranges = (
            np.array([edges[k]["range_m"] for k in KEYS])
            + self.rng.normal(size=3) * c.range_mm * 0.001
        )
        if not c.links:
            pos = fuse(raw, ranges, c) @ basis
            vel = raw[:, 3:] @ basis + np.cross(omega, pos)
        dv = np.array(
            [
                np.array(frame[k]["force_n"]) * self.dt / frame[k]["mass_kg"]
                for k in ROLES
            ]
        )
        if c.links:
            state, source, telemetry = self.exchange(
                seq,
                r,
                dv,
                raw,
                ranges,
                basis,
                omega,
                np.array([frame[k].get("pulse_shift_n_m", [0.0] * 3) for k in ROLES])
                if c.links.resilient or c.links.filtered_feedback
                else None,
            )
        else:
            self.queue.append(
                dict(seq=seq, r=r, dv=dv, obs=(pos, vel), raw=raw, ranges=ranges)
            )
            source = self.queue[0]
            # First noisy fix initializes the filter. Never re-assimilate a held fix.
            if self.solution is None:
                self.solution = source["obs"]
            elif self.epoch != source["seq"]:
                prop = self.propagate(self.solution, self.last_r, source)
                self.solution = tuple(
                    a + gain * (b - a)
                    for a, b, gain in zip(
                        prop,
                        source["obs"],
                        (
                            0.09 if c.position_mm else 1.0,
                            0.12 if c.velocity_mm_s else 1.0,
                        ),
                    )
                )
            self.epoch = source["seq"]
            self.last_r = source["r"]
            state = self.solution
            prev = self.last_r
            for item in list(self.queue)[1:]:
                state = self.propagate(state, prev, item)
                prev = item["r"]
        p, v = state
        estimated = np.hstack((p @ basis.T, (v - np.cross(omega, p)) @ basis.T))
        frame["relative"]["triangle_nav"] = dict(
            source_seq=source["seq"],
            **({"links": telemetry} if c.links else {}),
            ranges_m=source["ranges"].tolist(),
            raw_rtn=source["raw"].tolist(),
            estimate_rtn=estimated.tolist(),
        )
        feedback = {}
        for key, x in zip(KEYS, LINKS @ estimated):
            ref = edges[key]
            err = x[:3] - ref["target_rtn_m"]
            feedback[key] = dict(
                target_rtn_m=ref["target_rtn_m"],
                target_v_rtn_m_s=ref["target_v_rtn_m_s"],
                error_rtn_m=err,
                error_m=float(np.linalg.norm(err)),
                v_rtn_m_s=x[3:],
            )
        return dict(
            edges=feedback, max_error_m=max(e["error_m"] for e in feedback.values())
        )
