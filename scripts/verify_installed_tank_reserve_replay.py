# 用途：Compare a tank reserve set from the workbench across all model levels.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare a tank reserve set from the workbench across all model levels."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run

MODELS = ("component.fuel_tank.v1", "subsystem.propulsion.unified_native.v1",
          "whole_spacecraft.unified_native.v1")
INITIAL = .1
RESERVES = (0., .0995, .1)
USABLE = "propulsion.fuel_tank.usable_mass_kg"
PRESSURE = "propulsion.fuel_tank.pressure_pa"
MASS_RATE = "propulsion.fuel_tank.mass_rate_kg_s"
REQUEST = "propulsion.fuel_tank.commanded_mass_flow_kg_s"
THRUST = ("propulsion.thrust_force_n_0", "propulsion.thrust_force_n_1")


def capture(browser, url, reserve, *, native=False):
    result = []
    with browser.new_page() as page:
        targets = tuple(zip(MODELS, ("/propulsion/fuel_tank", "/propulsion", ""), strict=True))
        for level, (model, route) in enumerate(targets[:1] if native else targets):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                tabs = page.locator("#physicalFields .part-tabs").get_by_role("button")
                settings = [("initial_mass_kg", INITIAL), ("unusable_residual_kg", reserve)]
                if native:
                    settings = [("physics_backend", "basilisk_native"), ("mass_flow_kg_s", .001), *settings]
                for name, value in settings:
                    target = page.locator(f'#physicalFields [name="parameters.values.{name}"]').first
                    for tab in tabs.all():
                        if target.is_visible():
                            break
                        tab.click()
                    change(page, name, value)
                    if name == "physics_backend":
                        expect(target).to_have_value('"basilisk_native"')
                        page.locator("#objectCreate:enabled").wait_for()
            else:
                page.locator("#editModelParameters").click()
                if level == 2:
                    open_group(page, "propulsion_enabled")
                    change(page, "propulsion_enabled", True)
                page.get_by_label("参数类别").select_option("点火计划")
                pulse = page.get_by_role("group", name="点火 1", exact=True)
                if not pulse.count():
                    page.get_by_role("button", name="添加点火").click()
                    for label, value in (("开始时间（s）", ".2"), ("1 号时长（s）", "1.5"), ("2 号时长（s）", "1.5")):
                        pulse.get_by_label(label).fill(value)
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for name, value in (("duration_s", 2), ("sample_s", .05), ("step_s", .05)):
                page.locator(f'[name="simulation.{name}"]').fill(str(value))
            with page.expect_response("**/tasks/parse") as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            if level:
                assert values["tank_unusable_residual_kg"] == reserve
                assert values["initial_propellant_kg" if level == 1 else "propulsion_initial_propellant_kg"] == INITIAL
                assert values["pulse_schedule"] == [[.2, 1.5, 1.5]]
            elif native:
                assert values["physics_backend"] == "basilisk_native"
                assert values["initial_mass_kg"] == INITIAL and values["unusable_residual_kg"] == reserve
            result.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return result


def native_records(browser, url):
    mass = "propulsion.fuel_tank.propellant_mass_kg"
    base, = capture(browser, url, 0, native=True)
    for reserve in (.09947, INITIAL):
        trial, = capture(browser, url, reserve, native=True)
        assert abs(trial[2.][mass] - reserve) < 1e-10 and trial[2.][USABLE] < 1e-10
        assert all(row[mass] >= reserve - 1e-10 and row[REQUEST] == .001 for row in trial.values())
        assert base[2.][mass] < reserve and base[2.][MASS_RATE] == -.001 and trial[2.][MASS_RATE] == 0
        if reserve < INITIAL:
            assert trial[.5][MASS_RATE] == -.001
            assert abs(trial[.55][MASS_RATE] + .0006) < 1e-10 and trial[.6][MASS_RATE] == 0
        else:
            assert all(row[MASS_RATE] == 0 for row in trial.values())
        yield from ((MODELS[0], reserve, t, key, base[t][key], row[key], "basilisk_native")
                    for t, row in trial.items() for key in (mass, USABLE, MASS_RATE, REQUEST))
        print(MODELS[0], "Basilisk 原生", reserve, f"final mass {trial[2.][mass]:.7f} kg", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8213) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        results = {reserve: capture(browser, url, reserve) for reserve in RESERVES}
        records = list(native_records(browser, url))
        browser.close()
    for level, model in enumerate(MODELS):
        mass = "propulsion.fuel_mass_kg" if level else "propulsion.fuel_tank.propellant_mass_kg"
        fields = (mass, USABLE, PRESSURE, *(THRUST if level else ()))
        factor = "propulsion.thrust_factor" if level == 1 else "propulsion.max_thrust_factor"
        if level:
            fields += (factor,)
        if level == 2:
            fields += ("propulsion.burn_active", "propulsion.electrical_power_w")
        base = results[0.][level]
        for reserve in RESERVES[1:]:
            trial = results[reserve][level]
            assert abs(trial[2.][mass] - reserve) < 1e-10, (model, trial[2.][mass])
            assert all(row[mass] >= reserve - 1e-10 for row in trial.values())
            assert base[2.][mass] < reserve and trial[2.][PRESSURE] > base[2.][PRESSURE]
            assert trial[2.][USABLE] < 1e-10
            if level:
                assert base[1.][THRUST[0]] > 0. and base[1.][THRUST[1]] > 0.
                assert all(row[key] == 0. for t, row in trial.items() for key in THRUST
                           if t >= 1. or reserve == INITIAL)
                assert trial[1.][factor] == 0.
                if reserve < INITIAL:
                    assert trial[.4][THRUST[0]] > 0. and trial[.4][THRUST[1]] > 0.
                if level == 2:
                    assert trial[1.]["propulsion.burn_active"] == 1
                    assert trial[1.]["propulsion.electrical_power_w"] == 0.
            records.extend((model, reserve, t, key, base[t][key], row[key],
                            "installed" if level else "project_reference")
                           for t, row in trial.items() for key in fields)
            print(model, reserve, f"final mass {trial[2.][mass]:.7f} kg", flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "reserve_kg", "time_s", "field", "baseline", "trial", "backend"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
