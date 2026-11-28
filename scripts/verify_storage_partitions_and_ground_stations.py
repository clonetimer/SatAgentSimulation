# 用途：Compare archived storage and ground-station runs entered on their actual workbench pages.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare archived storage and ground-station runs entered on their actual workbench pages."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_multi_queue_page_replay import check_installed_path, submit
from verify_replay_curve_pairs import run


def archive(browser, url, component, editor, parameter, rows):
    with browser.new_page() as page:
        page.goto(url + "#model/comm_data/" + component)
        page.locator("#objectCreate:enabled").wait_for()
        selector = page.locator(f'[name="{editor}-count"]')
        if not selector.is_visible():
            for tab in page.locator('#physicalFields .part-tabs button').all():
                tab.click()
                if selector.is_visible():
                    break
        selector.select_option(str(len(rows)))
        for index, row in enumerate(rows, 1):
            for column, value in enumerate(row):
                page.locator(f'[name="{editor}-{index}-{column}"]').fill(str(value))
        form = submit(page)
        values = form["parameters"]["values"]
        assert values[parameter] == list(map(list, rows)), values
    return run(f"component.{component}.v1", values, form["simulation"])


def compare_storage(browser, url):
    def storage(first):
        return archive(browser, url, "onboard_storage", "storage-partition", "storage_partitions", (first, (500, 0, 20, 0)))

    baseline = storage((100, 0, 80, 0))
    capacity = storage((200, 0, 80, 0))
    write = storage((100, 0, 40, 0))
    read = storage((100, 0, 80, 30))
    initial = storage((100, 60, 80, 0))
    channels = (
        "partition_1.stored_bits", "partition_1.rejected_bits", "partition_1.written_bits",
        "partition_1.read_bits", "partition_2.stored_bits", "partition_2.rejected_bits",
    )

    def values(result, time):
        return [result[time]["comm.storage." + field] for field in channels]

    assert values(baseline, 4) == [100, 220, 100, 0, 80, 0], values(baseline, 4)
    assert values(capacity, 4) == [200, 120, 200, 0, 80, 0], values(capacity, 4)
    assert values(write, 4) == [100, 60, 100, 0, 80, 0], values(write, 4)
    assert values(read, 4) == [100, 100, 220, 120, 80, 0], values(read, 4)
    assert values(initial, 0) == [60, 0, 0, 0, 0, 0], values(initial, 0)
    assert values(initial, 4) == [100, 280, 40, 0, 80, 0], values(initial, 4)
    assert baseline[4]["comm.storage.partition_1.full"] and not baseline[4]["comm.storage.partition_2.full"]
    return [("partition_" + label, baseline, result, "comm.storage.partition_") for label, result in (
        ("capacity", capacity), ("write_rate", write), ("read_rate", read), ("initial_usage", initial),
    )]


def compare_stations(browser, url):
    def station(second_longitude):
        return archive(browser, url, "ground_station", "ground-station", "station_network",
                       ((0, 80, 0, 5, 2000000), (0, second_longitude, 0, 5, 2000000)))

    baseline, trial = station(90), station(0)
    assert baseline[0]["ground_station.visible_station_count"] == 0
    assert trial[0]["ground_station.visible_station_count"] == 1
    assert trial[0]["ground_station.selected_station"] == 2
    assert trial[0]["ground_station.station_2.elevation_deg"] == 90
    assert trial[0]["ground_station.station_2.slant_range_m"] == 500000
    return [("ground_station_longitude", baseline, trial, "ground_station.")]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", required=True, type=Path)
    args = parser.parse_args()
    with local_server(8187) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        comparisons = compare_storage(browser, url) + compare_stations(browser, url)
        with browser.new_page() as page:
            check_installed_path(page, url)
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("scenario", "time_s", "signal", "baseline", "trial"))
        for scenario, baseline, trial, prefix in comparisons:
            for time, row in baseline.items():
                for field, value in row.items():
                    if field.startswith(prefix):
                        writer.writerow((scenario, time, field, value, trial[time][field]))


if __name__ == "__main__":
    main()
