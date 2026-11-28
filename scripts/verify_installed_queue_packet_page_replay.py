# 用途：Compare complete packet delivery using fixed lengths entered on the device page.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare complete packet delivery using fixed lengths entered on the device page."""
import argparse
import csv
from math import isclose
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_multi_queue_page_replay import archive
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run


MODELS = (
    ("/comm_data", "subsystem.comm_data.unified_native.v1"),
    ("", "whole_spacecraft.unified_native.v1"),
)
PREFIX = "comm.data_queue."
PACKET_RATE = PREFIX + "packet_delivered_bps"
LINK_RATE = PREFIX + "link_serviced_bps"
SENT = [PREFIX + f"stream_{n}.downlinked_bits" for n in (1, 2)]
PACKETS = [PREFIX + f"stream_{n}.downlinked_packets" for n in (1, 2)]
BACKLOG = [PREFIX + f"stream_{n}.queue_bits" for n in (1, 2)]


def installed_archive(page, url, route, model, packet, *, override=None):
    page.goto(url + "#model" + route)
    page.locator("#objectCreate:enabled").wait_for()
    page.locator("#editModelParameters").click()
    picker = page.get_by_label("参数类别")
    fixture = {"rf_min_elevation_deg": 5, "rf_max_range_m": 680_000}
    if not route:
        fixture.update(mission_payload_request="on_request", mission_downlink_request="on_request",
                       comm_max_pointing_error_deg=180, inclination_deg=0, link_pointing_loss_enabled=False)
    for key, value in fixture.items():
        open_group(page, key)
        change(page, key, value)
    picker.select_option("星上存储")
    page.locator('[name="storage-partition-count"]').select_option("2")
    for n in (1, 2):
        for column, value in enumerate((80_000_000, 1_600_000, 2_500_000, 65_000)):
            page.locator(f'[name="storage-partition-{n}-{column}"]').fill(str(value))
    picker.select_option("下传队列")
    page.locator('[name="installed-queue-count"]').select_option("2")
    change(page, "storage_queue_scheduler", "round_robin")
    packet_input = page.locator('[name="parameters.values.storage_queue_packet_size_bits"]')
    assert packet_input.input_value() == ""
    assert packet_input.get_attribute("placeholder") == f"沿用单机值 {packet}"
    packet_input.fill("12345")
    packet_input.fill("" if override is None else str(override))
    page.locator("#closePhysics").click()
    page.locator("#objectCreate").click()
    for name, value in (("duration_s", 12), ("step_s", 1), ("sample_s", 1)):
        page.locator(f'[name="simulation.{name}"]').fill(str(value))
    with page.expect_response("**/tasks/parse", timeout=15000) as result:
        page.locator("#checkObject").click()
    assert result.value.json()["ok"], result.value.json()
    form = result.value.request.post_data_json["form_data"]
    values = form["parameters"]["values"]
    assert values["storage_queue_packet_size_bits"] == (packet if override is None else override)
    page.locator("#dismissObject").click()
    return run(model, values, form["simulation"])


def verify(rows, packet, whole):
    first_packet = None
    before = 0
    for time, row in rows.items():
        delivered = sum(row[key] for key in SENT)
        assert all(row[bits] == row[count] * packet for bits, count in zip(SENT, PACKETS, strict=True))
        assert isclose(delivered - before, row[PACKET_RATE], abs_tol=1e-6)
        if whole:
            assert row["comm.cumulative_delivered_bits"] == delivered
            assert row["comm.downlinked_bits"] == delivered - before
            if time:
                assert row["data.max_abs_storage_balance_error_bits"] < 1e-6
        else:
            assert -row["comm_data.transmitter_storage_node_baud_bps"] == row[PACKET_RATE]
        if row[LINK_RATE] > 0 and not delivered:
            assert row[PACKET_RATE] == 0
        if first_packet is None and delivered:
            first_packet = time
        before = delivered
    assert first_packet is not None and before > 0
    return first_packet, before, sum(rows[max(rows)][key] for key in BACKLOG)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    lengths = (20_000, 45_000)
    captured = {}
    local_override = {}
    with local_server(8231) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for packet in lengths:
            with browser.new_page() as page:
                print("配置单机固定包长", packet, flush=True)
                single = archive(page, url, ((1, 1_600_000, 800_000, 100_000), (2, 1_600_000, 800_000, 100_000)),
                                 20_000, packet_size_bits=packet, queue_scheduler="round_robin")
                assert all(row[key] % packet == 0 for row in single.values() for key in SENT)
                captured[packet] = {"component.data_queue.v1": single}
                for route, model in MODELS:
                    print("验证装机沿用", model, packet, flush=True)
                    captured[packet][model] = installed_archive(page, url, route, model, packet)
        with browser.new_page() as page:
            archive(page, url, ((1, 1_600_000, 800_000, 100_000), (2, 1_600_000, 800_000, 100_000)),
                    20_000, packet_size_bits=lengths[1], queue_scheduler="round_robin")
            for route, model in MODELS:
                local_override[model] = installed_archive(page, url, route, model, lengths[1], override=lengths[0])
        browser.close()
    first, second = (captured[length] for length in lengths)
    for route, model in MODELS:
        baseline, trial = (verify(captured[length][model], length, not route) for length in lengths)
        print(model, baseline, trial, flush=True)
        assert trial[0] > baseline[0]
        assert trial[1] < baseline[1] and trial[2] > baseline[2]
        assert verify(local_override[model], lengths[0], not route) == baseline
        for t, row in first[model].items():
            assert all(row[key] == local_override[model][t][key] for key in (LINK_RATE, PACKET_RATE, *SENT, *BACKLOG))
    single = "component.data_queue.v1"
    assert any(first[single][t][key] != second[single][t][key] for t in first[single] for key in SENT)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "time_s", "signal", "20_kbit", "45_kbit"))
        for model, rows in first.items():
            for time, row in rows.items():
                for key in (LINK_RATE, PACKET_RATE, *SENT, *PACKETS, *BACKLOG, "comm.cumulative_delivered_bits"):
                    if key in row:
                        writer.writerow((model, time, key, row[key], second[model][time][key]))


if __name__ == "__main__":
    main()
