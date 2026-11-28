# 用途：Measure four installed radio components using browser drafts and sealed archive rows.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Measure four installed radio components using browser drafts and sealed archive rows."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright
from verify_component_page_inheritance import local_server
from verify_replay_curve_pairs import run

CASES = (
    ("antenna", "peak_gain_dbi", 8, 16, "comm.antenna.gain_dbi", "gain_dbi"),
    ("transmitter", "input_power_w", .001, .0001, "comm.transmitter.tx_power_w", "tx_power_w"),
    ("ground_station", "ground_lon_deg", 0, 35, "ground_station.slant_range_m", "slant_range_m"),
    ("link_budget", "misc_loss_db", 2, 12, "comm.link_budget.ebn0_db", "ebn0_db"),
    ("link_budget", "freq_hz", 2.2e9, 2.5e9, "comm.link_budget.ebn0_db", "ebn0_db"),
)


def archive_trials(browser, url, device, key, value):
    results = []
    with browser.new_page() as page:
        for route, capability in ((f"/comm_data/{device}", f"component.{device}.v1"),
                ("/comm_data", "subsystem.comm_data.unified_native.v1"), ("", "whole_spacecraft.unified_native.v1")):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            component = capability.startswith("component.")
            if component:
                field = page.locator(f'#physicalFields [name="parameters.values.{key}"]')
                if not field.is_visible():
                    for button in page.locator('#physicalFields .part-tabs button').all():
                        button.click()
                        if field.is_visible():
                            break
                field.fill(str(value / 1e9 if key == "freq_hz" else value))
            page.locator("#objectCreate").click()
            for name, val in (("duration_s", 6), ("sample_s", 1), ("step_s", .5)):
                page.locator(f'[name="simulation.{name}"]').fill(str(val))
            with page.expect_response("**/tasks/parse") as parsed:
                page.locator("#checkObject").click()
            payload = parsed.value.json()
            assert payload["ok"], payload
            form = parsed.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            assert values[key if component else "rf_" + key] == value
            results.append(run(capability, values, {k: form["simulation"][k] for k in ("duration_s", "sample_s", "step_s")}))
            page.locator("#dismissObject").click()
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8176) as url, sync_playwright() as pw, args.csv.open("w", newline="", encoding="utf8") as f:
        browser = pw.chromium.launch(executable_path=args.chrome)
        writer = csv.writer(f)
        writer.writerow(["device", "parameter", "level", "signal", "time_s", "baseline", "trial"])
        for device, key, a, b, standalone, signal in CASES:
            print(device, flush=True)
            first = archive_trials(browser, url, device, key, a)
            second = archive_trials(browser, url, device, key, b)
            for index, (left, right) in enumerate(zip(first, second)):
                name = standalone if index == 0 else "comm.radio." + signal
                assert left.keys() == right.keys()
                assert any(abs(left[t][name]-right[t][name]) > 1e-9 for t in left)
                for t in left:
                    writer.writerow([device, key, ("component","comm_data","spacecraft")[index], name, t, left[t][name], right[t][name]])
            f.flush()
        browser.close()


if __name__ == "__main__":
    main()
