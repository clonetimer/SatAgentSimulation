'use strict';
window.createSpacecraftStudio = function(openDirectory) {
  const el=id=>document.getElementById(id);
  const names={adcs:'姿控',eps:'电源',propulsion:'推进',thermal:'热控',payload:'载荷',comm_data:'通信数管'};
  const icons={adcs:'orbit',eps:'network',propulsion:'play',thermal:'sliders-horizontal',payload:'satellite',comm_data:'cpu'};
  const roles={
    fuel_tank:'贮存推进剂',thruster:'产生推力',heater:'主动加热',radiator:'辐射散热',
    payload:'执行载荷任务',payload_sensor:'采集观测信号',antenna:'辐射与接收无线电波',
    transmitter:'产生发射信号',onboard_storage:'保存星上数据',battery:'储存与释放电能',
    pdu:'分配母线电能',solar_panel:'将光能转换为电能',imu:'测量惯性运动',
    star_tracker:'利用恒星观测确定姿态',sun_sensor:'测量太阳方向',magnetometer:'测量磁场',
    mtb:'产生磁偶极矩',cmg:'通过角动量转向产生控制力矩',reaction_wheel:'交换角动量'
  };
  const systemFocus={propulsion:'推进剂贮存与推力执行',thermal:'加热与散热',payload:'载荷观测与采集',comm_data:'数据存储与无线传输'};
  const orbitTransferPath='/assets/orbit-transfer.html';
  const keyOf=n=>n.object_id.split('.').pop();
  const devicePath=(system,item)=>'#model/'+keyOf(system)+'/'+(keyOf(item)==='reaction_wheel'?'wheel':keyOf(item));
  const views={
    adcs:{file:'adcs-studio.html', title:'姿态控制分系统', mount:mountAttitudeStudio},
    eps:{file:'power-studio.html', title:'电源分系统', mount:mountPowerStudio},
    'adcs/wheel':{file:'wheel-studio.html', title:'反作用轮', mount:mountWheelStudio}
  };
  let systems=[], selected='subsystem.adcs';
  function element(tag,text){
    const n=document.createElement(tag);
    if(text)n.textContent=text;
    return n;
  }
  function button(text,action){
    const b=element('button',text);b.type='button';b.onclick=action;return b;
  }
  const craftViews={
    inside:{file:'spacecraft-structure.webp',alt:'整星舱内设备及太阳翼剖视示意',callouts:[
      ['antenna',59,10,67],['transmitter',46,33,29],['solar_panel',18,47,24],
      ['reaction_wheel',49,48,61],['battery',49,64,61],['payload',45,81,31]
    ]},
    outer:{file:'workbench-satellite.webp',alt:'整星外观示意',callouts:[
      ['antenna',50,19,61],['solar_panel',26,58,32],['battery',54,52,66],['payload',58,75,68]
    ]},
    top:{file:'adcs-plan.webp',alt:'整星俯视示意',callouts:[['solar_panel',22,50,29]]}
  };
  const craftDevices={
    antenna:['天线','model/comm_data/antenna'],transmitter:['发射机','model/comm_data/transmitter'],
    solar_panel:['太阳电池阵','model/eps/solar_panel'],reaction_wheel:['反作用轮','model/adcs?part=wheels'],
    battery:['蓄电池'],payload:['载荷仪器','model/payload/payload']
  };
  let craftViewRevision=0;
  function aspect(view) {
    const {file,alt,callouts}=craftViews[view];
    const craft=el('craft'),overlay=el('wholeCraftCallouts'),revision=++craftViewRevision;
    overlay.hidden=true;
    if(craft.getAttribute('src')!==file)craft.src=file;
    craft.alt=alt;
    craft.classList.toggle('plan-view',view==='top');
    el('wholeCraftStage').dataset.view=view;
    el('insideView').setAttribute('aria-pressed',String(view==='inside'));
    el('topView').setAttribute('aria-pressed',String(view==='top'));
    el('assembledView').setAttribute('aria-pressed',String(view==='outer'));
    overlay.replaceChildren(...callouts.map(([key,x,y,labelX])=>{
      const [name,route]=craftDevices[key];
      const callout=button(name,()=>{
        if(route)location.hash=route;
        else {selectSystem('subsystem.eps');openDirectory('subsystem.eps','component.battery')}
      });
      const marker=element('span');marker.className='craft-marker';
      marker.style.setProperty('--marker-x',x+'%');
      marker.style.setProperty('--marker-y',y+'%');
      marker.style.setProperty('--label-x',labelX+'%');
      marker.dataset.side=labelX<x?'left':'right';
      const line=element('span');line.className='craft-leader';line.setAttribute('aria-hidden','true');
      callout.className='craft-callout';marker.append(line,callout);return marker;
    }));
    craft.decode().then(()=>{
      if(revision===craftViewRevision)overlay.hidden=false;
    },()=>{});
  }
  const layers={
    imu:['机壳','信号处理板','惯性敏感组件'],star_tracker:['遮光罩','光学镜组','成像组件'],
    sun_sensor:['入射光阑','滤光片','光电探测器'],magnetometer:['支撑框架','三轴感应线圈','测量电路'],
    mtb:['外壳','励磁线圈','驱动电路'],cmg:['壳盖','飞轮转子','万向框架','驱动组件'],
    fuel_tank:['上壳体','隔膜','下壳体'],thruster:['驱动组件','推进剂阀','喷管'],
    battery:['壳盖','电芯组','监测电路'],pdu:['壳盖','功率开关板','母线接口'],
    solar_panel:['盖片','光伏电池片','支撑基板'],heater:['绝缘膜','电阻加热箔','黏结层'],
    radiator:['辐射面板','传热管','支撑面板'],payload:['光学镜筒','光学镜组','探测器组件'],
    payload_sensor:['光学窗口','探测器','读出电路'],antenna:['辐射贴片','介质基板','馈电接口'],
    onboard_storage:['机壳','存储器阵列','控制板'],transmitter:['散热盖','射频功放','调制电路']
  };
  // Only explicitly owned capability fields belong to a structural hotspot.
  // Boundary conditions and whole-device settings remain under 单机设置.
  const layerFields={
    cmg:[[],['wheel_inertia_kg_m2','initial_wheel_speed_rad_s','wheel_speed_limit_rad_s'],['initial_gimbal_angle_rad','gimbal_rate_limit_rad_s','gimbal_travel_limit_rad','gimbal_accel_limit_rad_s2'],['gimbal_rate_cmd_rad_s','wheel_torque_nm','gimbal_drive_torque_limit_nm','gimbal_inertia_kg_m2']],
    imu:[[],['gyro_scale','accel_scale','imu_gyro_quantization_lsb_rad_s','imu_accel_quantization_lsb_m_s2',
      'imu_gyro_max_rad_s','imu_accel_max_m_s2'],['gyro_bias_rad_s','accel_bias_m_s2','imu_gyro_white_noise_std_rad_s',
      'imu_accel_white_noise_std_m_s2','imu_gyro_bias_random_walk_std_rad_s_sqrt_s','imu_accel_bias_random_walk_std_m_s2_sqrt_s']],
    star_tracker:[['sun_exclusion_angle_deg','sun_separation_deg'],['exposure_time_s'],['drift_rate_mrp_s','max_drift_norm','star_tracker_noise_std_arcsec','frame_period_s','output_delay_s']],
    sun_sensor:[['n_hat_b','fov_rad'],[],['min_intensity','accuracy']],
    magnetometer:[[],['axis_scale'],['bias_t']],
    mtb:[[],['dipole_limit_am2','initial_dipole_am2','bar_axis_1','bar_axis_2','bar_axis_3'],['command_mode','lag_tau_s','command_dipole_am2','requested_torque_nm','command_profile_am2']],
    thruster:[['on_time_s','on_time_profile_s'],['valve_open_delay_s','valve_close_delay_s'],['thrust_n','isp_s','thrust_rise_time_s','thrust_fall_time_s']],
    battery:[[],['capacity_wh','initial_soc','charge_efficiency','discharge_efficiency'],
      ['max_charge_power_w','max_discharge_power_w']],
    pdu:[[],['shed_order'],['bus_max_w']],
    solar_panel:[[],['efficiency','max_power_w'],[]],
    heater:[[],['max_power_w'],[]],
    radiator:[['area_m2','emissivity'],[],[]],
    payload_sensor:[['boresight_b','target_direction_b','field_of_view_half_angle_deg'],['integration_time_s'],['nominal_data_rate_bps','frame_rate_hz','bits_per_frame']],
    antenna:[['peak_gain_dbi','half_power_beamwidth_deg','measured_pattern'],[],
      ['operating_direction','operating_frequency_hz','transmit_band_hz','receive_band_hz','polarization','peer_polarization','polarization_offset_deg']],
    onboard_storage:[[],['storage-partition-count','capacity_bits','initial_stored_bits'],
      ['high_watermark','full_disk_policy','max_write_rate_bps','max_read_rate_bps']],
    transmitter:[[],
      ['max_tx_power_w','efficiency','amp_type','gain_db','input_power_w','min_input_power_w','max_input_power_w'],
      ['max_rate_bps','rf_modcod_mode','rf_modcod_profile','rf_modcod_symbol_rate','rf_modcod_bpsk_half_db',
        'rf_modcod_qpsk_half_db','rf_modcod_qpsk_three_quarter_db','rf_modcod_upgrade_margin_db'],
      ['rf_transmitter_startup_delay_s','standby_power_w','available_power_w'],
      ['commanded_on','requested_rate_bps','receiver_cn0_db_hz','commanded_on_profile',
        'requested_rate_profile_bps','available_power_profile_w','receiver_cn0_profile_db_hz']]
  };
  function outputFields(item){
    const fields=item.children.filter(g=>g.kind==='observable_group').flatMap(g=>g.children).map(f=>({
      name:f.source_field, unit:f.unit,
      label:f.source_field==='adcs.reaction_wheel.speed_rad_s_0'?'轮速':f.display_name_zh.split(' · ').pop()
    }));
    return outputList(fields);
  }
  function outputList(fields){
    const section=element('section');section.className='device-outputs';
    section.append(element('h3','输出字段'));
    const list=element('ul'),bounds=element('ul');
    for(const f of fields){
      const unit=f.unit && !['none','mixed'].includes(f.unit)?'（'+f.unit+'）':'';
      (isReplayBoundary(f.name||'')?bounds:list).append(element('li',(f.label||f.name)+unit));
    }
    section.append(list);
    if(bounds.children.length){
      const more=element('details');more.append(element('summary','模型参数与运行边界'),bounds);section.append(more);
    }
    return section;
  }
  function linkBudgetPanel(draft){
    const panel=element('div');panel.className='link-budget-panel';
    const trial=new Set(['tx_power_w','tx_gain_dbi','slant_range_m','slant_range_profile_m']);
    const names={freq_hz:'载波频率',raw_rate_bps:'原始数据速率',rx_gain_dbi:'接收天线增益',
      misc_loss_db:'其他链路损耗',noise_temp_k:'接收系统噪声温度',downlink_eff:'下行效率',
      required_ebn0_db:'所需 Eb/N₀',required_margin_db:'最低链路余量'};
    const format=(key,value,unit)=>value==null?'未设置':
      [key==='freq_hz'?value/1e9:value,key==='freq_hz'?'GHz':unit==='ratio'?'':unit].filter(v=>v!=='').join(' ');
    const scopeDefaults=[
      ['subsystem.comm_data','通信数管',{freq_hz:2.2e9,rx_gain_dbi:18,misc_loss_db:2,noise_temp_k:500,
        downlink_eff:1,required_margin_db:0,raw_rate_bps:'按下传请求'}],
      ['whole_spacecraft','整星',{freq_hz:2.2e9,misc_loss_db:0,required_margin_db:0,
        raw_rate_bps:'按下传配置',rx_gain_dbi:'按地面站配置',noise_temp_k:'按地面站配置',downlink_eff:'按下传模型计算'}]
    ];
    const fields=[...draft.fields].sort(([a],[b])=>Number(b==='freq_hz')-Number(a==='freq_hz'));
    for(const [name,trialOnly] of [['共用链路参数',false],['独立试验条件',true]]){
      const group=element('fieldset');
      group.append(element('legend',name));
      if(!trialOnly){
        const tip=element('p','编辑共用参数可覆盖上层默认值。整星主链路的接收增益和噪声温度由地面站决定，原始速率和效率由下传模型决定。');
        tip.className='link-budget-help';group.append(tip);
      }
      for(const [key,c] of fields){
        if(trial.has(key)!==trialOnly)continue;
        const unit=key==='freq_hz'?'GHz':c.field.unit==='ratio'?'':c.field.unit;
        c.label.firstChild.textContent=names[key]?names[key]+(unit?'（'+unit+'）':''):
          c.label.firstChild.textContent.replace(/^链路预算\s*·\s*/,'');
        if(trialOnly){group.append(c.label);continue}
        const entry=element('div');entry.className='link-budget-entry';
        const defaults=element('small','独立试验默认 '+format(key,draft.base.parameters.values[key]??c.field.default,unit));
        const adopted=element('small');
        const refresh=()=>{
          adopted.replaceChildren(...scopeDefaults.map(([scope,title,fallbacks])=>{
            let reading;
            try{reading=draft.installedReading?.(scope,key)}catch{return element('span',title+' 参数无效')}
            const value=reading??fallbacks[key];
            if(scope==='whole_spacecraft'&&reading!=null&&['raw_rate_bps','rx_gain_dbi','noise_temp_k','downlink_eff'].includes(key))title+='（装机估算）';
            return element('span',title+' '+(typeof value==='string'?value:format(key,value,unit)));
          }));
        };
        entry.append(c.label,defaults,adopted);
        entry.addEventListener('input',refresh);
        c.label.querySelector('.parameter-reset').addEventListener('click',refresh);
        refresh();group.append(entry);
      }
      if(group.children.length>1)panel.append(group);
    }
    return panel;
  }
  function structureView(item,draft){
    const key=keyOf(item),figure=element('figure'),bar=element('nav'),stage=element('div');
    figure.className='device-structure';stage.className='structure-art';bar.setAttribute('aria-label','结构视图');
    const form=el('physicalFields'),controls=[...form.querySelectorAll(':scope > label, :scope > [data-parameter-control]')];
    const groups=layerFields[key] || [];
    const members=groups.map(keys=>controls.filter(label=>keys.includes(label.querySelector('[name]')?.name.split('.').pop())));
    const common=controls.filter(label=>!members.some(group=>group.includes(label)));
    const tabs=element('nav');tabs.className='part-tabs';tabs.setAttribute('aria-label','部件参数');
    const names=key==='transmitter'?[null,'射频功放','调制编码','供电与启动','单机试验']:layers[key];
    const linkBudget=key==='transmitter'&&draft?.linkBudget?linkBudgetPanel(draft.linkBudget):null;
    const buttons=new Map();
    let selected=key==='transmitter'?2:members.findIndex(group=>group.length);
    const transmitterHelp=key==='transmitter'?element('div'):null;
    if(transmitterHelp){
      transmitterHelp.className='transmitter-modulation-help';
      transmitterHelp.append(
        element('p','选择固定档位或自适应档位后，可编辑对应的调制参数。'),
      );
    }
    function select(index){
      selected=index;
      if(transmitterHelp)transmitterHelp.hidden=index!==2;
      if(linkBudget)linkBudget.hidden=index!==5;
      for(const label of controls)label.hidden=!(index===-1?common:members[index]||[]).includes(label);
      for(const [i,b] of buttons)b.setAttribute('aria-pressed',String(i===index));
      for(const b of stage.querySelectorAll('button[data-layer]'))b.setAttribute('aria-pressed',String(Number(b.dataset.layer)===index));
    }
    members.forEach((group,i)=>{
      if(group.length)buttons.set(i,button(names[i],()=>select(i)));
      if(key==='transmitter')for(const label of group)label.revealParameter=()=>select(i);
    });
    if(common.length)buttons.set(-1,button('单机设置',()=>select(-1)));
    if(linkBudget)buttons.set(5,button('链路预算',()=>select(5)));
    tabs.append(...buttons.values());if(buttons.size)form.prepend(tabs);
    if(linkBudget)buttons.get(2)?.after(buttons.get(5));
    if(transmitterHelp)tabs.after(transmitterHelp);
    if(linkBudget)form.append(linkBudget);
    const exploded=button('分解',()=>display(true)),assembled=button('装配',()=>display(false));
    bar.append(element('strong','结构视图'),exploded,assembled);
    function display(split){
      exploded.setAttribute('aria-pressed',String(split));assembled.setAttribute('aria-pressed',String(!split));
      stage.replaceChildren();
      if(split){
        const img=element('img');img.src='equipment-structure/'+key+'.webp';img.alt=item.name_zh+'分解示意';
        stage.append(img);
        layers[key].forEach((name,i)=>{
          const label=buttons.has(i)?button(name,()=>select(i)):element('span',name);
          label.className='layer-callout';
          if(buttons.has(i)){label.dataset.layer=i;label.setAttribute('aria-pressed',String(i===selected))}
          if(key==='payload'){label.style.left=(4+i*30)+'%';label.style.top=(72-i*9)+'%'}
          else label.style.top=(key==='cmg'?[15,43,58,78][i]:15+i*30)+'%';
          stage.append(label);
        });
      }else{const art=window.createEquipmentPortrait(key);if(art)stage.append(art)}
    }
    figure.append(bar,stage,element('figcaption','典型构造示意'));display(true);select(selected);return figure;
  }
  function related(system){
    return (window.studioObjects||[]).filter(o=>o.kind==='component' && o.physical_class!=='equipment' &&
      (o.parent_object_id===system.object_id || (o.object_id==='component.ground_station' && keyOf(system)==='comm_data')));
  }
  function selectSystem(id){
    selected=id;
    const system=systems.find(s=>s.object_id===id);
    if(!system)return;
    for(const b of el('systemRail').children)b.setAttribute('aria-pressed',String(b.dataset.system===id));
    const key=id.split('.').pop(),host=el('systemDetail');
    const title=element('h2',system.name_zh);
    const items=system.children.filter(c=>c.kind==='equipment');
    const list=element('div');list.className='studio-equipment';
    for(const item of items){
      const b=button('',()=>{location.hash=devicePath(system,item)});
      const thumb=window.createEquipmentPortrait(item.object_id.split('.').pop());
      if(thumb)b.append(thumb);
      b.append(element('span',item.name_zh));list.append(b);
    }
    host.replaceChildren(title,element('small','部件结构示意'),list);
    if(!items.length)list.append(element('p','目录暂无设备条目。'));
    const actions=element('div');actions.className='actions';
    const detail=crumb(({adcs:'查看姿控回路',eps:'查看电源功率流'})[key] || '查看'+systemFocus[key],'#model/'+key);
    detail.className='studio-link';actions.append(detail);
    if(key==='propulsion'){
      const transfer=crumb('轨道转移',orbitTransferPath);transfer.className='studio-link';actions.append(transfer);
    }
    host.append(actions);
  }
  async function populate(){
    const host=el('systemDetail');
    host.textContent='正在读取整星模型目录…';
    try{
      const tree=await window.loadStudioModelTree();
      systems=tree.children.filter(s=>s.kind==='subsystem');
      if(!systems.length)throw new Error('目录为空');
      const rail=el('systemRail');rail.replaceChildren();
      for(const s of systems){
        const key=s.object_id.split('.').pop();
        const b=button('',()=>selectSystem(s.object_id)),icon=element('i');
        icon.className='mission-icon';icon.dataset.icon=icons[key]||'network';icon.setAttribute('aria-hidden','true');
        b.dataset.system=s.object_id;b.append(icon,element('span',names[key]||s.name_zh));rail.append(b);
      }
      selectSystem(systems.some(s=>s.object_id===selected)?selected:systems[0].object_id);
    }catch{host.replaceChildren(element('p','部件目录暂时无法读取。'),button('重新读取',populate))}
  }
  el('assembledView').onclick=()=>aspect('outer');
  el('insideView').onclick=()=>aspect('inside');el('topView').onclick=()=>aspect('top');
  aspect('inside');
  el('wholePartsBtn').onclick=()=>openDirectory(selected);
  populate();
  function crumb(text,route){
    const a=element('a',text);a.href=route;return a;
  }
  const orbitTransfer=crumb('轨道转移',orbitTransferPath);
  orbitTransfer.className='replay-entry';orbitTransfer.hidden=true;
  el('objectCreate').after(orbitTransfer);
  // The three existing studios keep their own DOM, controls and demonstration state.
  const panels=new Map();
  let revision=0;
  async function openView(route,part,backend) {
    const ticket=++revision,stage=el('catalogStage'),links=el('deviceLinks');
    orbitTransfer.hidden=true;
    stage.classList.toggle('link-budget-stage',route==='comm_data/link_budget');
    el('modelStudios').before(el('objectPhysics'));
    const configured=window.configureObjectCreation(route,backend);
    stage.hidden=links.hidden=true;
    let system,item;
    if(route){
      try{
        const tree=await window.loadStudioModelTree();
        if(ticket!==revision)return;
        const [systemKey,deviceKey]=route.split('/');
        system=tree.children.find(n=>n.kind==='subsystem' && keyOf(n)===systemKey);
        item=system?.children.find(n=>n.kind==='equipment' && keyOf(n)===(deviceKey==='wheel'?'reaction_wheel':deviceKey));
        if(system && !item && deviceKey)item=related(system).find(n=>keyOf(n)===deviceKey);
      }catch{
        if(ticket!==revision)return;
        stage.hidden=false;
        stage.replaceChildren(element('p','模型目录暂时无法读取。'),button('重新读取',()=>openView(route,part)));
        return;
      }
    }
    const view=Object.hasOwn(views,route)?views[route]:null;
    const env=route==='orbit_environment';
    el('wholeOverview').hidden=Boolean(system)||env;
    const title=view?.title || item?.name_zh || system?.name_zh || (env?'轨道环境':'整星工作台'), trail=el('modelTrail');
    el('modelTitle').textContent=title;
    trail.hidden=!system;
    for(const [key,panel] of panels)panel.hidden=key!==route;
    if(!system){
      if(env){
        trail.hidden=false;trail.replaceChildren(crumb('整星','#model'),element('span','轨道环境'));
        const draft=await configured;if(ticket!==revision)return;
        stage.hidden=false;stage.replaceChildren(outputList(draft?.outputs||[]));
      }
      else if(!route){links.hidden=false;links.replaceChildren(crumb('轨道环境','#model/orbit_environment'))}
      return;
    }
    const crumbs=[crumb('整星','#model')];
    if(item || route==='adcs/wheel')crumbs.push(crumb(system.name_zh,'#model/'+keyOf(system)));
    const current=element('span',title);current.setAttribute('aria-current','page');
    trail.replaceChildren(...crumbs,current);
    orbitTransfer.hidden=route!=='propulsion';
    selectSystem(system.object_id);
    const devices=system.children.filter(n=>n.kind==='equipment');
    if(!route.includes('/')){
      const directory=element('details');directory.className='system-cutaway';
      const gallery=element('div');
      directory.append(element('summary','部件分解图'),gallery);
      for(const n of devices){
        const k=keyOf(n),a=crumb('',devicePath(system,n)),img=element('img');
        img.src=k==='reaction_wheel'?'wheel-exploded.webp':'equipment-structure/'+k+'.webp';
        img.alt='';img.loading='lazy';a.append(img,element('span',n.name_zh));gallery.append(a);
      }
      links.hidden=false;links.replaceChildren(directory);
    }
    if(!route.includes('/') && view){
      links.hidden=false;links.prepend(element('strong','单机详情'),...devices.map(n=>crumb(n.name_zh,devicePath(system,n))));
    }
    if(!item && related(system).length){
      links.hidden=false;links.append(element('strong','相关模型'),...related(system).map(n=>crumb(n.name_zh,devicePath(system,n))));
    }
    if(!view){
      stage.hidden=false;stage.replaceChildren();
      if(item){
        const draft=await configured;if(ticket!==revision)return;
        const figure=layers[keyOf(item)]?structureView(item,draft):null,info=element('div');
        if(keyOf(item)==='link_budget'&&draft)el('physicalFields').replaceChildren(linkBudgetPanel(draft));
        info.append(element('h2',roles[keyOf(item)] || item.name_zh));
        if(!figure || draft?.profiles.length){
          info.append(outputList(draft?.outputs||[]));
        }else info.append(outputFields(item));
        if(figure)stage.append(figure);
        stage.append(info);
        info.prepend(el('objectPhysics'));
      }else{
        const board=element('div');board.className='system-board';board.append(element('h2',systemFocus[keyOf(system)] || system.name_zh));
        for(const n of devices){
          const a=crumb('',devicePath(system,n)),art=window.createEquipmentPortrait(keyOf(n));
          if(art)a.append(art);
          a.append(element('strong',n.name_zh),element('small',roles[keyOf(n)]));board.append(a);
        }
        stage.append(board);
      }
      return;
    }
    if(route==='adcs' && part==='wheels'){
      await configured;if(ticket!==revision)return;
      el('editModelParameters').click();
    }
    function selectPart(panel){
      if(route!=='adcs' || !['sensor','controller'].includes(panel.dataset.part))return;
      panel.shadowRoot?.getElementById('pointingTab')?.click();
      panel.shadowRoot?.querySelector('[data-part="'+panel.dataset.part+'"]')?.click();
    }
    if(panels.has(route)){
      const existing=panels.get(route);
      if(route==='adcs/wheel')existing.append(el('objectPhysics'));
      existing.dataset.part=part || '';selectPart(existing);
      return;
    }
    const panel=element('section');
    panel.setAttribute('aria-label',title+'交互视图');
    panel.dataset.part=part || '';
    const root=panel.attachShadow({mode:'open'});
    root.append(element('p','正在读取模型视图…'));
    panels.set(route,panel);el('modelStudios').append(panel);
    try {
      const response=await fetch(view.file);
      if(!response.ok)throw new Error('视图不可用');
      const source=new DOMParser().parseFromString(await response.text(),'text/html');
      const content=source.querySelector('main');
      if(!content)throw new Error('缺少视图');
      const nodes=[...source.head.querySelectorAll('link[rel="stylesheet"],style'),content];
      const footer=source.querySelector('footer');
      if(footer)nodes.push(footer);
      root.replaceChildren(...nodes.map(n=>document.importNode(n,true)));
      const wheelLink=root.querySelector('.wheel-drill');
      if(wheelLink){wheelLink.href='#model/adcs/wheel';wheelLink.removeAttribute('target')}
      view.mount(root);selectPart(panel);
      if(route==='adcs/wheel'){
        const slot=element('slot');
        panel.dataset.wheelGroup='0';
        root.querySelectorAll('[data-part]').forEach(button=>button.addEventListener('click',()=>{panel.dataset.wheelGroup=button.dataset.part}));
        root.querySelector('aside').append(slot,outputFields(item));
        const hide=element('style');
        hide.textContent='#rotor,#motor,#metric,footer,.title small{display:none!important}.device-outputs h3{font-size:15px}.device-outputs ul{display:flex;flex-wrap:wrap;gap:5px 12px;list-style:none;padding:0;margin:8px 0;font-size:13px;color:#bcd1da}.device-outputs summary{font-size:13px}';
        root.append(hide);
        if(!panel.hidden)panel.append(el('objectPhysics'));
      }
    } catch {
      root.replaceChildren(element('p',title+'视图暂时无法打开。'),button('重新读取',()=>{
        panels.delete(route);panel.remove();openView(route,part);
      }));
    }
  }
  return {openView};
};
