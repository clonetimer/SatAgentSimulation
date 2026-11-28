# 用途：Exercise browser edits, then compare sealed CMG and MTB replay curves.
# 参数：--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Exercise browser edits, then compare sealed CMG and MTB replay curves."""
import argparse
import csv
import json
from pathlib import Path

from playwright.sync_api import sync_playwright
from verify_component_page_inheritance import capture, local_server
from verify_replay_curve_pairs import run


CMG = {
    'wheel_inertia_kg_m2': (2., 'wheel_inertia_kg_m2', 'wheel_momentum_nms'),
    'initial_wheel_speed_rad_s': (-8., 'wheel_speed_rad_s', 'wheel_speed_rad_s'),
    'initial_gimbal_angle_rad': (.3, 'initial_gimbal_angle_rad', 'gimbal_angle_rad'),
    'gimbal_rate_limit_rad_s': (.001, 'gimbal_rate_limit_rad_s', 'gimbal_angle_rad'),
    'wheel_speed_limit_rad_s': (4., 'wheel_speed_limit_rad_s', 'wheel_speed_rad_s'),
}
MTB = {
    'lag_tau_s': (3., 'magnetic_bar_lag_s'),
    'dipole_limit_am2': ([.02, .03, .04], 'magnetic_bar_limit_am2'),
    'initial_dipole_am2': ([.12, -.08, .05], 'magnetic_bar_initial_am2'),
}


def configure(page, level, device, override):
    if not level:
        return
    page.locator('#editModelParameters').click()
    group = page.get_by_label('参数类别')
    group.select_option(value='姿控装机与定姿')
    actuator = 'cmg_pyramid' if device == 'cmg' else 'magnetic_bars'
    page.locator('[name="parameters.values.active_attitude_actuator"]').select_option(json.dumps(actuator))
    if override and level == 1:
        group.select_option(value='CMG 装机')
        page.get_by_label('选择 CMG').select_option('1')
        key, value = override
        page.locator(f'[name="parameters.values.cmg_1_{key}"]').fill(str(value))
    page.locator('#closePhysics').click()


def execute(browser, url, device, key=None, value=None, override=None):
    with browser.new_page() as page:
        forms = capture(page, url, device, key, value,
                        lambda p, level: configure(p, level, device, override))
    result = []
    for level, (form, model) in enumerate(zip(forms, (
        f'component.{device}.v1', 'subsystem.adcs_unified_native.v1', 'whole_spacecraft.unified_native.v1'
    ))):
        v = dict(form['parameters']['values'])
        if key:
            if not level:
                assert v[key] == value
            elif device == 'cmg':
                assert v['cmg_' + CMG[key][1]] == value
            elif isinstance(value, list):
                assert [v[MTB[key][1] + '_' + a] for a in 'xyz'] == value
            else:
                assert v[MTB[key][1]] == value
        if level and override:
            suffix, expected = override
            assert v['cmg_1_' + suffix] == expected
            assert all(v.get(f'cmg_{i}_{suffix}') is None for i in (0, 2, 3))
        if device == 'mtb' and key != 'lag_tau_s':
            # Hold a finite response time in both arms so the initial moment is observable.
            v['magnetic_bar_lag_s' if level else 'lag_tau_s'] = .5
        rows = run(model, v, {'duration_s': 5., 'step_s': .25, 'sample_s': .25})
        if level:
            for row in rows.values():
                assert 0 <= row['attitude.truth.pointing_error_deg'] <= 180
                for i in range(3):
                    assert abs(row[f'adcs.rw.actual_applied_torque_nm_{i}']) < 1e-12
                    assert abs(row[f'adcs.rw.speed_rad_s_{i}']) < 500
        result.append(rows)
    return result


def compare(writer, device, case, baseline, trial, level, signals):
    rows, ref = trial[level], baseline[level]
    assert rows.keys() == ref.keys()
    delta, signal = max((max(abs(row[s] - ref[t][s]) for t, row in rows.items()), s)
                        for s in signals)
    assert delta > 1e-10, (device, case, level, signals)
    for t, row in rows.items():
        writer.writerow([device, case, ('component', 'adcs', 'spacecraft')[level],
                         signal, t, ref[t][signal], row[signal]])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chrome', required=True)
    parser.add_argument('--csv', required=True, type=Path)
    args = parser.parse_args()
    with local_server(8141) as url, sync_playwright() as pw, args.csv.open('w', newline='') as out:
        writer = csv.writer(out)
        writer.writerow(['device','parameter','level','signal','time_s','baseline','trial'])
        browser = pw.chromium.launch(executable_path=args.chrome)
        for device, cases in [('cmg', CMG), ('mtb', MTB)]:
            baseline = execute(browser, url, device)
            for key, (value, *_) in cases.items():
                print(device, key, flush=True)
                trial = execute(browser, url, device, key, value)
                for level in range(3):
                    if device == 'cmg':
                        signals = ([f'adcs.cmg.{CMG[key][2]}'] if level == 0 else
                                   [f'adcs.cmg.gimbal_angle_rad_{i}' for i in range(4)])
                    else:
                        signals = ([f'adcs.mtb.actual_dipole_am2_{i}' for i in range(3)] if level == 0 else
                                   [f'adcs.magnetic_bars.dipole_am2_{a}' for a in 'xyz'])
                    compare(writer, device, key, baseline, trial, level, signals)
                if device == 'cmg':
                    # Override only CMG 2 on the ADCS page; spacecraft must inherit it.
                    # Both runs retain identical common settings.
                    alternate = {'initial_gimbal_angle_rad': -.4, 'wheel_inertia_kg_m2': .5,
                                 'wheel_speed_rad_s': 6., 'gimbal_rate_limit_rad_s': .08,
                                 'wheel_speed_limit_rad_s': 2.}[CMG[key][1]]
                    overridden = execute(browser, url, device, key, value, (CMG[key][1], alternate))
                    for level in (1, 2):
                        signal = 'adcs.cmg.gimbal_angle_rad_1'
                        compare(writer, device, 'CMG2:' + key, trial, overridden, level, [signal])
                        if key == 'initial_gimbal_angle_rad':
                            assert [overridden[level][0][f'adcs.cmg.gimbal_angle_rad_{i}']
                                    for i in range(4)] == [value, alternate, value, value]
                out.flush()
        browser.close()


if __name__ == '__main__':
    main()
