# 用途：Verify a single partition's limits with the adjacent partition left unchanged.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify a single partition's limits with the adjacent partition left unchanged."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_storage_full_policy_replay import FIRST, SECOND, capture


BASE = ((10_000_000, 1_000_000, 500_000, 120_000), (2_000_000, 200_000, 0, 0))
CASES = {"capacity": (0, 1_000_000), "write_rate": (2, 10_000), "read_rate": (3, 4_000)}
STORAGE_FIELDS = ("stored_bits", "written_bits", "read_bits", "rejected_bits")


def partitions(case):
    values = [list(row) for row in BASE]
    if case is not None:
        column, value = CASES[case]
        values[0][column] = value
    return values


def compare(model, case, base, trial):
    final = max(trial)
    ref, actual = base[final], trial[final]
    for time, row in trial.items():
        assert row[SECOND + "stored_bits"] == 200_000
        assert all(row[SECOND + field] == base[time][SECOND + field] for field in STORAGE_FIELDS)
        assert row[SECOND + "stored_bits"] < BASE[1][0]
    if case == "capacity":
        capacity = CASES[case][1]
        assert max(row[FIRST + "stored_bits"] for row in trial.values()) == capacity
        assert ref[FIRST + "stored_bits"] > capacity and actual[FIRST + "rejected_bits"] > ref[FIRST + "rejected_bits"]
    elif case == "write_rate":
        assert 0 < actual[FIRST + "written_bits"] <= CASES[case][1] * final + 1e-6
        assert actual[FIRST + "written_bits"] < ref[FIRST + "written_bits"]
    else:
        assert 0 < actual[FIRST + "read_bits"] <= CASES[case][1] * final + 1e-6
        assert actual[FIRST + "read_bits"] < ref[FIRST + "read_bits"]
        assert actual[FIRST + "stored_bits"] > ref[FIRST + "stored_bits"]
    print(model, case, {field: (ref[FIRST + field], actual[FIRST + field]) for field in STORAGE_FIELDS}, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8243) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        baseline = capture(browser, url, "drop_newest", False, partitions=partitions(None))
        trials = {case: capture(browser, url, "drop_newest", False, partitions=partitions(case)) for case in CASES}
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "case", "time_s", "signal", "baseline", "trial"))
        for case, runs in trials.items():
            for model, trial in runs.items():
                base = baseline[model]
                compare(model, case, base, trial)
                for time, row in trial.items():
                    for signal in (prefix + field for prefix in (FIRST, SECOND) for field in STORAGE_FIELDS):
                        writer.writerow((model, case, time, signal, base[time][signal], row[signal]))


if __name__ == "__main__":
    main()
