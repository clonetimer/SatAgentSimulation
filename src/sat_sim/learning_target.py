"""V5 per-target contextual learning and native slew telemetry."""

import numpy as np


def surface(lat, lon):
    a, b = np.radians([lat, lon])
    return 6378137 * np.array([np.cos(a) * np.cos(b), np.cos(a) * np.sin(b), np.sin(a)])


class SlewLog:
    def __init__(self, sat):
        d = sat.dynamics
        self.limit = float(sat.fsw.insControl.attErrTolerance)
        self.logs = []
        for msg in [sat.fsw.attGuidMsg, *[rw.nodePowerOutMsg for rw in d.rwPowerList]]:
            log = msg.recorder()
            d.simulator.AddModelToTask(d.task_name, log, ModelPriority=-1)
            self.logs.append(log)

    def sample(self, frame, observing, duration=60):
        guide, *power = self.logs
        error = np.linalg.norm(guide.sigma_BR, axis=1)
        watts = -sum(x.netPower for x in power)
        if duration <= 0 or len(error) != duration or len(watts) != duration:
            raise RuntimeError("Slew samples do not span the decision interval")
        moving = error > self.limit
        frame.update(
            slew_s=int(moving.sum()) if observing else 0,
            slew_wh=float(watts[moving].sum() / 3600) if observing else 0.0,
            mrp_limit=self.limit,
            mrp_norm=error.tolist() if observing else [],
            wheel_w=watts.tolist() if observing else [],
        )
        for log in self.logs:
            log.clear()


def contacts(d, stations, remaining):
    # Short horizon circular extrapolation in the rotating frame, for ranking only.
    r = np.array(d["r_BN_P"])
    v = np.array(d["v_BN_P"])
    rate = np.linalg.norm(v) / np.linalg.norm(r)
    phase = np.arange(0, min(remaining, 1200), 30)[:, None] * rate
    track = r * np.cos(phase) + v * np.sin(phase) / rate
    access = np.zeros(len(track), dtype=bool)
    for station in stations:
        site = surface(station["lat"], station["long"])
        ray = track - site
        access |= ray @ (site / np.linalg.norm(site)) >= np.sin(
            np.radians(10)
        ) * np.linalg.norm(ray, axis=1)
    return np.flatnonzero(access) * 30


class TargetPolicy:
    """Learn capture likelihood, arrival time and wheel energy by context."""

    def __init__(self, seed, model):
        self.rng = np.random.default_rng(seed)
        self.model = {} if model is None else model

    def decide(self, d, ready, current, remaining, stations, training):
        slots = contacts(d, stations, remaining)
        candidates = []
        for t in ready:
            ray = surface(t["lat"], t["lon"]) - d["r_BN_P"]
            angle = float(
                np.degrees(
                    np.arccos(
                        np.clip(np.dot(d["axis_P"], ray) / np.linalg.norm(ray), -1, 1)
                    )
                )
            )
            window = t["end_s"] - current["seconds"]
            key = f"{int(angle // 30)}:{min(int(window // 60), 3)}:{int(t['id'] == current['target'])}"
            n, hits, seconds, energy = self.model.get(key, [0, 0, 0.0, 0.0])
            # Four virtual samples regularize sparsely visited angles.
            estimate = (seconds + 4 * min(60, 5 + angle * 0.55)) / (n + 4)
            cost = (energy + 4 * estimate * 2 / 3600) / (n + 4)
            chance = (hits + 4 * min(0.95, 60 / (15 + angle * 0.85))) / (n + 4)
            needed = estimate / max(0.15, chance)
            delivery = slots[slots >= max(60, needed)]
            wait = float(delivery[0]) if len(delivery) else None
            score = (
                t["value"]
                * chance
                * (1 + 60 / window)
                * (1 if wait is not None else 0.2)
            )
            score -= needed / 120 + cost / max(0.03, current["soc"] - 0.32)
            candidates.append(
                dict(
                    id=t["id"],
                    context=key,
                    angle_deg=angle,
                    window_s=window,
                    estimate_s=needed,
                    estimate_wh=cost,
                    contact_s=wait,
                    score=score,
                )
            )
        # Prefer a forward pass when the earlier target still leaves a full
        # decision interval for the next one. Reversing order costs a slew.
        for candidate in candidates:
            finish = 60 * max(1, int(np.ceil(candidate["estimate_s"] / 60)))
            for other in candidates:
                if (
                    candidate["window_s"] < other["window_s"]
                    and finish <= candidate["window_s"]
                    and finish + 60 <= other["window_s"]
                    and candidate["contact_s"] is not None
                ):
                    candidate["score"] += (
                        next(t["value"] for t in ready if t["id"] == other["id"]) * 0.75
                    )
        send = current["visible"] and current["storage_mbit"] > 0
        if current["soc"] < 0.35 or (not send and not ready):
            return 0, None, candidates
        if send and (not ready or not np.any(slots >= 60) or remaining <= 120):
            return 2, None, candidates
        if training and self.rng.random() < 0.2:
            index = int(self.rng.integers(len(ready)))
        else:
            index = max(range(len(ready)), key=lambda i: candidates[i]["score"])
        return 1, ready[index], candidates

    def update(self, frame):
        item = next(x for x in frame["candidates"] if x["id"] == frame["target"])
        stats = self.model.setdefault(item["context"], [0, 0, 0.0, 0.0])
        stats[0] += 1
        stats[1] += int(frame["collected_mbit"] > 0)
        stats[2] += frame["slew_s"]
        stats[3] += frame["slew_wh"]


def assign_credit(frames, targets):
    """Trace a completed delivery to its own imaging decisions. Never edit rewards."""
    adjustments = [0.0] * len(frames)
    attempts = {job["id"]: [] for job in targets}
    values = {job["id"]: job["value"] for job in targets}
    delivered = set()
    for i, frame in enumerate(frames):
        if frame["target"]:
            attempts[frame["target"]].append(i)
        for key in frame["completed"]:
            if key in delivered:
                continue
            delivered.add(key)
            origin = attempts[key]
            if not origin or frame["buffers"][key] or frame["action"] != 2:
                raise ValueError("Credit requires a captured and fully delivered image")
            share = values[key] * 0.5
            adjustments[i] -= share
            for k in origin:
                adjustments[k] += share / len(origin)
    if abs(sum(adjustments)) > 1e-8:
        raise RuntimeError("Mission credit is not conserved")
    for frame, delta in zip(frames[1:], adjustments[1:], strict=True):
        frame["training_credit"] = frame["reward"] + delta
    return [f["training_credit"] for f in frames[1:]]
