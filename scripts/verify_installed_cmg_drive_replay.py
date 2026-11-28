# 用途：Verify individual CMG drive limits through both installed-model pages.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify individual CMG drive limits through both installed-model pages."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright
from verify_cmg_mtb_inheritance import configure
from verify_component_page_inheritance import capture, local_server
from verify_replay_curve_pairs import run

MODELS = ("subsystem.adcs_unified_native.v1", "whole_spacecraft.unified_native.v1")
COMPONENT = "component.cmg.v1"
CASES = (
    ("gimbal_travel_limit_rad", 0.0001),
    ("gimbal_accel_limit_rad_s2", 0.0001),
    ("gimbal_drive_torque_limit_nm", 0.000001),
)
ANGLE = "adcs.cmg.gimbal_angle_rad_1"
RATE = "adcs.cmg.gimbal_rate_rad_s_1"
BENCH_ANGLE = "adcs.cmg.gimbal_angle_rad"
BENCH_RATE = "adcs.cmg.gimbal_rate_rad_s"
TIMING = {"duration_s": 5, "step_s": 0.25, "sample_s": 0.25}
GIMBAL_INERTIA = "gimbal_inertia_kg_m2"
DRIVE_TORQUE = CASES[2]


def archives(browser, url, edit=None, shared=None, inertia=None):
    def configure_case(page, level):
        if not level and inertia is not None:
            field = page.locator(f'[name="parameters.values.{GIMBAL_INERTIA}"]').first
            if not field.is_visible():
                for tab in page.locator("#physicalFields .part-tabs button").all():
                    tab.click()
                    if field.is_visible():
                        break
            field.fill(str(inertia))
        configure(page, level, "cmg", edit)

    with browser.new_page() as page:
        forms = capture(page, url, "cmg", *(shared or (None, None)), configure_case, timing=TIMING)
    results = []
    for model, form in zip(MODELS, forms[1:], strict=True):
        values = form["parameters"]["values"]
        if shared:
            assert values["cmg_" + shared[0]] == shared[1]
        if inertia is not None:
            assert values["cmg_" + GIMBAL_INERTIA] == inertia
        if edit:
            key, value = edit
            assert values["cmg_1_" + key] == value
            assert all(values.get(f"cmg_{n}_{key}") is None for n in (0, 2, 3))
        rows = run(model, values, form["simulation"])
        for row in rows.values():
            assert all(math.isfinite(row[f"adcs.cmg.body_torque_nm_{axis}"]) for axis in "xyz")
            assert all(abs(row[f"adcs.rw.actual_applied_torque_nm_{n}"]) < 1e-12 for n in range(3))
            assert all(abs(row[f"adcs.rw.speed_rad_s_{n}"]) < 500 for n in range(3))
        results.append(rows)
    bench = forms[0]
    values = bench["parameters"]["values"]
    if shared:
        assert values[shared[0]] == shared[1]
    if inertia is not None:
        assert values[GIMBAL_INERTIA] == inertia
    return run(COMPONENT, values, bench["simulation"]), results


def verify_limit(rows, baseline, key, value, angle, rate):
    if key == "gimbal_travel_limit_rad":
        assert max(abs(row[angle]) for row in rows.values()) <= value + 1e-12
        assert max(abs(row[angle]) for row in baseline.values()) > value
    else:
        limit = value if key == "gimbal_accel_limit_rad_s2" else value / 0.01
        assert peak_acceleration(rows, rate) <= limit + 1e-10
        assert max(abs(row[rate]) for row in baseline.values()) > limit * 5


def peak_acceleration(rows, rate):
    actual = list(rows.values())
    return max(abs(b[rate] - a[rate]) / TIMING["step_s"] for a, b in zip(actual, actual[1:]))


def verify_inertia(browser, url, writer):
    base_bench, base_installed = archives(browser, url, shared=DRIVE_TORQUE, inertia=.01)
    bench, installed = archives(browser, url, shared=DRIVE_TORQUE, inertia=.04)
    for level, (model, before, after) in enumerate(zip(
        (COMPONENT, *MODELS), (base_bench, *base_installed), (bench, *installed), strict=True,
    )):
        rate = RATE if level else BENCH_RATE
        angle = ANGLE if level else BENCH_ANGLE
        base_accel, changed_accel = peak_acceleration(before, rate), peak_acceleration(after, rate)
        assert math.isclose(base_accel, DRIVE_TORQUE[1] / .01, abs_tol=1e-10)
        assert math.isclose(changed_accel, DRIVE_TORQUE[1] / .04, abs_tol=1e-10)
        assert any(before[t][angle] != row[angle] for t, row in after.items())
        signals = (angle, rate, "adcs.cmg.body_torque_nm_x") if level else (angle, rate)
        write_replay(writer, model, GIMBAL_INERTIA, before, after, signals)
        print(model, GIMBAL_INERTIA, base_accel, changed_accel, flush=True)


def write_replay(writer, model, case, baseline, trial, signals):
    for t, row in trial.items():
        for field in signals:
            writer.writerow((model, case, t, field, baseline[t][field], row[field]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", required=True, type=Path)
    args = parser.parse_args()
    with local_server(8205) as url, sync_playwright() as pw, args.csv.open("w", encoding="utf8", newline="") as output:
        browser = pw.chromium.launch(executable_path=args.chrome)
        writer = csv.writer(output)
        writer.writerow(("model", "parameter", "time_s", "signal", "baseline", "trial"))
        bench_base, baseline = archives(browser, url)
        for key, value in CASES:
            bench, inherited = archives(browser, url, shared=(key, value))
            verify_limit(bench, bench_base, key, value, BENCH_ANGLE, BENCH_RATE)
            write_replay(writer, COMPONENT, key, bench_base, bench, (BENCH_ANGLE, BENCH_RATE))
            _, override = archives(browser, url, edit=(key, value))
            for case, results in ((key, override), (key + "_inherited", inherited)):
                for model, before, after in zip(MODELS, baseline, results, strict=True):
                    verify_limit(after, before, key, value, ANGLE, RATE)
                    write_replay(writer, model, case, before, after, (ANGLE, RATE, "adcs.cmg.body_torque_nm_x"))
                    print(model, case, max(abs(row[ANGLE]) for row in after.values()), flush=True)
        verify_inertia(browser, url, writer)
        browser.close()


if __name__ == "__main__":
    main()
