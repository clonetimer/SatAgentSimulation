# 用途：Compare numbered coarse Sun sensor fusion from the actual workbench forms.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare numbered coarse Sun sensor fusion from the actual workbench forms."""
import argparse
import csv
from pathlib import Path

import numpy as np
from Basilisk.utilities import RigidBodyKinematics as rbk
from playwright.sync_api import expect, sync_playwright

from verify_component_page_inheritance import local_server
from verify_replay_curve_pairs import run
from verify_sensor_inheritance import edit


MODELS = (("/adcs", "subsystem.adcs_unified_native.v1"), ("", "whole_spacecraft.unified_native.v1"))
NORMAL_1 = [.8, .6, 0.]
NORMAL_2 = [.6, 0., .8]
BACKLIT_2 = [-.6, 0., .8]
MASK = "adcs.fusion.css_used_mask"
LIGHT = ("adcs.sun_sensor.cosine_output", "adcs.sun_sensor_2.cosine_output")
ATTITUDE = tuple("adcs.fusion.estimated_mrp_BN_" + axis for axis in "xyz")
TRUTH = tuple("attitude.truth.mrp_BN_" + axis for axis in "xyz")
DIRECTION = tuple("adcs.fusion.css_sun_direction_b_" + axis for axis in "xyz")
CASES = {"off": ("off", NORMAL_2, 0), "unit_1": ("first", NORMAL_2, 1),
         "unit_2": ("second", NORMAL_2, 2), "both": ("both", NORMAL_2, 3),
         "unit_2_backlit": ("both", BACKLIT_2, 1)}


def submit(page, model, *, replay=False):
    page.locator("#objectCreate").click()
    for key, value in (("duration_s", 2), ("sample_s", .1), ("step_s", .1)):
        field = page.locator(f'[name="simulation.{key}"]')
        if field.count():
            field.fill(str(value))
    with page.expect_response("**/tasks/parse", timeout=15000) as parsed:
        page.locator("#checkObject").click()
    response = parsed.value.json()
    assert response["ok"], response.get("result", {}).get("validation") or response.get("detail")
    form = parsed.value.request.post_data_json["form_data"]
    assert form["capability_id"] == model
    if replay:
        page.get_by_role("button", name="启动离线仿真").click()
        page.locator("#replay:visible").wait_for(timeout=45000)
        page.locator("#signalOwner").select_option(label="姿态估计")
        page.locator("#signal").select_option(MASK)
        page.locator("#nextFrame").click()
        expect(page.locator("#reading")).to_contain_text("1 号和 2 号")
        page.locator("#signal").select_option(DIRECTION[0])
        expect(page.locator("#signal option:checked")).to_have_text("光强辅助太阳方向 X（星体系）")
        expect(page.locator("#reading")).not_to_contain_text("缺测")
    else:
        page.locator("#dismissObject").click()
    return form


def bench(page, url, normal):
    page.goto(url + "#model/adcs/sun_sensor")
    page.locator("#objectCreate:enabled").wait_for()
    edit(page, "n_hat_b", normal)
    model = "component.sun_sensor.v1"
    form = submit(page, model)
    values = form["parameters"]["values"]
    assert values["n_hat_b"] == normal
    return run(model, values, form["simulation"])


def capture(browser, url, selection, normal, *, replay=False):
    results = {}
    with browser.new_page() as page:
        page.goto(url + "#model/adcs/sun_sensor")
        page.locator("#objectCreate:enabled").wait_for()
        edit(page, "n_hat_b", NORMAL_1)
        page.goto(url + "#model/adcs/star_tracker")
        page.locator("#objectCreate:enabled").wait_for()
        edit(page, "physics_backend", "basilisk_native")
        page.wait_for_function("""() => document.querySelector('[name="parameters.values.star_tracker_noise_std_arcsec"]')?.max === '3600'""")
        edit(page, "star_tracker_noise_std_arcsec", 500)
        for route, model in MODELS:
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            page.locator("#editModelParameters").click()
            group = page.get_by_label("参数类别")
            group.select_option("姿控装机与定姿")
            for key, value in (("installed_sun_sensors", 2), ("attitude_sensor_combination", "star"),
                               ("fusion_star_units", "first"), ("fusion_css_units", selection)):
                edit(page, key, value)
            group.select_option("敏感器安装姿态")
            page.get_by_label("选择装机").select_option("sun_sensor/2")
            for axis, value in zip("xyz", normal, strict=True):
                field = page.get_by_label(f"粗太阳敏感器 · 2 号 法线 {axis.upper()}", exact=True)
                field.fill(str(value))
            page.locator("#closePhysics").click()
            form = submit(page, model, replay=replay and not route)
            values = form["parameters"]["values"]
            assert values["fusion_css_units"] == selection and values["installed_sun_sensors"] == 2
            assert values["star_tracker_noise_std_arcsec"] == 500
            assert [values["sun_sensor_normal_b_" + axis] for axis in "xyz"] == NORMAL_1
            assert [values["second_sun_sensor_normal_b_" + axis] for axis in "xyz"] == normal
            results[model] = run(model, values, form["simulation"])
    return results


def attitude_error(row):
    estimate = rbk.MRP2C([row[name] for name in ATTITUDE])
    truth = rbk.MRP2C([row[name] for name in TRUTH])
    return float(np.degrees(np.arccos(np.clip((np.trace(estimate @ truth.T) - 1) / 2, -1, 1))))


def check_case(model, case, expected_mask, base, trial):
    refined, reference = [], []
    for time, row in trial.items():
        if time > 0:
            assert row[MASK] == expected_mask, (model, case, time, row[MASK])
            assert row[LIGHT[0]] > 0
            assert (row[LIGHT[1]] == 0) == (case == "unit_2_backlit")
        direction = [row[name] for name in DIRECTION]
        if row[MASK]:
            np.testing.assert_allclose(np.linalg.norm(direction), 1., rtol=0, atol=1e-10)
        else:
            assert direction == [None] * 3
        attitude = attitude_error(row)
        baseline = attitude_error(base[time])
        if time > 0:
            refined.append(attitude)
            reference.append(baseline)
        yield (model, case, time, "attitude_error_deg", baseline, attitude)
        yield from ((model, case, time, name, base[time][name], row[name])
                    for name in (*LIGHT, MASK, *DIRECTION))
    if expected_mask:
        assert np.mean(refined) < np.mean(reference), (model, case, np.mean(refined), np.mean(reference))
    print(model, case, expected_mask, f"{np.mean(reference):.6f} -> {np.mean(refined):.6f} deg", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", required=True, type=Path)
    args = parser.parse_args()
    with local_server(8241) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        with browser.new_page() as page:
            lit = bench(page, url, NORMAL_2)
            dark = bench(page, url, BACKLIT_2)
        archives = {case: capture(browser, url, choice, normal, replay=(case == "both"))
                    for case, (choice, normal, _) in CASES.items()}
        browser.close()
    records = []
    for t, row in dark.items():
        assert lit[t]["adcs.sun_sensor.valid"] and not row["adcs.sun_sensor.valid"]
        assert np.isclose(lit[t]["adcs.sun_sensor.intensity"], .6) and row["adcs.sun_sensor.intensity"] == 0
        records.extend(("component.sun_sensor.v1", "backlit", t, name, lit[t][name], row[name])
                       for name in ("adcs.sun_sensor.intensity", "adcs.sun_sensor.valid"))
    for model, base in archives["off"].items():
        first, dark = archives["unit_1"][model], archives["unit_2_backlit"][model]
        assert all(first[t][name] == row[name] for t, row in dark.items() for name in (*ATTITUDE, *DIRECTION, LIGHT[0]))
        for case, (_, _, mask) in CASES.items():
            records.extend(check_case(model, case, mask, base, archives[case][model]))
    with args.csv.open("w", newline="", encoding="utf8") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "case", "time_s", "signal", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
