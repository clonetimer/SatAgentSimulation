# 用途：Compare downlink antenna changes entered once on the component page.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare downlink antenna changes entered once on the component page."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import set_parameter
from verify_propulsion_page_inheritance import change
from verify_replay_curve_pairs import run

MODELS = (
    ("/comm_data/antenna", "component.antenna.v1"),
    ("/comm_data", "subsystem.comm_data.unified_native.v1"),
    ("", "whole_spacecraft.unified_native.v1"),
)
BASE = {
    "transmit_band_hz": [2.1e9, 2.3e9], "polarization": "linear",
    "peer_polarization": "linear", "polarization_offset_deg": 0.,
    "measured_pattern": [[0, 35], [180, 30]],
}
TRIALS = {
    "transmit_band_hz": [2.3e9, 2.4e9],
    "polarization_offset_deg": 60.,
    "peer_polarization": "rhcp",
    "polarization": "rhcp",
    "measured_pattern": [[0, -80], [180, -90]],
}
USABLE = "comm.antenna.rf_usable"
BAND = "comm.antenna.in_band"
COVERED = "comm.antenna.pattern_covered"
POL_LOSS = "comm.antenna.polarization_loss_db"
MARGIN = "comm.link_budget.margin_db"


def capture(browser, url, settings, *, receive=False):
    archives = []
    with browser.new_page() as page:
        for level, (route, model) in enumerate(MODELS[:1] if receive else MODELS):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                setup = {"operating_frequency_hz": 2.2e9, "off_boresight_deg": 30}
                if receive:
                    setup["operating_direction"] = "receive"
                for key, value in {**setup, **settings}.items():
                    field = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
                    for tab in page.locator("#physicalFields .part-tabs button").all():
                        if field.is_visible():
                            break
                        tab.click()
                    change(page, key, value)
            else:
                page.locator("#editModelParameters").click()
                picker = page.get_by_label("参数类别")
                fixture = {"rf_ground_lat_deg": 0, "rf_ground_lon_deg": 0, "rf_max_range_m": 1_100_000,
                           "rf_min_elevation_deg": 0, "rf_required_ebn0_db": -50}
                if level == 2:
                    fixture.update(mission_payload_request="on_request", mission_downlink_request="on_request",
                                   comm_max_pointing_error_deg=180, inclination_deg=0)
                for key, value in fixture.items():
                    set_parameter(page, picker, key, value)
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for key, value in (("duration_s", 30), ("step_s", 5), ("sample_s", 5)):
                field = page.locator(f'[name="simulation.{key}"]')
                if field.count():
                    field.fill(str(value))
            try:
                with page.expect_response("**/tasks/parse", timeout=10000) as response:
                    page.locator("#checkObject").click()
            except BrowserTimeout as error:
                raise AssertionError((model, page.locator("#objectCheck").text_content(),
                    page.locator("#objectDialog :invalid").evaluate_all(
                        "(fields) => fields.map(field => [field.name, field.value, field.validationMessage])"))) from error
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            assert form["capability_id"] == model
            prefix = "rf_antenna_" if level else ""
            assert all(values[prefix + key] == value for key, value in settings.items()), (model, values)
            archives.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return archives


def verify(baseline, trials):
    records = []
    for level, (_, model) in enumerate(MODELS):
        base = baseline[level]
        gain = "comm.radio.gain_dbi" if level else "comm.antenna.gain_dbi"
        fields = [gain, POL_LOSS, BAND, COVERED, USABLE]
        rate = "comm.downlink_bps" if level == 2 else "comm_data.transmitter_storage_node_baud_bps"
        storage = "data.storage_bits" if level == 2 else "comm_data.storage_level_bits"
        if level:
            fields.extend((MARGIN, rate, storage))
            assert abs(base[30.][rate]) > 0 and base[30.][MARGIN] > 0, (model, base[30.][rate])
        for key, archives in trials.items():
            trial = archives[level]
            if key == "transmit_band_hz":
                assert base[30.][BAND] and not trial[30.][BAND] and not trial[30.][USABLE]
                if level:
                    assert trial[30.][rate] == 0 and trial[30.][storage] > base[30.][storage]
            elif key == "measured_pattern":
                assert base[30.][gain] - trial[30.][gain] > 100
                if level:
                    assert trial[30.][MARGIN] < 0 and trial[30.][rate] == 0
                    assert trial[30.][storage] > base[30.][storage]
            else:
                expected = -10 * math.log10(.25 if key == "polarization_offset_deg" else .5)
                assert math.isclose(trial[30.][POL_LOSS], expected, abs_tol=1e-6)
                if level:
                    assert math.isclose(base[30.][MARGIN] - trial[30.][MARGIN], expected, abs_tol=1e-6)
            records.extend((model, key, t, field, base[t].get(field), row.get(field))
                           for t, row in trial.items() for field in fields)
            print(model, key, trial[30.].get(MARGIN), trial[30.].get(rate), flush=True)
    return records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8218) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        baseline = capture(browser, url, BASE)
        trials = {key: capture(browser, url, {**BASE, key: value}) for key, value in TRIALS.items()}
        receive_base, = capture(browser, url, {"receive_band_hz": [2.1e9, 2.3e9]}, receive=True)
        receive_trial, = capture(browser, url, {"receive_band_hz": [2.3e9, 2.4e9]}, receive=True)
        browser.close()
    records = verify(baseline, trials)
    assert receive_base[30.][BAND] and not receive_trial[30.][BAND]
    records.extend((MODELS[0][1], "receive_band_hz", t, signal, receive_base[t][signal], row[signal])
                   for t, row in receive_trial.items() for signal in (BAND, USABLE))
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "parameter", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
