# 用途：Verify payload sensor geometry and framing from the workbench to storage.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify payload sensor geometry and framing from the workbench to storage."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change
from verify_replay_curve_pairs import run

MODELS = (
    ("component.payload_sensor.v1", "/payload/payload_sensor", "payload.sensor.cumulative_generated_bits"),
    ("subsystem.payload.source_native.v1", "/payload", "payload.source_native.cumulative_data_bits"),
    ("whole_spacecraft.unified_native.v1", "", "payload.cumulative_observation_data_bits"),
)
BASE = {
    "boresight_b": [0, 0, 1], "target_direction_b": [.000872665, 0, 1],
    "field_of_view_half_angle_deg": .09, "frame_rate_hz": 2,
    "bits_per_frame": 104, "integration_time_s": .5,
}
CASES = {
    "boresight_b": [0, .002, 1],
    "target_direction_b": [.002, 0, 1],
    "field_of_view_half_angle_deg": .04,
    "frame_rate_hz": 1,
    "bits_per_frame": 208,
    "integration_time_s": .25,
}
FRAMES = "payload.sensor.cumulative_frames"
VISIBLE = "payload.sensor.target_in_fov"
ANGLE = "payload.sensor.off_axis_deg"
STORAGE = "data.storage_bits"


def capture(browser, url, settings):
    archives = []
    with browser.new_page() as page:
        for level, (model, route, _) in enumerate(MODELS):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if level == 0:
                for key, value in settings.items():
                    field = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
                    for tab in page.locator("#physicalFields .part-tabs button").all():
                        if field.is_visible():
                            break
                        tab.click()
                    change(page, key, value)
            elif level == 2:
                page.locator("#editModelParameters").click()
                page.get_by_label("参数类别").select_option("整星任务模式")
                change(page, "mission_mode", "observation")
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for key, value in (("duration_s", 2), ("step_s", .25), ("sample_s", .25)):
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
            form = response.value.request.post_data_json["form_data"]
            assert response.value.json()["ok"], response.value.json()
            assert form["capability_id"] == model
            values = form["parameters"]["values"]
            prefix = "payload_sensor_" if level else ""
            assert all(values[prefix + key] == value for key, value in settings.items()), (model, values)
            archives.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return archives


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8217) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        baseline = capture(browser, url, BASE)
        trials = {key: capture(browser, url, {**BASE, key: value}) for key, value in CASES.items()}
        browser.close()

    records = []
    for level, (model, _, data) in enumerate(MODELS):
        base = baseline[level]
        assert base[.25][FRAMES] == 0 and base[.5][FRAMES] == 1 and base[2.][FRAMES] == 4, (model, base[2.])
        assert base[2.][data] == 416 and base[2.][VISIBLE]
        for key, runs in trials.items():
            trial = runs[level]
            if key in ("boresight_b", "target_direction_b", "field_of_view_half_angle_deg"):
                assert not trial[2.][VISIBLE] and trial[2.][FRAMES] == trial[2.][data] == 0., model
                if key != "field_of_view_half_angle_deg":
                    assert trial[2.][ANGLE] > base[2.][ANGLE]
            elif key == "integration_time_s":
                assert trial[.25][data] == 104 and base[.25][data] == 0., model
                assert trial[2.][data] == base[2.][data]
            elif key == "frame_rate_hz":
                assert trial[2.][FRAMES] == 2 and trial[2.][data] == 208, model
            else:
                assert trial[2.][FRAMES] == 4 and trial[2.][data] == 832, model
            fields = [ANGLE, VISIBLE, FRAMES, data]
            if level == 2:
                for archive in (base, trial):
                    initial_storage = archive[0.][STORAGE]
                    assert all(row[STORAGE] - initial_storage == row[data] for row in archive.values())
                fields.append(STORAGE)
            records.extend((model, key, t, field, base[t][field], row[field])
                           for t, row in trial.items() for field in fields)
            print(model, key, base[2.][data], trial[2.][data], flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "parameter", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
