# 用途为分离整星协同策略中两个学习决策的贡献。
# 参数包括冻结模型归档和样本索引。
# 输出为独立复评的配对差异表。
"""Separate the two learned decisions on RL-F holdouts, without retraining.

Run with the native V5 Python. Reads completed web archives only and puts
diagnostic branches outside the workbench. A repeated run rechecks saved
branches before reusing them.
"""

import argparse
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import sys
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from validate_v5_joint_batch import DOCS, audit, check, digest, table
from learning_autonomy_worker import make_env, rollout, serialize


def isolate(model, control):
    """Keep one head intact. Tie the other one's logits to its expert action."""
    spec = deepcopy(model["actor"])
    last = spec["layers"][-1]
    for i in range(2, 5) if control == "schedule" else range(2):
        last["weight"][i] = [0.0] * len(last["weight"][i])
        last["bias"][i] = 0.0
    return {"actor": spec}


def replay(env, d, c, control, root, initial):
    key = c["seed"]
    checkpoint = isolate(d["joint"], control)
    path = root / f"{d['id']}-{key}-{control}.zip"
    if not path.is_file():
        stats, trace = rollout(
            env, key, "joint", d["policy"], d["hierarchy"]["experts"], checkpoint
        )
        temp = path.with_suffix(".partial")
        with ZipFile(temp, "w", ZIP_DEFLATED, compresslevel=2) as z:
            z.writestr("trace.json", serialize(trace))
            z.writestr("summary.json", serialize(stats))
        temp.replace(path)
    with ZipFile(path) as z:
        raw = z.read("trace.json")
        trace = json.loads(raw)
        stats = json.loads(z.read("summary.json"))
    check(
        trace["seed"] == key
        and trace["strategy"] == "joint"
        and trace["stage"] == "F"
        and trace["frames"][0] == initial,
        "diagnostic initial state",
    )
    audit.check_policy("F", "joint", trace["actions"], d["policy"])

    @lru_cache(None)
    def field(k):
        return np.array([f[k] for f in trace["frames"]])

    verified = audit.orbit(
        dict(d, joint=checkpoint), dict(seed=key, joint=stats), "joint", trace, field
    )
    field.cache_clear()
    return dict(
        id=d["id"],
        delta_km=d["settings"]["delta_km"],
        seed=key,
        joint_seed=d["joint"]["training_seed"],
        control=control,
        frames=len(trace["frames"]),
        raw_sha256=sha256(raw).hexdigest(),
        **stats,
        **verified,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--index", type=Path, default=DOCS / "learning-v5-joint-index.csv")
    args = p.parse_args()
    check(
        args.out.resolve() != args.source.resolve(), "use a separate output directory"
    )
    args.out.mkdir(parents=True, exist_ok=True)
    rows = []
    for item in table(args.index):
        if item["scope"] != "batch":
            continue
        path = audit.parent_path(item["archive"], args.source)
        check(digest(path) == item["sha256"], "unexpected source")
        d = audit.read_summary(path)
        check(
            d["id"] == item["archive"]
            and d["joint"]["sha256"] == item["actor_sha256"]
            and d["joint"]["source"] == item["joint_source"],
            "unmatched actor",
        )
        env = make_env(d["settings"], d["training_seed"], d["policy"].get("curriculum"))
        try:
            check(env.contract == d["mission"], "plant mismatch")
            with ZipFile(path) as z:
                for c in d["cases"]:
                    initial = json.loads(z.read(f"{c['seed']}/joint.json"))["frames"][0]
                    for name in ("schedule", "pace"):
                        rows.append(replay(env, d, c, name, args.out, initial))
                    print(
                        d["id"],
                        c["seed"],
                        *(r["slew_s"] for r in rows[-2:]),
                        flush=True,
                    )
        finally:
            # BSK-RL 1.4 only constructs the simulator at the first reset.
            # A fully cached group never enters reset().
            if hasattr(env.sim, "simulator"):
                env.close()
    audit.write_table(args.out / "learning-v5-joint-effects.csv", rows)


if __name__ == "__main__":
    main()
