'use strict';
const transferTelemetryFields=[
  ...['phase','first_start_s','second_start_s','target_altitude_m','planned_fuel_kg','j2',
    'compensate_j2','elements_mode','remaining_delta_v_m_s','arrival_s','position_error_m','velocity_error_m_s',
    'navigation_status','navigation_rms_m','navigation_warning','estimate_s','correction_start_s','target_orbit','reference_m']
    .map(key=>'transfer.'+key),
  ...[...'xyz'].flatMap(axis=>['orbit.position_m_'+axis,'orbit.velocity_m_s_'+axis]),
];
function transferStage(values,time){
  const phase=values['transfer.phase'],correct=values['transfer.correction_start_s'];
  const thrust=values['propulsion.total_thrust_n'];
  if(phase===2&&thrust===0)return '等待出发推力';
  if(correct>0&&phase===3&&time<=correct)return '中途调姿';
  if(phase===4){
    const fix=correct>0&&time<values['transfer.second_start_s'];
    if(thrust===0)return fix?'等待中途修正推力':'等待入轨推力';
    if(fix)return '中途修正点火';
  }
  if(phase===5&&thrust>0)return '入轨点火';
  return ['待命','出发调姿','出发点火','入轨调姿','入轨点火','点火完成','未满足点火条件或错过窗口','已取消','已规划，等待执行','调姿已暂停','姿态越限，已停止点火'][phase];
}
function interpolateLivePose(scene, before, after, fraction){
  const blend=(a,b)=>a+(b-a)*fraction;
  if(scene.kind==='orbit-position')return before.map((value,index)=>blend(value,after[index]));
  const offset=scene.kind==='orbit'?2:0;
  const a=before.slice(offset),b=after.slice(offset);
  const normA=Math.hypot(...a),normB=Math.hypot(...b);
  if(Math.abs(normA-1)>0.01||Math.abs(normB-1)>0.01)return null;
  const start=a.map(value=>value/normA),end=b.map(value=>value/normB);
  const dot=Math.max(-1,Math.min(1,start.reduce((sum,value,index)=>sum+value*end[index],0)));
  if(dot<0)for(let i=0;i<end.length;i++)end[i]=-end[i];
  let q;
  if(Math.abs(dot)>0.9995){
    q=start.map((value,index)=>blend(value,end[index]));
    const norm=Math.hypot(...q);q=q.map(value=>value/norm);
  }else{
    const angle=Math.acos(Math.abs(dot)),sin=Math.sin(angle);
    const left=Math.sin((1-fraction)*angle)/sin,right=Math.sin(fraction*angle)/sin;
    q=start.map((value,index)=>left*value+right*end[index]);
  }
  return [...before.slice(0,offset).map((value,index)=>blend(value,after[index])),...q];
}

function readLiveGroundLink(values){
  const [station,active,...position]=wholeGroundLinkFields.map(field=>values?.[field]);
  if(!Number.isInteger(station)||station<0||![0,1,false,true].includes(active))return null;
  if(station&&!position.every(Number.isFinite))return null;
  if(station&&Number.isFinite(values[groundStationHeightField]))position.push(values[groundStationHeightField]);
  return {station,active:Boolean(active),position};
}

const liveMissionModes=['待机','观测','数传','安全','观测与数传（兼容）'];
const liveMissionModeKeys=['standby','observation','downlink','safe','inertialPoint'];
const liveModcodProfiles=['未采用档位','BPSK 1/2','QPSK 1/2','QPSK 3/4'];
const heaterNodes=[
  ['battery','蓄电池'],['electronics','电子设备'],['payload','有效载荷'],['adcs','姿控'],
  ['structure','星体结构'],['solar_panel','太阳电池阵'],['comm','通信'],['propulsion','推进'],
];
const heaterCircuits=heaterNodes.slice(0,2);
const heaterLabel=key=>heaterNodes.find(([name])=>name===key)?.[1]??key;
const heaterLoopKey=(circuit,field)=>'thermal.heater_loop.'+circuit+'.'+field;
const heaterLoopValue=(values,circuit,field)=>values?.[heaterLoopKey(circuit,field)]??
  (circuit==='battery'?values?.['thermal.heater.'+field]:undefined);
const transmitterFrequencyFields=['comm.link_budget.carrier_frequency_hz','comm.link_budget.free_space_path_loss_db',
  'comm.link_budget.predicted_ebn0_db','comm.downlink_rate_bps','comm.radio.selected_station'];
const transmitterFrequencyActions={set:'设置载波频率',restore:'恢复装机频率'};
function transmitterFrequencySummary(values){
  const [freq,loss,ebn0,rate,station]=transmitterFrequencyFields.map(key=>values?.[key]);
  if(!Number.isFinite(freq)||freq<=0)return '等待载波遥测';
  return ['载波 '+freq/1e9+' GHz',station>0?station+' 号地面站':'',
    Number.isFinite(loss)?'自由空间路径损耗 '+loss.toFixed(2)+' dB':'',
    Number.isFinite(ebn0)?'预测 Eb/N₀ '+ebn0.toFixed(2)+' dB':'',
    Number.isFinite(rate)?'实际下传 '+(rate/1000).toFixed(1)+' kbit/s':''].filter(Boolean).join(' · ');
}
const stationReceptionModes=['plan','hold','window'];
const stationReceptionLabels=['按配置接收','暂停接收','按临时窗口接收'];
const stationReceptionFields=station=>['reception_mode_code','reception_start_s','reception_end_s','available','has_access']
  .map(field=>'ground_station.station_'+station+'.'+field);
function stationReceptionSummary(values,station){
  const [mode,start,end,available,visible]=stationReceptionFields(station).map(key=>values?.[key]);
  const selected=values?.['comm.radio.selected_station'];
  if(!Number.isInteger(mode))return '暂无地面站接收遥测';
  return [station+' 号站 · '+stationReceptionLabels[mode],
    mode===2?'窗口 '+start+'–'+end+' s':'',
    available?'允许接收':'暂不可接收',visible?'几何可见':'几何不可见',
    selected?'当前 '+selected+' 号站':'暂无可用站'].filter(Boolean).join(' · ');
}
const linkThresholdFields=['comm.link_budget.required_ebn0_db','comm.link_budget.minimum_margin_db',
  'comm.link_budget.threshold_override','comm.link_budget.margin_db','comm.link_budget.margin_ok','comm.downlink_rate_bps'];
const linkThresholdActions={set:'设置门限',restore:'恢复配置门限'};
const linkThresholdParameterLabels={action:'门限操作',required_ebn0_db:'所需 Eb/N₀（dB）',minimum_margin_db:'最低链路余量（dB）'};
function linkThresholdSummary(values){
  const [required,minimum,override,margin,ok,rate]=linkThresholdFields.map(key=>values?.[key]);
  if(!Number.isFinite(minimum))return '暂无链路门限遥测';
  return [override?'遥控门限':'配置门限',
    Number.isFinite(required)?'所需 Eb/N₀ '+required+' dB':'未配置统一 Eb/N₀ 门限',
    '最低余量 '+minimum+' dB',
    Number.isFinite(margin)?'当前余量 '+margin.toFixed(2)+' dB · '+(ok?'余量达标':'余量不足'):'暂无余量估算',
    Number.isFinite(rate)?'实际下传 '+(rate/1000).toFixed(1)+' kbit/s':''].filter(Boolean).join(' · ');
}
const transmitterPowerFields=['comm.transmitter.configured_rf_power_w','comm.transmitter.actual_rf_power_w',
  'comm.transmitter.installed_rf_power_w','eps.loads.comm_power_w','comm.link_budget.predicted_ebn0_db','comm.downlink_rate_bps'];
const transmitterPowerActions={set:'设置发射功率',restore:'恢复装机功率'};
function transmitterPowerSummary(values){
  const [configured,actual,,load,ebn0,rate]=transmitterPowerFields.map(key=>values?.[key]);
  if(!Number.isFinite(configured))return '等待发射功率遥测';
  return ['设定功率 '+configured+' W',
    Number.isFinite(actual)?'实际射频 '+actual+' W':'',
    Number.isFinite(load)?'数传支路 '+load.toFixed(1)+' W':'',
    Number.isFinite(ebn0)?'预测 Eb/N₀ '+ebn0.toFixed(2)+' dB':'',
    Number.isFinite(rate)?'实际下传 '+(rate/1000).toFixed(1)+' kbit/s':''].filter(Boolean).join(' · ');
}
const transmitterModes=['auto','on','off'];
const transmitterModeLabels=['随下传请求','请求开机','关机'];
const transmitterModeField='comm.transmitter.mode_code';
const transmitterStartupFields=['requested','powered','ready','elapsed_s'].map(key=>'comm.transmitter.startup_'+key);
function transmitterModeSummary(values){
  const mode=values?.[transmitterModeField],[request,powered,ready,elapsed]=transmitterStartupFields.map(key=>values?.[key]);
  if(request==null)return '等待发射机遥测';
  if(mode===2)return '发射机已关机';
  const state=!request?'无开机请求':!powered?'等待数传支路供电':
    ready?'发射机已就绪':'发射机启动中';
  return [transmitterModeLabels[mode],state,request&&powered&&Number.isFinite(elapsed)?elapsed.toFixed(2)+' s':'']
    .filter(Boolean).join(' · ');
}
const payloadInstrumentModes=['inherit','off','standby'];
const payloadInstrumentLabels=['按任务请求运行','关机','上电待机'];
const payloadPhaseLabels=['空闲','准备中','采集中','观测完成','等待许可'];
const payloadSequenceFields=['status_code','target_frames','acquired_frames','stopped_s']
  .map(key=>'payload.sensor.sequence.'+key);
const payloadSequenceActions={start:'执行序列',cancel:'取消序列',inherit:'交回任务控制'};
function payloadSequenceSummary(values){
  const [status,requested,actual,stop]=payloadSequenceFields.map(key=>values?.[key]);
  const phase=['按任务控制','序列执行中','序列已完成','序列已取消','达到观测时长上限'][status];
  if(!phase)return '等待载荷采集遥测';
  return [phase,status?'已采集 '+actual+' / '+requested+' 帧':'',
    Number.isFinite(stop)?'结束 '+stop.toFixed(2)+' s':''].filter(Boolean).join(' · ');
}
const payloadInstrumentFields=["payload.instrument.control_mode_code","payload.observation_phase","payload.observation_expected_power_w","payload.generated_bps","payload.cumulative_observation_data_bits","payload.instrument.powered"];
const payloadExposureFields=["payload.sensor.frame_rate_hz","payload.sensor.integration_time_s","payload.sensor.cumulative_frames","payload.cumulative_observation_data_bits","payload.sensor.target_in_fov"];
const payloadInstrumentEffect=values=>{
  const [mode,phase,power,rate,bits,powered]=payloadInstrumentFields.map(field=>values?.[field]);
  if(!Number.isFinite(mode))return '等待载荷仪器遥测';
  return [payloadInstrumentLabels[mode],mode===2&&powered===0?'等待支路供电':payloadPhaseLabels[phase],
    Number.isFinite(power)?'请求功耗 '+power.toFixed(1)+' W':'',
    Number.isFinite(rate)?'生成速率 '+rate.toFixed(0)+' bit/s':'',
    Number.isFinite(bits)?'累计生成 '+bits.toFixed(0)+' bit':''].filter(Boolean).join(' · ');
};
const payloadExposureEffect=values=>{
  const [rate,period,frames,bits,inView]=payloadExposureFields.map(field=>values?.[field]);
  if(![rate,period,frames,bits].every(Number.isFinite)||rate<=0)return '等待按帧采集遥测';
  return [rate+' 帧/s','积分 '+period+' s',inView?'目标在视场内':'目标在视场外',
    '累计 '+frames+' 帧','累计生成 '+bits.toFixed(0)+' bit'].join(' · ');
};
const radiatorNodes=['electronics','payload'];
const radiatorModes=['auto','deploy','stow'];
const radiatorModeLabels=['自动温控','手动展开','手动收起'];
const radiatorControlFields=node=>['thermal.radiator.'+node+'.deployable','thermal.radiator.'+node+'.mode_code',
  'thermal.'+node+'_radiator_on','thermal.'+node+'_radiator_rejected_w'];
function radiatorSummary(values,node){
  const [deployable,mode,on,rejected]=radiatorControlFields(node).map(field=>values?.[field]);
  if(!Number.isFinite(rejected))return '等待散热器遥测';
  const status=deployable?(on?'已展开':'已收起'):'固定安装';
  return heaterLabel(node)+'散热器 · '+status+' · 排热 '+rejected.toFixed(1)+' W'+
    (deployable&&radiatorModeLabels[mode]?' · '+radiatorModeLabels[mode]:'');
}
const heaterModeNames=['自动温控','强制开启','强制关闭'];
const pduRecoveryBranches=['姿控','加热器','数传','载荷'];
const pduSheddingFields=['shed_order_code','shed_order_override','adcs_min_soc','heater_min_soc','comm_min_soc','payload_min_soc']
  .map(field=>'eps.pdu.'+field);
const pduSheddingActions={set:'设置卸载顺序',restore:'恢复装机门限'};
function pduSheddingSummary(values){
  const [code,override,...thresholds]=pduSheddingFields.map(key=>values?.[key]);
  if(!Number.isFinite(code))return '等待支路卸载遥测';
  const ordered=pduRecoveryOrder(code).map(id=>pduRecoveryBranches[id-1]+' '+(100*thresholds[id-1]).toFixed(1)+'%');
  return (override?'遥控卸载顺序':'装机卸载顺序')+' · '+ordered.join(' → ');
}
const pduRecoveryFields=['order_code','delay_s','waiting_code','off_mask'].map(field=>'eps.pdu.recovery_'+field);
const installedPowerLoadFields=['requested','enabled','demand_w'].map(field=>'eps.power_sink.'+field);
const pduRecoveryOrder=code=>code?[...String(code)].map(Number):[];
const pduRecoverySummary=values=>{
  const [code,delay,waiting]=pduRecoveryFields.map(key=>values?.[key]);
  if(!Number.isFinite(code))return '等待配电恢复遥测';
  if(!code)return '按保护条件直接恢复';
  const order=pduRecoveryOrder(code).map(branch=>pduRecoveryBranches[branch-1]).join(' → ');
  return order+' · 逐支路延时 '+delay+' s'+(waiting?' · 等待'+pduRecoveryBranches[waiting-1]:'');
};
const installedLoadSummary=values=>{
  const [requested,active,demand]=installedPowerLoadFields.map(key=>values?.[key]);
  if(!Number.isFinite(requested))return '等待负载遥测';
  const state=active?'已上电':requested?'等待支路供电':'已停机';
  return state+(Number.isFinite(demand)?' · 请求功率 '+demand.toFixed(1)+' W':'');
};
const batteryLimitOptionLabel=value=>({charge:'充电',discharge:'放电',set:'设置上限',restore:'恢复装机上限'}[value]??value);
const liveSensorCalibrationChannels={
  imu_gyro:['IMU 陀螺','rad/s','xyz'],
  imu_accel:['IMU 加速度计','m/s²','xyz'],
  mag:['磁强计','μT','xyz'],
  star:['星敏感器','°','xyz'],
  css:['粗太阳敏感器','','x'],
};
const calibrationPrefix=(channel,unit)=>'adcs.sensor_calibration.'+channel+'.'+unit+'.';
const sensorCalibrationFieldLabels={
  channel:'测量通道',unit:'装机编号',action:'标定操作',
  correction:'按 X、Y、Z 填写修正值（星敏感器填旋转向量，粗太阳敏感器仅首项可非零）',
};
const sensorCalibrationOptionLabel=value=>({
  apply:'设置修正值',restore:'恢复装机标定',
}[value]??(liveSensorCalibrationChannels[value]?.slice(0,2).filter(Boolean).join(' · ')||value));
function liveCalibrationText(values,channel,unit){
  const [label,symbol,axes]=liveSensorCalibrationChannels[channel];
  const prefix=calibrationPrefix(channel,unit);
  const correction=[...axes].map(axis=>values?.[prefix+axis]);
  if(!correction.every(Number.isFinite))return '';
  return unit+' 号'+label+' · 采样修正 '+correction.map(value=>Number(value.toPrecision(6))).join(' / ')+(symbol?' '+symbol:'');
}
const liveSensorRouteLabels={imu:'惯性测量单元（IMU）',star:'星敏感器',mag:'磁强计',css:'粗太阳敏感器'};
const liveSensorUnits=mask=>[1,2].filter(i=>mask&(1<<(i-1))).map(i=>i+' 号').join('、')||'无';
const commandMonitorFields=['mission.mode_code','mission.downlink_requested','comm.active','comm.downlink_rate_bps',
  'comm.radio.station_count','comm.radio.requested_station','comm.radio.selected_station','comm.cumulative_delivered_bits',
  'comm.transmitter.modcod_requested_profile','comm.transmitter.modcod_profile',
  'mission.timeline.status','mission.timeline.completed_steps','mission.timeline.remaining_steps','mission.timeline.total_steps',
  'mission.payload_requested','payload.active','payload.generated_bps',
  'adcs.actuator.primary_code','adcs.control.strategy_code','adcs.control.loop_enabled','adcs.control.active',
  'eps.pdu.adcs_enabled','eps.loads.adcs_power_w','eps.battery_soc','label.power_safe_mode_engaged',
  'eps.pdu.payload_enabled','eps.pdu.comm_enabled','eps.pdu.heater_enabled',
  'thermal.heater.heater_on','thermal.heater.power_w','thermal.heater.delivered_heat_w',
  'thermal.heater.node_temp_k','thermal.heater.setpoint_k','thermal.heater.hysteresis_k','thermal.heater.max_power_w',
  'propulsion.enabled','propulsion.burn_request_status','propulsion.thruster_count','propulsion.min_pulse_s',
  ...wholePowerBranches.map(([key])=>key)];

function liveBatteryState(energy,capacity,previousEnergy,previousCapacity){
  if(![energy,capacity,previousEnergy,previousCapacity].every(Number.isFinite)||capacity!==previousCapacity)return null;
  return energy>previousEnergy?'充电中':energy<previousEnergy?'放电中':'未充放电';
}

function liveTimeline(canvas,lanes){
  const ctx=canvas.getContext('2d');
  const height=canvas.height;
  let lastSample,lastCount;
  return function draw(samples){
    const newest=samples.at(-1);
    const width=Math.max(160,Math.round(canvas.clientWidth));
    if(newest===lastSample&&samples.length===lastCount&&width===canvas.width)return;
    if(width!==canvas.width)canvas.width=width;
    lastSample=newest;lastCount=samples.length;
    ctx.clearRect(0,0,width,height);
    if(!newest)return;
    const start=samples[0].t,end=newest.t;
    const plots=lanes.map(lane=>{
      const series=lane.series??[lane];
      const values=series.flatMap(({read})=>samples.map(read).filter(Number.isFinite));
      const [min,max]=lane.bounds?.(values)??[0,Math.max(1,...values)];
      return {series,min,max,format:lane.format};
    });
    const laneHeight=(height-24)/lanes.length;
    ctx.font='13px system-ui';ctx.fillStyle='#b8ced8';
    const labelWidth=Math.max(...plots.flatMap(({format,min,max})=>[min,max].map(value=>ctx.measureText(format(value)).width)));
    const right=width-12,left=Math.min(width*.48,Math.max(54,Math.ceil(labelWidth)+10));
    const x=t=>left+(right-left)*(t-start)/(end-start||1);
    plots.forEach(({series,format,min,max},i)=>{
      const base=(i+1)*laneHeight-6,top=i*laneHeight+9;
      const y=value=>base-(base-top)*(value-min)/(max-min);
      ctx.fillStyle=series.length===1?series[0].color:'#b8ced8';
      ctx.fillText(format(max),3,top+4,left-7);ctx.fillText(format(min),3,base+4,left-7);
      ctx.lineWidth=1;ctx.strokeStyle='#415b69';ctx.beginPath();ctx.moveTo(left,base);ctx.lineTo(right,base);ctx.stroke();
      if(min<0&&max>0){ctx.beginPath();ctx.moveTo(left,y(0));ctx.lineTo(right,y(0));ctx.stroke()}
      for(const {read,color,stepped} of series){
        ctx.strokeStyle=ctx.fillStyle=color;ctx.lineWidth=2;ctx.beginPath();
        let previous=null;
        for(const point of samples){
          const value=read(point);
          if(!Number.isFinite(value)){previous=null;continue}
          const px=x(point.t),py=y(value);
          if(previous&&point.sequence===previous.sequence+1){
            if(stepped)ctx.lineTo(px,y(read(previous)));
            ctx.lineTo(px,py);
          }else ctx.moveTo(px,py);
          previous=point;
        }
        ctx.stroke();
        if(Number.isFinite(read(newest))){
          ctx.beginPath();ctx.arc(x(end),y(read(newest)),3,0,2*Math.PI);ctx.fill();
        }
      }
    });
    ctx.fillStyle='#b8ced8';ctx.fillText(start+' s',left,height-5);
    if(end!==start){ctx.textAlign='right';ctx.fillText(end+' s',right,height-5);ctx.textAlign='left'}
  };
}

function mountLiveSolarCard(host){
  const panel=document.createElement('section');
  panel.className='live-solar';panel.hidden=true;
  panel.innerHTML='<section class="live-solar-metrics"><p>光照 <strong data-solar-light>—</strong></p>'+
    '<p>太阳电池阵功率 <strong data-solar-power>—</strong></p></section>'+
    '<canvas width="560" height="104" aria-label="太阳电池阵功率曲线，使用原始遥测"></canvas>';
  host.append(panel);
  const lightLabel=panel.querySelector('[data-solar-light]'),powerLabel=panel.querySelector('[data-solar-power]');
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {read:point=>point.solar?.[1],format:value=>value.toFixed(0)+' W',color:'#78daca'},
  ]);
  return {
    select(available){panel.hidden=!available;this.paint(null,[])},
    paint(solar,samples){
      if(panel.hidden)return;
      const [light,power]=solar??[];
      const state=light==null?'missing':light===0?'umbra':light===1?'sunlit':'penumbra';
      if(panel.dataset.illumination!==state)panel.dataset.illumination=state;
      const labels={missing:'缺测',umbra:'全影',sunlit:'日照',penumbra:'半影'};
      const lightText=solar?labels[state]+' · '+(light*100).toFixed(1)+'%':'缺测';
      const powerText=solar?power.toFixed(1)+' W':'缺测';
      if(lightLabel.textContent!==lightText)lightLabel.textContent=lightText;
      if(powerLabel.textContent!==powerText)powerLabel.textContent=powerText;
      draw(samples);
    }
  };
}

function mountLivePowerView(host){
  const panel=document.createElement('section');
  panel.className='live-power';panel.hidden=true;
  panel.innerHTML='<section class="live-power-heading"><p class="live-power-soc">荷电状态 <strong data-power-soc>—</strong></p>'+
    '<strong data-battery-state title="依据相邻原始遥测帧的电池储能变化判定">—</strong></section>'+
    '<section class="live-power-metrics"><p class="live-power-generation">发电 <strong data-power-generation>—</strong></p>'+
    '<p class="live-power-load" title="实际供给各用电设备的总功率">总负载 <strong data-power-load>—</strong></p>'+
    '<small data-power-light hidden></small></section>'+
    '<section class="live-branch-power" hidden aria-label="支路实际功耗"><dl>'+
    [...wholePowerBranches,[null,'其他负载']].map(([,label])=>'<section><dt>'+label+'</dt><dd>—</dd></section>').join('')+
    '</dl><p data-branch-change></p></section>'+
    '<canvas height="190" aria-label="总负载功率和荷电状态，共用时间轴"></canvas>';
  host.append(panel);
  const soc=panel.querySelector('[data-power-soc]'),state=panel.querySelector('[data-battery-state]');
  const generation=panel.querySelector('[data-power-generation]'),load=panel.querySelector('[data-power-load]');
  const lightLabel=panel.querySelector('[data-power-light]');
  const branches=panel.querySelector('.live-branch-power'),branchReadings=branches.querySelectorAll('dd');
  const branchChange=panel.querySelector('[data-branch-change]');
  const genRead=point=>point.v[1],loadRead=point=>point.values?.[wholeBranchTotal]??Math.max(0,point.v[1]-point.v[2]);
  const watt=value=>value.toFixed(1)+' W',percent=value=>value.toFixed(3)+'%';
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {format:watt,read:loadRead,color:'#b8c5f2'},
    {read:point=>100*point.v[3],format:percent,color:'#78daca',bounds:values=>[
      Math.max(0,Math.floor((Math.min(...values)-.01)*100)/100),
      Math.min(100,Math.ceil((Math.max(...values)+.01)*100)/100),
    ]},
  ]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[])},
    paint(frame,samples){
      if(panel.hidden)return;
      const [light,,,ratio,energy,capacity]=frame?.v??[];
      const previous=samples.at(-2);
      const flow=frame&&previous?.sequence===frame.sequence-1?liveBatteryState(energy,capacity,previous.v[4],previous.v[5]):null;
      state.dataset.batteryState=({'充电中':'charging','放电中':'discharging','未充放电':'idle'})[flow]??'unknown';
      state.textContent=flow??(frame?'等待下一帧':'—');
      soc.textContent=frame?percent(ratio*100):'—';
      generation.textContent=frame?watt(genRead(frame)):'—';
      load.textContent=frame?watt(loadRead(frame)):'—';
      const actual=wholePowerBranches.map(([key])=>frame?.values?.[key]);
      branches.hidden=!actual.every(Number.isFinite);
      if(!branches.hidden){
        const other=Math.max(0,loadRead(frame)-actual.reduce((sum,value)=>sum+value,0));
        [...actual,other].forEach((value,index)=>branchReadings[index].textContent=watt(value));
        branchReadings[5].parentElement.hidden=other<0.1;
        branchChange.textContent='';
        for(let i=samples.length-1;i>0;i--){
          const after=samples[i],before=samples[i-1];
          if(after.sequence!==before.sequence+1)continue;
          const changes=wholePowerBranches.flatMap(([key,label])=>{
            const delta=after.values?.[key]-before.values?.[key];
            const switched=(before.values?.[key]>=0.1)!==(after.values?.[key]>=0.1);
            return Number.isFinite(delta)&&(switched||Math.abs(delta)>=5)
              ?[label+' '+(delta>0?'+':'')+watt(delta)]:[];
          });
          if(changes.length){
            branchChange.textContent='最近明显变化 · '+after.t.toFixed(2)+' s · '+changes.join('，');
            break;
          }
        }
      }
      lightLabel.hidden=!frame;
      lightLabel.textContent=light===0?'全影':light===1?'日照':'半影';
      draw(samples);
    }
  };
}

function mountLiveThermalView(host){
  const panel=document.createElement('section');
  panel.className='live-thermal';panel.hidden=true;
  panel.innerHTML='<section class="live-thermal-heading"><p>蓄电池温度 <strong data-thermal-temp>—</strong></p>'+
    '<p>蓄电池加热器 <strong data-thermal-heater>—</strong></p></section>'+
    '<section class="live-thermal-metrics"><p>加热器供热 <strong data-thermal-heat>—</strong></p>'+
    '<p>整星散热器排热 <strong data-thermal-radiator>—</strong></p></section>'+
    '<section class="live-thermal-metrics live-battery-heat" hidden aria-label="蓄电池热收支">'+
    batteryHeatTerms.map(([,label])=>'<p>'+label+' <strong>—</strong></p>').join('')+
    '<small>正值流入蓄电池，负值流出</small></section>'+
    '<canvas aria-label="蓄电池温度和热流，共用时间轴"></canvas>';
  host.append(panel);
  const temp=panel.querySelector('[data-thermal-temp]'),heater=panel.querySelector('[data-thermal-heater]');
  const heat=panel.querySelector('[data-thermal-heat]'),radiator=panel.querySelector('[data-thermal-radiator]');
  const budget=panel.querySelector('.live-battery-heat'),readings=budget.querySelectorAll('strong');
  const canvas=panel.querySelector('canvas');
  canvas.height=matchMedia('(max-width:540px)').matches?190:300;
  const celsius=value=>value.toFixed(3)+' °C',watt=value=>value.toFixed(1)+' W';
  const rejectedHeat=point=>point.v[3]+point.v[4];
  const temperatureLane={read:point=>point.v[0],format:celsius,color:'#78daca',bounds:values=>[
      Math.floor((Math.min(...values)-.01)*100)/100,Math.ceil((Math.max(...values)+.01)*100)/100,
    ]};
  const drawLegacy=liveTimeline(canvas,[temperatureLane,
    {format:watt,bounds:values=>[Math.min(0,...values),Math.max(1,...values)],
      series:[{read:point=>point.v[2],color:'#efd095',stepped:true},
      {read:rejectedHeat,color:'#b8c5f2'}]},
  ]);
  const drawBudget=liveTimeline(canvas,[temperatureLane,
    {read:point=>point.values?.['thermal.battery.net_heat_w'],format:batteryHeatUnit,color:'#efd095',
      bounds:values=>[Math.min(0,...values),Math.max(1,...values)]}]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[])},
    paint(frame,samples){
      if(panel.hidden)return;
      const [temperature,on,heatPower]=frame?.v??[];
      temp.textContent=frame?celsius(temperature):'—';
      heater.textContent=frame?(on?'已开启':'已关闭'):'—';
      heater.toggleAttribute('data-active',Boolean(on));
      heat.textContent=frame?watt(heatPower):'—';
      radiator.textContent=frame?watt(rejectedHeat(frame)):'—';
      const terms=batteryHeatTerms.map(([key])=>frame?.values?.[key]);
      const available=terms.every(Number.isFinite);
      budget.hidden=!available;
      heat.closest('section').hidden=available;
      if(available)terms.forEach((value,index)=>readings[index].textContent=batteryHeatUnit(value));
      (available?drawBudget:drawLegacy)(samples);
    }
  };
}

function mountLiveFlightView(host,signal){
  const board=document.createElement('section');
  board.className='live-flight';board.hidden=true;
  board.innerHTML='<section class="live-mobile-views" role="group" aria-label="主画面" hidden>'+
    '<button type="button" data-mobile-flight="attitude" aria-pressed="true">姿态</button>'+
    '<button type="button" data-mobile-flight="orbit" aria-pressed="false">轨道</button></section>'+
    '<section class="live-flight-visuals" hidden>'+
    '<section data-flight-orbit><h4>轨道 <small data-orbit-frame>地心惯性系</small></h4>'+
    '<section class="live-earth" hidden><section class="live-earth-controls" aria-label="地球视角">'+
    '<button type="button" aria-label="缩小地球">−</button><button type="button" aria-label="放大地球">＋</button>'+
    '<button type="button">重置视角</button></section></section>'+
    '<canvas width="640" height="410" aria-label="轨道位置、近期轨迹与星地连线"></canvas>'+
    '<p class="live-earth-note" hidden></p>'+
    '<p class="live-ground-link" data-ground-state="missing"></p></section>'+
    '<section data-flight-attitude><h4>姿态 <small>星体轴在惯性系中的方向</small></h4>'+
    '<section class="live-attitude-3d" hidden><section class="live-earth-controls" aria-label="姿态视角">'+
    '<button type="button" aria-label="缩小整星模型">−</button><button type="button" aria-label="放大整星模型">＋</button>'+
    '<button type="button" aria-label="重置姿态视角">重置视角</button></section></section>'+
    '<canvas width="640" height="410" aria-label="星体三轴姿态"></canvas>'+
    '<p class="live-attitude-error" hidden>姿态四元数无效</p><p class="live-earth-note" data-attitude-note hidden></p>'+
    '<p class="live-axis-key" hidden><span>星体轴 B</span><span>惯性轴 N</span></p></section></section>';
  host.append(board);
  const visuals=board.querySelector('.live-flight-visuals');
  const mobileViews=board.querySelector('.live-mobile-views');
  const mobileButtons=[...mobileViews.querySelectorAll('button')];
  const narrow=matchMedia('(max-width:540px)');
  board.dataset.mobileFlight='attitude';
  for(const button of mobileButtons)button.onclick=()=>{
    board.dataset.mobileFlight=button.dataset.mobileFlight;
    for(const item of mobileButtons)item.setAttribute('aria-pressed',String(item===button));
    paintOrbit();paintAttitude();
  };
  const orbit=board.querySelector('[data-flight-orbit]'),attitude=board.querySelector('[data-flight-attitude]');
  const fallback=orbit.querySelector(':scope > canvas'),earthHost=orbit.querySelector('.live-earth');
  const stageTag=document.createElement('span');
  stageTag.className='live-transfer-stage';stageTag.hidden=true;earthHost.append(stageTag);
  const attitudeFallback=attitude.querySelector(':scope > canvas'),attitudeHost=attitude.querySelector('.live-attitude-3d');
  const attitudeNote=attitude.querySelector('[data-attitude-note]');
  const axisKey=attitude.querySelector('.live-axis-key');
  const frameLabel=orbit.querySelector('[data-orbit-frame]'),earthNote=orbit.querySelector('.live-earth-note');
  const orbitContext=fallback.getContext('2d'),attitudeContext=attitudeFallback.getContext('2d');
  orbitContext.scale(2,2);attitudeContext.scale(2,2);
  const link=orbit.querySelector('.live-ground-link'),attitudeError=attitude.querySelector('.live-attitude-error');
  const solar=mountLiveSolarCard(board);
  let latestFrame=null,recentTrack=[],earth=null,loading=false,unavailable=false;
  let attitudeFrame=null,attitudeModel=null,attitudeLoading=false,attitudeUnavailable=false,showAttitudeLight=false;
  const [zoomOut,zoomIn,reset]=earthHost.querySelectorAll('button');
  zoomOut.onclick=()=>earth?.zoom(1.22);zoomIn.onclick=()=>earth?.zoom(.82);reset.onclick=()=>earth?.reset();
  const [attitudeOut,attitudeIn,attitudeReset]=attitudeHost.querySelectorAll('button');
  attitudeOut.onclick=()=>attitudeModel?.zoom(1.22);attitudeIn.onclick=()=>attitudeModel?.zoom(.82);attitudeReset.onclick=()=>attitudeModel?.reset();
  function fallBack(){unavailable=true;earth?.dispose();earth=null;paintOrbit()}
  function fallBackAttitude(){attitudeUnavailable=true;attitudeModel?.dispose();attitudeModel=null;paintAttitude()}
  function paintAttitude(){
    if(board.hidden||attitude.hidden||!attitudeFrame||
      (!mobileViews.hidden&&narrow.matches&&board.dataset.mobileFlight!=='attitude'))return;
    if(!attitudeModel&&!attitudeLoading&&!attitudeUnavailable){
      attitudeLoading=true;
      import('./live-attitude.js?v=4').then(module=>module.mountLiveAttitude(attitudeHost,fallBackAttitude,signal)).then(model=>{
        if(signal.aborted){model?.dispose();return}
        attitudeModel=model;attitudeLoading=false;paintAttitude();
      }).catch(()=>{if(!signal.aborted)fallBackAttitude()});
    }
    const {quaternion,light}=attitudeFrame;
    attitudeHost.hidden=!attitudeModel;attitudeFallback.hidden=Boolean(attitudeModel);
    axisKey.hidden=!attitudeModel;
    attitudeError.hidden=attitudeModel?attitudeModel.update(quaternion,light):
      renderLiveScene(attitudeContext,{kind:'spacecraft-attitude'},quaternion,[],0,light);
    const illumination=typeof light!=='number'?'光照缺测':light===0?'全影':light===1?'日照':'半影';
    const note=attitudeModel?(showAttitudeLight?illumination:''):
      attitudeUnavailable?'三维模型不可用，已切换到姿态示意':'正在加载整星三维模型…';
    if(attitudeNote.textContent!==note)attitudeNote.textContent=note;
    attitudeNote.hidden=!note;
  }
  function paintOrbit(){
    if(board.hidden||orbit.hidden||!latestFrame||
      (!mobileViews.hidden&&narrow.matches&&board.dataset.mobileFlight!=='orbit'))return;
    const {v,groundLink,orbitPosition}=latestFrame;
    const eligible=Boolean(orbitPosition&&!unavailable);
    if(eligible&&!earth&&!loading){
      loading=true;
      import('./live-earth.js?v=4').then(module=>{
        if(signal.aborted)return;
        earth=module.mountLiveEarth(earthHost,fallBack);
        loading=false;paintOrbit();
      }).catch(()=>{if(!signal.aborted)fallBack()});
    }
    const showing=Boolean(eligible&&earth);
    earthHost.hidden=!showing;fallback.hidden=showing;
    frameLabel.textContent=showing?'地心惯性系 XYZ':'地心惯性系 XY';
    earthNote.hidden=false;
    const data=latestFrame.values;
    const stage=showing?earth.updateOverview(orbitPosition,recentTrack,groundLink,data,latestFrame.t):'';
    stageTag.hidden=!stage;
    if(stageTag.textContent!==(stage||''))stageTag.textContent=stage||'';
    const planned=stage&&data['transfer.phase']!==7&&data['transfer.reference_m']?.length>1;
    const note=showing?(planned?'黄虚线 · 转移计划　实线 · 近 30 s 轨迹':'近 30 s 轨迹 · 地球纹理示意'):!orbitPosition?'此会话仅有二维轨道数据':
      unavailable?'三维渲染不可用，已切换到二维轨道':'正在加载三维地球…';
    if(earthNote.textContent!==note)earthNote.textContent=note;
    if(!showing)renderLiveScene(orbitContext,{kind:'orbit-position'},v,recentTrack,0,undefined,groundLink);
    const state=!groundLink?'missing':!groundLink.station?'unavailable':groundLink.active?'active':'inactive';
    const label=groundLink?.station?groundLink.station+' 号地面站 · '+(groundLink.active?'链路接通':'链路未接通')+
      (showing&&groundLink.position.length!==3?' · 缺少三维站位':''):
      state==='missing'?'星地链路缺测':'无可用地面站';
    if(link.dataset.groundState!==state)link.dataset.groundState=state;
    if(link.textContent!==label)link.textContent=label;
  }
  narrow.addEventListener('change',()=>{paintOrbit();paintAttitude()},{signal});
  signal.addEventListener('abort',()=>{earth?.dispose();attitudeModel?.dispose()},{once:true});
  return {
    select(visible,hasOrbit,hasAttitude,hasSolar,overview){
      board.hidden=!visible;orbit.hidden=!hasOrbit;attitude.hidden=!hasAttitude;
      mobileViews.hidden=!overview;
      visuals.classList.toggle('is-combined',hasOrbit&&hasAttitude);
      latestFrame=null;recentTrack=[];attitudeFrame=null;showAttitudeLight=overview;
      visuals.hidden=true;solar.select(hasSolar);
    },
    clear(){latestFrame=null;recentTrack=[];attitudeFrame=null;visuals.hidden=true;solar.paint(null,[])},
    paint(scene,frame,track,samples){
      visuals.hidden=orbit.hidden&&attitude.hidden;
      const {v}=frame;
      latestFrame=frame;recentTrack=track;paintOrbit();
      if(!attitude.hidden){
        const values=scene.kind==='orbit'?v.slice(2):v;
        attitudeFrame={quaternion:values,light:frame.solar?.[0]};paintAttitude();
      }
      solar.paint(frame.solar,samples);
    }
  };
}

function liveDownlinkStatus(values){
  if(!values)return '等待遥测';
  if(values['comm.downlink_rate_bps']>0)return '下传中';
  if(values['mission.downlink_requested']===0||values['mission.downlink_requested']===false)return '未请求下传';
  if(values['data.storage_bits']===0)return '星上无待传数据';
  if(values['label.power_safe_mode_engaged'])return '安全保护限制下传';
  if(values[transmitterModeField]===2)return '发射机已关机';
  if(values['comm.radio.selected_station']===0){
    const requested=values['comm.radio.requested_station'];
    if(requested>0)return '等待 '+requested+' 号地面站可用';
    return values['comm.geometric_access']?'等待地面站开放窗口':'等待可用地面站';
  }
  if([0,false].includes(values['eps.pdu.comm_enabled']))return '等待数传支路供电';
  if([0,false].includes(values['comm.command_permitted']))return '等待下传指向许可';
  if(values['comm.transmitter.startup_ready']===false)return '等待发射机启动';
  if(values['comm.active'])return '链路接通 · 暂无交付';
  if(values['comm.link_budget.margin_ok']===false){
    return Number.isFinite(values['comm.link_budget.margin_db'])?'链路余量不足':'等待有效射频链路';
  }
  return values['comm.link_budget.margin_ok']==null?'等待链路 · 当前帧缺少诊断遥测':'等待有效射频链路';
}

function mountLiveMissionView(host){
  const panel=document.createElement('section');
  panel.className='live-mission';panel.hidden=true;
  panel.innerHTML='<section class="live-mission-heading"><p>当前任务模式 <strong data-mission-mode>—</strong></p>'+
    '<span data-mission-protection hidden>供电保护生效</span></section>'+
    '<table aria-label="任务请求与实际执行"><thead><tr><th scope="col">任务</th><th scope="col">请求</th><th scope="col">实际执行</th></tr></thead>'+
    '<tbody><tr><th scope="row">载荷观测</th><td data-request="observation">—</td><td data-execution="observation">—</td></tr>'+
    '<tr><th scope="row">数据下传</th><td data-request="downlink">—</td><td data-execution="downlink">—</td></tr></tbody></table>'+
    '<p class="live-mission-legend"><span>观测执行</span><span>下传执行</span></p>'+
    '<canvas height="144" aria-label="观测和下传实际执行时序，共用时间轴"></canvas>';
  host.append(panel);
  const mode=panel.querySelector('[data-mission-mode]'),protection=panel.querySelector('[data-mission-protection]');
  const requests=panel.querySelectorAll('[data-request]'),executions=panel.querySelectorAll('[data-execution]');
  const requestLabel=value=>value==null?'—':value?'已请求':'未请求';
  const executionLabel=value=>value?'执行':'空闲';
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {read:point=>Number(Boolean(point.v[2])),format:executionLabel,color:'#78daca',stepped:true},
    {read:point=>Number(point.v[4]>0),format:executionLabel,color:'#efd095',stepped:true},
  ]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[])},
    paint(frame,samples){
      if(panel.hidden)return;
      const [code,observationRequested,observing,downlinkRequested,deliveredRate,protecting]=frame?.v??[];
      mode.textContent=frame?(liveMissionModes[code]??'未知模式'):'—';
      protection.hidden=!protecting;
      requests[0].textContent=requestLabel(observationRequested);
      requests[1].textContent=requestLabel(downlinkRequested);
      executions[0].textContent=frame?(observing?'观测中':'未观测'):'—';
      executions[1].textContent=frame?liveDownlinkStatus(frame.values):'—';
      executions[0].toggleAttribute('data-active',Boolean(observing));
      executions[1].toggleAttribute('data-active',deliveredRate>0);
      draw(samples);
    }
  };
}

const antennaPointingFields=['comm.antenna.mount.tracking','comm.antenna.mount.off_boresight_deg',
  'comm.antenna.mount.slew_rate_deg_s','comm.antenna.mount.travel_deg','comm.link_budget.predicted_ebn0_db','comm.downlink_rate_bps'];
function antennaPointingSummary(values){
  const [tracking,error,slew,travel,ebn0,rate]=antennaPointingFields.map(key=>values?.[key]);
  if(tracking==null)return '暂无天线指向遥测';
  return [tracking?(Number.isFinite(error)?'跟踪地面站':'等待可用地面站'):(travel>.05?'返回停驻位':'已停驻'),
    Number.isFinite(error)?'离轴角 '+error.toFixed(2)+'°':'',
    Number.isFinite(slew)?'转速 '+slew.toFixed(2)+'°/s':'',
    Number.isFinite(travel)?'转角 '+travel.toFixed(2)+'°':'',
    Number.isFinite(ebn0)?'预测 Eb/N₀ '+ebn0.toFixed(2)+' dB':'',
    Number.isFinite(rate)?'实际下传 '+(rate/1000).toFixed(1)+' kbit/s':''].filter(Boolean).join(' · ');
}
const tankFeedFields=['propulsion.fuel_tank.feed_open','propulsion.fuel_mass_kg','propulsion.fuel_mass_dot_kg_s',
  'propulsion.total_thrust_n','propulsion.burn_permitted'];
function tankFeedSummary(values){
  const [open,mass,flow,thrust]=tankFeedFields.map(key=>values[key]);
  if(open==null)return '暂无贮箱供给遥测';
  return [open?'供给已接通':'贮箱已隔离',
    Number.isFinite(mass)?'剩余推进剂 '+mass.toFixed(4)+' kg':'',
    Number.isFinite(flow)?'推进剂消耗率 '+Math.max(0,-flow).toFixed(6)+' kg/s':'',
    Number.isFinite(thrust)?'总推力 '+thrust.toFixed(3)+' N':''].filter(Boolean).join(' · ');
}
const storageRangeFields=index=>['range_limit_bits','range_remaining_bits','read_bits','stored_bits']
  .map(key=>'comm.storage.partition_'+index+'.'+key);
const storageRangeActions={limit:'限制队首读取量',clear:'取消范围限制'};
function storageRangeSummary(values,partition){
  const [limit,remaining,read,stored]=storageRangeFields(partition).map(key=>values?.[key]);
  const asBits=value=>Number.isFinite(value)?Number(value.toFixed(2))+' bit':'—';
  return [partition+' 号分区',Number.isFinite(limit)?'队首范围 '+asBits(limit):'不限范围',
    Number.isFinite(remaining)?'剩余范围 '+asBits(remaining):'', '累计读取 '+asBits(read),
    '剩余存储 '+asBits(stored)].filter(Boolean).join(' · ');
}
const storagePermissionFields=index=>['read_enabled','write_enabled','write_denied_bits','stored_bits','written_bits','read_bits']
  .map(key=>'comm.storage.partition_'+index+'.'+key);
function storagePermissionSummary(values,partition){
  const [read,write,denied,stored]=storagePermissionFields(partition).map(key=>values[key]);
  if(read==null||write==null)return '暂无存储分区遥测';
  const bits=value=>Number.isFinite(value)?value.toFixed(0)+' bit':'—';
  return partition+' 号分区 · '+(read?'允许读取':'暂停读取')+' · '+(write?'允许写入':'暂停写入')+
    ' · 存储占用 '+bits(stored)+' · 暂停写入期间拒绝 '+bits(denied);
}
const queueRoutingOverrideField='comm.data_queue.routing_override';
const queueRoutingFields=index=>['priority','write_fraction'].map(key=>'comm.data_queue.stream_'+index+'.'+key);
const queueRoutingActions={set:'更新队列配置',restore:'恢复配置值'};
function queueRoutingSummary(values){
  const queues=[1,2,3,4].map(i=>{
    const [priority,fraction]=queueRoutingFields(i).map(key=>values[key]);
    return Number.isFinite(fraction)?i+' 号队列 · 优先级 '+priority+' · 分流 '+Number((100*fraction).toFixed(1))+'%':'';
  }).filter(Boolean);
  if(!queues.length)return '暂无队列分流遥测';
  return [values[queueRoutingOverrideField]?'遥控队列配置':'任务队列配置',...queues].join(' · ');
}

function liveQueuePolicyLabel(values){
  switch(values['comm.data_queue.scheduler_policy']){
    case 0:return '优先级调度';
    case 1:return '轮询调度';
    case 2:return '手动 · '+values['comm.data_queue.active_queue']+' 号队列';
    default:return '—';
  }
}

function mountLiveTransferCard(host,kind){
  const observation=kind==='observation';
  const source=observation?'载荷观测':'星上存储',destination=observation?'星上存储':'地面接收';
  const rateTitle=observation?'实际数据生成率':'实际下传速率';
  const panel=document.createElement('section');
  panel.className='live-transfer live-'+kind;panel.hidden=true;
  panel.innerHTML='<section class="live-transfer-heading"><p class="live-transfer-flow"><span>'+source+'</span><i aria-hidden="true"></i><span>'+destination+'</span></p>'+
    '<strong data-transfer-state>等待遥测</strong></section>'+
    '<section class="live-transfer-metrics">'+
    '<p class="live-transfer-rate">'+rateTitle+'<strong data-transfer-rate>—</strong></p>'+
    '<p class="live-transfer-store">星上存储占用<strong data-transfer-storage>—</strong>'+
    (observation?'<small>累计写入 <b data-transfer-written>—</b></small>':'')+'</p></section>'+
    '<canvas height="144" aria-label="'+rateTitle+'与星上存储占用，共用时间轴"></canvas>'+
    (observation?'':'<table class="live-queue-telemetry" hidden><caption></caption><thead><tr>'+
      '<th scope="col">下传队列</th><th scope="col">累计下传</th><th scope="col">待传积压</th>'+
      '</tr></thead><tbody></tbody></table>');
  const queues=panel.querySelector('.live-queue-telemetry');
  const queueRows=queues?Array.from({length:4},(_,index)=>{
    const row=queues.tBodies[0].insertRow();
    const label=document.createElement('th');
    const waiting=document.createElement('small');
    label.scope='row';label.append((index+1)+' 号队列',waiting);row.append(label);
    return {row,waiting,delivered:row.insertCell(),backlog:row.insertCell()};
  }):[];
  host.append(panel);
  const stateLabel=panel.querySelector('[data-transfer-state]'),rateLabel=panel.querySelector('[data-transfer-rate]');
  const storageLabel=panel.querySelector('[data-transfer-storage]'),writtenLabel=panel.querySelector('[data-transfer-written]');
  const rateUnit=value=>value.toFixed(1)+' kbit/s',storageUnit=value=>value.toFixed(3)+' Mbit';
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {read:point=>point.v[1]/1000,format:rateUnit,color:'#78daca',stepped:true},
    {read:point=>point.v[2]/1e6,format:storageUnit,color:'#efd095'},
  ]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[],false)},
    paint(frame,samples,running){
      if(panel.hidden)return;
      const [active,rate,stored,capacity,total]=frame?.v??[];
      const previous=samples.at(-2);
      const writing=observation&&active&&previous&&previous.sequence===frame.sequence-1&&total>previous.v[4];
      let status='等待遥测';
      if(frame){
        if(observation){
          status=active?'观测中':total>0||samples.some(sample=>sample.v[0])?'观测已结束':'等待观测';
        }else status=liveDownlinkStatus(frame.values);
      }
      stateLabel.textContent=status;
      rateLabel.textContent=frame?rateUnit(rate/1000):'—';
      storageLabel.textContent=frame?(stored/1e6).toFixed(3)+' / '+storageUnit(capacity/1e6):'—';
      if(writtenLabel)writtenLabel.textContent=frame?storageUnit(total/1e6):'—';
      if(queues){
        const values=frame?.values??{};
        queues.hidden=!Number.isFinite(values['comm.data_queue.stream_1.queue_bits']);
        if(!queues.hidden){
          queues.caption.textContent=liveQueuePolicyLabel(values);
          queueRows.forEach(({row,waiting,delivered,backlog},index)=>{
            const prefix='comm.data_queue.stream_'+(index+1)+'.';
            row.hidden=!Number.isFinite(values[prefix+'queue_bits']);
            if(!row.hidden){
              const count=values[prefix+'waiting_ack_packets'];
              waiting.textContent=Number.isFinite(count)?'待确认 '+count+' 包':'';
              delivered.textContent=storageUnit(values[prefix+'downlinked_bits']/1e6);
              backlog.textContent=storageUnit(values[prefix+'queue_bits']/1e6);
            }
          });
        }
      }
      panel.classList.toggle('is-delivering',Boolean(running&&(observation?writing:rate>0)));
      draw(samples);
    }
  };
}

function liveEulerAngles(quaternion){
  const norm=Math.hypot(...quaternion);
  if(!quaternion.every(Number.isFinite)||Math.abs(norm-1)>.01)return null;
  const [w,x,y,z]=quaternion.map(value=>value/norm);
  const pitch=Math.max(-1,Math.min(1,2*(w*y-z*x)));
  return [Math.atan2(2*(w*x+y*z),1-2*(x*x+y*y)),Math.asin(pitch),
    Math.atan2(2*(w*z+x*y),1-2*(y*y+z*z))].map(rad=>rad*180/Math.PI);
}

function liveAttitudeTarget(angles){
  const [r,p,y]=angles.map(deg=>deg*Math.PI/360);
  const [cr,cp,cy]=[r,p,y].map(Math.cos),[sr,sp,sy]=[r,p,y].map(Math.sin);
  let q=[cr*cp*cy+sr*sp*sy,sr*cp*cy-cr*sp*sy,cr*sp*cy+sr*cp*sy,cr*cp*sy-sr*sp*cy];
  if(q[0]<0)q=q.map(value=>-value);
  return {q,mrp:q.slice(1).map(value=>value/(1+q[0]))};
}

function mountLiveOverview(host,openDetail){
  const panel=document.createElement('nav');
  panel.className='live-overview-status';panel.setAttribute('aria-label','分系统状态与详情');panel.hidden=true;
  const rows=[['mission','任务'],['power','电源'],['thermal','热控'],['downlink','数传'],['spacecraft-attitude','三轴姿态'],['maneuver','推进与变轨']].map(([kind,label])=>{
    const button=document.createElement('button');button.type='button';button.dataset.overviewDetail=kind;
    button.innerHTML='<span>'+label+'</span><strong>—</strong><small hidden></small>';
    button.onclick=()=>openDetail(kind);
    panel.append(button);
    return {kind,button,primary:button.querySelector('strong'),secondary:button.querySelector('small')};
  });
  host.append(panel);
  return {
    select(visible){panel.hidden=!visible;this.paint(null)},
    setAvailable(kinds){
      for(const {button,kind} of rows)button.disabled=!kinds.has(kind);
    },
    paint(values){
      if(panel.hidden)return;
      const {mode,observation,protection,soc,batteryState,temperature,heater,rate,downlink,quaternion,
        propulsionThrust,propulsionActive,propulsionPermitted}=values??{};
      const angles=quaternion?liveEulerAngles(quaternion):null;
      const readings=[
        [Number.isFinite(mode)?(liveMissionModes[mode]??'未知模式'):null,protection?'供电保护':observation?'正在观测':null],
        [Number.isFinite(soc)?(soc*100).toFixed(1)+'%':null,batteryState],
        [Number.isFinite(temperature)?temperature.toFixed(2)+' °C':null,heater==null?null:heater?'加热器开':'加热器关'],
        [Number.isFinite(rate)?(rate>0?(rate/1000).toFixed(1)+' kbit/s':downlink):null,null],
        [angles?.map((value,index)=>['滚转','俯仰','偏航'][index]+' '+value.toFixed(1)+'°').join('\n'),angles?'ZYX 欧拉角':null],
        [values?.propulsionEnabled===0?'未启用':Number.isFinite(propulsionThrust)?(propulsionThrust>0?propulsionThrust.toPrecision(4)+' N':
          propulsionPermitted===0?'点火受限':propulsionActive?'等待实际推力':'未发力'):null,null],
      ];
      rows.forEach(({primary,secondary},index)=>{
        const [value,detail]=readings[index];
        if(primary.textContent!==(value??'—'))primary.textContent=value??'—';
        secondary.hidden=!detail;
        if(secondary.textContent!==(detail??''))secondary.textContent=detail??'';
      });
    },
  };
}

function readLiveOverview(values,sequence,last){
  const energy=values['eps.battery_energy_j'],capacity=values['eps.battery_capacity_j'];
  const previous=last?.sequence===sequence-1?last.overview:null;
  return {energy,capacity,batteryState:liveBatteryState(energy,capacity,previous?.energy,previous?.capacity),
    quaternion:attitudeQuaternion.map(field=>values[field]),
    mode:values['mission.mode_code'],observation:values['payload.active'],protection:values['label.power_safe_mode_engaged'],
    soc:values['eps.battery_soc'],temperature:values['thermal.battery_temp_c'],heater:values['thermal.heater.heater_on'],
    rate:values['comm.downlink_rate_bps'],downlink:liveDownlinkStatus(values),
    propulsionEnabled:values['propulsion.enabled']??0,propulsionThrust:values['propulsion.total_thrust_n'],propulsionActive:values['propulsion.burn_active'],
    propulsionPermitted:values['propulsion.burn_permitted']};
}

function mountLiveObject(host, object, signal, sessionId, initialSnapshot, publishTime,showOverview=false,publishFrame,publishFaultFrame,openPropulsionCommand){
  const picker=document.createElement('select'),canvas=document.createElement('canvas'),status=document.createElement('p');
  const whole=object.object_id==='whole_spacecraft';
  picker.setAttribute('aria-label','观测对象与遥测量');
  canvas.width=640;canvas.height=240;canvas.hidden=true;
  canvas.style.height='auto';canvas.setAttribute('aria-label','对象实时状态');
  const stage=document.createElement('section');stage.className='live-scene-stage';
  const art=object.object_id.startsWith('component.')&&window.createEquipmentPortrait?.(object.object_id.slice(10));
  if(art)stage.append(art);stage.append(canvas);
  const toolbar=document.createElement('section');toolbar.className='live-view-toolbar';
  const back=document.createElement('button');back.type='button';back.textContent='返回总览';back.hidden=true;
  toolbar.append(back,picker);
  host.append(toolbar,...(whole?[status,stage]:[stage,status]));
  if(whole)status.className='live-frame-status';
  status.textContent='读取会话遥测…';
  const display=document.createElement('section');display.className='live-primary-display';display.hidden=true;host.append(display);
  const flight=whole?mountLiveFlightView(display,signal):null;
  let openDetail=()=>{};
  const overview=showOverview?mountLiveOverview(display,kind=>openDetail(kind)):null;
  const mission=whole?mountLiveMissionView(host):null;
  const power=whole?mountLivePowerView(host):null;
  const thermal=whole?mountLiveThermalView(host):null;
  const actuators=document.createElement('section');
  actuators.className='live-actuator-view';actuators.hidden=true;
  actuators.innerHTML='<header>主用执行机构 <strong>—</strong><span data-switch-policy></span></header>'+
    '<p data-switch-event></p><dl>'+
    '<div><dt>反作用轮电机反力矩</dt><dd>—</dd></div>'+
    '<div><dt>CMG 星体力矩</dt><dd>—</dd></div><div><dt>指向误差</dt><dd>—</dd></div></dl>';
  host.append(actuators);
  const actuatorReadouts=actuators.querySelectorAll('strong,dd');
  const actuatorPolicy=actuators.querySelector('[data-switch-policy]');
  const actuatorEvent=actuators.querySelector('[data-switch-event]');
  function paintActuators(frame){
    const [primary,wheel,cmg,error]=frame?.v??[];
    const data=[actuatorNames[primary]??'—',actuatorTorque(wheel),actuatorTorque(cmg),
      Number.isFinite(error)?error.toFixed(3)+'°':'—'];
    actuatorReadouts.forEach((node,i)=>{node.textContent=data[i]});
    actuatorPolicy.textContent=frame?frame.values[actuatorAutomaticField]?'自动切换':'手动选组':'';
    actuatorEvent.textContent=actuatorSwitchLabel(frame?.values);
    actuatorEvent.hidden=!actuatorEvent.textContent;
  }
  const transferCards=whole?new Map(['downlink','observation'].map(kind=>[kind,mountLiveTransferCard(host,kind)])):new Map();
  const path='/interactive/sessions/'+encodeURIComponent(sessionId);
  const request=async url=>{
    const r=await fetch(url,{signal});if(!r.ok)throw Error();return r.json();
  };
  const narrow=matchMedia('(max-width:540px)'),reduceMotion=matchMedia('(prefers-reduced-motion: reduce)');
  const ctx=canvas.getContext('2d');
  let timer,animation,generation=0,snapshot=initialSnapshot,syncView=()=>{},equipmentModel=null;
  const propulsionPlan=initialSnapshot.propulsion_plan;
  const stopAnimation=()=>cancelAnimationFrame(animation);
  signal.addEventListener('abort',()=>{clearTimeout(timer);stopAnimation()},{once:true});
  async function initialize(){
    const streams=initialSnapshot.telemetry_catalog||[];
    const legacyPower=!streams.some(stream=>wholePowerFields.every(field=>stream.fields.includes(field)));
    const legacyThermal=!streams.some(stream=>wholeThermalFields.every(field=>stream.fields.includes(field)));
    const scenes=liveScenes(object.object_id,{rw_configuration:'pyramid_4',active_attitude_actuator:'cmg_pyramid',propulsion_enabled:true,legacyPower,legacyThermal});
    const sceneStream=streams.find(stream=>stream.stream_id==='scene.'+object.object_id);
    const choices=scenes.map(scene=>({scene,stream:[sceneStream,...streams]
      .find(stream=>stream&&scene.fields.every(field=>stream.fields.includes(field)))})).filter(choice=>choice.stream);
    if(object.object_id==='component.reaction_wheel'||object.object_id==='component.imu'){
      try{
        const {mountLiveEquipmentModel}=await import('./live-equipment-model.js');
        if(signal.aborted)return;
        equipmentModel=mountLiveEquipmentModel(stage,object.object_id,signal);
        art?.remove();
        stage.classList.add('live-equipment-stage');
      }catch(error){
        if(signal.aborted)return;
        console.warn('三维设备视图不可用，使用遥测示意图。',error);
      }
    }
    let maneuver;
    if(choices.some(({scene})=>scene.kind==='maneuver')){
      const {mountManeuverPanel}=await import('./propulsion-maneuver-view.js');
      if(signal.aborted)return;
      maneuver=mountManeuverPanel(host,{openCommand:openPropulsionCommand,signal});
    }
    if(!choices.length){picker.hidden=true;status.textContent='此会话未发布对应的状态通道。';return}
    const flightChoice=choices.find(({scene})=>scene.kind==='orbit');
    if(overview&&flightChoice)choices.unshift({...flightChoice,scene:{...flightChoice.scene,name:'总览',overview:true}});
    const guide=document.createElement('section');
    guide.className='live-propulsion-guide';guide.hidden=true;
    if(overview&&flightChoice){
      if(!maneuver)choices.push({stream:flightChoice.stream,scene:{name:'推进与变轨',kind:'maneuver',group:'推进',fields:[]}});
      guide.innerHTML='<h3>推进与变轨 · 未启用</h3>'+
        '<p>返回整星，在「模型配置 → 推进模型参数」中启用推进分系统。</p>'+
        '<p>要执行轨道转移，请将点火持续时间设为 0，清空预设点火计划，再创建实时会话。当前会话的配置保持不变。</p>';
      host.append(guide);
    }
    const overviewIndex=choices.findIndex(({scene})=>scene.overview);
    overview?.setAvailable(new Set(choices.map(({scene})=>scene.kind)));
    const groups=new Map();
    choices.forEach(({scene},i)=>{
      if(scene.group&&!groups.has(scene.group)){
        const g=document.createElement('optgroup');g.label=scene.group;groups.set(scene.group,g);picker.append(g);
      }
      (groups.get(scene.group)||picker).append(new Option(scene.name,String(i)));
    });
    picker.hidden=choices.length===1;
    function selectView(){
      const ticket=++generation,{scene,stream}=choices[Number(picker.value)];
      const summarizing=Boolean(scene.overview);
      const orbit=scene.kind==='orbit'||scene.kind==='orbit-position';
      const pose=orbit||scene.kind==='spacecraft-attitude';
      const flightScene=whole&&(pose||scene.kind==='solar');
      const missionScene=scene.kind==='mission';
      const powerScene=scene.kind==='power';
      const thermalScene=scene.kind==='thermal';
      const actuatorScene=scene.kind==='actuators';
      const maneuverScene=scene.kind==='maneuver';
      const transfer=transferCards.get(scene.kind);
      const showGroundLink=orbit&&wholeGroundLinkFields.every(field=>stream.fields.includes(field));
      const showSolar=!summarizing&&flightScene&&wholeSolarFields.every(field=>stream.fields.includes(field));
      stage.hidden=Boolean(transfer)||flightScene||missionScene||powerScene||thermalScene||actuatorScene||maneuverScene;
      actuators.hidden=!actuatorScene;paintActuators(null);
      display.hidden=!flightScene;display.classList.toggle('is-overview',summarizing);
      back.hidden=summarizing||overviewIndex<0;
      for(const card of transferCards.values())card.select(card===transfer);
      flight?.select(flightScene,orbit,pose&&scene.kind!=='orbit-position',showSolar,summarizing);
      overview?.select(summarizing);
      mission?.select(missionScene);
      power?.select(powerScene);
      thermal?.select(thermalScene);
      guide.hidden=!maneuverScene||Boolean(maneuver);
      maneuver?.select(maneuverScene);
      if(maneuverScene)maneuver?.paint({plan:propulsionPlan});
      clearTimeout(timer);stopAnimation();canvas.hidden=true;status.textContent='等待有效遥测帧';
      publishTime(null);
      let seq=-1,phase=0,previous=null,history=[],last=null,polling=false,urgent=false;
      let seenTime=-Infinity,terminalPolls=0;
      const chartHistory=[];
      function paint(frame,raw){
        if(raw)publishFrame?.(frame);
        canvas.hidden=stage.hidden||Boolean(equipmentModel);
        // Component-specific 3D equipment views consume the same accepted native
        // telemetry frame as the readout; do not show the legacy flat 2D sketch.
        const visibleHistory=orbit?history.filter(([t])=>t<=frame.t&&t>=frame.t-30):history;
        const label=stage.hidden?'':equipmentModel?scene.name:renderLiveScene(ctx,scene,frame.v,visibleHistory,phase);
        equipmentModel?.update(frame);
        const samples=chartHistory.filter(point=>point.t<=frame.t&&point.t>=frame.t-600);
        transfer?.paint(frame,samples,snapshot.state==='RUNNING');
        if(flightScene)flight.paint(scene,frame,visibleHistory,samples);
        if(summarizing)overview.paint(frame.overview);
        if(missionScene)mission.paint(frame,samples);
        if(powerScene)power.paint(frame,samples);
        if(thermalScene)thermal.paint(frame,samples);
        if(actuatorScene)paintActuators(frame);
        if(maneuverScene){
          const disabled=!maneuver||frame.values['propulsion.enabled']===0;
          guide.hidden=!disabled;
          if(maneuver&&disabled)maneuver.select(false);
        }
        if(maneuverScene&&guide.hidden)maneuver.paint({values:frame.values,time:frame.t,
          history:samples.map(({t,sequence,values})=>({time:t,sequence,values})),plan:propulsionPlan,
          canCommand:frame.values['propulsion.enabled']===1&&['RUNNING','PAUSED'].includes(snapshot.state)});
        const caption=whole?(label?label+' · ':'')+(raw?'原始帧 #'+frame.sequence:'帧间过渡'):
          label+'　'+Number(frame.t.toPrecision(9))+' s';
        if(status.textContent!==caption)status.textContent=caption;
        publishTime(frame.t);
      }
      function present(from,to){
        stopAnimation();
        if(!from||!pose||snapshot.state!=='RUNNING'||reduceMotion.matches||
          to.sequence!==from.sequence+1||to.t<=from.t){
          paint(to,true);return;
        }
        const duration=Math.min(450,1000*(to.t-from.t)/(snapshot.rate||1)),start=performance.now();
        function animate(now){
          const fraction=Math.min(1,(now-start)/duration);
          const values=interpolateLivePose(scene,from.v,to.v,fraction);
          if(fraction>=1||!values){paint(to,true);return}
          const orbitPosition=from.orbitPosition&&to.orbitPosition?values.slice(0,2).concat(
            from.orbitPosition[2]+(to.orbitPosition[2]-from.orbitPosition[2])*fraction):null;
          paint({v:values,values:from.values,t:from.t+(to.t-from.t)*fraction,solar:from.solar,groundLink:from.groundLink,overview:from.overview,orbitPosition},false);
          animation=requestAnimationFrame(animate);
        }
        animation=requestAnimationFrame(animate);
      }
      const isTerminal=()=>['COMPLETED','FAILED','ABORTED'].includes(snapshot.state);
      syncView=()=>{
        stopAnimation();
        if(last)paint(last,true);
        clearTimeout(timer);
        if(polling)urgent=true;else poll();
      };
      async function poll(){
        polling=true;
        try{
          const batch=await request(path+'/telemetry/'+encodeURIComponent(stream.stream_id)+'?after_sequence='+seq);
          if(signal.aborted||ticket!==generation)return;
          if(batch.gap){
            if(actuatorScene)paintActuators(null);
            previous=null;phase=0;history=[];last=null;stopAnimation();
            chartHistory.length=0;flight?.clear();overview?.paint(null);mission?.paint(null,[]);power?.paint(null,[]);thermal?.paint(null,[]);transfer?.paint(null,[],false);
            if(maneuverScene)maneuver?.paint({plan:propulsionPlan});
            canvas.hidden=true;status.textContent='遥测缺测';publishTime(null);
          }
          const from=last;
          let changed=false;
          for(const f of batch.frames){
            if(f.sequence<=seq)continue;
            if(snapshot.state==='PAUSED'&&f.sim_time_s>snapshot.sim_time_s)break;
            seq=f.sequence;
            const t=f.sim_time_s,v=scene.fields.map(k=>f.values?.[k]).map(x=>typeof x==='boolean'?Number(x):x);
            if(f.quality==='GOOD'&&Number.isFinite(t)&&Array.isArray(f.values?.['event.active_fault_ids']))
              publishFaultFrame?.(t,seq,[...f.values['event.active_fault_ids'],...(f.values['event.active_degradation_ids']??[])],Boolean(batch.gap));
            if(Number.isFinite(t))seenTime=t;
            if(f.quality!=='GOOD'||!Number.isFinite(t)||!v.every(Number.isFinite)){
              if(actuatorScene)paintActuators(null);
              last=null;previous=null;phase=0;history=[];stopAnimation();
              chartHistory.length=0;flight?.clear();overview?.paint(null);mission?.paint(null,[]);power?.paint(null,[]);thermal?.paint(null,[]);transfer?.paint(null,[],false);
              if(maneuverScene)maneuver?.paint({plan:propulsionPlan});
              canvas.hidden=true;status.textContent='遥测缺测';publishTime(null);continue;
            }
            if(scene.kind==='wheel'&&previous)phase+=(v[0]+previous[1])*(t-previous[0])/2;
            const z=f.values?.[orbitHeightField];
            const orbitPosition=orbit&&Number.isFinite(z)?[v[0],v[1],z]:null;
            previous=[t,...v];history.push(orbitPosition?[t,...orbitPosition]:orbit?previous.slice(0,3):previous);if(history.length>90)history.shift();
            const values=flightScene?wholeSolarFields.map(field=>f.values?.[field]):[];
            const solar=values.length&&values.every(Number.isFinite)&&values[0]>=0&&values[0]<=1?values:null;
            const groundLink=showGroundLink?readLiveGroundLink(f.values):null;
            const summary=summarizing?readLiveOverview(f.values,seq,last):null;
            last={t,v,sequence:seq,solar,groundLink,overview:summary,orbitPosition,values:f.values};
            if(showSolar||transfer||powerScene||thermalScene||missionScene||maneuverScene){
              chartHistory.push(last);
              if(chartHistory.length>1201)chartHistory.shift();
            }
            changed=true;
          }
          if(changed&&last)present(from,last);
        }catch{
          if(signal.aborted||ticket!==generation)return;
          stopAnimation();if(last)paint(last,true);
          status.textContent='遥测连接中断';
        }finally{
          polling=false;
          const waitingForFinalFrame=isTerminal()&&seenTime<snapshot.sim_time_s&&terminalPolls++<3;
          if(!signal.aborted&&ticket===generation&&(!isTerminal()||waitingForFinalFrame)){
            timer=setTimeout(poll,urgent?0:500);urgent=false;
          }
        }
      }
      poll();
    }
    let manuallySelected=false;
    function goTo(index){
      if(index<0)return;
      manuallySelected=true;picker.value=String(index);selectView();
      picker.focus({preventScroll:true});
    }
    back.onclick=()=>goTo(overviewIndex);
    openDetail=kind=>goTo(choices.findIndex(({scene})=>scene.kind===kind));
    function chooseDefault(){
      const preferred=narrow.matches?'spacecraft-attitude':'orbit';
      const i=overviewIndex>=0?overviewIndex:choices.findIndex(choice=>choice.scene.kind===preferred);
      picker.value=String(Math.max(0,i));selectView();
    }
    picker.onchange=()=>{manuallySelected=true;selectView()};
    narrow.addEventListener('change',()=>{if(whole&&overviewIndex<0&&!manuallySelected)chooseDefault()},{signal});
    reduceMotion.addEventListener('change',()=>syncView(),{signal});
    chooseDefault();
  }
  initialize().catch(()=>{if(!signal.aborted)status.textContent='无法读取实时会话'});
  return next=>{
    const changed=next.state!==snapshot.state||(next.state!=='RUNNING'&&next.sim_time_s!==snapshot.sim_time_s);
    snapshot=next;
    if(changed)syncView();
  };
}
function mountLiveCommands(scene,signal,send,readAcks,storageKey,{wheelOnly=false,independent=false,eventTemplates=[]}={}){
  const pendingStates=['RECEIVED','VALIDATED','QUEUED','EXECUTING'];
  const temporaryFaults=new Map(eventTemplates.map(t=>[t.effect,t.label]));
  const faultOperation='session.event.inject';
  const eventTarget=['故障与退化注入','session'];
  const targets=wheelOnly?{
    'wheel.torque.set':['设置反作用轮力矩','component.reaction_wheel'],
    [faultOperation]:eventTarget,
  }:independent?{[faultOperation]:eventTarget}:{
    'session.mode.set':['切换任务模式','whole_spacecraft'],
    [faultOperation]:eventTarget,
    'mission.timeline.load':['装载任务时间线','whole_spacecraft'],
    'mission.timeline.control.set':['启停或取消任务时间线','whole_spacecraft'],
    'adcs.target.set':['设置目标姿态','subsystem.adcs'],
    'adcs.strategy.set':['切换姿控策略','subsystem.adcs'],
    'adcs.wheel.operating_limit.set':['设置反作用轮轮速或动量上限','subsystem.adcs'],
    'adcs.wheel.drive.set':['设置反作用轮驱动','subsystem.adcs'],
    'adcs.sensor.timing.set':['设置敏感器输出周期或复位','subsystem.adcs'],
    'adcs.sensor.calibration.set':['设置敏感器标定修正','subsystem.adcs'],
    'adcs.sensor.route.set':['设置姿控敏感器主备','subsystem.adcs'],
    'adcs.magnetic_unloading.set':['启停磁卸载','subsystem.adcs'],
    'adcs.magnetic_bar.drive.set':['设置磁棒驱动','subsystem.adcs'],
    'adcs.cmg.home.set':['CMG 框架归位','subsystem.adcs'],
    'adcs.cmg.drive.set':['设置 CMG 框架驱动','subsystem.adcs'],
    'adcs.actuator.set':['切换主用执行机构','subsystem.adcs'],
    'adcs.control.set':['启停姿态闭环','subsystem.adcs'],
    'eps.load.set':['接通或断开支路','subsystem.eps'],
    'eps.protection.set':['启停低荷电任务保护','subsystem.eps'],
    'eps.solar_array.tracking.set':['设置太阳电池阵跟踪','whole_spacecraft'],
    'eps.battery.power_limit.set':['设置蓄电池充放电功率上限','whole_spacecraft'],
    'eps.power_sink.set':['控制独立功率负载','whole_spacecraft'],
    'eps.pdu.recovery.set':['设置配电恢复策略','whole_spacecraft'],
    'eps.pdu.shedding.set':['设置低电量卸载顺序','whole_spacecraft'],
    'eps.branch.limit.set':['调整配电支路功率上限','whole_spacecraft'],
    'comm_data.generate':['生成测试数据','subsystem.comm_data'],
    'comm_data.downlink.set':['开始或停止下传','subsystem.comm_data'],
    'comm_data.station.reception.set':['设置地面站接收计划','whole_spacecraft'],
    'comm_data.station.set':['选择下传地面站','subsystem.comm_data'],
    'comm_data.queue.set':['设置下传队列调度','subsystem.comm_data'],
    'comm_data.storage.permission.set':['设置存储分区读写许可','whole_spacecraft'],
    'comm_data.storage.read_range.set':['设置分区下传范围','whole_spacecraft'],
    'comm_data.queue.routing.set':['设置队列优先级与分流','whole_spacecraft'],
    'comm_data.modcod.set':['切换调制编码档位','subsystem.comm_data'],
    'payload.instrument.mode.set':['设置载荷仪器模式','whole_spacecraft'],
    'payload.sensor.sequence.set':['执行载荷采集序列','whole_spacecraft'],
    'payload.sensor.exposure.set':['设置载荷传感器采集参数','whole_spacecraft'],
    'comm_data.transmitter.mode.set':['设置发射机开关','whole_spacecraft'],
    'comm_data.link_budget.threshold.set':['设置下行链路门限','whole_spacecraft'],
    'comm_data.antenna.pointing.set':['设置天线跟踪与停驻','whole_spacecraft'],
    'comm_data.transmitter.power.set':['设置发射功率','whole_spacecraft'],
    'comm_data.transmitter.frequency.set':['设置下行载波频率','whole_spacecraft'],
    'payload.observation.set':['请求或停止载荷观测','whole_spacecraft'],
    'payload.data_rate.set':['设置载荷数据生成率','whole_spacecraft'],
    'thermal.heater.control.set':['热控加热器启停与模式','whole_spacecraft'],
    'thermal.heater.parameters.set':['调整热控加热器参数','whole_spacecraft'],
    'thermal.heater.sensor.set':['选择加热器控温测点','whole_spacecraft'],
    'thermal.radiator.control.set':['设置散热器展开模式','whole_spacecraft'],
    'propulsion.burn.set':['推进点火与停止','whole_spacecraft'],
    'propulsion.transfer.set':['轨道转移','whole_spacecraft'],
    'propulsion.tank.feed.set':['设置贮箱供给','whole_spacecraft'],
    'propulsion.thruster.authorization.set':['设置推力器点火授权','whole_spacecraft'],
  };
  const loadOptions=[['adcs','姿控'],['payload','载荷'],['downlink','数传'],['heater','加热器']];
  const names=Object.fromEntries(loadOptions);
  const dialog=document.createElement('dialog'),openButton=document.createElement('button');
  const strip=document.createElement('section');
  openButton.type='button';openButton.textContent='遥控指令';openButton.className='live-open-command';
  openButton.setAttribute('aria-haspopup','dialog');
  const injectButton=document.createElement('button');
  injectButton.type='button';injectButton.textContent='故障与退化';
  injectButton.setAttribute('aria-haspopup','dialog');
  injectButton.onclick=()=>openOperation(faultOperation);
  dialog.className='live-command-dialog live-command-modal';dialog.setAttribute('aria-labelledby','liveCommandTitle');
  dialog.innerHTML='<header><h3 id="liveCommandTitle">遥控指令</h3><button type="button" data-close-command>关闭</button></header>'+
    '<form autocomplete="off"><label>指令<select name="operation" aria-label="指令"></select></label>'+
    '<details data-transfer-unavailable hidden><summary>轨道转移未启用 · 如何开启</summary>'+
    '<p>在「模型配置 → 推进模型参数」启用推进分系统，将点火持续时间设为 0 并清除预设点火计划，再创建会话。</p></details>'+
    '<section class="live-command-fields"></section><p data-command-hint></p>'+
    '<details class="live-command-schedule"><summary>定时执行</summary><label>执行时刻（仿真秒）'+
    '<input type="number" name="execute_at_sim_time_s" step="any" max="86400"></label></details>'+
    '<p data-command-error role="alert"></p><button type="submit">发送指令</button></form>';
  strip.className='live-command-status';
  strip.innerHTML='<strong data-current-mode>当前模式 · 等待遥测</strong>'+
    '<p data-command-ack role="status"></p><p data-command-effect></p>';
  scene.before(strip);
  document.body.append(dialog);
  const form=dialog.querySelector('form'),picker=form.elements.operation,submit=form.querySelector('[type=submit]');
  const fields=dialog.querySelector('.live-command-fields'),hint=form.querySelector('[data-command-hint]');
  const timing=dialog.querySelector('.live-command-schedule'),executeAtInput=form.elements.execute_at_sim_time_s;
  const error=form.querySelector('[data-command-error]'),modeLine=strip.querySelector('[data-current-mode]');
  const receipt=strip.querySelector('[data-command-ack]'),effect=strip.querySelector('[data-command-effect]');
  let snapshot,frame,last,sending=false,readParameters,readExecuteAt;
  try{last=JSON.parse(sessionStorage.getItem(storageKey))}catch{}
  for(const [prefix,title] of [
    [/^(session\.(?!fault\.)|mission\.)/,'整星任务'],[/\.event\.inject$/,'仿真试验'],
    [/^adcs\./,'姿态控制'],[/^eps\./,'电源'],
    [/^wheel\./,"反作用轮"],[/^thermal\./,'热控'],[/^propulsion\./,'推进'],[/^payload\./,'载荷'],[/^comm_data\./,'通信数管'],
  ]){
    const group=document.createElement('optgroup');group.label=title;
    for(const [key,[label]] of Object.entries(targets))
      if(prefix.test(key)&&(key!==faultOperation||title==='仿真试验'))group.append(new Option(label,key));
    if(group.children.length)picker.append(group);
  }
  const accepting=()=>['READY','RUNNING','PAUSED'].includes(snapshot?.state);
  function updateSensorTelecommandAvailability(){
    for(const [operation,key] of [
      ['adcs.sensor.timing.set','adcs.sensor_timing.imu.1.period_s'],
      ['adcs.sensor.calibration.set',calibrationPrefix('imu_gyro',1)+'x'],
    ]){
      const option=picker.querySelector('option[value="'+operation+'"]');
      option.disabled=option.hidden=frame?.values?.[key]==null;
      if(option.disabled&&picker.value===option.value){picker.selectedIndex=0;render()}
    }
  }
  const write=(node,value)=>{if(node.textContent!==value)node.textContent=value};
  function addField(key,title,input){
    const label=document.createElement('label');
    label.textContent=title;input.name=key;input.setAttribute('aria-label',title);
    label.append(input);fields.append(label);return input;
  }
  function select(key,title,options){
    const field=addField(key,title,document.createElement('select'));
    for(const [value,text] of options)field.add(new Option(text,value));
    return field;
  }
  function branchOrder(fieldsCode,label){
    const order=pduRecoveryOrder(fieldsCode);
    const positions=pduRecoveryBranches.map((_,index)=>{
      const position=select('order_'+index,label(index+1),pduRecoveryBranches.map((name,i)=>[String(i+1),name]));
      position.value=String(order[index]??index+1);
      return position;
    });
    const ordered=positions.map(position=>position.value);
    positions.forEach((position,index)=>{
      position.onchange=()=>{
        const other=ordered.indexOf(position.value);
        [ordered[other],ordered[index]]=[ordered[index],ordered[other]];
        positions.forEach((field,i)=>{field.value=ordered[i]});
      };
    });
    return positions;
  }
  function number(key,title,value,min,max,step='any'){
    const field=addField(key,title,document.createElement('input'));
    field.type='number';field.required=true;field.step=step;field.value=value;field.min=min;field.max=max;
    return field;
  }
  function render(){
    fields.replaceChildren();form.removeAttribute('data-attitude');error.textContent='';hint.textContent='';
    const operation=picker.value;
    form.toggleAttribute('data-transfer',operation==='propulsion.transfer.set');
    form.toggleAttribute('data-event',operation===faultOperation);
    if(operation===faultOperation){
      const values=snapshot?.event_installation??{};
      const kinds=[['fault','故障'],['degradation','退化']].filter(([key])=>
        eventTemplates.some(t=>t.kind===key)&&
        snapshot?.telemetry_catalog?.some(stream=>stream.fields.includes('event.active_'+key+'_ids')));
      const category=select('kind','事件类别',kinds);
      const kind=select('effect','事件类型',[]);
      const duration=number('duration_s','持续时间（仿真秒）',5,0.1,86400);
      const renderParameters=()=>{
        while(fields.children.length>3)fields.lastElementChild.remove();
        const template=eventTemplates.find(t=>t.kind===category.value&&t.effect===kind.value);
        const reason=template&&window.studioEventUnavailable(template.effect,values);
        if(!template||reason){
          hint.textContent=reason||'本次装机没有可用的事件';
          readParameters=()=>{throw Error(hint.textContent)};
          return;
        }
        const read=window.studioEventControlsFor(template,values,fields);
        hint.textContent=template.description+' 到期后解除事件，已产生的物理变化保留。';
        readParameters=()=>{
          const {fault_parameters:parameters,...scale}=read();
          return {kind:category.value,effect:kind.value,duration_s:duration.valueAsNumber,parameters,...scale};
        };
      };
      function changeCategory(){
        kind.replaceChildren();
        for(const t of eventTemplates.filter(t=>t.kind===category.value)
            .sort((a,b)=>a.label.localeCompare(b.label,'zh-Hans-CN-u-co-pinyin'))){
          const unavailable=window.studioEventUnavailable(t.effect,values);
          const opt=new Option(t.label+(unavailable?'（未装机）':''),t.effect);
          opt.disabled=Boolean(unavailable);kind.add(opt);
        }
        kind.selectedIndex=[...kind.options].findIndex(option=>!option.disabled);
        renderParameters();
      }
      category.onchange=changeCategory;kind.onchange=renderParameters;changeCategory();
    }else if(operation==='wheel.torque.set'){
      const count=frame?.values?.['adcs.reaction_wheel.num_wheels']??1;
      const wheel=select('wheel','轮号',Array.from({length:count},(_,i)=>[String(i+1),(i+1)+' 号轮']));
      const mode=select('mode','力矩来源',[['manual','手动力矩'],['profile','恢复任务力矩时序']]);
      const torque=number('torque_nm','请求力矩（N·m）',0,-100,100);
      mode.onchange=()=>{torque.disabled=mode.value==='profile';torque.parentElement.hidden=torque.disabled};
      hint.textContent='输入 0 可撤去手动力矩。实际力矩仍受模型限幅和电机响应约束。';
      readParameters=()=>({wheel:Number(wheel.value),mode:mode.value,torque_nm:torque.disabled?0:torque.valueAsNumber});
    }else if(operation==='mission.timeline.load'){
      const schedule=addField('schedule','任务时间线（每行：相对秒数,模式）',document.createElement('textarea'));
      schedule.rows=6;
      schedule.value=last?.operation===operation&&last.parameters?.schedule
        ?last.parameters.schedule.map(row=>row.join(',')).join('\n')
        :'5,observation\n30,downlink\n45,safe';
      hint.textContent='时间相对装载时刻，须严格递增并落在仿真积分步上。模式可用 standby、observation、downlink、safe。装载后需单独启动。';
      readParameters=()=>{
        const modes={standby:0,observation:1,downlink:2,safe:3};
        const rows=schedule.value.split(/\r?\n/).map((line,index)=>{
          const value=line.trim();
          if(!value)return null;
          const parts=value.split(/[，,\s]+/).filter(Boolean);
          if(parts.length!==2)throw new Error('第 '+(index+1)+' 行格式应为：秒数,模式');
          const time=Number(parts[0]);
          const mode=Object.prototype.hasOwnProperty.call(modes,parts[1])?modes[parts[1]]:Number(parts[1]);
          if(!Number.isFinite(time)||!Number.isInteger(mode)||mode<0||mode>3)
            throw new Error('第 '+(index+1)+' 行时间或模式无效');
          return [time,mode];
        }).filter(Boolean);
        if(!rows.length)throw new Error('至少需要一条任务时间线记录');
        return {schedule:rows};
      };
    }else if(operation==='mission.timeline.control.set'){
      const action=select('action','时间线操作',[
        ['start','启动'],['pause','暂停'],['resume','继续'],['cancel','取消剩余任务'],
      ]);
      const status=frame?.values?.['mission.timeline.status'];
      hint.textContent='当前状态：'+({0:'未装载',1:'已装载',2:'运行中',3:'已暂停',4:'已完成',5:'已取消'}[status]??'等待遥测')+
        '。暂停会冻结后续任务时间；继续时自动顺延剩余任务。取消会清除未执行任务。';
      readParameters=()=>({action:action.value});
    }else if(operation==='session.mode.set'){
      const mode=select('mode','目标任务模式',liveMissionModeKeys.map((key,i)=>[key,liveMissionModes[i]]));
      mode.value=liveMissionModeKeys[frame?.values?.['mission.mode_code']]??'standby';
      readParameters=()=>({mode:mode.value});
    }else if(operation==='eps.power_sink.set'){
      const enabled=select('enabled','负载操作',[['on','申请上电'],['off','停机']]);
      enabled.value=frame?.values?.[installedPowerLoadFields[0]]?'on':'off';
      hint.textContent='独立负载上电仍需所属支路许可。重新上电会按装机设置经历启动功耗。';
      readParameters=()=>({enabled:enabled.value==='on'});
    }else if(operation==='eps.pdu.shedding.set'){
      const action=select('action','卸载策略操作',Object.entries(pduSheddingActions));
      const positions=branchOrder(frame?.values?.[pduSheddingFields[0]],rank=>'第 '+rank+' 卸载支路');
      action.onchange=()=>{
        for(const position of positions)position.parentElement.hidden=position.disabled=action.value==='restore';
      };
      hint.textContent='沿用装机荷电门限，排在前面的支路先卸载。门限相同的支路会同时卸载。供电恢复仍按恢复策略执行。';
      readParameters=()=>action.value==='restore'?{action:action.value}:
        {action:action.value,order:positions.map(position=>Number(position.value))};
    }else if(operation==='eps.pdu.recovery.set'){
      const action=select('action','恢复策略操作',[['set','设置恢复顺序和延时'],['restore','恢复装机策略']]);
      const positions=branchOrder(frame?.values?.[pduRecoveryFields[0]],rank=>'第 '+rank+' 恢复支路');
      const delay=number('delay_s','逐支路恢复延时（s）',Math.max(0,frame?.values?.[pduRecoveryFields[1]]??0),0,'');
      action.onchange=()=>{
        for(const field of [...positions,delay]){
          field.disabled=field.parentElement.hidden=action.value==='restore';
        }
      };
      hint.textContent='调整顺序或延时后，仍断开的支路重新计时。已恢复的支路继续供电，低荷电保护仍生效。';
      readParameters=()=>{
        const selected=positions.map(position=>Number(position.value));
        if(new Set(selected).size!==selected.length)throw new Error('请为四条支路分别指定恢复顺位');
        return {action:action.value,order:selected,delay_s:delay.disabled?0:delay.valueAsNumber};
      };
    }else if(operation==='eps.battery.power_limit.set'){
      const values=frame?.values??{};
      const direction=select('direction','充放电方向',[['charge','充电'],['discharge','放电']]);
      const action=select('action','功率限值操作',[['set','设置上限'],['restore','恢复装机上限']]);
      const limit=number('limit_w','功率上限（W）',0,0,'');
      function updateLimit(){
        const active=values['eps.battery.'+direction.value+'_limit_w'];
        limit.value=Number.isFinite(active)?String(active):'';
        limit.disabled=action.value==='restore';
        limit.parentElement.hidden=limit.disabled;
        hint.textContent='当前'+(direction.value==='charge'?'充电':'放电')+'上限：'+
          (Number.isFinite(active)?active+' W':'未设置')+'。填 0 停止该方向的功率交换。';
      }
      direction.onchange=action.onchange=updateLimit;updateLimit();
      readParameters=()=>({direction:direction.value,action:action.value,limit_w:limit.disabled?0:limit.valueAsNumber});
    }else if(operation==='eps.solar_array.tracking.set'){
      const tracking=select('tracking','阵面模式',[['track','跟踪太阳'],['hold','停驻当前方向']]);
      tracking.value=frame?.values?.['eps.solar_tracker.tracking']?'track':'hold';
      hint.textContent='停驻会保持当前星体系阵面方向。恢复跟踪后，阵面按配置的最大角速度朝太阳转动。';
      readParameters=()=>({tracking:tracking.value==='track'});
    }else if(operation==='adcs.strategy.set'){
      const strategy=select('strategy','姿控策略',[
        ['inertial_pointing','惯性指向'],['coast','关闭姿态反馈'],
      ]);
      strategy.value=frame?.values?.['adcs.control.strategy_code']===1?'coast':'inertial_pointing';
      hint.textContent='惯性指向使用当前参考姿态与姿控闭环；自由漂浮关闭姿态反馈但保留刚体动力学。';
      readParameters=()=>({strategy:strategy.value});
    }else if(operation==='adcs.sensor.calibration.set'){
      const value=(channel,unit,axis)=>frame?.values?.[calibrationPrefix(channel,unit)+axis];
      const available=Object.entries(liveSensorCalibrationChannels).filter(([key])=>value(key,1,'x')!=null);
      const channel=select('channel','测量通道',available.map(([key,[label]])=>[key,label]));
      const unit=select('unit','装机编号',[]);
      const action=select('action','标定操作',[['apply','设置修正值'],['restore','恢复装机标定']]);
      function renderCorrection(){
        fields.querySelectorAll('[data-calibration-correction]').forEach(label=>label.remove());
        const [,symbol,axes]=liveSensorCalibrationChannels[channel.value]??[];
        const inputs=action.value==='apply'&&axes?[...axes].map(axis=>{
          const title=axes==='x'?'光强修正':axis.toUpperCase()+' 轴修正（'+symbol+'）';
          const input=number(axis,title,value(channel.value,unit.value,axis)??0,'','');
          input.parentElement.dataset.calibrationCorrection='';
          return input;
        }):[];
        hint.textContent=channel.value==='star'
          ?'输入星敏感器坐标系下的旋转向量。向量方向为旋转轴，长度为转角。从下一次曝光生效。'
          :channel.value==='css'?'光强修正加到后续采样，无光响应时保持零输出。'
          :'修正值加到后续采样，使用敏感器自身坐标系。';
        readParameters=()=>({channel:channel.value,unit:Number(unit.value),action:action.value,
          correction:[0,1,2].map(index=>inputs[index]?.valueAsNumber??0)});
      }
      function updateUnits(){
        unit.replaceChildren(...[1,2].filter(i=>value(channel.value,i,'x')!=null)
          .map(i=>new Option(i+' 号',String(i))));
        renderCorrection();
      }
      channel.onchange=updateUnits;
      unit.onchange=action.onchange=renderCorrection;
      updateUnits();
    }else if(operation==='adcs.sensor.timing.set'){
      const kinds=Object.keys(liveSensorRouteLabels).filter(kind=>frame?.values?.['adcs.sensor_timing.'+kind+'.1.period_s']!=null);
      const sensor=select('sensor','敏感器',kinds.map(kind=>[kind,liveSensorRouteLabels[kind]]));
      const unit=select('unit','装机编号',[]);
      const action=select('action','输出操作',[['period','设置输出周期'],['reset','复位测量输出']]);
      const period=number('period_s','输出周期（s）',0.5,0,'');
      const currentPeriod=()=>{
        const value=frame?.values?.['adcs.sensor_timing.'+sensor.value+'.'+unit.value+'.period_s'];
        if(value>0)period.value=String(value);
      };
      const devices=()=>{
        unit.replaceChildren(...[1,2].filter(i=>frame?.values?.['adcs.sensor_timing.'+sensor.value+'.'+i+'.period_s']!=null)
          .map(i=>new Option(i+' 号',String(i))));
        currentPeriod();
      };
      sensor.onchange=devices;unit.onchange=currentPeriod;devices();
      action.onchange=()=>{period.disabled=action.value==='reset';period.parentElement.hidden=period.disabled};
      hint.textContent='周期须为积分步长的正整数倍。复位清空该台等待输出的测量，重新采样后恢复有效。';
      readParameters=()=>({sensor:sensor.value,unit:Number(unit.value),action:action.value,
        period_s:period.disabled?0:period.valueAsNumber});
    }else if(operation==='adcs.sensor.route.set'){
      const available=Object.keys(liveSensorRouteLabels).filter(kind=>(frame?.values?.['adcs.sensor_route.'+kind+'.count']??(kind==='imu'?1:0))>0);
      const sensor=select('sensor','敏感器',available.map(kind=>[kind,liveSensorRouteLabels[kind]]));
      const unit=select('unit','装机编号',[]);
      const action=select('action','测量接入',[['prefer','设为主用'],['disable','退出定姿'],['enable','接入定姿'],
        ['restore','恢复该类装机策略']]);
      const update=()=>{
        const count=frame?.values?.['adcs.sensor_route.'+sensor.value+'.count']??1;
        unit.replaceChildren(...Array.from({length:count},(_,i)=>new Option((i+1)+' 号',String(i+1))));
      };
      sensor.onchange=update;update();
      hint.textContent='主用测量不可用时，定姿可采用仍接入的备用测量。恢复装机策略会重新接入该类全部已装机敏感器。';
      readParameters=()=>({sensor:sensor.value,unit:Number(unit.value),action:action.value});
    }else if(operation==='adcs.magnetic_unloading.set'){
      const enabled=select('enabled','磁卸载操作',[['on','启动磁卸载'],['off','停止磁卸载']]);
      hint.textContent='反作用轮主用且姿态闭环开启时执行。磁棒提供卸载力矩，反作用轮继续维持指向。';
      readParameters=()=>({enabled:enabled.value==='on'});
    }else if(operation==='adcs.magnetic_bar.drive.set'){
      const unit=select('unit','磁棒编号',[1,2,3].map(i=>[String(i),i+' 号磁棒']));
      const mode=select('mode','驱动设置',[['limit','设置磁矩上限'],['disable','停用驱动'],['restore','恢复装机上限']]);
      const limit=number('limit','磁矩上限（A·m²）',0,0,100);
      const update=()=>{limit.disabled=mode.value!=='limit';limit.parentElement.hidden=limit.disabled};
      mode.onchange=update;update();
      hint.textContent='上限不得超过所选磁棒的装机额定值。若设置了磁棒响应时间，实际磁矩会逐步变化。';
      readParameters=()=>({unit:Number(unit.value),mode:mode.value,limit:limit.disabled?0:limit.valueAsNumber});
    }else if(operation==='adcs.cmg.home.set'){
      const unit=select('unit','CMG 编号',[1,2,3,4].map(i=>[String(i),i+' 号']));
      const action=select('action','归位操作',[['start','开始归位'],['cancel','停止归位']]);
      hint.textContent='在反作用轮主用时驱动所选框架回到 0 rad。切换为 CMG 主用会中止归位。';
      readParameters=()=>({unit:Number(unit.value),action:action.value});
    }else if(operation==='adcs.wheel.operating_limit.set'){
      const count=frame?.values?.['adcs.rw.speed_rad_s_3']!=null?4:3;
      const unit=select('unit','轮号',Array.from({length:count},(_,i)=>[String(i+1),(i+1)+' 号']));
      const mode=select('mode','限制方式',[['speed','轮速上限'],['momentum','轴向角动量上限'],['restore','恢复装机上限']]);
      const limit=number('limit','上限（rad/s）',1,0,'');
      const update=()=>{
        limit.disabled=mode.value==='restore';limit.parentElement.hidden=limit.disabled;
        const title=mode.value==='momentum'?'上限（N·m·s）':'上限（rad/s）';
        limit.parentElement.firstChild.textContent=title;limit.setAttribute('aria-label',title);
      };
      mode.onchange=update;update();
      hint.textContent='上限按轮速或轴向角动量的绝对值设置。达到上限后限制继续加速的力矩。';
      readParameters=()=>{
        if(!limit.disabled&&!(limit.valueAsNumber>0))throw Error('上限须大于 0。');
        return {unit:Number(unit.value),mode:mode.value,limit:limit.disabled?0:limit.valueAsNumber};
      };
    }else if(operation==='adcs.wheel.drive.set'||operation==='adcs.cmg.drive.set'){
      const cmg=operation==='adcs.cmg.drive.set';
      const count=cmg?4:frame?.values?.['adcs.rw.speed_rad_s_3']!=null?4:3;
      const unit=select('unit',cmg?'CMG 编号':'轮号',Array.from({length:count},(_,i)=>[String(i+1),(i+1)+' 号']));
      const mode=select('mode','驱动设置',[['limit','设定上限'],['disable','停用驱动'],['restore','恢复装机上限']]);
      const limit=number('limit',cmg?'框架速率上限（rad/s）':'驱动力矩上限（N·m）',0,0,cmg?'':0.2);
      const update=()=>{limit.disabled=mode.value!=='limit';limit.parentElement.hidden=limit.disabled};
      mode.onchange=update;update();
      hint.textContent='调整仅作用于所选编号，上限须在装机额定范围内。停用驱动后，转子仍按动力学演化。';
      readParameters=()=>({unit:Number(unit.value),mode:mode.value,limit:limit.disabled?0:limit.valueAsNumber});
    }else if(operation==='adcs.actuator.set'){
      const options=[['wheels',actuatorNames[1]],['cmg_pyramid',actuatorNames[2]]];
      if(snapshot?.telemetry_catalog?.some(stream=>stream.fields.includes(actuatorAutomaticField)))
        options.push(['auto','恢复自动切换']);
      const primary=select('actuator','目标主用执行机构',options);
      primary.value=frame?.values?.['adcs.actuator.primary_code']===2?'wheels':'cmg_pyramid';
      hint.textContent='手动指定后保持主用。启用了自动策略的任务可在此恢复自动切换。';
      readParameters=()=>({actuator:primary.value});
    }else if(operation==='adcs.target.set'){
      form.dataset.attitude='';
      hint.textContent='目标姿态采用地心惯性系的 ZYX 欧拉角。';
      const inputs=['滚转','俯仰','偏航'].map((axis,i)=>number('attitude_'+i,axis+'（°）',
        last?.operation===operation?(last.angles?.[i]??0):0,i===1?-90:-180,i===1?90:180));
      readParameters=()=>{
        const angles=inputs.map(input=>input.valueAsNumber),target=liveAttitudeTarget(angles);
        return {sigma_rn:target.mrp,angles,q:target.q};
      };
    }else if(operation==='eps.load.set'){
      const load=select('load_id','供电支路',loadOptions);
      const action=select('enabled','供电请求',[['on','接通'],['off','断开']]);
      hint.textContent='实际供电和功耗由配电许可及设备状态决定。';
      readParameters=()=>({load_id:load.value,enabled:action.value==='on'});
    }else if(operation==='eps.branch.limit.set'){
      const labels={bus:'平台',adcs:'姿控',payload:'载荷',comm:'数传',heater:'加热器'};
      const available=Object.keys(labels).filter(branch=>
        Number.isFinite(frame?.values?.['eps.pdu.'+branch+'_limit_w']));
      const branch=select('branch','可调功率限制器',available.map(key=>[key,labels[key]]));
      const current=frame?.values?.['eps.pdu.'+branch.value+'_limit_w']??0;
      const initial=last?.operation===operation&&available.includes(last.parameters.branch)
        ?last.parameters.limit_w:current;
      const limit=number('limit_w','支路功率上限（W）',initial,0,500,0.1);
      branch.onchange=()=>{
        const value=frame?.values?.['eps.pdu.'+branch.value+'_limit_w'];
        if(Number.isFinite(value))limit.value=String(value);
      };
      hint.textContent='只调整当前会话已装载的动态支路限制器；不改变设备额定功率。调低后实际供电按比例受限，调高后仍受设备本身和电池能力约束。';
      readParameters=()=>({branch:branch.value,limit_w:limit.valueAsNumber});
    }else if(operation==='comm_data.storage.read_range.set'){
      const configured=[1,2,3,4].filter(i=>frame?.values?.[storagePermissionFields(i)[0]]!=null);
      const partition=select('partition','存储分区',configured.map(i=>[String(i),i+' 号分区']));
      const action=select('action','范围操作',Object.entries(storageRangeActions));
      const bits=number('bits','队首读取量（bit）','',1,Number.MAX_SAFE_INTEGER,1);
      const updateAction=()=>{bits.parentElement.hidden=bits.disabled=action.value==='clear'};
      const updatePartition=()=>{
        const [limit]=storageRangeFields(Number(partition.value)).map(key=>frame?.values?.[key]);
        bits.value=Number.isFinite(limit)?String(limit):'';
      };
      action.onchange=updateAction;partition.onchange=updatePartition;updateAction();updatePartition();
      hint.textContent='从该分区队首开始读取指定比特数。使用分包时须填整包的整数倍，已发待确认的包继续结算。';
      readParameters=()=>({partition:Number(partition.value),action:action.value,
        ...(bits.disabled?{}:{bits:bits.valueAsNumber})});
    }else if(operation==='comm_data.storage.permission.set'){
      const configured=[1,2,3,4].filter(i=>frame?.values?.[storagePermissionFields(i)[0]]!=null);
      const partition=select('partition','存储分区',configured.map(i=>[String(i),i+' 号分区']));
      const choices=[['on','允许'],['off','暂停']];
      const read=select('read_enabled','读取许可',choices);
      const write=select('write_enabled','写入许可',choices);
      const updatePartition=()=>{
        const [canRead,canWrite]=storagePermissionFields(Number(partition.value)).map(key=>frame?.values?.[key]);
        read.value=canRead?'on':'off';write.value=canWrite?'on':'off';
      };
      partition.onchange=updatePartition;updatePartition();
      hint.textContent='暂停读取会阻止该分区发新包，已发待确认数据仍结算。暂停写入期间发往此分区的新数据会被拒绝。';
      readParameters=()=>({partition:Number(partition.value),read_enabled:read.value==='on',write_enabled:write.value==='on'});
    }else if(operation==='comm_data.queue.routing.set'){
      const count=frame?.values?.['comm.data_queue.selection_available']??0;
      const action=select('action','队列配置操作',Object.entries(queueRoutingActions));
      const priorities=[],weights=[];
      for(let i=1;i<=count;i++){
        const [priority,fraction]=queueRoutingFields(i).map(key=>frame?.values?.[key]);
        priorities.push(number('priority_'+i,i+' 号队列优先级',priority??i,1,4,1));
        weights.push(number('weight_'+i,i+' 号队列分流权重',Number(((fraction??0)*100).toFixed(8)),0,100));
      }
      action.onchange=()=>{
        for(const input of [...priorities,...weights]){
          input.parentElement.hidden=input.disabled=action.value==='restore';
        }
      };
      hint.textContent='1 为最高优先级。分流权重按比例分配新生成的载荷数据，已积压的数据留在原队列。';
      readParameters=()=>{
        if(action.value==='restore')return {action:action.value};
        const share=weights.map(input=>input.valueAsNumber);
        if(!share.some(value=>value>0))throw Error('至少一条队列的分流权重须大于 0。');
        return {action:action.value,priorities:priorities.map(input=>input.valueAsNumber),weights:share};
      };
    }else if(operation==='comm_data.queue.set'){
      const count=frame?.values?.['comm.data_queue.selection_available']??0;
      const queue=select('queue','下传队列',[['0','优先级调度'],['round_robin','轮询调度'],
        ...Array.from({length:count},(_,i)=>[String(i+1),'仅发送 '+(i+1)+' 号队列'])]);
      const current=frame?.values?.['comm.data_queue.requested_queue']??0;
      queue.value=!current&&frame?.values?.['comm.data_queue.scheduler_policy']===1?'round_robin':String(current);
      hint.textContent='新包按所选方式调度。已发未确认的包仍归原队列，确认后从原队列扣除。';
      readParameters=()=>queue.value==='round_robin'?{queue:0,scheduler:'round_robin'}:{queue:Number(queue.value)};
    }else if(operation==='comm_data.modcod.set'){
      const profile=select('profile','调制编码档位',[['0','恢复自适应'],
        ...liveModcodProfiles.slice(1).map((label,i)=>[String(i+1),label])]);
      profile.value=String(Math.max(0,frame?.values?.['comm.transmitter.modcod_requested_profile']??0));
      hint.textContent='固定档位也受链路余量门限约束。恢复自适应后，按任务配置的门限和最高档位选档。';
      readParameters=()=>({profile:Number(profile.value)});
    }else if(operation==='comm_data.station.reception.set'){
      const count=frame?.values?.['comm.radio.station_count']??0;
      const station=select('station','地面站',Array.from({length:count},(_,i)=>[String(i+1),(i+1)+' 号地面站']));
      const mode=select('mode','接收方式',stationReceptionModes.map((key,i)=>[key,stationReceptionLabels[i]]));
      const start=number('start_s','窗口开始（s）',0,0,'');
      const end=number('end_s','窗口结束（s）',1,0,'');
      const updateMode=()=>{
        for(const input of [start,end])input.parentElement.hidden=input.disabled=mode.value!=='window';
      };
      const updateStation=()=>{
        const [active,from,to]=stationReceptionFields(Number(station.value)).map(key=>frame?.values?.[key]);
        mode.value=stationReceptionModes[active]??'plan';
        const now=frame?.t??0;
        start.value=String(from??now);
        end.value=String(to??now+10);
        updateMode();
      };
      mode.onchange=updateMode;station.onchange=updateStation;updateStation();
      hint.textContent='窗口使用仿真时钟。接收仍需满足可见性和链路条件。';
      readParameters=()=>({station:Number(station.value),mode:mode.value,
        ...(start.disabled?{}:{start_s:start.valueAsNumber,end_s:end.valueAsNumber})});
    }else if(operation==='comm_data.station.set'){
      const count=frame?.values?.['comm.radio.station_count']??0;
      const station=select('station','选站方式',[['0','恢复自动选站'],
        ...Array.from({length:count},(_,i)=>[String(i+1),(i+1)+' 号地面站'])]);
      station.value=String(frame?.values?.['comm.radio.requested_station']??0);
      hint.textContent='手动指定的站须满足可见性和可用窗口。指定站不可用时暂停下传。';
      readParameters=()=>({station:Number(station.value)});
    }else if(operation==='comm_data.downlink.set'){
      const action=select('enabled','下传操作',[['on','开始下传'],['off','停止下传']]);
      const rate=number('rate_bps','请求速率（bit/s）',1500000,1,1000000000);
      hint.textContent='实际下传速率受链路、配电和待传数据约束。';
      const updateRate=()=>{rate.disabled=action.value==='off';rate.parentElement.hidden=rate.disabled};
      action.onchange=updateRate;updateRate();
      readParameters=()=>({enabled:!rate.disabled,rate_bps:rate.disabled?0:rate.valueAsNumber});
    }else if(operation==='comm_data.link_budget.threshold.set'){
      const [required,minimum]=linkThresholdFields.map(key=>frame?.values?.[key]);
      const action=select('action',linkThresholdParameterLabels.action,Object.entries(linkThresholdActions));
      const floor=number('required_ebn0_db',linkThresholdParameterLabels.required_ebn0_db,required??0,-100,100);
      const margin=number('minimum_margin_db',linkThresholdParameterLabels.minimum_margin_db,minimum,0,'');
      action.onchange=()=>{
        for(const input of [floor,margin])input.parentElement.hidden=input.disabled=action.value==='restore';
      };
      hint.textContent='余量不足时暂停发送。启用调制编码时，各档位仍须满足自身的最低 Eb/N₀。';
      readParameters=()=>floor.disabled?{action:action.value}:{action:action.value,
        required_ebn0_db:floor.valueAsNumber,minimum_margin_db:margin.valueAsNumber};
    }else if(operation==='comm_data.antenna.pointing.set'){
      const pointing=select('tracking','天线指向方式',[['track','跟踪当前地面站'],['stow','返回停驻位']]);
      pointing.value=frame?.values?.[antennaPointingFields[0]]?'track':'stow';
      hint.textContent='天线按配置的最大转速和转角运动。没有可用地面站时，跟踪模式保持当前指向。';
      readParameters=()=>({tracking:pointing.value==='track'});
    }else if(operation==='comm_data.transmitter.power.set'){
      const [configured,,installed]=transmitterPowerFields.map(key=>frame?.values?.[key]);
      const action=select('action','功率操作',Object.entries(transmitterPowerActions));
      const power=number('power_w','射频发射功率（W）',configured,.001,installed);
      action.onchange=()=>{power.parentElement.hidden=power.disabled=action.value==='restore'};
      hint.textContent='装机功率 '+installed+' W。停发请使用「发射机开关」。';
      readParameters=()=>power.disabled?{action:action.value}:{action:action.value,power_w:power.valueAsNumber};
    }else if(operation==='comm_data.transmitter.frequency.set'){
      const action=select('action','载波操作',Object.entries(transmitterFrequencyActions));
      const current=frame?.values?.[transmitterFrequencyFields[0]];
      const frequency=number('frequency_hz','下行载波频率（GHz）',current>0?current/1e9:2.2,.03,60);
      action.onchange=()=>{frequency.parentElement.hidden=frequency.disabled=action.value==='restore'};
      hint.textContent='设有固定接收中心频率的地面站保留原频点。留空的地面站按配置跟随下行载波。';
      readParameters=()=>({action:action.value,frequency_hz:frequency.disabled?2.2e9:
        Math.round(frequency.valueAsNumber*1e9)});
    }else if(operation==='comm_data.transmitter.mode.set'){
      const mode=select('mode','发射机模式',transmitterModes.map((key,index)=>[key,transmitterModeLabels[index]]));
      mode.value=transmitterModes[frame?.values?.[transmitterModeField]]??'auto';
      hint.textContent='开机仍需数传支路供电。开关只改变发射机状态，任务下传请求保持原值。';
      readParameters=()=>({mode:mode.value});
    }else if(operation==='payload.sensor.sequence.set'){
      const action=select('action','序列操作',Object.entries(payloadSequenceActions));
      const frames=number('frames','采集帧数',10,1,1000000,1);
      if(frame?.values?.[payloadSequenceFields[0]]===1)action.value='cancel';
      const update=()=>{frames.parentElement.hidden=frames.disabled=action.value!=='start'};
      action.onchange=update;update();
      hint.textContent='按当前帧率和曝光时间采集。供电、指向或视场未满足时等待，序列结束后可交回任务控制。';
      readParameters=()=>({action:action.value,...(frames.disabled?{}:{frames:frames.valueAsNumber})});
    }else if(operation==='payload.instrument.mode.set'){
      const mode=select('mode','仪器模式',payloadInstrumentModes.map((key,index)=>[key,payloadInstrumentLabels[index]]));
      mode.value=payloadInstrumentModes[frame?.values?.[payloadInstrumentFields[0]]]??'inherit';
      hint.textContent='上电待机可在支路供电时预热。选择「按任务请求运行」后，观测仍需满足配置的供电、热控、指向和视场条件。';
      readParameters=()=>({mode:mode.value});
    }else if(operation==='payload.sensor.exposure.set'){
      const rate=number('frame_rate_hz','帧率（帧/s）',frame?.values?.[payloadExposureFields[0]],0.000001,1000000);
      const integration=number('integration_time_s','积分时间（s）',frame?.values?.[payloadExposureFields[1]],0.000001,'');
      hint.textContent='积分时间不得超过帧周期。修改后开始新的曝光，已生成的帧和数据量保留。';
      readParameters=()=>({
        frame_rate_hz:rate.valueAsNumber,integration_time_s:integration.valueAsNumber,
      });
    }else if(operation==='payload.observation.set'){
      const action=select('enabled','观测请求',[['on','请求观测'],['off','停止观测']]);
      hint.textContent='实际观测受任务保护、供电、热控和指向许可约束。';
      readParameters=()=>({enabled:action.value==='on'});
    }else if(operation==='payload.data_rate.set'){
      const current=frame?.values?.['payload.generated_bps'];
      const rate=number('rate_bps','数据生成率（bit/s）',last?.operation===operation?last.parameters.rate_bps:current>0?current:2500000,0,1000000000);
      hint.textContent='载荷获准观测后，按设定值生成数据。';
      readParameters=()=>({rate_bps:rate.valueAsNumber});
    }else if(operation==='comm_data.generate'){
      const bits=number('bits','测试数据量（bit）',1000000,0,1000000000,'1');
      hint.textContent='测试数据在载荷获准生成数据时写入。';
      readParameters=()=>({bits:bits.valueAsNumber});
    }else if(operation==='propulsion.tank.feed.set'){
      const feed=select('open','贮箱供给',[['on','接通供给'],['off','隔离贮箱']]);
      feed.value=frame?.values?.[tankFeedFields[0]]?'on':'off';
      hint.textContent='隔离前须结束点火和阀门动作。隔离期间的点火请求不会在重新接通后补发。';
      readParameters=()=>({open:feed.value==='on'});
    }else if(operation==='propulsion.thruster.authorization.set'){
      const values=frame?.values??{};
      const count=values['propulsion.thruster_count']??0;
      const thruster=select('thruster_index','推力器',Array.from({length:count},(_,i)=>[String(i),(i+1)+' 号推力器']));
      const enabled=select('enabled','点火授权',[['on','允许点火'],['off','禁止点火']]);
      const readCurrent=()=>{enabled.value=values['propulsion.thruster_authorized_'+thruster.value]===0?'off':'on'};
      thruster.onchange=readCurrent;readCurrent();
      hint.textContent='授权适用于该台下一次预设或遥控点火。已开始的脉冲按原指令结束。';
      readParameters=()=>({thruster_index:Number(thruster.value),enabled:enabled.value==='on'});
    }else if(operation==='propulsion.transfer.set'){
      const v=frame?.values??{};
      const action=select('action','变轨操作',[['plan','规划变轨'],['execute','执行计划'],['pause','暂停调姿'],['resume','恢复调姿'],['cancel','取消变轨']]);
      const method=select('method','转移方式',[['hohmann','霍曼'],['lambert','兰伯特']]);
      const mode=select('elements_mode','目标轨道',[['circle','同平面圆轨道'],['elements','六根数轨道']]);
      const height=number('target_altitude_km','目标轨道高度（km）',505,1,100000);
      const flight=number('flight_time_s','飞行时间（s）',2000,1,10000);
      const phase=number('target_phase_deg','目标初相角（°）',10,0,359.999999);
      const elements=[
        number('target_semi_major_axis_km','目标半长轴（km）',7278.137,6378.138,106378.137),
        number('target_eccentricity','目标偏心率',0,0,0.999999),
        number('target_inclination_deg','目标倾角（°）',Number((v['orbit.inclination_deg']??0).toFixed(5)),0,180),
        number('target_raan_deg','目标升交点赤经（°）',0,0,359.999999),
        number('target_arg_perigee_deg','目标近地点幅角（°）',0,0,359.999999),
        number('target_true_anomaly_deg','目标真近点角（°）',10,0,359.999999),
      ];
      const gravity=select('compensate_j2','地球引力',v['transfer.j2']?
        [['off','J2 摄动'],['on','J2 摄动与迭代补偿']]:[['off','中心引力']]);
      const correction=select('midcourse','中途修正',[['off','不修正'],['on','五帧定轨后修正']]);
      const refresh=()=>{
        const planning=action.value==='plan',lambert=method.value==='lambert';
        const full=lambert&&mode.value==='elements';
        const visible=new Set(planning?[method,gravity,correction,...(lambert?[mode,flight]:[]),
          ...(full?elements:lambert?[height,phase]:[height])]:[]);
        for(const input of [method,mode,height,flight,phase,...elements,gravity,correction]){
          input.parentElement.hidden=!visible.has(input);
          input.disabled=!visible.has(input)||(input===gravity&&!v['transfer.j2']);
        }
        hint.textContent={
          plan:'从实时轨道推算出发状态，预留 480 秒调姿。规划不会点火。'+
            (full?'可设椭圆轨道，目标六根数对应出发时刻的地心惯性系。':'')+
            (v['transfer.j2']?'':'如需 J2 摄动，请在「推进模型参数」中启用后重新创建会话。'),
          execute:'按最新轨道重新求解，预留 480 秒调姿。点火仍受安全保护。',
          pause:'仅在点火前暂停调姿，原定窗口不顺延。',
          resume:'恢复后重新确认姿态稳定，错过窗口将取消。',
          cancel:'停止当前点火并取消剩余计划。'
        }[action.value];
      };
      action.onchange=method.onchange=mode.onchange=refresh;refresh();
      readParameters=()=>action.value==='plan'?{action:'plan',method:method.value,
        elements_mode:!elements[0].disabled,compensate_j2:gravity.value==='on',midcourse:correction.value==='on',
        ...Object.fromEntries([height,flight,phase,...elements].filter(input=>!input.disabled)
          .map(input=>[input.name,input.valueAsNumber]))}:{action:action.value};
    }else if(operation==='propulsion.burn.set'){
      const current=frame?.values??{};
      const action=select('action','推进操作',[['start','开始点火'],['stop','停止点火']]);
      const count=Math.max(0,Math.floor(Number(current['propulsion.thruster_count']??0)));
      const thruster=select('thruster_index','推力器',Array.from(
        {length:Math.max(1,count)},(_,i)=>[String(i), '推力器 '+(i+1)],
      ));
      if(last?.operation===operation&&Number.isInteger(last.parameters?.thruster_index))
        thruster.value=String(last.parameters.thruster_index);
      const minPulse=Math.max(0.01,Number(current['propulsion.min_pulse_s']??0.05));
      const duration=number('duration_s','点火持续时间（s）',
        last?.operation===operation?Math.max(minPulse,last.parameters.duration_s):Math.max(0.5,minPulse),
        minPulse,10,0.01);
      const updateDuration=()=>{
        duration.disabled=thruster.disabled=action.value==='stop';
        duration.parentElement.hidden=duration.disabled;
        thruster.parentElement.hidden=thruster.disabled;
      };
      action.onchange=updateDuration;updateDuration();
      hint.textContent='单次点火请求直接进入 Basilisk 原生推力器指令。实际执行受推进剂、低荷电保护和安全模式约束；停止操作会发送零点火指令并清除剩余点火计划。';
      readParameters=()=>({
        action:action.value,
        thruster_index:Number(thruster.value),
        duration_s:action.value==='start'?duration.valueAsNumber:0,
      });
    }else if(operation==='thermal.radiator.control.set'){
      const values=frame?.values??{};
      const available=radiatorNodes.filter(node=>values[radiatorControlFields(node)[0]]===1);
      const radiator=select('radiator','散热器',available.map(node=>[node,heaterLabel(node)+'散热器']));
      const mode=select('mode','散热器模式',radiatorModes.map((value,index)=>[value,radiatorModeLabels[index]]));
      const update=()=>{mode.value=radiatorModes[values[radiatorControlFields(radiator.value)[1]]]??'auto'};
      radiator.onchange=update;update();
      hint.textContent='恢复自动后按温度和回差决定展开状态。';
      readParameters=()=>({radiator:radiator.value,mode:mode.value});
    }else if(['thermal.heater.control.set','thermal.heater.parameters.set','thermal.heater.sensor.set'].includes(operation)){
      const current=frame?.values??{};
      const available=heaterCircuits.filter(([key])=>key==='battery'||Number.isFinite(heaterLoopValue(current,key,'node_temp_k')));
      const circuit=select('circuit','加热回路',available);
      const read=(field)=>heaterLoopValue(current,circuit.value,field);
      const selected=()=>circuit.value==='battery'?{}:{circuit:circuit.value};
      if(operation==='thermal.heater.control.set'){
        const modes=['auto','on','off'];
        const mode=select('mode','加热器控制模式',modes.map((key,index)=>[key,heaterModeNames[index]]));
        const update=()=>{mode.value=modes[read('mode_code')]??'auto'};
        circuit.onchange=update;update();
        hint.textContent='强制开启仍受配电许可和支路限功率约束。';
        readParameters=()=>({...selected(),mode:mode.value});
      }else if(operation==='thermal.heater.sensor.set'){
        const sensor=select('sensor','控温测点',heaterNodes);
        const update=()=>{
          sensor.value=heaterNodes[read('sensor_code')-1]?.[0]??circuit.value;
          const target=heaterNodes[read('target_code')-1]?.[1]??heaterLabel(circuit.value);
          hint.textContent='自动温控采用所选测点，热量继续传到'+target+'。';
        };
        circuit.onchange=update;update();
        readParameters=()=>({circuit:circuit.value,sensor:sensor.value});
      }else{
        const setpoint=number('setpoint_k','目标温度（°C）',0,-33.15,36.85);
        const hysteresis=number('hysteresis_k','温控回差全宽（K）',0,0,20);
        const power=number('power_w','加热器请求功率（W）',0,0,100);
        const update=()=>{
          setpoint.value=((read('setpoint_k')??286)-273.15).toFixed(2);
          hysteresis.value=read('hysteresis_k')??5;
          power.value=read('max_power_w')??12;
        };
        circuit.onchange=update;update();
        hint.textContent='设定值用于所选回路，实际耗电及供热以遥测为准。';
        readParameters=()=>({...selected(),
          setpoint_k:Number((setpoint.valueAsNumber+273.15).toFixed(10)),
          hysteresis_k:hysteresis.valueAsNumber,power_w:power.valueAsNumber,
        });
      }
    }else{
      const attitude=operation==='adcs.control.set';
      const action=select('enabled',attitude?'闭环控制':'低荷电任务保护',[['on','启用'],['off','停用']]);
      hint.textContent=attitude?'停用后，星体继续按动力学演化。':'支路的低荷电配电门限继续生效。';
      readParameters=()=>({enabled:action.value==='on'});
    }
    const now=Number.isFinite(frame?.t)?frame.t:Number(snapshot?.sim_time_s??0);
    timing.open=false;
    executeAtInput.value=now;
    readExecuteAt=()=>timing.open?executeAtInput.valueAsNumber:null;
  }
  function updatePropulsionAvailability(){
    for(const [operation,available] of [
      ['propulsion.burn.set',frame?.values?.['propulsion.enabled']===1],
      ['propulsion.transfer.set',frame?.values?.['propulsion.enabled']===1],
      ['propulsion.tank.feed.set',frame?.values?.[tankFeedFields[0]]!=null],
      ['propulsion.thruster.authorization.set',frame?.values?.['propulsion.thruster_authorized_0']!=null],
    ]){
      const option=picker.querySelector('option[value="'+operation+'"]');
      option.disabled=!available;
      option.hidden=!available&&operation!=='propulsion.transfer.set';
      if(operation==='propulsion.transfer.set'){
        write(option,available?'轨道转移':'轨道转移（需启用推进）');
        dialog.querySelector('[data-transfer-unavailable]').hidden=available||!frame||picker.parentElement.hidden;
      }
    }
  }
  function updatePduLimitAvailability(){
    const branches=['bus','adcs','payload','comm','heater'];
    for(const [operation,available] of [
      ['eps.branch.limit.set',branches.some(branch=>Number.isFinite(frame?.values?.['eps.pdu.'+branch+'_limit_w']))],
      ['eps.solar_array.tracking.set',Number.isFinite(frame?.values?.['eps.solar_tracker.tracking'])],
      ['eps.battery.power_limit.set',Number.isFinite(frame?.values?.['eps.battery.terminal_power_w'])],
      ['eps.power_sink.set',Number.isFinite(frame?.values?.[installedPowerLoadFields[0]])],
      ['eps.pdu.recovery.set',Number.isFinite(frame?.values?.[pduRecoveryFields[0]])],
      ['eps.pdu.shedding.set',Number.isFinite(frame?.values?.[pduSheddingFields[0]])],
      ['thermal.radiator.control.set',radiatorNodes.some(node=>frame?.values?.[radiatorControlFields(node)[0]]===1)],
      ['comm_data.transmitter.mode.set',Number.isFinite(frame?.values?.[transmitterModeField])],
      ['comm_data.link_budget.threshold.set',Number.isFinite(frame?.values?.[linkThresholdFields[1]])],
      ['comm_data.antenna.pointing.set',frame?.values?.[antennaPointingFields[0]]!=null],
      ['comm_data.transmitter.power.set',frame?.values?.[transmitterPowerFields[2]]>0],
      ['comm_data.transmitter.frequency.set',frame?.values?.[transmitterFrequencyFields[0]]>0],
      ['payload.instrument.mode.set',Number.isFinite(frame?.values?.[payloadInstrumentFields[0]])],
      ['payload.sensor.exposure.set',frame?.values?.[payloadExposureFields[0]]>0],
      ['payload.sensor.sequence.set',frame?.values?.[payloadExposureFields[0]]>0&&frame?.values?.[payloadSequenceFields[0]]!=null],
    ]){
      const option=picker.querySelector('option[value="'+operation+'"]');
      option.disabled=option.hidden=!available;
    }
  }
  function updateMissionTimelineAvailability(){
    const available=Number.isFinite(frame?.values?.['mission.timeline.status']);
    for(const operation of ['mission.timeline.load','mission.timeline.control.set']){
      const option=[...picker.options].find(item=>item.value===operation);
      if(option)option.disabled=option.hidden=!available;
    }
  }
  function updateAck(command,ack){
    if(command!==last||ack.command_id!==command.command_id||ack.sequence<(command.sequence??-1))return;
    Object.assign(command,ack);
    try{sessionStorage.setItem(storageKey,JSON.stringify(command))}catch{}
    paint();
  }
  function updateStationAvailability(){
    const option=picker.querySelector('option[value="comm_data.station.set"]');
    option.disabled=option.hidden=!(frame?.values?.['comm.radio.station_count']>1);
    const reception=picker.querySelector('option[value="comm_data.station.reception.set"]');
    reception.disabled=reception.hidden=!(frame?.values?.['comm.radio.station_count']>0
      &&Number.isInteger(frame?.values?.[stationReceptionFields(1)[0]]));
    if(option.disabled&&picker.value===option.value){picker.selectedIndex=0;render()}
  }
  function updateQueueAvailability(){
    const option=picker.querySelector('option[value="comm_data.queue.set"]');
    option.disabled=option.hidden=!(frame?.values?.['comm.data_queue.selection_available']>0);
    const routing=picker.querySelector('option[value="comm_data.queue.routing.set"]');
    routing.disabled=routing.hidden=option.disabled||frame?.values?.[queueRoutingOverrideField]==null;
    const storage=picker.querySelector('option[value="comm_data.storage.permission.set"]');
    storage.disabled=storage.hidden=frame?.values?.[storagePermissionFields(1)[0]]==null;
    const range=picker.querySelector('option[value="comm_data.storage.read_range.set"]');
    range.disabled=range.hidden=storage.disabled||!Object.hasOwn(frame?.values??{},storageRangeFields(1)[0]);
    if(option.disabled&&picker.value===option.value){picker.selectedIndex=0;render()}
  }
  function updateModcodAvailability(){
    const option=picker.querySelector('option[value="comm_data.modcod.set"]');
    option.disabled=option.hidden=!(frame?.values?.['comm.transmitter.modcod_requested_profile']>=0);
    if(option.disabled&&picker.value===option.value){picker.selectedIndex=0;render()}
  }
  function actual(command){
    if(command.state!=='ACKED')return '';
    if(command.operation===faultOperation){
      const first=command.firstFaultFrame;
      const label=command.parameters.kind==='degradation'?'退化':'故障';
      if(!first)return ['COMPLETED','FAILED'].includes(snapshot?.state)?
        '本次未读到生效帧，请核对归档':'等待'+label+'生效的原始帧';
      const firstLabel=(first.exact?'首个生效原始帧':'已读到的生效原始帧')+' #'+first.sequence+' · '+first.t.toFixed(2)+' s';
      return ('本次'+label+(command.clearedFaultFrame?'已解除 · ':'已生效 · '))+firstLabel+
        (command.clearedFaultFrame?' · 首个解除帧 #'+command.clearedFaultFrame.sequence+' · '+command.clearedFaultFrame.t.toFixed(2)+' s':'');
    }
    if(!frame||frame.t+1e-8<command.sim_time_s)return '等待执行后的原始遥测';
    const values=frame.values??{},p=command.parameters;
    if(command.operation==='wheel.torque.set'){
      const applied=values['adcs.reaction_wheel.applied_torque_nm_'+(p.wheel-1)];
      return Number.isFinite(applied)?p.wheel+' 号轮 · 实际力矩 '+applied.toPrecision(4)+' N·m':'等待力矩遥测';
    }
    if(command.operation==='adcs.sensor.calibration.set'){
      const prefix=calibrationPrefix(p.channel,p.unit);
      const expected=p.action==='restore'?[0,0,0]:p.correction;
      const timingKind=p.channel.startsWith('imu_')?'imu':p.channel;
      const sensorPrefix='adcs.sensor_timing.'+timingKind+'.'+p.unit+'.';
      const received=values[sensorPrefix+'valid']&&values[sensorPrefix+'sample_time_s']+1e-8>=command.sim_time_s;
      const axes=liveSensorCalibrationChannels[p.channel][2];
      const matched=[...axes].every((axis,index)=>Number.isFinite(values[prefix+axis])&&
        Math.abs(values[prefix+axis]-expected[index])<=1e-9*Math.max(1,Math.abs(expected[index])));
      return received&&matched?liveCalibrationText(values,p.channel,p.unit):'等待采用新标定的样本输出';
    }
    if(command.operation==='adcs.sensor.timing.set'){
      const prefix='adcs.sensor_timing.'+p.sensor+'.'+p.unit+'.';
      const period=values[prefix+'period_s'],sample=values[prefix+'last_output_s'],count=values[prefix+'reset_count'];
      if(![period,sample,count].every(Number.isFinite))return '等待敏感器输出遥测';
      const status=values[prefix+'valid']?'测量有效':'等待有效测量';
      return p.unit+' 号'+liveSensorRouteLabels[p.sensor]+' · 周期 '+(period>0?period+' s':'随积分步')+' · '+status+
        (sample>=0?' · 最近输出 '+sample.toFixed(2)+' s':'')+' · 复位 '+count+' 次';
    }
    if(command.operation==='adcs.sensor.route.set'){
      const prefix='adcs.sensor_route.'+p.sensor+'.';
      const used=values[prefix+'used_mask'],enabled=values[prefix+'enabled_mask'],preferred=values[prefix+'preferred'];
      if(![used,enabled,preferred].every(Number.isFinite))return '等待敏感器选用遥测';
      return liveSensorRouteLabels[p.sensor]+' · 已接入 '+liveSensorUnits(enabled)+
        ' · '+(preferred?'主用 '+preferred+' 号':'装机策略')+' · 实际采用 '+liveSensorUnits(used);
    }
    if(command.operation==='adcs.magnetic_unloading.set'){
      const enabled=values['adcs.magnetic_unloading.enabled'],active=values['adcs.magnetic_unloading.active'];
      const momentum=values['adcs.magnetic_unloading.momentum_norm_nms'];
      if(!Number.isFinite(momentum)||Boolean(enabled)!==p.enabled)return '等待磁卸载遥测';
      const status=active?'正在磁卸载':enabled?'磁卸载等待执行条件':'磁卸载已停止';
      return status+' · 轮组角动量 '+momentum.toFixed(4)+' N·m·s';
    }
    if(command.operation==='adcs.magnetic_bar.drive.set'){
      const i=p.unit-1,limit=values['adcs.magnetic_bars.drive_limit_am2_'+i];
      const dipole=values['adcs.magnetic_bars.dipole_am2_'+'xyz'[i]];
      if(!Number.isFinite(limit)||!Number.isFinite(dipole))return '等待磁棒遥测';
      return p.unit+' 号磁棒 · 上限 '+limit.toPrecision(4)+' A·m² · 实际磁矩 '+dipole.toPrecision(4)+' A·m²';
    }
    if(command.operation==='adcs.cmg.home.set'){
      const index=p.unit-1,status=values['adcs.cmg.home_status_'+index];
      const angle=values['adcs.cmg.gimbal_angle_rad_'+index];
      const state=['待归位','归位中','已到位','已停止','归位中止'][status];
      if(!state||!Number.isFinite(angle))return '等待框架归位遥测';
      return p.unit+' 号 CMG · '+state+' · 框架角 '+angle.toFixed(4)+' rad';
    }
    if(command.operation==='adcs.wheel.operating_limit.set'){
      const i=p.unit-1,cap=values['adcs.rw.operating_speed_limit_rad_s_'+i];
      const speed=values['adcs.rw.speed_rad_s_'+i],momentum=values['adcs.rw.axial_momentum_nms_'+i];
      if(![cap,speed,momentum].every(Number.isFinite))return '等待轮速和动量遥测';
      return p.unit+' 号 · 轮速上限 '+cap.toPrecision(4)+' rad/s · 实际轮速 '+speed.toPrecision(4)+
        ' rad/s · 轴向角动量 '+momentum.toPrecision(4)+' N·m·s';
    }
    if(command.operation==='adcs.wheel.drive.set'||command.operation==='adcs.cmg.drive.set'){
      const cmg=command.operation==='adcs.cmg.drive.set',index=p.unit-1;
      const limit=values[(cmg?'adcs.cmg.drive_limit_rad_s_':'adcs.rw.effective_max_torque_nm_')+index];
      const actual=values[(cmg?'adcs.cmg.gimbal_rate_rad_s_':'adcs.control.applied_torque_nm_')+index];
      if(!Number.isFinite(limit)||!Number.isFinite(actual))return '等待驱动遥测';
      const unit=cmg?' rad/s':' N·m';
      return p.unit+' 号 · 上限 '+limit.toPrecision(4)+unit+' · 实际 '+actual.toPrecision(4)+unit;
    }
    if(command.operation==='adcs.actuator.set'){
      const primary=actuatorNames[values['adcs.actuator.primary_code']];
      if(p.actuator==='auto'&&values[actuatorAutomaticField])return '已恢复自动切换 · 当前主用 '+(primary??'—');
      return primary?'当前主用 · '+primary:'等待主用状态遥测';
    }
    if(command.operation==='adcs.target.set'){
      const q=attitudeQuaternion.map(field=>values[field]),norm=Math.hypot(...q);
      if(!Number.isFinite(norm)||norm<=0||!command.q)return '';
      const dot=Math.abs(q.reduce((sum,value,i)=>sum+value*command.q[i],0)/norm);
      const errorDeg=Math.acos(Math.min(1,dot))*360/Math.PI;
      return (errorDeg<=1?'姿态已到位':'姿态调整中')+' · 误差 '+errorDeg.toFixed(2)+'° / 门限 1°';
    }
    if(command.operation==='eps.branch.limit.set'){
      const labels={bus:'平台',adcs:'姿控',payload:'载荷',comm:'数传',heater:'加热器'};
      const prefix='eps.pdu.'+p.branch+'_';
      const limit=values[prefix+'limit_w'],requested=values[prefix+'requested_power_w'];
      const delivered=values[prefix+'delivered_power_w'],limited=values[prefix+'limited_power_w'];
      if(![limit,requested,delivered,limited].every(Number.isFinite))return '等待支路功率遥测';
      return labels[p.branch]+'支路 · 上限 '+limit.toFixed(1)+' W · 请求 '+requested.toFixed(1)+
        ' W · 实际供电 '+delivered.toFixed(1)+' W · 限制 '+limited.toFixed(1)+' W';
    }
    if(command.operation==='eps.load.set'){
      const branch=p.load_id==='downlink'?'comm':p.load_id;
      const allowed=values['eps.pdu.'+branch+'_enabled'];
      const watts=p.load_id==='adcs'?values['eps.loads.adcs_power_w']:values['eps.branch.'+branch+'_power_w'];
      if(allowed==null)return '';
      const state=allowed?'配电已许可':'支路未获供电';
      return names[p.load_id]+' · '+state+(Number.isFinite(watts)?' · 实耗 '+watts.toFixed(1)+' W':'');
    }
    if(command.operation==='eps.power_sink.set'){
      if(values[installedPowerLoadFields[0]]!==Number(p.enabled))return '等待负载开关遥测';
      return installedLoadSummary(values);
    }
    if(command.operation==='eps.pdu.shedding.set'){
      const [code,override]=pduSheddingFields.map(key=>values[key]);
      if(!Number.isFinite(code)||Boolean(override)!==(p.action==='set')||
        (p.action==='set'&&code!==Number(p.order.join(''))))return '等待支路卸载遥测';
      return pduSheddingSummary(values);
    }
    if(command.operation==='eps.pdu.recovery.set'){
      if(p.action==='set'&&(values[pduRecoveryFields[0]]!==Number(p.order.join(''))||
        values[pduRecoveryFields[1]]!==p.delay_s))return '等待配电恢复策略遥测';
      return pduRecoverySummary(values);
    }
    if(command.operation==='eps.battery.power_limit.set'){
      const limit=values['eps.battery.'+p.direction+'_limit_w'],power=values['eps.battery.terminal_power_w'];
      if(!Number.isFinite(power)||(p.action==='set'&&limit!==p.limit_w))return '等待蓄电池限值与端功率遥测';
      return (p.direction==='charge'?'充电':'放电')+'上限 '+(Number.isFinite(limit)?limit+' W':'未设置')+
        ' · 电池端功率 '+power.toFixed(1)+' W';
    }
    if(command.operation==='eps.solar_array.tracking.set'){
      const mode=values['eps.solar_tracker.tracking'],power=values['eps.solar_array_power_w'];
      if(mode!==Number(p.tracking))return '等待阵面模式遥测';
      return (mode?'跟踪太阳':'已停驻')+(Number.isFinite(power)?' · 发电 '+power.toFixed(1)+' W':'');
    }
    if(command.operation==='eps.protection.set'){
      const safe=values['label.power_safe_mode_engaged'],soc=values['eps.battery_soc'];
      if(![0,1,false,true].includes(safe)||!Number.isFinite(soc))return '等待电源保护与荷电遥测';
      return '低荷电保护请求 · '+(p.enabled?'启用':'停用')+
        ' · 当前安全保护'+(safe?'已触发':'未触发')+' · 荷电 '+(100*soc).toFixed(1)+'%';
    }
    if(command.operation==='comm_data.generate'){
      const stored=values['data.storage_bits'],rate=values['payload.generated_bps'];
      if(!Number.isFinite(stored))return '等待星上存储遥测';
      return '测试数据请求 '+p.bits+' bit · 当前星上存储 '+stored.toFixed(0)+' bit'+
        (Number.isFinite(rate)?' · 当前生成率 '+rate.toFixed(0)+' bit/s':'');
    }
    if(command.operation==='comm_data.storage.read_range.set'){
      const [limit]=storageRangeFields(p.partition).map(key=>values[key]);
      if(limit!==(p.action==='clear'?null:p.bits))return '等待下传范围遥测';
      return storageRangeSummary(values,p.partition);
    }
    if(command.operation==='comm_data.storage.permission.set'){
      const [read,write]=storagePermissionFields(p.partition).map(key=>values[key]);
      if(read==null||write==null||Boolean(read)!==p.read_enabled||Boolean(write)!==p.write_enabled){
        return '等待分区读写遥测';
      }
      return storagePermissionSummary(values,p.partition);
    }
    if(command.operation==='comm_data.queue.routing.set'){
      const override=values[queueRoutingOverrideField];
      if(override==null||Boolean(override)!==(p.action==='set'))return '等待队列配置遥测';
      if(p.action==='set'){
        const total=p.weights.reduce((sum,value)=>sum+value,0);
        if(!p.priorities.every((priority,i)=>{
          const [applied,fraction]=queueRoutingFields(i+1).map(key=>values[key]);
          return applied===priority&&Math.abs(fraction-p.weights[i]/total)<1e-9;
        }))return '等待队列配置遥测';
      }
      return queueRoutingSummary(values);
    }
    if(command.operation==='comm_data.queue.set'){
      const queue=values['comm.data_queue.active_queue'],policy=values['comm.data_queue.scheduler_policy'];
      const roundRobin=p.scheduler==='round_robin';
      if(queue!==p.queue||policy!==(p.queue?2:roundRobin?1:0))return '等待调度生效遥测';
      return queue?'当前下传 '+queue+' 号队列':roundRobin?'已切换为轮询调度':'已恢复优先级调度';
    }
    if(command.operation==='comm_data.modcod.set'){
      const requested=values['comm.transmitter.modcod_requested_profile'];
      const current=values['comm.transmitter.modcod_profile'];
      if(requested!==p.profile||!Number.isInteger(current))return '等待读取档位遥测';
      const policy=requested?'固定 '+liveModcodProfiles[requested]:'自适应';
      const actual=liveModcodProfiles[current]??'等待遥测';
      const rate=values['comm.downlink_rate_bps'];
      return policy+' · 当前 '+actual+' · '+liveDownlinkStatus(values)+
        (Number.isFinite(rate)?' · '+(rate/1000).toFixed(1)+' kbit/s':'');
    }
    if(command.operation==='comm_data.station.reception.set'){
      const [mode,start,end]=stationReceptionFields(p.station).map(key=>values[key]);
      if(mode!==stationReceptionModes.indexOf(p.mode)||(mode===2&&(start!==p.start_s||end!==p.end_s))){
        return '等待地面站接收遥测';
      }
      return stationReceptionSummary(values,p.station);
    }
    if(command.operation==='comm_data.station.set'){
      const requested=values['comm.radio.requested_station'], selected=values['comm.radio.selected_station'];
      if(requested!==p.station||!Number.isInteger(selected))return '等待选站遥测';
      const policy=requested?'指定 '+requested+' 号站':'自动选站';
      const actual=selected?'当前 '+selected+' 号站':'暂无可用站';
      const delivered=values['comm.cumulative_delivered_bits'];
      return policy+' · '+actual+' · '+liveDownlinkStatus(values)+
        (Number.isFinite(delivered)?' · 累计下传 '+delivered.toLocaleString('zh-CN')+' bit':'');
    }
    if(command.operation==='comm_data.downlink.set'&&values['comm.downlink_rate_bps']!=null){
      return '实际下传 · '+liveDownlinkStatus(values)+' · '+(values['comm.downlink_rate_bps']/1000).toFixed(1)+' kbit/s';
    }
    if(command.operation==='comm_data.link_budget.threshold.set'){
      const [required,minimum,override]=linkThresholdFields.map(key=>values[key]);
      if(p.action==='restore'?override!==false:!override||required!==p.required_ebn0_db||minimum!==p.minimum_margin_db){
        return '等待链路门限遥测';
      }
      return linkThresholdSummary(values);
    }
    if(command.operation==='comm_data.antenna.pointing.set'){
      const tracking=values[antennaPointingFields[0]];
      if(tracking==null||Boolean(tracking)!==p.tracking)return '等待天线指向遥测';
      return antennaPointingSummary(values);
    }
    if(command.operation==='comm_data.transmitter.power.set'){
      const expected=p.action==='restore'?values[transmitterPowerFields[2]]:p.power_w;
      if(values[transmitterPowerFields[0]]!==expected)return '等待发射功率遥测';
      return transmitterPowerSummary(values);
    }
    if(command.operation==='comm_data.transmitter.frequency.set'){
      if(p.action==='set'&&values[transmitterFrequencyFields[0]]!==p.frequency_hz)return '等待载波频率遥测';
      return transmitterFrequencySummary(values);
    }
    if(command.operation==='comm_data.transmitter.mode.set'){
      if(values[transmitterModeField]!==transmitterModes.indexOf(p.mode))return '等待发射机模式遥测';
      return transmitterModeSummary(values);
    }
    if(command.operation==='payload.sensor.sequence.set'){
      const [status,target]=payloadSequenceFields.map(key=>values[key]);
      const matching=p.action==='start'?status!=null&&status!==0&&target===p.frames:p.action==='cancel'?status===3:status===0;
      return matching?payloadSequenceSummary(values):'等待序列状态遥测';
    }
    if(command.operation==='payload.instrument.mode.set'){
      if(values[payloadInstrumentFields[0]]!==payloadInstrumentModes.indexOf(p.mode))return '等待载荷仪器模式遥测';
      return payloadInstrumentEffect(values);
    }
    if(command.operation==='payload.sensor.exposure.set'){
      if(values[payloadExposureFields[0]]!==p.frame_rate_hz||values[payloadExposureFields[1]]!==p.integration_time_s)
        return '等待采集参数遥测';
      return payloadExposureEffect(values);
    }
    if(['payload.observation.set','payload.data_rate.set'].includes(command.operation)){
      const requested=values['mission.payload_requested'],active=values['payload.active'],rate=values['payload.generated_bps'];
      if(requested==null||active==null||!Number.isFinite(rate))return '等待载荷遥测';
      const instrumentMode=values[payloadInstrumentFields[0]];
      const state=active?'正在观测':instrumentMode===1?'仪器已关机':instrumentMode===2?'仪器待机':
        requested?'等待观测许可':'未请求观测';
      return state+' · 实际 '+(rate/1000).toFixed(1)+' kbit/s'+
        (command.operation==='payload.data_rate.set'?' · 设定 '+(p.rate_bps/1000).toFixed(1)+' kbit/s':'');
    }
    if(['adcs.strategy.set','adcs.control.set'].includes(command.operation)){
      const strategy=values['adcs.control.strategy_code'],loop=values['adcs.control.loop_enabled'];
      const active=values['adcs.control.active'];
      if(![strategy,loop,active].every(Number.isFinite))return '等待姿控状态遥测';
      return '当前策略 · '+(strategy===1?'关闭姿态反馈':'惯性指向')+
        ' · 闭环'+(loop?'已启用':'已停用')+(active?'':' · 控制输出关闭');
    }
    if(['mission.timeline.load','mission.timeline.control.set'].includes(command.operation)){
      const status=values['mission.timeline.status'];
      const completed=values['mission.timeline.completed_steps'],remaining=values['mission.timeline.remaining_steps'];
      const total=values['mission.timeline.total_steps'];
      if(![status,completed,remaining,total].every(Number.isFinite))return '等待任务时间线遥测';
      const labels={0:'未装载',1:'已装载',2:'运行中',3:'已暂停',4:'已完成',5:'已取消'};
      return '时间线'+(labels[status]??'状态未知')+' · 已完成 '+completed+'/'+total+' · 剩余 '+remaining+' 项';
    }
    if(command.operation==='propulsion.tank.feed.set'){
      const open=values[tankFeedFields[0]];
      if(open==null||Boolean(open)!==p.open)return '等待贮箱供给遥测';
      return tankFeedSummary(values);
    }
    if(command.operation==='propulsion.thruster.authorization.set'){
      const authorized=values['propulsion.thruster_authorized_'+p.thruster_index];
      if(authorized!==Number(p.enabled))return '等待点火授权遥测';
      return (p.thruster_index+1)+' 号推力器 · '+(authorized?'已授权点火':'已禁止点火');
    }
    if(command.operation==='propulsion.transfer.set'){
      const stage=values['transfer.phase'];
      const status=transferStage(values,frame?.sim_time_s??frame?.t);
      if(!status)return '等待变轨遥测';
      if(![1,2,3,4,8,9].includes(stage))return status;
      if(!picker.closest('dialog').open&&scene.querySelector('.maneuver-panel:not([hidden])'))return '';
      const times=['first_start_s','correction_start_s','second_start_s'].map(k=>values['transfer.'+k]).filter(t=>t>0).map(t=>Number(t.toFixed(6)));
      return status+' · 计划点火 '+times.join(' / ')+' s · 预计消耗 '+Number(values['transfer.planned_fuel_kg']).toFixed(4)+' kg';
    }
    if(command.operation==='propulsion.burn.set'){
      if(values['propulsion.enabled']!==1)return '推进分系统未装载';
      const status=values['propulsion.burn_request_status'];
      const permitted=values['propulsion.burn_permitted'];
      const active=values['propulsion.burn_active'];
      const thrust=values['propulsion.total_thrust_n'];
      const fuel=values['propulsion.fuel_mass_kg'];
      const fuelText=Number.isFinite(fuel)?' · 剩余推进剂 '+fuel.toFixed(4)+' kg':'';
      if(p.action==='stop'){
        if(active===0&&(!Number.isFinite(thrust)||thrust<=1e-8))
          return '推进点火已停止 · 当前推力 0 N'+fuelText;
        return '停止请求已提交 · 等待零点火指令生效';
      }
      if(status===3)return '点火请求未执行 · 点火许可或点火计划约束未满足'+fuelText;
      if(active===1&&Number.isFinite(thrust)&&thrust>0)
        return '点火执行中 · 当前推力 '+thrust.toFixed(4)+' N'+fuelText;
      if(status===5)return '本次点火已完成 · 请求 '+p.duration_s.toFixed(2)+' s'+fuelText;
      if(permitted===0)return '未获点火许可 · 安全模式或低荷电保护阻止点火';
      return '点火请求已提交 · 等待实际推力与燃料遥测';
    }
    if(command.operation==='thermal.radiator.control.set'){
      const mode=values[radiatorControlFields(p.radiator)[1]];
      if(mode!==radiatorModes.indexOf(p.mode))return '等待散热器模式遥测';
      return radiatorSummary(values,p.radiator);
    }
    if(command.operation.startsWith('thermal.heater.')){
      const circuit=p.circuit??'battery',read=field=>heaterLoopValue(values,circuit,field);
      const power=read('power_w'),mode=read('mode_code');
      const prefix=heaterLabel(circuit)+'回路 · ';
      if(!Number.isFinite(power))return '等待热控加热器遥测';
      if(command.operation==='thermal.heater.sensor.set'){
        const sensor=heaterNodes[read('sensor_code')-1],target=heaterNodes[read('target_code')-1];
        if(sensor?.[0]!==p.sensor)return '等待测点切换遥测';
        const temperature=read('node_temp_k')-273.15;
        return prefix+'测点 '+sensor[1]+' '+temperature.toFixed(2)+' °C · 受热节点 '+(target?.[1]??'—');
      }
      if(command.operation==='thermal.heater.control.set'){
        const expected=['auto','on','off'].indexOf(p.mode);
        if(mode!=null&&mode!==expected||read('heater_on')==null)return '等待热控加热器遥测';
        return prefix+(read('heater_on')?'加热器实际开启':'加热器实际关闭')+' · 实际电功率 '+power.toFixed(1)+' W · '+heaterModeNames[expected];
      }
      const setpoint=read('setpoint_k'),hysteresis=read('hysteresis_k'),limit=read('max_power_w');
      if(![setpoint,hysteresis,limit].every(Number.isFinite))return '等待热控参数与遥测';
      return prefix+'参数已生效 · 设定 '+(setpoint-273.15).toFixed(2)+' °C · 回差 '+hysteresis.toFixed(1)+' K'+
        ' · 功率上限 '+limit.toFixed(1)+' W · 当前实耗 '+power.toFixed(1)+' W';
    }
    return '';
  }
  function paint(){
    const mode=liveMissionModes[frame?.values?.['mission.mode_code']]??'等待遥测';
    modeLine.hidden=independent;
    if(!independent)write(modeLine,'当前模式 · '+mode);
    submit.disabled=sending||!accepting()||pendingStates.includes(last?.state);
    if(!last)return;
    const labels={ACKED:'已执行',FAILED:'执行失败',REJECTED:'未受理',EXPIRED:'已过期',UNKNOWN:'待确认'};
    const state=labels[last.state]??(!accepting()?'会话已结束':snapshot.state==='PAUSED'?'已排队，单步或继续后执行':'等待执行');
    const scheduled=Number.isFinite(last.execute_at_sim_time_s)
      ?' · 预定 '+last.execute_at_sim_time_s.toFixed(2)+' s':'';
    const time=last.state==='ACKED'&&Number.isFinite(last.sim_time_s)?
      ' · '+(last.operation===faultOperation?'回执时刻 ':'实际 ')+last.sim_time_s.toFixed(2)+' s':'';
    write(receipt,'回执 · '+last.title+' · '+state+scheduled+time);
    write(effect,last.state==='FAILED'?(last.detail||last.reason_code||''):actual(last));
  }
  function openOperation(operation){
    const injecting=operation===faultOperation;
    if(operation){
      const option=[...picker.options].find(item=>item.value===operation);
      if(!option||option.hidden||option.disabled)return;
      picker.value=operation;
    }else if(picker.value===faultOperation&&picker.parentElement.hidden){
      picker.selectedIndex=0;
    }
    picker.parentElement.hidden=injecting;
    if(!independent&&!wheelOnly)updatePropulsionAvailability();
    dialog.querySelector('#liveCommandTitle').textContent=injecting?'故障与退化':'遥控指令';
    submit.textContent=injecting?'提交注入':'发送指令';
    render();
    if(!dialog.open)dialog.showModal();
    (injecting?form.elements.kind:picker).focus();
  }
  openButton.onclick=()=>openOperation();
  dialog.querySelector('[data-close-command]').onclick=()=>dialog.close();
  picker.onchange=render;
  form.onsubmit=async event=>{
    event.preventDefault();
    if(submit.disabled)return;
    const operation=picker.value, [label,target]=targets[operation];
    let angles,q,parameters;
    try{
      const parsed=readParameters();
      ({angles,q}=parsed);
      parameters={...parsed};
      delete parameters.angles;delete parameters.q;
    }catch(e){error.textContent=e.message;return}
    const scheduled=readExecuteAt(),now=Number.isFinite(frame?.t)?frame.t:Number(snapshot?.sim_time_s??0);
    const executeAt=scheduled??now;
    if(scheduled!==null&&(!Number.isFinite(executeAt)||executeAt<now-1e-8||executeAt>86400)){
      error.textContent='执行时刻必须是当前仿真时刻或未来的 0～86400 秒范围内数值。';return;
    }
    const title=operation===faultOperation?temporaryFaults.get(parameters.effect)+' · '+parameters.duration_s+' s':
      operation==='mission.timeline.load'?'装载任务时间线 · '+parameters.schedule.length+' 项':
      operation==='mission.timeline.control.set'?'任务时间线 · '+({start:'启动',pause:'暂停',resume:'继续',cancel:'取消'}[parameters.action]):
      operation==='session.mode.set'?label+' · '+liveMissionModes[liveMissionModeKeys.indexOf(parameters.mode)]:
      operation==='eps.load.set'?names[parameters.load_id]+'支路'+(parameters.enabled?'接通':'断开'):
      operation==='eps.branch.limit.set'?({bus:'平台',adcs:'姿控',payload:'载荷',comm:'数传',heater:'加热器'}[parameters.branch]+'支路功率上限 '+parameters.limit_w.toFixed(1)+' W'):
      operation==='comm_data.downlink.set'?(parameters.enabled?'开始下传':'停止下传'):
      operation==='thermal.heater.control.set'?'热控加热器 · '+({auto:'自动温控',on:'强制开启',off:'强制关闭'}[parameters.mode]):
      operation==='thermal.heater.parameters.set'?'热控加热器 · 参数调整':
      operation==='propulsion.transfer.set'?({plan:'规划变轨',execute:'执行变轨',pause:'暂停调姿',resume:'恢复调姿',cancel:'取消变轨'}[parameters.action]):
      operation==='propulsion.burn.set'?(parameters.action==='start'?'推力器 '+(parameters.thruster_index+1)+' · 点火 '+parameters.duration_s.toFixed(2)+' s':'停止推进点火'):
      operation==='adcs.strategy.set'?'姿控策略 · '+(parameters.strategy==='coast'?'自由漂浮':'惯性指向'):label;
    const command={command_id:'tc-'+randomWorkbenchId(),operation,title,parameters,angles,q,
      execute_at_sim_time_s:scheduled,state:'RECEIVED'};
    last=command;sending=true;error.textContent='';paint();
    try{
      const ack=await send(command.command_id,operation,target,parameters,executeAt,scheduled===null);
      updateAck(command,ack);
      if(pendingStates.includes(ack.state)||ack.state==='ACKED'){if(dialog.open)dialog.close()}
      else error.textContent='指令提交未成功，'+(ack.reason_code||'请检查会话状态后重试。');
    }catch(e){command.state='UNKNOWN';error.textContent=e.message}
    finally{sending=false;paint()}
  };
  signal.addEventListener('abort',()=>{if(dialog.open)dialog.close();dialog.remove()},{once:true});
  return {
    openButton,openOperation,injectButton,
    observe(next){
      snapshot=next;
      const temporary=picker.querySelector('option[value="'+faultOperation+'"]');
      temporary.hidden=temporary.disabled=!['RUNNING','PAUSED'].includes(snapshot?.state)||
        !eventTemplates.length||!snapshot?.telemetry_catalog?.some(stream=>stream.fields.includes('event.active_fault_ids'));
      injectButton.hidden=temporary.disabled;
      if(temporary.disabled&&picker.value===temporary.value){picker.selectedIndex=0;render()}
      if(independent){paint();return}
      const option=[...picker.options].find(item=>item.value==='adcs.actuator.set');
      option.disabled=option.hidden=!snapshot?.telemetry_catalog?.some(stream=>
        [...actuatorFields,cmgInstallField].every(field=>stream.fields.includes(field)));
      for(const [operation,field] of [['adcs.cmg.drive.set','adcs.cmg.drive_limit_rad_s_0'],
        ['adcs.cmg.home.set','adcs.cmg.home_status_0'],
        ['adcs.magnetic_unloading.set','adcs.magnetic_unloading.enabled'],
        ['adcs.magnetic_bar.drive.set','adcs.magnetic_bars.drive_limit_am2_0']]){
        const option=picker.querySelector('option[value="'+operation+'"]');
        option.disabled=option.hidden=!snapshot?.telemetry_catalog?.some(stream=>stream.fields.includes(field));
        if(option.disabled&&picker.value===option.value){picker.selectedIndex=0;render()}
      }
      for(const candidate of picker.options)if(candidate.value.startsWith('payload.')){
        candidate.disabled=candidate.hidden=!snapshot?.payload_telecommands_supported;
      }
      updatePropulsionAvailability();
      updatePduLimitAvailability();
      updateMissionTimelineAvailability();
      updateStationAvailability();
      updateModcodAvailability();
      updateQueueAvailability();
      updateSensorTelecommandAvailability();
      paint();
    },
    publishFrame(next){frame=next;if(independent){paint();return}updatePropulsionAvailability();updatePduLimitAvailability();updateMissionTimelineAvailability();updateStationAvailability();updateModcodAvailability();updateQueueAvailability();updateSensorTelecommandAvailability();paint()},
    publishFaultFrame(t,sequence,ids,gap){
      if(last?.operation!==faultOperation)return;
      const previous=last.lastFaultSequence;
      if(previous!=null&&sequence<=previous)return;
      last.lastFaultSequence=sequence;
      if(ids.includes('interactive:'+last.command_id)){
        last.firstFaultFrame??={t,sequence,exact:!gap&&previous===sequence-1};
      }else if(last.firstFaultFrame){
        last.clearedFaultFrame??={t,sequence};
      }
      paint();
    },
    async poll(){
      if(sending||!last||(!pendingStates.includes(last.state)&&last.state!=='UNKNOWN'))return;
      const command=last;
      try{
        const {acks}=await readAcks(command.command_id);
        if(acks.length)updateAck(command,acks.at(-1));
      }catch{/* Keep the last known receipt until the next poll. */}
    },
  };
}

function mountComponentTelemetry(signal,read){
  const dialog=document.createElement('dialog');
  dialog.className='live-command-dialog';
  dialog.setAttribute('aria-labelledby','componentTelemetryTitle');
  dialog.innerHTML='<header><h3 id="componentTelemetryTitle">查询遥测</h3><button type="button">关闭</button></header>'+
    '<label>遥测信号<select></select></label><p role="status"></p><button type="button">读取最新帧</button>';
  const [close,refresh]=dialog.querySelectorAll('button');
  const picker=dialog.querySelector('select'),status=dialog.querySelector('[role=status]');
  let frame;
  function paint(){
    if(!frame)return;
    const signal=picker.value,value=frame.values[signal];
    const unit=typeof signals==='undefined'?'':signals[signal]?.[1]??'';
    const shown=typeof value==='boolean'?(value?'是':'否'):value==null?'缺测':
      Number(value.toPrecision(9))+(unit?' '+unit:'');
    status.textContent=frame.sim_time_s+' s · 原始帧 #'+frame.sequence+' · '+
      ({GOOD:'有效',SUSPECT:'可疑',INVALID:'无效',GAP:'缺测'}[frame.quality]??'')+
      (signal?' · '+shown:' · 当前帧没有标量信号');
  }
  async function update(){
    refresh.disabled=true;
    try{
      const result=await read();
      if(signal.aborted)return;
      frame=result.frame;
      const selected=picker.value;
      picker.replaceChildren();
      for(const field of Object.keys(frame?.values??{}).sort()){
        const label=typeof signals==='undefined'?field:signals[field]?.[0]??field;
        picker.add(new Option(label,field));
      }
      if([...picker.options].some(option=>option.value===selected))picker.value=selected;
      picker.disabled=!picker.options.length;
      if(frame)paint();
      else status.textContent='尚无原始遥测帧，启动或单步后可读取。';
    }catch{
      frame=null;picker.replaceChildren();picker.disabled=true;
      status.textContent='读取遥测失败，请重试。';
    }finally{refresh.disabled=false}
  }
  close.onclick=()=>dialog.close();
  refresh.onclick=update;
  picker.onchange=paint;
  signal.addEventListener('abort',()=>dialog.close(),{once:true});
  return {dialog,open(){dialog.showModal();update()}};
}

async function mountSessionConsole(panel,obj,continuous,signal,buildForm,{openMonitor,monitorOnly=false,groundZ=false,plannedFaults,checkConfiguration,reviewConfiguration,sampledFaults}={}){
  const node=(tag,text)=>{const e=document.createElement(tag);e.textContent=text;return e};
  const states={READY:'就绪',RUNNING:'运行中',PAUSED:'已暂停',COMPLETED:'已结束',FAILED:'失败',STOPPING:'正在结束'};
  const whole=obj.object_id==='whole_spacecraft';
  const storageKey='studio.live.'+obj.object_id+'.'+continuous;
  let id=sessionStorage.getItem(storageKey),busy=false,timer,sceneId,sceneRequest,syncScene;
  let snapshot,displayedTime=null,activeFault=false,degraded=false;
  const heading=node('h3',(monitorOnly?'':obj.name_zh+' · ')+(continuous?'持续实时':'限时实时'));
  const duration=node('input','');duration.type='number';duration.value='60';duration.min='1';duration.max='86400';
  const label=node('label','运行时长（s）');label.append(duration);label.hidden=continuous||monitorOnly;
  const status=node('p','等待创建会话'),error=node('p',''),actions=node('footer',''),scene=node('section','');
  const archiveLink=!whole?node('a','打开实时归档回放'):null;
  error.setAttribute('role','alert');
  panel.replaceChildren(heading,label,status,actions,scene,error);
  if(archiveLink){
    archiveLink.href=studioArchiveHref(continuous);
    archiveLink.hidden=true;actions.after(archiveLink);
  }
  if(plannedFaults)label.after(plannedFaults);
  const wheelOnly=obj.object_id==='component.reaction_wheel';
  const adcsOnly=obj.object_id==='subsystem.adcs';
  const nativeFault=['subsystem.eps','subsystem.comm_data','subsystem.propulsion'].includes(obj.object_id);
  const hasCommands=(monitorOnly&&whole)||wheelOnly||adcsOnly||nativeFault||sampledFaults;
  let eventTemplates=[];
  if(hasCommands){
    try{
      const catalog=await window.studioEventCatalogFor(obj.execution_capability_id??'whole_spacecraft.unified_native.v1');
      eventTemplates=[...catalog.faults,...catalog.degradations].filter(t=>!t.persistent);
    }catch{error.textContent='未能读取事件目录，请刷新页面后重试。'}
    if(signal.aborted)return;
  }
  const commands=hasCommands?mountLiveCommands(scene,signal,sendCommand,
    commandId=>json(path()+'/commands?command_id='+encodeURIComponent(commandId)),storageKey+'.command.'+id,{wheelOnly,independent:!whole,eventTemplates}):null;
  const noSession=()=>{status.textContent='当前浏览器未找到此模式的整星实时会话。';actions.replaceChildren()};
  const path=()=>'/interactive/sessions/'+encodeURIComponent(id);
  const telemetry=obj.object_id.startsWith('component.')?mountComponentTelemetry(signal,
    ()=>json(path()+'/component-telemetry')):null;
  if(telemetry)panel.append(telemetry.dialog);
  async function sendCommand(command_id,operation,target,parameters,execute_at_sim_time_s,immediate=false){
    const s=await json(path());
    return json(path()+'/commands',{command_id,session_id:id,session_revision:s.revision,operation,target,parameters,
      actor_id:'browser-operator',actor_role:operation==='session.event.inject'?'fault_operator':'operator',
      execute_at_sim_time_s:immediate?s.sim_time_s:execute_at_sim_time_s});
  }
  function updateStatus(){
    if(!snapshot)return;
    const time=whole?displayedTime:snapshot.sim_time_s;
    const heading=states[snapshot.state]||snapshot.state;
    const display=time==null?'等待遥测':whole?'画面时间 '+time.toFixed(2)+' s':time.toFixed(1)+' s';
    const text=heading+'　'+display+(activeFault?'　·　故障生效':'')+(degraded?'　·　退化生效':'');
    if(status.textContent!==text)status.textContent=text;
  }
  function observe(next){
    snapshot=next;syncScene?.(next);updateStatus();commands?.observe(next);
    if(archiveLink){
      archiveLink.hidden=next.archive_status!=='SEALED';
      archiveLink.href=studioArchiveHref(continuous,id);
    }else if(whole&&monitorOnly){
      const link=document.getElementById('liveArchive');
      if(link)link.href=studioArchiveHref(continuous,id);
    }
  }
  const button=(name,fn,container=actions)=>{
    const b=node('button',name);b.type='button';b.onclick=async()=>{
      if(busy)return;busy=true;clearTimeout(timer);actions.querySelectorAll('button').forEach(el=>el.disabled=true);
      error.textContent='';
      try{await fn()}catch(e){error.textContent=e.message}
      finally{busy=false;if(!signal.aborted)await refresh()}
    };container.append(b);
  };
  function sessionForm(sources){
    const t=continuous?60:duration.valueAsNumber;
    if(!Number.isInteger(t)||t<1||t>86400)throw Error('运行时长须为 1 至 86400 秒的整数');
    return buildForm({duration_s:t,sample_s:0.5,step_s:0.1,continuous},sources);
  }
  async function create(){
    const sources=reviewConfiguration?new Map():undefined;
    const form=sessionForm(sources),scenes=liveScenes(obj.object_id,form.parameters.values);
    const review=reviewConfiguration?await reviewConfiguration(form,sources):null;
    if(signal.aborted)return;
    const {duration_s:t,sample_s:sample,step_s:step}=form.simulation;
    const otherFields=scenes.filter(scene=>scene.kind!=='observation').flatMap(scene=>scene.fields);
    otherFields.push('label.fault_active','event.active_fault_ids','label.degradation_active','event.active_degradation_ids');
    if(whole||wheelOnly)otherFields.push('label.constraint_active','event.active_constraint_ids');
    if(adcsOnly)otherFields.push('label.fault_active');
    if(nativeFault||sampledFaults)otherFields.push('label.fault_active','event.active_fault_ids');
    if(whole||adcsOnly)otherFields.push('event.active_fault_ids','adcs.star_tracker.valid',
      ...[...'xyz'].map(axis=>'adcs.sensor.gyro_bias_rad_s_'+axis));
    const autoFields=form.parameters.values.adcs_auto_handover?[actuatorAutomaticField]:[];
    const configuredLimiters=Object.keys(form.parameters.values.pdu_branch_power_limits_w??{});
    const installedCommandFields=configuredLimiters.flatMap(branch=>[
      'eps.pdu.'+branch+'_limit_w','eps.pdu.'+branch+'_requested_power_w',
      'eps.pdu.'+branch+'_delivered_power_w','eps.pdu.'+branch+'_limited_power_w',
    ]);
    const storage=form.parameters.values;
    const partitionCount=storage.storage_partitions?.length??(
      ['storage_max_write_rate_bps','storage_max_read_rate_bps','storage_full_disk_policy']
        .some(key=>storage[key]!=null)?1:0);
    for(let i=1;i<=partitionCount;i++)installedCommandFields.push(...storagePermissionFields(i),...storageRangeFields(i));
    const queueCount=storage.storage_queue_routes?.length??0;
    if(queueCount){
      installedCommandFields.push('comm.data_queue.selection_available','comm.data_queue.requested_queue',
        'comm.data_queue.active_queue','comm.data_queue.scheduler_policy',queueRoutingOverrideField);
      for(let i=1;i<=queueCount;i++){
        const queue='comm.data_queue.stream_'+i+'.';
        installedCommandFields.push(queue+'queue_bits',queue+'downlinked_bits',...queueRoutingFields(i));
        if(form.parameters.values.rf_fec_delivery_enabled)installedCommandFields.push(queue+'waiting_ack_packets');
      }
    }
    if(whole){
      installedCommandFields.push(...pduRecoveryFields,...pduSheddingFields);
      const payloadValues=form.parameters.values;
      const sensorInstalled=Object.keys(payloadValues).some(key=>key.startsWith('payload_sensor_')&&
        ['boresight_b','target_direction_b','field_of_view_half_angle_deg','frame_rate_hz','bits_per_frame','integration_time_s']
          .includes(key.slice('payload_sensor_'.length))&&payloadValues[key]!=null);
      if(sensorInstalled||payloadValues.payload_warmup_s>0||payloadValues.payload_mode_transition_s>0||
        payloadValues.payload_observation_limit_s!=null)installedCommandFields.push(...payloadInstrumentFields);
      if(payloadValues.payload_sensor_frame_rate_hz>0)installedCommandFields.push(...payloadExposureFields,...payloadSequenceFields);

      installedCommandFields.push(...radiatorNodes.flatMap(node=>[...radiatorControlFields(node),'thermal.'+node+'_temp_k']));
      for(const [circuit] of heaterCircuits)for(const field of [
        'sensor_code','target_code','mode_code','heater_on','node_temp_k','setpoint_k',
        'hysteresis_k','max_power_w','power_w','delivered_heat_w',
      ])installedCommandFields.push(heaterLoopKey(circuit,field));
      if((form.parameters.values.power_sink_branch??'off')!=='off')installedCommandFields.push(...installedPowerLoadFields);
    }
    const batteryValues=form.parameters.values;
    if(whole&&(batteryValues.battery_max_charge_power_w!=null||batteryValues.battery_max_discharge_power_w!=null||
      (batteryValues.min_soc??0)!==0||(batteryValues.max_soc??1)!==1||
      (batteryValues.battery_charge_efficiency??1)!==1||(batteryValues.battery_discharge_efficiency??1)!==1)){
      installedCommandFields.push(...['terminal_power_w','rejected_charge_w','unserved_demand_w',
        'charge_limit_w','discharge_limit_w'].map(field=>'eps.battery.'+field));
    }
    if(form.parameters.values.spacecraft_antenna_mount_enabled)installedCommandFields.push(...antennaPointingFields);
    if(form.parameters.values.solar_tracking_enabled)installedCommandFields.push(
      'eps.solar_tracker.tracking','eps.solar_tracker.slew_rate_rad_s','eps.solar_tracker.sun_alignment_cos',
      ...[...'xyz'].map(axis=>'eps.solar_tracker.normal_b_'+axis),'eps.solar_array_power_w');
    if(form.parameters.values.propulsion_enabled){
      installedCommandFields.push(...tankFeedFields,'propulsion.burn_active','propulsion.burn_permitted',
        'propulsion.burn_command_on_time_s','propulsion.total_thrust_n','propulsion.fuel_mass_kg',
        'propulsion.propellant_used_kg');
      if(whole){
        const {maneuverOrbitFields}=await import('./propulsion-maneuver-view.js');
        installedCommandFields.push(...maneuverOrbitFields,...transferTelemetryFields);
      }
      for(let i=0;i<(form.parameters.values.propulsion_thruster_count??2);i++)
        installedCommandFields.push('propulsion.thruster_authorized_'+i,
          'propulsion.thruster_command_on_time_s_'+i,'propulsion.thrust_force_n_'+i);
    }
    if(whole){
      for(let i=0;i<(form.parameters.values.rw_configuration==='pyramid_4'?4:3);i++)
        otherFields.push('adcs.rw.effective_max_torque_nm_'+i,'adcs.control.applied_torque_nm_'+i,
          'adcs.rw.operating_speed_limit_rad_s_'+i,'adcs.rw.axial_momentum_nms_'+i,'adcs.rw.actual_applied_torque_nm_'+i);
    }
    if(whole){
      for(const sensor of Object.keys(liveSensorRouteLabels))for(const field of ['count','enabled_mask','used_mask','preferred'])
        otherFields.push('adcs.sensor_route.'+sensor+'.'+field);
      const counts={imu:'installed_imus',star:'installed_star_trackers',mag:'installed_magnetometers',css:'installed_sun_sensors'};
      for(const [kind,key] of Object.entries(counts)){
        const count=form.parameters.values[key]??1;
        for(let i=1;i<=count;i++)for(const field of ['period_s','last_output_s','reset_count','valid'])
          otherFields.push('adcs.sensor_timing.'+kind+'.'+i+'.'+field);
      }
      for(const [channel,[,,axes]] of Object.entries(liveSensorCalibrationChannels)){
        const kind=channel.startsWith('imu_')?'imu':channel;
        for(let i=1;i<=(form.parameters.values[counts[kind]]??1);i++){
          otherFields.push(...[...axes].map(axis=>calibrationPrefix(channel,i)+axis));
          if(channel!=='imu_accel') otherFields.push('adcs.sensor_timing.'+kind+'.'+i+'.sample_time_s');
        }
      }
      otherFields.push('adcs.fusion.source_mode', ...[...'xyz'].map(axis=>'adcs.sensor_route.mag.field_body_tesla_'+axis));
    }
    if(whole&&form.parameters.values.magnetic_unloading_installed)otherFields.push(
      'adcs.magnetic_unloading.enabled','adcs.magnetic_unloading.active','adcs.magnetic_unloading.momentum_norm_nms');
    if(whole&&(form.parameters.values.active_attitude_actuator==='magnetic_bars'||form.parameters.values.magnetic_unloading_installed)){
      for(const [i,axis] of [...'xyz'].entries())otherFields.push('adcs.magnetic_bars.drive_limit_am2_'+i,
        'adcs.magnetic_bars.dipole_am2_'+axis,'adcs.magnetic_bars.torque_nm_'+axis);
    }
    if(scenes.some(scene=>scene.kind==='actuators')){
      otherFields.push(...actuatorEventFields,...autoFields);
      for(let i=0;i<4;i++)otherFields.push('adcs.cmg.drive_limit_rad_s_'+i,'adcs.cmg.gimbal_rate_rad_s_'+i,
        'adcs.cmg.home_status_'+i);
    }
    const spatialFields=whole?[...wholeSolarFields,...wholeGroundLinkFields,orbitHeightField,
      wholeBranchTotal,...commandMonitorFields,...installedCommandFields,
      ...batteryHeatTerms.map(([key])=>key),
      'eps.pdu.comm_enabled','comm.command_permitted','comm.geometric_access','comm.link_budget.margin_ok',
      'comm.link_budget.margin_db','comm.link_budget.predicted_ebn0_db']:[];
    if(whole&&review)spatialFields.push('adcs.rw.actual_friction_torque_nm_0');
    if(whole){
      const stationCount=form.parameters.values.rf_station_network?.length??1;
      spatialFields.push(transmitterModeField,...transmitterStartupFields,...transmitterFrequencyFields,
        ...transmitterPowerFields,...linkThresholdFields);
      for(let station=1;station<=stationCount;station++)spatialFields.push(...stationReceptionFields(station));
    }
    if(whole&&groundZ)spatialFields.push(groundStationHeightField);
    if(wheelOnly){
      otherFields.push('adcs.reaction_wheel.num_wheels','label.fault_active','event.active_fault_ids');
      for(let i=0;i<(form.parameters.values.num_wheels??1);i++)otherFields.push(
        'adcs.reaction_wheel.command_torque_nm_'+i,'adcs.reaction_wheel.applied_torque_nm_'+i);
    }
    const fields=[...new Set([...otherFields,...spatialFields])];
    const stream_id='scene.'+obj.object_id;
    if(!fields.length)throw Error('此对象缺少可观测的实时遥测量');
    const sid='studio-'+randomWorkbenchId();
    const streams=[{stream_id,fields,sample_s:sample}];
    // A missing storage counter must not invalidate the other views' frames.
    if(whole)streams.push({stream_id:stream_id+'.observation',fields:[...new Set([...wholeObservationFields,...attitudeQuaternion,...commandMonitorFields,...installedCommandFields.filter(field=>field!=='transfer.reference_m'),...autoFields,'label.fault_active','event.active_fault_ids','label.degradation_active','event.active_degradation_ids','label.constraint_active','event.active_constraint_ids'])],sample_s:sample});
    const reviewedTask=Object.values(review?.spec.events??{}).some(entries=>entries?.length)?review.spec:{};
    const task_spec={...reviewedTask,parameters:form.parameters,
      simulation:{...reviewedTask.simulation,duration_s:t,sample_s:sample,solver:{step_s:step}},
      outputs:{...reviewedTask.outputs,telemetry_streams:[...streams,...(form.outputs?.telemetry_streams ?? [])]}};
    await json('/interactive/sessions',{session_id:sid,capability_id:obj.execution_capability_id,
      ...(review?{configuration_preview:review.rows}:{}),
      continuous,quantum_s:0.5,rate:1,paced:true,max_sim_time_s:Math.min(t,86400),task_spec});
    sceneRequest?.abort();syncScene=null;displayedTime=null;
    id=sid;sessionStorage.setItem(storageKey,id);
    if(openMonitor&&!signal.aborted)openMonitor();
  }
  async function control(action){
    const next=await json(path()+'/control',{action});
    if(!signal.aborted)observe(next);
  }
  function modeControls(){
    const command=node('section','');command.className='live-mode-command';
    const select=node('select','');select.setAttribute('aria-label','切换整星任务模式');
    liveMissionModeKeys.forEach((key,index)=>select.add(new Option(liveMissionModes[index],key)));
    command.append(select);actions.append(command);
    button('发送模式指令',async()=>{
      const ack=await sendCommand('tc-'+randomWorkbenchId(),'session.mode.set','whole_spacecraft',{mode:select.value});
      if(!['QUEUED','ACKED'].includes(ack.state))throw Error('切换指令：'+ack.reason_code);
      error.textContent='指令已提交，可在「任务模式与执行状态」查看生效结果。';
    },command);
  }
  function newButton(){
    if(checkConfiguration){
      button('检查配置',()=>checkConfiguration(sessionForm,signal,continuous));
      actions.lastElementChild.classList.add('live-check-configuration');
    }
    button('创建会话',create);
    if(checkConfiguration)actions.lastElementChild.classList.add('live-create-session');
  }
  async function refresh(){
    clearTimeout(timer);
    if(signal.aborted)return;
    if(!id){if(monitorOnly)noSession();else{actions.replaceChildren();newButton()}return}
    try{
      const s=await json(path());
      if(signal.aborted||busy)return;
      const active=['READY','RUNNING','PAUSED','STOPPING'].includes(s.state);
      observe(s);
      await commands?.poll();
      if(signal.aborted)return;
      duration.disabled=active;
      if(openMonitor){
        status.textContent=active?'已有实时会话':'上次实时会话已结束';
        actions.replaceChildren();button('打开实时监控',openMonitor);
        if(!active)newButton();
        return;
      }
      // Preserve keyboard focus and clicks across successive clock updates.
      if(actions.dataset.state!==s.state || actions.querySelector('button:disabled')){
        actions.dataset.state=s.state;actions.replaceChildren();
        for(const [from,name,action] of [['READY','启动','start'],['RUNNING','暂停','pause'],['PAUSED','继续','resume'],['PAUSED','单步','step']]){
          if(s.state===from)button(name,()=>control(action));
        }
        if(['RUNNING','PAUSED'].includes(s.state))button('结束会话',()=>control('stop'));
        if((whole||hasCommands)&&['READY','RUNNING','PAUSED'].includes(s.state)){
          if(commands){
            commands.openButton.disabled=false;
            if(whole||wheelOnly)actions.append(commands.openButton);
            if(s.state!=='READY')actions.append(commands.injectButton);
          }
          else modeControls();
        }
        if(telemetry)button('查询遥测',()=>telemetry.open());
        if(!active&&!monitorOnly)newButton();
      }
      if(sceneId!==id){
        sceneRequest?.abort();sceneRequest=new AbortController();
        sceneId=id;scene.replaceChildren();
        syncScene=mountLiveObject(scene,obj,sceneRequest.signal,id,s,time=>{
          if(whole){displayedTime=time;updateStatus()}
        },monitorOnly&&whole,frame=>{
          activeFault=Boolean(frame.values?.['label.fault_active']);degraded=Boolean(frame.values?.['label.degradation_active']);updateStatus();commands?.publishFrame(frame);
        },(t,sequence,ids,gap)=>commands?.publishFaultFrame(t,sequence,ids,gap),
        commands?operation=>commands.openOperation(operation):null);
      }
      if(active||(archiveLink&&['NOT_READY','SEALING'].includes(s.archive_status)))timer=setTimeout(refresh,650);
    }catch(e){
      if(signal.aborted)return;error.textContent=e.message;actions.replaceChildren();
      button('重新连接',async()=>{});if(!monitorOnly)button('新建会话',create);
    }
  }
  signal.addEventListener('abort',()=>{clearTimeout(timer);sceneRequest?.abort()},{once:true});
  await refresh();
}
