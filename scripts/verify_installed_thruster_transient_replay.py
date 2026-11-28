# 用途：Edit thruster timing in the workbench and compare sealed thrust and fuel curves.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Edit thruster timing in the workbench and compare sealed thrust and fuel curves."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_imu_timing_replay import edit_bench_value
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run

MODELS = ("component.thruster.v1", "subsystem.propulsion.unified_native.v1",
          "whole_spacecraft.unified_native.v1")
STEP = .02
CASES = {
    "baseline": (None, None),
    "opening": ("valve_open_delay_s", .2),
    "closing": ("valve_close_delay_s", .2),
    "rise": ("thrust_rise_time_s", .3),
    "fall": ("thrust_fall_time_s", .3),
    "cancelled": ("valve_open_delay_s", .5),
    "second_override": ("valve_open_delay_s", .2),
}


def capture(browser, url, case, setting, value, *, native=False):
    results = []
    with browser.new_page() as page:
        models = tuple(zip(MODELS, ("/propulsion/thruster", "/propulsion", ""), strict=True))
        for level, (model, route) in enumerate(models[:1] if native else models):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            picker = page.get_by_label("参数类别")
            if not level:
                if native:
                    edit_bench_value(page, "physics_backend", '"basilisk_native"')
                    expect(page.locator('[name="parameters.values.physics_backend"]').first).to_have_value('"basilisk_native"')
                    page.locator("#objectCreate:enabled").wait_for()
                    edit_bench_value(page, "native_step_s", STEP)
                    edit_bench_value(page, "on_time_s", STEP)
                tabs = page.locator("#physicalFields .part-tabs")
                command = page.locator('[name="parameters.values.on_time_profile_s"]').first
                for tab in tabs.get_by_role("button").all():
                    if command.is_visible():
                        break
                    tab.click()
                change(page, "on_time_profile_s", [0] * 15 + [STEP] * 20 + [0])
                if setting:
                    target = page.locator(f'[name="parameters.values.{setting}"]').first
                    for tab in tabs.get_by_role("button").all():
                        if target.is_visible():
                            break
                        tab.click()
                    change(page, setting, value)
            else:
                page.locator("#editModelParameters").click()
                if level == 2:
                    open_group(page, "propulsion_enabled")
                    change(page, "propulsion_enabled", True)
                picker.select_option("点火计划")
                pulse = page.get_by_role("group", name="点火 1", exact=True)
                if not pulse.count():
                    page.get_by_role("button", name="添加点火").click()
                    pulse.get_by_label("开始时间（s）").fill(".3")
                    pulse.get_by_label("1 号时长（s）").fill(".4")
                    pulse.get_by_label("2 号时长（s）").fill(".4")
                if case == "second_override" and level == 1:
                    picker.select_option("推进装机")
                    page.get_by_label("选择推力器").select_option("1")
                    change(page, "propulsion_thruster_1_" + setting, 0)
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for name, number in (("duration_s", 2), ("step_s", STEP), ("sample_s", STEP)):
                page.locator(f'[name="simulation.{name}"]').fill(str(number))
            with page.expect_response("**/tasks/parse") as response:
                page.locator("#checkObject").click()
            body = response.value.json()
            assert body["ok"], body.get("result", {}).get("validation") or body.get("detail")
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            if native:
                assert values["physics_backend"] == "basilisk_native" and values["native_step_s"] == STEP
            if level:
                assert values["pulse_schedule"] == [[.3, .4, .4]]
            if setting:
                assert values[("propulsion_" if level else "") + setting] == value
            if case == "second_override" and level:
                assert values["propulsion_thruster_1_" + setting] == 0
            results.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return results


def measurements(rows, level):
    impulse = last_force = last_time = 0.
    series = {}
    for t, row in rows.items():
        if level:
            first, second = (row[f"propulsion.thrust_force_n_{unit}"] for unit in range(2))
            force = first + second
            impulse += (last_force + force) * (t - last_time) / 2
            mass = rows[0.]["propulsion.fuel_mass_kg"] - row["propulsion.fuel_mass_kg"]
            last_force, last_time = force, t
        else:
            first = row["propulsion.thruster.actual_thrust_n"]
            second = 0.
            impulse = row["propulsion.thruster.cumulative_impulse_ns"]
            mass = row["propulsion.thruster.cumulative_propellant_kg"]
        series[t] = (first, second, impulse, mass)
    return series


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8212) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        results = {case: capture(browser, url, case, key, value) for case, (key, value) in CASES.items()}
        native_results = {case: capture(browser, url, case, key, value, native=True)
                          for case, (key, value) in CASES.items() if case != "second_override"}
        browser.close()

    records = []
    checks = [(level, model, results, "installed" if level else "project_reference")
              for level, model in enumerate(MODELS)]
    checks.append((0, MODELS[0], native_results, "basilisk_native"))
    for level, model, variants, backend in checks:
        baseline = measurements(variants["baseline"][level], level)
        for case in list(variants)[1:]:
            if not level and case == "second_override":
                continue
            trial = measurements(variants[case][level], level)
            ref = measurements(variants["opening"][level], level) if case == "second_override" else baseline
            t = max(trial)
            direction = -1 if case in ("opening", "rise", "cancelled") else 1
            assert direction * (trial[t][2] - ref[t][2]) > .01, (model, case, trial[t], ref[t])
            assert direction * (trial[t][3] - ref[t][3]) > 1e-6
            if case == "opening":
                assert ref[.4][0] > .8 and trial[.4][0] == 0.
            elif case == "closing":
                assert ref[.8][0] == 0. and trial[.8][0] > .8
            elif case == "rise":
                assert .05 < trial[.4][0] < .6
            elif case == "fall":
                assert .05 < trial[.8][0] < .9
            elif case == "cancelled":
                assert all(row == (0., 0., 0., 0.) for row in trial.values())
            elif case == "second_override":
                assert all(abs(row[0] - ref[time][0]) < 1e-9 for time, row in trial.items())
                assert all(abs(row[1] - baseline[time][1]) < 1e-9 for time, row in trial.items())
            records.extend((model, case, time, field, ref[time][i], row[i], backend)
                           for time, row in trial.items()
                           for i, field in enumerate(("thruster_1_n", "thruster_2_n", "total_impulse_ns", "propellant_kg"))
                           if level or i != 1)
            print(model, backend, case, f"{ref[t][2]:.4f} -> {trial[t][2]:.4f} N s, "
                  f"{ref[t][3] * 1000:.4f} -> {trial[t][3] * 1000:.4f} g", flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial", "backend"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
