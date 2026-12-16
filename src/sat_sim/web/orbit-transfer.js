const byId = id => document.getElementById(id);
const endpoint = '/workbench/orbit-transfers';
const form = byId('transferForm');
const method = byId('transferMethod');
const archive = byId('transferArchive');
const slider = byId('transferFrame');
const status = byId('transferStatus');
const canvas = byId('transferOrbit');
const axes = ['x', 'y', 'z'];
const burnNames = ['出发点火', '入轨点火'];
let activeRecord;
const planes = new Map();
for(const [key,label] of [['initial','初始'],['target','目标']]){
  for(const [suffix,title,max] of [['inclination_deg','倾角',180],['raan_deg','升交点赤经',359.999999]]){
    const input=document.createElement('input'),row=document.createElement('label');
    Object.assign(input,{type:'number',min:0,max,step:'any',value:0,required:true,name:key+'_'+suffix});
    row.append(label+title+'（°）',input);byId('planeInputs').append(row);
    planes.set(input.name,input);
  }
}
const engineFields = [
  ['spacecraft_mass_kg','星体质量（kg）',100,20,1,2000],
  ['propulsion_thruster_count','推力器数量',2,2,1,2],
  ['propulsion_thrust_n','单台推力（N）',1,50,0.000001,50],
  ['propulsion_isp_s','比冲（s）',200,350,1,5000],
  ['propulsion_tank_capacity_kg','贮箱容量（kg）',2,6,0.000001,100],
  ['propulsion_initial_propellant_kg','初始推进剂（kg）',1,5,0,100],
  ['tank_unusable_residual_kg','不可用余量（kg）',0,0,0,100],
  ['propulsion_min_pulse_s','最短点火时间（s）',.05,.05,.000001,10],
];
for (const [id,label,standard,,min,max] of engineFields) {
  const item = document.createElement('label');
  item.textContent = label;
  const input = document.createElement('input');
  Object.assign(input, {id,type:'number', min,max,step:id==='propulsion_thruster_count'?'1':'any',value:standard});
  item.append(input);
  byId('engineInputs').append(item);
}
function syncEngine() {
  const whole = byId('engineMode').value === 'whole';
  byId('gravityLabel').hidden=byId('gravity').disabled=!whole;
  byId('eventSettings').hidden=!whole;
  byId('eventFields').hidden=!byId('eventKind').value;
  byId('lossLabel').hidden=byId('loss').disabled=!whole||byId('eventKind').value!=='loss';
  byId('panelLinkLabel').hidden = byId('panelLink').disabled = !whole;
  byId('stepLabel').hidden = byId('transferStep').disabled = !whole;
  const finite = byId('engineMode').value!=='ideal';
  byId('engineHint').textContent=byId('engineMode').value==='whole'?
    '整星提前 480 s 调姿。指向误差 ≤ 0.05°、角速度 ≤ 0.005°/s 持续 3 s 才能按时点火。错过窗口即取消。':
    '仅用于本次转移，假设推力方向精确保持。单次点火最长 120 s。';
  byId('engineSettings').hidden = !finite;
  for (const [id] of engineFields) byId(id).disabled = !finite;
  byId('engineInfo').textContent = `星体 ${byId('spacecraft_mass_kg').value} kg · ${byId('propulsion_thruster_count').value} × ${byId('propulsion_thrust_n').value} N · 比冲 ${byId('propulsion_isp_s').value} s · 推进剂 ${byId('propulsion_initial_propellant_kg').value} kg`;
}
byId('enginePreset').addEventListener('change', event=>{
  const choice=event.target.value;
  if (choice !== 'custom') byId('panelLink').value = choice === 'high' ? 4 : 2;
  if (choice==='custom') byId('engineDetails').open=true;
  else for (const [id,,standard,high] of engineFields) byId(id).value=choice==='high'?high:standard;
  syncEngine();
});
byId('panelLink').addEventListener('input',()=>{byId('enginePreset').value='custom';});
byId('engineInputs').addEventListener('input',()=>{byId('enginePreset').value='custom';});
form.addEventListener('input',()=>{showStatus('');syncEngine();});

const formatter = new Intl.NumberFormat('zh-CN', { useGrouping: false, maximumFractionDigits: 6 });
const number = value => formatter.format(value);
const residual = value => value > 0 && value < 1e-4 ? value.toExponential(3) : number(value);
const position = frame => axes.map(axis => frame.values[`orbit.position_m_${axis}`]);
const velocity = frame => axes.map(axis => frame.values[`orbit.velocity_m_s_${axis}`]);
const earthHost=byId('transferEarth'), legend=byId('pathLegend');
let globe;
function drawPaths(){
  const {plan,frames}=activeRecord;
  const circle=(altitude,basis=[[1,0,0],[0,1,0]])=>Array.from({length:361},(_,i)=>{
    const a=i*Math.PI/180;
    return basis[0].map((x,k)=>(plan.earth_radius_m+altitude)*(x*Math.cos(a)+basis[1][k]*Math.sin(a)));
  });
  const series=[
    {title:'初始轨道',color:'#9bbaff',points:circle(plan.initial_altitude_m,plan.initial_basis)},
    {title:'目标轨道',color:'#cda8ff',points:circle(plan.target_altitude_m,plan.target_basis)},
    {title:'实际轨迹',color:'#7de4dc',points:frames.map(position)},
  ];
  if(plan.planned_positions_m) series.push({title:'计划轨迹',color:'#ffca7d',dashed:true,points:plan.planned_positions_m});
  globe.setPaths(series);
  legend.replaceChildren(...series.map(({title,color},index)=>{
    const label=document.createElement('label'),toggle=document.createElement('input');
    toggle.type='checkbox';toggle.checked=true;label.style.color=color;
    toggle.onchange=()=>globe.showPath(index,toggle.checked);
    label.append(toggle,title);
    return label;
  }));
}
function flatView(){
  globe?.dispose();globe=null;
  earthHost.hidden=legend.hidden=byId('resetEarth').hidden=true;
  canvas.hidden=canvas.nextElementSibling.hidden=false;
  byId('toggleEarth').textContent='三维地球';
  renderFrame();
}
byId('toggleEarth').onclick=async()=>{
  if(globe)return flatView();
  byId('toggleEarth').disabled=true;
  try{
    const {mountLiveEarth}=await import('./live-earth.js');
    earthHost.hidden=legend.hidden=byId('resetEarth').hidden=false;
    canvas.hidden=canvas.nextElementSibling.hidden=true;
    globe=mountLiveEarth(earthHost,flatView);
    byId('toggleEarth').textContent='平面轨迹';
    drawPaths();renderFrame();
  }catch{
    flatView();showStatus('无法加载三维地球，已切换到平面轨迹。',true);
  }finally{byId('toggleEarth').disabled=false}
};
byId('resetEarth').onclick=()=>{drawPaths();renderFrame()};

function setBusy(busy) {
  for (const element of form.elements) element.disabled = busy;
  archive.disabled = busy;
  if (!busy) syncEngine();
}

function showStatus(text, error = false) {
  status.textContent = text;
  status.toggleAttribute('data-error', error);
}

function syncMethod() {
  const isLambert = method.value === 'lambert';
  byId('lambertInputs').hidden = !isLambert;
  byId('transferFlightTime').required = isLambert;
  byId('transferPhase').required = isLambert;
}

async function request(url, options) {
  const response = await fetch(url, options);
  if (response.ok) return response.json();
  const data = await response.json().catch(() => null);
  const detail = data?.detail;
  if (typeof detail === 'string') throw new Error(detail);
  if (response.status === 422) throw new Error('请检查轨道、时间和推进参数，确保不可用余量 ≤ 推进剂质量 ≤ 贮箱容量。');
  throw new Error(`无法读取仿真数据（${response.status}）`);
}

function addOption(record, prepend = false) {
  const name = (record.plan.method === 'hohmann' ? '霍曼' : '兰伯特') + (record.plan.execution==='whole'?' · 整星':record.plan.engine?' · 有限推力':'');
  const height = `${number(record.plan.initial_altitude_m / 1000)} → ${number(record.plan.target_altitude_m / 1000)} km`;
  const timestamp = new Date(record.created_at).toLocaleString('zh-CN', {hour12: false});
  const option = new Option(`${name} · ${height} · ${timestamp}`, record.archive_id);
  if (prepend) archive.options[0].after(option);
  else archive.add(option);
}

function plot(frame) {
  const {clientWidth: width, clientHeight: height} = canvas;
  if (!width || !height) return;
  const density = Math.min(window.devicePixelRatio || 1, 2);
  const deviceWidth = Math.round(width * density);
  const deviceHeight = Math.round(height * density);
  if (canvas.width !== deviceWidth || canvas.height !== deviceHeight) {
    canvas.width = deviceWidth;
    canvas.height = deviceHeight;
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(density, 0, 0, density, width * density / 2, height * density / 2);
  ctx.clearRect(-width / 2, -height / 2, width, height);

  const {plan, frames} = activeRecord;
  const initial = plan.earth_radius_m + plan.initial_altitude_m;
  const target = plan.earth_radius_m + plan.target_altitude_m;
  const extent = Math.max(initial, target, ...frames.map(point => point.values['orbit.radius_m']));
  const scale = (Math.min(width, height) / 2 - 17) / extent;
  ctx.beginPath();
  ctx.arc(0, 0, plan.earth_radius_m * scale, 0, Math.PI * 2);
  ctx.fillStyle = '#1e3d52';
  ctx.fill();
  ctx.fillStyle = '#c6deea';
  ctx.font = '12px system-ui';
  ctx.textAlign = 'center';
  ctx.fillText('地球', 0, 4);
  ctx.strokeStyle = '#7792a3';
  ctx.setLineDash([4, 4]);
  for (const [radius,basis] of [[initial,plan.initial_basis],[target,plan.target_basis]]) {
    ctx.beginPath();
    if(!basis)ctx.arc(0, 0, radius * scale, 0, Math.PI * 2);
    else for(let i=0;i<=360;i++){
      const angle=i*Math.PI/180;
      const xy=basis[0].map((u,k)=>radius*scale*(u*Math.cos(angle)+basis[1][k]*Math.sin(angle)));
      ctx.lineTo(xy[0],-xy[1]);
    }
    ctx.stroke();
  }

  ctx.setLineDash([]);
  ctx.beginPath();
  frames.forEach((point, index) => {
    const [x, y] = position(point);
    if (index === 0) ctx.moveTo(x * scale, -y * scale);
    else ctx.lineTo(x * scale, -y * scale);
  });
  ctx.strokeStyle = '#88dccc';
  ctx.lineWidth = 2;
  ctx.stroke();

  for (const point of frames.filter(point => point.values['transfer.burn_index'])) {
    const [x, y] = position(point);
    ctx.beginPath();
    ctx.arc(x * scale, -y * scale, 4, 0, Math.PI * 2);
    ctx.fillStyle = '#ffd190';
    ctx.fill();
  }
  const [x, y] = position(frame);
  ctx.beginPath();
  ctx.arc(x * scale, -y * scale, 6, 0, Math.PI * 2);
  ctx.strokeStyle = '#effafa';
  ctx.stroke();
}

function showDecision(v, plan) {
  const p = key => v['propulsion.' + key];
  const reason = bits => ['任务安全模式','电量过低','热控越界']
    .filter((_, i) => bits & (1 << i)).join('、') || '无';
  const percent = value => (100 * value).toFixed(3) + '%';
  const panel = v['thermal.solar_panel_temp_k'];
  const lines = [
    `点火许可 · ${p('burn_permitted')?'允许':'禁止'} · 判定时安全模式${p('decision_safe_mode')?'开启':'关闭'}（${reason(p('decision_safe_reasons'))}）`,
    `判定电量 ${percent(p('decision_soc'))} · 门限 ${percent(p('min_burn_soc'))} · 任务${p('mission_inhibit')?'禁止':'允许'} · 供给${p('fuel_tank.feed_open')?'接通':'关闭'}`,
    `推力器授权 · ${Array.from({length:p('thruster_count')},(_,i)=> (i+1)+' 号'+(p('thruster_authorized_'+i)?'允许':'禁止')).join('、')}`,
    `本帧安全模式${v['label.power_safe_mode_engaged']?'开启':'关闭'}（${reason(v['mission.safe_reasons'])}） · 热控${v['thermal.safe']?'正常':'越界'}`,
    `太阳电池阵 ${(panel-273.15).toFixed(4)} °C（${panel.toFixed(4)} K） · 允许范围 ${plan.solar_panel_min_k}–${plan.solar_panel_max_k} K · 导热系数 ${plan.solar_panel_structure_conductance_w_k} W/K`,
    `本帧电量 ${percent(v['eps.battery_soc'])} · 发电 ${number(v['eps.solar_array_power_w'])} W · 净功率 ${number(v['eps.net_power_w'])} W`,
    `点火前指向误差 ≤ ${plan.tolerance_deg}°、角速度 ≤ ${plan.rate_deg_s}°/s，连续保持 ${plan.settle_s} s`
  ];
  byId('decisionRows').replaceChildren(...lines.map(text => {
    const row = document.createElement('p');
    row.textContent = text;
    return row;
  }));
}

function renderFrame() {
  if (!activeRecord) return;
  const index = slider.valueAsNumber;
  const frame = activeRecord.frames[index];
  const element=(key,unit='',divisor=1)=>{
    const x=frame.values['orbit.'+key];
    return Number.isFinite(x)?number(x/divisor)+unit:'—';
  };
  byId('elements').textContent=['半长轴 '+element('semi_major_axis_m',' km',1000),
    '偏心率 '+element('eccentricity'),'倾角 '+element('inclination_deg','°'),
    '升交点赤经 '+element('raan_deg','°'),'近地点幅角 '+element('arg_perigee_deg','°'),
    '真近点角 '+element('true_anomaly_deg','°')].join(' · ');
  const v = velocity(frame);
  const burn = frame.values['transfer.burn_index'];
  byId('transferTime').textContent = `#${frame.sequence} · ${number(frame.time_s)} s`;
  slider.setAttribute('aria-valuetext', byId('transferTime').textContent);
  byId('frameAltitude').textContent = `${number(frame.values['orbit.altitude_m'] / 1000)} km`;
  byId('frameSpeed').textContent = `${number(Math.hypot(...v))} m/s`;
  byId('framePosition').textContent = `位置（X、Y、Z） ${position(frame).map(number).join(' / ')} m`;
  byId('frameVelocity').textContent = `速度（X、Y、Z） ${v.map(number).join(' / ')} m/s`;
  byId('frameBurnRow').hidden = !burn;
  byId('frameBurn').textContent = burn ? burnNames[burn - 1] : '';
  byId('engineFrame').hidden = !activeRecord.plan.engine;
  if (activeRecord.plan.engine) {
    const v = frame.values;
    byId('engineFrame').textContent = `推力 ${number(v['propulsion.total_thrust_n'])} N · 推进剂剩余 ${number(v['propulsion.fuel_mass_kg'])} kg · 总质量 ${number(v['propulsion.mass.total_kg'])} kg`;
    if ('transfer.phase' in v) {
      if (!byId('permission').hidden) showDecision(v, activeRecord.plan);
      const stage=v['transfer.phase']===10?'姿态越限，已停止点火':burn ? burnNames[burn-1] : ['待命','出发调姿','请求出发点火','入轨调姿','请求入轨点火','点火完成','未获许可，取消变轨','取消变轨'][v['transfer.phase']];
      byId('engineFrame').textContent+=` · ${stage} · 指向误差 ${number(v['attitude.truth.pointing_error_deg'])}°`;
      if(v['transfer.event_active']){
        const event=activeRecord.plan.event;
        byId('engineFrame').textContent+=` · ${event.unit} 号${event.kind==='closed'?'阀门卡闭':'推力退化'} · 1 / 2 号推力 ${number(v['propulsion.thrust_force_n_0'])} / ${number(v['propulsion.thrust_force_n_1'])} N`;
      }
    }
  }
  byId('transferPrevious').disabled = index === 0;
  byId('transferNext').disabled = index === activeRecord.frames.length - 1;
  if(globe)globe.update(position(frame),[],null);
  else plot(frame);
}

function showRecord(record) {
  activeRecord = record;
  const {plan, arrival, frames} = record;
  method.value = plan.method;
  for(const [key,input] of planes)input.value=plan[key]??0;
  byId('orbitPlanes').open=Array.from(planes.values()).some(input=>input.valueAsNumber!==0);
  byId('gravity').value=plan.j2?'j2':'point';
  byId('eventSettings').open=Boolean(plan.event);
  byId('eventKind').value=plan.event?.kind??'';
  byId('eventUnit').value=plan.event?.unit??1;
  byId('eventBurn').value=plan.event?.burn??2;
  byId('loss').value=(plan.event?.loss_fraction??.2)*100;
  byId('transferStep').value = String(plan.step_s ?? 0.5);
  byId('permission').hidden = !('propulsion.decision_soc' in frames[0].values);
  const denied = frames.findIndex(({values:v},i) => i>0 &&
    frames[i-1].values['propulsion.burn_permitted'] && v['propulsion.burn_permitted']===0);
  byId('locateDenial').hidden = denied<0;
  byId('locateDenial').onclick = () => { slider.value = denied; renderFrame(); };
  byId('engineMode').value=plan.execution==='whole'?'whole':plan.engine?'finite':'ideal';
  if (plan.engine) {
    for (const [id] of engineFields) byId(id).value=plan.engine[id];
    byId('enginePreset').value=engineFields.every(([id,,v])=>plan.engine[id]===v)?'standard':
      engineFields.every(([id,,,v])=>plan.engine[id]===v)?'high':'custom';
    const high = byId('enginePreset').value === 'high';
    byId('panelLink').value = plan.solar_panel_structure_conductance_w_k ?? (high && plan.execution!=='whole'?4:2);
    if (byId('panelLink').valueAsNumber !== (high?4:2)) byId('enginePreset').value='custom';
  }
  byId('engineTotals').hidden=!plan.engine;
  if (plan.engine) byId('engineTotals').textContent=`推进剂消耗 ${number(plan.propellant_used_kg)} kg · 剩余 ${number(plan.remaining_kg)} kg · 理想脉冲 Δv ${number(plan.ideal_delta_v_m_s)} m/s`;
  byId('initialAltitude').value = plan.initial_altitude_m / 1000;
  byId('targetAltitude').value = plan.target_altitude_m / 1000;
  if (plan.method === 'lambert') {
    byId('transferFlightTime').value = plan.flight_time_s;
    byId('transferPhase').value = plan.target_phase_deg;
  }
  syncMethod();
  byId('transferEmpty').hidden = true;
  byId('transferReplay').hidden = false;
  byId('transferSummary').hidden = false;
  byId('transferTotalDeltaV').textContent = `${number(plan.total_delta_v_m_s)} m/s`;
  if (plan.execution==='whole') {
    const stop=frames.find(f=>f.values['transfer.phase']===10);
    const outcome=stop?number(stop.time_s)+' s 姿态越限，停止点火':arrival.phase===5?'完成两次点火':'取消变轨';
    byId('engineTotals').textContent=`${outcome} · 实耗 ${number(arrival.used_kg)} kg · 剩余 ${number(arrival.remaining_kg)} kg · 高度偏差 ${number(arrival.altitude_error_m)} m`;
    byId('transferTotalDeltaV').textContent='计划 '+byId('transferTotalDeltaV').textContent;
    if(plan.j2)byId('engineTotals').textContent+=' · J2 摄动（计划未补偿）';
    if(plan.event)byId('engineTotals').textContent+=` · ${burnNames[plan.event.burn-1]} · ${plan.event.unit} 号${plan.event.kind==='closed'?'阀门卡闭':'推力损失 '+number(plan.event.loss_fraction*100)+'%'}`;
  }
  byId('transferPositionError').textContent = `${residual(arrival.position_error_m)} m`;
  byId('transferVelocityError').textContent = `${residual(arrival.velocity_error_m_s)} m/s`;
  byId('transferOriginal').href = `${endpoint}/${record.archive_id}/original`;

  const rows = plan.burns.map((burn, index) => {
    const frameIndex = frames.findIndex(frame => frame.values['transfer.burn_index'] === index + 1);
    const row = document.createElement('tr');
    const button = document.createElement('button');
    button.type = 'button';
    const jump = frameIndex < 0 ? frames.findIndex(f=>f.time_s>=burn.time_s) : frameIndex;
    button.disabled = jump < 0;
    button.textContent = burnNames[index];
    button.addEventListener('click', () => {
      slider.value = jump;
      renderFrame();
      slider.focus();
    });
    row.insertCell().append(button);
    row.insertCell().textContent = number(burn.time_s)+' s';
    if (plan.engine) {
      const detail=document.createElement('small');
      detail.textContent=`持续 ${number(burn.duration_s)} s · 消耗 ${number(burn.propellant_kg)} kg`;
      if (plan.execution==='whole') detail.textContent=frameIndex<0?'未点火':
        `实燃 ${number(burn.actual_duration_s)} s · 耗量 ${number(burn.actual_propellant_kg)} kg · 点火时指向误差 ${number(burn.pointing_error_deg)}°`;
      row.cells[1].append(document.createElement('br'),detail);
    }
    row.insertCell().textContent = number(burn.magnitude_m_s);
    return row;
  });
  byId('transferBurns').replaceChildren(...rows);
  slider.max = frames.length - 1;
  if(globe)drawPaths();
  slider.value = arrival.sequence ?? frames.findIndex(frame => frame.values['transfer.burn_index'] === 2);
  renderFrame();
}

byId('engineCheck').addEventListener('click', run);
form.addEventListener('submit', run);
async function run(event) {
  event.preventDefault();
  const preview=event.currentTarget===byId('engineCheck');
  if (!form.reportValidity()) return;
  const payload = {
    ...Object.fromEntries(Array.from(planes,([k,input])=>[k,input.valueAsNumber])),
    method: method.value,
    initial_altitude_m: byId('initialAltitude').valueAsNumber * 1000,
    target_altitude_m: byId('targetAltitude').valueAsNumber * 1000,
  };
  if (method.value === 'lambert') {
    payload.flight_time_s = byId('transferFlightTime').valueAsNumber;
    payload.target_phase_deg = byId('transferPhase').valueAsNumber;
  }
  if (byId('engineMode').value!=='ideal') {
    if (byId('engineMode').value==='whole') {
      payload.whole=true;
      payload.j2=byId('gravity').value==='j2';
      const kind=byId('eventKind').value;
      if(kind)payload.event={kind,unit:Number(byId('eventUnit').value),burn:Number(byId('eventBurn').value),
        ...(kind==='loss'?{loss_fraction:byId('loss').valueAsNumber/100}:{})};
      payload.step_s=Number(byId('transferStep').value);
      payload.solar_panel_structure_conductance_w_k=byId('panelLink').valueAsNumber;
    }
    payload.engine=Object.fromEntries(engineFields.map(([id])=>[id,byId(id).valueAsNumber]));
  }
  setBusy(true);
  showStatus(preview?'正在核对推进能力…':'正在求解和积分…');
  try {
    const record = await request(preview?endpoint+'/check':endpoint, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    });
    if (preview) {
      const p=record.plan;
      showStatus(`推进能力检查通过，点火仍受实时保护 · 需要 / 可用 Δv ${number(p.total_delta_v_m_s)} / ${number(p.available_delta_v_m_s)} m/s · 两次点火 ${p.burns.map(b=>number(b.duration_s)).join('、')} s · 预计消耗 ${number(p.propellant_used_kg)} kg`);
      return;
    }
    addOption(record, true);
    archive.value = record.archive_id;
    showRecord(record);
    showStatus(`仿真已归档 · ${record.frames.length} 帧`);
  } catch (error) {
    showStatus(error.message, true);
  } finally {
    setBusy(false);
  }
}

archive.addEventListener('change', async () => {
  if (!archive.value) {
    archive.value = activeRecord?.archive_id ?? '';
    return;
  }
  setBusy(true);
  showStatus('正在读取归档…');
  try {
    const record = await request(`${endpoint}/${archive.value}`);
    showRecord(record);
    showStatus(`正在查看归档 · ${record.frames.length} 帧`);
  } catch (error) {
    archive.value = activeRecord?.archive_id ?? '';
    showStatus(error.message, true);
  } finally {
    setBusy(false);
  }
});

method.addEventListener('change', syncMethod);
slider.addEventListener('input', renderFrame);
byId('transferPrevious').addEventListener('click', () => { slider.stepDown(); renderFrame(); });
byId('transferNext').addEventListener('click', () => { slider.stepUp(); renderFrame(); });
new ResizeObserver(renderFrame).observe(canvas);
syncMethod();

setBusy(true);
request(endpoint).then(records => records.forEach(record => addOption(record))).catch(error => {
  showStatus(error.message, true);
}).finally(() => setBusy(false));
