# 用途：Compare independently changed PDU recovery settings across workbench levels.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare independently changed PDU recovery settings across workbench levels."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_pdu_branch_limits_replay import (
    BRANCH_LABELS, LOADS, MODELS, fill_branch_table, named_control,
)
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run


BRANCHES = ("payload", "comm")
CASES = {
    "all_initially_on": ((), BRANCHES, 2),
    "both_initially_off": (BRANCHES, BRANCHES, 2),
    "comm_initially_off": (("comm",), BRANCHES, 2),
    "comm_first": (BRANCHES, BRANCHES[::-1], 2),
    "longer_delay": (BRANCHES, BRANCHES, 3),
}
EXPECTED = {
    "all_initially_on": (0, 0), "both_initially_off": (2, 4),
    "comm_initially_off": (0, 2), "comm_first": (4, 2), "longer_delay": (3, 6),
}


def capture(browser, url, initially_off, order, delay):
    results = {}
    with browser.new_page() as page:
        page.goto(url + "#model/eps/battery")
        page.locator("#objectCreate:enabled").wait_for()
        named_control(page, "initial_soc").fill("0.85")
        for level, (route, model, _, _) in enumerate(MODELS):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                named_control(page, "bus_max_w").fill("200")
                fill_branch_table(page, "支路功率（W）", LOADS)
                # High limits enable installed branch power recording without
                # constraining any of the requested loads in this fixture.
                fill_branch_table(page, "支路功率上限（W）", dict.fromkeys(LOADS, 1000))
                # Bring the recovery inputs into view via their single-unit tab.
                named_control(page, "pdu_restore_delay_s").fill(str(delay))
                initial = page.get_by_role("group", name="初始断开的支路", exact=True)
                for branch in initially_off:
                    initial.get_by_label(BRANCH_LABELS[branch], exact=True).check()
                priority = page.get_by_role("group", name="支路恢复顺序", exact=True)
                for index, branch in enumerate(order, 1):
                    priority.get_by_label(f"第 {index} 位", exact=True).select_option(branch)
            elif level == 2:
                page.locator("#editModelParameters").click()
                for key, value in {
                    "mission_mode": "observation", "mission_payload_request": "on_request",
                    "mission_downlink_request": "on_request", "comm_max_pointing_error_deg": 180,
                    "link_pointing_loss_enabled": False, "inclination_deg": 0,
                }.items():
                    open_group(page, key)
                    change(page, key, value)
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for key, value in (("duration_s", 8), ("sample_s", 1), ("step_s", 1)):
                field = page.locator(f'[name="simulation.{key}"]')
                if field.count():
                    field.fill(str(value))
            with page.expect_response("**/tasks/parse", timeout=15000) as parsed:
                page.locator("#checkObject").click()
            body = parsed.value.json()
            assert body["ok"], body.get("result", {}).get("validation") or body.get("detail")
            form = parsed.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            assert form["capability_id"] == model
            assert set(values.get("pdu_initial_off_branches", ())) == set(initially_off)
            assert tuple(values["pdu_restore_order"][:2]) == order
            assert values["pdu_restore_delay_s"] == delay
            if level:
                assert values["initial_soc"] == .85
            results[model] = run(model, values, form["simulation"])
            page.locator("#dismissObject").click()
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8240) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        runs = {case: capture(browser, url, *settings) for case, settings in CASES.items()}
        browser.close()
    records = []
    for case, models in runs.items():
        comparison = "all_initially_on" if case == "both_initially_off" else "both_initially_off"
        if case == "all_initially_on":
            comparison = case
        for model, rows in models.items():
            base = runs[comparison][model]
            for branch, expected_time in zip(BRANCHES, EXPECTED[case], strict=True):
                enabled = f"eps.pdu.{branch}_enabled"
                power = f"eps.pdu.{branch}_delivered_power_w"
                assert any(row[power] > 0 for time, row in rows.items() if time >= expected_time), (model, case, branch)
                for time, row in rows.items():
                    assert row[enabled] == int(time >= expected_time), (model, case, branch, time)
                    if time < expected_time:
                        assert row[power] == 0, (model, case, branch, time)
                    records.extend((case, model, time, branch, signal, base[time][signal], row[signal])
                                   for signal in (enabled, power))
            print(model, case, EXPECTED[case], flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("case", "capability", "time_s", "branch", "signal", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
