# 用途：Verify scheduled station handover and storage balance through the workbench.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify scheduled station handover and storage balance through the workbench."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import MODELS, page_archive


STATIONS = ((0, 0, 0, 5, 900_000), (0, -2, 0, 5, 800_000))
SELECTED = "comm.radio.selected_station"
VISIBLE = "comm.radio.visible_station_count"
ELIGIBLE = "comm.radio.eligible_station_count"
CUTOFF = 20
VISIBILITY = tuple(f"ground_station.station_{n}.has_access" for n in (1, 2))
AVAILABILITY = tuple(f"ground_station.station_{n}.available" for n in (1, 2))
STORED = tuple(f"comm.data_queue.stream_{n}.queue_bits" for n in (1, 2))
SENT = tuple(f"comm.data_queue.stream_{n}.downlinked_bits" for n in (1, 2))
LOSSES = tuple(f"comm.data_queue.stream_{n}.{loss}" for n in (1, 2)
               for loss in ("rejected_bits", "evicted_bits"))


def configure(restrict):
    def enter(page, picker):
        if restrict:
            page.get_by_role("button", name="添加可用窗口").click()
            page.locator('[name="station-window-1-0"]').select_option("1")
            page.locator('[name="station-window-1-1"]').fill("0")
            page.locator('[name="station-window-1-2"]').fill(str(CUTOFF))
        picker.select_option("星上存储")
        page.locator('[name="storage-partition-count"]').select_option("2")
        for n in (1, 2):
            for column, value in enumerate((3_000_000_000, 8_000_000, 2_500_000, 2_000_000)):
                page.locator(f'[name="storage-partition-{n}-{column}"]').fill(str(value))
        picker.select_option("下传队列")
        page.locator('[name="installed-queue-count"]').select_option("2")
    return enter


def forwarded(rows, whole):
    prior = total = 0.0
    rate = "comm.downlink_bps" if whole else "comm_data.transmitter_storage_node_baud_bps"
    for time, row in rows.items():
        total = row["comm.cumulative_delivered_bits"] if whole else total - row[rate] * (time - prior)
        prior = time
        assert math.isclose(total, sum(row[key] for key in SENT), abs_tol=1e-3)
        assert not any(row[key] for key in LOSSES)
        if not row[SELECTED]:
            assert row[rate] == 0
    return total, sum(row[key] for key in STORED), rate


def compare(baseline, trial, whole):
    assert all(tuple(row[key] for key in VISIBILITY) == tuple(baseline[t][key] for key in VISIBILITY)
               for t, row in trial.items())
    assert all(row[AVAILABILITY[1]] and row[AVAILABILITY[0]] == (t < CUTOFF)
               for t, row in trial.items())
    assert all(row[key] for row in baseline.values() for key in AVAILABILITY)
    assert baseline[CUTOFF][SELECTED] == trial[CUTOFF - 1][SELECTED] == 1
    assert trial[CUTOFF][SELECTED] == 2
    assert trial[CUTOFF][VISIBLE] == 2 and trial[CUTOFF][ELIGIBLE] == 1
    assert CUTOFF == next(t for t, row in trial.items() if row[SELECTED] == 2)
    base_total, base_queue, rate = forwarded(baseline, whole)
    trial_total, trial_queue, _ = forwarded(trial, whole)
    second_station = [t for t, row in trial.items() if row[SELECTED] == 2 and abs(row[rate]) > 0]
    assert second_station and base_total > trial_total
    assert math.isclose(trial_queue - base_queue, base_total - trial_total, abs_tol=1e-3)
    return (second_station[0], second_station[-1], base_total, trial_total, base_queue, trial_queue)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    evidence = []
    with local_server(8197) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for route, model in MODELS:
            baseline, trial = [
                page_archive(browser, url, route, model, True, stations=STATIONS, configure=configure(restrict),
                             timing={"duration_s": 100, "sample_s": 1, "step_s": 1})
                for restrict in (False, True)
            ]
            print(model, compare(baseline, trial, not route), flush=True)
            evidence.append((model, baseline, trial))
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "time_s", "signal", "unrestricted", "station_1_off_at_20_s"))
        for model, baseline, trial in evidence:
            native = (("comm.geometric_access", "comm.active", "comm.downlink_bps", "comm.cumulative_delivered_bits")
                      if model.startswith("whole_spacecraft") else ("comm_data.transmitter_storage_node_baud_bps",))
            for time, row in trial.items():
                for key in (SELECTED, VISIBLE, ELIGIBLE, *VISIBILITY, *AVAILABILITY, *SENT, *STORED, *native):
                    writer.writerow((model, time, key, baseline[time][key], row[key]))


if __name__ == "__main__":
    main()
