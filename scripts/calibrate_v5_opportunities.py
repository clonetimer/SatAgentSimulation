# 用途为校准观测窗口的可靠性估计。
# 参数包括高优先级观测尝试记录与结果路径。
# 输出为分组校准误差对比。
"""One offline check of a proposed V5 observation-window reliability signal.

Input is the high-priority attempt histogram from diagnose_v5_delivery.py.
No policy is optimized, scored on unexecuted choices, or changed by this file.
"""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

import numpy as np
from sklearn.isotonic import IsotonicRegression


def read_histogram_by_set(path):
    groups = {key: defaultdict(list) for key in ("evaluation", "unseen")}
    with path.open(encoding="utf-8", newline="") as stream:
        for r in csv.DictReader(stream):
            if r["outcome"] not in {
                "expired",
                "imaged",
                "charge",
                "retarget",
                "radio",
                "horizon",
            }:
                raise ValueError("Unknown attempt outcome")
            groups[r["set"]][int(r["fleet"]), r["pressure"]].append(
                (
                    int(r["case"]),
                    int(r["slack_s"]),
                    int(r["count"]),
                    {"imaged": 1, "expired": 0}.get(r["outcome"], -1),
                )
            )
    return {
        label: {key: np.asarray(rows, dtype=int) for key, rows in batch.items()}
        for label, batch in groups.items()
    }


def fit(data):
    """Fit three fixed benchmarks to completed or timed-out attempts only."""
    _, margin, count, success = data[data[:, 3] >= 0].T

    def rate(mask):
        return float(np.average(success[mask], weights=count[mask]))

    curve = IsotonicRegression(increasing=True, out_of_bounds="clip")
    curve.fit(margin, success, sample_weight=count)
    return {
        "attempts": int(count.sum()),
        "interrupted": int(data[:, 2].sum() - count.sum()),
        "constant": rate(slice(None)),
        "negative": rate(margin < 0),
        "nonnegative": rate(margin >= 0),
        "margin_s": curve.X_thresholds_.tolist(),
        "probability": curve.y_thresholds_.tolist(),
    }


def evaluate(curve, data):
    """Brier error per resolved observation. Cluster whole scenarios for the CI."""
    seeds, margin, count, success = data[data[:, 3] >= 0].T
    probabilities = np.stack(
        [
            np.full(margin.shape, curve["constant"]),
            np.where(margin < 0, curve["negative"], curve["nonnegative"]),
            np.interp(margin, curve["margin_s"], curve["probability"]),
        ]
    )
    loss = (probabilities - success) ** 2
    errors = np.average(loss, axis=1, weights=count)
    ids, indices = np.unique(seeds, return_inverse=True)
    by_seed = np.bincount(indices, weights=count)
    difference = np.bincount(indices, weights=(loss[1] - loss[2]) * count)
    resamples = np.random.default_rng(5200).integers(len(ids), size=(10000, len(ids)))
    # All model seeds and repeated attempts for a case travel together.
    deltas = difference[resamples].sum(axis=1) / by_seed[resamples].sum(axis=1)
    lo, hi = np.quantile(deltas, (0.025, 0.975))
    return dict(
        scenarios=len(ids),
        attempts=int(count.sum()),
        interrupted=int(data[:, 2].sum() - count.sum()),
        observed_rate=float(np.average(success, weights=count)),
        predicted_rate=float(np.average(probabilities[2], weights=count)),
        brier_constant=float(errors[0]),
        brier_two_bins=float(errors[1]),
        brier_monotone=float(errors[2]),
        gain=float(errors[1] - errors[2]),
        gain_ci95=[float(lo), float(hi)],
    )


def compare(calibration, validation):
    if not calibration or calibration.keys() != validation.keys():
        raise ValueError("Inconsistent fleet sizes or pressure groups")
    fit_ids = set().union(*(set(a[:, 0]) for a in calibration.values()))
    test_ids = set().union(*(set(a[:, 0]) for a in validation.values()))
    if fit_ids & test_ids:
        raise ValueError("The calibration and validation scenarios must be disjoint")
    result = []
    for key, old in sorted(calibration.items()):
        curve = fit(old)
        result.append(
            dict(
                fleet=key[0],
                pressure=key[1],
                calibration=curve,
                validation=evaluate(curve, validation[key]),
            )
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attempts", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    groups = read_histogram_by_set(args.attempts)
    results = compare(groups["evaluation"], groups["unseen"])
    for row in results:
        v = row["validation"]
        print(
            row["fleet"],
            row["pressure"],
            v["attempts"],
            *(
                round(x, 5)
                for x in [
                    v["brier_constant"],
                    v["brier_two_bins"],
                    v["brier_monotone"],
                    *v["gain_ci95"],
                ]
            ),
        )
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(results, stream, indent=2, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
