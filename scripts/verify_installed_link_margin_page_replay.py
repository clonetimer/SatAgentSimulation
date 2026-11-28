# 用途：Change each RF threshold in the workbench and compare native archive rows.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Change each RF threshold in the workbench and compare native archive rows."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import MODELS, page_archive
from verify_propulsion_page_inheritance import change
from verify_replay_curve_pairs import run


PREDICTED = "comm.link_budget.predicted_ebn0_db"
MARGIN = "comm.link_budget.margin_db"
PERMITTED = "comm.link_budget.margin_ok"
LINK = "comm.link_budget.link_active"
STATION = "comm.radio.selected_station"
COMPONENT = "component.link_budget.v1"
BENCH_EBN0 = "comm.link_budget.ebn0_db"
BENCH_RATE = "comm.link_budget.effective_rate_bps"
QUEUES = [f"comm.data_queue.stream_{n}.{metric}" for n in (1, 2)
          for metric in ("queue_bits", "downlinked_bits", "rejected_bits", "evicted_bits")]


def configure_queues(page, picker):
    picker.select_option("星上存储")
    page.locator('[name="storage-partition-count"]').select_option("2")
    for index in (1, 2):
        for column, value in enumerate((3_000_000_000, 8_000_000, 2_500_000, 2_000_000)):
            page.locator(f'[name="storage-partition-{index}-{column}"]').fill(str(value))
    picker.select_option("下传队列")
    page.locator('[name="installed-queue-count"]').select_option("2")


def archive(browser, url, route, model, required, minimum):
    bench = {}

    def prepare(page):
        page.goto(url + "#model/comm_data/link_budget")
        page.locator("#objectCreate:enabled").wait_for()
        settings = {"required_ebn0_db": required, "required_margin_db": minimum,
                    "slant_range_profile_m": [500_000, 750_000, 1_000_000, 2_000_000]}
        for key, value in settings.items():
            change(page, key, value)
        page.locator("#objectCreate").click()
        for key in ("duration_s", "step_s", "sample_s"):
            field = page.locator(f'[name="simulation.{key}"]')
            if field.count():
                field.fill("4" if key == "duration_s" else "1")
        with page.expect_response("**/tasks/parse", timeout=15000) as result:
            page.locator("#checkObject").click()
        assert result.value.json()["ok"], result.value.json()
        form = result.value.request.post_data_json["form_data"]
        assert all(form["parameters"]["values"][key] == value for key, value in settings.items())
        bench.update(form)
        page.locator("#dismissObject").click()

    def check(values):
        assert values["rf_required_ebn0_db"] == required and values["rf_required_margin_db"] == minimum
        assert "slant_range_profile_m" not in values

    rows = page_archive(browser, url, route, model, True, configure=configure_queues,
                        prepare_page=prepare, check_parameters=check)
    return run(COMPONENT, bench["parameters"]["values"], bench["simulation"]), rows


def compare_bench(base, trial, required, minimum):
    for t, row in trial.items():
        assert row[BENCH_EBN0] == base[t][BENCH_EBN0]
        assert math.isclose(row[MARGIN], row[BENCH_EBN0] - required, abs_tol=1e-10)
        assert base[t][BENCH_RATE] > 0 and row[BENCH_RATE] == 0
        assert row[MARGIN] < minimum
        assert base[t][PERMITTED] and not row[PERMITTED]
        assert base[t][LINK] and not row[LINK]


def totals(row):
    bits = [row[key] for key in QUEUES]
    assert bits[2] == bits[3] == bits[6] == bits[7] == 0
    return bits[0] + bits[4], bits[1] + bits[5]


def compare(baseline, trial, *, whole, required, minimum):
    native_rate = "comm.downlink_bps" if whole else "comm_data.transmitter_storage_node_baud_bps"
    native_total = 0
    previous_t = 0
    blocked_stations = set()
    for time, row in trial.items():
        base = baseline[time]
        assert row[STATION] == base[STATION], (time, row[STATION], base[STATION])
        if row.get(PREDICTED) is not None:
            assert math.isclose(row[PREDICTED], base[PREDICTED], abs_tol=1e-8)
            assert math.isclose(row[MARGIN], row[PREDICTED] - required, abs_tol=1e-8)
            assert row[PERMITTED] == (row[MARGIN] >= minimum)
        if base[LINK] and abs(base[native_rate]) > 0 and not row[PERMITTED]:
            assert row[STATION] > 0 and row.get(MARGIN) is not None
            assert not row[LINK] and row[native_rate] == 0
            if whole:
                assert row["comm.geometric_access"] == 1 and row["comm.active"] == 0 and row["comm.gated_cnr"] == 0
            blocked_stations.add(row[STATION])
        native_total = row["comm.cumulative_delivered_bits"] if whole else (
            native_total - row[native_rate] * (time - previous_t)
        )
        assert math.isclose(totals(row)[1], native_total, abs_tol=1e-3)
        previous_t = time
    assert blocked_stations == {1, 2}, blocked_stations
    t = max(trial)
    base_queue, base_sent = totals(baseline[t])
    trial_queue, trial_sent = totals(trial[t])
    assert base_sent > trial_sent and trial_queue > base_queue
    assert math.isclose(trial_queue - base_queue, base_sent - trial_sent, abs_tol=1e-3)
    return base_sent, trial_sent, base_queue, trial_queue


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    comparisons = []
    with local_server(8194) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for level, (route, model) in enumerate(MODELS):
            bench_base, baseline = archive(browser, url, route, model, -50, 0)
            for case, required, minimum in (("required_ebn0", 80, 0), ("minimum_margin", -50, 130)):
                bench, rows = archive(browser, url, route, model, required, minimum)
                compare_bench(bench_base, bench, required, minimum)
                counts = compare(baseline, rows, whole=route == "", required=required, minimum=minimum)
                print(model, case, counts, flush=True)
                if not level:
                    comparisons.append((COMPONENT, case, bench_base, bench))
                comparisons.append((model, case, baseline, rows))
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "signal", "baseline", "trial"))
        for model, case, baseline, rows in comparisons:
            if model == COMPONENT:
                for time, row in rows.items():
                    for field in (BENCH_EBN0, MARGIN, PERMITTED, LINK, BENCH_RATE):
                        writer.writerow((model, case, time, field, baseline[time].get(field), row.get(field)))
                continue
            native = (("comm.active", "comm.geometric_access", "comm.native_cnr", "comm.gated_cnr",
                       "comm.downlink_bps", "comm.cumulative_delivered_bits")
                      if model.startswith("whole_spacecraft") else ("comm_data.transmitter_storage_node_baud_bps",))
            for time, row in rows.items():
                for field in (STATION, PREDICTED, MARGIN, PERMITTED, LINK, *QUEUES, *native):
                    writer.writerow((model, case, time, field, baseline[time].get(field), row.get(field)))


if __name__ == "__main__":
    main()
