# 用途：Verify a component power profile on a real branch and in the battery balance.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify a component power profile on a real branch and in the battery balance."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change
from verify_replay_curve_pairs import run

MODELS = ("component.power_sink.v1", "subsystem.eps.unified_native.v1", "whole_spacecraft.unified_native.v1")
DEMAND = "eps.power_sink.demand_w"
NET = "eps.net_power_w"
CASES = {
    "baseline": (7., 30., 0., "bus"),
    "mode_power": (12., 30., 0., "bus"),
    "startup_duration": (7., 30., 1.25, "bus"),
    "startup_power": (7., 45., 1.25, "bus"),
    "switched_branch": (7., 30., 1.25, "payload"),
}


def capture(browser, url, settings):
    standby, startup, duration, branch = settings
    result = []
    with browser.new_page() as page:
        for level, (model, route) in enumerate(zip(MODELS, ("/eps/power_sink", "/eps", ""), strict=True)):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                tab = page.locator("#physicalFields .part-tabs").get_by_role("button", name="单机设置")
                if tab.count():
                    tab.click()
                page.locator('[name="parameters.values.mode"]').first.fill("standby")
                change(page, "startup_power_w", startup)
                change(page, "startup_duration_s", duration)
                table = page.get_by_role("group", name="各模式功率（W）")
                table.get_by_label("待机", exact=True).fill(str(standby))
                table.get_by_label("观测", exact=True).fill("14")
            else:
                page.locator("#editModelParameters").click()
                picker = page.get_by_label("参数类别")
                picker.select_option("功率负载接入")
                if level == 1:
                    change(page, "power_sink_branch", branch)
                    change(page, "power_sink_mode", "standby")
                else:
                    picker.select_option("整星任务模式")
                    change(page, "mission_mode", "standby")
                    picker.select_option("任务时间线")
                    page.get_by_role("button", name="添加模式切换").click()
                    entry = page.get_by_role("group", name="切换 1")
                    entry.get_by_label("开始时间（s）").fill("2")
                    entry.get_by_label("任务模式").select_option("1")
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for key, val in (("duration_s", 4), ("sample_s", .5), ("step_s", .5)):
                page.locator(f'[name="simulation.{key}"]').fill(str(val))
            with page.expect_response("**/tasks/parse") as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            prefix = "power_sink_" if level else ""
            assert values[prefix + "mode_power_w"] == {"standby": standby, "observation": 14}
            assert values[prefix + "startup_power_w"] == startup
            assert values[prefix + "startup_duration_s"] == duration
            if level:
                assert values["power_sink_branch"] == branch
            result.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8214) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        cases = {case: capture(browser, url, inputs) for case, inputs in CASES.items()}
        browser.close()
    records = []
    for level, model in enumerate(MODELS):
        baseline = cases["baseline"][level]
        assert baseline[.5][DEMAND] == 7., (model, baseline[.5][DEMAND])
        assert baseline[3.][DEMAND] == (14. if level == 2 else 7.), (model, baseline[3.][DEMAND])
        for case, archives in cases.items():
            if case == "baseline" or (case == "switched_branch" and not level):
                continue
            trial = archives[level]
            reference = cases["startup_duration"][level] if case in ("startup_power", "switched_branch") else baseline
            if case == "mode_power":
                assert trial[.5][DEMAND] == 12.
                if level == 2:
                    assert trial[3.][DEMAND] == 14.
            elif case == "startup_duration":
                assert [trial[t][DEMAND] for t in (.5, 1., 1.5)] == [30., 30., 18.5]
            elif case == "startup_power":
                assert [trial[t][DEMAND] for t in (.5, 1., 1.5)] == [45., 45., 26.]
            elif level == 2:
                assert trial[.5][DEMAND] == 0. and trial[.5]["eps.pdu.payload_enabled"] == 0
                assert trial[2.][DEMAND] == 30. and trial[2.]["eps.pdu.payload_enabled"] == 1
                assert trial[4.][DEMAND] == 14.
            if level:
                # These short comparisons preserve all other loads and generation.
                for t, row in trial.items():
                    delta = row[DEMAND] - reference[t][DEMAND]
                    assert abs(row[NET] - reference[t][NET] + delta) < 1e-6, (model, case, t)
                energy = "eps.battery_storage_j" if level == 1 else "eps.battery_energy_j"
                if case != "switched_branch":
                    assert trial[4.][energy] < reference[4.][energy]
            fields = (DEMAND, NET, energy) if level else (DEMAND,)
            records.extend((model, case, t, field, reference[t][field], row[field])
                           for t, row in trial.items() for field in fields)
            print(model, case, f"0.5 s: {reference[.5][DEMAND]} -> {trial[.5][DEMAND]} W", flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
