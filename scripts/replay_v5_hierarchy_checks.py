# 用途为独立复评整星分层控制的补充样本。
# 参数包括归档目录、样本组与输出目录。
# 输出为逐项检查结果和汇总表。
"""Re-evaluate two supplemental RL-F cohorts in a separate V5 state folder.

Point SAT_SIM_RL_PYTHON at the native BSK-RL interpreter. Each case uses
the original three frozen teams and the unmodified V5 evaluation worker.
Re-running verifies completed sets and executes only missing ones.
"""

import argparse
import os
from pathlib import Path
import re
import sys
import uuid

if __package__:
    from .validate_v5_hierarchy_batch import DOCS, audit, check, groups, table
else:
    from validate_v5_hierarchy_batch import DOCS, audit, check, groups, table

sys.path.insert(0, str(DOCS.parents[1] / "src"))
from sat_sim import learning_autonomy_api as api
from sat_sim.learning_momentum_api import run_trace_worker


def requests(cohort):
    if cohort == "stability":
        for c in table(DOCS / "learning-v5-autonomy-stability-cases.csv"):
            if c["group"] == "additional":
                yield int(c["train"]), float(c["delta"]), [int(c["seed"])]
    else:
        for i, train in enumerate((6105, 7205, 8305)):
            for j, delta in enumerate((-2.0, 1.75)):
                start = 870301 + 4 * i + 2 * j
                yield train, delta, [start, start + 1]


def replay(src, dest, cohort):
    check(
        not dest.resolve().is_relative_to(src.resolve()),
        "use an isolated output directory",
    )
    dest.mkdir(parents=True, exist_ok=True)
    main = table(DOCS / "learning-v5-hierarchy-index.csv")
    known = {int(n) for r in main for n in r["samples"].split()}
    old = {
        int(r["seed"]): r
        for r in table(DOCS / "learning-v5-autonomy-stability.csv")
        if r["arm"] == "last"
    }
    rows = []
    for train, delta, samples in requests(cohort):
        check(not known.intersection(samples), "overlapping samples")
        known.update(samples)
        team = next(
            r
            for r in main
            if int(r["training_seed"]) == train and r["scope"] == "batch"
        )
        planner = audit.read_summary(src / (team["source_F"] + ".zip"))
        spec = api.Repeat(
            settings=dict(stage="F", delta_km=delta),
            samples=samples,
            experts={s: team["source_" + s] for s in "ABCDE"},
        )
        job = api.inputs(spec, planner)
        job["hierarchy"] = api.bind_experts(src, spec, planner)
        check(job["hierarchy"]["version"] == team["version"], "different flight logic")
        link = dest / f"set-{samples[0]}.txt"
        if not link.exists():
            job["id"] = uuid.uuid4().hex
            run_trace_worker(
                dest,
                os.environ["SAT_SIM_RL_PYTHON"],
                os.environ.copy(),
                job,
                "autonomy",
                api.verify,
            )
            link.write_text(job["id"], encoding="ascii")
        key = link.read_text(encoding="ascii")
        check(re.fullmatch("[a-f0-9]{32}", key), "invalid set ID")
        path = dest / (key + ".zip")
        d = audit.read_summary(path)
        check(
            d["id"] == key
            and d["policy_source"] == planner["id"]
            and d["hierarchy"] == job["hierarchy"]
            and d["settings"] == job["settings"]
            and [c["seed"] for c in d["cases"]] == samples,
            "cached set has different conditions",
        )
        batch = audit.verify(path, src)
        for r in batch:
            if cohort == "stability" and r["arm"] == "ppo":
                ref = old[r["seed"]]
                check(
                    int(ref["train"]) == train
                    and float(ref["delta"]) == delta
                    and r["raw_sha256"] == ref["raw_sha256"],
                    "historical PPO trace changed",
                )
            rows.append(dict(cohort=cohort, delta_km=delta, **r))
        print(train, delta, samples, key, [r["success"] for r in batch], flush=True)
    check(
        len(rows) == (45 if cohort == "stability" else 36),
        "incomplete supplemental runs",
    )
    audit.write_table(dest / f"{cohort}-checks.csv", rows)
    report = list(groups(rows))
    audit.write_table(dest / f"{cohort}-summary.csv", report)
    for r in report[:3]:
        print(r["arm"], r["success"], r["n"], r["delivered"], r["requested"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive_dir", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("cohort", choices=("stability", "fresh"))
    args = cli.parse_args()
    replay(args.archive_dir, args.output, args.cohort)
