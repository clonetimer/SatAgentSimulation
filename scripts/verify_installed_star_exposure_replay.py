# 用途：Compare configured star-tracker capture, output delay, and Sun exclusion.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare configured star-tracker capture, output delay, and Sun exclusion."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from verify_component_page_inheritance import capture, local_server
from verify_installed_imu_timing_replay import edit_bench_value
from verify_replay_curve_pairs import run

MODELS = ("component.star_tracker.v1", "subsystem.adcs_unified_native.v1", "whole_spacecraft.unified_native.v1")
TIMING = {"duration_s": 5, "sample_s": .25, "step_s": .25}
VALID = "adcs.star_tracker.valid"
ATTITUDE_SOURCE = "adcs.fusion.source_mode"
AGE = "adcs.star_tracker.measurement_age_s"
SUN_EXCLUDED = "adcs.star_tracker.sun_excluded"
SIGMA_X = "adcs.star_tracker.sigma_x"


def native_bench(browser, url, settings):
    with browser.new_page() as page:
        page.goto(url + "#model/adcs/star_tracker")
        page.locator("#objectCreate:enabled").wait_for()
        backend = '"basilisk_native"'
        edit_bench_value(page, "physics_backend", backend)
        expect(page.locator('#physicalFields [name="parameters.values.physics_backend"]').first).to_have_value(backend)
        page.locator("#objectCreate:enabled").wait_for()
        for key, value in {"star_tracker_noise_std_arcsec": 60, **settings}.items():
            edit_bench_value(page, key, value)
        page.locator("#objectCreate").click()
        for key, value in TIMING.items():
            field = page.locator(f'[name="simulation.{key}"]')
            if field.count():
                field.fill(str(value))
        with page.expect_response("**/tasks/parse", timeout=15000) as parsed:
            page.locator("#checkObject").click()
        assert parsed.value.json()["ok"], parsed.value.json()
        form = parsed.value.request.post_data_json["form_data"]
    values = form["parameters"]["values"]
    assert values["physics_backend"] == "basilisk_native"
    assert all(values[key] == value for key, value in settings.items())
    return run(MODELS[0], values, form["simulation"])


def verify_native_bench(browser, url):
    sun_settings = {"sun_exclusion_angle_deg": 45, "sun_separation_deg": 60}
    baseline = native_bench(browser, url, sun_settings)
    exposure = native_bench(browser, url, {**sun_settings, "exposure_time_s": 1})
    period = native_bench(browser, url, {**sun_settings, "frame_period_s": 2})
    delay = native_bench(browser, url, {**sun_settings, "output_delay_s": .75})
    excluded = native_bench(browser, url, {**sun_settings, "sun_exclusion_angle_deg": 60})
    offset = native_bench(browser, url, {**sun_settings, "sun_separation_deg": 30})
    assert baseline[0][VALID] and baseline[0][SIGMA_X] != baseline[.25][SIGMA_X]
    assert not exposure[.75][VALID] and exposure[1][VALID] and exposure[1][AGE] == 0
    assert period[0][SIGMA_X] == period[1.75][SIGMA_X] != period[2][SIGMA_X]
    assert period[1.75][AGE] == 1.75 and period[2][AGE] == 0
    assert not delay[.5][VALID] and delay[.5].get(SIGMA_X) is None
    assert delay[.75][VALID] and delay[.75][AGE] == .75 and delay[.75][SIGMA_X] == baseline[0][SIGMA_X]
    for blocked in (excluded, offset):
        assert all(row[SUN_EXCLUDED] and not row[VALID] and row.get(SIGMA_X) is None for row in blocked.values())
    print(MODELS[0], "Basilisk 原生单机曝光、帧周期、延迟与太阳规避", flush=True)
    return baseline, {"native_exposure": exposure, "native_period": period, "native_delay": delay,
                      "native_sun_limit": excluded, "native_sun_separation": offset}


def archives(browser, url, key=None, value=None, second=False):
    def configure(page, level):
        if not level:
            if key == "sun_exclusion_angle_deg":
                field = page.locator('[name="parameters.values.sun_separation_deg"]')
                if not field.is_visible():
                    for tab in page.locator("#physicalFields .part-tabs button").all():
                        if tab.is_visible():
                            tab.click()
                            if field.is_visible():
                                break
                field.fill("60")
            return
        page.locator("#editModelParameters").click()
        group = page.get_by_label("参数类别")
        group.select_option("姿控装机与定姿")
        page.locator('[name="parameters.values.attitude_sensor_combination"]').select_option('"star"')
        if second:
            count = page.locator('[name="parameters.values.installed_star_trackers"]')
            if count.evaluate("(node) => node.tagName") == "SELECT":
                count.select_option("2")
            else:
                count.fill("2")
            page.locator('[name="parameters.values.fusion_star_units"]').select_option('"both"')
            group.select_option("第二台敏感器标定")
            page.get_by_label("标定对象").select_option("star_tracker")
            page.locator('[name="parameters.values.second_star_tracker_output_delay_s"]').fill(".75")
        page.locator("#closePhysics").click()

    with browser.new_page() as page:
        forms = capture(page, url, "star_tracker", key, value, configure, timing=TIMING)
    rows = []
    for index, (model, form) in enumerate(zip(MODELS, forms, strict=True)):
        values = form["parameters"]["values"]
        if key:
            assert values[("star_tracker_" if index else "") + key] == value
        if second and index:
            assert values["second_star_tracker_output_delay_s"] == .75
        rows.append(None if second and not index else run(model, values, form["simulation"]))
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8209) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        base = archives(browser, url)
        exposure = archives(browser, url, "exposure_time_s", 1)
        period = archives(browser, url, "frame_period_s", 2)
        delay = archives(browser, url, "output_delay_s", .75)
        sun = archives(browser, url, "sun_exclusion_angle_deg", 180)
        dual = archives(browser, url, "exposure_time_s", 1, second=True)
        native_base, native_trials = verify_native_bench(browser, url)
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        for case, trial in native_trials.items():
            for time, row in trial.items():
                for field in (VALID, AGE, SUN_EXCLUDED, SIGMA_X):
                    writer.writerow((MODELS[0], case, time, field, native_base[time].get(field), row.get(field)))
        for model, baseline, exposed, spaced, late, excluded, both in zip(MODELS, base, exposure, period, delay, sun, dual, strict=True):
            assert baseline[.25][VALID] and not exposed[.75][VALID]
            assert exposed[1][VALID]
            assert not late[.5][VALID] and late[.75][VALID]
            assert not any(row[VALID] for row in excluded.values())
            if both is None:
                age = "adcs.star_tracker.measurement_age_s"
                assert spaced[1.75][age] == 1.75 and spaced[2][age] == 0
                assert excluded[.25]["adcs.star_tracker.sun_excluded"]
                for case, trial in (("exposure", exposed), ("period", spaced), ("delay", late), ("sun", excluded)):
                    for time, row in trial.items():
                        for key in (VALID, age, "adcs.star_tracker.sun_excluded",
                                    "adcs.star_tracker.sigma_x"):
                            writer.writerow((model, case, time, key, baseline[time].get(key), row.get(key)))
                print(model, "exposure, capture period, delay and prescribed Sun exclusion", flush=True)
                continue
            first = "adcs.star_tracker_1."
            second = "adcs.star_tracker_2."
            assert exposed[.75][ATTITUDE_SOURCE] == 7 and exposed[1][ATTITUDE_SOURCE] == 2
            assert exposed[1][first + "sample_time_s"] == 1
            assert exposed[1.75][first + "sample_time_s"] == 1 and exposed[2][first + "sample_time_s"] == 2
            assert spaced[0][first + "sample_time_s"] == spaced[1.75][first + "sample_time_s"] == 0
            assert spaced[2][first + "sample_time_s"] == 2
            assert late[.75][first + "sample_time_s"] == 0
            assert excluded[.25][first + "sun_excluded"] and excluded[.25][first + "sun_separation_deg"] is not None
            assert all(row[ATTITUDE_SOURCE] == 7 for row in excluded.values())
            assert both[1][first + "valid"] and not both[1][second + "valid"] and both[1][VALID]
            assert both[1.75][second + "valid"] and both[1.75][second + "sample_time_s"] == 1
            for case, trial in (("exposure", exposed), ("period", spaced), ("delay", late), ("sun", excluded), ("second_delay", both)):
                for time, row in trial.items():
                    for key in (VALID, ATTITUDE_SOURCE, "adcs.star_tracker.q0",
                                *(prefix + field for prefix in (first, second) for field in
                                  ("sample_time_s", "sample_age_s", "sun_excluded", "sun_separation_deg", "valid"))):
                        writer.writerow((model, case, time, key, baseline[time].get(key), row.get(key)))
            print(model, "exposure 1.00 s, delayed output .75 s, independent second tracker and Sun exclusion", flush=True)


if __name__ == "__main__":
    main()
