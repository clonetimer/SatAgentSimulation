'use strict';
function randomWorkbenchId(){
  if(typeof crypto.randomUUID==='function')return crypto.randomUUID();
  // Plain HTTP on the local network still exposes cryptographic random bytes.
  const bytes=crypto.getRandomValues(new Uint8Array(16));
  bytes[6]=(bytes[6]&15)|64;
  bytes[8]=(bytes[8]&63)|128;
  const hex=Array.from(bytes,value=>value.toString(16).padStart(2,'0')).join('');
  return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join('-');
}

function studioArchiveHref(continuous,sessionId){
  if(!document.documentElement.hasAttribute('data-lite-workbench'))
    return continuous?'/#view=continuous':'/#view=interactive';
  return '/assets/lite-archive.html'+(sessionId?'?session='+encodeURIComponent(sessionId):'');
}
function renderPlannedFaults(faults,continuous=false){
  if(!faults?.length)return null;
  const section=document.createElement('section'),heading=document.createElement('h3'),list=document.createElement('ul');
  const kinds={fault:'故障',degradation:'退化',constraint:'运行约束'};
  const onlyFaults=faults.every(event=>(event.kind??event.event_type??'fault')==='fault');
  heading.textContent=onlyFaults?'本次故障事件':'本次事件';
  for(const {label,effect,readings=[],start_s,end_s,command_id,kind,event_type} of faults){
    const item=document.createElement('li');
    const prefix=onlyFaults?'':(kinds[kind??event_type]??'故障')+' · ';
    item.textContent=[(command_id?'运行中注入 · ':'')+prefix+(label||effect),...readings,start_s+' s 起，'+
      (end_s==null?(continuous?'持续至会话结束':'持续至仿真结束'):end_s+' s 结束')].join(' · ');
    list.append(item);
  }
  section.append(heading,list);
  return section;
}
const previewSubsystemNames={
  adcs:'姿态控制分系统',eps:'电源分系统',propulsion:'推进分系统',
  thermal:'热控分系统',payload:'载荷分系统',comm_data:'通信与数据管理分系统'
};
const previewDevices=[
  ['reaction_wheel','反作用轮',/^rw_/],
  ['cmg','控制力矩陀螺',/^cmg_/],
  ['imu','惯性测量单元',/^(imu_|gyro_base_noise_)/],
  ['star_tracker','星敏感器',/^star_tracker_/],
  ['sun_sensor','太阳敏感器',/^sun_sensor_/],
  ['magnetometer','磁强计',/^magnetometer_/],
  ['mtb','磁力矩器',/^magnetic_bar_/],
  ['thruster','推力器',/^propulsion_(?:thruster_\d+_|valve_|thrust_|isp_s$)/],
  ['fuel_tank','燃料贮箱',/^(tank_|propulsion_tank_|propulsion_initial_propellant_|initial_propellant_)/],
  ['battery','蓄电池',/^(battery_(?!heater_)|(?:min|max|initial)_soc$)/],
  ['solar_panel','太阳电池阵',/^solar_/],
  ['pdu','配电单元',/^(pdu_|(?:adcs|comm|payload|heater)_min_soc$)/],
  ['power_sink','功率负载',/^power_sink_/],
  ['heater','加热器',/^(battery_heater_|heater_(?!min_soc$))/],
  ['radiator','散热器',/^(payload_)?radiator_/],
  ['thermal_node','热节点',/^(bus_thermal_capacity_|payload_(thermal_|surface_area_|specific_heat_))/],
  ['payload_sensor','载荷传感器',/^payload_sensor_/],
  ['payload','载荷仪器',/^payload_(warmup_|mode_transition_|observation_limit_|standby_power_|max_pointing_error_|data_rate_)/],
  ['antenna','天线',/^(spacecraft_antenna_|rf_(antenna_|peak_gain_|half_power_beamwidth_|max_pointing_loss_))/],
  ['ground_station','地面站',/^rf_(station_|ground_|min_elevation_|max_range_)/],
  ['transmitter','发射机',/^rf_(modcod_|transmitter_|max_tx_power_|max_rate_|gain_db$|efficiency$|standby_power_|input_power_|available_power_)/],
  ['link_budget','星地通信链路预算',/^rf_(freq_|raw_rate_|rx_gain_|misc_loss_|noise_temp_|downlink_eff$|required_)/],
  ['data_queue','数据队列',/^storage_queue_/],
  ['onboard_storage','星上存储',/^(storage_|initial_storage_)/],
];
const previewSubsystemRules=[
  ['adcs',/^(adcs_|attitude_sensor_|active_attitude_|controller_|fusion_|reference_mrp_|navigation_|magnetic_unloading_|installed_(?:imus|star_trackers|sun_sensors|magnetometers)$)/],
  ['eps',/^(eps_|bus_power_|min_operational_soc$)/],
  ['thermal',/^(thermal_|initial_.*temp_|(?:comm|propulsion)_(?:thermal_|specific_heat_|radiating_area_|emissivity|absorptivity|min_temp_|max_temp_|structure_conductance_))/],
  ['propulsion',/^(propulsion_|burn_|pulse_schedule$)/],
  ['comm_data',/^(comm_|downlink_|link_|rf_)/],
  ['payload',/^payload_/],
];
function configurationParameterGroup(row,scope){
  const component=scope?.match(/^component\.([^.]+)/)?.[1];
  const subsystem=scope?.match(/^subsystem\.([^.]+)/)?.[1].replace(/_unified_native$/,'');
  const key=row.key.replace(/^second_/,'');
  if(component){
    const title=previewDevices.find(([id])=>id===component)?.[1]??row.device??'单机通用参数';
    return ['单机',title];
  }
  if(row.level==='总体'||(scope?.startsWith('whole_spacecraft')&&/^(initial_body_rate_|simulation_seed$)/.test(row.key)))
    return ['总体','整星'];
  const device=previewDevices.find(([,title])=>title===row.device)??previewDevices.find(([, ,pattern])=>pattern.test(key));
  if(device||row.device)return ['单机',device?.[1]??row.device];
  const owner=subsystem??previewSubsystemRules.find(([,pattern])=>pattern.test(key))?.[0];
  if(!owner&&row.level==='单机')return ['单机','单机通用参数'];
  return ['分系统',previewSubsystemNames[owner]??'分系统通用参数'];
}
function renderConfigurationRows(rows,heading,assembly,scope){
  const make=(tag,text='')=>Object.assign(document.createElement(tag),{textContent:text});
  const sourceLabels={default:'默认值',inherited:'沿用单机值',override:'整星覆盖值',
    mixed:'沿用单机值及整星覆盖值',linked:'配置联动值'};
  const compare=new Intl.Collator('zh-CN-u-co-pinyin',{numeric:true}).compare;
  function list(entries){
    const grid=make('dl');grid.className='configuration-preview-rows';
    for(const {name,display,source,device} of entries){
      const row=make('div'),reading=make('dd');
      const origin=make('small',sourceLabels[source]+(device?' · '+device:''));
      origin.dataset.source=source;
      reading.append(make('span',display),origin);row.append(make('dt',name),reading);grid.append(row);
    }
    return grid;
  }
  const preview=make('section');preview.className='configuration-preview';
  preview.append(make('h3',heading));
  function appendRows(section,entries){
    const sorted=[...entries].sort((a,b)=>compare(a.name,b.name));
    const priority={override:0,mixed:0,inherited:1,linked:2};
    const modified=sorted.filter(row=>row.source!=='default').sort((a,b)=>priority[a.source]-priority[b.source]);
    const defaults=sorted.filter(row=>row.source==='default');
    if(modified.length)section.append(list(modified));
    if(defaults.length){
      const detail=make('details');
      detail.append(make('summary','默认值（'+defaults.length+' 项）'),list(defaults));section.append(detail);
    }
  }
  const groups=new Map([['总体',new Map()],['分系统',new Map()],['单机',new Map()]]);
  for(const row of rows){
    const [level,title]=configurationParameterGroup(row,scope),group=groups.get(level);
    if(!group.has(title))group.set(title,[]);
    group.get(title).push(row);
  }
  const units=groups.get('单机');
  if(assembly?.childElementCount&&!units.has('反作用轮'))units.set('反作用轮',[]);
  for(const [level,title] of [['总体','整星'],['分系统','分系统'],['单机','单机']]){
    const group=groups.get(level);
    if(!group.size)continue;
    const count=[...group.values()].reduce((sum,entries)=>sum+entries.length,0);
    const section=make('details');section.dataset.configurationLevel=level;
    section.append(make('summary',title+'（'+count+' 项）'));
    if(level==='总体')appendRows(section,group.get('整星'));
    else for(const name of [...group.keys()].sort(compare)){
      const entries=group.get(name),detail=make('details');
      detail.className='configuration-preview-group';
      detail.append(make('summary',name+'（'+entries.length+' 项）'));
      appendRows(detail,entries);
      if(name==='反作用轮'&&assembly?.childElementCount){
        const geometry=make('details');geometry.append(make('summary','反作用轮安装几何'),assembly);detail.append(geometry);
      }
      section.append(detail);
    }
    preview.append(section);
  }
  return preview;
}
const attitudeQuaternion = [0,1,2,3].map(i=>'attitude.truth.quaternion_BN_q'+i);
const wholeSolarFields=['orbit.eclipse_factor','eps.solar_array_power_w'];
const wholePowerFields=[...wholeSolarFields,'eps.net_power_w','eps.battery_soc','eps.battery_energy_j','eps.battery_capacity_j'];
const wholeBranchTotal='eps.branch.total_power_w';
const wholePowerBranches=[['bus','平台'],['adcs','姿控'],['payload','载荷'],['comm','数传'],['heater','加热器']]
  .map(([key,label])=>['eps.branch.'+key+'_power_w',label]);
const wholeGroundLinkFields=['comm.radio.selected_station','comm.active',
  'comm.radio.selected_station_position_m_x','comm.radio.selected_station_position_m_y'];
const orbitHeightField='orbit.position_m_z';
const groundStationHeightField='comm.radio.selected_station_position_m_z';
const wholeDownlinkFields=['comm.active','comm.downlink_rate_bps','data.storage_bits',
  'data.storage_capacity_bits','comm.cumulative_delivered_bits'];
const wholeObservationFields=['payload.active','payload.generated_bps','data.storage_bits',
  'data.storage_capacity_bits','data.cumulative_admitted_bits'];
const wholeMissionFields=['mission.mode_code','mission.payload_requested','payload.active',
  'mission.downlink_requested','comm.downlink_rate_bps','label.power_safe_mode_engaged'];
const actuatorFields=['adcs.actuator.primary_code','adcs.rw.body_motor_torque_norm_nm',
  'adcs.cmg.body_torque_norm_nm','adcs.pointing_error_deg'];
const actuatorEventFields=['adcs.actuator.switch_reason_code','adcs.actuator.switch_time_s'];
const actuatorAutomaticField='adcs.actuator.automatic_enabled';
const cmgInstallField='adcs.cmg.gimbal_angle_rad_0';
const actuatorNames={1:'反作用轮组',2:'CMG 组',3:'磁力矩器'};
const actuatorTorque=value=>Number.isFinite(value)?Number(value.toPrecision(4))+' N·m':'—';
function actuatorSwitchLabel(values){
  const [reason,time]=actuatorEventFields.map(key=>values?.[key]);
  if(reason===0)return '本次运行尚未切换';
  const label={1:'遥控指定主用组',2:'指向误差达到 CMG 接管门限',3:'指向误差进入反作用轮回切门限'}[reason];
  return label&&Number.isFinite(time)?`上次切换 · ${time.toFixed(2)} s · ${label}`:'';
}
const wholeThermalFields=['thermal.battery_temp_c','thermal.heater.heater_on','thermal.heater.delivered_heat_w',
  'thermal.electronics_radiator_rejected_w','thermal.payload_radiator_rejected_w'];
const batteryHeatTerms=[
  ['thermal.battery.heater_heat_w','实际加热'],
  ['thermal.battery.conduction_net_w','净导热'],
  ['thermal.battery.radiation_net_w','净长波辐射'],
  ['thermal.battery.other_heat_w','短波吸热及其他'],
  ['thermal.battery.net_heat_w','净热流'],
];
const batteryHeatUnit=value=>(value>0?'+':'')+value.toFixed(2)+' W';
function liveScenes(objectId,params={}){
  const whole=objectId==='whole_spacecraft', adcs=objectId==='subsystem.adcs', scenes=[];
  const add=(name,kind,fields,unit='',group='')=>scenes.push({name,kind,fields,unit,group});
  if(whole){
    const position=['orbit.position_m_x','orbit.position_m_y'];
    add('轨道与三轴姿态','orbit',[...position,...attitudeQuaternion]);
    add('三轴姿态','spacecraft-attitude',attitudeQuaternion);
    add('轨道位置','orbit-position',position);
  }
  if(adcs)add('星体三轴姿态','attitude',attitudeQuaternion);
  if(whole||adcs){
    const group='姿态控制';
    if(params.active_attitude_actuator==='cmg_pyramid'||params.adcs_actuator_installation==='wheels_and_cmg'){
      add('执行机构切换','actuators',[...actuatorFields,cmgInstallField],'',group);
      add('CMG 组 · 星体力矩','vector',[...'xyz'].map(a=>'adcs.cmg.body_torque_nm_'+a),'N·m',group);
      for(let i=0;i<4;i++)add('CMG '+(i+1)+' · 框架角','gimbal',['adcs.cmg.gimbal_angle_rad_'+i],'rad',group);
    }
    add('指向误差','angle',['adcs.pointing_error_deg'],'°',group);
    for(let i=0;i<(params.rw_configuration==='pyramid_4'?4:3);i++)
      add('反作用轮 '+(i+1),'wheel',['adcs.rw.speed_rad_s_'+i],'rad/s',group);
    for(const [name,prefix,unit] of [['IMU · 本体系角速度','adcs.sensor.gyro_measured_body_rad_s_','rad/s'],['磁强计 · 本体系磁场','adcs.magnetometer.measured_body_tesla_','T'],['太阳敏感器 · 本体系太阳方向','adcs.sun_sensor.direction_b_','1']]){
      const fields=[...'xyz'].map(a=>prefix+a);
      if(prefix.includes('gyro_measured'))fields.push('adcs.sensor.imu_sample_valid');
      if(prefix.includes('sun_sensor'))fields.push('adcs.sun_sensor.valid');
      add(name,'vector',fields,unit,group);
    }
    add('星敏感器 · 测量姿态','attitude',[0,1,2,3].map(i=>'adcs.star_tracker.q'+i).concat('adcs.star_tracker.valid'),'',group);
  }
  if(whole||objectId==='subsystem.eps'){
    if(whole&&!params.legacyPower)add('发电、负载与蓄电池','power',wholePowerFields,'','电源');
    else{
      add('蓄电池 · 荷电状态','battery',['eps.battery_soc'],'%', '电源');
      if(whole)add('光照与发电','solar',wholeSolarFields,'','电源');
      else add('太阳电池阵 · 输出功率','trend',['eps.solar_power_w'],'W','电源');
      add('电源母线 · 净功率','trend',['eps.net_power_w'],'W','电源');
    }
    add('配电单元 · 载荷支路','trend',[whole?'eps.loads.payload_power_w':'eps.payload_load_enabled_w'],'W','电源');
  }
  if(whole||objectId==='subsystem.comm_data'){
    if(whole)add('下传与星上存储','downlink',wholeDownlinkFields,'','通信与数据管理');
    add('星上存储 · 已用容量','storage',whole?['data.storage_bits','data.storage_capacity_bits']:['comm_data.storage_level_bits','comm_data.storage_capacity_bits'],'bit','通信与数据管理');
    add('数传 · '+(whole?'下行速率':'下行读出速率（读出为负）'),'trend',
      [whole?'comm.downlink_rate_bps':'comm_data.transmitter_storage_node_baud_bps'],'bit/s','通信与数据管理');
  }
  if(whole){
    add('载荷观测与写入','observation',wholeObservationFields,'','载荷');
    add('任务模式与执行状态','mission',wholeMissionFields,'','任务管理');
    if(!params.legacyThermal)add('蓄电池控温与散热','thermal',wholeThermalFields,'','热控');
    else{
      add('热节点 · 蓄电池温度','trend',[wholeThermalFields[0]],'°C','热控');
      add('加热器 · 功率','trend',['eps.loads.heater_power_w'],'W','热控');
      add('散热器 · 蓄电池排热功率','trend',['thermal.battery_radiator_rejected_w'],'W','热控');
    }
    for(const [name,field,unit,group] of [
      ['载荷 · 数据生成率','payload.generated_bps','bit/s','载荷'],['载荷 · 累计生成数据','payload.generated_data_bits','bit','载荷'],
      ['推进 · 模型启用状态','propulsion.enabled','','推进']
    ])add(name,field==='propulsion.enabled'?'switch':'trend',[field],unit,group);
    if(params.propulsion_enabled||params.enable_propulsion){
      add('推进与变轨','maneuver',['propulsion.enabled','propulsion.total_thrust_n'],'','推进');
      add('贮箱 · 剩余推进剂','trend',['propulsion.fuel_mass_kg'],'kg','推进');
      add('推力器组 · 总推力','trend',['propulsion.total_thrust_n'],'N','推进');
    }
  }
  if(objectId==='subsystem.propulsion'){
    add('推力器组 · 星体系合力','vector',[...'xyz'].map(a=>'propulsion.net_force_b_'+a+'_n'),'N');
    add('推力器组 · 星体系合力矩','vector',[...'xyz'].map(a=>'propulsion.net_torque_b_'+a+'_nm'),'N·m');
    add('推力器 1 · 推力','trend',['propulsion.thrust_force_n'],'N');
    add('贮箱 · 剩余推进剂','trend',['propulsion.fuel_mass_kg'],'kg');
  }
  if(objectId==='subsystem.thermal'){
    add('星体温度','trend',['thermal.node.bus_temp_c'],'°C');
    add('蓄电池温度','trend',['thermal.node.battery_temp_c'],'°C');
    add('散热器排热','trend',['thermal.radiator.heat_reject_w'],'W');
  }
  if(objectId==='subsystem.payload'){
    add('载荷 · 数据生成率','trend',['payload.source_native.generated_bps'],'bit/s');
    add('载荷 · 累计生成数据','trend',['payload.source_native.cumulative_data_bits'],'bit');
    add('载荷 · 实际功耗','trend',['payload.source_native.power_w'],'W');
  }
  if(objectId==='component.reaction_wheel')add('反作用轮 · 相对转角','wheel',['adcs.reaction_wheel.speed_rad_s_0'],'rad/s');
  const deviceScenes={
    battery:[['荷电状态','battery','eps.battery.soc','%']],
    fuel_tank:[['推进剂质量','trend','propulsion.fuel_tank.propellant_mass_kg','kg'],['贮箱压力','trend','propulsion.fuel_tank.pressure_pa','Pa']],
    payload_sensor:[['观测质量','trend','payload.sensor.quality_score','1'],['累计生成数据','trend','payload.sensor.cumulative_generated_bits','bit']],
    radiator:[['排热功率','trend','thermal.radiator.rejected_heat_w','W']],
    thermal_node:[['节点温度','trend','thermal.node.temp_c','°C']],
    thruster:[['实际推力','trend','propulsion.thruster.actual_thrust_n','N'],
      ['累计冲量','trend','propulsion.thruster.cumulative_impulse_ns','N·s'],['累计工作时间','trend','propulsion.thruster.on_time_s','s']],
    solar_panel:[['输出功率','trend','eps.solar.array_power_w','W']],
    antenna:[['离轴角','angle','comm.antenna.off_boresight_deg','°'],['天线增益','trend','comm.antenna.gain_dbi','dBi']],
    cmg:[['框架转角','gimbal','adcs.cmg.gimbal_angle_rad','rad'],['飞轮转速','wheel','adcs.cmg.wheel_speed_rad_s','rad/s']],
    ground_station:[['卫星仰角','elevation','ground_station.elevation_deg','°'],['星地斜距','trend','ground_station.slant_range_m','m']],
    heater:[['加热功率','trend','thermal.heater.power_w','W']],
    link_budget:[['链路误码率','trend','comm.link_budget.ber','1']],
    payload:[['累计生成数据','trend','payload.instrument.cumulative_data_bits','bit'],['载荷功耗','trend','payload.instrument.power_w','W']],
    pdu:[['实际配电功率','trend','eps.pdu.delivered_power_w','W']],
    power_sink:[['负载需求功率','trend','eps.power_sink.demand_w','W']],
    transmitter:[['发射功率','trend','comm.transmitter.tx_power_w','W'],['有效传输速率','trend','comm.transmitter.effective_rate_bps','bit/s']]
  };
  for(const [name,kind,field,unit] of deviceScenes[objectId.replace('component.','')]||[])add(name,kind,[field],unit);
  const vector=(name,fields,unit)=>add(name,'vector',fields,unit);
  if(objectId==='component.imu'){
    vector('角速度',[...'xyz'].map(a=>'adcs.imu.gyro_'+a+'_rad_s'),'rad/s');
    vector('加速度',[...'xyz'].map(a=>'adcs.imu.accel_'+a+'_m_s2'),'m/s²');
  }
  if(objectId==='component.magnetometer')vector('测量磁场',[...'xyz'].map(a=>'adcs.magnetometer.field_'+a+'_t'),'T');
  if(objectId==='component.mtb')vector('输出磁矩',[0,1,2].map(i=>'adcs.mtb.actual_dipole_am2_'+i),'A·m²');
  if(objectId==='component.solar_panel')vector('面板法向',[...'xyz'].map(a=>'eps.solar.normal_b_'+a),'1');
  if(objectId==='component.star_tracker')add('测量姿态','mrp',[...'xyz'].map(a=>'adcs.star_tracker.sigma_'+a).concat('adcs.star_tracker.valid'));
  if(objectId==='component.onboard_storage')add('已用存储容量','storage',['comm.storage.stored_bits','comm.storage.effective_capacity_bits'],'bit');
  if(objectId==='component.data_queue')add('队列占用','storage',['comm.data_queue.queue_bits','comm.data_queue.effective_capacity_bits'],'bit');
  if(objectId==='component.sun_sensor'){
    add('太阳方向','vector',[...'xyz'].map(a=>'adcs.sun_sensor.direction_'+a).concat('adcs.sun_sensor.valid'),'1');
    add('测量光强','trend',['adcs.sun_sensor.intensity'],'1');
  }
  return scenes;
}

// Scalar-first Basilisk Euler parameters. Rotate body geometry into inertial coordinates.
function bodyToInertial([s,x,y,z],[a,b,c]){
  const u=2*(y*c-z*b),v=2*(z*a-x*c),w=2*(x*b-y*a);
  return [a+s*u+y*w-z*v,b+s*v+z*u-x*w,c+s*w+x*v-y*u];
}
function drawSpacecraftAttitude(ctx,values,cx,cy,illumination=1){
  const norm=Math.hypot(...values);
  if(Math.abs(norm-1)>0.01)return false;
  const q=values.map(v=>v/norm);
  const project=point=>{
    const [x,y,z]=bodyToInertial(q,point);
    return [cx+43*(x-y)*0.866,cy+43*((x+y)*0.37-z*0.85),x+y+z*0.87];
  };
  const faces=[];
  function box(x,y,z,dx,dy,dz,colors){
    const verts=Array.from({length:8},(_,i)=>project([x+(i&1?dx:0),y+(i&2?dy:0),z+(i&4?dz:0)]));
    [[0,1,3,2],[4,5,7,6],[0,4,5,1],[2,6,7,3],[0,2,6,4],[1,3,7,5]].forEach((ids,i)=>{
      const pts=ids.map(j=>verts[j]);faces.push({pts,color:colors[i%colors.length],depth:pts.reduce((n,p)=>n+p[2],0)/4});
    });
  }
  const shade=(colors)=>colors.map(color=>{
    const rgb=[1,3,5].map(index=>parseInt(color.slice(index,index+2),16));
    return 'rgb('+rgb.map((value,index)=>Math.round([16,27,38][index]+(value-[16,27,38][index])*(.35+.65*illumination))).join(',')+')';
  });
  box(-.57,-.5,-.48,1.14,1,.96,shade(['#ad925c','#f0c979','#d7b06d']));
  const arrayColors=shade(['#346faa','#467dad','#24486d']);
  for(const side of [-1,1])for(let i=0;i<4;i++)box(side<0?-1.02-i*.46:.58+i*.46,-.46,-.02,.44,.92,.055,arrayColors);
  for(const f of faces.sort((a,b)=>a.depth-b.depth)){
    ctx.beginPath();f.pts.forEach(([x,y],i)=>i?ctx.lineTo(x,y):ctx.moveTo(x,y));ctx.closePath();ctx.fillStyle=f.color;ctx.fill();ctx.strokeStyle='#152f42';ctx.lineWidth=1;ctx.stroke();
  }
  for(const [i,col] of ['#ff9d7a','#93ddba','#8dbdf7'].entries()){
    const axis=[0,0,0];axis[i]=1.65;const [x,y]=project(axis);
    ctx.strokeStyle=ctx.fillStyle=col;ctx.beginPath();ctx.moveTo(cx,cy);ctx.lineTo(x,y);ctx.stroke();ctx.fillText('XYZ'[i],x+3,y-3);
  }
  return true;
}
function drawRecentOrbitTrack(ctx,samples){
  const centerX=223,centerY=121;
  ctx.strokeStyle='#365b70';ctx.strokeRect(141,46,165,145);
  ctx.fillStyle='#cfe1e9';ctx.fillText('近 30 s 轨迹（放大）',151,67);
  if(!samples.length)return;
  const xs=samples.map(([,x])=>x),ys=samples.map(([, ,y])=>y);
  const midX=(Math.min(...xs)+Math.max(...xs))/2,midY=(Math.min(...ys)+Math.max(...ys))/2;
  const scale=1/Math.max((Math.max(...xs)-Math.min(...xs))/92,(Math.max(...ys)-Math.min(...ys))/52,1);
  const points=samples.map(([,x,y])=>[centerX+(x-midX)*scale,centerY-(y-midY)*scale]);
  ctx.strokeStyle='#69cfc0';
  ctx.beginPath();
  points.forEach(([x,y],index)=>index===0?ctx.moveTo(x,y):ctx.lineTo(x,y));
  ctx.stroke();
  ctx.fillStyle='#69cfc0';
  for(const [x,y] of points){ctx.beginPath();ctx.arc(x,y,2,0,2*Math.PI);ctx.fill()}
  const [x,y]=points.at(-1);
  ctx.fillStyle='#ffd182';ctx.beginPath();ctx.arc(x,y,3.5,0,2*Math.PI);ctx.fill();
  const previous=points.slice(0,-1).findLast(([px,py])=>Math.hypot(x-px,y-py)>1e-6);
  if(!previous)return;
  const length=Math.hypot(x-previous[0],y-previous[1]);
  const dx=(x-previous[0])/length,dy=(y-previous[1])/length;
  const tipX=x+22*dx,tipY=y+22*dy;
  ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(tipX,tipY);
  ctx.moveTo(tipX-7*dx+4*dy,tipY-7*dy-4*dx);
  ctx.lineTo(tipX,tipY);ctx.lineTo(tipX-7*dx-4*dy,tipY-7*dy+4*dx);
  ctx.strokeStyle='#ffd182';ctx.stroke();
}

function renderLiveScene(ctx,scene,v,history,phase,illumination,groundLink){
  if(typeof renderLiveDeviceModel==='function'&&renderLiveDeviceModel(ctx,scene,v,phase)){
    return scene.kind==='wheel'?'轮速积分 · 相对转角':scene.name;
  }
  const transform=ctx.getTransform();
  const width=ctx.canvas.width/transform.a,height=ctx.canvas.height/transform.d;
  ctx.fillStyle='#0d2030';ctx.fillRect(0,0,width,height);ctx.font='15px sans-serif';ctx.lineWidth=2;
  const text=(str,x,y)=>{ctx.fillStyle='#cfe1e9';ctx.fillText(str,x,y)};
  const line=(x,y,a,b,color)=>{ctx.strokeStyle=color;ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(a,b);ctx.stroke()};
  const fmt=n=>Number(n.toPrecision(5)).toString();
  if(scene.kind==='orbit-position'){
    const cx=70,cy=118;
    const scale=47/Math.max(6378137,Math.hypot(v[0],v[1]));
    ctx.beginPath();ctx.arc(cx,cy,6378137*scale,0,2*Math.PI);ctx.fillStyle='#194965';ctx.fill();
    line(14,cy,127,cy,'#558297');line(cx,57,cx,177,'#558297');text('X',125,135);text('Y',cx+6,57);
    const x=cx+v[0]*scale,y=cy-v[1]*scale;
    if(groundLink?.station){
      const {active,position}=groundLink;
      const gx=cx+position[0]*scale,gy=cy-position[1]*scale;
      const color=active?'#78daca':'#bac7dd';
      ctx.setLineDash(active?[]:[3,2]);
      line(x,y,gx,gy,color);
      ctx.setLineDash([]);
      ctx.strokeStyle=color;ctx.strokeRect(gx-2,gy-2,4,4);
    }
    ctx.beginPath();ctx.arc(x,y,3,0,2*Math.PI);ctx.fillStyle='#ffd182';ctx.fill();
    drawRecentOrbitTrack(ctx,history);
    return;
  }
  if(scene.kind==='spacecraft-attitude'){
    return drawSpacecraftAttitude(ctx,v,width/2,height/2,illumination);
  }
  if(scene.kind==='mrp'){
    if(!v[3])return '星敏感器测量无效';
    const sigma=v.slice(0,3),s2=sigma.reduce((sum,n)=>sum+n*n,0);
    drawSpacecraftAttitude(ctx,[(1-s2)/(1+s2),...sigma.map(n=>2*n/(1+s2))],320,125);
    return scene.name;
  }
  if(scene.kind==='attitude'){
    if(v.length===5&&!v[4])return '星敏感器测量无效';
    return drawSpacecraftAttitude(ctx,v.slice(0,4),320,125)?scene.name:'姿态四元数无效';
  }
  text(scene.name,25,32);
  if(['wheel','angle','gimbal','elevation'].includes(scene.kind)){
    const a=scene.kind==='wheel'?phase:scene.kind==='gimbal'?v[0]:v[0]*Math.PI/180;
    ctx.beginPath();ctx.arc(210,132,77,0,2*Math.PI);ctx.strokeStyle='#91c4cf';ctx.stroke();
    if(scene.kind==='wheel'){
      ctx.fillStyle='#766441';ctx.fill();ctx.beginPath();ctx.arc(210,132,57,0,2*Math.PI);ctx.fillStyle='#152a39';ctx.fill();
      for(let i=0;i<6;i++){
        const theta=a+i*Math.PI/3;
        line(210+20*Math.sin(theta),132-20*Math.cos(theta),210+65*Math.sin(theta),132-65*Math.cos(theta),'#bda97a');
      }
      ctx.beginPath();ctx.arc(210,132,15,0,2*Math.PI);ctx.fillStyle='#a3b6bc';ctx.fill();
    }
    if(scene.kind==='gimbal'){
      ctx.strokeStyle='#d4ad70';ctx.lineWidth=6;ctx.beginPath();ctx.ellipse(210,132,56,24,-a,0,2*Math.PI);ctx.stroke();
      line(210-65*Math.cos(a),132+65*Math.sin(a),210+65*Math.cos(a),132-65*Math.sin(a),'#91c4cf');
    }else if(scene.kind==='elevation'){
      line(119,132,301,132,'#647f8d');text('地平线',255,155);
      line(210,132,210+72*Math.cos(a),132-72*Math.sin(a),'#ffc570');
    }else{
      line(210,132,210,56,'#647f8d');line(210,132,210+72*Math.sin(a),132-72*Math.cos(a),'#ffc570');
    }
  }else if(scene.kind==='vector'){
    if(v.length===4&&!v[3])return '测量无效';
    v=v.slice(0,3);
    const max=Math.max(...v.map(Math.abs),1e-20);
    v.forEach((n,i)=>{const y=78+i*46;text('XYZ'[i],42,y+5);line(155,y,155+86*n/max,y,['#ff9d7a','#93ddba','#8dbdf7'][i]);text(fmt(n)+' '+scene.unit,283,y+5)});
    const origin=[505,130],project=([x,y,z])=>[origin[0]+58*(x-.55*y),origin[1]-58*(z-.4*y)];
    for(let i=0;i<3;i++){
      const axis=[0,0,0];axis[i]=1;
      const [x,y]=project(axis);line(...origin,x,y,'#536f82');text('XYZ'[i],x+3,y+4);
    }
    const length=Math.hypot(...v);
    if(length){
      const [x,y]=project(v.map(n=>n/length));line(...origin,x,y,'#ffc570');
      ctx.fillStyle='#ffc570';ctx.beginPath();ctx.arc(x,y,4,0,2*Math.PI);ctx.fill();
    }
    return scene.name+' · 方向投影';
  }else if(scene.kind==='storage'||scene.kind==='battery'){
    const ratio=scene.kind==='storage'?(v[1]>0?v[0]/v[1]:0):v[0];
    ctx.strokeStyle='#87c4ce';ctx.strokeRect(47,98,252,53);ctx.fillStyle='#6acbbb';ctx.fillRect(51,102,244*Math.max(0,Math.min(1,ratio)),45);
  }else if(scene.kind==='trend'){
    const lo=Math.min(...history.map(p=>p[1])),hi=Math.max(...history.map(p=>p[1]));
    const start=history[0][0],span=history.at(-1)[0]-start;
    line(32,183,335,183,'#385566');ctx.strokeStyle='#83dbcb';ctx.beginPath();
    history.forEach(([t,n],i)=>{const x=32+303*(t-start)/(span||1),y=hi===lo?128:178-100*(n-lo)/(hi-lo);i?ctx.lineTo(x,y):ctx.moveTo(x,y)});ctx.stroke();
    text(fmt(start)+' s',30,209);text(fmt(start+span)+' s',290,209);
  }
  const value=scene.kind==='switch'?(v[0]?'已启用':'未启用'):fmt(scene.kind==='battery'?100*v[0]:v[0])+' '+scene.unit;
  ctx.font='25px sans-serif';text(value,369,131);
  return scene.kind==='wheel'?'轮速积分 · 相对转角':scene.name;
}
