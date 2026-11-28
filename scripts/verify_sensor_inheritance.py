# 用途：Compare archived sensor measurements after editing hardware and numbered installations.
# 参数：--chrome、--csv、--port
# 输出：对照结果及指定的验证记录
"""Compare archived sensor measurements after editing hardware and numbered installations."""
import argparse
import csv
import json
import math
import os
from pathlib import Path

from playwright.sync_api import sync_playwright
from verify_component_page_inheritance import capture, local_server
from verify_replay_curve_pairs import run


LEVELS = ('component', 'adcs', 'spacecraft')
MODELS = ('subsystem.adcs_unified_native.v1', 'whole_spacecraft.unified_native.v1')
# For the FOV comparison both detectors initially see an oblique solar direction.
NORMAL = [math.sqrt(.5), math.sqrt(.5), 0.]
CASES = {
    'star_tracker': {
        'star_tracker_noise_std_arcsec': (600., 'star_tracker_noise_std_arcsec'),
        'star_tracker_earth_occlusion_half_fov_deg': (10., None),
        'second_star_tracker_mount_roll_deg': (50., None),
        'second_star_tracker_noise_std_arcsec': (600., None),
    },
    'magnetometer': {
        'bias_t': ([.00001, -.00002, .00003], 'magnetometer_bias_tesla'),
        'axis_scale': ([1.5]*3, 'magnetometer_scale_factor'),
        'second_magnetometer_mount_yaw_deg': (30., None),
        'second_magnetometer_bias_tesla_x': (.00002, None),
    },
    'sun_sensor': {
        'n_hat_b': ([-1., 0., 0.], 'sun_sensor_normal_b'),
        'fov_rad': (.05, 'sun_sensor_fov_deg'),
        'sun_sensor_scale_factor': (1.7, None),
        'sun_sensor_bias_normalized': (.2, None),
        'sun_sensor_kelly_factor': (.7, None),
        'sun_sensor_max_output': (.1, None),
        'sun_sensor_min_output': (1.2, None),
        'second_sun_sensor_normal_b': ([1., 0., 0.], None),
        'second_sun_sensor_scale_factor': (1.7, None),
    },
}


def field(page, key):
    return page.locator(f'[name="parameters.values.{key}"]')


def edit(page, key, value):
    element = field(page, key)
    if not element.is_visible():
        for button in page.locator('#physicalFields .part-tabs button').all():
            button.click()
            if element.is_visible():
                break
    if element.evaluate("e => e.tagName") == 'SELECT':
        element.select_option(json.dumps(value))
    else:
        element.fill(json.dumps(value))


def collect(browser, url, device, key, variant, mapping):
    second = key.startswith('second_')
    def configure(page, level):
        if level == 0:
            if device == 'star_tracker' and key == 'star_tracker_noise_std_arcsec':
                edit(page, 'physics_backend', 'basilisk_native')
                page.wait_for_function("""() => document.querySelector('[name="parameters.values.star_tracker_noise_std_arcsec"]')?.max === '3600'""")
            if device == 'sun_sensor':
                edit(page, 'n_hat_b', NORMAL)
            if key == 'star_tracker_earth_occlusion_half_fov_deg' or (device == 'sun_sensor' and not mapping and not second):
                settings = page.locator('.installed-settings')
                settings.locator(':scope > summary').click()
                settings.locator('details summary').first.click()
                if variant is not None:
                    edit(page, key, variant)
            elif mapping and variant is not None:
                edit(page, key, variant)
        elif level == 1 and (second or key == 'star_tracker_earth_occlusion_half_fov_deg'):
            page.locator('#editModelParameters').click()
            group = page.get_by_label('参数类别')
            if second:
                group.select_option(value='姿控装机与定姿')
                edit(page, 'installed_' + device + 's', 2)
            if key == 'star_tracker_earth_occlusion_half_fov_deg' or 'mount_' in key or 'normal_b' in key or key == 'second_sun_sensor_scale_factor':
                group.select_option(value='敏感器安装姿态')
                page.get_by_label('选择装机').select_option(device + ('/2' if second else '/1'))
                if key == 'star_tracker_earth_occlusion_half_fov_deg':
                    edit(page, 'star_tracker_mount_pitch_deg', -85.)
                elif key.startswith('second_sun_sensor'):
                    normal = variant if key == 'second_sun_sensor_normal_b' and variant else (
                        [-1, 0, 0] if key == 'second_sun_sensor_normal_b' else NORMAL)
                    for axis, component in zip('xyz', normal):
                        edit(page, 'second_sun_sensor_normal_b_' + axis, component)
                elif variant is not None:
                    edit(page, key, variant)
            if second and 'mount_' not in key and 'normal_b' not in key and variant is not None:
                group.select_option(label='第二台敏感器标定')
                page.get_by_label('标定对象').select_option(device)
                edit(page, key, variant)
            page.locator('#closePhysics').click()
    with browser.new_page() as page:
        forms = capture(page, url, device, None, None, configure)
    rows = {}
    for level, (form, model) in enumerate(zip(forms, (f'component.{device}.v1', *MODELS))):
        if level == 0 and not mapping:
            continue
        values = form['parameters']['values']
        if variant is not None:
            expected = variant
            name = mapping if level and mapping else key
            if level and (key in ('n_hat_b','bias_t','second_sun_sensor_normal_b')):
                assert [values[name+'_'+a] for a in 'xyz'] == expected
            else:
                if level and key == 'axis_scale':
                    expected = variant[0]
                if level and key == 'fov_rad':
                    expected = math.degrees(variant)
                if isinstance(expected, (float, int)):
                    assert math.isclose(values[name], expected, rel_tol=1e-13), (level, name, values[name], expected)
                else:
                    assert values[name] == expected, (level, name, values.get(name), expected)
        if level and second:
            assert values['installed_'+device+'s'] == 2
        rows[level] = run(model, values, {'duration_s': 4., 'sample_s': .5, 'step_s': .5})
    return rows


def signals(device, key, level):
    second = key.startswith('second_')
    if device == 'sun_sensor':
        return ['adcs.sun_sensor.intensity' if level == 0 else
                ('adcs.sun_sensor_2' if second else 'adcs.sun_sensor') + '.cosine_output']
    if device == 'magnetometer':
        return [((f'adcs.magnetometer.field_{a}_t' if not level else
                  f'adcs.magnetometer_2.field_sensor_t_{a}' if second else
                  f'adcs.magnetometer.measured_body_tesla_{a}')) for a in 'xyz']
    if 'occlusion' in key:
        return ['adcs.star_tracker.valid']
    if not level:
        return ['adcs.star_tracker.sigma_' + a for a in 'xyz']
    return [('adcs.star_tracker_2.q' if second else 'adcs.star_tracker.q') + str(i) for i in range(4)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chrome', required=True)
    parser.add_argument('--csv', required=True, type=Path)
    parser.add_argument('--port', type=int, default=8147)
    args = parser.parse_args()
    os.environ['NO_PROXY'] = '127.0.0.1,localhost'
    with local_server(args.port) as url, sync_playwright() as pw, args.csv.open('w', newline='') as output:
        browser = pw.chromium.launch(executable_path=args.chrome)
        writer = csv.writer(output)
        writer.writerow(['device','parameter','level','signal','time_s','baseline','trial'])
        for device, cases in CASES.items():
            for key, (value, mapping) in cases.items():
                print(device, key, flush=True)
                baseline = collect(browser, url, device, key, None, mapping)
                trial = collect(browser, url, device, key, value, mapping)
                for level, rows in trial.items():
                    ref = baseline[level]
                    assert rows.keys() == ref.keys()
                    delta, signal = max((max(abs(row[s]-ref[t][s]) for t,row in rows.items()), s)
                                        for s in signals(device, key, level))
                    assert delta > 1e-12, (device,key,level,signal,delta)
                    for t,row in rows.items():
                        writer.writerow([device,key,LEVELS[level],signal,t,ref[t][signal],row[signal]])
                output.flush()
        browser.close()


if __name__ == '__main__':
    main()
