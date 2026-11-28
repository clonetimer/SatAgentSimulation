# 用途：Exercise heat routing and bidirectional heat links using edited workbench forms.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Exercise heat routing and bidirectional heat links using edited workbench forms."""
import argparse
import csv
from math import isclose
from pathlib import Path

from playwright.sync_api import sync_playwright

from subsystems.thermal.installed_routing import WHOLE_NODES, CONDUCTION_KEY
from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run

MODES = (("/thermal", "subsystem.thermal.basic_lumped.v1"), ("", "whole_spacecraft.unified_native.v1"))
FOCUSED_TRIALS = {
    "thermal_internal_heat_node": "battery",
    "thermal_battery_heat_node": "bus",
    "thermal_conductance_bus_battery_w_k": 4.,
}
WHOLE_TRIALS = {
    "thermal_payload_heat_node": "electronics",
    "thermal_bus_heat_node": "structure",
    "thermal_comm_heat_node": "structure",
    "thermal_adcs_heat_node": "structure",
    "thermal_propulsion_heat_node": "structure",
    "replace_existing_link": {"electronics:payload": 4.},
    "disconnect_existing_link": {"electronics:payload": 0.},
    "add_new_link": {"battery:payload": 6.},
}


def capture(browser, url, whole, trial=None):
    route, model = MODES[whole]
    with browser.new_page() as page:
        page.goto(url + "#model" + route)
        page.locator("#objectCreate:enabled").wait_for()
        page.locator("#editModelParameters").click()
        picker = page.get_by_label("参数类别")
        fixture = ({
            "mission_mode": "observation", "mission_downlink_request": "on_request",
            "link_pointing_loss_enabled": False, "comm_max_pointing_error_deg": 180, "inclination_deg": 0,
            "propulsion_enabled": True,
        } if whole else {})
        for key, value in fixture.items():
            open_group(page, key)
            change(page, key, value)
        if whole:
            picker.select_option("点火计划")
            page.get_by_role("button", name="添加点火").click()
            pulse = page.get_by_role("group", name="点火 1", exact=True)
            pulse.get_by_label("开始时间（s）").fill("4")
            pulse.get_by_label("1 号时长（s）").fill("5")
            pulse.get_by_label("2 号时长（s）").fill("5")
        picker.select_option("热网络连接")
        if trial:
            key, value = trial
            if isinstance(value, dict):
                for pair, conductance in value.items():
                    first, second = pair.split(":")
                    page.locator('[name="thermal-link-from"]').select_option(first)
                    page.locator('[name="thermal-link-to"]').select_option(second)
                    page.locator('[name="thermal-link-conductance"]').fill(str(conductance))
                key = CONDUCTION_KEY
            else:
                change(page, key, value)
        page.locator("#closePhysics").click()
        page.locator("#objectCreate").click()
        for name, number in (("duration_s", 20), ("step_s", 1), ("sample_s", 1)):
            field = page.locator(f'[name="simulation.{name}"]')
            if field.count():
                field.fill(str(number))
        with page.expect_response("**/tasks/parse") as response:
            page.locator("#checkObject").click()
        assert response.value.json()["ok"], response.value.json()
        form = response.value.request.post_data_json["form_data"]
        assert form["capability_id"] == model
        values = form["parameters"]["values"]
        if trial:
            assert values[key] == value, (key, values.get(key))
        else:
            assert CONDUCTION_KEY not in values
        return run(model, values, form["simulation"])


def heat_field(node):
    return f"thermal.node_heat_input_{node}_w"


def verify_focused(base, trial, case):
    bus_temp, battery_temp = "thermal.node.bus_temp_c", "thermal.node.battery_temp_c"
    bus_heat, battery_heat = heat_field("bus"), heat_field("battery")
    conduction = "thermal.coupling.bus_battery_heat_w"
    if case == "thermal_internal_heat_node":
        assert trial[20.][battery_heat] - base[20.][battery_heat] == 28
        assert base[20.][bus_heat] - trial[20.][bus_heat] == 28
        assert trial[20.][battery_temp] > base[20.][battery_temp]
    elif case == "thermal_battery_heat_node":
        assert trial[20.][bus_heat] - base[20.][bus_heat] == 3
        assert base[20.][battery_heat] - trial[20.][battery_heat] == 3
        assert trial[20.][bus_temp] > base[20.][bus_temp]
    else:
        assert isclose(trial[0.][conduction], 8.) and isclose(base[0.][conduction], .9)
        assert trial[20.][battery_temp] > base[20.][battery_temp]
    return (bus_temp, battery_temp, bus_heat, battery_heat, conduction)


def verify_whole(base, trial, key, value):
    all_heat = [heat_field(node) for node in WHOLE_NODES]
    assert all(isclose(sum(row[f] for f in all_heat), sum(base[t][f] for f in all_heat), abs_tol=1e-6)
               for t, row in trial.items()), key
    if isinstance(value, dict):
        first, second = next(iter(value)).split(":")
        flows = [f"thermal.node_conduction_net_{node}_w" for node in WHOLE_NODES]
        observed_flow = f"thermal.node_conduction_net_{first}_w"
        assert all(isclose(sum(row[f] for f in flows), 0., abs_tol=1e-8) for row in trial.values())
        assert any(abs(row[observed_flow] - base[t][observed_flow]) > .02 for t, row in trial.items()), key
        return [*(f"thermal.{n}_temp_k" for n in (first, second)), *flows]
    origin = key.split("_")[1]
    target = heat_field(value)
    peak_time = max(trial, key=lambda t: trial[t][target] - base[t][target])
    gain = trial[peak_time][target] - base[peak_time][target]
    assert gain > 1e-6 and trial[20.][f"thermal.{value}_temp_k"] > base[20.][f"thermal.{value}_temp_k"], (key, gain)
    if origin != "bus":
        before = heat_field(origin)
        assert isclose(base[peak_time][before] - trial[peak_time][before], gain, abs_tol=1e-6), key
    print(key, peak_time, gain, flush=True)
    return [f"thermal.{value}_temp_k", *all_heat]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    records = []
    with local_server(8220) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for whole, trials in enumerate((FOCUSED_TRIALS, WHOLE_TRIALS)):
            base = capture(browser, url, whole)
            for case, value in trials.items():
                trial = capture(browser, url, whole, (case, value))
                fields = verify_whole(base, trial, case, value) if whole else verify_focused(base, trial, case)
                records.extend((MODES[whole][1], case, t, field, base[t][field], row[field])
                               for t, row in trial.items() for field in fields)
                print(MODES[whole][1], case, "verified", flush=True)
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
