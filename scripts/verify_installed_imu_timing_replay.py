# 用途：Compare configured IMU acquisition clocks with the delivered fusion input.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare configured IMU acquisition clocks with the delivered fusion input."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from verify_component_page_inheritance import capture, local_server
from verify_replay_curve_pairs import run

MODELS = ("subsystem.adcs_unified_native.v1", "whole_spacecraft.unified_native.v1")
TIMING = {"duration_s": 5, "sample_s": 0.25, "step_s": 0.25}
VALID = "adcs.sensor.imu_sample_valid"
GYRO = "adcs.sensor.gyro_measured_rad_s_x"
COMPONENT = "component.imu.v1"
BENCH_VALID = "adcs.imu.measurement_valid"
BENCH_AGE = "adcs.imu.measurement_age_s"
BENCH_GYRO = "adcs.imu.gyro_x_rad_s"
BENCH_TIME = "adcs.imu.measurement_time_s"


def edit_bench_value(page, key, value):
    field = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
    if not field.is_visible():
        for tab in page.locator("#physicalFields .part-tabs button").all():
            tab.click()
            if field.is_visible():
                break
    if field.evaluate("node => node.tagName") == "SELECT":
        field.select_option(value)
    else:
        field.fill(str(value))


def native_bench(browser, url, settings):
    with browser.new_page() as page:
        page.goto(url + "#model/adcs/imu")
        page.locator("#objectCreate:enabled").wait_for()
        edit_bench_value(page, "physics_backend", '"basilisk_native"')
        expect(page.locator('#physicalFields [name="parameters.values.physics_backend"]').first).to_have_value('"basilisk_native"')
        page.locator("#objectCreate:enabled").wait_for()
        for key, value in {"imu_gyro_white_noise_std_rad_s": .005, **settings}.items():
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
    return run(COMPONENT, values, form["simulation"])


def verify_native_bench(browser, url):
    baseline = native_bench(browser, url, {})
    period = native_bench(browser, url, {"measurement_period_s": 1.0})
    delay = native_bench(browser, url, {"measurement_delay_s": .75})
    fast = native_bench(browser, url, {"measurement_period_s": .1, "measurement_delay_s": .35})
    assert baseline.keys() == period.keys() == delay.keys() == fast.keys()
    assert period[.25][BENCH_TIME] == period[1][BENCH_TIME] == .25
    assert period[.25][BENCH_GYRO] == period[1][BENCH_GYRO] != period[1.25][BENCH_GYRO]
    assert period[1.25][BENCH_TIME] == 1.25
    assert not delay[.75][BENCH_VALID] and delay[.75][BENCH_GYRO] is None
    assert delay[1][BENCH_TIME] == .25 and delay[1][BENCH_AGE] == .75
    assert delay[1][BENCH_GYRO] == baseline[.25][BENCH_GYRO]
    assert not fast[.25][BENCH_VALID] and abs(fast[.75][BENCH_TIME] - .4) < 1e-9
    print(COMPONENT, "Basilisk 原生：1 s 周期、0.75 s 延迟和快于回放的 0.10 s 采集均生效", flush=True)
    return baseline, {"native_period": period, "native_delay": delay, "native_faster_than_recording": fast}


def archives(browser, url, key=None, value=None, dual=False):
    def configure(page, level):
        if not level:
            edit_bench_value(page, "imu_gyro_white_noise_std_rad_s", .005)
            return
        page.locator("#editModelParameters").click()
        group = page.get_by_label("参数类别")
        group.select_option("姿控装机与定姿")
        page.locator('[name="parameters.values.attitude_sensor_combination"]').select_option('"imu_only"')
        if dual:
            count = page.locator('[name="parameters.values.installed_imus"]')
            if count.evaluate("(node) => node.tagName") == "SELECT":
                count.select_option("2")
            else:
                count.fill("2")
            page.locator('[name="parameters.values.fusion_imu_units"]').select_option('"both"')
            group.select_option("第二台敏感器标定")
            page.get_by_label("标定对象").select_option("imu")
            page.locator('[name="parameters.values.second_imu_measurement_delay_s"]').fill("0.75")
        page.locator("#closePhysics").click()

    with browser.new_page() as page:
        forms = capture(page, url, "imu", key, value, configure, timing=TIMING)
    rows = []
    for model, form in zip(MODELS, forms[1:], strict=True):
        values = form["parameters"]["values"]
        if key:
            assert values["imu_" + key] == value
        if dual:
            assert values["second_imu_measurement_delay_s"] == 0.75
        rows.append(run(model, values, form["simulation"]))
    bench = forms[0]
    values = bench["parameters"]["values"]
    if key:
        assert values[key] == value
    return run(COMPONENT, values, bench["simulation"]), rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8207) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        bench_base, base = archives(browser, url)
        bench_period, period = archives(browser, url, "measurement_period_s", 1)
        bench_delay, delay = archives(browser, url, "measurement_delay_s", .75)
        _, dual = archives(browser, url, "measurement_period_s", 1, dual=True)
        native_base, native_trials = verify_native_bench(browser, url)
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        assert bench_period[0][BENCH_GYRO] == bench_period[.75][BENCH_GYRO] != bench_period[1][BENCH_GYRO]
        assert bench_base[0][BENCH_GYRO] != bench_base[.25][BENCH_GYRO]
        assert bench_period[.75][BENCH_AGE] == .75 and bench_period[1][BENCH_AGE] == 0
        assert all(not bench_delay[t][BENCH_VALID] for t in (0, .25, .5))
        assert bench_delay[.75][BENCH_VALID] and bench_delay[.75][BENCH_AGE] == .75
        assert bench_delay[.75][BENCH_GYRO] == bench_base[0][BENCH_GYRO]
        for case, trial in (("period", bench_period), ("delay", bench_delay), *native_trials.items()):
            ref = native_base if case.startswith("native_") else bench_base
            for t, row in trial.items():
                for key in (BENCH_VALID, BENCH_AGE, BENCH_TIME, BENCH_GYRO):
                    writer.writerow((COMPONENT, case, t, key, ref[t].get(key), row.get(key)))
        for model, baseline, p, d, both in zip(MODELS, base, period, delay, dual, strict=True):
            one, two = "adcs.imu_1.sample_time_s", "adcs.imu_2.sample_time_s"
            assert p[0.25][one] == p[0.5][one] == p[0.75][one] == .25
            assert p[0.25][GYRO] == p[0.5][GYRO] == p[0.75][GYRO]
            assert p[1][one] == .25 and p[1.25][one] == 1.25 and p[1.25][GYRO] != p[.75][GYRO]
            assert baseline[.25][VALID] and not d[.75][VALID]
            assert d[1][VALID] and d[1][one] == .25
            assert both[.25][one] == .25 and both[.25][two] is None
            assert not both[.75][VALID] and both[1][VALID]
            assert both[1][one] == both[1][two] == .25
            assert both[1.25][one] == 1.25 and both[1.25][two] == .25
            for case, trial in (("period", p), ("delay", d), ("second_delay", both)):
                for t, row in trial.items():
                    for key in (VALID, GYRO, one, two, "adcs.imu_1.sample_age_s", "adcs.imu_2.sample_age_s",
                                "adcs.fusion.source_mode"):
                        writer.writerow((model, case, t, key, baseline[t].get(key), row.get(key)))
            print(model, "period held and delay delivered at 1 s", flush=True)


if __name__ == "__main__":
    main()
