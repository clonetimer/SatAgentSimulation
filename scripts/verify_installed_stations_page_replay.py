# 用途：Verify receiver selection and downlink on the two installed-model pages.
# 参数：--chrome、--csv、--partitions
# 输出：对照结果及指定的验证记录
"""Verify receiver selection and downlink on the two installed-model pages."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_replay_curve_pairs import run


MODELS = (
    ("/comm_data", "subsystem.comm_data.unified_native.v1"),
    ("", "whole_spacecraft.unified_native.v1"),
)
SITES = ((0, 0, 0, 5, 1100000), (0, 25, 0, 5, 1100000))


def set_parameter(page, picker, key, value):
    field = page.locator(f'[name="parameters.values.{key}"]')
    if not field.is_visible():
        for option in picker.locator("option").all():
            picker.select_option(option.get_attribute("value"))
            if field.is_visible():
                break
    if isinstance(value, str):
        field.select_option(f'"{value}"')
    else:
        field.fill(str(value))


def page_archive(browser, url, route, capability, multi, *, partition=False, read_partition=2,
                 configure=None, single_station=None, stations=SITES, timing=None, prepare_page=None,
                 check_parameters=None):
    with browser.new_page() as page:
        if prepare_page is not None:
            prepare_page(page)
        page.goto(url + "#model" + route)
        page.locator("#objectCreate:enabled").wait_for()
        page.locator("#editModelParameters").click()
        picker = page.get_by_label("参数类别")
        if route == "":
            for key, value in (
                ("mission_payload_request", "on_request"), ("mission_downlink_request", "on_request"),
                ("comm_max_pointing_error_deg", 180), ("inclination_deg", 0),
            ):
                set_parameter(page, picker, key, value)
        picker.select_option("地面站")
        if multi:
            page.locator('[name="ground-station-count"]').select_option(str(len(stations)))
            for index, site in enumerate(stations, 1):
                for column, value in enumerate(site):
                    page.locator(f'[name="ground-station-{index}-{column}"]').fill(str(value))
        else:
            for key, value in zip(("ground_lat_deg", "ground_lon_deg", "ground_alt_m",
                                   "min_elevation_deg", "max_range_m"), single_station or SITES[0], strict=True):
                set_parameter(page, picker, "rf_" + key, value)
        if partition:
            picker.select_option("星上存储")
            page.locator('[name="storage-partition-count"]').select_option("2")
            for index, row in enumerate(((1000000, 0, 500000, 0), (2000000, 1000000, 0, 40960)), 1):
                for column, value in enumerate(row):
                    page.locator(f'[name="storage-partition-{index}-{column}"]').fill(str(value))
            set_parameter(page, picker, "storage_read_partition", read_partition)
        if configure is not None:
            configure(page, picker)
        page.get_by_role("button", name="完成", exact=True).click()
        page.locator("#objectCreate").click()
        settings = {"duration_s": 30 if partition else 850, "sample_s": 5, "step_s": 5}
        settings.update(timing or {})
        for key, value in settings.items():
            page.locator(f'[name="simulation.{key}"]').fill(str(value))
        with page.expect_response("**/tasks/parse") as parsed:
            page.locator("#checkObject").click()
        assert parsed.value.json().get("ok"), parsed.value.json()
        form = parsed.value.request.post_data_json["form_data"]
        values = form["parameters"]["values"]
        if check_parameters is not None:
            check_parameters(values)
        if multi:
            assert values["rf_station_network"] == list(map(list, stations))
        else:
            assert "rf_station_network" not in values and values["rf_max_range_m"] == (single_station or SITES[0])[-1]
        if partition:
            assert values["storage_read_partition"] == read_partition and len(values["storage_partitions"]) == 2, values
    return run(capability, values, form["simulation"])


def compare(baseline, trial, whole):
    station = "comm.radio.selected_station"
    link = "comm.active" if whole else "comm.radio.has_access"
    rate = "comm.downlink_bps" if whole else "comm_data.transmitter_storage_node_baud_bps"
    first = min(t for t, row in trial.items() if row[station] == 1)
    second = min(t for t, row in trial.items() if row[station] == 2)
    assert first < second
    assert any(row[station] == 0 for t, row in trial.items() if first < t < second)
    windows = [t for t, row in trial.items() if row[station] == 2 and row[link]
               and (row[rate] > 0 if whole else row[rate] < 0)]
    assert windows, {
        key: {field: row.get(field) for field in (station, link, rate, "comm.native_cnr",
               "comm.command_permitted", "thermal.safe", "payload.active", "data.storage_bits")}
        for key, row in trial.items() if key in (first, second, second + 60, second + 125)
    }
    assert all(not baseline[t][link] and baseline[t][rate] == 0 for t in windows)
    if whole:
        delivered = "comm.cumulative_delivered_bits"
        assert trial[max(trial)][delivered] > baseline[max(baseline)][delivered]
        assert trial[windows[-1]][delivered] > trial[windows[0] - 5][delivered]
    else:
        delivered = "comm_data.storage_level_bits"
        assert trial[max(trial)][delivered] < baseline[max(baseline)][delivered]
        additional = sum((baseline[t][rate] - row[rate]) * 5 for t, row in trial.items() if t > 0)
        saved = baseline[max(baseline)][delivered] - trial[max(trial)][delivered]
        assert abs(saved - additional) < len(trial), (saved, additional)
    print(f"{'whole' if whole else 'subsystem'} second-station delivery {windows[0]}..{windows[-1]} s; "
          f"{delivered}: {baseline[max(baseline)][delivered]} -> {trial[max(trial)][delivered]}", flush=True)
    return station, "comm.radio.visible_station_count", link, rate, delivered


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--partitions", action="store_true")
    args = parser.parse_args()
    comparisons = []
    with local_server(8189) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for route, model in MODELS:
            if args.partitions:
                baseline = page_archive(browser, url, route, model, False, partition=True, read_partition=1)
                trial = page_archive(browser, url, route, model, False, partition=True)
                signals = ("comm.storage.partition_1.stored_bits", "comm.storage.partition_2.stored_bits",
                           "comm.cumulative_delivered_bits" if route == "" else "comm_data.transmitter_storage_node_baud_bps")
                assert baseline[30][signals[0]] == trial[30][signals[0]] == 1000000
                assert baseline[30][signals[1]] == 1000000 and trial[30][signals[1]] < 1000000, trial[30][signals[1]]
                if route == "":
                    assert baseline[30][signals[2]] == 0 and abs(trial[30][signals[2]] - (1000000 - trial[30][signals[1]])) < 1e-6
                else:
                    emitted = sum(-row[signals[2]] * 5 for t, row in trial.items() if t > 0)
                    assert emitted > 0 and abs(emitted - (1000000 - trial[30][signals[1]])) < 1e-6
                print(model, [baseline[30][key] for key in signals], [trial[30][key] for key in signals], flush=True)
            else:
                baseline = page_archive(browser, url, route, model, False)
                trial = page_archive(browser, url, route, model, True)
                signals = compare(baseline, trial, route == "")
            comparisons.append((model, baseline, trial, signals))
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "time_s", "signal", "baseline", "trial"))
        for model, base, trial, signals in comparisons:
            for time in base:
                for signal in signals:
                    writer.writerow((model, time, signal, base[time][signal], trial[time][signal]))


if __name__ == "__main__":
    main()
