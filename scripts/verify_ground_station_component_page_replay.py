# 用途：Compare single-page ground-station settings and installed replays.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare single-page ground-station settings and installed replays."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_station_receivers_page_replay import CASES, compare as compare_receivers
from verify_installed_station_windows_page_replay import STATIONS, compare as compare_windows, configure
from verify_installed_stations_page_replay import MODELS, SITES
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run


COMPONENT = "component.ground_station.v1"
WINDOW = "rf_station_windows"
RECEIVERS = "rf_station_receivers"
STATION = "ground_station.selected_station"
REPLAY_FIELDS = {
    STATION, "ground_station.visible_station_count", "ground_station.eligible_station_count",
    "comm.radio.selected_station",
    "comm.link_budget.margin_db", "comm.link_budget.predicted_ebn0_db", "comm.downlink_bps",
    "comm.cumulative_delivered_bits", "comm_data.transmitter_storage_node_baud_bps",
    *(f"ground_station.station_{n}.{key}" for n in (1, 2)
      for key in ("available", "has_access", "captured_power_fraction", "link_margin_db", "estimated_rate_bps")),
    *(f"comm.data_queue.stream_{n}.{key}" for n in (1, 2) for key in ("downlinked_bits", "queue_bits")),
}


def submit(page, level, window_case):
    page.locator("#objectCreate").click()
    duration, step = (100, 1) if window_case else (850, 5)
    for key, value in (("duration_s", duration), ("step_s", step), ("sample_s", step)):
        field = page.locator(f'[name="simulation.{key}"]')
        if field.count():
            field.fill(str(value))
    with page.expect_response("**/tasks/parse", timeout=15000) as submission:
        page.locator("#checkObject").click()
    assert submission.value.json()["ok"], (level, submission.value.json())
    form = submission.value.request.post_data_json["form_data"]
    page.locator("#dismissObject").click()
    return form


def capture(browser, url, *, window_case=False, restricted=False, receiver=None):
    summaries = {}
    sites = STATIONS if window_case else SITES
    expected = {WINDOW: [[1, 0, 20]] if restricted else None,
                RECEIVERS: {"2": {receiver[0]: receiver[1]}} if receiver else None}
    with browser.new_page() as page:
        page.goto(url + "#model/comm_data/ground_station")
        page.locator("#objectCreate:enabled").wait_for()
        page.locator('[name="ground-station-count"]').select_option("2")
        for n, site in enumerate(sites, 1):
            for col, value in enumerate(site):
                page.locator(f'[name="ground-station-{n}-{col}"]').fill(str(value))
        if restricted:
            page.get_by_role("button", name="添加可用窗口").click()
            page.locator('[name="station-window-1-2"]').fill("20")
        if receiver:
            selector = page.locator('[name="receiver-station-select"]')
            selector.select_option("2")
            name, value = receiver
            page.locator(f'[name="receiver-2-{name}"]').fill(str(value))
            selector.select_option("1")
            assert page.locator(f'[name="receiver-1-{name}"]').input_value() == ""
        form = submit(page, COMPONENT, window_case)
        values = form["parameters"]["values"]
        assert values["station_network"] == list(map(list, sites))
        assert all(values.get(key) == value for key, value in expected.items())
        summaries[COMPONENT] = run(COMPONENT, values, form["simulation"])
        for route, model in MODELS:
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            page.locator("#editModelParameters").click()
            fixture = {} if window_case else {"rf_required_ebn0_db": -50}
            if not route:
                fixture.update(mission_payload_request="on_request", mission_downlink_request="on_request",
                               comm_max_pointing_error_deg=180, inclination_deg=0)
            for key, value in fixture.items():
                open_group(page, key)
                change(page, key, value)
            picker = page.get_by_label("参数类别")
            picker.select_option("地面站")
            assert page.locator('[name="ground-station-count"]').input_value() == "2"
            if restricted:
                assert page.locator('[name="station-window-1-2"]').input_value() == "20"
            if receiver:
                page.locator('[name="receiver-station-select"]').select_option("2")
                assert float(page.locator(f'[name="receiver-2-{receiver[0]}"]').input_value()) == receiver[1]
            configure(False)(page, picker)
            page.locator("#closePhysics").click()
            form = submit(page, model, window_case)
            values = form["parameters"]["values"]
            assert values["rf_station_network"] == list(map(list, sites))
            assert all(values.get(key) == value for key, value in expected.items())
            summaries[model] = run(model, values, form["simulation"])
    return summaries


def check_bench_window(base, trial):
    a1 = "ground_station.station_1.available"
    a2 = "ground_station.station_2.available"
    r1 = "ground_station.station_1.estimated_rate_bps"
    assert all(row[a1] and row[a2] for row in base.values())
    assert all(row[a1] == (t < 20) and row[a2] for t, row in trial.items())
    assert base[20][STATION] == trial[19][STATION] == 1 and trial[20][STATION] == 2
    assert trial[20]["ground_station.visible_station_count"] == 2
    assert trial[20]["ground_station.eligible_station_count"] == 1
    assert base[20][r1] > 0 and trial[20][r1] == 0


def check_bench_receiver(field, base, trial):
    first = "ground_station.station_1."
    second = "ground_station.station_2."
    assert all(base[t][STATION] == row[STATION] for t, row in trial.items())
    assert all(base[t][key] == row[key] for t, row in trial.items() for key in row if key.startswith(first))
    active = [t for t, row in base.items() if row[STATION] == 2 and row[second + "link_active"]]
    assert active and any(row[STATION] == 1 for row in base.values())
    midpoint = active[len(active) // 2]
    margin = second + "link_margin_db"
    target = {"frequency_hz": 10 * math.log10(0.2), "bandwidth_hz": -10, "gain_dbi": 10, "noise_temp_k": -10}[field]
    assert math.isclose(trial[midpoint][margin] - base[midpoint][margin], target, abs_tol=1e-6)
    if field in ("frequency_hz", "bandwidth_hz"):
        assert math.isclose(trial[midpoint][second + "captured_power_fraction"], 0.2 if field == "frequency_hz" else 0.1)
    return midpoint, base[midpoint][margin], trial[midpoint][margin]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", required=True, type=Path)
    args = parser.parse_args()
    comparisons = []
    with local_server(8236) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        base = capture(browser, url, window_case=True)
        trial = capture(browser, url, window_case=True, restricted=True)
        check_bench_window(base[COMPONENT], trial[COMPONENT])
        for route, model in MODELS:
            print(model, "window", compare_windows(base[model], trial[model], not route), flush=True)
        comparisons.append(("window_end", base, trial))
        baseline = capture(browser, url)
        for field, value in CASES.items():
            changed = capture(browser, url, receiver=(field, value))
            print(COMPONENT, field, check_bench_receiver(field, baseline[COMPONENT], changed[COMPONENT]), flush=True)
            for route, model in MODELS:
                _, totals = compare_receivers(baseline[model], changed[model], not route)
                print(model, field, totals, flush=True)
            comparisons.append((field, baseline, changed))
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "case", "time_s", "signal", "baseline", "trial"))
        for case, base, trial in comparisons:
            for model, rows in trial.items():
                for t, row in rows.items():
                    for key in row:
                        if key in REPLAY_FIELDS:
                            writer.writerow((model, case, t, key, base[model][t].get(key), row[key]))


if __name__ == "__main__":
    main()
