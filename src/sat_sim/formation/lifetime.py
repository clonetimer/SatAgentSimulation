"""Offline RL3 policy, 24 dispatch returns and constrained continuous execution."""

import json
import sqlite3
import zlib
from contextlib import closing
from uuid import uuid4
import numpy as np
from .cooperative import Cooperative, burden
from .geometry import SafetyStop
from .minfuel import WEEK_G

HORIZON = 24


def longevity(days, used, initial):
    active = used > 0
    if not active.any():
        return None, 0.0
    remaining = float(days * np.min((initial[active] - used[active]) / used[active]))
    return remaining, 240 * (1 - np.exp(-days)) * 365 / (365 + remaining)


def features(spent, base, wait):
    return np.r_[1.0, wait, (spent - spent.mean()) / 5, base / base.sum(), base.sum()]


def signature(cfg):
    return {
        k: v
        for k, v in cfg.items()
        if k
        not in ("lifetime_model", "timing_seed", "mappo", "mappo_source", "agent_link")
    }


def train(root, ids):
    from .fleet import Fleet

    spec = None
    samples = []
    seeds = []
    for ident in ids:
        file = root / (ident + ".sqlite3")
        if not file.is_file():
            raise ValueError("未找到训练归档")
        with closing(
            sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            meta = json.loads(
                db.execute("select metadata from runs where id=?", (ident,)).fetchone()[
                    0
                ]
            )
            cfg = Fleet.model_validate(meta["config"]).model_dump(mode="json")
            if not (
                cfg["cooperative"]
                and not cfg["mappo"]
                and not cfg["lifetime_model"]
                and cfg["geometry_pct"] == 5
                and cfg["j2"]
                and meta["frame_count"] == 120961
            ):
                raise ValueError("请选择七天 J₂、5% 容差的原版寿命均衡归档")
            if seeds and (signature(cfg) != spec or cfg["timing_seed"] in seeds):
                raise ValueError("训练工况必须一致，种子不能重复")
            spec = signature(cfg)
            seeds.append(cfg["timing_seed"])
            initial = np.array(
                [s["propellant_kg"] * 1000 for s in cfg["satellites"][1:]]
            )

            def read(key, seq):
                raw = db.execute(
                    "select payload from telemetry where run=? and stream=? and seq=?",
                    (ident, key, seq),
                ).fetchone()
                if raw is None:
                    raise ValueError("训练归档不完整")
                return json.loads(zlib.decompress(raw[0]))

            steps = []
            scores = []
            for i in range(1261):
                log = read("relative", i * 96)["geometry"]["timing"]
                spent = initial - np.array(
                    [
                        read(k, i * 96)["propellant_kg"] * 1000
                        for k in meta["members"][1:]
                    ]
                )
                scores.append(log["score"] - longevity(i / 180, spent, initial)[1])
                if log.get("state") is not None and i + HORIZON <= 1260:
                    steps.append(
                        (
                            i,
                            features(
                                spent, np.array(log["nominal_ns"]), log["eligible"]
                            ),
                            log,
                        )
                    )
            for i, x, log in steps:
                samples.append((x, scores[i + HORIZON] - scores[i], log))
    if len(samples) < 10:
        raise ValueError("有效决策不足")
    # Fit a state baseline, then advantage-weighted action regression.
    x = np.stack([s[0] for s in samples])
    returns = np.array([s[1] for s in samples])

    def ridge(a, b, w):
        return np.linalg.solve(
            a.T @ (w[:, None] * a) + 0.05 * np.eye(a.shape[1]), (a.T * w) @ b
        )

    adv = returns - x @ ridge(x, returns, np.ones(len(x)))
    weights = np.exp(np.clip(adv / max(0.01, adv.std()), -2, 2))
    burns = np.array([s[2]["burn"] for s in samples])
    assigned = np.array([s[2]["assigned_ns"] for s in samples])[burns]
    shares = assigned / assigned.sum(1, keepdims=True)
    eligible = x[:, 1] > 0
    model = dict(
        id=uuid4().hex,
        sources=ids,
        seeds=seeds,
        spec=spec,
        horizon=HORIZON,
        count=len(samples),
        allocation=ridge(x[burns], shares, weights[burns]).tolist(),
        coast=ridge(x[eligible], 1.0 - burns[eligible], weights[eligible]).tolist(),
    )
    (root / "models").mkdir(exist_ok=True)
    (root / "models" / (model["id"] + ".json")).write_text(
        json.dumps(model, allow_nan=False)
    )
    return model


def load_model(root, cfg):
    file = root / "models" / (cfg.lifetime_model + ".json")
    if not file.is_file():
        raise ValueError("未找到寿命策略模型")
    m = json.loads(file.read_text())
    if (
        m["spec"] != signature(cfg.model_dump(mode="json"))
        or cfg.timing_seed in m["seeds"]
    ):
        raise ValueError("请使用相同训练工况和独立评估种子")
    return m


class Frozen(Cooperative):
    penalty = 0.0

    def sample(self, states, error, shots, tol, terminal):
        log = super().sample(states, error, shots, tol, terminal)
        days = next(iter(states.values()))["time_ns"] / 8.64e13
        life, cost = longevity(days, self.used, self.initial * 1000)
        delta = cost - self.penalty
        self.penalty = cost
        self.score -= delta
        log.update(
            score=self.score,
            reward=log["reward"] - delta,
            remaining_days=life,
            life_cost=delta,
        )
        return log

    def decide(self, info, base, wait):
        x = features(self.used, base, wait)
        rng = self.policy.rng
        prob = float(np.clip(x @ self.model["coast"], 0, 1)) if wait else 0.0
        coast = rng.random() < prob
        raw = np.maximum(0.01, x @ self.model["allocation"])
        raw *= np.exp(-0.35 * (self.used - self.used.mean()) + rng.normal(0, 0.03, 3))
        share = raw / raw.sum()
        request = base.sum() * share
        info.update(
            state=x.tolist(),
            action=int(not coast),
            coast_probability=prob,
            request_ns=request.tolist(),
        )
        return coast, request, share

    def coordinate(self, info, diag, dv, peak, tol, mass, rotations, isp, replan):
        def impulse(move):
            return np.abs(
                np.einsum("sji,sj->si", rotations, move[1:] * mass[:, None])
            ).sum(1)

        base = impulse(dv)
        free = bool(
            dv.any()
            and diag["guard_mode"] == "hold"
            and not diag["released"]
            and not diag.get("guard_override")
            and diag.get("passive_min_m", 0) >= 350
        )
        wait = bool(
            free and not self.cooldown and peak < 0.99 * tol and diag.get("coast_ok")
        )
        info.update(
            version=4,
            proposed=bool(dv.any()),
            eligible=wait,
            cooldown=self.cooldown,
            nominal_ns=base.tolist(),
            action=None,
            state=None,
            accepted=False,
        )
        self.cooldown = max(0, self.cooldown - 1)
        if free and info.get("stale"):
            info["fallback"] = "stale"
            free = False
        if free:
            coast, request, share = self.decide(info, base, wait)
            if coast:
                dv.fill(0.0)
                self.cooldown = 12
                diag["after_pct"] = diag["coast_pct"]
                info["accepted"] = True
            else:
                trial = dict(
                    weekly_used_g=diag["weekly_used_g"],
                    weekly_limit_g=WEEK_G,
                    released=False,
                    screen_coast=True,
                    allocation_cap_ns=(
                        np.maximum(request, 0.85 * base) + 0.02 * base.sum()
                    ).tolist(),
                    allocation_price=np.exp(
                        0.35 * (base / base.sum() - share)
                    ).tolist(),
                )
                if "local_scale" in info:
                    from .minfuel import VALVE

                    cmd = dv.copy()
                    cmd[1:] *= np.asarray(info["local_scale"])[:, None]
                    q = np.abs(
                        np.einsum("sji,sj->si", rotations, cmd[1:] * mass[:, None])
                    )
                    small = (q > 1e-10) & (q < self.limit[:, None] * VALVE.min_pulse_s)
                    cmd[1:][small.any(axis=1)] = dv[1:][small.any(axis=1)]
                    trial = dict(
                        weekly_used_g=diag["weekly_used_g"],
                        weekly_limit_g=WEEK_G,
                        released=False,
                        screen_coast=True,
                        _local_command=cmd,
                    )
                try:
                    candidate, _, _ = replan(trial)
                except SafetyStop:
                    candidate = None
                if candidate is not None and candidate.any():
                    cost = impulse(candidate)
                    factor = 1000 / (isp * 9.80665)

                    def price(a):
                        return burden(self.used + a * factor) + 2 * float(a @ factor)

                    info["candidate_ns"] = cost.tolist()
                    if (
                        trial["guard_mode"] == "hold"
                        and not trial.get("guard_override")
                        and not trial["released"]
                        and np.max(abs(candidate - dv)) > 1e-10
                        and price(cost) <= price(base) + 1e-9
                        and cost.sum() >= 0.8 * base.sum()
                        and np.all(
                            cost * factor + diag["weekly_used_g"] <= WEEK_G + 1e-9
                        )
                    ):
                        dv[:] = candidate
                        diag.update(trial)
                        info["accepted"] = True
        info.update(burn=bool(dv.any()), assigned_ns=impulse(dv).tolist())
