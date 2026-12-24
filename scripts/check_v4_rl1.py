# 用途：Verify V4 precision-follow browser trial logs against raw SQLite streams. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Verify V4 precision-follow browser trial logs against raw SQLite streams.
Run with the archive path and JSONL browser manifest. Requires enabled assertions.
"""

if not __debug__:
    raise RuntimeError("Verification requires assertions")
import sqlite3
import json
import zlib
import math
import sys
from pathlib import Path
import numpy as np

norm = np.linalg.norm
db = sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)
results = []
initial = {}
policies = {}
for line in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines():
    seed, method, mode, id, delta_phase, old_ui = json.loads(line)
    errs = []
    speeds = []
    m = json.loads(
        db.execute("select metadata from runs where id=?", (id,)).fetchone()[0]
    )
    cfg = m["config"]
    spec = cfg["satellites"][1]

    study = cfg["learning"]
    assert (
        study["task"] == "precision"
        and m["frame_count"] == 121
        and spec["thrust_limit_n"] == 0.2
        and cfg["j2"]
    )
    if mode == "train":
        assert study["seed"] == seed and len(m["learning"]["scores"]) == 8
        policies[id] = m["learning"]["policy"]
    elif method != "base":
        assert (
            policies[study["model_id"]] == m["learning"]["policy"]
            and not m["learning"]["scores"]
        )
    score = 0
    dist = []
    peak = 0

    def get(k):
        t, p = db.execute(
            "select time_ns,payload from telemetry where run=? and stream=? and seq=?",
            (id, k, i),
        ).fetchone()
        assert t == i * 5000000000
        return json.loads(zlib.decompress(p) if isinstance(p, bytes) else p)

    old = v = prev = mass = fuel = None
    for i in range(m["frame_count"]):
        c, s, relative = map(get, ["chief", "sat2", "relative"])
        log = relative["learning"]
        o = log["observation"]["sat2"]
        r = np.array(c["r_n_m"])
        z = np.cross(r, c["v_n_m_s"])
        z /= norm(z)
        x = r / norm(r)
        axes = np.array([x, np.cross(z, x), z])
        d = axes @ (s["r_n_m"] - r)
        dist.append(norm(d))
        e = d - o["target_rtn_m"]
        rate = (e - old) / 5 if i else np.zeros(3)
        assert np.allclose(d, o["r_rtn_m"], atol=1e-9, rtol=0) and np.allclose(
            rate, o["rate_rtn_m_s"], atol=1e-9, rtol=0
        )
        if mode == "test" and not i:
            assert initial.setdefault(seed, [c, s]) == [c, s]
        assert (
            abs(norm(e) - o["error_m"]) < 1e-8 and abs(norm(d) - o["nearest_m"]) < 1e-8
        )
        if i >= 60:
            errs.append(norm(e))
            speeds.append(norm(rate))
        if i:
            a = log["actions"]["sat2"]
            assert log["source_seq"] == i - 1
            assert a["force_n"] == s["force_n"]
            if method == "ppo":
                features = np.r_[
                    1.0,
                    np.tanh(old / 0.1),
                    np.tanh(v / 0.005),
                    np.tanh(norm(old)),
                    np.tanh(old @ v / 0.001),
                    min(1.0, fuel / 2),
                    min(1.0, dist[-2] / 200),
                ]
                residual = 0.4 * np.tanh(
                    features @ np.array(m["learning"]["policy"]["actor"])
                )
                assert np.allclose(a["residual_rtn"], residual, atol=1e-9, rtol=0)
                scale = 1 + residual
            else:
                q = m["learning"]["policy"].get(a["source_state"], [0] * 3)
                assert q[a["index"]] == max(q)
                scale = [0, 0.5, 1][a["index"]]
            force = (
                -mass
                * 0.09
                * (
                    prev
                    @ (
                        (
                            min(
                                0.03,
                                math.sqrt(1.3 * 0.2 / (mass * max(norm(old), 1e-12))),
                            )
                            * old
                            + v
                        )
                        * scale
                    )
                )
            )
            force *= min(1, 0.2 / max(norm(force), 1e-30))
            assert np.allclose(force, s["force_n"], atol=1e-9, rtol=0)
            delta = norm(force) * 5 / (spec["isp_s"] * 9.80665)
            assert abs(fuel - s["propellant_kg"] - delta) < 1e-11
            reward = (
                0.5 / (1 + norm(e) / 0.03)
                + 0.5 * (norm(e) <= 0.03 and norm(rate) <= 0.001)
                - 0.2 * norm(rate) / (0.001 + norm(rate))
                - 100 * delta
            )
            score += reward
            assert (
                abs(reward - log["reward"]) < 1e-8 and abs(score - log["score"]) < 1e-7
            )
            peak = max(peak, norm(force))
        old = e
        v = rate
        prev = axes.T
        mass = s["mass_kg"]
        fuel = s["propellant_kg"]
    assert str(format(score, ".3f")) in old_ui and min(dist) >= 100
    if mode == "test":
        results.append(
            [
                seed,
                method,
                1000 * np.sqrt(np.mean(np.square(errs))),
                1000 * max(errs),
                1000 * (spec["propellant_kg"] - fuel),
                score,
                min(dist),
                peak,
                max(speeds) * 1000,
                float(max(errs) <= 0.03 and max(speeds) <= 0.001),
            ]
        )
        print(seed, method, *np.round(results[-1][2:], 5))
assert len(results) == 15 and len(initial) == 5 and len(policies) == 10
for method in ["base", "q", "ppo"]:
    data = [r[2:] for r in results if r[1] == method]
    if data:
        print(method, len(data), np.mean(data, axis=0))
