# 用途：Verify magnetometer readout limits, digitization and noise from workbench forms.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify magnetometer readout limits, digitization and noise from workbench forms."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from verify_component_page_inheritance import capture, local_server
from verify_installed_imu_timing_replay import edit_bench_value
from verify_replay_curve_pairs import run

MODELS = ("component.magnetometer.v1", "subsystem.adcs_unified_native.v1",
          "whole_spacecraft.unified_native.v1")
TIMING = {"duration_s": 4, "sample_s": .5, "step_s": .5}
ATTITUDE_FIELDS = tuple("adcs.fusion.estimated_mrp_BN_" + axis for axis in "xyz")
SECOND_FIELDS = tuple("adcs.magnetometer_2.field_sensor_t_" + axis for axis in "xyz")
RESOLUTION_T = 7e-6
READOUT_CASES = (
    ("range", "measurement_range_t", 1e-5),
    ("resolution", "resolution_t", RESOLUTION_T),
    ("noise", "noise_std_t", 4e-6),
    ("seed", "noise_seed", 12),
)


def measurement_fields(level):
    prefix = "adcs.magnetometer.field_" if level == 0 else "adcs.magnetometer.tesla_"
    return tuple(prefix + axis + ("_t" if level == 0 else "") for axis in "xyz")


def configure_forms(browser, url, key=None, value=None, second=False, monitor=False):
    def configure(page, level):
        if not level:
            if key == "noise_seed":
                page.locator('[name="parameters.values.noise_std_t"]').fill("0.000004")
            return
        page.locator("#editModelParameters").click()
        group = page.get_by_label("参数类别")
        group.select_option("姿控装机与定姿")
        page.locator('[name="parameters.values.attitude_sensor_combination"]').select_option('"earth_magnetic"')
        if second:
            count = page.locator('[name="parameters.values.installed_magnetometers"]')
            if count.evaluate("(node) => node.tagName") == "SELECT":
                count.select_option("2")
            else:
                count.fill("2")
            page.locator('[name="parameters.values.fusion_mag_units"]').select_option('"first"' if monitor else '"second"')
            if key:
                group.select_option("第二台敏感器标定")
                page.get_by_label("标定对象").select_option("magnetometer")
                page.locator(f'[name="parameters.values.second_magnetometer_{key}"]').fill(str(value))
        page.locator("#closePhysics").click()

    with browser.new_page() as page:
        forms = capture(page, url, "magnetometer", None if second else key, value,
                        configure=configure, timing=TIMING)
    archives = []
    for level, (model, form) in enumerate(zip(MODELS, forms, strict=True)):
        if second and not level:
            archives.append(None)
            continue
        params = form["parameters"]["values"]
        prefix = "" if not level else "second_magnetometer_" if second else "magnetometer_"
        if key:
            assert params[prefix + key] == value
        archives.append(run(model, params, form["simulation"]))
    return archives


def differs(base, trial, fields):
    return any(abs(row[key] - base[time][key]) > 1e-10
               for time, row in trial.items() for key in fields)


def native_bench(browser, url, settings):
    def configure(page, _level):
        backend = '"basilisk_native"'
        edit_bench_value(page, "physics_backend", backend)
        expect(page.locator('#physicalFields [name="parameters.values.physics_backend"]').first).to_have_value(backend)
        page.locator("#objectCreate:enabled").wait_for()
        for key, value in settings.items():
            edit_bench_value(page, key, value)

    with browser.new_page() as page:
        form, = capture(page, url, "magnetometer", None, None, configure,
                        timing=TIMING, standalone_only=True)
    values = form["parameters"]["values"]
    assert values["physics_backend"] == "basilisk_native"
    assert all(values[key] == value for key, value in settings.items())
    return run(MODELS[0], values, form["simulation"])


def native_readout_records(browser, url):
    fields = measurement_fields(0)
    baseline = native_bench(browser, url, {})
    trials = {name: native_bench(browser, url, {key: value, **({"noise_std_t": 4e-6} if name == "seed" else {})})
              for name, key, value in READOUT_CASES}
    assert all(tuple(row[field] for field in fields) == (1e-5, 0.0, 1e-5) for row in trials["range"].values())
    assert all(abs(row[key] / RESOLUTION_T - round(row[key] / RESOLUTION_T)) < 1e-8
               for row in trials["resolution"].values() for key in fields)
    assert trials["seed"] == native_bench(browser, url, {"noise_std_t": 4e-6, "noise_seed": 12})
    for case, trial in trials.items():
        base = trials["noise"] if case == "seed" else baseline
        assert differs(base, trial, fields), case
        yield from ((MODELS[0], "native_" + case, time, key, base[time][key], row[key])
                    for time, row in trial.items() for key in fields)
    print(MODELS[0], "Basilisk 原生单机量程、分辨率、噪声及种子", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8210) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        baseline = configure_forms(browser, url)
        cases = {name: configure_forms(browser, url, key, value) for name, key, value in READOUT_CASES}
        dual_baseline = configure_forms(browser, url, second=True)
        cases["second_range"] = configure_forms(browser, url, "measurement_range_t", 1e-5, second=True)
        monitor_baseline = configure_forms(browser, url, second=True, monitor=True)
        cases["second_monitor"] = configure_forms(browser, url, "measurement_range_t", 1e-5,
                                                   second=True, monitor=True)
        records = list(native_readout_records(browser, url))
        browser.close()
    for level, model in enumerate(MODELS):
        fields = measurement_fields(level)
        for case, archives in cases.items():
            trial = archives[level]
            if trial is None:
                continue
            base = {"seed": cases["noise"][level], "second_range": dual_baseline[level],
                    "second_monitor": monitor_baseline[level]}.get(case, baseline[level])
            secondary = case.startswith("second_")
            changed = SECOND_FIELDS if secondary else fields
            assert differs(base, trial, changed), (model, case, changed)
            if case == "range" or secondary:
                assert all(abs(row[key]) <= 1e-5 for row in trial.values() for key in changed)
            if case == "resolution":
                assert all(abs(row[key] / RESOLUTION_T - round(row[key] / RESOLUTION_T)) < 1e-8
                           for row in trial.values() for key in fields)
            if case == "second_monitor":
                assert not differs(base, trial, (*fields, *ATTITUDE_FIELDS))
            elif level:
                assert differs(base, trial, ATTITUDE_FIELDS), (model, case, ATTITUDE_FIELDS)
            if case == "second_range":
                # The primary starts from the same physical state. It can later
                # see a different field as closed-loop pointing diverges.
                assert all(trial[0][field] == base[0][field] for field in fields)
            recorded = (*fields, *(SECOND_FIELDS if secondary else ()),
                        *(ATTITUDE_FIELDS if level else ()))
            records.extend((model, case, time, key, base[time][key], row[key])
                           for time, row in trial.items() for key in recorded)
        print(model, "readout effects confirmed", flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
