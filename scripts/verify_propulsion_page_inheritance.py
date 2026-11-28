# 用途：Compare propulsion trials using validated drafts from all three browser pages.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Compare propulsion trials using validated drafts from all three browser pages."""
import argparse
import csv
import json
from pathlib import Path

from playwright.sync_api import sync_playwright
from verify_component_page_inheritance import local_server
from verify_replay_curve_pairs import run


CASES = {
    'fuel_tank': {'full_pressure_pa': 3.5e6, 'dry_pressure_pa': 5e5},
    'thruster': {'thrust_n': 2., 'isp_s': 120., 'on_time_s': .4,
                 'on_time_profile_s': [0, .4, 0, .6, 0]},
}


def change(page, key, value):
    field = page.locator(f'[name="parameters.values.{key}"]').first
    if field.evaluate("e=>e.tagName") == 'SELECT':
        field.select_option(json.dumps(value))
    else:
        field.fill(json.dumps(value))


def open_group(page, key):
    picker = page.get_by_label('参数类别')
    for name in picker.locator('option').all_text_contents():
        picker.select_option(label=name)
        if page.locator(f'[name="parameters.values.{key}"]').first.is_visible():
            return
    raise AssertionError(key)


def capture(browser, url, device, key=None, value=None):
    result = []
    with browser.new_page() as page:
        for level, route in enumerate((f'/propulsion/{device}', '/propulsion', '')):
            page.goto(url + '#model' + route)
            page.locator('#objectCreate:enabled').wait_for()
            if level == 0 and key:
                field = page.locator(f'[name="parameters.values.{key}"]').first
                if not field.is_visible():
                    for button in page.locator('#physicalFields .part-tabs button').all():
                        button.click()
                        if field.is_visible():
                            break
                change(page, key, value)
            if level == 2:
                page.locator('#editModelParameters').click()
                for setting, val in [('propulsion_enabled', True), ('propulsion_burn_start_s', 0),
                                     ('propulsion_burn_on_time_s', .5)]:
                    open_group(page, setting)
                    change(page, setting, val)
                page.locator('#closePhysics').click()
            page.locator('#objectCreate').click()
            for setting, val in [('duration_s', 5), ('sample_s', 1), ('step_s', .1)]:
                page.locator(f'[name="simulation.{setting}"]').fill(str(val))
            with page.expect_response('**/tasks/parse') as parsed:
                page.locator('#checkObject').click()
            assert parsed.value.json()['ok'], parsed.value.json()
            form = parsed.value.request.post_data_json['form_data']
            values = form['parameters']['values']
            if key and level:
                if key in ('on_time_s','on_time_profile_s'):
                    assert values['pulse_schedule']
                    assert all(len(row) == 3 and row[1] == row[2] for row in values['pulse_schedule'])
                else:
                    prefix = 'tank_' if device == 'fuel_tank' else 'propulsion_'
                    assert values[prefix + key] == value
            model = [f'component.{device}.v1', 'subsystem.propulsion.unified_native.v1',
                     'whole_spacecraft.unified_native.v1'][level]
            result.append(run(model, values, {k:form['simulation'][k] for k in ('duration_s','sample_s','step_s')}))
            page.locator('#dismissObject').click()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chrome', required=True)
    parser.add_argument('--csv', type=Path, required=True)
    args = parser.parse_args()
    with local_server(8154) as url, sync_playwright() as pw, args.csv.open('w', newline='') as out:
        writer = csv.writer(out)
        writer.writerow(['device','parameter','level','signal','time_s','baseline','trial'])
        browser = pw.chromium.launch(executable_path=args.chrome)
        for device, cases in CASES.items():
            base = capture(browser, url, device)
            for key, value in cases.items():
                trial = capture(browser, url, device, key, value)
                for level, (ref, changed) in enumerate(zip(base, trial)):
                    signal = 'propulsion.fuel_tank.pressure_pa'
                    if device == 'thruster':
                        signal = ('propulsion.fuel_mass_kg' if level else
                                  'propulsion.thruster.cumulative_propellant_kg' if key == 'isp_s'
                                  else 'propulsion.thruster.cumulative_impulse_ns')
                    assert ref.keys() == changed.keys()
                    assert any(abs(row[signal] - changed[t][signal]) > 1e-12 for t,row in ref.items()), (key, level)
                    for t,row in ref.items():
                        writer.writerow([device,key,('component','subsystem','spacecraft')[level],
                                         signal,t,row[signal],changed[t][signal]])
        browser.close()


if __name__ == '__main__':
    main()
