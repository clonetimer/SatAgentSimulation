import {createAnalysis} from './twin-analysis.js';
const $=id=>document.getElementById(id);
const all=sel=>[...document.querySelectorAll(sel)];
const domains=['physical','simulation'];
const wheelFields=[0,1,2].flatMap(i=>[
  ['rw_viscous_friction_nms_'+i,(i+1)+' 号轮黏性摩擦系数（N·m·s/rad）',0,.01,0,0,[.00005,.00004,.00003][i],[.00014,.0001,.00006][i]],
  ['rw_coulomb_friction_nm_'+i,(i+1)+' 号轮库仑摩擦力矩（N·m）',0,.01,0,0,[.0004,.0006,.0002][i],[.0016,.0014,.0006][i]]
]);
wheelFields.push(['controller_p','姿控微分增益',.001,100,30,30,32,36]);
const wheelKeys=wheelFields.map(f=>f[0]);
const wheelRamp=()=>mode.value==='wheel_ramp';
const wheelChannel=k=>k.startsWith('rw_')?'adcs.rw.'+k.slice(3):'adcs.'+k;
const wheelMetrics=wheelFields.map(([key,label])=>key==='controller_p'?[wheelChannel(key),'微分增益',4]:
  [wheelChannel(key),label.replace('摩擦系数','').replace('摩擦力矩','').replace('（N','（μN'),3,1e6]);
const fields=[
  ['altitude_km','圆轨道高度（km）',200,36000,500,500],
  ['inclination_deg','倾角（°）',0,180,35,35],
  ['spacecraft_mass_kg','整星质量（kg）',1,2000,100,100],
  ['propellant_kg','初始推进剂（kg，0 不装机）',0,100,0,0],
  ['initial_pointing_error_deg','初始指向误差（°）',0,60,10,8],
  ['temperature_c','电池初温（°C）',-53.15,46.85,16,16.85],
  ['soc_percent','初始荷电状态（%）',0,100,60,62],
  ['battery_capacity_wh','电池容量（Wh）',.001,100000,145,160],
  ['solar_efficiency','太阳电池阵效率',.001,1,.28,.28],
  ['payload_specific_heat_j_kg_k','载荷比热容（J/(kg·K)）',1,3000,600,600],
  ['solar_panel_structure_conductance_w_k','太阳阵至结构热导（W/K）',0,20,2,2],
  ['rw_viscous_friction_nms','飞轮黏性摩擦系数（N·m·s/rad）',0,.01,0,0],
  ...wheelFields,
  ['controller_k','姿控比例增益',.001,100,3.5,3.5],
  ['battery_heater_power_w','加热功率（W）',0,100,12,12],
];
const states={ready:'待启动',starting:'初始化双域',running:'同步运行',paused:'已暂停',sealed:'归档回放',interrupted:'中断回放'};
const editor=$('editor'),form=$('config'),input=k=>form.elements.namedItem(k);
let catalog=[],task,frames=[],cursor=0,observer,epoch=0,poll,playback,working=false;
const archived=()=>['sealed','interrupted'].includes(task?.state);
const active=t=>['starting','running','paused'].includes(t.state);
async function api(path='',body){
  const r=await fetch('/twins'+path,body===undefined?{cache:'no-store'}:{
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const value=await r.json();
  if(!r.ok)throw Error(typeof value.detail==='string'?value.detail:'请核实参数范围、任务名称和运行时长');
  return value;
}
const analysis=createAnalysis(api);
function error(e){
  $('error').hidden=!e;
  $('error').textContent=e?.message||'';
}
const parameterGroups=new Map();
for(const [key,label,min,max] of fields){
  const group=['altitude_km','inclination_deg','spacecraft_mass_kg','propellant_kg','initial_pointing_error_deg'].includes(key)?'轨道与整星初态':
    ['soc_percent','battery_capacity_wh','solar_efficiency'].includes(key)?'电源':
    ['temperature_c','payload_specific_heat_j_kg_k','solar_panel_structure_conductance_w_k','battery_heater_power_w'].includes(key)?'热控':'姿控与反作用轮';
  if(!parameterGroups.has(group)){
    const block=document.createElement('details');
    block.innerHTML='<summary>'+group+'</summary>';
    block.append($('params').firstElementChild.cloneNode(true));
    parameterGroups.set(group,block);
    $('params').append(block);
  }
  const row=document.createElement('div');
  row.className='row';
  row.innerHTML='<span>'+label+'</span>'+domains.map((side,i)=>
    '<input name="'+side+'.'+key+'" type="number" required step="any" aria-label="'+(i?'仿真域':'物理域')+label+'" min="'+min+'" max="'+max+'">').join('');
  parameterGroups.get(group).append(row);
}
$('params').firstElementChild.replaceWith(Object.assign(document.createElement('h3'),{textContent:'双域初态与参数'}));
let recordings=[];
const recording=()=>recordings.find(r=>r.id===input('source').value);
const streaming=()=>input('source').value==='stream';
const fileMode=()=>input('source').value==='upload'||!!recording();
function appendRecording(r){
  input('source').add(new Option('文件 · '+r.name+' · '+r.id.slice(0,6),r.id));
}
$('recordTemplate').href='data:text/csv;charset=utf-8,'+encodeURIComponent([
  'time_s,orbit.position_m_x,orbit.position_m_y,orbit.position_m_z,attitude.truth.quaternion_BN_q0,attitude.truth.quaternion_BN_q1,attitude.truth.quaternion_BN_q2,attitude.truth.quaternion_BN_q3,eps.battery_soc',
  ...Array.from({length:5},(_,i)=>[i/2,6878137,3118*i,2183*i,1,0,0,0,.62].join(','))
].join('\n'));
$('recordFile').onchange=async()=>{
  const picker=$('recordFile'),file=picker.files[0];
  if(!file)return;
  $('formError').textContent='';
  $('save').disabled=picker.disabled=input('source').disabled=true;
  try{
    if(file.size>16*1024*1024)throw Error('文件超过 16 MiB');
    const r=await api('/recordings',{name:file.name,text:await file.text()});
    if(!recordings.some(x=>x.id===r.id)){recordings.unshift(r);appendRecording(r)}
    input('source').value=r.id;
    input('duration').value=Math.floor((r.frames-1)/2);
    sourceChanged();hints();
  }catch(e){$('formError').textContent=e.message}
  finally{picker.value='';$('save').disabled=picker.disabled=input('source').disabled=false}
};
function sourceChanged(){
  const rec=recording(),file=fileMode();
  $('params').classList.toggle('fromFile',file||streaming());
  $('pushHint').hidden=!streaming();
  $('domainHelp').hidden=file||streaming();
  $('recordBox').hidden=!file;
  $('recordPicker').hidden=$('inputs').disabled;
  $('recordInfo').textContent=rec?rec.frames+' 帧 · 文件起点 '+rec.origin+' s · '+rec.channels.length+' 个连续信号 · '+(rec.wheel?'支持逐轮辨识':'仅作双域对照'):'请选择本地遥测文件';
  if(rec&&!$('inputs').disabled)input('duration').value=Math.min(+input('duration').value,Math.floor((rec.frames-1)/2));
  for(const opt of mode.options)opt.disabled=(file||streaming())&&opt.value!=='off'&&!(opt.value==='wheel_ramp'&&rec?.wheel);
  if(mode.selectedOptions[0]?.disabled)mode.value='off';
  if(file)input('sensorMode').value='ideal';
  const selected=catalog.find(t=>t.id===input('source').value);
  for(const [key,,,,,fallback] of fields){
    const control=input('physical.'+key);
    control.readOnly=streaming()||file||!!selected;
    if(selected)control.value=(selected.config.physical[key]??fallback)*(key===heatKey&&mode.value==='thermal_ramp'?3:1);
  }
  if(selected&&!$('inputs').disabled)input('duration').value=Math.min(+input('duration').value,Math.floor(selected.last/2));
}
const mode=input('calibrate_heater');
const groups={capacity:{battery_capacity_wh:130},solar:{solar_efficiency:.23},
  thermal:{payload_specific_heat_j_kg_k:800,solar_panel_structure_conductance_w_k:4},
  attitude:{rw_viscous_friction_nms:.00005,controller_k:4.5}};
groups.joint=Object.assign({},...Object.values(groups));
for(const [k,label,min,max,,,,end] of wheelFields){
  const el=document.createElement('label');
  el.innerHTML=label.replace('（','终值（')+(k==='controller_p'?'终值':'')+
    '<input name="'+k+'" type="number" min="'+min+'" max="'+max+'" step="any" required value="'+end+'">';
  input('controller_k').closest('label').before(el);
}
const attitudeKeys=['rw_viscous_friction_nms','controller_k'];
const attitudeRamp=()=>mode.value==='attitude_ramp';
const rampFields=()=>['start_s','end_s',...(wheelRamp()?[...wheelKeys,"controller_k"]:attitudeRamp()?attitudeKeys:mode.value==='thermal_ramp'?['capacity_j_k','conductance_w_k']:['capacity_wh','efficiency'])];
const heatKey='payload_specific_heat_j_kg_k';
function heatUnits(){
  const asCapacity=mode.value==='thermal_ramp';
  for(const side of domains){
    const el=input(side+'.'+heatKey);
    const label=asCapacity?'载荷热容（J/K）':'载荷比热容（J/(kg·K)）';
    el.closest('.row').firstElementChild.textContent=label;
    el.setAttribute('aria-label',(side==='physical'?'物理域':'仿真域')+label);
    el.min=asCapacity?3:1;el.max=asCapacity?9000:3000;
  }
}
function hints(){
  const heat=mode.value==='thermal_ramp';
  const power=mode.value==='power'||heat||attitudeRamp()||wheelRamp();
  for(const k of [...wheelKeys,attitudeKeys[0]]){
    const hide=k===attitudeKeys[0]?wheelRamp():!wheelRamp();
    for(const side of domains){
      const el=input(side+'.'+k);
      el.closest('.row').hidden=el.disabled=hide;
    }
  }
  $('measurementMode').hidden=!wheelRamp()||fileMode();
  input('start_s').closest('.grid').hidden=fileMode();
  $('rampValues').hidden=fileMode();
  const noisy=wheelRamp()&&input('sensorMode').value==='noisy';
  $('mcRun').hidden=$('studyRun').hidden=!noisy||$('inputs').disabled;
  $('sensorSettings').disabled=$('sensorSettings').hidden=!noisy;
  $('rampHint').textContent=noisy?'按采样时刻对齐收到的遥测。延迟会推后验证和生效时间。复用归档时按本次测量设置重新采样。':wheelRamp()?'每 0.5 秒按线性进度更新逐轮参数。用同一段内两个采样点分离黏性与库仑摩擦，按最近 4 帧预测。前 4 秒用于辨识与验证。':'物理域参数从初值线性变化至终值。前 4 秒用于辨识和验证，持续校准每 0.5 秒根据最近 4 帧预测下一帧。请保持两域初态与光照条件一致。';
  heatUnits();
  for(const k of [...wheelKeys,...attitudeKeys,'capacity_j_k','conductance_w_k','efficiency','capacity_wh']){
    input(k).closest('label').hidden=input(k).disabled=!rampFields().includes(k);
  }
  $('powerExample').textContent=wheelRamp()?'填入 20 秒逐轮示例':attitudeRamp()?'填入 20 秒姿控示例':heat?'填入 20 秒热控示例':'填入 20 秒退化示例';
  $('ramp').hidden=$('ramp').disabled=!power;
  $('powerExample').hidden=!!input('source').value||$('inputs').disabled;
  const source=catalog.find(t=>t.id===input('source').value);
  const schedule=wheelRamp()?source?.config.wheel_ramp:attitudeRamp()?source?.config.attitude_ramp:heat?source?.config.thermal_ramp:source?.config.ramp;
  for(const k of rampFields()){
    input(k).readOnly=fileMode()||!!source;
    if(schedule)input(k).value=schedule[k];
  }
  if(fileMode())$('rampHint').textContent='逐帧读取文件中的轮速和力矩，仿真域独立演算。';
  $('heatHint').hidden=mode.value!=='on';
  $('fitHint').hidden=!groups[mode.value];
  $('example').hidden=!!input('source').value||$('inputs').disabled;
  const longWheels=wheelRamp()&&input('tracking').value==='continuous'&&!input('source').value;
  input('duration').max=$('multiPass').value==='multi'?14400:longWheels?28800:3600;
  $('branchPolicy').hidden=!longWheels||fileMode();
  $('longWheelHint').hidden=!longWheels;
  input('duration').min=power?6:groups[mode.value]?5:2;
}
input('sensorMode').onchange=hints;
input('tracking').onchange=hints;
mode.onchange=()=>{
  for(const side of domains){
    const el=input(side+'.'+heatKey);
    const factor=(mode.value==='thermal_ramp'?3:1)/(el.max==='9000'?3:1);
    if(el.value)el.value=Number((+el.value*factor).toPrecision(14));
  }
  hints();
};
input('source').onchange=()=>{sourceChanged();hints()};
$('powerExample').onclick=()=>{
  const heat=mode.value==='thermal_ramp';
  const initial=wheelRamp()?{...Object.fromEntries(wheelFields.map(f=>[f[0],f[6]])),controller_k:4.5}:attitudeRamp()?{rw_viscous_friction_nms:.00005,controller_k:4.5}:heat?{[heatKey]:2400,solar_panel_structure_conductance_w_k:3}:{battery_capacity_wh:150,solar_efficiency:.26};
  for(const [key,,,,,v] of fields){
    input('physical.'+key).value=initial[key]??v;
    input('simulation.'+key).value=heat&&key===heatKey?3*v:v;
  }
  input('duration').value=20;
  for(const k of rampFields())input(k).value=input(k).defaultValue;
};
$('example').onclick=()=>{
  for(const [key,,,,,v] of fields){
    input('physical.'+key).value=groups[mode.value][key]??v;
    input('simulation.'+key).value=v;
  }
  input('duration').value=Math.max(5,+input('duration').value);
};
function multiMode(changed){
  const fast=$('multiPass').value==='multi';
  $('transferMode').disabled=fast;
  if(fast){$('transferMode').value='off';$('transferHint').hidden=$('retryConfig').hidden=true}
  $('multiHint').hidden=!fast;
  $('queueMode').querySelector('[value=radio]').disabled=fast;
  input('duration').max=fast?14400:3600;
  if(changed){
    input('duration').value=fast?11600:60;
    $('branchPolicy').hidden=$('longWheelHint').hidden=true;
    if(fast){
      input('source').value='';mode.value='off';$('queueMode').value='dual';if($('ackHint'))$('ackHint').hidden=true;
      for(const side of domains){
        input(side+'.altitude_km').value=500;input(side+'.inclination_deg').value=35;
      }
      sourceChanged();hints();
    }
  }
}
$('multiPass').onchange=()=>multiMode(true);
$('transferMode').onchange=()=>{
  const pair=$('transferMode').value==='pair';
  $('transferHint').hidden=$('retryConfig').hidden=!pair;
  if(!pair)return;
  mode.value='wheel_ramp';mode.onchange();
  input('tracking').value='continuous';
  input('branchPolicy').value='demand';
  input('duration').value=Math.max(60,+input('duration').value);
  for(const side of domains){
    input(side+'.propellant_kg').value=1;
    input(side+'.initial_pointing_error_deg').value=.2;
  }
  hints();
};
const thermalNames={heater:'蓄电池加热器失效',radiator:'散热器性能下降',conductance:'蓄电池至结构热导退化',probe:'蓄电池测点偏差'};
function loadThermalEvents(events=[]){
 loadDeviceEvents($('thermalRows'),thermalNames,events);
}
const payloadNames={shutdown:'载荷停机',rate_loss:'数据生成率下降',angle_bias:'离轴角测量偏差',drop:'采集丢帧'};
$('payloadExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();input('tracking').value='continuous';
 input('branchPolicy').value='demand';input('duration').value=Math.max(30,+input('duration').value);
 loadPlan({timeline:[[0,'standby'],[1,'observation'],[15,'standby'],[18,'observation'],[28,'standby']],commands:[]});
 loadDeviceEvents($('payloadRows'),payloadNames,[
   {kind:'shutdown',start:9,duration:3},
   {kind:'rate_loss',start:4,duration:18,rise:3,percent:40},
   {kind:'angle_bias',start:6,duration:17,bias_deg:.5},
   {kind:'drop',start:7,duration:18,every:3}]);
 hints();
};
const propNames={thrust_loss:'额定推力下降',valve_closed:'阀门卡闭',isp_loss:'比冲退化',leak:'推进剂泄漏'};
$('propExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 $('transferMode').value='pair';$('transferMode').onchange();
 loadDeviceEvents($('propRows'),propNames,[
   {kind:'thrust_loss',start:15,duration:6,rise:2,percent:30},
   {kind:'valve_closed',start:17,duration:1.5},
   {kind:'isp_loss',start:39,duration:5,rise:2,percent:20},
   {kind:'leak',start:16,duration:27,grams_s:.5}]);
};
const commNames={tx_loss:'发射机射频功率下降',outage:'星地下行链路中断',storage:'存储分区访问异常'};
$('commExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();input('tracking').value='continuous';
 input('branchPolicy').value='demand';input('duration').value=Math.max(30,+input('duration').value);
 $('queueMode').value='radio';$('queueMode').dispatchEvent(new Event('change'));
 loadDeviceEvents($('commRows'),commNames,[
   {kind:'tx_loss',start:6,duration:13,rise:4,percent:75},
   {kind:'outage',start:9,duration:4},
   {kind:'storage',start:12,duration:6,partition:'1',access:'read'}]);
 hints();
};
function loadDeviceEvents(root,names,events=[]){
 root.replaceChildren();
 for(const [kind,title] of Object.entries(names)){
   const box=document.createElement('div'),event=events.find(e=>e.kind===kind);
   box.className='cols';box.dataset.kind=kind;
   box.innerHTML='<label>'+title+'<select><option value="">不注入</option><option value="on">启用</option></select></label>';
   const toggle=box.querySelector('select');
   toggle.value=event?'on':'';
   const params=[['start','开始时刻（秒）',0],['duration','持续时间（秒）','']];
   if(kind==='angle_bias')params.push(['bias_deg','测量偏差（°）',.5]);
   if(kind==='drop')params.push(['every','每隔多少帧丢 1 帧（含丢失帧）',3]);
   if(kind==='leak')params.push(['grams_s','泄漏速率（g/s）',.5]);
   if(kind==='storage'){
     box.insertAdjacentHTML('beforeend','<label>存储分区<select data-key="partition"><option value="1">1 号分区</option><option value="2">2 号分区</option><option value="both">全部分区</option></select></label><label>异常类型<select data-key="access"><option value="read">禁止读取</option><option value="write">禁止写入</option><option value="both">禁止读写</option></select></label>');
     for(const f of box.querySelectorAll('select[data-key]'))f.value=event?.[f.dataset.key]??f.value;
   }
   if(kind==='radiator'){
     box.insertAdjacentHTML('beforeend','<label>散热器全程控制<select data-key="deployment"><option value="auto">自动</option><option value="deploy">保持展开</option></select></label>');
     box.querySelector('[data-key]').value=event?.deployment??'auto';
   }
   if(kind==='probe')params.push(['bias','测温偏差（°C）',12]);
   if(['radiator','conductance','rate_loss','tx_loss','thrust_loss','isp_loss'].includes(kind))params.push(['rise','变化时间（秒）',5],['percent','下降幅度（%）',40]);
   for(const [key,label,value] of params){
     const el=document.createElement('label'),f=document.createElement('input');
     el.textContent=label;f.type='number';f.dataset.key=key;f.required=key!=='duration';
     f.min=key==='duration'?.5:0;f.step=key==='percent'?'any':.5;
     if(key==='percent'){f.min=0.01;f.max=kind==='isp_loss'?99.99:100;}
     if(key==='every'){f.min=1;f.max=100000;f.step=1;}
     if(key==='bias_deg'){f.min=-180;f.max=180;f.step='any';}
     if(key==='grams_s'){f.min=.001;f.max=10;f.step='any';}
     if(key==='bias'){f.min=-100;f.max=100;f.step='any';}
     if(key==='duration')f.placeholder='保持到结束';
     f.value=event?.[key]??value;el.append(f);box.append(el);
   }
   toggle.onchange=()=>box.querySelectorAll('[data-key]').forEach(f=>{f.disabled=f.parentElement.hidden=!toggle.value});
   toggle.onchange();root.append(box);
 }
}
$('thermalExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();input('tracking').value='continuous';
 input('branchPolicy').value='demand';input('duration').value=Math.max(30,+input('duration').value);
 for(const side of ['physical','simulation']){
   input(side+'.temperature_c').value=7;
   input(side+'.battery_heater_power_w').value=65;
 }
 loadThermalEvents([{kind:'heater',start:4,duration:5},
   {kind:'radiator',deployment:'deploy',start:3,duration:18,rise:5,percent:40},
   {kind:'conductance',start:6,duration:16,rise:8,percent:60},
   {kind:'probe',start:12,duration:5,bias:12}]);
 hints();
};
const epsNames={solar:'太阳电池阵效率下降',capacity:'蓄电池容量衰减',resistance:'蓄电池内阻增长',trip:'配电支路跳闸'};
function loadPowerEvents(events=[]){
 const root=$('epsRows');
 root.replaceChildren();
 for(const [kind,title] of Object.entries(epsNames)){
   const box=document.createElement('div'),event=events.find(e=>e.kind===kind);
   box.className='cols';box.dataset.kind=kind;
   box.innerHTML='<label>'+title+'<select><option value="">不注入</option><option value="on">启用</option></select></label>';
   const toggle=box.querySelector('select');
   toggle.value=event?'on':'';
   const params=[['start','开始时刻（秒）',0],['duration','持续时间（秒）','']];
   if(kind==='trip'){
     box.insertAdjacentHTML('beforeend','<label>跳闸支路<select data-key="branch"><option value="payload">载荷</option><option value="comm">数传</option><option value="adcs">姿控</option><option value="heater">加热器</option></select></label>');
     box.querySelector('[data-key]').value=event?.branch??'payload';
     params.push(['delay','恢复延时（秒）',0]);
   }else params.push(['rise','变化时间（秒）',5],['percent',kind==='resistance'?'增长幅度（%）':'下降幅度（%）',20]);
   for(const [key,label,value] of params){
     const el=document.createElement('label'),f=document.createElement('input');
     el.textContent=label;f.type='number';f.dataset.key=key;f.required=key!=='duration';
     f.min=key==='duration'?.5:0;f.step=key==='percent'?'any':.5;
     if(key==='percent')f.max=({solar:100,capacity:99,resistance:500})[kind];
     if(key==='duration')f.placeholder='保持到结束';
     f.value=event?.[key]??value;el.append(f);box.append(el);
   }
   toggle.onchange=()=>box.querySelectorAll('[data-key]').forEach(f=>{f.disabled=f.parentElement.hidden=!toggle.value});
   toggle.onchange();root.append(box);
 }
}
$('epsExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();input('tracking').value='continuous';
 input('branchPolicy').value='demand';input('duration').value=Math.max(30,+input('duration').value);
 loadPowerEvents([{kind:'solar',start:3,duration:17,rise:5,percent:97},
  {kind:'capacity',start:4,duration:18,rise:10,percent:15},
  {kind:'resistance',start:5,duration:18,rise:10,percent:100},
  {kind:'trip',start:8,duration:5,delay:3,branch:'payload'}]);
 hints();
};
function loadSensors(events=[]){
 const root=$('sensorRows');
 root.replaceChildren();
 const names={star:'星敏感器掉测',gyro:'陀螺偏置突变',sun:'太阳敏感器掉测',sun_drift:'太阳敏感器偏置漂移',mag:'磁强计掉测',mag_drift:'磁强计偏置漂移'};
 for(const kind of Object.keys(names)){
   const box=document.createElement('div'), e=events.find(x=>x.kind===kind);
   box.className='cols';
   box.dataset.kind=kind;
   box.innerHTML='<label>'+names[kind]+'<select><option value="">不注入</option><option value="on">启用</option></select></label>'+
    '<label>开始时刻（秒）<input type="number" data-key="start" min="0" step=".5" required></label>'+
    '<label>持续时间（秒）<input type="number" data-key="duration" min=".5" step=".5" placeholder="保持到结束"></label>'+
    (['gyro','mag_drift'].includes(kind)?'<label>测量轴<select data-key="axis"><option value="x">X 轴</option><option value="y">Y 轴</option><option value="z">Z 轴</option></select></label>':'')+
    (kind.endsWith('_drift')?'<label>增长时间（秒）<input type="number" data-key="rise" min=".5" step=".5" required></label><label>偏置终值（'+(kind==='mag_drift'?'μT':'°')+'）<input type="number" data-key="bias" min="-10" max="10" step="any" required></label>':'')+
    (kind==='gyro'?'<label>偏置突变量（°/s）<input type="number" data-key="bias" min="-10" max="10" step="any" required></label>':'');
   const select=box.querySelector('select'),fields=box.querySelectorAll('[data-key]');
   select.value=e?'on':'';
   for(const f of fields)f.value=e?.[f.dataset.key]??({start:0,axis:'x',bias:.05,rise:5}[f.dataset.key]??'');
   select.onchange=()=>fields.forEach(f=>{f.disabled=f.parentElement.hidden=!select.value});
   select.onchange();root.append(box);
 }
}
function readEventsFrom(root){
 return [...$(root).children].filter(b=>b.querySelector('select').value).map(b=>{
   const event={kind:b.dataset.kind};
   for(const f of b.querySelectorAll('[data-key]'))if(f.value!=='')event[f.dataset.key]=f.tagName==='SELECT'?f.value:+f.value;
   return event;
 });
}
$('sensorExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();input('tracking').value='continuous';
 input('branchPolicy').value='demand';input('duration').value=Math.max(30,+input('duration').value);
 loadSensors([{kind:'star',start:6,duration:8},{kind:'gyro',start:10,duration:10,axis:'y',bias:.15}]);
 hints();
};
$('vectorExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();input('tracking').value='continuous';
 input('branchPolicy').value='demand';input('duration').value=Math.max(30,+input('duration').value);
 loadSensors([{kind:'sun',start:6,duration:6},{kind:'mag',start:9,duration:6},
  {kind:'sun_drift',start:4,duration:15,rise:10,bias:1},{kind:'mag_drift',start:5,duration:16,rise:12,axis:'y',bias:2}]);
 hints();
};
function loadEvents(events=[]){
 const root=$('eventRows');
 root.replaceChildren();
 for(let wheel=1;wheel<=3;wheel++){
   const box=document.createElement('div'),e=events.find(x=>x.wheel===wheel);
   box.className='cols';
   box.innerHTML='<label>反作用轮 '+wheel+'<select><option value="">不注入</option><option value="motor">电机失效</option><option value="jam">卡滞</option><option value="drag">摩擦退化</option></select></label>';
   const select=box.querySelector('select');
   select.value=e?.kind??'';
   for(const [key,label,value] of [['start','开始时刻（秒）',0],['duration','持续时间（秒）',''],['rise','增长时间（秒）',5],['peak','附加黏性摩擦峰值（N·m·s/rad）',.0001]]){
     const el=document.createElement('label');
     el.textContent=label;
     const field=document.createElement('input');
     field.type='number';field.dataset.key=key;field.step=key==='peak'?'any':'.5';
     field.min=key==='start'||key==='peak'?0:.5;
     if(key==='peak')field.max=.01;
     field.required=key!=='duration';field.value=e?.[key]??value;
     if(key==='duration')field.placeholder='保持到结束';
     el.append(field);box.append(el);
   }
   select.onchange=()=>box.querySelectorAll('input').forEach(field=>{
     const extra=['rise','peak'].includes(field.dataset.key);
     field.parentElement.hidden=field.disabled=!select.value||(extra&&select.value!=='drag');
   });
   select.onchange();root.append(box);
 }
}
function readEvents(){
 return Array.from($('eventRows').children,(box,i)=>{
   const e={wheel:i+1,kind:box.querySelector('select').value};
   for(const f of box.querySelectorAll('input'))if(!f.disabled&&f.value!=='')e[f.dataset.key]=+f.value;
   return e;
 }).filter(e=>e.kind);
}
$('eventExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();input('tracking').value='continuous';
 input('branchPolicy').value='demand';input('duration').value=Math.max(30,+input('duration').value);
 loadEvents([{wheel:1,kind:'motor',start:6,duration:6},{wheel:2,kind:'drag',start:4,duration:16,rise:10,peak:.0001},{wheel:3,kind:'jam',start:15,duration:2}]);
 hints();
};
const planModes={standby:'待机',observation:'观测',downlink:'数传',safe:'安全'};
function addEvent(id,t,op){
 const root=$(id), row=document.createElement('div');
 row.className='toolbar';
 row.innerHTML='<label>时刻（秒）<input required type="number" min="0" step=".5"></label><label>动作<select></select></label><button type="button">移除</button>';
 row.querySelector('input').value=t??(root.children.length?+root.lastElementChild.querySelector('input').value+1:1);
 const select=row.querySelector('select');
 const actions=id==='timeline'?planModes:{pause:'暂停时间线',resume:'恢复时间线',cancel:'取消时间线',...planModes,inertialPoint:'惯性指向'};
 for(const [key,label] of Object.entries(actions))select.add(new Option(label,key));
 if(op)select.value=op;
 row.querySelector('button').onclick=()=>row.remove();
 root.append(row);
}
function loadPlan(domain){
 for(const id of ['timeline','commands']){
   $(id).replaceChildren();
   for(const [t,op] of domain?.[id]??[])addEvent(id,t,op);
 }
}
$('addStep').onclick=()=>addEvent('timeline');
$('addCommand').onclick=()=>addEvent('commands');
$('planExample').onclick=()=>{
 $('multiPass').value='normal';multiMode(false);
 mode.value='wheel_ramp';mode.onchange();
 input('tracking').value='continuous';input('branchPolicy').value='demand';
 input('duration').value=Math.max(26,+input('duration').value);
 loadPlan({timeline:[[1,'observation'],[10,'downlink'],[16,'standby']],commands:[[6,'pause'],[8,'standby'],[12,'resume']]});
 hints();
};
function configure(existing=false){
  const cfg=existing?task.config:null;
  form.reset();
  loadPlan(cfg?.simulation);
  loadEvents(cfg?.simulation?.wheel_events);
  loadSensors(cfg?.simulation?.sensor_events);
  loadDeviceEvents($('payloadRows'),payloadNames,cfg?.simulation?.payload_events);
  loadDeviceEvents($('propRows'),propNames,cfg?.simulation?.prop_events);
  loadDeviceEvents($('commRows'),commNames,cfg?.simulation?.comm_events);
  loadThermalEvents(cfg?.simulation?.thermal_events);
  loadPowerEvents(cfg?.simulation?.power_events);
  $("multiPass").value=cfg?.simulation.multi_pass?"multi":"normal";multiMode(false);
  $("transferMode").value=cfg?.simulation.short_transfer?"pair":"off";
  $("transferHint").hidden=$("retryConfig").hidden=!cfg?.simulation.short_transfer;
  $("retryPolicy").value=cfg?.simulation.recovery_policy??"stop";
  const queue=$("queueMode");
  queue.querySelector('[value="radio"]').disabled=$("multiPass").value==="multi";
  if(!$("ackHint")){
    const note=document.createElement("small");
    note.id="ackHint";
    queue.parentElement.append(note);
    queue.addEventListener("change",()=>{
      note.hidden=!["ack","radio"].includes(queue.value);
      note.textContent=queue.value==="radio"
        ?"1 号站 0～25 秒，2 号站 25～60 秒。启动延时 5 秒，附加损耗 38 dB，最高档 QPSK 3/4。每队列预存 2 Mbit。"
        :"初始模式为数传。每包 256 bit，轮询发送，窗口 4 包，确认延时 0.8 秒，超时 2 秒。";
    });
  }
  queue.value=cfg?.simulation.radio_pass?"radio":cfg?.simulation.ack_queue?"ack":cfg?.simulation.dual_queue?"dual":"single";
  queue.dispatchEvent(new Event("change"));
  input('branchPolicy').value=cfg?.on_demand?'demand':'pool';
  analysis.configure(cfg);
  $('wheelMethod').value=cfg&&!cfg.adaptive_wheels?'fixed':'adaptive';
  const refs=$('mcReference');
  refs.replaceChildren(new Option('重新校准',''));
  const seen=new Set();
  for(const {config:c,state,last,id} of catalog){
    if(c.mc_first==null||c.mc_reference||state!=='sealed'||last!==2*c.duration||
        c.measurement.seed>=c.mc_first+30||seen.has(c.study_id))continue;
    seen.add(c.study_id);
    refs.add(new Option('沿用归档系数 · '+c.name+'（原种子 '+c.mc_first+'–'+(c.mc_first+59)+'）',id));
  }
  if(cfg?.mc_reference)refs.value=cfg.mc_reference;
  input('sensorMode').value=cfg?.measurement?'noisy':'ideal';
  for(const [k,v] of Object.entries(cfg?.measurement??{}))input(k).value=v;
  mode.value=cfg?.wheel_tracking?'wheel_ramp':cfg?.attitude_tracking?'attitude_ramp':cfg?.thermal_tracking?'thermal_ramp':cfg?.power_tracking?'power':cfg?.fit_group||(cfg?.calibrate_heater?'on':'off');
  const schedule=cfg?.wheel_ramp??cfg?.attitude_ramp??cfg?.thermal_ramp??cfg?.ramp;
  if(schedule)for(const k of rampFields())input(k).value=schedule[k];
  if(schedule)input('tracking').value=cfg.wheel_tracking??cfg.attitude_tracking??cfg.thermal_tracking??cfg.power_tracking;
  input('source').replaceChildren(new Option('模拟物理星',''),new Option('导入本地遥测文件…','upload'),new Option('接收实时遥测','stream'));
  recordings.forEach(appendRecording);
  for(const t of catalog)if(['sealed','interrupted'].includes(t.state)&&!t.config.stream&&!t.config.recording&&t.last>=4)
    input('source').add(new Option(t.config.name+' · '+t.last/2+' s · '+t.id.slice(0,6),t.id));
  if(cfg)for(const k of ['name','duration','source','gain','cutoff'])input(k).value=cfg[k]??'';
  if(cfg?.stream)input('source').value='stream';
  if(cfg?.recording)input('source').value=cfg.recording;
  for(const [key,,,,a,b] of fields)domains.forEach((side,i)=>{
    input(side+'.'+key).value=(cfg?.[side][key]??(i?b:a))*(key===heatKey&&cfg?.thermal_tracking?3:1);
  });
  $('inputs').disabled=existing;
  $('save').hidden=existing;$('clone').hidden=!existing;
  $('formError').textContent='';
  sourceChanged();
  for(const section of $('inputs').querySelectorAll('details'))section.open=false;
  hints();editor.showModal();
  editor.querySelector('.formBody').scrollTop=0;
  $('findParam').value='';findField();editor.scrollTop=0;
}
$('clone').onclick=()=>{
  $('inputs').disabled=false;$('save').hidden=false;$('clone').hidden=true;
  hints();input('name').value=input('name').value.slice(0,58)+' · 副本';
};
$('create').onclick=()=>configure();
$('inspect').onclick=()=>configure(true);
form.addEventListener('invalid',e=>{
 for(let p=e.target.parentElement;p!==form;p=p.parentElement)if(p.tagName==='DETAILS')p.open=true;
},true);
let matchIndex=0;
function findField(next=false){
 const term=$('findParam').value.trim().toLowerCase();
 const items=term?[...$('inputs').querySelectorAll('label,.row')].filter(el=>{
   if(el.closest('[hidden]')||!el.querySelector('input,select'))return false;
   const name=el.matches('.row')?el.firstElementChild.textContent:
     [...el.childNodes].filter(n=>n.nodeType===3||n.nodeName==='SPAN').map(n=>n.textContent).join('');
   const aliases=name.replace('初温','初始温度').replace('荷电状态','电量').replace('太阳电池阵','太阳阵');
   return [name,aliases].some(s=>s.toLowerCase().includes(term));
 }):[];
 editor.querySelector('.found')?.classList.remove('found');
 matchIndex=next&&items.length?(matchIndex+1)%items.length:0;
 $('fieldMatchCount').textContent=!term?'':items.length?(matchIndex+1)+' / '+items.length:'未找到';
 $('findNext').disabled=items.length<2;
 const hit=items[matchIndex];
 if(!hit)return;
 for(let p=hit.parentElement;p&&p!==editor;p=p.parentElement)if(p.matches('details'))p.open=true;
 hit.classList.add('found');
 hit.scrollIntoView({block:'center'});
}
$('findNext').onclick=()=>findField(true);
$('findParam').oninput=()=>findField();
$('findParam').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();findField(true)}};
$('close').onclick=()=>editor.close();
form.onsubmit=async e=>{
  e.preventDefault();
  if($('inputs').disabled)return;
  if(fileMode()&&!recording()){$('formError').textContent='请先导入遥测文件';return}
  const cfg={fit_group:groups[mode.value]?mode.value:null,calibrate_heater:input('calibrate_heater').value==='on',name:input('name').value.trim(),duration:+input('duration').value,
    recording:recording()?.id??null,stream:streaming(),source:fileMode()||streaming()?null:input('source').value||null,gain:+input('gain').value,cutoff:input('cutoff').value===''?null:+input('cutoff').value};
  const thermal=mode.value==='thermal_ramp';
  if(mode.value==='power'||thermal||attitudeRamp()||wheelRamp()){
    cfg[wheelRamp()?'wheel_tracking':attitudeRamp()?'attitude_tracking':thermal?'thermal_tracking':'power_tracking']=input('tracking').value;
    if(wheelRamp()&&input('sensorMode').value==='noisy'){
      cfg.adaptive_wheels=$('wheelMethod').value==='adaptive';
      cfg.measurement=Object.fromEntries([...$('sensorSettings').querySelectorAll('input')].map(el=>[el.name,+el.value]));
    }
    if(!cfg.recording&&!cfg.source)cfg[wheelRamp()?'wheel_ramp':attitudeRamp()?'attitude_ramp':thermal?'thermal_ramp':'ramp']=Object.fromEntries(rampFields().map(k=>[k,+input(k).value]));
  }
  for(const side of domains)cfg[side]=Object.fromEntries(fields.filter(([k])=>!input(side+'.'+k).disabled).map(([key])=>[key,+input(side+'.'+key).value]));
  if(thermal)for(const side of domains)cfg[side][heatKey]/=3;
  for(const side of domains){
    for(const id of ['timeline','commands'])cfg[side][id]=Array.from($(id).children,row=>[+row.querySelector('input').value,row.querySelector('select').value]);
    cfg[side].wheel_events=readEvents();
    cfg[side].sensor_events=readEventsFrom('sensorRows');
    cfg[side].payload_events=readEventsFrom('payloadRows');
    cfg[side].prop_events=readEventsFrom('propRows');
    cfg[side].comm_events=readEventsFrom('commRows');
    cfg[side].thermal_events=readEventsFrom('thermalRows');
    cfg[side].power_events=readEventsFrom('epsRows');
    cfg[side].short_transfer=$("transferMode").value==="pair";
    cfg[side].dual_queue=$("queueMode").value!=="single";
    cfg[side].recovery_policy=cfg[side].short_transfer?$('retryPolicy').value:'stop';
    cfg[side].radio_pass=$("queueMode").value==="radio";
    cfg[side].ack_queue=cfg[side].radio_pass||$("queueMode").value==="ack";
  }
  for(const side of domains)cfg[side].multi_pass=$("multiPass").value==="multi";
  if(!$('branchPolicy').hidden && input('branchPolicy').value==='demand')cfg.on_demand=true;
  Object.assign(cfg,analysis.settings());
  if(cfg.recording||cfg.stream)cfg.physical={};
  $('save').disabled=true;
  try{
    if(e.submitter===$('mcRun'))return await runStudy(cfg,true);
    if(e.submitter===$('studyRun'))return await runStudy(cfg);
    const saved=await api('',cfg);
    editor.close();
    await list(saved.id);
  }catch(e){if(editor.open)$('formError').textContent=e.message;else error(e)}
  finally{$('save').disabled=false}
};

let view='attitude',models=[],sceneVersion=0,controller;
const hosts=all('.space');
function clearScene(){
  ++sceneVersion;
  controller?.abort();
  for(const model of models)model?.dispose();
  models=[];
  hosts.forEach(h=>h.replaceChildren());
}
function linkCamera(i){
  const model=models[i],peer=models[1-i];
  if(model&&peer)peer.setCameraView(model.cameraView());
}
async function mount(){
  clearScene();
  const id=sceneVersion;
  controller=new AbortController();
  const signal=controller.signal;
  await Promise.all(hosts.map(async(host,i)=>{
    const fail=()=>{if(!signal.aborted)host.textContent='三维视图不可用，请检查浏览器图形加速'};
    try{
      let model;
      if(view==='attitude'){
        const {mountLiveAttitude}=await import('./live-attitude.js?v=twin1');
        if(signal.aborted)return;
        model=await mountLiveAttitude(host,fail,signal,true);
      }else{
        const {mountLiveEarth}=await import('./live-earth.js?v=twin1');
        if(signal.aborted)return;
        model=mountLiveEarth(host,fail);
      }
      if(id!==sceneVersion){model.dispose();return}
      if(view==='attitude')model.zoom(1.15);
      models[i]=model;
      for(const event of ['pointermove','wheel','keydown'])host.addEventListener(event,()=>linkCamera(i),{signal});
    }catch{fail()}
  }));
  if(id===sceneVersion){paint();linkCamera(0)}
}
$('reset').onclick=()=>{models.forEach(m=>{m?.reset();if(view==='attitude')m?.zoom(1.15)});linkCamera(0)};
for(const key of ['view','domain'])for(const button of all('button[data-'+key+']')){
  button.onclick=()=>{
    for(const b of all('button[data-'+key+']'))b.setAttribute('aria-pressed',String(b===button));
    if(key==='view'){view=button.dataset.view;if(frames.length)mount()}
    else document.querySelector('.views').dataset.domain=button.dataset.domain;
  };
}
const position=v=>[...'xyz'].map(a=>v['orbit.position_m_'+a]);
const attitude=v=>[0,1,2,3].map(i=>v['attitude.truth.quaternion_BN_q'+i]);
const norm=v=>Math.hypot(...v);
const metrics=[
  ['eps.loads.battery_thermostat_power_w','加热实耗（W）',2],
  ['eps.branch.total_power_w','总负载（W）',2],
  ['thermal.battery_temp_c','电池温度（°C）',5],
  ['eps.battery_soc','荷电状态（百分点）',6,100],
  ['eps.solar_array_power_w','发电（W）',3],
  ['thermal.payload_temp_c','载荷温度（°C）',6],
  ['thermal.node_conduction_net_solar_panel_w','太阳阵导热（W）',4],
  ['adcs.rw.actual_friction_torque_nm_0','1 号轮摩擦（mN·m）',5,1000],
  ['adcs.pointing_error_deg','指向误差（°）',6],
  ['eps.effective_battery_capacity_wh','容量（Wh）',4],
  ['eps.panel_efficiency','效率（百分点）',4,100],
  ['thermal.payload_capacity_j_k','热容（J/K）',3],
  ['thermal.solar_structure_conductance_w_k','热导（W/K）',5],
  ['thermal.solar_to_structure_w','太阳阵至结构（W）',5],
  ['thermal.payload_net_heat_w','载荷净热流（W）',6],
  ['adcs.rw.viscous_friction_nms','黏性摩擦（μN·m·s/rad）',4,1e6],
  ['adcs.controller_k','比例增益',5],
  ['adcs.rw.actual_speed_rad_s_0','1 号轮速（rad/s）',5],
  ['adcs.rw.actual_applied_torque_nm_0','1 号轮电机（mN·m）',5,1000],
  ...wheelMetrics
];
const shown={wheel:[19,20,21,22,23,24,16,25,8],attitude_ramp:[15,16,17,18,7,8],thermal_ramp:[11,12,5,13,14],power:[9,10,3,4],capacity:[3],solar:[4,3],thermal:[5,6],attitude:[7,8],joint:[3,4,5,6,7,8]};
const phases={off:'基准运行',watching:'等待出现偏差',sampling:'采样中',validating:'正在独立验证',accepted:'验证通过 · 下帧采用',active:'已生效',
  unavailable:'辨识条件不足 · 保留基准',rejected:'改善不足 · 保留基准',manual:'已手动回退',automatic:'误差增大 · 已自动回退'};
function paintPacket(frame){
  $('instrument').hidden=!frame.sample;
  if(!frame.sample)return;
  const packet=frame.received;
  $('packetTime').textContent=frame.missing_sample_s!=null?'未收到 '+frame.missing_sample_s+' s 帧 · 保持参数':packet?'采样 '+packet.t+' s · 收到 '+frame.t+' s · 测量对照':'等待首帧遥测';
  $('packetRows').replaceChildren();
  if(!packet)return;
  const source=frames[Math.round((packet.nominal_s??packet.t)*2)];
  const lag=source.sample.lag_ticks;
  const signals=[['adcs.pointing_error_deg','指向误差（°）',1],...[0,1,2].flatMap(i=>[
    ['adcs.rw.actual_speed_rad_s_'+i,(i+1)+' 号轮速（rad/s）',1],
    ['adcs.rw.actual_friction_torque_nm_'+i,(i+1)+' 号轮摩擦（μN·m）',1e6]])];
  $('packetRows').innerHTML=signals.map(([k,label,scale])=>'<tr><td>'+label+'</td>'+
    [lag?{[k]:source.physical["tick"+lag+"."+k]}:source.physical,source.sample.raw,packet.corrected].map(v=>'<td>'+Number((v[k]*scale).toPrecision(scale===1?7:6))+'</td>').join('')+'</tr>').join('');
}
function paintFit(frame){
  const fit=frame?.calibration;
  $('fit').hidden=!fit;
  $('simulation').querySelector('small').textContent=fit?.group?(fit.phase==='active'?'校准模型':'基准模型'):task.config.calibrate_heater?'在线校准':'名义模型';
  if(!fit)return;
  paintPacket(frame);
  const first=task.config.mc_first;
  const calibrated=first!=null&&task.config.measurement.seed<first+30;
  $('intervalNote').textContent=fit.ci_scale?(calibrated?'独立种子校准':'过程噪声与弱激励扩张 · 未做种子校准')+'。仅统计生效帧，保持期间按观测年龄扩张。':'原局部线性区间，仅统计生效帧。';
  if(fit.process_noise){
    $('intervalNote').textContent+=' 自适应过程噪声。';
    for(const change of ['start','stop']){
      const events=fit.wheel_changes.filter(e=>e.change===change);
      if(events.length)$('intervalNote').textContent+=events.map(e=>e.wheel).join('、')+' 号轮摩擦'+(change==='start'?'开始变化':'趋稳')+' · 检测于 '+events[0].detected_s+' s。';
    }
  }
  $('uncertainty').hidden=!fit.coverage||fit.mode==='off';
  if(fit.coverage)$('bounds').innerHTML=Object.entries(fit.coverage).map(([k,[hits,n]])=>{
    const [,label,,scale=1]=wheelMetrics[wheelKeys.indexOf(k)]??metrics[16];
    const limits=fit.ci95[k]?.map(v=>Number((v*scale).toPrecision(5)))??['—','—'];
    return '<tr><td>'+label+'</td><td>'+limits.join('</td><td>')+'</td><td>'+(n?hits+'/'+n+' · '+(100*hits/n).toFixed(1)+'%':'—')+'</td></tr>';
  }).join('');
  $('fitTitle').textContent=fit.group?'模型在线校准':'加热器在线校准';
  $('identified').hidden=!fit.group;
  $('count').closest('.delta').hidden=!!fit.group;
  const back=document.querySelector('[data-act=rollback]');
  back.hidden=!['validating','accepted','active','watching'].includes(fit.phase)||!active(task);
  if(fit.group){
    const heat=fit.group==='thermal'&&!!fit.mode;
    const wheel=fit.group==='wheel';
    const attitude=fit.group==='attitude'&&!!fit.mode;
    const power=!!fit.mode;
    $('initialHead').textContent=power?'物理域':'初值';
    $('estimateHead').textContent=power?(fit.mode==='continuous'?'下帧预测':'辨识值'):'辨识值';
    const time=fit.rollback_s??fit.confirmed_s;
    $('fitState').textContent=(time==null?'':time+' s · ')+phases[fit.phase];
    $('quality').textContent=fit.confidence==null?'独立验证 '+fit.validation_frames+' / 3 帧':
      '验证置信分 '+(fit.confidence*100).toFixed(1)+'% · 按验证帧归一化误差降幅计算';
    if(power){
      $('fitTitle').textContent=(wheel?'逐轮摩擦与姿控 · ':attitude?'姿控时变 · ':heat?'热控时变 · ':'电源退化 · ')+({off:'不校准',once:'单次校准',continuous:'持续校准'})[fit.mode];
      $('quality').textContent=fit.mode==='off'?'保持仿真域初值':fit.validation_frames<3?
        '独立验证 '+fit.validation_frames+' / 3 帧':
        '近 3 帧置信分 '+(fit.confidence==null?'—':(fit.confidence*100).toFixed(1)+'%')+
        (wheel||attitude?' · 按三轮轮速、力矩和指向误差计算':heat?' · 按载荷温度和太阳阵导热流计算':' · 按荷电状态与发电功率的归一化误差降幅计算');
      if(fit.dropped!=null)$('quality').textContent+=' · 累计丢帧 '+fit.dropped;
      if(frame.sample)$('quality').textContent+=' · 含噪遥测，延迟 '+task.config.measurement.delay_s+' s';
      if(wheel&&fit.held?.length&&fit.phase==='active')$('quality').textContent+=' · 激励不足，保持'+
        [...new Set(fit.held.map(k=>k.startsWith('rw_')?(+k.slice(-1)+1)+' 号轮':'姿控增益'))].join('、');
      if(fit.rollback_s!=null)$('quality').textContent+=' · 回退后停止更新，保留末次结果';
    }
    $('coefficients').innerHTML=Object.keys(fit.applied).map(k=>{
      const fmt=v=>v==null?'—':Number(v.toPrecision(6));
      if(wheel){
        const [key,label,,scale=1]=wheelMetrics[wheelKeys.indexOf(k)]??metrics[16];
        const display=x=>x==null?'—':fmt(x*scale);
        return '<tr><td>'+label+'</td><td>'+display(frame.physical[key])+'</td><td>'+
          display(fit.estimate[k])+'</td><td>'+display(fit.applied[k])+'</td></tr>';
      }
      if(attitude){
        const drag=k===attitudeKeys[0];
        const v=frame.physical[drag?'adcs.rw.viscous_friction_nms':'adcs.controller_k'];
        const display=x=>x==null?'—':fmt(x*(drag?1e6:1));
        return '<tr><td>'+(drag?'黏性摩擦（μN·m·s/rad）':'比例增益')+'</td><td>'+display(v)+'</td><td>'+
          display(fit.estimate[k])+'</td><td>'+display(fit.applied[k])+'</td></tr>';
      }
      if(heat){
        const cap=k==='capacity_j_k';
        const v=frame.physical[cap?'thermal.payload_capacity_j_k':'thermal.solar_structure_conductance_w_k'];
        return '<tr><td>'+(cap?'热容（J/K）':'热导（W/K）')+'</td><td>'+fmt(v)+'</td><td>'+
          fmt(fit.estimate[k])+'</td><td>'+fmt(fit.applied[k])+'</td></tr>';
      }
      if(power){
        const cap=k==='battery_capacity_wh';
        const v=frame.physical[cap?'eps.effective_battery_capacity_wh':'eps.panel_efficiency'];
        const display=x=>x==null?'—':fmt(x*(cap?1:100));
        return '<tr><td>'+(cap?'容量（Wh）':'效率（%）')+'</td><td>'+display(v)+'</td><td>'+
          display(fit.estimate[k])+'</td><td>'+display(fit.applied[k])+'</td></tr>';
      }
      return '<tr><td>'+fields.find(f=>f[0]===k)[1]+'</td><td>'+fmt(task.config.simulation[k])+
        '</td><td>'+fmt(fit.estimate[k])+'</td><td>'+fmt(fit.applied[k])+'</td></tr>';
    }).join('');
  }else{
  const watts=v=>v==null?'—':Number(v.toFixed(3))+' W';
  $('fitState').textContent=fit.rejected?'更新未确认':fit.requested_w!=null?'已提交 · 等待模型确认':
    fit.confirmed_s!=null?fit.confirmed_s+' s 已生效':!fit.usable?'等待通电加热':
    fit.samples<3?'正在采样':Math.abs(fit.estimate_w-fit.applied_w)<=.01?'功率一致':'未更新';
  $('count').textContent=fit.samples;
  $('estimate').textContent=watts(fit.estimate_w);
  $('applied').textContent=watts(fit.applied_w);
  }
  $('errors').innerHTML=(shown[task.config.attitude_tracking?"attitude_ramp":task.config.thermal_tracking?"thermal_ramp":fit.group]??[0,1,2,3]).map(i=>metrics[i]).map(([key,label,digits,scale=1])=>{
    const rmse=side=>{
      const m=frame.stats[key];
      return m.n?(Math.sqrt(m[side]/m.n)*scale).toFixed(digits):'—';
    };
    return '<tr><td>'+label+'</td><td>'+rmse('baseline')+'</td><td>'+rmse('simulation')+'</td></tr>';
  }).join('');
}
function accumulate(f,prev){
  f.stats={};
  for(const [k] of metrics){
    const s=f.stats[k]={...(prev?.stats[k]??{n:0,baseline:0,simulation:0})};
    if(![f.physical[k],f.baseline[k],f.simulation[k]].every(Number.isFinite))continue;
    s.n++;
    for(const side of ['baseline','simulation'])s[side]+=(f[side][k]-f.physical[k])**2;
  }
}
function paint(){
  const frame=frames[cursor];
  analysis.paint(frame,frames);
  paintFit(frame);
  $('time').textContent=frame?frame.t.toFixed(2)+' s':'';
  $('sequence').textContent=frame?'同步原始帧 #'+frame.sequence:'等待原始帧';
  if(frame?.source_sequences){
    const [a,b]=frame.source_sequences;
    $('sequence').textContent='同步帧 #'+frame.sequence+' · '+(a===b?'源包 #'+a:'插值 #'+a+'–'+b)+' · '+frame.source_time_s+' s';
  }else if(frame?.source_time_s!=null)$('sequence').textContent+=' · 文件时间 '+frame.source_time_s+' s';
  $('angle').textContent=$('distance').textContent='—';
  if(!frame){
    domains.forEach((side,i)=>{
      hosts[i].textContent=task.state==='ready'?'启动后显示原始帧':'等待双域同步';
      $(side).querySelector('output').textContent='';
    });
    return;
  }
  const q=domains.map(s=>attitude(frame[s])),r=domains.map(s=>position(frame[s]));
  const angle=2*Math.acos(Math.min(1,Math.abs(q[0].reduce((a,v,j)=>a+v*q[1][j],0))/(norm(q[0])*norm(q[1]))))*180/Math.PI;
  const distance=norm(r[0].map((x,j)=>x-r[1][j]));
  if(Number.isFinite(angle))$('angle').textContent=angle.toFixed(3)+'°';
  if(Number.isFinite(distance))$('distance').textContent=distance<1000?distance.toFixed(1)+' m':(distance/1000).toFixed(3)+' km';
  domains.forEach((side,i)=>{
    const model=models[i],v=frame[side],light=v['orbit.eclipse_factor'];
    const text=view==='attitude'?'指向误差 '+(v['adcs.pointing_error_deg']?.toFixed(2)??'—')+'°':
      '地心距 '+(norm(r[i])/1000).toFixed(2)+' km';
    $(side).querySelector('output').textContent=text+'　·　'+(light==null?'光照缺测':light===0?'地影':light<1?'半影':'日照');
    if(!model)return;
    if(view==='attitude')model.update(q[i],light,0);
    else model.update(r[i],frames.slice(Math.max(0,cursor-60),cursor+1).map(f=>[f.t,...position(f[side])]),null);
  });
  $('cursor').value=cursor;
  $('prev').disabled=cursor===0;$('next').disabled=cursor===frames.length-1;
  observer?.seek(cursor);
}
function stopPlay(){clearInterval(playback);playback=null;$('play').textContent='播放'}
function seek(i){if(archived()&&frames[i]){cursor=i;paint()}}
$('cursor').oninput=e=>{stopPlay();seek(+e.target.value)};
$('prev').onclick=()=>{stopPlay();seek(cursor-1)};
$('next').onclick=()=>{stopPlay();seek(cursor+1)};
$('play').onclick=()=>{
  if(playback)return stopPlay();
  if(cursor===frames.length-1)seek(0);
  $('play').textContent='暂停';
  playback=setInterval(()=>{seek(cursor+1);if(cursor===frames.length-1)stopPlay()},500);
};
function show(){
  $('title').textContent=task.config.name;
  $('ingress').hidden=!task.config.stream;
  if(task.config.stream){
    const s=task.stream_status;
    const url=location.origin+'/twins/'+task.id+'/telemetry';
    $('pushUrl').value=$('rawStream').href=url;
    const state=archived()?'已归档':!s?.received?'等待遥测':s.next_seq<s.received?'等待补包':s.stale?'等待续传':'接收中';
    $('streamStatus').textContent=state+(s?' · 已收 '+s.received+' · 乱序 '+s.reordered+' · 重复 '+s.duplicates+(archived()?'':' · 待收 #'+s.next_seq):'');
  }
  $('state').textContent=states[task.state];
  $('physical').querySelector('small').textContent=task.config.stream?'实时遥测':task.config.recording?'文件 · '+(recordings.find(r=>r.id===task.config.recording)?.name??'遥测'):task.config.source?'归档物理轨迹':'模拟物理星';
  $('tasks').selectedOptions[0].textContent=label(task);
  $('create').disabled=working;
  const allowed={ready:['start'],running:['pause','stop'],paused:['resume','step','stop']};
  for(const b of all('[data-act]')){
    b.hidden=!allowed[task.state]?.includes(b.dataset.act);b.disabled=working;
  }
  $('replay').hidden=!archived()||!frames.length;
  $('cursor').max=Math.max(0,frames.length-1);
  if(task.error)error(Error(task.error));
  if(!frames.length){paint();return}
  if(!observer){
    const channels=task.config.stream?Object.keys(frames[0].physical):recordings.find(r=>r.id===task.config.recording)?.channels;
    const keys=Object.keys(frames[0].simulation).filter(k=>!channels||channels.includes(k));
    if(!TelemetryTwin.available(keys).length){if(!models.length&&!controller)mount();paint();return}
    $('chart').hidden=false;
    observer=TelemetryTwin.mount($('chart'),keys,{id:task.id,config:task.config,seek:i=>{stopPlay();seek(i)}});
    mount();
  }
  observer.load(frames.map(f=>({...f,values:f.simulation})),cursor);
  paint();
}
async function refresh(ticket,action){
  clearTimeout(poll);
  const key=task.id;
  try{
    if(action)await api('/'+key+'/'+action,{});
    do{
      const result=await api('/'+key+'?after='+(frames.length-1));
      if(ticket!==epoch)return;
      task=result.task;
      Object.assign(catalog.find(t=>t.id===key),task);
      for(const f of result.frames){
        if(f.sequence!==frames.length||f.t!==f.sequence*.5)throw Error('原始帧不连续');
        if(f.calibration)accumulate(f,frames.at(-1));
        frames.push(f);
      }
      if(task.last==null||frames.length>task.last)break;
      if(!result.frames.length)throw Error('归档缺帧');
    }while(true);
    cursor=archived()&&!action&&!observer?0:Math.max(0,frames.length-1);
    error(null);
  }catch(e){if(ticket===epoch)error(e)}
  finally{
    if(ticket===epoch){
      working=false;$('tasks').disabled=false;show();
      if(active(task))poll=setTimeout(()=>refresh(ticket),task.state==='paused'?1800:450);
    }
  }
}
async function select(key){
  stopPlay();clearTimeout(poll);clearScene();observer?.dispose();observer=null;
  controller=null;$('chart').hidden=true;frames=[];cursor=0;
  task=catalog.find(t=>t.id===key);
  analysis.reset(key,task.config,task.loop_snapshot||task.state==='ready'||active(task),task.energy_snapshot||task.state==='ready'||active(task));
  const group=task.config.study_id;
  $('study').hidden=!group;
  if(group)renderStudy(group).catch(error);
  $('tasks').value=key;working=false;$('tasks').disabled=false;
  history.replaceState(null,'','#'+key);
  show();
  await refresh(++epoch);
}
function label(t){return t.config.name+' · '+states[t.state]+' · '+t.id.slice(0,6)}
async function list(id){
  [catalog,recordings]=await Promise.all([api(),api('/recordings')]);
  $('empty').hidden=!!catalog.length;
  $('monitor').hidden=$('inspect').hidden=$('tasks').hidden=!catalog.length;
  $('tasks').replaceChildren(...catalog.map(t=>new Option(label(t),t.id)));
  if(catalog.length)await select((catalog.find(t=>t.id===id)||catalog.find(active)||catalog[0]).id);
}
$('tasks').onchange=e=>select(e.target.value);
for(const button of all('[data-act]'))button.onclick=()=>{
  if(working)return;
  working=true;$('tasks').disabled=true;show();refresh(++epoch,button.dataset.act);
};
const strategies={off:'不校准',once:'单次校准',continuous:'持续校准'};
async function runStudy(cfg,mc=false){
  const frozen=mc&&$('mcReference').value;
  if(frozen){
    const start=catalog.find(t=>t.id===frozen).config.mc_first;
    if(cfg.source)throw Error('沿用归档系数时请选择虚拟物理样机');
    if(cfg.measurement.seed<start+60&&cfg.measurement.seed+30>start)throw Error('验证种子与原批次重叠');
    cfg.mc_reference=frozen;
  }
  if(mc&&cfg.measurement.seed>2147483588)throw Error('起始种子需不大于 2147483588');
  if(cfg.measurement.seed>2147483645)throw Error('起始种子需不大于 2147483645');
  if(catalog.some(active))throw Error('请先结束运行中的任务');
  const group=Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
  editor.close();
  const status=$('studyProgress');
  status.hidden=false;
  $('create').disabled=$('inspect').disabled=true;
  let last;
  try{
    const first=cfg.measurement.seed;
    const options=mc?{continuous:strategies.continuous}:strategies;
    for(let i=0;i<(frozen?30:mc?60:3);i++)for(const [mode,title] of Object.entries(options)){
      const seed=first+(mc&&!frozen?(i+30)%60:i);
      const role=frozen?'泛化验证':mc?(i<30?'区间校准':'独立验证'):title;
      status.textContent='正在运行 · 种子 '+seed+' · '+role+' · 第 '+(mc?i%30+1:i+1)+(mc?' / 30 组':' / 3 组');
      const run=await api('',{...cfg,study_id:group,mc_first:mc?first:null,name:cfg.name.slice(0,40)+' · '+seed+' · '+role,
        measurement:{...cfg.measurement,seed},on_demand:false,wheel_tracking:mode});
      last=run.id;
      await api('/'+last+'/start',{});
      while(true){
        const item=(await api('/'+last+'?after='+2*cfg.duration)).task;
        if(item.state==='sealed'&&item.last===cfg.duration*2)break;
        if(!['running','starting'].includes(item.state))throw Error('对照中止，请检查归档');
        await new Promise(resolve=>setTimeout(resolve,650));
      }
    }
  }finally{
    status.hidden=true;
    $('create').disabled=$('inspect').disabled=false;
    if(last){await list(last);$('study').open=true}
  }
}
async function renderMonteCarlo(group,first,host){
  const runs=catalog.filter(t=>t.config.study_id===group&&t.state==='sealed'&&t.last===2*t.config.duration);
  const checks=runs.filter(t=>t.config.measurement.seed<first+30);
  let n=0,angle=0,backs=0,accepted=0;
  const stats={};
  for(const run of checks){
    if(task.config.study_id!==group)return;
    for(let after=-1;after<run.last;){
      const batch=(await api('/'+run.id+'?after='+after)).frames;
      if(!batch.length)throw Error('验证归档缺帧');
      for(const f of batch){
        const c=f.calibration;
        n++;angle+=c.error_deg**2;
        if(f.sequence===run.last){backs+=Number(c.rollback_s!=null);accepted+=Number(c.confirmed_s!=null)}
        for(const [k,e] of Object.entries(c.parameter_errors)){
          const s=stats[k]??={sq:0,count:0,width:[0,0],hits:[0,0]};
          s.sq+=e*e;
          if(!c.ci95[k])continue;
          s.count++;
          [c.previous_ci95[k],c.ci95[k]].forEach(([lo,hi],i)=>{
            const truth=f.physical[wheelChannel(k)];
            s.width[i]+=hi-lo;s.hits[i]+=Number(lo<=truth&&truth<=hi);
          });
        }
      }
      after=batch.at(-1).sequence;
    }
  }
  if(task.config.study_id!==group)return;
  const fmt=x=>Number(x.toPrecision(4));
  const links=rows=>rows.map(t=>'<a href="#'+t.id+'">'+t.config.measurement.seed+'</a>').join('　');
  let html='<p>独立验证 '+checks.length+' / 30 · 生效 '+accepted+' · 回退 '+backs+' · '+n+' 帧</p>';
  if(n)html+='<p>'+(task.config.adaptive_wheels?'自适应过程噪声':'固定过程噪声')+' · 双域指向误差差值均方根 '+fmt(Math.sqrt(angle/n))+'°。同一估计值的区间对照为局部线性 → 过程噪声区间。</p>'+
    '<table><tr><th>参数</th><th>均方根误差</th><th>覆盖率</th><th>平均全宽</th></tr>';
  for(const [k,s] of Object.entries(stats)){
    const [,label,,scale=1]=wheelMetrics[wheelKeys.indexOf(k)]??metrics[16];
    const pair=(a,fn)=>s.count?a.map(x=>fn(x/s.count)).join(' → '):'—';
    html+='<tr><td>'+label+'</td><td>'+fmt(Math.sqrt(s.sq/n)*scale)+'</td><td>'+pair(s.hits,x=>(100*x).toFixed(1)+'%')+'</td><td>'+pair(s.width,x=>fmt(x*scale))+'</td></tr>';
  }
  const ref=task.config.mc_reference;
  host.innerHTML=html+(n?'</table>':'')+'<p>验证种子 · '+links(checks)+'</p>'+
    (ref?'<a href="#'+ref+'">泛化验证 · 查看原系数归档</a>':'<details><summary>区间校准种子</summary>'+links(runs.filter(t=>t.config.measurement.seed>=first+30))+'</details>');
}
async function renderStudy(group){
  const host=$('studyResult');
  host.textContent='正在统计原始帧…';
  if(task.config.mc_first!=null)return renderMonteCarlo(group,task.config.mc_first,host);
  let html='';
  for(const [mode,title] of Object.entries(strategies)){
    const runs=catalog.filter(t=>t.config.study_id===group&&t.config.wheel_tracking===mode&&t.state==='sealed'&&t.last===2*t.config.duration);
    if(!runs.length)continue;
    let n=0,links=[],sum={},cover={};
    for(const run of runs){
      links.push('<a href="#'+run.id+'">'+run.config.measurement.seed+'</a>');
      for(let after=-1;after<run.last;){
        const batch=(await api('/'+run.id+'?after='+after)).frames;
        if(!batch.length)throw Error('对照归档缺帧');
        for(const f of batch){
          n++;
          const c=f.calibration;
          for(const [k,v] of Object.entries({...c.parameter_errors,angle:c.error_deg}))sum[k]=(sum[k]??0)+v*v;
          if(f.sequence===run.last)for(const [k,[h,total]] of Object.entries(c.coverage)){
            const a=cover[k]??=[0,0];a[0]+=h;a[1]+=total;
          }
        }
        after=batch.at(-1).sequence;
      }
    }
    html+='<h3>'+title+' · 种子 '+links.join('　')+'</h3><table><tr><th>参数</th><th>均方根误差</th><th>覆盖率</th></tr>';
    for(const [key,s] of Object.entries(sum)){
      const [,name,,scale=1]=key==='angle'?metrics[8]:wheelMetrics[wheelKeys.indexOf(key)]??metrics[16];
      const [hit,count]=cover[key]??[0,0];
      html+='<tr><td>'+name+'</td><td>'+Number((Math.sqrt(s/n)*scale).toPrecision(5))+'</td><td>'+(count?(100*hit/count).toFixed(1)+'%':'—')+'</td></tr>';
    }
    html+='</table>';
  }
  if(task.config.study_id===group)host.innerHTML=html||'尚无完整归档';
}
$('studyResult').onclick=e=>{if(e.target.hash){e.preventDefault();select(e.target.hash.slice(1))}};
list(location.hash.slice(1)).catch(error);

const activeSections=new Set();
const trackSection=new IntersectionObserver(entries=>{
 for(const e of entries){
   if(e.isIntersecting)activeSections.add(e.target.id);else activeSections.delete(e.target.id);
 }
 const active=[...$('twinJump').children].find(b=>activeSections.has(b.dataset.to));
 for(const b of $('twinJump').children){
   if(b===active)b.setAttribute('aria-current','location');else b.removeAttribute('aria-current');
 }
},{rootMargin:'-110px 0px -25% 0px'});
for(const button of $('twinJump').children){
 const target=$(button.dataset.to);
 trackSection.observe(target);
 const sync=()=>button.hidden=target.hidden;
 new MutationObserver(sync).observe(target,{attributes:true,attributeFilter:['hidden']});
 sync();
 button.onclick=()=>target.scrollIntoView({block:'start'});
}
document.getElementById('focusPair').onclick=({currentTarget:button})=>{
 const focus=button.getAttribute('aria-pressed')!=='true';
 button.setAttribute('aria-pressed',String(focus));
 button.textContent=focus?'退出专注':'专注对照';
 if(focus)$('pairStage').scrollIntoView({block:'start'});
 else $('sessionLine').scrollIntoView({block:'start'});
};

document.addEventListener('keydown',event=>{
 if(event.key==='Escape'&&!document.querySelector('dialog[open]')&&$('focusPair').getAttribute('aria-pressed')==='true'){
   $('focusPair').click();
 }
});
