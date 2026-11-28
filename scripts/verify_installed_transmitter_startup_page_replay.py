# 用途：Compare zero delay, delayed transmission and a missed contact on both forms.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare zero delay, delayed transmission and a missed contact on both forms."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import MODELS, page_archive, set_parameter


REQUEST, POWERED, READY, ELAPSED = (
    f"comm.transmitter.startup_{name}" for name in ("requested", "powered", "ready", "elapsed_s")
)
STATION = "comm.radio.selected_station"
STORED = tuple(f"comm.data_queue.stream_{index}.queue_bits" for index in (1, 2))
SENT = tuple(f"comm.data_queue.stream_{index}.downlinked_bits" for index in (1, 2))
LOSSES = tuple(f"comm.data_queue.stream_{index}.{field}" for index in (1, 2)
               for field in ("rejected_bits", "evicted_bits"))


def configure(delay_s):
    def enter(page, picker):
        picker.select_option("星上存储")
        page.locator('[name="storage-partition-count"]').select_option("2")
        for index in (1, 2):
            for column, value in enumerate((3_000_000_000, 8_000_000, 2_500_000, 2_000_000)):
                page.locator(f'[name="storage-partition-{index}-{column}"]').fill(str(value))
        picker.select_option("下传队列")
        page.locator('[name="installed-queue-count"]').select_option("2")
        picker.select_option(label="发射机")
        set_parameter(page, picker, "rf_transmitter_startup_delay_s", delay_s)
    return enter


def checked(rows, whole, delay):
    rate = "comm.downlink_bps" if whole else "comm_data.transmitter_storage_node_baud_bps"
    prior = total = 0.0
    start = next(t for t, row in rows.items() if row[REQUEST])
    powered = next(t for t, row in rows.items() if row[POWERED])
    ready = next(t for t, row in rows.items() if row[READY])
    first = next((t for t, row in rows.items() if row[STATION] and abs(row[rate]) > 0 and t > 0), None)
    assert start <= powered <= ready
    assert ready - powered == delay, (start, powered, ready, delay)
    for t, row in rows.items():
        assert not row[READY] or row[ELAPSED] >= delay
        assert row[READY] or row[rate] == 0
        assert not any(row[key] for key in LOSSES)
        total = row["comm.cumulative_delivered_bits"] if whole else total - row[rate] * (t - prior)
        assert math.isclose(sum(row[key] for key in SENT), total, abs_tol=1e-3)
        prior = t
    return (start, ready, first, total, sum(row[key] for key in STORED))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    evidence = []
    with local_server(8196) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for route, model in MODELS:
            variants = {delay: page_archive(browser, url, route, model, False, configure=configure(delay),
                                            single_station=(0, 0, 0, 5, 680_000),
                                            timing={"duration_s": 65, "sample_s": 1, "step_s": 1})
                        for delay in (0, 20, 55)}
            results = {delay: checked(rows, not route, delay) for delay, rows in variants.items()}
            baseline = results[0]
            for delay in (20, 55):
                trial = results[delay]
                assert all(row[STATION] == variants[0][time][STATION] for time, row in variants[delay].items())
                assert trial[0] == baseline[0]
                assert trial[3] < baseline[3] and trial[4] > baseline[4]
                assert math.isclose(trial[4] - baseline[4], baseline[3] - trial[3], abs_tol=1e-3)
                if delay == 20:
                    assert baseline[2] < trial[2] and trial[2] >= trial[1] and trial[3] > 0
                else:
                    assert trial[2] is None and trial[3] == 0
            print(model, results, flush=True)
            evidence.append((model, variants))
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "delay_s", "time_s", "signal", "zero_delay", "trial"))
        for model, variants in evidence:
            native = (("comm.downlink_bps", "comm.cumulative_delivered_bits") if model.startswith("whole_spacecraft")
                      else ("comm_data.transmitter_storage_node_baud_bps",))
            for delay in (20, 55):
                for t, row in variants[delay].items():
                    for signal in (STATION, REQUEST, POWERED, READY, ELAPSED, *SENT, *STORED, *native):
                        writer.writerow((model, delay, t, signal, variants[0][t].get(signal), row.get(signal)))


if __name__ == "__main__":
    main()
