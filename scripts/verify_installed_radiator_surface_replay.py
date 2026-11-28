# 用途：Verify installed radiator controls using actual workbench configuration.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify installed radiator controls using actual workbench configuration."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change
from verify_replay_curve_pairs import run

MODELS = ("component.radiator.v1", "subsystem.thermal.basic_lumped.v1",
          "whole_spacecraft.unified_native.v1")
FACE = "thermal.radiator.surface_temperature_k"
NET = "thermal.radiator.net_heat_rejection_w"
EARTH = "thermal.radiator.earth_view_factor"
SPACE = "thermal.radiator.space_view_factor"
TOWARDS = [-.8, 0., .6]
AWAY = [.8, 0., -.6]
CASES = {
    "baseline": (TOWARDS, 1., 1., 2.),
    "normal": (AWAY, 1., 1., 2.),
    "earth_view": (TOWARDS, .25, 1., 2.),
    "space_view": (AWAY, 1., .25, 2.),
    "contact": (TOWARDS, 1., 1., .2),
}


def capture(browser, url, values):
    settings = dict(zip(("normal_b", "earth_view_factor", "space_view_factor", "contact_conductance_w_k"),
                        values, strict=True))
    result = []
    with browser.new_page() as page:
        for level, (model, route) in enumerate(zip(MODELS, ("/thermal/radiator", "/thermal", ""), strict=True)):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                tabs = page.locator("#physicalFields .part-tabs").get_by_role("button")
                for key, value in settings.items():
                    target = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
                    for tab in tabs.all():
                        if target.is_visible():
                            break
                        tab.click()
                    change(page, key, value)
            page.locator("#objectCreate").click()
            for key, val in (("duration_s", 4), ("sample_s", .5), ("step_s", .5)):
                locator = page.locator(f'[name="simulation.{key}"]')
                if locator.count():
                    locator.fill(str(val))
            with page.expect_response("**/tasks/parse") as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            prefix = "radiator_" if level else ""
            for key, value in settings.items():
                assert form["parameters"]["values"][prefix + key] == value
            result.append(run(model, form["parameters"]["values"], form["simulation"]))
            page.locator("#dismissObject").click()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8216) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        archives = {case: capture(browser, url, values) for case, values in CASES.items()}
        browser.close()
    records = []
    for level, model in enumerate(MODELS):
        temp = ("thermal.radiator.node_temp_k", "thermal.node.bus_temp_c", "thermal.payload_temp_k")[level]
        for case in CASES:
            if case == "baseline":
                continue
            trial = archives[case][level]
            ref = archives["normal" if case == "space_view" else "baseline"][level]
            start, actual = ref[1.], trial[1.]
            assert abs(actual[NET] - start[NET]) > .05, (model, case, actual[NET], start[NET])
            if case == "normal":
                assert start[EARTH] > actual[EARTH] + .1
            elif case == "earth_view":
                assert abs(actual[EARTH] - .25 * start[EARTH]) < 1e-6
            elif case == "space_view":
                assert abs(actual[SPACE] - .25 * start[SPACE]) < 1e-6
            elif case == "contact":
                assert abs(actual[NET]) < abs(start[NET])
                assert abs(actual[FACE] - start[FACE]) > .1
            for t, row in trial.items():
                node_k = row[temp] + (273.15 if level == 1 else 0.)
                assert abs(row[NET] - CASES[case][-1] * (node_k - row[FACE])) < 1e-7
                records.extend((model, case, t, key, ref[t][key], row[key])
                               for key in (FACE, NET, EARTH, SPACE, temp))
            if level and case == "contact":
                assert abs(trial[4.][temp] - ref[4.][temp]) > 1e-4
            print(model, case, f"{start[NET]:.3f} -> {actual[NET]:.3f} W", flush=True)
    whole = archives["baseline"][2]
    assert abs(whole[4.][EARTH] - whole[1.][EARTH]) > 1e-5
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
