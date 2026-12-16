'use strict';
const byId = id => document.getElementById(id);
const levels = {整星:['整星数字样机'], 分系统:['电源分系统','姿控分系统'], 单机:['反作用轮']};
const modes = ['离线','限时实时','持续实时'];
let level = '整星', mode = '限时实时', elapsed = 0, paused = false, timer, request = 0;
let rows = [], origin = 'editor';
let packetWaveforms = [], waveformObservation = null;
let replayTimer;
let reviewedRun = null;
let savedForm = null;
let taskOffset = 0;
const pageSize = 12;
const offlineEdits = () => [level,mode,byId('duration').value,byId('period').value,byId('capacity').value];
const standardSignals = {
  'mission.mode_code':['任务模式（0 待机／1 观测／2 数传／3 安全／4 兼容）',''],
  'mission.payload_requested':['载荷观测请求',''],
  'mission.downlink_requested':['通信数传请求',''],
  'payload.sensor.target_in_fov':['目标位于视场内',''],
  'eps.solar_array_power_w':['太阳电池阵输出','W'],
  'eps.net_power_w':['电源净功率','W'],
  'adcs.reaction_wheel.speed_rad_s_0':['轮速','rad/s'],
  'eps.battery_soc':['电池荷电状态','1'],
  'thermal.battery_temp_c':['蓄电池温度','°C'],
  'thermal.battery.heater_heat_w':['蓄电池实际加热','W'],
  'thermal.battery.conduction_net_w':['蓄电池净导热','W'],
  'thermal.battery.radiation_net_w':['蓄电池净长波辐射','W'],
  'thermal.battery.other_heat_w':['蓄电池短波吸热及其他','W'],
  'thermal.battery.net_heat_w':['蓄电池净热流','W'],
  'eps.pdu_charge_recovery_required':['卸载后需要恢复充电',''],
  'adcs.pointing_error_deg':['指向误差','°'],
  'adcs.body_rate_rad_s_x':['角速度 X','rad/s'],
  'orbit.radius_m':['地心距','m'],
  'orbit.phase_rad':['轨道相位角','rad'],
  'comm.radio.slant_range_m':['星地斜距','m'],
  'comm.radio.elevation_deg':['地面站仰角','°'],
  'comm.radio.off_boresight_deg':['发射天线离轴角','°'],
  'comm.radio.gain_dbi':['发射天线增益','dBi'],
  'comm.radio.tx_power_w':['射频发射功率','W'],
  'comm.radio.ebn0_db':['原始速率估算 Eb/N₀','dB'],
  'comm.radio.effective_rate_bps':['链路可用速率','bit/s'],
  'comm.radio.has_access':['地面站可见状态',''],
  'comm.link_budget.carrier_frequency_hz':['载波频率','Hz'],
  'comm.link_budget.free_space_path_loss_db':['自由空间路径损耗','dB'],
  'comm.link_budget.predicted_ebn0_db':['下行估算 Eb/N₀','dB'],
  'comm.link_budget.margin_db':['下行链路余量','dB'],
  'orbit.eclipse_factor':['太阳可见比例','1']
};
const objectName = () => byId('objects').value;
let signals={...standardSignals};
const loadWholeTree=window.createCompositionView(byId('wholeTree'),part=>{
  byId('wholeAssembly').close();
  location.hash=part==='wheel'?'model/adcs/wheel':'model/adcs?part='+encodeURIComponent(part);
});
const spacecraftStudio=window.createSpacecraftStudio((system,item)=>{
  byId('wholeAssembly').showModal();loadWholeTree(system,item);
});
byId('pick').onclick=()=>{byId('equipment').open=true;byId('capacity').focus()};
byId('closeWhole').onclick=()=>byId('wholeAssembly').close();
const views = {
  '电源分系统': {band:'top', parts:[
    ['太阳翼','发电功率（W）',18,46], ['配电单元','负载请求功率、已供给功率（W）',50,46],
    ['电池','荷电状态、储能（Wh）',82,46]]},
  '姿控分系统': {band:'center', parts:[
    ['惯性测量单元','三轴角速度测量（rad/s）',16,47], ['控制器','指向误差（°）',49,47],
    ['反作用轮','轮速（rad/s）、力矩（N·m）',82,47]]},
  '反作用轮': {band:'bottom', parts:[
    ['转子','轮速（rad/s）、角动量（N·m·s）',59,64], ['驱动电机','指令力矩、施加力矩（N·m）',50,40]]}
};
function drawParts(name) {
  const diagram = byId('diagram');
  if (diagram.dataset.object === name) return;
  diagram.dataset.object = name;
  diagram.replaceChildren();
  byId('partInspector').hidden = true;
  byId('equipment').open = false;
  const view = views[name];
  if (!view) return;
  diagram.style.backgroundPosition = 'center '+view.band;
  const legend = document.createElement('div');
  legend.className = 'part-legend';
  diagram.append(legend);
  for (const [title, info, x, y] of view.parts) {
    const marker = document.createElement('button');
    marker.type = 'button';
    marker.className = 'part-marker';
    marker.style.left = x+'%';
    marker.style.top = y+'%';
    marker.setAttribute('aria-label', '查看'+title);
    marker.title = title;
    const label = document.createElement('button');
    label.type = 'button';
    label.textContent = title;
    legend.append(label);
    diagram.append(marker);
    for (const control of [marker,label]) {
      control.setAttribute('aria-pressed','false');
      control.onclick = () => {
        for (const button of diagram.querySelectorAll('button')) button.setAttribute('aria-pressed',String(button===marker || button===label));
        byId('partInspector').hidden = false;
        byId('partName').textContent = title;
        byId('partInfo').textContent = info;
        byId('equipment').open = title === '电池';
      };
    }
  }
}
let liveMonitorRequest;
function show(id) {
  request++;
  if(id!=='liveWorkspace'){liveMonitorRequest?.abort();liveMonitorRequest=null}
  clearInterval(timer);
  stopPlayback();
  for (const section of document.querySelectorAll('main > section')) section.hidden = section.id !== id;
  const current = ['model','liveWorkspace'].includes(id) ? 'modelNav' : id==='tasks' ? 'tasksNav' : ['archive','replay','sensitivity'].includes(id) ? 'library' : 'design';
  const route={design:'#design',tasksNav:'#tasks',library:'#archive'}[current];
  const replayLink=id==='replay' && location.hash.startsWith('#replay/');
  if(route && !replayLink && location.hash!==route)history.pushState(null,'',route);
  for (const button of document.querySelectorAll('header nav button')) {
    if(button.id===current)button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
  }
  byId('notice').textContent = '';
  const heading = byId(id).querySelector('h1');
  heading.tabIndex = -1;
  heading.focus({preventScroll:true});
  window.scrollTo(0,0);
}
function buttons(id, names, action) {
  for (const name of names) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = name;
    button.onclick = () => action(name);
    byId(id).append(button);
  }
}
function update() {
  const battery = level === '整星' || objectName() === '电源分系统';
  byId('equipment').hidden = !battery;
  byId('pick').hidden = level !== '整星';
  byId('capacity').disabled = !battery;
  byId('objectTitle').textContent = objectName();
  const studio = byId('deviceStudio');
  studio.href = ({'电源分系统':'#model/eps','姿控分系统':'#model/adcs','反作用轮':'#model/adcs/wheel'})[objectName()] || '#model';
  byId('taskCraft').hidden = level !== '整星';
  byId('diagram').hidden = level === '整星';
  drawParts(objectName());
  byId('objLabel').hidden = levels[level].length === 1;
  byId('durLabel').hidden = byId('duration').disabled = mode === '持续实时';
  for (const b of byId('levels').children) b.setAttribute('aria-pressed',b.textContent === level);
  for (const b of byId('modes').children) {
    b.setAttribute('aria-pressed', b.textContent === mode);
    b.disabled = level !== '整星' && b.textContent !== '离线';
  }
  byId('limit').textContent = level !== '整星' ? '本样板仅演示该层级的离线运行。' :
    ({'限时实时':'演示控制，到达设定时长后结束。','持续实时':'演示控制，手动结束并回放。','离线':'提交到本机 Basilisk，完成后打开运行结果。'})[mode];
}
function chooseLevel(name) {
  level = name;
  byId('objects').replaceChildren(...levels[name].map(text => new Option(text,text)));
  if (level !== '整星') mode = '离线';
  update();
}
buttons('levels',Object.keys(levels),chooseLevel);
buttons('modes',modes,name => {mode=name; update()});
const objectRoute=new URLSearchParams(location.search).get('object');
chooseLevel(objectRoute==='wheel'?'单机':['eps','adcs'].includes(objectRoute)?'分系统':level);
if(objectRoute==='adcs'){byId('objects').value='姿控分系统';update()}
byId('objects').onchange = update;
byId('back').onclick = () => show('editor');
byId('modelNav').onclick=()=>{if(location.hash==='#model')readRoute();else location.hash='model'};
byId('settings').addEventListener('invalid',e => {const d=e.target.closest('details'); if(d)d.open=true},true);
byId('settings').onsubmit = async e => {
  e.preventDefault();
  reviewedRun = null;
  byId('start').textContent = '开始演示运行';
  const facts = [['仿真范围',level+' / '+objectName()],['运行模式',mode],
    ['结束条件',mode === '持续实时'?'手动结束':byId('duration').value+' s'],
    ['主遥测记录间隔',byId('period').value+' s']];
  if (!byId('capacity').disabled) facts.push(['电池容量',byId('capacity').value+' Wh']);
  if (level === '整星' && mode === '离线') {
    const snapshot = offlineEdits(), ticket = ++request;
    const submit = byId('settings').querySelector('button.primary');
    submit.disabled = true;
    byId('notice').textContent = '正在校验整星配置…';
    try {
      const form = savedForm ? structuredClone(savedForm) :
        (await json('/forms/capabilities/whole_spacecraft.unified_native.v1')).form_schema.default_form;
      const step = form.simulation.step_s;
      const ratio = Number(snapshot[3]) / step;
      if (ratio < 1 || Math.abs(ratio-Math.round(ratio)) > 1e-8) {
        byId('period').closest('details').open = true;
        byId('period').focus();
        throw new Error('当前整星模型的内部步长为 '+step+' s。请将主遥测记录间隔设为该步长的整数倍。');
      }
      form.simulation.duration_s = Number(snapshot[2]);
      form.simulation.sample_s = Number(snapshot[3]);
      form.parameters.values.battery_capacity_wh = Number(snapshot[4]);
      const checked = await json('/tasks/parse', {input_kind:'form', form_data:form, compile_if_valid:true});
      if (ticket !== request) return;
      if (!snapshot.every((v,i) => v === offlineEdits()[i])) throw new Error('配置已改变，请重新检查。');
      if (!checked.ok) {
        const result = checked.result;
        const issues = [...(result.validation?.errors || []), ...(result.guards?.issues || []), ...(result.planning?.validation?.errors || [])];
        throw new Error(issues.map(i => i.message || i.code).join('；') || '整星配置未通过校验。');
      }
      const spec = checked.result.task_spec;
      if (spec.simulation.duration_s !== form.simulation.duration_s || spec.simulation.sample_s !== form.simulation.sample_s ||
          spec.parameters.values.battery_capacity_wh !== form.parameters.values.battery_capacity_wh) throw new Error('校验返回的物理参数与当前输入不一致。');
      facts.push(['执行后端', spec.simulation.backend], ['内部步长', spec.simulation.step_s+' s']);
      reviewedRun = {task_spec:spec, task_spec_json:checked.result.task_spec_json, source_request_id:checked.request_id,
        run_id:'workbench_'+randomWorkbenchId(), execute:true, execution_mode:'async'};
      byId('start').textContent = '启动整星离线仿真';
    } catch (error) {
      if (ticket === request) byId('notice').textContent=error.message;
      return;
    } finally {submit.disabled=false}
  }
  byId('facts').replaceChildren();
  for (const [label,value] of facts) {
    const dt=document.createElement('dt'), dd=document.createElement('dd');
    dt.textContent=label; dd.textContent=value; byId('facts').append(dt,dd);
  }
  show('review');
};
function paintClock() {
  const finite = mode !== '持续实时';
  const end = Number(byId('duration').value);
  const period = Number(byId('period').value);
  byId('clock').textContent=elapsed+' s';
  byId('endTime').textContent = finite ? '/ '+end+' s' : '手动结束';
  byId('runState').textContent = paused ? '已暂停' : '运行中';
  byId('progress').hidden = !finite;
  byId('progress').max=end;
  byId('progress').value=elapsed;
  byId('cadence').textContent = '每 '+period+' s 一点';
  const start = Math.max(0, (Math.floor(elapsed/period)-5)*period);
  const stop = finite ? Math.min(end,start+10*period) : start+10*period;
  const strip = byId('sampleStrip');
  strip.replaceChildren();
  for (let t=start;t<=stop;t+=period) {
    const mark = document.createElement('i');
    mark.style.left = (100*(t-start)/(stop-start || 1))+'%';
    if(t>elapsed)mark.className='pending';
    strip.append(mark);
  }
  byId('windowStart').textContent=start+' s';
  byId('windowEnd').textContent=stop+' s';
  byId('pause').textContent=paused?'继续':'暂停';
  byId('step').disabled=!paused;
}
function tick() {
  elapsed++;
  if (mode !== '持续实时' && elapsed >= Number(byId('duration').value)) finish();
  else paintClock();
}
byId('start').onclick=async ()=>{
  if (reviewedRun) {
    const body = reviewedRun;
    reviewedRun = null;
    show('offline');
    byId('offlineProgress').hidden=false;
    const ticket = request;
    byId('jobId').textContent = body.run_id;
    byId('jobStatus').textContent = '正在提交';
    byId('refreshJob').disabled = true;
    try {
      await json('/runs',body);
      if (request === ticket) await pollRun(body.run_id,ticket);
    } catch (error) {
      if (request === ticket) {byId('jobStatus').textContent = error.message;byId('offlineProgress').hidden=true}
    } finally {byId('refreshJob').disabled=false}
    return;
  }
  elapsed=0; paused=false;
  byId('runTitle').textContent=mode; byId('runObject').textContent=objectName();
  show('console'); paintClock();
  if (mode==='离线') {elapsed=Number(byId('duration').value); finish();return}
  timer=setInterval(()=>{if(!paused)tick()},1000);
};
byId('pause').onclick=()=>{paused=!paused;paintClock()};
byId('step').onclick=tick;
byId('finish').onclick=finish;
function finish() {
  const dt=Number(byId('period').value);
  const key=level==='单机'?'adcs.reaction_wheel.speed_rad_s_0':objectName()==='电源分系统'?'eps.battery_soc':'adcs.pointing_error_deg';
  const initial=key==='eps.battery_soc'?0.9:8;
  const points=Array.from({length:Math.floor(elapsed/dt)+1},(_,i)=>({time_s:i*dt,[key]:initial*Math.exp(-i*dt/60)}));
  playback(points,'示例数据',objectName()+' / '+mode,'editor');
}
async function json(path,body) {
  const response=await fetch(path,body ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {});
  const data=await response.json();
  if(!response.ok) throw new Error(data.detail?.message || data.detail?.reason_code || '服务返回 '+response.status);
  return data;
}
async function pollRun(id,ticket) {
  const labels={QUEUED:'排队中',RUNNING:'运行中',SUCCEEDED:'已完成',FAILED:'执行失败',TIMED_OUT:'运行超时',CANCELLED:'已取消'};
  while(ticket===request) {
    const {execution_state:state}=await json('/runs/'+encodeURIComponent(id)+'/execution');
    if(ticket!==request)return;
    byId('jobStatus').textContent=labels[state.state] || state.state;
    byId('offlineProgress').hidden=!['QUEUED','RUNNING','PREPARED'].includes(state.state);
    if(state.state==='SUCCEEDED'){await openRun(id);return}
    if(['FAILED','TIMED_OUT','CANCELLED'].includes(state.state))return;
    await new Promise(resolve=>setTimeout(resolve,1000));
  }
}
byId('refreshJob').onclick=async()=>{
  const ticket=++request;
  try{await pollRun(byId('jobId').textContent,ticket)}
  catch(error){if(ticket===request)byId('jobStatus').textContent=error.message}
};
async function archive() {
  show('archive');
  const ticket=request, list=byId('list');
  list.textContent='读取运行档案…';
  try {
    const data=await json('/runs?limit=30&status=SUCCEEDED');
    if(ticket!==request)return;
    list.replaceChildren();
    for (const item of data.runs.filter(r=>r.sealed)) {
      const button=document.createElement('button');
      button.textContent=['回放', item.task_name || '仿真任务', localTime(item.updated_at)].filter(Boolean).join(' · ');
      button.onclick=()=>openRun(item.run_id);list.append(button);
    }
    if(!list.children.length)list.textContent='最近完成的运行中没有已封存档案。';
  } catch(e) {if(ticket===request)list.textContent='无法读取运行档案。'+e.message}
}
async function openRun(id,back='archive') {
  const ticket=++request;
  byId('notice').textContent='读取遥测…';
  try {
    const data=await json('/runs/'+encodeURIComponent(id)+'/telemetry?limit=2000');
    let catalog;
    try{catalog=await window.loadStudioModelTree()}catch{}
    if(ticket!==request)return;
    const runSignals={...standardSignals,
      'label.fault_active':['故障生效状态',''],
      'label.degradation_active':['退化生效状态',''],
      'label.constraint_active':['运行约束生效状态',''],
      'label.thermal_hot_flag':['高温告警',''],
      'label.thermal_cold_flag':['低温告警','']};
    if(data.rows.some(r=>Number.isFinite(r['orbit.position_m_x']) && Number.isFinite(r['orbit.position_m_y']))){
      runSignals['orbit.phase_rad']=['位置方位角（惯性系 XY）','rad'];
      for(const a of 'xyz'){
        runSignals['orbit.position_m_'+a]=['惯性系位置 '+a.toUpperCase(),'m'];
        runSignals['orbit.velocity_m_s_'+a]=['惯性系速度 '+a.toUpperCase(),'m/s'];
      }
    }
    function collect(node){
      if(node.kind==='observable' && node.source_field && !Object.hasOwn(runSignals,node.source_field)){
        runSignals[node.source_field]=[node.display_name_zh,['none','mixed'].includes(node.unit)?'':node.unit||''];
      }
      for(const child of node.children || [])collect(child);
    }
    if(catalog)collect(catalog);
    if(data.capability_id){
      try{
        const query=data.physics_backend?'?physics_backend='+encodeURIComponent(data.physics_backend):'';
        const response=await json('/forms/capabilities/'+encodeURIComponent(data.capability_id)+query);
        if(ticket!==request)return;
        for(const field of response.form_schema.outputs.trace_options){
          if(!Object.hasOwn(runSignals,field.name))runSignals[field.name]=[field.label||field.name,field.unit||''];
        }
      }catch{if(ticket!==request)return}
    }
    signals=runSignals;
    for(const row of data.rows){
      for(const [key,value] of Object.entries(row)){
        if(typeof value==='boolean' && Object.hasOwn(signals,key))row[key]=Number(value);
      }
    }
    // The legacy closed-loop adapter uses control.applied_torque for a body vector.
    // Unified records publish a separate native wheel-state channel.
    const unifiedWheels=data.capability_id?['whole_spacecraft.unified_native.v1','subsystem.adcs_unified_native.v1'].includes(data.capability_id):data.rows.some(row=>Object.hasOwn(row,'adcs.rw.actual_applied_torque_nm_0'));
    const wheelFields={
      speed_rad_s:['转速','rad/s'], measured_speed_rad_s:['测量通道转速','rad/s'],
      command_torque_nm:['分配力矩指令','N·m'], actual_applied_torque_nm:['电机实际力矩','N·m'],
      effective_drag_nms:['故障附加黏性阻尼系数','N·m·s/rad'], effective_torque_ratio:['可用力矩比例','1'],
      effective_max_torque_nm:['可用力矩上限','N·m'], effective_max_speed_rad_s:['有效轮速上限','rad/s'],
      actual_mechanical_power_w:['轴机械功率','W'], motor_current_a:['估算电机电流','A']
    };
    const recorded=new Set(data.rows.flatMap(row=>Object.keys(row)));
    if(data.capability_id==="subsystem.propulsion.unified_native.v1" && recorded.has("propulsion.thrust_force_n_0"))delete signals["propulsion.thrust_force_n"];
    if(recorded.has("adcs.fusion.source_mode"))signals["adcs.fusion.source_mode"]=["当前定姿方式",""];
    if(recorded.has(cssMaskKey))signals[cssMaskKey]=['参与定姿的粗太阳敏感器',''];
    for(const axis of 'xyz'){
      const key='adcs.fusion.css_sun_direction_b_'+axis;
      if(recorded.has(key))signals[key]=['光强辅助太阳方向 '+axis.toUpperCase()+'（星体系）',''];
    }
    const propulsionFields={
      'propulsion.total_thrust_n':['推力器组 · 总推力','N'],
      'propulsion.fuel_mass_kg':['剩余推进剂质量','kg'],
      'propulsion.fuel_tank.propellant_mass_kg':['剩余推进剂质量','kg'],
      'propulsion.fuel_mass_dot_kg_s':['推进剂质量变化率','kg/s'],
      'propulsion.fuel_tank.mass_rate_kg_s':['推进剂质量变化率','kg/s'],
      'propulsion.fuel_tank.pressure_pa':[recorded.has('propulsion.fuel_tank.true_pressure_pa')?'贮箱测得压力':'贮箱压力','Pa'],
      'propulsion.propellant_used_kg':['累计推进剂消耗','kg'],
      'propulsion.thrust_force_b_x_n':['1 号推力器推力 X（星体系）','N'],
      'orbit.semi_major_axis_m':['轨道半长轴','m'],
      'orbit.eccentricity':['轨道偏心率',''],
      'orbit.perigee_altitude_m':['近地点高度','m'],
      'orbit.apogee_altitude_m':['远地点高度','m'],
      'orbit.inclination_deg':['轨道倾角','°'],
      'orbit.speed_m_s':['惯性速度','m/s'],
      'adcs.sensor.gyro_bias_norm_rad_s':['陀螺零偏模长','rad/s'],
      'adcs.sensor.gyro_noise_norm_rad_s':['陀螺噪声模长','rad/s'],
    };
    const installedThrusters=data.rows.find(row=>Number.isInteger(row['propulsion.thruster_count']))?.['propulsion.thruster_count'];
    for(const key of recorded){
      if(Object.hasOwn(propulsionFields,key))signals[key]=propulsionFields[key];
      const motion=key.match(/^propulsion\.(position|velocity)_([xyz])_(?:m|m_s)$/);
      if(motion)signals[key]=['星体'+(motion[1]==='position'?'位置':'速度')+' '+motion[2].toUpperCase()+'（惯性系）',motion[1]==='position'?'m':'m/s'];
      const rate=key.match(/^adcs\.body_rate_rad_s_([xyz])$/);
      if(rate)signals[key]=['星体角速度 '+rate[1].toUpperCase()+'（星体系）','rad/s'];
      const gyro=key.match(/^adcs\.sensor\.gyro_(measured(?:_platform|_body)?|bias|noise)_rad_s_([xyz])$/);
      if(gyro){
        const quantity={measured:'陀螺角速度（传感器系）',measured_platform:'陀螺角速度（传感器系）',
          measured_body:'陀螺角速度（星体系）',bias:'陀螺零偏',noise:'陀螺噪声'}[gyro[1]];
        signals[key]=[quantity+' '+gyro[2].toUpperCase(),'rad/s'];
      }
      const cmg=key.match(/^adcs\.cmg\.gimbal_(angle_rad|rate_rad_s)_([0-3])$/);
      if(cmg)signals[key]=cmg[1]==='angle_rad'?[(Number(cmg[2])+1)+' 号 CMG · 框架角','rad']:
        [(Number(cmg[2])+1)+' 号 CMG · 框架角速度','rad/s'];
      const thrust=key.match(/^propulsion\.thrust_force_n_(\d+)$/);
      if(thrust){
        const i=Number(thrust[1]);
        if(installedThrusters===undefined||i<installedThrusters)signals[key]=[(i+1)+' 号推力器 · 实际推力','N'];
        else delete signals[key];
      }
      const quaternion=key.match(/^(adcs\.star_tracker\.(raw_)?q|attitude\.truth\.quaternion_BN_q)([0-3])$/);
      if(quaternion){
        const label=key.startsWith('attitude.truth')?'星体姿态真值四元数':quaternion[2]?'星敏原始四元数（惯性系→壳体系）':'星敏处理后四元数（惯性系→参考壳体系）';
        signals[key]=[label+' q'+quaternion[3],''];
      }
      const wheel=key.match(/^adcs\.rw\.(.+)_(\d+)$/);
      if(wheel && Object.hasOwn(wheelFields,wheel[1])){
        const [quantity,unit]=wheelFields[wheel[1]];
        signals[key]=[(Number(wheel[2])+1)+'号反作用轮'+quantity,unit];
      }
      const input=key.match(/^adcs\.control\.applied_torque_nm_(\d+)$/);
      if(input){
        const i=Number(input[1]);
        signals[key]=[unifiedWheels?(i+1)+'号反作用轮执行器输入力矩':'星体实际控制力矩 '+('XYZ'[i]||i),'N·m'];
      }
    }
    if(unifiedWheels){
      for(const a of 'xyz'){
        if(recorded.has('adcs.sensor.gyro_measured_platform_rad_s_'+a))delete signals['adcs.sensor.gyro_measured_rad_s_'+a];
      }
    }
    if(!Object.keys(signals).some(k=>data.rows.some(row=>Number.isFinite(row[k])))){
      for(const row of data.rows)for(const [k,v] of Object.entries(row))if(k!=='time_s' && Number.isFinite(v))signals[k]=[k,''];
    }
    const sourceDetails=[id,data.physics_backend, data.identifiers?.name, data.identifiers?.data_name].filter(Boolean);
    const observation=data.waveform_observation;
    let attempts=[];
    if(observation?.scope==='business_packet'){
      const missing=(observation.row_indices||[]).filter(index=>Number.isInteger(index)&&index>=data.rows.length&&index<data.total);
      const pages=await Promise.all(missing.map(index=>
        json('/runs/'+encodeURIComponent(id)+'/telemetry?offset='+index+'&limit=1')));
      if(ticket!==request)return;
      attempts=[...data.rows,...pages.flatMap(page=>page.rows)].flatMap(row=>row['comm.waveform.packet_attempts']||[]);
    }
    let maneuverPlan=null;
    if(data.capability_id==='whole_spacecraft.unified_native.v1'&&data.rows.some(hasReplayThrust)){
      try{
        const task=await json('/runs/'+encodeURIComponent(id)+'/artifacts/input/task_spec.json');
        maneuverPlan=readOfflineManeuverPlan(task);
      }catch{/* Older runs may not have an accessible original configuration. */}
      if(ticket!==request)return;
    }
    const replayCount=data.rows.length===data.total?data.total+' 条原始记录':'前 '+data.rows.length+' 条记录';
    playback(data.rows,'运行记录 · '+replayCount,sourceDetails.join(' · '),back,data.runtime_settings,
      data.source?id:null,observation,attempts,maneuverPlan,data.event_labels);
  } catch(e){if(ticket===request)byId('notice').textContent=e.message}
}
byId('library').onclick=archive;
const taskEndpoint = id => '/task-center/tasks/'+encodeURIComponent(id);
async function editSaved(task) {
  const ticket=++request;
  try {
    const detail=(await json(taskEndpoint(task.task_id))).task;
    const data=await json('/forms/capabilities/whole_spacecraft.unified_native.v1/project',{
      task_spec:detail.task_spec, task_spec_json:detail.task_spec_json
    });
    if(ticket!==request)return;
    const projection=data.projection;
    if(!projection.projection_is_lossless || !projection.form_data._canonical_projection)
      throw new Error('该配置需要在完整工作台中编辑。');
    savedForm=projection.form_data;
    chooseLevel('整星');mode='离线';update();
    byId('duration').value=savedForm.simulation.duration_s;
    byId('period').value=savedForm.simulation.sample_s;
    byId('capacity').value=savedForm.parameters.values.battery_capacity_wh;
    byId('editorTrail').textContent=detail.name+' / v'+detail.current_version;
    show('editor');
  } catch(error){if(ticket===request)byId('notice').textContent=error.message}
}
function localTime(value) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', {hour12:false});
}
const historyStatus = {QUEUED:'排队中', RUNNING:'运行中', FAILED:'运行失败', CANCELLED:'已取消', TIMED_OUT:'运行超时', PREPARED:'待执行', CANCEL_REQUESTED:'正在取消'};
function taskRow(task) {
  const row=document.createElement('article'), heading=document.createElement('div');
  const name=document.createElement('strong'), meta=document.createElement('small');
  name.textContent=task.name;
  const updated=localTime(task.updated_at);
  meta.textContent='配置版本 '+task.current_version+(updated?' · 更新于 '+updated:'');
  heading.append(name,meta);row.append(heading);
  if(task.capability_id==='whole_spacecraft.unified_native.v1'){
    const edit=document.createElement('button');
    edit.textContent='重开配置';edit.onclick=()=>editSaved(task);row.append(edit);
  }
  if (!task.run_count) {
    meta.append(' · 尚未运行');
    return row;
  }
  const history=document.createElement('details'), summary=document.createElement('summary');
  summary.textContent=task.run_count+' 次运行';
  const records=document.createElement('div');
  history.append(summary,records);row.append(history);
  let loaded=false;
  history.ontoggle=async()=>{
    if(!history.open || loaded)return;
    loaded=true;records.textContent='读取最近运行…';
    try {
      const data=await json(taskEndpoint(task.task_id)+'/runs?limit=30');
      records.textContent=data.runs.length?'':'尚无运行记录';
      for(const run of data.runs){
        const b=document.createElement('button');
        const action=run.status==='SUCCEEDED'?'回放':historyStatus[run.status] || '状态待确认';
        b.textContent=[action, localTime(run.created_at), '配置版本 '+run.task_version].filter(Boolean).join(' · ');
        b.disabled=run.status!=='SUCCEEDED';b.onclick=()=>openRun(run.run_id,'tasks');records.append(b);
      }
      if(task.run_count>data.runs.length)records.append('仅列最近 '+data.runs.length+' 次运行');
    }catch(error){loaded=false;records.textContent=error.message}
  };
  return row;
}
async function loadTasks() {
  const ticket=++request, list=byId('taskList');
  list.textContent='正在读取任务…';byId('taskPages').hidden=true;
  const params=new URLSearchParams({q:byId('taskQuery').value.trim(),limit:pageSize,offset:taskOffset});
  try{
    const data=await json('/task-center/tasks?'+params);
    if(ticket!==request)return;
    list.replaceChildren(...data.tasks.map(taskRow));
    if(!data.tasks.length)list.textContent='没有找到任务。';
    byId('taskCount').textContent='共 '+data.total+' 项';
    byId('prevTasks').disabled=taskOffset===0;
    byId('nextTasks').disabled=taskOffset+pageSize>=data.total;
    byId('taskPages').hidden=data.total<=pageSize;
  }catch(error){if(ticket===request)list.textContent=error.message}
}
byId('tasksNav').onclick=()=>{show('tasks');loadTasks()};
byId('taskQuery').oninput=()=>{taskOffset=0;loadTasks()};
byId('prevTasks').onclick=()=>{taskOffset=Math.max(0,taskOffset-pageSize);loadTasks()};
byId('nextTasks').onclick=()=>{taskOffset+=pageSize;loadTasks()};
byId('newTask').onclick=()=>show('create');
byId('changeMethod').onclick=()=>show('create');
byId('cancelNew').onclick=()=>{show('tasks');loadTasks()};
function newForm(){
  savedForm=null;reviewedRun=null;
  byId('settings').reset();chooseLevel('整星');mode='离线';update();
  byId('editorTrail').textContent='任务设计 / 表单';show('editor');
}
byId('formEntry').onclick=newForm;
byId('sceneBattery').onclick=()=>{
  newForm();
  byId('editorTrail').textContent='任务设计 / 数字场景';
  byId('pick').click();
};
for(const [entry,view,title] of [
  ['sceneEntry','scenePreview','数字场景'],['graphEntry','graphPreview','图形拖拽'],['textEntry','textPreview','自然语言']
]){
  byId(entry).onclick=()=>{
    for(const panel of ['scenePreview','graphPreview','textPreview'])byId(panel).hidden=panel!==view;
    byId('composeTitle').textContent=title;show('compose');
  };
}
const flow=['选择对象','设置运行条件','记录遥测'];
let activeNode=0;
function reorderNode(to){
  if(to<0 || to>=flow.length)return;
  const [node]=flow.splice(activeNode,1);
  flow.splice(to,0,node);activeNode=to;drawFlow();
  byId('flowNodes').children[to].focus();
}
function markNode(index){
  activeNode=index;
  Array.from(byId('flowNodes').children).forEach((button,i)=>button.setAttribute('aria-pressed',String(i===index)));
  byId('moveLeft').disabled=index===0;
  byId('moveRight').disabled=index===flow.length-1;
}
function drawFlow(){
  const host=byId('flowNodes');
  host.replaceChildren();
  flow.forEach((label,i)=>{
    const button=document.createElement('button');
    button.textContent=label;button.draggable=true;
    button.onclick=()=>markNode(i);
    button.ondragstart=e=>{markNode(i);e.dataTransfer.setData('text/plain',label)};
    button.ondragover=e=>e.preventDefault();
    button.ondrop=e=>{e.preventDefault();if(e.dataTransfer.getData('text/plain')===flow[activeNode])reorderNode(i)};
    host.append(button);
  });
  markNode(activeNode);
}
byId('moveLeft').onclick=()=>reorderNode(activeNode-1);
byId('moveRight').onclick=()=>reorderNode(activeNode+1);
drawFlow();
byId('return').onclick=()=>origin==='archive'?archive():origin==='tasks'?show('tasks'):show('editor');
function telemetryOwner(key){
  const cmg=key.match(/^adcs\.cmg\.gimbal_(?:angle_rad|rate_rad_s)_([0-3])$/);
  if(cmg)return (Number(cmg[1])+1)+' 号 CMG';
  const thruster=key.match(/^propulsion\.thrust_force_n_(\d+)$/);
  if(thruster)return '推力器 '+(Number(thruster[1])+1);
  const wheel=key.match(/^adcs\.(?:rw|reaction_wheel)\.[^.]+_(\d+)$/) ||
    (signals[key]?.[0].includes('反作用轮') && key.match(/^adcs\.control\.applied_torque_nm_(\d+)$/));
  if(wheel)return '反作用轮 '+(Number(wheel[1])+1);
  const owners=[
    [/^mission\./,'整星任务管理'],
    [/^ground_station\.|^comm\.radio\.(selected_station|visible_station_count)$/,'地面站'],[/^comm\.antenna\./,'天线'],[/^comm\.transmitter\./,'发射机'],
    [/^comm\.link_budget\./,'链路预算'],[/^comm\.(storage|data)\.|^storage\./,'星上存储'],[/^comm\.data_queue\./,'数据队列'],
    [/^thermal\.radiator/,'散热器'],[/^thermal\.heater/,'加热器'],[/^thermal\.node\./,'热节点'],
    [/^adcs\.mtb\./,'磁力矩器'],[/^adcs\.cmg\./,'控制力矩陀螺'],[/^propulsion\.thruster/,'推力器'],
    [/^payload\.sensor\./,'载荷传感器'],[/^eps\.power_sink\./,'用电负载'],[/^battery_capacity_j$/,'蓄电池'],
    [/^orbit\./,'轨道与环境'],[/star_tracker/,'星敏感器'],[/magnetometer/,'磁强计'],[/sun_sensor/,'太阳敏感器'],[/^adcs\.(sensor|imu)\./,'IMU'],
    [/^adcs\.(rw|reaction_wheel)\./,'反作用轮组'],[/^attitude\.truth/,'星体真值'],[/^adcs\.fusion/,'姿态估计'],[/^adcs\./,'姿态控制'],
    [/^eps\.(effective_)?battery/,'蓄电池'],[/^eps\.solar/,'太阳电池阵'],[/^eps\.pdu/,'配电单元'],[/^eps\./,'电源'],[/^thermal\./,'热控'],
    [/^data\.|^comm_data\.storage/,'星上存储'],[/^comm\.waveform\./,'调制与纠错'],[/^comm\.fec\./,'业务下传'],[/^comm\.ground_rx\./,'地面接收'],[/^comm/,'通信数传'],[/^propulsion\.fuel/,'燃料贮箱'],[/^propulsion/,'推进'],[/^payload/,'载荷']];
  return owners.find(([pattern])=>pattern.test(key))?.[1]||'运行状态';
}
const replayFaultEvents=document.createElement('details');
replayFaultEvents.className='replay-fault-events';
byId('scrub').closest('.playbar').after(replayFaultEvents);

function hasReplayThrust(row){
  return ['propulsion.total_thrust_n','propulsion.thrust_force_n_0','propulsion.thrust_force_n_1']
    .some(key=>Number.isFinite(row[key]));
}
function readOfflineManeuverPlan(task){
  const values=task?.parameters?.values??task?.parameters;
  const count=values?.propulsion_thruster_count??2;
  if(!(values?.propulsion_enabled??values?.enable_propulsion)||![1,2].includes(count))return null;
  let pulses=values.pulse_schedule;
  if(pulses!=null&&!Array.isArray(pulses))return null;
  if(!pulses?.length){
    const start=values.propulsion_burn_start_s,width=values.propulsion_burn_on_time_s;
    if(!Number.isFinite(start)||!Number.isFinite(width))return null;
    pulses=width===0||start>=task.simulation?.duration_s?[]:[[start,...Array(count).fill(width)]];
  }
  if(pulses.some(pulse=>!Array.isArray(pulse)||pulse.length!==count+1||
      pulse.some(value=>!Number.isFinite(value)||value<0)||pulse.slice(1).some(width=>!Number.isFinite(pulse[0]+width))))return null;
  return {source:'initial_configuration',thruster_count:count,
    windows:pulses.flatMap(([start,...widths])=>widths.flatMap((width,index)=>width>0?
      [{thruster_index:index,start_s:start,end_s:start+width}]:[]))};
}

const replayViewSwitch=document.createElement('div');
replayViewSwitch.className='actions archive-replay-views';
replayViewSwitch.setAttribute('role','group');
replayViewSwitch.setAttribute('aria-label','回放视图');
const [genericReplayButton,maneuverReplayButton]=['遥测曲线','推进与变轨'].map(label=>{
  const button=document.createElement('button');button.type='button';button.textContent=label;
  replayViewSwitch.append(button);return button;
});
const maneuverReplayTime=document.createElement('output');
replayViewSwitch.append(maneuverReplayTime);
byId('scrub').closest('.playbar').after(replayViewSwitch);
const offlineManeuverHost=document.createElement('div');
offlineManeuverHost.hidden=true;
byId('plot').after(offlineManeuverHost);
let offlineManeuverPanel=null,offlineManeuverHistory=[],offlineManeuverPlan=null,showOfflineManeuver=false;
let replayEnergyAvailable=false,replayWaveformAvailable=false;
function setOfflineReplayView(maneuver){
  showOfflineManeuver=maneuver;
  genericReplayButton.setAttribute('aria-pressed',String(!maneuver));
  maneuverReplayButton.setAttribute('aria-pressed',String(maneuver));
  genericReplayButton.classList.toggle('primary',!maneuver);
  maneuverReplayButton.classList.toggle('primary',maneuver);
  const header=byId('signal').closest('.chart-head');
  header.hidden=byId('plot').hidden=maneuver;
  offlineManeuverHost.hidden=maneuverReplayTime.hidden=!maneuver;
  byId('energyReplay').hidden=maneuver||!replayEnergyAvailable;
  byId('waveformReplay').hidden=maneuver||!replayWaveformAvailable;
  offlineManeuverPanel?.select(!offlineManeuverHost.hidden);
  if(maneuver){
    byId('attitudeSource').hidden=true;
    signalContext.hidden=true;
  }
}
genericReplayButton.onclick=()=>{stopPlayback();setOfflineReplayView(false);draw()};
maneuverReplayButton.onclick=async()=>{
  stopPlayback();
  const currentRows=rows;
  try{
    if(!offlineManeuverPanel){
      const {mountManeuverPanel}=await import('./propulsion-maneuver-view.js');
      if(currentRows!==rows||byId('replay').hidden)return;
      offlineManeuverPanel??=mountManeuverPanel(offlineManeuverHost);
    }
    setOfflineReplayView(true);draw();
  }catch(error){byId('notice').textContent='无法打开推进回放。'+error.message}
};

function replayEventChanges(rows,labels={}){
  const changes=[];
  const kinds={fault:'故障',degradation:'退化',constraint:'运行约束'};
  const previous={};
  for(const [index,row] of rows.entries()){
    for(const [kind,title] of Object.entries(kinds)){
      const value=row['label.'+kind+'_active'];
      const ids=row['event.active_'+kind+'_ids'];
      if(!Array.isArray(ids)&&![0,1,false,true].includes(value))continue;
      // Older runs may have only the per-category flag.
      const current=new Set(Array.isArray(ids)&&ids.length?ids:value?[null]:[]);
      const before=previous[kind]??new Set();
      const record=(id,action)=>{
        const name=id&&Object.hasOwn(labels,id)?labels[id]:title;
        changes.push({index,time:row.time_s,description:action+' · '+name});
      };
      for(const id of before)if(!current.has(id))record(id,'首个解除帧');
      for(const id of current)if(!before.has(id))record(id,'首个生效帧');
      previous[kind]=current;
    }
  }
  return changes;
}
function renderReplayFaultEvents(labels){
  const changes=replayEventChanges(rows,labels);
  replayFaultEvents.hidden=!changes.length;replayFaultEvents.open=false;
  const summary=document.createElement('summary'),list=document.createElement('ul');
  summary.textContent='仿真事件 · '+changes.length+' 处状态变化';
  for(const {index,time,description} of changes){
    const item=document.createElement('li'),button=document.createElement('button');
    button.type='button';button.textContent=Number(time.toFixed(6))+' s · '+description;
    button.onclick=()=>{stopPlayback();byId('scrub').value=index;draw()};
    item.append(button);list.append(item);
  }
  replayFaultEvents.replaceChildren(summary,list);
}
function playback(points,source,identity,back,runtimeSettings={},runId=null,observation=null,attempts=[],maneuverPlan=null,eventLabels={}) {
  const available=Object.keys(signals).filter(k=>points.some(p=>Number.isFinite(p[k])));
  if(!available.length){byId('notice').textContent='该运行没有本版支持显示的遥测信号。';return}
  rows=points.filter(p=>Number.isFinite(p.time_s)); if(!rows.length)return;
  replayViewSwitch.hidden=!rows.some(hasReplayThrust);
  offlineManeuverPlan=maneuverPlan;
  offlineManeuverHistory=replayViewSwitch.hidden?[]:rows.map(row=>({
    time:row.time_s,sequence:row.sample_index,values:row,
  }));
  const exporter=byId('telemetryExport');
  exporter.open=false;exporter.hidden=!runId;
  if(runId){
    const base='/runs/'+encodeURIComponent(runId)+'/artifacts/results/telemetry.';
    byId('telemetryCsv').href=base+'csv';byId('telemetryJsonl').href=base+'jsonl';
  }
  packetWaveforms=attempts;
  waveformObservation=observation;
  const packetMode=observation?.scope==='business_packet';
  replayWaveformAvailable=packetMode||rows.some(row=>Array.isArray(row['comm.waveform.rx_i']));
  byId('waveformPacketPicker').hidden=!packetWaveforms.length;
  byId('waveformPacket').replaceChildren(...packetWaveforms.map((packet,index)=>new Option(
    packet.packet_sequence+' 号包 · 第 '+packet.attempt+' 次发送',index)));
  byId('waveformNote').textContent=packetMode?
    '译码前统计编码比特。译码后统计业务载荷比特，填充位和卷积码尾位不计入分母。':
    '独立短帧诊断。译码前统计编码比特，译码后统计信息比特。';
  const joules=rows[0]['eps.battery_capacity_j'];
  byId('study').hidden=back==='editor' || !Number.isFinite(joules) || joules<=0 || !rows.some(r=>Number.isFinite(r['eps.battery_soc']));
  byId('spread').value=20;
  origin=back;
  byId('source').textContent=source; byId('identity').textContent=identity;
  const frequencies=rows.map(row=>row['comm.link_budget.carrier_frequency_hz']).filter(value=>Number.isFinite(value)&&value>0);
  const installed=runtimeSettings['downlink_configuration.carrier_frequency_hz'];
  const frequency=frequencies[0]??installed;
  const changed=frequencies.some(value=>value!==frequency);
  const carrier=byId('replayCarrier');
  carrier.hidden=!Number.isFinite(frequency);
  carrier.textContent=carrier.hidden?'':changed?'初始载波 '+frequency/1e9+' GHz · 运行中有频点切换':
    '本次载波频率 '+frequency/1e9+' GHz';
  const reference=available.filter(isReplayBoundary);
  const channels=available.filter(k=>!isReplayBoundary(k));
  const panel=byId('referenceFields'),list=panel.querySelector('dl');
  const refOwner=byId('referenceOwner'),search=byId('referenceSearch');
  const settingLabels={
    'downlink_configuration.atmospheric_attenuation':['下行链路','大气衰减'],
    'downlink_configuration.frequency_loss':['下行链路','频率损耗'],
    'downlink_configuration.packet_size_bits':['下行链路','分组大小（bit）'],
    'downlink_configuration.max_retransmissions':['下行链路','最大重传次数'],
    'downlink_configuration.feedback_delay_s':['下行链路','确认延时（s）'],
    'downlink_configuration.retransmission_timeout_s':['下行链路','重传超时（s）'],
    'downlink_configuration.window_size':['下行链路','下传窗口大小'],
    'downlink_configuration.fail_first_sequence':['下行链路','首发失败包序号'],
    'downlink_configuration.lose_first_ack_sequence':['下行链路','首次 ACK 丢失包序号'],
    'downlink_configuration.ground_buffer_packets':['下行链路','地面乱序缓存上限'],
    'downlink_configuration.ground_gap_wait_s':['下行链路','缺包等待超时（s）'],
    'downlink_configuration.ground_flow_control':['下行链路','地面接收流控'],
    'downlink_configuration.window_probe_interval_s':['下行链路','零窗口探测间隔（s）'],
    'downlink_configuration.drop_first_window_reopen':['下行链路','首次恢复窗口通告丢失'],
    'downlink_configuration.missing_sequence':['下行链路','持续丢失包序号'],
    'wheel_diagnostic_contract.wheel_inertia_kg_m2':['反作用轮组','诊断模型转动惯量（kg·m²）'],
    'resource_feedback_bridge_health.adcs.directional_violation_count':['姿态控制','功耗方向监测违规次数（全程）'],
  };
  const settings=Object.entries(runtimeSettings).filter(([key])=>Object.hasOwn(settingLabels,key));
  const refGroups=[...new Set([...reference.map(telemetryOwner),...settings.map(([k])=>settingLabels[k][0])])];
  refOwner.replaceChildren(new Option('全部来源',''),...refGroups.map(g=>new Option(g,g)));
  const total=reference.length+settings.length;
  search.value='';panel.hidden=!total;
  function filterReferences(){
    const query=search.value.trim().toLowerCase();
    const keys=reference.filter(k=>(!refOwner.value||telemetryOwner(k)===refOwner.value)
      && (signals[k][0]+' '+(k==='eps.battery.applied_power_w'?'模型输入功率 限幅前':'')+' '+k).toLowerCase().includes(query));
    list.replaceChildren();
    for(const k of keys){
      const term=document.createElement('dt'),value=document.createElement('dd');
      term.textContent=k==='eps.battery.applied_power_w'?'蓄电池 · 模型输入功率（限幅前）':signals[k][0];term.title=k;value.dataset.field=k;list.append(term,value);
    }
    let count=keys.length;
    for(const [key,reading] of settings){
      const [owner,label]=settingLabels[key];
      if((refOwner.value && refOwner.value!==owner)||!(owner+' '+label+' '+key).toLowerCase().includes(query))continue;
      const term=document.createElement('dt'),value=document.createElement('dd');
      term.textContent=owner+' · '+label;term.title=key;
      value.textContent=typeof reading==='boolean'?(reading?'启用':'关闭'):String(reading);
      list.append(term,value);count++;
    }
    byId('referenceCount').textContent=count?'显示 '+count+' / '+total+' 项':'没有匹配的参数';
  }
  filterReferences();
  refOwner.onchange=search.oninput=()=>{filterReferences();draw()};
  const owner=byId('signalOwner'),signal=byId('signal');
  const groups=[...new Set(channels.map(telemetryOwner))];
  owner.replaceChildren(new Option('全部来源',''),...groups.map(g=>new Option(g,g)));
  function filterSignals(){
    const previous=signal.value;
    const keys=channels.filter(k=>!owner.value||telemetryOwner(k)===owner.value);
    signal.replaceChildren(...keys.map(k=>{
      const option=new Option(signals[k][0].replace(/^整星数字样机\s*·\s*/,''),k);
      option.title=k;return option;
    }));
    if(keys.includes(previous))signal.value=previous;
  }
  filterSignals();owner.onchange=()=>{filterSignals();draw()};
  byId('scrub').max=rows.length-1; byId('scrub').value=0;
  renderReplayFaultEvents(eventLabels);
  byId('play').disabled=rows.length<2;
  byId('extent').textContent=rows[0].time_s.toFixed(2)+' – '+rows.at(-1).time_s.toFixed(2)+' s';
  replayEnergyAvailable=back!=='editor' && rows.some(r=>Number.isFinite(r['orbit.radius_m'])) &&
    rows.some(r=>Number.isFinite(r['eps.battery_soc']) || Number.isFinite(r['eps.solar_array_power_w']));
  setOfflineReplayView(false);
  if(replayEnergyAvailable)selectEnergyView('whole');
  show('replay'); draw();
}
const energyViews={
  whole:['整星结构','orbit.radius_m'],
  power:['电源功率流','eps.solar_array_power_w'],
  battery:['蓄电池','eps.battery_soc']
};
function selectEnergyView(view){
  const [title,signal]=energyViews[view];
  byId('energyReplay').dataset.view=view;
  byId('energyTitle').textContent=title;
  byId('energyArt').setAttribute('aria-label',title+'示意');
  for(const button of document.querySelectorAll('[data-energy]')){
    button.setAttribute('aria-pressed',String(button.dataset.energy===view));
  }
  if(byId('signalOwner').value && byId('signalOwner').value!==telemetryOwner(signal)){
    byId('signalOwner').value='';byId('signalOwner').onchange();
  }
  if([...byId('signal').options].some(option=>option.value===signal))byId('signal').value=signal;
}
for(const button of document.querySelectorAll('[data-energy]')){
  button.onclick=()=>{selectEnergyView(button.dataset.energy);draw()};
}
function drawEnergy(point){
  if(byId('energyReplay').hidden)return;
  byId('energyTime').textContent='仿真时间 '+Number(point.time_s.toPrecision(12))+' s';
  for(const [id,key] of [['solarReading','eps.solar_array_power_w'],['netReading','eps.net_power_w']]){
    byId(id).textContent=Number.isFinite(point[key])?point[key].toFixed(2)+' W':'缺测';
  }
  const soc=point['eps.battery_soc'];
  byId('socReading').textContent=Number.isFinite(soc)?(soc*100).toFixed(2)+'%':'缺测';
  byId('socMeter').hidden=!Number.isFinite(soc);
  if(Number.isFinite(soc))byId('socMeter').value=soc;
}
function drawCapacityScan() {
  const base = rows[0]['eps.battery_capacity_j']/3600;
  const percent = Number(byId('spread').value);
  byId('spreadValue').textContent='±'+percent+'%';
  const chart = byId('scanBars');
  chart.replaceChildren();
  for (const delta of [-percent,0,percent]) {
    const row=document.createElement('div'), label=document.createElement('span');
    const track=document.createElement('div'), bar=document.createElement('i');
    const value=document.createElement('strong');
    label.textContent=delta===0?'基准':(delta>0?'+':'')+delta+'%';
    value.textContent=Number((base*(1+delta/100)).toPrecision(6))+' Wh';
    track.className='scan-track';
    bar.style.width=(100+delta)/1.5+'%';
    if(delta===0)row.className='baseline';
    track.append(bar);row.append(label,track,value);chart.append(row);
  }
}
byId('study').onclick=()=>{
  const soc=rows.map(r=>r['eps.battery_soc']).filter(Number.isFinite);
  byId('baseCapacity').textContent=Number((rows[0]['eps.battery_capacity_j']/3600).toPrecision(6))+' Wh';
  byId('baseSpan').textContent=byId('extent').textContent;
  byId('baseSoc').textContent=(Math.min(...soc)*100).toFixed(4)+'%';
  drawCapacityScan();
  show('sensitivity');
};
byId('spread').oninput=drawCapacityScan;
byId('backToCurve').onclick=()=>{show('replay');draw()};
const attitudeModes=['无效','双矢量定姿','星敏定姿','星敏与双矢量融合','纯 IMU 递推','IMU 接替','姿态保持（等待有效 IMU）','姿态保持（等待有效星敏）','姿态保持（等待有效定姿输入）'];
const modcodModes=['无选档','BPSK 1/2','QPSK 1/2','QPSK 3/4'];
const modcodProfileKey='comm.transmitter.modcod_profile';
const payloadPhaseKey='payload.observation_phase';
const payloadPhases=['等待请求','准备中','采集中','观测结束','采集受限'];
const payloadViewKey='payload.sensor.target_in_fov';
const cssMaskKey='adcs.fusion.css_used_mask';
const cssSources=['未参与','1 号','2 号','1 号和 2 号'];
const signalContext=document.createElement('p');
signalContext.className='signal-context';
byId('plot').before(signalContext);
function explainSignal(key){
  if(key==='comm.link_budget.free_space_path_loss_db')return '由本次载波频率和星地斜距计算。大气衰减、指向损耗和其他链路损耗分别计入链路预算。';
  if(key==='comm.radio.ebn0_db')return '按原始数据速率估算。选定调制编码档位后的估算值见「下行估算 Eb/N₀」。';
  if(key==='comm.link_budget.predicted_ebn0_db')return '按当前下行速率或所选调制编码档位估算的每比特能量与噪声谱密度比。';
  if(key===cssMaskKey)return '显示本采样点实际用于修正姿态的粗太阳敏感器。';
  if(key.startsWith('adcs.fusion.css_sun_direction_b_'))return '使用有效光强修正已有姿态估计后得到的星体系太阳方向。没有光强参与时留空。';
  if(/^eps\.pdu\.(bus|adcs|payload|comm|heater)_limited_power_w$/.test(key))return '该支路受功率上限削减的部分，可与同支路的需求功率和实际供电功率对照。';
  if(/^eps\.loads\.(adcs|payload|comm)_power_w$/.test(key))return '设备当前工作状态产生的用电需求。配置限额时，实际供电功率见对应的配电支路信号。';
  if(key.startsWith('thermal.node_heat_input_'))return '热源和加热器输入该节点的功率。环境热流和节点间导热有独立信号。';
  if(key.startsWith('thermal.node_conduction_net_'))return '节点间导热的净功率，正值表示该节点净吸热，负值表示净放热。';
  if(key==='eps.battery.terminal_power_w')return '电池端实际功率，充电为正，放电为负。';
  if(key==='eps.battery.rejected_charge_w')return '受充电功率或荷电上限约束，电池未吸收的功率。';
  if(key==='eps.battery.unserved_demand_w')return '发电不足时，电池受放电功率或荷电下限约束而未能补足的净负载功率。';
  if(key===modcodProfileKey)return '显示每个采样点的选档结果。实际下传速率还受接收链路和存储数据量限制。';
  if(key===payloadPhaseKey)return '准备期间等待预热或模式切换。达到单次观测时长上限后，结束当前请求的采集。';
  if(/^adcs\.star_tracker\.raw_q[0-3]$/.test(key))return '星敏模块直接输出的姿态测量，表示惯性系到传感器壳体系的旋转。';
  if(/^adcs\.star_tracker\.q[0-3]$/.test(key))return '进入定姿前的星敏测量，使用参考星敏壳体系，受可见性、双机对齐和场景故障影响。';
  if(/^adcs\.sensor\.gyro_measured_body_/.test(key))return '陀螺测量按安装姿态换算至星体系，供定姿和控制使用。';
  if(/^adcs\.sensor\.gyro_measured_/.test(key))return '陀螺在 IMU 自身坐标系内的角速度测量。';
  if(/^propulsion\.(position|velocity)_/.test(key))return '推进试验中星体参考点在仿真惯性系中的平动状态。';
  if(key==='propulsion.thrust_force_b_x_n')return '1 号推力器施加的力在星体系 X 轴上的有符号投影。';
  if(key==='propulsion.fuel_mass_dot_kg_s')return '推进剂剩余质量的变化率；负值表示贮箱质量正在减少。';
  return '';
}
function drawRadioFrame(point){
  if(byId('waveformReplay').hidden)return;
  const prefix='comm.waveform.', side=byId('waveformSide').value;
  const packet=packetWaveforms[Number(byId('waveformPacket').value)];
  const value=key=>packet?packet[key]:point[prefix+key];
  const i=value(side+'_i'),q=value(side+'_q');
  const ci=value('constellation_i'),cq=value('constellation_q');
  const status=byId('waveformStatus'),plots=byId('waveformPlots');
  const updateText=(element,text)=>{if(element.textContent!==text)element.textContent=text};
  plots.hidden=!Array.isArray(i);
  byId('waveformSidePicker').hidden=byId('waveformBer').hidden=plots.hidden;
  if(plots.hidden){
    updateText(status,waveformObservation?.scope==='business_packet'?
      '本次运行未记录到 '+waveformObservation.packet_sequence+' 号包的完整发送。':'此采样点没有接收短帧。');
    return;
  }
  const modes=['','BPSK 1/2','QPSK 1/2','QPSK 3/4'];
  const profile=packet?packet.profile:point['comm.transmitter.modcod_profile'];
  const summarizedBer=keyPrefix=>{
    const ber=value(keyPrefix+'ber');
    if(!Number.isFinite(ber))return '缺测';
    return (100*ber).toFixed(2)+'%（'+
      value(keyPrefix+'bit_errors')+'/'+value(keyPrefix+'bit_count')+' bit）';
  };
  const hasFec=Number.isFinite(value('post_fec_ber'));
  const code=hasFec?(profile===3?' · 删余卷积码':' · 卷积码'):'';
  const source=packet?
    Number(packet.packet_tx_end_s.toPrecision(7))+' s 发送完成 · 地面反馈 '+({ack:'ACK',nack:'NACK',expired:'过期拒收'}[packet.receiver_feedback]||'缺测')+' · ':'';
  updateText(status,source+modes[profile]+code);
  updateText(byId('waveformBerBefore'),summarizedBer(''));
  updateText(byId('waveformBerAfter'),summarizedBer('post_fec_'));
  function chart(id,extent,xTitle,yTitle,paint){
    const canvas=byId(id),w=canvas.clientWidth,h=canvas.clientHeight,dpr=window.devicePixelRatio||1;
    if(!w||!h)return;
    canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);
    const c=canvas.getContext('2d');c.scale(dpr,dpr);
    const [xMin,xMax,yMax]=extent;
    const x=v=>38+(w-52)*(v-xMin)/(xMax-xMin),y=v=>(h-30)/2+8-(h-46)*v/(2*yMax);
    c.strokeStyle='#9db4bc';c.beginPath();c.moveTo(38,y(0));c.lineTo(w-14,y(0));c.moveTo(x(0),y(yMax));c.lineTo(x(0),y(-yMax));c.stroke();
    c.font='12px system-ui';c.fillStyle='#415b6a';c.fillText(yTitle,4,20);c.textAlign='right';c.fillText(xTitle,w-12,h-7);
    paint(c,x,y);
  }
  const dt=1000/value('sample_rate_hz'),span=(i.length-1)*dt;
  const amplitude=(a,b)=>[a,b].reduce((peak,samples)=>samples.reduce((max,v)=>Math.max(max,Math.abs(v)),peak),1);
  chart('iqPlot',[0,span,amplitude(i,q)],
    (packet?'包内时间 0–':'帧内时间 0–')+Number(span.toPrecision(4))+' ms','幅值',(c,x,y)=>{
      for(const [samples,color] of [[i,'#007b72'],[q,'#8752ad']]){
        c.strokeStyle=color;c.beginPath();samples.forEach((v,n)=>n?c.lineTo(x(n*dt),y(v)):c.moveTo(x(0),y(v)));c.stroke();
      }
      c.textAlign='left';c.fillStyle='#007b72';c.fillText('I',44,17);c.fillStyle='#8752ad';c.fillText('Q',60,17);
    });
  const scale=amplitude(ci,cq)*1.08;
  chart('constellationPlot',[-scale,scale,scale],'I','Q',(c,x,y)=>{
    c.fillStyle='#007b72';ci.forEach((v,n)=>{c.beginPath();c.arc(x(v),y(cq[n]),2.5,0,Math.PI*2);c.fill()});
  });
}
byId('waveformSide').onchange=()=>draw();
byId('waveformPacket').onchange=()=>draw();
function draw() {
  if(byId('replay').hidden || !rows.length)return;
  const index=Number(byId('scrub').value),point=rows[index];
  byId('prevFrame').disabled=index===0;
  byId('nextFrame').disabled=index===rows.length-1;
  const frameLabel=Number(point.time_s.toPrecision(9))+' s · 第 '+(index+1)+' 条原始记录';
  byId('scrub').setAttribute('aria-valuetext',frameLabel);
  for(const value of byId('referenceFields').querySelectorAll('[data-field]')){
    const k=value.dataset.field;value.textContent=Number.isFinite(point[k])?Number(point[k].toPrecision(7))+' '+signals[k][1]:'缺测';
  }
  if(showOfflineManeuver){
    maneuverReplayTime.textContent=frameLabel;
    offlineManeuverPanel.paint({values:point,time:point.time_s,history:offlineManeuverHistory,plan:offlineManeuverPlan});
    return;
  }
  const key=byId('signal').value;
  drawRadioFrame(point);
  signalContext.textContent=explainSignal(key);
  signalContext.hidden=!signalContext.textContent;
  const modeKey='adcs.fusion.source_mode',mode=point[modeKey],badge=byId('attitudeSource');
  badge.hidden=!rows.some(r=>Number.isFinite(r[modeKey]));
  badge.textContent='当前定姿方式 · '+(attitudeModes[mode]??'缺测');
  byId('plot').hidden=!key;
  if(!key){byId('reading').textContent=point.time_s+' s';return}
  const unit=signals[key][1];
  byId('signal').title=key==='orbit.eclipse_factor'?'太阳可见比例：0 为全食，1 为全照，中间值为部分遮挡。':key;
  drawEnergy(point);
  const format=v=>Number(v.toPrecision(6)).toString();
  const ratio=['eps.battery_soc','comm.waveform.ber','comm.waveform.post_fec_ber',
    'comm.fec.pre_fec_ber','comm.fec.post_fec_ber'].includes(key);
  const stateLabels={
    'comm.fec.flow_paused':['可发新包','暂停发新包'],
    [modeKey]:attitudeModes,
    [cssMaskKey]:cssSources,
    [modcodProfileKey]:modcodModes,
    [payloadPhaseKey]:payloadPhases,
    [payloadViewKey]:['视场外','视场内'],
  }[key];
  const discrete=Boolean(stateLabels);
  const labelValue=v=>discrete?(stateLabels[v]??format(v)):ratio ? (v*100).toFixed(4)+'%' : format(v);
  const reading=Number.isFinite(point[key]) ? labelValue(point[key])+(ratio||discrete||!unit?'':' '+unit) : '缺测';
  byId('reading').textContent=format(point.time_s)+' s　'+reading;
  const canvas=byId('plot'),w=canvas.clientWidth,h=canvas.clientHeight,dpr=window.devicePixelRatio||1;
  canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);
  const c=canvas.getContext('2d');c.scale(dpr,dpr);
  const values=rows.map(r=>r[key]).filter(Number.isFinite);
  const lo=Math.min(...values),hi=Math.max(...values);
  const x=t=>75+(t-rows[0].time_s)/(rows.at(-1).time_s-rows[0].time_s||1)*(w-93);
  const y=v=>lo===hi?h/2:16+(hi-v)/(hi-lo)*(h-48);
  c.font='12px system-ui'; c.fillStyle='#4c6573';c.strokeStyle='#d7e1e3';
  const ticks=discrete?[...new Set(values)].sort((a,b)=>a-b):Array.from({length:hi===lo?1:5},(_,i)=>lo+(hi-lo)*i/4);
  for(const v of ticks){c.beginPath();c.moveTo(74,y(v));c.lineTo(w-12,y(v));c.stroke();c.fillText(key===modeKey?(['无效','双矢量','星敏','融合','IMU 递推','IMU 接替','等待 IMU','等待星敏'][v]??format(v)):labelValue(v),2,y(v)+4)}
  c.beginPath();let started=false,previousY;
  for(const r of rows){if(!Number.isFinite(r[key])){started=false;continue}if(started){if(discrete)c.lineTo(x(r.time_s),previousY);c.lineTo(x(r.time_s),y(r[key]))}else c.moveTo(x(r.time_s),y(r[key]));previousY=y(r[key]);started=true}
  c.lineWidth=2.5;c.strokeStyle='#007b72';c.stroke();
  c.setLineDash([4,4]);c.lineWidth=1;c.beginPath();c.moveTo(x(point.time_s),8);c.lineTo(x(point.time_s),h-18);c.stroke();
  if(Number.isFinite(point[key])){c.fillStyle='#007b72';c.beginPath();c.arc(x(point.time_s),y(point[key]),5,0,Math.PI*2);c.fill()}
  c.fillStyle='#4c6573';c.fillText(format(rows[0].time_s)+' s',70,h-3);
  c.textAlign='right';c.fillText(format(rows.at(-1).time_s)+' s',w-12,h-3);
}
function stopPlayback() {
  clearInterval(replayTimer);
  replayTimer = null;
  byId('play').textContent='逐点播放';
}
byId('play').onclick=()=>{
  if(replayTimer){stopPlayback();return}
  const scrub=byId('scrub');
  if(Number(scrub.value)>=rows.length-1)scrub.value=0;
  draw();
  byId('play').textContent='暂停播放';
  replayTimer=setInterval(()=>{
    scrub.value=Number(scrub.value)+1;
    draw();
    if(Number(scrub.value)>=rows.length-1)stopPlayback();
  },600);
};
byId('plot').onclick=e=>{
  stopPlayback();
  const rect=e.currentTarget.getBoundingClientRect();
  const fraction=Math.max(0,Math.min(1,(e.clientX-rect.left-75)/(rect.width-93)));
  const target=rows[0].time_s+fraction*(rows.at(-1).time_s-rows[0].time_s);
  let nearest=0;
  for(let i=1;i<rows.length;i++)if(Math.abs(rows[i].time_s-target)<Math.abs(rows[nearest].time_s-target))nearest=i;
  byId('scrub').value=nearest;
  draw();
};
byId('signal').onchange=draw;
byId('scrub').oninput=()=>{stopPlayback();draw()};
for(const [button,delta] of [['prevFrame',-1],['nextFrame',1]]){
  byId(button).onclick=()=>{
    stopPlayback();
    byId('scrub').value=Number(byId('scrub').value)+delta;
    draw();
  };
}
window.addEventListener('resize',draw);
function readRoute() {
  const [path,query]=location.hash.slice(1).split('?');
  if(path==='live/limited'||path==='live/continuous'){
    const continuous=path.endsWith('/continuous');
    if(sessionStorage.getItem('studio.live.whole_spacecraft.'+continuous))
      sessionStorage.setItem('studio.live.whole_spacecraft.monitorMode',continuous?'continuous':'limited');
    liveMonitorRequest?.abort();liveMonitorRequest=new AbortController();
    byId('liveArchive').href=studioArchiveHref(continuous);
    show('liveWorkspace');
    mountSessionConsole(byId('liveMonitor'),{object_id:'whole_spacecraft',name_zh:'整星'},continuous,liveMonitorRequest.signal,null,{monitorOnly:true});
    return;
  }
  if(path.startsWith('replay/') && path.length>7){openRun(path.slice(7));return}
  if(path==='design' || (!path && objectRoute)){show('editor');return}
  if(path==='tasks'){byId('tasksNav').click();return}
  if(path==='archive'){archive();return}
  spacecraftStudio.openView(path?.split('/').slice(1).join('/'),new URLSearchParams(query).get('part'));
  show('model');
}
window.addEventListener('hashchange',readRoute);
readRoute();
