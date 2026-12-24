# 用途：Compare historical excursions from two seven-day triangle runs. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Compare historical excursions from two seven-day triangle runs.

Usage: compare_joint.py DB INDEPENDENT_ID COORDINATED_ID OUTPUT_CSV
"""

import csv
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np


def compare(db, base, joint, out):
    def config(ident, expected):
        (raw,) = db.execute("SELECT metadata FROM runs WHERE id=?", (ident,)).fetchone()
        meta = json.loads(raw)
        assert meta["config"].pop("coordinated", False) == expected
        assert meta["frame_count"] == 302401
        for k in ("id", "created"):
            del meta[k]
        return meta

    assert config(base, False) == config(joint, True)

    def frame(ident, stream, seq):
        ns, raw = db.execute(
            "SELECT time_ns, payload FROM telemetry WHERE run=? AND stream=? AND seq=?",
            (ident, stream, seq),
        ).fetchone()
        assert ns == seq * 2_000_000_000
        return json.loads(raw)

    edges = ["chief-deputy", "chief-third", "deputy-third"]

    def stats(ident, seq):
        rel = frame(ident, "relative", seq)["edges"]
        vect = [np.subtract(rel[k]["r_rtn_m"], rel[k]["target_rtn_m"]) for k in edges]
        assert np.linalg.norm(vect[1] - vect[0] - vect[2]) < 1e-7
        norms = np.linalg.norm(vect, axis=1)
        result = list(norms * 1000)
        for role in ("deputy", "third"):
            jets = frame(ident, role, seq)["jets"]
            result.extend(
                [
                    sum(j["impulse_ns"] > 0 for j in jets),
                    sum(j["impulse_ns"] for j in jets),
                ]
            )
        return result

    names = [
        "主从1误差mm",
        "主从2误差mm",
        "从星间误差mm",
        "从1有推力喷口数",
        "从1冲量Ns",
        "从2有推力喷口数",
        "从2冲量Ns",
    ]
    out.writerow(
        ["帧", "时间s", *[mode + k for mode in ["独立", "协同"] for k in names]]
    )
    count = 0
    for seq, raw in db.execute(
        "SELECT seq,payload FROM telemetry WHERE run=? AND stream='relative' AND seq>=300 ORDER BY seq",
        (base,),
    ):
        if json.loads(raw)["max_error_m"] > 0.03:
            row = stats(joint, seq)
            out.writerow([seq, seq * 2, *stats(base, seq), *row])
            count += 1
    print("original violations", count)


if __name__ == "__main__":
    with (
        sqlite3.connect(
            Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True
        ) as db,
        open(sys.argv[4], "w", encoding="utf-8-sig", newline="") as out,
    ):
        compare(db, sys.argv[2], sys.argv[3], csv.writer(out))
