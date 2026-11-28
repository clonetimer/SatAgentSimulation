# 用途：Compare sealed telemetry from data-queue settings entered in the workbench.
# 参数：--chrome、--csv、--port
# 输出：对照结果及指定的验证记录
"""Compare sealed telemetry from data-queue settings entered in the workbench."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_replay_curve_pairs import run


PREFIX = "comm.data_queue."
COMPETITION = ((1, 400, 0, 100), (2, 400, 0, 100))
OVERFLOW = ((1, 100, 100, 80), (2, 500, 0, 0))


def archive(page, url, streams, downlink, **overrides):
    page.goto(url + "#model/comm_data/data_queue")
    page.locator("#objectCreate:enabled").wait_for()
    page.locator('[name="data-queue-count"]').select_option("2")
    for index, row in enumerate(streams, 1):
        for column, value in enumerate(row):
            page.locator(f'[name="data-queue-{index}-{column}"]').fill(str(value))
    page.locator('[name="parameters.values.downlink_bps"]').fill(str(downlink))
    settings = {
        "queue_scheduler": "strict_priority",
        "queue_overflow_policy": "drop_newest",
        "packet_size_bits": None,
        **overrides,
    }
    for name, value in settings.items():
        field = page.locator(f'[name="parameters.values.{name}"]')
        if isinstance(value, str):
            field.select_option(f'"{value}"')
        else:
            field.fill("" if value is None else str(value))
    form = submit(page)
    values = form["parameters"]["values"]
    assert values["queue_streams"] == list(map(list, streams)), values
    assert all(values.get(name) == value for name, value in settings.items()), values
    return run("component.data_queue.v1", values, form["simulation"])


def submit(page):
    page.locator("#objectCreate").click()
    for name, value in (("duration_s", 4), ("sample_s", 1), ("step_s", 1)):
        page.locator(f'[name="simulation.{name}"]').fill(str(value))
    with page.expect_response("**/tasks/parse") as parsed:
        page.locator("#checkObject").click()
    assert parsed.value.json().get("ok"), parsed.value.json()
    form = parsed.value.request.post_data_json["form_data"]
    page.locator("#dismissObject").click()
    return form


def full_disk_archive(page, url, policy):
    page.goto(url + "#model/comm_data/onboard_storage")
    page.locator("#objectCreate:enabled").wait_for()
    for name, value in (("capacity_bits", 100), ("initial_stored_bits", 100),
                        ("generated_bps", 80), ("downlink_bps", 0), ("full_disk_policy", policy)):
        field = page.locator(f'[name="parameters.values.{name}"]')
        if not field.is_visible():
            for tab in page.locator('#physicalFields .part-tabs button').all():
                tab.click()
                if field.is_visible():
                    break
        if isinstance(value, str):
            field.select_option(f'"{value}"')
        else:
            field.fill(str(value))
    form = submit(page)
    values = form["parameters"]["values"]
    assert values["full_disk_policy"] == policy, values
    return run("component.onboard_storage.v1", values, form["simulation"])


def check_installed_path(page, url):
    for route, capability, storage_field in (
        ("/comm_data", "subsystem.comm_data.unified_native.v1", "comm_data.storage_level_bits"),
        ("", "whole_spacecraft.unified_native.v1", "data.storage_bits"),
    ):
        page.goto(url + "#model" + route)
        page.locator("#objectCreate:enabled").wait_for()
        form = submit(page)
        values = form["parameters"]["values"]
        assert {
            "queue_streams", "queue_scheduler", "queue_overflow_policy", "full_disk_policy",
            "storage_partitions", "station_network",
        }.isdisjoint(values)
        rows = run(capability, values, form["simulation"])
        assert rows
        assert all(storage_field in row for row in rows.values()), next(iter(rows.values())).keys()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8185)
    args = parser.parse_args()
    with local_server(args.port) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        with browser.new_page() as page:
            priority = archive(page, url, COMPETITION, 100)
            swapped = archive(page, url, ((3, 400, 0, 100), COMPETITION[1]), 100)
            round_robin = archive(page, url, COMPETITION, 100, queue_scheduler="round_robin")
            packet_round_robin = archive(page, url, COMPETITION, 100, queue_scheduler="round_robin", packet_size_bits=100)
            newest = archive(page, url, OVERFLOW, 0)
            oldest = archive(page, url, OVERFLOW, 0, queue_overflow_policy="drop_oldest")
            reject = full_disk_archive(page, url, "drop_newest")
            overwrite = full_disk_archive(page, url, "overwrite_oldest")
            check_installed_path(page, url)
        browser.close()
    sent = [PREFIX + f"stream_{i}.downlinked_bits" for i in (1, 2)]
    assert [priority[4][key] for key in sent] == [400, 0]
    assert [swapped[4][key] for key in sent] == [0, 400]
    assert [round_robin[4][key] for key in sent] == [200, 200]
    assert [[packet_round_robin[t][key] for key in sent] for t in range(1, 5)] == [
        [100, 0], [100, 100], [200, 100], [200, 200],
    ]
    rejected = PREFIX + "stream_1.rejected_bits"
    evicted = PREFIX + "stream_1.evicted_bits"
    assert [newest[4][rejected], newest[4][evicted]] == [320, 0], newest[4]
    assert [oldest[4][rejected], oldest[4][evicted]] == [0, 320], oldest[4]
    storage_signals = ["comm.storage." + name for name in ("stored_bits", "overwritten_bits", "rejected_bits")]
    assert [reject[4][key] for key in storage_signals] == [100, 0, 320]
    assert [overwrite[4][key] for key in storage_signals] == [100, 320, 0]
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("scenario", "time_s", "signal", "baseline", "trial"))
        for scenario, base, result in (
            ("priority_change", priority, swapped), ("round_robin", priority, round_robin),
            ("packet_round_robin", priority, packet_round_robin), ("drop_oldest", newest, oldest),
        ):
            for time, row in base.items():
                for field in row:
                    if field.startswith(PREFIX + "stream_"):
                        writer.writerow((scenario, time, field, row[field], result[time][field]))
        for time, row in reject.items():
            for field in storage_signals:
                writer.writerow(("storage_full_disk_policy", time, field, row[field], overwrite[time][field]))


if __name__ == "__main__":
    main()
