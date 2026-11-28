# 用途：Compare actual workbench drafts and archived payload timing telemetry.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare actual workbench drafts and archived payload timing telemetry."""
import argparse
import csv
from math import isclose
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify_component_page_inheritance import local_server
from verify_propulsion_page_inheritance import change, open_group
from verify_replay_curve_pairs import run


MODELS = (
    ("component.payload.v1", "/payload/payload", "payload.instrument"),
    ("subsystem.payload.source_native.v1", "/payload", "payload.source_native"),
    ("whole_spacecraft.unified_native.v1", "", "payload"),
)
BASELINE = {"warmup_s": 0, "mode_transition_s": 0, "observation_limit_s": 10}
TRIALS = {"warmup_s": 1.25, "mode_transition_s": 1.25, "observation_limit_s": 1.25}
PROFILE = ["standby"] * 2 + ["observation"] * 6


def capture(browser, url, settings):
    archives = []
    with browser.new_page() as page:
        for level, (model, route, _) in enumerate(MODELS):
            page.goto(url + "#model" + route)
            page.locator("#objectCreate:enabled").wait_for()
            if level == 0:
                for key, value in {**settings, "standby_power_w": 3, "mode_profile": PROFILE}.items():
                    field = page.locator(f'#physicalFields [name="parameters.values.{key}"]').first
                    for tab in page.locator("#physicalFields .part-tabs button").all():
                        if field.is_visible():
                            break
                        tab.click()
                    change(page, key, value)
            else:
                page.locator("#editModelParameters").click()
                if level == 1:
                    open_group(page, "mode_profile")
                    change(page, "mode_profile", PROFILE)
                else:
                    picker = page.get_by_label("参数类别")
                    picker.select_option("整星任务模式")
                    change(page, "mission_mode", "standby")
                    picker.select_option("任务时间线")
                    page.get_by_role("button", name="添加模式切换").click()
                    entry = page.get_by_role("group", name="切换 1")
                    entry.get_by_label("开始时间（s）").fill("1")
                    entry.get_by_label("任务模式").select_option("1")
                page.locator("#closePhysics").click()
            page.locator("#objectCreate").click()
            for key, value in (("duration_s", 4), ("sample_s", .5), ("step_s", .5)):
                field = page.locator(f'[name="simulation.{key}"]')
                if field.count():
                    field.fill(str(value))
            with page.expect_response("**/tasks/parse") as response:
                page.locator("#checkObject").click()
            assert response.value.json()["ok"], response.value.json()
            form = response.value.request.post_data_json["form_data"]
            values = form["parameters"]["values"]
            assert form["capability_id"] == model, form["capability_id"]
            prefix = "payload_" if level else ""
            assert all(values[prefix + key] == value for key, value in settings.items()), (model, values)
            archives.append(run(model, values, form["simulation"]))
            page.locator("#dismissObject").click()
    return archives


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    with local_server(8216) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        baseline = capture(browser, url, BASELINE)
        trials = {key: capture(browser, url, {**BASELINE, key: value}) for key, value in TRIALS.items()}
        browser.close()

    records = []
    for level, (model, _, prefix) in enumerate(MODELS):
        whole = level == 2
        power = "eps.loads.payload_power_w" if whole else prefix + ".power_w"
        data = "payload.cumulative_observation_data_bits" if whole else prefix + ".cumulative_data_bits"
        fields = [power, data]
        if level:
            fields.extend(("payload.observation_phase", "payload.observation_duty"))
        if whole:
            fields.append("data.storage_bits")
        base = baseline[level]
        assert base[1.][data] == 0 and base[1.5][data] > 0, (model, base[1.5][data])
        rate = base[4.][data] / 3
        active_power = base[2.][power]
        assert rate > 0 and active_power > 3
        for key, archives in trials.items():
            trial = archives[level]
            if key == "observation_limit_s":
                assert isclose(trial[1.5][data], .5 * rate)
                assert isclose(trial[2.5][data], 1.25 * rate)
                assert isclose(trial[4.][data], 1.25 * rate)
                assert isclose(trial[2.5][power], (active_power + 3) / 2)
                assert isclose(trial[3.][power], 3)
            else:
                assert trial[2.][data] == 0 and isclose(trial[2.5][data], .25 * rate)
                assert isclose(trial[2.5][power], (active_power + 3) / 2)
                assert isclose(trial[4.][data], 1.75 * rate)
            if whole:
                for archive in (base, trial):
                    initial_storage = archive[0.]["data.storage_bits"]
                    assert all(abs(row["data.storage_bits"] - initial_storage - row[data]) < 2
                               for row in archive.values())
            records.extend((model, key, t, field, base[t][field], row[field])
                           for t, row in trial.items() for field in fields)
            print(model, key, base[4.][data], trial[4.][data], flush=True)
    with args.csv.open("w", encoding="utf8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("model", "parameter", "time_s", "field", "baseline", "trial"))
        writer.writerows(records)


if __name__ == "__main__":
    main()
