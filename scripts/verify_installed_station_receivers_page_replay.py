# 用途：Verify independent receiver changes at station 2 through both workbench forms.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify independent receiver changes at station 2 through both workbench forms."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import MODELS, page_archive, set_parameter


CASES = {"frequency_hz": 2_200_800_000, "bandwidth_hz": 100_000, "gain_dbi": 30, "noise_temp_k": 5_000}
STATION = "comm.radio.selected_station"
MARGIN = "comm.link_budget.margin_db"
PRE = "comm.link_budget.predicted_ebn0_db"
QUEUES = tuple(f"comm.data_queue.stream_{n}.queue_bits" for n in (1, 2))
SENT = tuple(f"comm.data_queue.stream_{n}.downlinked_bits" for n in (1, 2))
LOSSES = tuple(f"comm.data_queue.stream_{n}.{loss}" for n in (1, 2)
               for loss in ("rejected_bits", "evicted_bits"))


def configure(receiver):
    def enter(page, picker):
        if receiver:
            field, value = receiver
            page.locator('[name="receiver-station-select"]').select_option("2")
            page.locator(f'[name="receiver-2-{field}"]').fill(str(value))
            page.locator('[name="receiver-station-select"]').select_option("1")
            assert page.locator(f'[name="receiver-1-{field}"]').input_value() == ""
        picker.select_option("下行链路")
        set_parameter(page, picker, "rf_required_ebn0_db", -50)
        picker.select_option("星上存储")
        page.locator('[name="storage-partition-count"]').select_option("2")
        for n in (1, 2):
            for column, value in enumerate((3_000_000_000, 8_000_000, 2_500_000, 2_000_000)):
                page.locator(f'[name="storage-partition-{n}-{column}"]').fill(str(value))
        picker.select_option("下传队列")
        page.locator('[name="installed-queue-count"]').select_option("2")
    return enter


def compare(baseline, trial, whole):
    rate = "comm.downlink_bps" if whole else "comm_data.transmitter_storage_node_baud_bps"
    assert all(row[STATION] == baseline[t][STATION] for t, row in trial.items())
    first = [t for t, row in baseline.items() if row[STATION] == 1]
    second = [t for t, row in baseline.items() if row[STATION] == 2]
    assert first and second and max(first) < min(second)
    for t in first:
        assert all(baseline[t][field] == trial[t][field] for field in (PRE, MARGIN, rate, *QUEUES, *SENT)), t
    assert any(baseline[t][MARGIN] != trial[t][MARGIN] for t in second), "station 2 margin did not change"
    start = max(t for t in trial if t < min(second))
    end = max(trial)
    total = []
    for rows in (baseline, trial):
        assert not any(row[key] for row in rows.values() for key in LOSSES)
        sent = sum(rows[end][key] - rows[start][key] for key in SENT)
        delivered = (rows[end]["comm.cumulative_delivered_bits"] - rows[start]["comm.cumulative_delivered_bits"]
                     if whole else -sum(rows[t][rate] * 5 for t in second))
        assert math.isclose(sent, delivered, abs_tol=1e-3)
        total.append((sent, sum(rows[end][key] for key in QUEUES)))
    assert math.isclose(total[1][1] - total[0][1], total[0][0] - total[1][0], abs_tol=1e-3)
    return rate, total


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    evidence = []
    with local_server(8198) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for route, model in MODELS:
            def archive(settings):
                return page_archive(browser, url, route, model, True, configure=configure(settings))

            baseline = archive(None)
            for field, value in CASES.items():
                trial = archive((field, value))
                rate, totals = compare(baseline, trial, not route)
                print(model, field, totals, flush=True)
                evidence.append((model, field, baseline, trial, rate))
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "station_2_changed_field", "time_s", "signal", "baseline", "trial"))
        for model, field, baseline, trial, rate in evidence:
            for time, row in trial.items():
                for signal in (STATION, PRE, MARGIN, rate, *QUEUES, *SENT):
                    writer.writerow((model, field, time, signal, baseline[time].get(signal), row.get(signal)))


if __name__ == "__main__":
    main()
