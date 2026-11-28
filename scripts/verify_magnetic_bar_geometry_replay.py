# 用途：Check the three model levels with settings edited in the workbench.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Check the three model levels with settings edited in the workbench."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np
from Basilisk.utilities import RigidBodyKinematics
from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import capture, local_server
from verify_replay_curve_pairs import run

MODELS = ("component.mtb.v1", "subsystem.adcs_unified_native.v1",
          "whole_spacecraft.unified_native.v1")
TIMING = {"duration_s": 4, "step_s": .25, "sample_s": .25}
SKEW = [.8, .6, 0.]


def field(page, key):
    return page.locator(f'[name="parameters.values.{key}"]').first


def archives(browser, url, case):
    def configure(page, level):
        if not level:
            page.locator("#physicalFields .part-tabs").get_by_role("button", name="驱动电路").click()
            field(page, "lag_tau_s").fill("1")
            page.locator("#physicalFields .part-tabs").get_by_role("button", name="励磁线圈").click()
            if case not in ("limit", "limit_baseline"):
                field(page, "initial_dipole_am2").fill("[0.08,0,0]")
            page.get_by_label("选择磁棒").select_option("1")
            if case in ("skew", "override"):
                field(page, "bar_axis_1").fill(json.dumps(SKEW))
            if case == "polarity":
                field(page, "bar_polarity_1").select_option('"reversed"')
            if case == "limit":
                field(page, "dipole_limit_am2").fill("[0.02,0.2,0.2]")
            return

        page.locator("#editModelParameters").click()
        group = page.get_by_label("参数类别")
        group.select_option("姿控装机与定姿")
        field(page, "active_attitude_actuator").select_option('"magnetic_bars"')
        group.select_option("磁力矩器装机")
        page.get_by_label("选择磁棒").select_option("1")
        if case == "override" and level == 1:
            field(page, "magnetic_bar_axis_1").fill("[1,0,0]")
        page.locator("#closePhysics").click()

    with browser.new_page() as page:
        forms = capture(page, url, "mtb", None, None, configure, timing=TIMING)
    result = []
    for level, (model, form) in enumerate(zip(MODELS, forms, strict=True)):
        values = form["parameters"]["values"]
        prefix = "magnetic_bar_" if level else "bar_"
        if case in ("skew", "override"):
            assert values[prefix + "axis_1"] == ([1, 0, 0] if level and case == "override" else SKEW)
            assert prefix + "axis_2" not in values and prefix + "axis_3" not in values
        if case == "polarity":
            assert values[prefix + "polarity_1"] == "reversed"
        if case == "limit" and level:
            assert [values[f"magnetic_bar_limit_am2_{axis}"] for axis in "xyz"] == [.02, .2, .2]
        result.append(run(model, values, form["simulation"]))
    return result


def measurement_fields(level):
    if level:
        return (tuple(f"adcs.magnetic_bars.torque_nm_{axis}" for axis in "xyz"),
                tuple(f"adcs.magnetic_bars.dipole_am2_{axis}" for axis in "xyz"))
    return (tuple(f"adcs.mtb.torque_nm_{index}" for index in range(3)),
            tuple(f"adcs.mtb.actual_dipole_am2_{index}" for index in range(3)))


def check_torque(trial, torque, drive, direction, installed):
    alignment = np.eye(3)
    alignment[:, 0] = direction
    if not installed:
        for row in trial.values():
            dipole = alignment @ [row[key] for key in drive]
            field_b = [row[f"adcs.mtb.magnetic_field_t_{index}"] for index in range(3)]
            assert np.allclose([row[key] for key in torque], np.cross(dipole, field_b), atol=1e-12, rtol=0.)
        return
    # Dynamics applies the drive written on the preceding tick. The available
    # field and attitude samples bracket the in-step integrator evaluation.
    row = trial[.25]
    sigma = [row[f"attitude.truth.mrp_BN_{axis}"] for axis in "xyz"]
    field_n = [row[f"adcs.magnetometer.reference_n_tesla_{axis}"] for axis in "xyz"]
    field_b = RigidBodyKinematics.MRP2C(sigma) @ field_n
    dipole = alignment @ [trial[0.][key] for key in drive]
    assert np.allclose([row[key] for key in torque], np.cross(dipole, field_b), atol=5e-9, rtol=0.)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8211) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        results = {case: archives(browser, url, case)
                   for case in ("baseline", "skew", "polarity", "limit_baseline", "limit", "override")}
        browser.close()

    records = []
    for level, model in enumerate(MODELS):
        torque, drive = measurement_fields(level)
        for case in ("skew", "polarity", "limit", "override"):
            base_case = "limit_baseline" if case == "limit" else "skew" if case == "override" else "baseline"
            if case == "override" and not level:
                continue
            trial, base = results[case][level], results[base_case][level]
            delta = max(abs(row[key] - base[time][key]) for time, row in trial.items() for key in torque)
            assert delta > 1e-9, (model, case, delta)
            if case == "limit":
                assert max(abs(row[drive[0]]) for row in trial.values()) <= .0200000001
            if case in ("skew", "polarity"):
                direction = SKEW if case == "skew" else [-1., 0., 0.]
                check_torque(trial, torque, drive, direction, bool(level))
            if case == "override":
                reference = results["baseline"][level]
                assert all(abs(row[key] - reference[time][key]) < 1e-12
                           for time, row in trial.items() for key in (*torque, *drive))
            records.extend((model, case, time, key, base[time][key], row[key])
                           for time, row in trial.items() for key in (*torque, *drive))
            print(model, case, f"max torque delta {delta:.6g} N m", flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
