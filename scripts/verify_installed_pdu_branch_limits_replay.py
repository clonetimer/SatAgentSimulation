# 用途：Verify PDU limits against archived battery and thermal responses.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify PDU limits against archived battery and thermal responses."""
import argparse
import csv
from math import isclose
from pathlib import Path

from playwright.sync_api import sync_playwright

from components.pdu.branch_limits import BRANCH_NAMES
from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run

MODELS = (
    ("/eps/pdu", "component.pdu.v1", "eps.pdu.delivered_power_w", None),
    ("/eps", "subsystem.eps.unified_native.v1", "eps.net_power_w", "eps.battery_storage_j"),
    ("", "whole_spacecraft.unified_native.v1", "eps.net_power_w", "eps.battery_energy_j"),
)
BRANCH_LABELS = dict(bus="平台", adcs="姿控", payload="载荷", comm="通信", heater="加热器")
LOADS = dict(bus=18., adcs=12., payload=38., comm=16., heater=12.)


def named_control(page, key):
    field = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
    for tab in page.locator("#physicalFields .part-tabs button").all():
        if field.is_visible():
            break
        tab.click()
    return field


def fill_branch_table(page, title, values):
    table = page.get_by_role("group", name=title, exact=True)
    for tab in page.locator("#physicalFields .part-tabs button").all():
        if table.is_visible():
            break
        tab.click()
    for branch, value in values.items():
        table.get_by_label(BRANCH_LABELS[branch], exact=True).fill(str(value))


def capture(browser, url, limited):
    limits = {branch: 2. if branch == limited else 1000. for branch in BRANCH_NAMES}
    archives = []
    with browser.new_page() as page:
        page.goto(url + "#model/thermal/heater")
        page.locator("#objectCreate:enabled").wait_for()
        named_control(page, "setpoint_k").fill("304")
        for level, (route, model, _, _) in enumerate(MODELS):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if level == 0:
                named_control(page, "bus_max_w").fill("200")
                fill_branch_table(page, "支路功率（W）", LOADS)
                fill_branch_table(page, "支路功率上限（W）", limits)
            else:
                page.locator("#editModelParameters").click()
                if level == 2:
                    for key, value in (
                        ("mission_mode", "observation"), ("mission_downlink_request", "on_request"),
                        ("link_pointing_loss_enabled", False), ("comm_max_pointing_error_deg", 180),
                        ("inclination_deg", 0),
                    ):
                        open_group(page, key)
                        change(page, key, value)
                else:
                    page.get_by_label("参数类别").select_option("配电控制")
                    table = page.get_by_role("group", name="支路功率上限（W）", exact=True)
                    if limited:
                        assert table.get_by_label(BRANCH_LABELS[limited], exact=True).get_attribute("placeholder") == "沿用单机 2 W"
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for name, number in (("duration_s", 10), ("step_s", 1), ("sample_s", 1)):
                field = page.locator(f'[name="simulation.{name}"]')
                if field.count():
                    field.fill(str(number))
            with page.expect_response("**/tasks/parse", timeout=15000) as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            assert values[("pdu_" if level else "") + "branch_power_limits_w"] == limits
            assert form["capability_id"] == model
            archives.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return archives


def verify(base, trial, level, case, total, stored):
    controlled = f"eps.pdu.{case}"
    requested, delivered, limited = (controlled + f"_{name}_power_w" for name in ("requested", "delivered", "limited"))
    neighbors = [f"eps.pdu.{branch}_delivered_power_w" for branch in BRANCH_NAMES if branch != case]
    peak = max(trial, key=lambda t: trial[t][limited])
    assert trial[peak][limited] > 0., (case, trial[peak][requested])
    assert isclose(trial[peak][delivered], 2.)
    for t, row in trial.items():
        assert isclose(row[requested], base[t][requested], abs_tol=1e-7), (case, level, t)
        assert all(isclose(row[field], base[t][field], abs_tol=1e-7) for field in neighbors), (case, level, t)
        total_difference = (row[total] - base[t][total]) if level else (base[t][total] - row[total])
        assert isclose(total_difference, row[limited], abs_tol=1e-7), (case, level, t, total_difference, row[limited])
    fields = [requested, delivered, limited, total, *neighbors]
    if stored:
        assert trial[10.][stored] > base[10.][stored]
        fields.append(stored)
    if level == 2 and case == "heater":
        field = "thermal.heater.delivered_heat_w"
        assert isclose(trial[10.][field], 1.9, abs_tol=1e-7)
        assert base[10.][field] > trial[10.][field]
        fields.append(field)
    return fields, peak


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", required=True, type=Path)
    args = parser.parse_args()
    records = []
    with local_server(8221) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        baseline = capture(browser, url, None)
        for case in BRANCH_NAMES:
            trial = capture(browser, url, case)
            for level, (_, model, total, stored) in enumerate(MODELS):
                fields, peak = verify(baseline[level], trial[level], level, case, total, stored)
                records.extend((model, case, t, field, baseline[level][t][field], row[field])
                               for t, row in trial[level].items() for field in fields)
                print(model, case, peak, trial[level][peak][f"eps.pdu.{case}_limited_power_w"], flush=True)
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "limited_branch", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
