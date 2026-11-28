# 用途：Check physical changes from browser-edited equipment forms against sealed run telemetry.
# 参数：--chrome、--csv、--device
# 输出：对照结果及指定的验证记录
"""Check physical changes from browser-edited equipment forms against sealed run telemetry."""
import argparse
import csv
import json
from pathlib import Path

from playwright.sync_api import sync_playwright
from verify_component_page_inheritance import local_server
from verify_replay_curve_pairs import run

BATTERY = ['eps.battery.soc', 'eps.battery_soc', 'eps.battery_soc']
SOLAR = ['eps.solar.array_power_w', 'eps.solar_power_w', 'eps.solar_array_power_w']
TEMP = ['thermal.node.temp_k', 'thermal.node.bus_temp_c', 'thermal.payload_temp_k']
CASES = [
    ('battery','charge_efficiency',.5, ('charge_efficiency','battery_charge_efficiency','battery_charge_efficiency'),BATTERY),
    ('battery','discharge_efficiency',.5, ('discharge_efficiency','battery_discharge_efficiency','battery_discharge_efficiency'),BATTERY),
    ('battery','min_soc',.61999, ('min_soc',)*3,BATTERY),
    ('battery','max_soc',.62001, ('max_soc',)*3,BATTERY),
    ('solar_panel','max_power_w',683.5, ('max_power_w','solar_power_w','solar_panel_area_m2'),SOLAR),
    ('solar_panel','efficiency',.42, ('efficiency','solar_efficiency','solar_efficiency'),SOLAR),
    ('pdu','loads_w',{'payload':25,'comm':20,'adcs':32,'heater':9,'bus':28},('loads_w','adcs_power_w','adcs_power_w'),
     ['eps.pdu.delivered_power_w','eps.adcs_load_enabled_w','eps.loads.adcs_power_w']),
    ('thermal_node','mass_kg',4., ('mass_kg','bus_thermal_capacity_j_k','payload_thermal_mass_kg'),TEMP),
    ('thermal_node','specific_heat_j_per_kg_k',1100., ('specific_heat_j_per_kg_k','bus_thermal_capacity_j_k','payload_specific_heat_j_kg_k'),TEMP),
    ('thermal_node','emissivity',.65, ('emissivity',None,'payload_thermal_emissivity'),TEMP),
    ('thermal_node','absorptivity',.5, ('absorptivity',None,'payload_thermal_absorptivity'),TEMP),
    ('thermal_node','surface_area_m2',.12, ('surface_area_m2',None,'payload_surface_area_m2'),TEMP),
    ('thermal_node','initial_temp_k',303., ('initial_temp_k','initial_bus_temp_c','initial_payload_temp_k'),TEMP),
]


def captured(page,url,device,key,value):
    system='thermal' if device=='thermal_node' else 'eps'
    forms=[]
    for i,route in enumerate((system+'/'+device,system,'')):
        page.goto(url+'#model'+('/'+route if route else ''))
        page.locator('#objectCreate:enabled').wait_for()
        if i==0:
            if device=='thermal_node':
                page.locator('[name="parameters.values.physics_backend"]').select_option(json.dumps('basilisk_native'))
                page.locator('[name="parameters.values.mass_kg"]').wait_for(state='attached')
                page.locator('#objectCreate:enabled').wait_for()
            edits = {key:value} if key else {}
            if device=='solar_panel':
                edits={'max_power_w':120., 'efficiency':.28, **edits}
            for name,v in edits.items():
                if device=='pdu' and name=='loads_w':
                    editor=page.get_by_role('group',name='支路功率（W）',exact=True)
                    if not editor.is_visible():
                        for button in page.locator('#physicalFields .part-tabs button').all():
                            button.click()
                            if editor.is_visible():break
                    for key,label in [('bus','平台'),('adcs','姿控'),('payload','载荷'),('comm','通信'),('heater','加热器')]:
                        editor.get_by_label(label,exact=True).fill(str(v[key]))
                    continue
                field=page.locator(f'[name="parameters.values.{name}"]').first
                if not field.is_visible():
                    for button in page.locator('#physicalFields .part-tabs button').all():
                        if button.is_visible():
                            button.click()
                            if field.is_visible(): break
                field.fill(json.dumps(v))
        page.locator('#objectCreate').click()
        with page.expect_response('**/tasks/parse',timeout=12000) as response:
            page.locator('#checkObject').click()
        r=response.value
        assert r.json()['ok'],r.json()
        forms.append(r.request.post_data_json['form_data']['parameters']['values'])
        page.locator('#dismissObject').click()
    return forms


def simulate(device,key,level,values):
    values=dict(values)
    if device=='thermal_node' and level==0:
        values['illumination_factor']=1.
    if device=='battery':
        charge=key in ('charge_efficiency','max_soc')
        if level==0:
            values.update(net_power_w=60. if charge else -60.,power_profile_w=[60. if charge else -60.])
        elif level==1:
            values.update(use_simple_solar_panel=False,solar_power_w=180. if charge else 0.)
        else:
            values.update(solar_panel_area_m2=2.5 if charge else .001)
    sys='subsystem.thermal.basic_lumped.v1' if device=='thermal_node' else 'subsystem.eps.unified_native.v1'
    return run((f'component.{device}.v1',sys,'whole_spacecraft.unified_native.v1')[level],values,{'duration_s':8.,'step_s':1.,'sample_s':1.})


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--chrome',required=True)
    parser.add_argument('--csv',required=True,type=Path)
    parser.add_argument('--device')
    args=parser.parse_args()
    with local_server(8157) as url,sync_playwright() as pw,args.csv.open('w',encoding='utf-8',newline='') as out:
        writer=csv.writer(out)
        writer.writerow(['component','parameter','scope','received_key','received_value','signal','time_s','baseline','trial'])
        browser=pw.chromium.launch(executable_path=args.chrome)
        bases={}
        for device,key,value,fields,signals in CASES:
            if args.device and args.device!=device:continue
            print(device,key,flush=True)
            if device not in bases:
                with browser.new_page() as page:bases[device]=captured(page,url,device,None,None)
            with browser.new_page() as page:forms=captured(page,url,device,key,value)
            for level,field in enumerate(fields):
                if not field:continue
                received=forms[level][field]
                expected=value
                if device=='pdu' and level:expected=value['adcs']
                if field=='solar_panel_area_m2':expected=value/1367.
                if field=='bus_thermal_capacity_j_k':expected=forms[0]['mass_kg']*forms[0]['specific_heat_j_per_kg_k']
                if field=='initial_bus_temp_c':expected=value-273.15
                assert received==expected,(device,key,level,expected,received)
                base=simulate(device,key,level,bases[device][level])
                trial=simulate(device,key,level,forms[level])
                signal=signals[level]
                assert base.keys()==trial.keys()
                assert any(abs(row[signal]-base[t][signal])>1e-10 for t,row in trial.items()), (key,level,signal,trial[sorted(trial)[-1]][signal])
                for t,row in trial.items():
                    writer.writerow([device,key,('component','subsystem','spacecraft')[level],field,json.dumps(received),signal,t,base[t][signal],row[signal]])
                out.flush()

if __name__=='__main__':main()
