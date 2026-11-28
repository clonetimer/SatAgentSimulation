# 用途：Exercise total storage rate limits from the component page and installed models.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Exercise total storage rate limits from the component page and installed models."""
import argparse
import csv
from math import isclose
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_storage_full_policy_replay import MODELS
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run


DURATION = 12
PARTITIONS = [[80_000_000, 4_000_000, 20_000, 16_000], [80_000_000, 4_000_000, 80_000, 8_000]]
WRITTEN, READ, LIMITED = ("comm.storage.total_" + suffix for suffix in (
    "written_bits", "read_bits", "write_limited_bits"))
CASES = {"max_write_rate_bps": 15_000, "max_read_rate_bps": 500}


def bench_field(page, key, value):
    field = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
    if not field.is_visible():
        for tab in page.locator("#physicalFields .part-tabs button").all():
            tab.click()
            if field.is_visible():
                break
    change(page, key, value)


def submit(page):
    page.locator("#objectCreate").click()
    for key, value in (("duration_s", DURATION), ("step_s", 1), ("sample_s", 1)):
        field = page.locator(f'[name="simulation.{key}"]')
        if field.count():
            field.fill(str(value))
    with page.expect_response("**/tasks/parse", timeout=15000) as result:
        page.locator("#checkObject").click()
    assert result.value.json()["ok"], result.value.json()
    form = result.value.request.post_data_json["form_data"]
    page.locator("#dismissObject").click()
    return form


def archives(browser, url, topology, changed=None):
    outputs = {}
    with browser.new_page() as page:
        for level, (route, model) in enumerate(MODELS):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if not level:
                bench_field(page, "full_disk_policy", "drop_newest")
                if topology == "single":
                    for key, val in (("capacity_bits", 80_000_000), ("initial_stored_bits", 4_000_000),
                                     ("generated_bps", 100_000), ("downlink_bps", 20_000)):
                        bench_field(page, key, val)
                else:
                    page.locator("#physicalFields").get_by_role("button", name="存储器阵列", exact=True).click()
                    page.locator('[name="storage-partition-count"]').select_option("2")
                    for number, partition in enumerate(PARTITIONS, 1):
                        for col, val in enumerate(partition):
                            page.locator(f'[name="storage-partition-{number}-{col}"]').fill(str(val))
                if changed:
                    bench_field(page, changed, CASES[changed])
            else:
                page.locator("#editModelParameters").click()
                picker = page.get_by_label("参数类别")
                fixture = {"rf_min_elevation_deg": 5, "rf_max_range_m": 680_000}
                if level == 2:
                    fixture.update(mission_payload_request="on_request", mission_downlink_request="on_request",
                                   comm_max_pointing_error_deg=180, inclination_deg=0, link_pointing_loss_enabled=False)
                for key, value in fixture.items():
                    open_group(page, key)
                    change(page, key, value)
                picker.select_option("星上存储")
                if changed:
                    field = page.locator(f'[name="parameters.values.storage_{changed}"]')
                    assert field.input_value() == ""
                    assert str(CASES[changed]) in field.get_attribute("placeholder")
                if topology == "queued":
                    picker.select_option("下传队列")
                    page.locator('[name="installed-queue-count"]').select_option("2")
                    change(page, "storage_queue_scheduler", "round_robin")
                page.locator("#closePhysics").click()
            form = submit(page)
            values = form["parameters"]["values"]
            if changed:
                key = "storage_" + changed if level else changed
                assert values[key] == CASES[changed]
            if topology != "single":
                assert values["storage_partitions"] == PARTITIONS
            outputs[model] = run(model, values, form["simulation"])
    return outputs


def verify(model, topology, changed, base, trial):
    ref, actual = base[DURATION], trial[DURATION]
    whole = model.startswith("whole_spacecraft")
    if changed == "max_write_rate_bps":
        expected = CASES[changed] * DURATION
        assert isclose(actual[WRITTEN], expected, abs_tol=1e-6)
        if whole and topology == "single":
            # The unpartitioned whole-spacecraft store starts empty.
            assert actual[READ] <= ref[READ] and actual[READ] <= actual[WRITTEN]
        else:
            assert isclose(actual[READ], ref[READ], abs_tol=1e-6)
        assert isclose(ref[WRITTEN] - actual[WRITTEN], actual[LIMITED], abs_tol=1e-6)
        if topology == "queued" and not model.startswith("component."):
            for n, rate in ((1, 3000), (2, 12000)):
                prefix = f"comm.storage.partition_{n}."
                assert isclose(actual[prefix + "stored_bits"] - PARTITIONS[n-1][1] +
                               actual[prefix + "read_bits"], rate * DURATION, abs_tol=1e-6)
    else:
        assert 0 < actual[READ] <= CASES[changed] * DURATION + 1e-6 and actual[READ] < ref[READ]
        assert isclose(actual[WRITTEN], ref[WRITTEN], abs_tol=1e-6)
        assert actual[LIMITED] == 0.0
    if whole:
        assert actual["data.max_abs_storage_balance_error_bits"] < 1e-6
        assert isclose(actual[READ], actual["comm.cumulative_delivered_bits"], abs_tol=1e-6)
    print(topology, model, changed, ref[WRITTEN], actual[WRITTEN], ref[READ], actual[READ], flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with (local_server(8238) as url, sync_playwright() as pw,
          args.csv.open("w", encoding="utf8", newline="") as output):
        browser = pw.chromium.launch(executable_path=args.chrome)
        writer = csv.writer(output)
        writer.writerow(("topology", "model", "setting", "time_s", "signal", "baseline", "trial"))
        for topology in ("single", "partitioned", "queued"):
            base = archives(browser, url, topology)
            for changed in CASES:
                trial = archives(browser, url, topology, changed)
                for model, rows in trial.items():
                    verify(model, topology, changed, base[model], rows)
                    for t, row in rows.items():
                        for field in (WRITTEN, READ, LIMITED, "comm.cumulative_delivered_bits",
                                      "comm.storage.partition_1.stored_bits", "comm.storage.partition_2.stored_bits"):
                            if field in row:
                                writer.writerow((topology, model, changed, t, field, base[model][t].get(field), row[field]))
        browser.close()


if __name__ == "__main__":
    main()
