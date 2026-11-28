# 用途：Verify heater wiring and thermal conversion from the actual workbench.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify heater wiring and thermal conversion from the actual workbench."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change
from verify_replay_curve_pairs import run

MODELS = ("component.heater.v1", "subsystem.thermal.basic_lumped.v1",
          "whole_spacecraft.unified_native.v1")
POWER = "thermal.heater.power_w"
HEAT = "thermal.heater.delivered_heat_w"
SENSOR = "thermal.heater.node_temp_k"
STATE = "thermal.heater.heater_on"
CASES = ("baseline", "initial_off", "efficiency", "sensor", "target")


def capture(browser, url, case):
    result = []
    efficiency = .5 if case == "efficiency" else 1.
    initial_on = case != "initial_off"
    with browser.new_page() as page:
        for level, (model, route) in enumerate(zip(MODELS, ("/thermal/heater", "/thermal", ""), strict=True)):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                tabs = page.locator("#physicalFields .part-tabs").get_by_role("button")
                for key, val in (("setpoint_k", 292.2), ("node_temp_k", 291.15), ("hysteresis_k", .5),
                                 ("max_power_w", 25), ("initial_heater_on", initial_on),
                                 ("thermal_efficiency", efficiency)):
                    locator = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
                    for tab in tabs.all():
                        if locator.is_visible():
                            break
                        tab.click()
                    change(page, key, val)
            else:
                page.locator("#editModelParameters").click()
                page.get_by_label("参数类别").select_option("加热器接线")
                sensor = ("bus" if level == 1 else "electronics") if case == "sensor" else "battery"
                target = ("bus" if level == 1 else "structure") if case == "target" else "battery"
                change(page, "heater_sensor_node", sensor)
                change(page, "heater_target_node", target)
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for key, val in (("duration_s", 4), ("sample_s", .5), ("step_s", .5)):
                locator = page.locator(f'[name="simulation.{key}"]')
                if locator.count():
                    locator.fill(str(val))
            with page.expect_response("**/tasks/parse") as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            if level:
                assert values["heater_sensor_node"] == sensor and values["heater_target_node"] == target
                assert values["heater_initial_on"] is initial_on
                assert values["heater_thermal_efficiency"] == efficiency
                assert values["heater_deadband_k"] == .5
            result.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8215) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        cases = {case: capture(browser, url, case) for case in CASES}
        browser.close()
    records = []
    for level, model in enumerate(MODELS):
        base = cases["baseline"][level]
        battery = "thermal.battery_temp_k" if level == 2 else "thermal.node.battery_temp_c"
        alternate = "thermal.structure_temp_k" if level == 2 else "thermal.node.bus_temp_c"
        assert base[0.][STATE] and base[.5][POWER] == 25.
        for case in CASES[1:]:
            if not level and case in ("sensor", "target"):
                continue
            trial = cases[case][level]
            if case == "initial_off":
                assert not trial[0.][STATE] and trial[0.][HEAT] == 0.
            elif case == "efficiency":
                assert trial[.5][POWER] == base[.5][POWER] == 25.
                assert trial[.5][HEAT] == 12.5 and base[.5][HEAT] == 25.
                if level:
                    assert trial[4.][battery] < base[4.][battery] - .002
            elif case == "sensor":
                assert trial[.5][SENSOR] > base[.5][SENSOR] + 1.
                assert trial[.5][POWER] == 0. and base[.5][POWER] == 25.
            elif case == "target":
                assert all(row[HEAT] == base[t][HEAT] for t, row in trial.items())
                assert trial[4.][alternate] > base[4.][alternate] + .002
                assert trial[4.][battery] < base[4.][battery] - .002
            fields = (STATE, SENSOR, POWER, HEAT, *((battery, alternate) if level else ()))
            records.extend((model, case, t, field, base[t][field], row[field])
                           for t, row in trial.items() for field in fields)
            print(model, case, "verified", flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
