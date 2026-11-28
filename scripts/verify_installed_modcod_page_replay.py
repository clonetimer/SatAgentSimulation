# 用途：Prove fixed and adaptive MODCOD through the installed-model forms and archive.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Prove fixed and adaptive MODCOD through the installed-model forms and archive."""
import argparse
import csv
import math
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import MODELS, page_archive, set_parameter


PROFILE = "comm.transmitter.modcod_profile"
REQUEST = "comm.transmitter.modcod_rate_bps"
EBN0 = "comm.link_budget.predicted_ebn0_db"
MARGIN = "comm.link_budget.margin_db"
STATION = "comm.radio.selected_station"
STORED = tuple(f"comm.data_queue.stream_{index}.queue_bits" for index in (1, 2))
SENT = tuple(f"comm.data_queue.stream_{index}.downlinked_bits" for index in (1, 2))


def configure(mode, profile, thresholds=(0, 8), headroom=1):
    def enter(page, picker):
        picker.select_option("地面站")
        set_parameter(page, picker, "rf_ground_lon_deg", 25)
        picker.select_option("星上存储")
        page.locator('[name="storage-partition-count"]').select_option("2")
        for index in (1, 2):
            for column, value in enumerate((3_000_000_000, 8_000_000, 2_500_000, 2_000_000)):
                page.locator(f'[name="storage-partition-{index}-{column}"]').fill(str(value))
        picker.select_option("下传队列")
        page.locator('[name="installed-queue-count"]').select_option("2")
        picker.select_option("发射机调制编码")
        set_parameter(page, picker, "rf_modcod_mode", mode)
        page.locator('[name="parameters.values.rf_modcod_profile"]').select_option(str(profile))
        set_parameter(page, picker, "rf_modcod_symbol_rate", 100000)
        if profile == 1 or mode == "adaptive":
            set_parameter(page, picker, "rf_modcod_bpsk_half_db", -40)
        if profile == 2 or mode == "adaptive":
            set_parameter(page, picker, "rf_modcod_qpsk_half_db", thresholds[0])
        if mode == "adaptive":
            set_parameter(page, picker, "rf_modcod_qpsk_three_quarter_db", thresholds[1])
            set_parameter(page, picker, "rf_modcod_upgrade_margin_db", headroom)
    return enter


def checked(rows, whole):
    rate = "comm.downlink_bps" if whole else "comm_data.transmitter_storage_node_baud_bps"
    prior = native_sent = 0.0
    changes = []
    profile = 0
    for t, row in rows.items():
        selected = row[PROFILE]
        if selected != profile:
            changes.append((t, profile, selected))
        profile = selected
        assert row[STATION] in (0, 1)
        assert row[REQUEST] <= (0, 50_000, 100_000, 150_000)[profile]
        if not profile:
            assert row[rate] == 0
        native_sent = row["comm.cumulative_delivered_bits"] if whole else (
            native_sent - row[rate] * (t - prior)
        )
        assert math.isclose(sum(row[key] for key in SENT), native_sent, abs_tol=1e-3)
        prior = t
    return changes, native_sent, sum(row[key] for key in STORED)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    comparisons = []
    with local_server(8195) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        for route, model in MODELS:
            def archive(*arguments):
                return page_archive(browser, url, route, model, False, configure=configure(*arguments))

            baseline = archive("fixed", 1)
            readings = sorted(row[EBN0] for row in baseline.values() if row[PROFILE] and row.get(EBN0) is not None)
            assert len(readings) > 10, readings
            thresholds = (round(readings[len(readings) // 5] - 10 * math.log10(2), 2),
                          round(readings[len(readings) * 3 // 5] - 10 * math.log10(3), 2))
            variants = {
                "fixed_qpsk_half": archive("fixed", 2, thresholds),
                "adaptive": archive("adaptive", 3, thresholds, 1),
                "higher_upgrade_margin": archive("adaptive", 3, thresholds, 9),
            }
            whole = not route
            base_shifts, base_sent, base_stored = checked(baseline, whole)
            assert {row[PROFILE] for row in baseline.values()} == {0, 1}
            print(model, thresholds, "baseline", base_shifts, base_sent, base_stored, flush=True)
            for case, rows in variants.items():
                assert all(row[STATION] == baseline[t][STATION] for t, row in rows.items())
                shifts, sent, stored = checked(rows, whole)
                assert math.isclose(stored - base_stored, base_sent - sent, abs_tol=1e-3)
                print(model, case, shifts, sent, stored, flush=True)
            adaptive = variants["adaptive"]
            shifts, total, _ = checked(adaptive, whole)
            assert any(0 < lower < upper for _, lower, upper in shifts)
            assert any(upper > lower > 0 for _, upper, lower in shifts)
            assert total > base_sent
            assert {row[PROFILE] for row in variants["fixed_qpsk_half"].values()} == {0, 2}
            high = variants["higher_upgrade_margin"]
            assert sum(row[PROFILE] == 3 for row in high.values()) < sum(row[PROFILE] == 3 for row in adaptive.values())
            comparisons.append((model, baseline, variants))
        browser.close()
    with args.csv.open("w", newline="", encoding="utf8") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "signal", "fixed_bpsk_baseline", "trial"))
        for model, baseline, variants in comparisons:
            native = (("comm.downlink_bps", "comm.cumulative_delivered_bits") if model.startswith("whole_spacecraft")
                      else ("comm_data.transmitter_storage_node_baud_bps",))
            for case, rows in variants.items():
                for t, row in rows.items():
                    for signal in (STATION, PROFILE, REQUEST, EBN0, MARGIN, *SENT, *STORED, *native):
                        writer.writerow((model, case, t, signal, baseline[t].get(signal), row.get(signal)))


if __name__ == "__main__":
    main()
