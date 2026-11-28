# 用途：Exercise native downlink queue accounting through both workbench configuration pages.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Exercise native downlink queue accounting through both workbench configuration pages."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import MODELS, page_archive, set_parameter


PARTITIONS = ((10_000_000, 8_000_000, 2_500_000, 2_000_000), (4_000_000_000, 8_000_000, 2_500_000, 2_000_000))
BITS = ("queue_bits", "downlinked_bits", "rejected_bits", "evicted_bits")
SIGNALS = tuple(f"comm.data_queue.stream_{queue}.{key}" for queue in (1, 2) for key in BITS)


def configure(case):
    def enter(page, picker):
        picker.select_option("星上存储")
        page.locator('[name="storage-partition-count"]').select_option("2")
        for index, row in enumerate(PARTITIONS, 1):
            for column, value in enumerate(row):
                page.locator(f'[name="storage-partition-{index}-{column}"]').fill(str(value))
        picker.select_option("下传队列")
        page.locator('[name="installed-queue-count"]').select_option("2")
        for index, row in enumerate(((1, 8_000_000, 1), (2, 4_000_000_000, 1)), 1):
            for column, value in enumerate(row):
                page.locator(f'[name="installed-queue-{index}-{column}"]').fill(str(value))
        if case == "priority":
            page.locator('[name="installed-queue-1-0"]').fill("3")
        elif case == "round_robin":
            set_parameter(page, picker, "storage_queue_scheduler", "round_robin")
        elif case == "overflow":
            set_parameter(page, picker, "storage_queue_overflow_policy", "drop_oldest")
    return enter


def verify(rows, whole):
    total = 0.0
    previous_time = 0.0
    previous_served = 0.0
    before_contact = set()
    serving = set()
    for time, row in rows.items():
        first, second = (row[key] for key in (SIGNALS[1], SIGNALS[5]))
        assert row[SIGNALS[0]] == row["comm.storage.partition_1.stored_bits"]
        assert row[SIGNALS[4]] == row["comm.storage.partition_2.stored_bits"]
        assert row[SIGNALS[0]] <= 8_000_000 and row[SIGNALS[4]] <= 4_000_000_000
        assert row[SIGNALS[6]] == row[SIGNALS[7]] == 0, (time, row[SIGNALS[6]], row[SIGNALS[7]])
        total = row["comm.cumulative_delivered_bits"] if whole else (
            total - row["comm_data.transmitter_storage_node_baud_bps"] * (time - previous_time)
        )
        assert math.isclose(first + second, total, abs_tol=1e-4), (time, first + second, total)
        station = row["comm.radio.selected_station"]
        if station == 0:
            before_contact.add(time)
            assert math.isclose(first + second, previous_served, abs_tol=1e-4), time
        elif first + second > previous_served + 1e-4:
            serving.add(station)
        previous_served = first + second
        previous_time = time
    assert before_contact and serving == {1, 2}, (before_contact, serving)
    return tuple(row[key] for key in SIGNALS)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    comparisons = []
    with local_server(8192) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for route, model in MODELS:
            runs = {}
            ends = {}
            for case in ("baseline", "priority", "round_robin", "overflow"):
                rows = page_archive(browser, url, route, model, True, configure=configure(case))
                runs[case] = rows
                ends[case] = verify(rows, route == "")
                print(model, case, ends[case], flush=True)
            base, priority, round_robin, overflow = ends.values()
            assert base[1] > base[5] and priority[1] < priority[5]
            assert base[1] > round_robin[1] and base[5] < round_robin[5]
            assert math.isclose(round_robin[1], round_robin[5], abs_tol=1e-4)
            assert base[2] > 0 and base[3] == 0 and overflow[3] > 0 and overflow[2] < base[2]
            assert math.isclose(base[2], overflow[2] + overflow[3], abs_tol=1e-3)
            comparisons.append((model, runs))
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "signal", "baseline", "trial"))
        for model, runs in comparisons:
            link_signal = ("comm.cumulative_delivered_bits" if model.startswith("whole_spacecraft")
                           else "comm_data.transmitter_storage_node_baud_bps")
            fields = (*SIGNALS, "comm.radio.selected_station", link_signal,
                      "comm.storage.partition_1.stored_bits", "comm.storage.partition_2.stored_bits")
            for case in ("priority", "round_robin", "overflow"):
                for time, row in runs[case].items():
                    for signal in fields:
                        writer.writerow((model, case, time, signal, runs["baseline"][time][signal], row[signal]))


if __name__ == "__main__":
    main()
