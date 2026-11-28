# 用途：Exercise charging and discharging limits from the actual configuration pages.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Exercise charging and discharging limits from the actual configuration pages."""
import argparse
import csv
from math import isclose
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change
from verify_replay_curve_pairs import run

MODELS = (
    ("/eps/battery", "component.battery.v1", "eps.battery.storage_wh", "eps.battery.net_power_w"),
    ("/eps", "subsystem.eps.unified_native.v1", "eps.battery_storage_j", "eps.net_power_w"),
    ("", "whole_spacecraft.unified_native.v1", "eps.battery_energy_j", "eps.net_power_w"),
)
TERMINAL = "eps.battery.terminal_power_w"
REJECTED = "eps.battery.rejected_charge_w"
UNSERVED = "eps.battery.unserved_demand_w"


def edit_single(page, key, value):
    field = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
    for tab in page.locator("#physicalFields .part-tabs button").all():
        if field.is_visible():
            break
        tab.click()
    change(page, key, value)


def capture(browser, url, charge, limit, *, native=False):
    archives = []
    key = "max_charge_power_w" if charge else "max_discharge_power_w"
    with browser.new_page() as page:
        if not native:
            page.goto(url + "#model/eps/solar_panel")
            page.locator("#objectCreate:enabled").wait_for()
            edit_single(page, "max_power_w", 3417.5 if charge else 1.367)
        for level, (route, model, _, _) in enumerate(MODELS[:1] if native else MODELS):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if level == 0:
                if native:
                    edit_single(page, "physics_backend", "basilisk_native")
                    expect(page.locator('#physicalFields [name="parameters.values.physics_backend"]').first).to_have_value('"basilisk_native"')
                    page.locator("#objectCreate:enabled").wait_for()
                else:
                    edit_single(page, "charge_efficiency", .95)
                    edit_single(page, "discharge_efficiency", .93)
                requested_power = 60 if charge else -60
                edit_single(page, "power_profile_w", requested_power if native else [requested_power])
                if limit is not None:
                    edit_single(page, key, limit)
            elif level == 1:
                page.locator("#editModelParameters").click()
                picker = page.get_by_label("参数类别")
                picker.select_option("太阳电池阵")
                page.locator('[name="parameters.values.use_simple_solar_panel"]').select_option("false")
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for name, value in (("duration_s", 8), ("step_s", 1), ("sample_s", 1)):
                field = page.locator(f'[name="simulation.{name}"]')
                if field.count():
                    field.fill(str(value))
            with page.expect_response("**/tasks/parse", timeout=12000) as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            assert form["capability_id"] == model
            assert values.get(("battery_" if level else "") + key) == limit, (model, values)
            if native:
                assert values["physics_backend"] == "basilisk_native"
            archives.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return archives


def native_records(browser, url, charge):
    _, model, stored, net = MODELS[0]
    base, = capture(browser, url, charge, None, native=True)
    trial, = capture(browser, url, charge, 8, native=True)
    applied = "eps.battery.applied_power_w"
    expected = 8 if charge else -8
    assert base[8.][net] == trial[8.][net] == (60 if charge else -60)
    assert trial[8.][applied] == expected
    assert isclose(base[8.][TERMINAL], base[8.][net], abs_tol=1e-8)
    assert isclose(trial[8.][TERMINAL], expected, abs_tol=1e-8)
    assert isclose(trial[8.][REJECTED if charge else UNSERVED], 52, abs_tol=1e-8)
    assert isclose((trial[8.][stored] - trial[0.][stored]) * 3600, expected * 8, abs_tol=1e-6)
    case = "native_charge" if charge else "native_discharge"
    print(model, case, base[8.][TERMINAL], trial[8.][TERMINAL], flush=True)
    return [(model, case, time, field, base[time][field], row[field])
            for time, row in trial.items() for field in (net, applied, TERMINAL, REJECTED, UNSERVED, stored)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    records = []
    with local_server(8219) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for charge in (True, False):
            baseline = capture(browser, url, charge, None)
            capped = capture(browser, url, charge, 8)
            for level, (_, model, stored, net) in enumerate(MODELS):
                base, trial = baseline[level], capped[level]
                expected_terminal = 8 if charge else -8
                assert abs(base[8.][TERMINAL]) > 8, (model, charge, base[8.][net])
                assert isclose(trial[8.][TERMINAL], expected_terminal, abs_tol=1e-8)
                assert isclose(trial[8.][net], base[8.][net], abs_tol=1e-8)
                assert isclose(trial[8.][REJECTED if charge else UNSERVED],
                               abs(trial[8.][net]) - 8, abs_tol=1e-8)
                joules_per_unit = 1 if level else 3600
                delta_j = (trial[8.][stored] - trial[1.][stored]) * joules_per_unit
                assert isclose(delta_j, 7 * (8 * .95 if charge else -8 / .93), abs_tol=1e-6)
                assert abs(trial[8.][stored] - trial[1.][stored]) < abs(base[8.][stored] - base[1.][stored])
                mode = "charge" if charge else "discharge"
                for t, row in trial.items():
                    records.extend((model, mode, t, field, base[t][field], row[field])
                                   for field in (net, TERMINAL, REJECTED, UNSERVED, stored))
                print(model, mode, base[8.][TERMINAL], trial[8.][TERMINAL], delta_j, flush=True)
            records.extend(native_records(browser, url, charge))
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
