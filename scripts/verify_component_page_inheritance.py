# 用途：Verify component-page edits against sealed standalone, ADCS and spacecraft replay rows.
# 参数：--port、--chrome、--csv
# 输出：对照结果及指定的验证记录
"""Verify component-page edits against sealed standalone, ADCS and spacecraft replay rows."""
import argparse
import csv
import json
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import contextmanager
from urllib.request import urlopen

from playwright.sync_api import sync_playwright
from verify_replay_curve_pairs import run

CASES = {
    'wheel': {
        'max_motor_torque_nm': .001, 'damping_nms': .001,
        'rw_coulomb_friction_nm': .008, 'rw_command_deadband_nm': .2,
        'rw_motor_response_time_constant_s': 3, 'rw_motor_current_limit_a': .02,
        'rw_motor_torque_constant_nm_per_a': .00005,
    },
    'imu': {
        'gyro_scale': [1.1, 1, 1], 'accel_scale': [1.5, 1.5, 1.5],
        'gyro_bias_rad_s': [.012, .004, -.002], 'accel_bias_m_s2': [.03, -.02, .01],
        'imu_gyro_white_noise_std_rad_s': .01, 'imu_accel_white_noise_std_m_s2': .05,
        'imu_gyro_bias_random_walk_std_rad_s_sqrt_s': .003,
        'imu_accel_bias_random_walk_std_m_s2_sqrt_s': .02,
        'imu_gyro_quantization_lsb_rad_s': .013, 'imu_accel_quantization_lsb_m_s2': .07,
        'imu_gyro_max_rad_s': .0001, 'imu_accel_max_m_s2': .00001,
    },
}
ROUTES = ('/adcs/', '/adcs', '')


def capture(page, url, device, key, value, configure=None, *, timing=None, standalone_only=False):
    forms = []
    for index, suffix in enumerate(ROUTES[:1] if standalone_only else ROUTES):
        route = suffix + device if index == 0 else suffix
        page.goto(url + '#model' + route)
        page.locator("#objectCreate:enabled").wait_for()
        if not index and key:
            field = page.locator('[name="parameters.values.' + key + '"]').first
            if not field.is_visible():
                buttons = page.locator('[data-part]' if device == 'wheel' else '#physicalFields .part-tabs button')
                for button in buttons.all():
                    if button.is_visible():
                        button.click()
                        if field.is_visible():
                            break
            field.fill(json.dumps(value))
        if configure:
            configure(page, index)
        page.locator('#objectCreate').click()
        for name, setting in (timing or {}).items():
            page.locator(f'[name="simulation.{name}"]').fill(str(setting))
        with page.expect_response('**/tasks/parse', timeout=10000) as parsed:
            page.locator('#checkObject').click()
        response = parsed.value
        assert response.json()['ok'], response.json()
        forms.append(response.request.post_data_json['form_data'])
        page.locator('#dismissObject').click()
    return forms


def simulate(form, device, index):
    values = dict(form['parameters']['values'])
    if device == 'imu':
        # Prescribed acceleration on the bench; lever-arm acceleration in installed runs.
        if index == 0:
            values['true_accel_m_s2'] = [.123, -.234, .345]
        else:
            values['imu_position_b_y_m'] = 1.
    model = ('component.' + ('reaction_wheel' if device == 'wheel' else 'imu') + '.v1',
             'subsystem.adcs_unified_native.v1', 'whole_spacecraft.unified_native.v1')[index]
    return run(model, values, {'duration_s': 6., 'sample_s': .5, 'step_s': .5})


@contextmanager
def local_server(port):
    with TemporaryDirectory() as root:
        proc = subprocess.Popen([sys.executable, '-m', 'sat_sim.agent_cli', 'serve',
            '--port', str(port), '--runs-root', root + '/runs', '--artifacts-root', root + '/api',
            '--log-level', 'warning'])
        try:
            url = f'http://127.0.0.1:{port}/assets/workbench-v2.html'
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError('Test server failed to start')
                try:
                    with urlopen(url, timeout=1):
                        break
                except OSError:
                    time.sleep(.1)
            yield url
        finally:
            proc.terminate()
            proc.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8139)
    parser.add_argument('--chrome', required=True)
    parser.add_argument('--csv', required=True, type=Path)
    args = parser.parse_args()
    curves_path = args.csv.with_name(args.csv.stem + '-curves.csv')
    with (local_server(args.port) as url, sync_playwright() as pw,
          args.csv.open('w', newline='', encoding='utf-8') as output,
          curves_path.open('w', newline='', encoding='utf-8') as curves):
        points = csv.writer(curves)
        points.writerow(['device','parameter','level','signal','time_s','baseline','trial'])
        writer = csv.writer(output)
        writer.writerow(['device', 'parameter', 'value', 'level', 'signal', 'time_s', 'baseline', 'trial', 'max_abs_delta'])
        browser = pw.chromium.launch(executable_path=args.chrome, headless=True)
        for device, cases in CASES.items():
            for key, value in [(None, None), *cases.items()]:
                print(device, key, flush=True)
                page = browser.new_page()
                try:
                    forms = capture(page, url, device, key, value)
                finally:
                    page.close()
                if key:
                    for level, form in enumerate(forms):
                        sent = form['parameters']['values']
                        parent_key = {'max_motor_torque_nm': 'rw_max_torque_nm',
                                      'damping_nms': 'rw_viscous_friction_nms'}.get(key, key)
                        if level and key in ('gyro_scale','accel_scale','gyro_bias_rad_s','accel_bias_m_s2'):
                            parent_key = 'imu_' + key
                        received = ([sent[parent_key + '_' + axis] for axis in 'xyz']
                                    if level and key in ('gyro_bias_rad_s', 'accel_bias_m_s2')
                                    else sent[parent_key if level else key])
                        assert received == value, (key, level, received, value)
                rows = [simulate(form, device, i) for i, form in enumerate(forms)]
                native = dict(forms[0])
                native['parameters'] = {'values': {**native['parameters']['values'], 'physics_backend': 'basilisk_native'}}
                rows.append(simulate(native, device, 0))
                if key is None:
                    baseline = rows
                    continue
                for i, trial in enumerate(rows):
                    if device == 'wheel':
                        signals = ['adcs.reaction_wheel.speed_rad_s_0' if i in (0, 3) else 'adcs.rw.speed_rad_s_0']
                    else:
                        sensor = 'accel' if 'accel' in key else 'gyro'
                        unit = 'rad_s' if sensor == 'gyro' else 'm_s2'
                        signals = [f'adcs.imu.{sensor}_{a}_{unit}' if i in (0, 3) else
                                   f'adcs.sensor.{sensor}_measured_{unit}_{a}' for a in 'xyz']
                    delta, signal, t, a, b = max(
                        (abs(row[s] - baseline[i][t][s]), s, t, baseline[i][t][s], row[s])
                        for t, row in trial.items() for s in signals)
                    writer.writerow([device, key, json.dumps(value), ('component','adcs','spacecraft','component_native')[i], signal,t,a,b,delta])
                    level = ('component','adcs','spacecraft','component_native')[i]
                    for timestamp, row in trial.items():
                        points.writerow([device,key,level,signal,timestamp,baseline[i][timestamp][signal],row[signal]])
                    output.flush()
                    assert delta > 1e-12, (key, i, 'no physical difference')
        browser.close()


if __name__ == '__main__':
    main()
