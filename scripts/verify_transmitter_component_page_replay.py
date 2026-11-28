# 用途：Verify transmitter settings from the single-device page and their installed inheritance.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify transmitter settings from the single-device page and their installed inheritance."""
import argparse
import csv
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_installed_stations_page_replay import MODELS
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run


COMPONENT = "component.transmitter.v1"
PREFIX = "comm.transmitter."
REQUEST = PREFIX + "startup_requested"
POWERED = PREFIX + "startup_powered"
READY = PREFIX + "startup_ready"
PROFILE = PREFIX + "modcod_profile"
RATE = PREFIX + "effective_rate_bps"
SELECTED_RATE = PREFIX + "modcod_rate_bps"
THRESHOLDS = ("rf_modcod_bpsk_half_db", "rf_modcod_qpsk_half_db", "rf_modcod_qpsk_three_quarter_db")
LINK_MARGIN = "comm.link_budget.margin_db"
FIELDS = (REQUEST, POWERED, READY, PROFILE, RATE, PREFIX + "startup_elapsed_s",
          PREFIX + "modcod_rate_bps", PREFIX + "tx_power_w", PREFIX + "power_draw_w",
          PREFIX + "receiver_cn0_db_hz", PREFIX + "modcod_margin_db")


def submit(page):
    page.locator("#objectCreate").click()
    for key, value in (("duration_s", 12), ("step_s", 1), ("sample_s", 1)):
        field = page.locator(f'[name="simulation.{key}"]')
        if field.count():
            field.fill(str(value))
    with page.expect_response("**/tasks/parse", timeout=15000) as result:
        page.locator("#checkObject").click()
    assert result.value.json()["ok"], result.value.json()
    form = result.value.request.post_data_json["form_data"]
    page.locator("#dismissObject").click()
    return form


def capture(browser, url, settings, bench, *, installed=True):
    runs = {}
    with browser.new_page() as page:
        page.goto(url + "#model/comm_data/transmitter")
        page.locator("#objectCreate:enabled").wait_for()
        for key, value in {**settings, **bench}.items():
            field = page.locator(f'[name="parameters.values.{key}"]').first
            if not field.is_visible():
                for tab in page.locator("#physicalFields .part-tabs button").all():
                    tab.click()
                    if field.is_visible():
                        break
            assert field.is_visible(), key
            change(page, key, value)
        form = submit(page)
        assert all(form["parameters"]["values"][key] == value for key, value in settings.items())
        runs[COMPONENT] = run(COMPONENT, form["parameters"]["values"], form["simulation"])
        if not installed:
            return runs
        for route, model in MODELS:
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            page.locator("#editModelParameters").click()
            fixture = {"rf_min_elevation_deg": 5, "rf_max_range_m": 680_000}
            if not route:
                fixture.update(mission_payload_request="on_request", mission_downlink_request="on_request",
                               comm_max_pointing_error_deg=180, inclination_deg=0, link_pointing_loss_enabled=False)
            for key, value in fixture.items():
                open_group(page, key)
                change(page, key, value)
            page.get_by_label("参数类别").select_option(label="发射机")
            delay = page.locator('[name="parameters.values.rf_transmitter_startup_delay_s"]')
            assert delay.locator("..").get_by_text("沿用单机", exact=False).is_visible()
            mode = page.locator('[name="parameters.values.rf_modcod_mode"]')
            assert mode.input_value() == "" and "沿用单机" in mode.locator("option:checked").inner_text()
            page.locator("#closePhysics").click()
            form = submit(page)
            values = form["parameters"]["values"]
            assert all(values[key] == value for key, value in settings.items()), values
            assert not set(bench).intersection(values)
            runs[model] = run(model, values, form["simulation"])
    return runs


def first_rate(rows, signal):
    return next(t for t, row in rows.items() if abs(row[signal]) > 0)


def delivered_rate_field(model):
    if model == COMPONENT:
        return RATE
    if model.startswith("whole"):
        return "comm.downlink_bps"
    return "comm_data.transmitter_storage_node_baud_bps"


def check_thresholds_and_symbol_rate(cases):
    for model in cases["low_threshold_1"]:
        rate = delivered_rate_field(model)
        margin = PREFIX + "modcod_margin_db" if model == COMPONENT else LINK_MARGIN
        for profile in range(1, 4):
            base = cases[f"low_threshold_{profile}"][model]
            trial = cases[f"high_threshold_{profile}"][model]
            active = [t for t, row in base.items() if row[PROFILE] == profile and abs(row[rate]) > 0]
            assert active, (model, profile)
            for t in active:
                assert trial[t][REQUEST] == base[t][REQUEST]
                assert trial[t][PROFILE] == 0 and trial[t][rate] == 0, (model, profile, t)
                assert base[t][margin] >= 0 > trial[t][margin]
            if model != COMPONENT:
                stored = "data.storage_bits" if model.startswith("whole") else "comm_data.storage_level_bits"
                assert trial[max(trial)][stored] > base[max(base)][stored]
        base = cases["low_threshold_1"][model]
        slower = cases["half_symbol_rate"][model]
        at_rate = [t for t, row in base.items() if row[PROFILE] == 1 and abs(row[rate]) == 6000]
        assert at_rate and all(slower[t][SELECTED_RATE] == abs(slower[t][rate]) == 3000 for t in at_rate)
        print(model, "all three Eb/N0 thresholds and half symbol rate verified", flush=True)


def verify(cases):
    for model, base in cases["zero_delay"].items():
        delayed = cases["delay_3s"][model]
        adaptive = cases["adaptive"][model]
        higher = cases["higher_margin"][model]
        signal = delivered_rate_field(model)
        assert all(row[REQUEST] == delayed[t][REQUEST] for t, row in base.items())
        assert first_rate(delayed, signal) > first_rate(base, signal)
        assert sum(abs(row[signal]) for row in delayed.values()) < sum(abs(row[signal]) for row in base.values())
        assert all(row[READY] or not row[signal] for row in delayed.values())
        assert {row[PROFILE] for row in base.values()} <= {0, 1}
        assert {row[PROFILE] for row in higher.values()} <= {0, 1}
        assert sum(abs(row[signal]) for row in higher.values()) < sum(abs(row[signal]) for row in adaptive.values())
        if model == COMPONENT:
            assert first_rate(base, RATE) == 0 and first_rate(delayed, RATE) == 3
            assert {row[PROFILE] for row in adaptive.values()} >= {1, 2, 3}
            assert {row[PROFILE] for row in cases["higher_margin"][model].values()} == {1}
            reset = cases["power_interruption"][model]
            assert reset[4][READY] and not reset[5][POWERED]
            assert reset[6][POWERED] and not reset[8][READY] and reset[9][READY]
            assert reset[6][PREFIX + "power_draw_w"] == 1.5 and reset[6][PREFIX + "tx_power_w"] == 0
        else:
            assert any(row[PROFILE] == 3 for row in adaptive.values())
        print(model, first_rate(base, signal), first_rate(delayed, signal),
              sorted({row[PROFILE] for row in adaptive.values()}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", required=True, type=Path)
    args = parser.parse_args()
    fixed = {"rf_modcod_mode": "fixed", "rf_modcod_profile": 1, "rf_modcod_symbol_rate": 12_000,
             "rf_modcod_bpsk_half_db": 0, "rf_transmitter_startup_delay_s": 0}
    adaptive = {**fixed, "rf_modcod_mode": "adaptive", "rf_modcod_profile": 3, "rf_modcod_qpsk_half_db": 4,
                "rf_modcod_qpsk_three_quarter_db": 8, "rf_modcod_upgrade_margin_db": 2}
    lab = {"receiver_cn0_profile_db_hz": [42, 42, 48, 55, 48, 42, 55]}
    with local_server(8234) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        cases = {
            "zero_delay": capture(browser, url, fixed, lab),
            "delay_3s": capture(browser, url, {**fixed, "rf_transmitter_startup_delay_s": 3}, lab),
            "adaptive": capture(browser, url, adaptive, lab),
            "higher_margin": capture(browser, url, {**adaptive, "rf_modcod_upgrade_margin_db": 60}, lab),
            "power_interruption": capture(browser, url, {**fixed, "rf_transmitter_startup_delay_s": 3},
                                          {**lab, "available_power_profile_w": [20, 20, 20, 20, 0, 20]},
                                          installed=False),
        }
        for profile, threshold in enumerate(THRESHOLDS, 1):
            setup = {key: value for key, value in fixed.items() if key not in THRESHOLDS}
            setup.update(rf_modcod_profile=profile)
            setup[threshold] = -40
            cases[f"low_threshold_{profile}"] = capture(browser, url, setup, lab)
            cases[f"high_threshold_{profile}"] = capture(browser, url, {**setup, threshold: 100}, lab)
        cases["half_symbol_rate"] = capture(browser, url, {**fixed, THRESHOLDS[0]: -40,
                                                           "rf_modcod_symbol_rate": 6000}, lab)
        browser.close()
    verify(cases)
    check_thresholds_and_symbol_rate(cases)
    with args.csv.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("model", "case", "time_s", "signal", "baseline", "trial"))
        for case, models in cases.items():
            if case == "zero_delay" or case.startswith("low_threshold_"):
                continue
            for model, rows in models.items():
                baseline = {"higher_margin": "adaptive", "power_interruption": "delay_3s"}.get(case, "zero_delay")
                if case.startswith("high_threshold_"):
                    baseline = case.replace("high_threshold_", "low_threshold_")
                elif case == "half_symbol_rate":
                    baseline = "low_threshold_1"
                base = cases[baseline][model]
                extra = ("comm_data.transmitter_storage_node_baud_bps", "comm_data.storage_level_bits",
                         "comm.downlink_bps", "comm.cumulative_delivered_bits", "data.storage_bits", LINK_MARGIN)
                for t, row in rows.items():
                    for field in (*FIELDS, *extra):
                        if field in row:
                            writer.writerow((model, case, t, field, base[t].get(field), row[field]))


if __name__ == "__main__":
    main()
