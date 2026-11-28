# 用途：Compare full-partition handling and downlinked data origin from workbench forms.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare full-partition handling and downlinked data origin from workbench forms."""
import argparse
import csv
from math import isclose
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run

MODELS = (
    ("/comm_data/onboard_storage", "component.onboard_storage.v1"),
    ("/comm_data", "subsystem.comm_data.unified_native.v1"),
    ("", "whole_spacecraft.unified_native.v1"),
)
PARTITIONS = [[1000000, 1000000, 500000, 120000], [2000000, 0, 0, 0]]
FIRST = "comm.storage.partition_1."
SECOND = "comm.storage.partition_2."
FIELDS = [FIRST + k for k in ("stored_bits", "read_bits", "rejected_bits", "overwritten_bits",
                              "initial_downlinked_bits", "initial_remaining_bits")]


def capture(browser, url, policy, queued, *, partitions=PARTITIONS):
    runs = {}
    with browser.new_page() as page:
        for level, (route, model) in enumerate(MODELS):
            if queued and not level:
                # Configure the same component values for inheritance in both installed models.
                execute = False
            else:
                execute = True
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                selector = page.locator('[name="storage-partition-count"]')
                tabs = page.locator("#physicalFields .part-tabs button")
                for tab in tabs.all():
                    if selector.is_visible():
                        break
                    tab.click()
                selector.select_option("2")
                for index, row in enumerate(partitions, 1):
                    for col, value in enumerate(row):
                        page.locator(f'[name="storage-partition-{index}-{col}"]').fill(str(value))
                policy_field = page.locator('[name="parameters.values.full_disk_policy"]').first
                for tab in tabs.all():
                    if policy_field.is_visible():
                        break
                    tab.click()
                change(page, "full_disk_policy", policy)
            else:
                page.locator("#editModelParameters").click()
                picker = page.get_by_label("参数类别")
                fixture = {"rf_min_elevation_deg": 5, "rf_max_range_m": 680_000, "rf_transmitter_startup_delay_s": 4}
                if level == 2:
                    fixture.update(mission_payload_request="on_request", mission_downlink_request="on_request",
                                   comm_max_pointing_error_deg=180, inclination_deg=0, link_pointing_loss_enabled=False)
                for key, value in fixture.items():
                    open_group(page, key)
                    change(page, key, value)
                picker.select_option("星上存储")
                displayed = page.locator('[name="parameters.values.storage_full_disk_policy"] option[value=""]')
                assert "沿用单机" in displayed.text_content()
                if queued:
                    picker.select_option("下传队列")
                    page.locator('[name="installed-queue-count"]').select_option("2")
                    page.locator('[name="installed-queue-2-2"]').fill("0")
                page.locator("#closePhysics").click()
            if not execute:
                continue
            page.locator("#objectCreate").click()
            for name, number in (("duration_s", 12), ("step_s", 1), ("sample_s", 1)):
                field = page.locator(f'[name="simulation.{name}"]')
                if field.count():
                    field.fill(str(number))
            with page.expect_response("**/tasks/parse", timeout=15000) as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            assert values["storage_partitions"] == partitions
            assert values["storage_full_disk_policy" if level else "full_disk_policy"] == policy
            runs[model] = run(model, values, form["simulation"])
            page.locator("#dismissObject").click()
    return runs


def compare(model, baseline, trial, queued):
    ref, changed = baseline[12.], trial[12.]
    assert ref[FIRST + "rejected_bits"] > 0 and ref[FIRST + "overwritten_bits"] == 0.
    assert changed[FIRST + "overwritten_bits"] > 0.
    assert ref[FIRST + "stored_bits"] == changed[FIRST + "stored_bits"] == PARTITIONS[0][0]
    assert ref[FIRST + "initial_downlinked_bits"] > changed[FIRST + "initial_downlinked_bits"]
    assert isclose(ref[FIRST + "read_bits"], changed[FIRST + "read_bits"], abs_tol=1e-6)
    assert all(before[SECOND + "stored_bits"] == trial[t][SECOND + "stored_bits"] == 0.
               for t, before in baseline.items())
    if model.startswith("whole_spacecraft"):
        for archive in (baseline, trial):
            assert isclose(archive[12.]["comm.cumulative_delivered_bits"], archive[12.][FIRST + "read_bits"], abs_tol=1e-6)
            assert archive[12.]["data.max_abs_storage_balance_error_bits"] < 1e-6
    print(model, "queued" if queued else "direct",
          ref[FIRST + "initial_downlinked_bits"], changed[FIRST + "initial_downlinked_bits"],
          changed[FIRST + "read_bits"], flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    records = []
    with local_server(8222) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for queued in (False, True):
            baseline = capture(browser, url, "drop_newest", queued)
            trial = capture(browser, url, "overwrite_oldest", queued)
            for model, rows in trial.items():
                compare(model, baseline[model], rows, queued)
                for t, row in rows.items():
                    records.extend((model, queued, t, field, baseline[model][t].get(field), row.get(field))
                                   for field in (*FIELDS, SECOND + "stored_bits", "comm.cumulative_delivered_bits",
                                                 "data.max_abs_storage_balance_error_bits") if field in row)
        browser.close()
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "queued", "time_s", "field", "drop_newest", "overwrite_oldest"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
