'use strict';
(() => {
  const get=id=>document.getElementById(id);
  const drafts=new Map(), installed=new Map(), backendDrafts=new Map();
  const powerBranches={bus:'平台',adcs:'姿控',payload:'载荷',comm:'通信',heater:'加热器'};
  const protectedBranches=['adcs','heater','comm','payload'];
  const transmitterThresholds=['bpsk_half_db','qpsk_half_db','qpsk_three_quarter_db'].map(key=>'rf_modcod_'+key);
  const transmitterControl=key=>key.startsWith('rf_modcod_')||
    ['rf_transmitter_startup_delay_s','rf_waveform_enabled','rf_fec_delivery_enabled','downlink_waveform_packet_sequence'].includes(key);
  const downlinkFaultFields=new Set(['downlink_fail_first_sequence','downlink_lose_first_ack_sequence',
    'downlink_drop_first_window_reopen','downlink_missing_sequence']);
  const recoveryFields=['pdu_initial_off_branches','pdu_restore_order','pdu_restore_delay_s'];
  const magneticBarGeometry=/^(?:magnetic_)?bar_(axis|polarity)_[123]$/;
  const thrusterTransients=[['valve_open_delay_s','阀门开启延迟'],['valve_close_delay_s','阀门关闭延迟'],
    ['thrust_rise_time_s','推力上升时间'],['thrust_fall_time_s','推力关断时间']];
  const magneticBarInstallation=/^magnetic_bar_(?:axis_[123]|polarity_[123]|limit_am2|(?:limit|initial)_am2_[xyz]|lag_s)$/;
  const cmgInstallation=/^cmg_[0-3]_/;
  const thermalNetworkSettings=/^thermal_(conductance_bus_battery_w_k|conduction_overrides_w_k|(?:bus|internal|battery|payload|adcs|comm|propulsion)_heat_node)$/;
  const configurationSections=[
    ['总体',{
      '仿真设置':'仿真设置','初始轨道':'初始轨道','空间环境':'空间环境','星体与初始状态':'星体初态',
      '整星公共参数':'整星公共参数','整星质量与轨道初始条件':'整星质量与轨道初态',
      '整星任务模式':'整星任务模式','任务时间线':'任务时间线',
    }],
    ['分系统',{
      '姿控工作模式与参考姿态':'姿控模式与参考姿态','姿控装机与定姿':'装机数量与定姿',
      '装机反作用轮':'反作用轮安装','CMG 装机':'CMG 安装','敏感器安装姿态':'敏感器安装',
      '推进装机':'推力器安装','点火请求':'点火许可与时序','点火计划':'逐台点火计划',
      '配电控制':'配电保护','用电负载':'支路功率','下行链路':'星地下行','发射机调制编码':'发射机',
      '载荷工作模式与请求':'载荷模式与请求','热网络连接':'热网络连接',
      'ADCS：IMU、星敏安装、太阳敏感器与反作用轮':'姿控设备参数',
      '电池与太阳电池板（EPS／单机，含项目限速跟踪）':'蓄电池与太阳电池阵',
      '推进分系统（Basilisk 原生执行机构／燃料箱）':'推进模型参数',
      '热控分系统（项目热网络，非 Basilisk 原生热模型）':'热控模型参数',
    }],
  ];
  // Only bind quantities with the same physical meaning and units in both contracts.
  const deviceFields={
    power_sink:Object.fromEntries(['base_w','nominal_power_w','mode_power_w','startup_power_w','startup_duration_s']
      .map(key=>['power_sink_'+key,key])),
    star_tracker:{star_tracker_noise_std_arcsec:'star_tracker_noise_std_arcsec',star_tracker_frame_period_s:'frame_period_s',
      star_tracker_exposure_time_s:'exposure_time_s',star_tracker_output_delay_s:'output_delay_s',
      star_tracker_sun_exclusion_angle_deg:'sun_exclusion_angle_deg'},
    magnetometer:{
      magnetometer_scale_factor:'axis_scale',
      ...Object.fromEntries(['measurement_range_t','resolution_t','noise_std_t','noise_seed']
        .map(name=>['magnetometer_'+name,name])),
      ...Object.fromEntries([...'xyz'].map(a=>['magnetometer_bias_tesla_'+a,'bias_t']))
    },
    sun_sensor:{
      sun_sensor_fov_deg:'fov_rad',
      ...Object.fromEntries([...'xyz'].map(a=>['sun_sensor_normal_b_'+a,'n_hat_b']))
    },
    mtb:{magnetic_bar_lag_s:"lag_tau_s",
      ...Object.fromEntries([1,2,3].flatMap(unit=>['axis','polarity'].map(
        field=>['magnetic_bar_'+field+'_'+unit,'bar_'+field+'_'+unit]))),
      ...Object.fromEntries([..."xyz"].flatMap(axis=>[
        ["magnetic_bar_limit_am2_"+axis,"dipole_limit_am2"],
        ["magnetic_bar_initial_am2_"+axis,"initial_dipole_am2"]
      ]))},
    battery:{battery_capacity_wh:'capacity_wh',initial_soc:'initial_soc',battery_charge_efficiency:'charge_efficiency',
      battery_discharge_efficiency:'discharge_efficiency',min_soc:'min_soc',max_soc:'max_soc',
      battery_max_charge_power_w:'max_charge_power_w',battery_max_discharge_power_w:'max_discharge_power_w'},
    pdu:{payload_power_w:'loads_w',adcs_power_w:'loads_w',comm_power_w:'loads_w',downlink_power_w:'loads_w',
      bus_power_w:'loads_w',heater_power_w:'loads_w',battery_heater_power_w:'loads_w',
      pdu_branch_power_limits_w:'branch_power_limits_w',
      ...Object.fromEntries(recoveryFields.map(key=>[key,key]))},
    thermal_node:{bus_thermal_capacity_j_k:'mass_kg',initial_bus_temp_c:'initial_temp_k',
      payload_surface_area_m2:'surface_area_m2',payload_thermal_absorptivity:'absorptivity',payload_thermal_mass_kg:'mass_kg',payload_specific_heat_j_kg_k:'specific_heat_j_per_kg_k',
      payload_thermal_emissivity:'emissivity',initial_payload_temp_k:'initial_temp_k'},
    solar_panel:{solar_power_w:'max_power_w',solar_panel_area_m2:'max_power_w',solar_efficiency:'efficiency',solar_tracking_max_slew_rad_s:'max_slew_rate_rad_s'},
    data_queue:{storage_queue_packet_size_bits:'packet_size_bits'},
    onboard_storage:{storage_capacity_bits:'capacity_bits',initial_storage_bits:'initial_stored_bits',storage_partitions:'storage_partitions',
      storage_full_disk_policy:'full_disk_policy',storage_max_write_rate_bps:'max_write_rate_bps',
      storage_max_read_rate_bps:'max_read_rate_bps'},
    fuel_tank:{tank_capacity_kg:'capacity_kg',propulsion_tank_capacity_kg:'capacity_kg',
      tank_full_pressure_pa:'full_pressure_pa',tank_dry_pressure_pa:'dry_pressure_pa',
      tank_unusable_residual_kg:'unusable_residual_kg',
      initial_propellant_kg:'initial_mass_kg',propulsion_initial_propellant_kg:'initial_mass_kg'},
    cmg:{cmg_wheel_speed_limit_rad_s:"wheel_speed_limit_rad_s",cmg_initial_gimbal_angle_rad:"initial_gimbal_angle_rad",cmg_wheel_inertia_kg_m2:"wheel_inertia_kg_m2",cmg_wheel_speed_rad_s:"initial_wheel_speed_rad_s",cmg_gimbal_rate_limit_rad_s:"gimbal_rate_limit_rad_s",
      cmg_gimbal_travel_limit_rad:"gimbal_travel_limit_rad",cmg_gimbal_accel_limit_rad_s2:"gimbal_accel_limit_rad_s2",
      cmg_gimbal_drive_torque_limit_nm:"gimbal_drive_torque_limit_nm",cmg_gimbal_inertia_kg_m2:"gimbal_inertia_kg_m2"},
    thruster:{propulsion_thrust_n:'thrust_n',propulsion_isp_s:'isp_s',
      ...Object.fromEntries(thrusterTransients.map(([key])=>['propulsion_'+key,key]))},
    payload:{data_rate_bps:'data_rate_bps',payload_data_rate_bps:'data_rate_bps',
      payload_standby_power_w:'standby_power_w',
      ...Object.fromEntries(['warmup_s','mode_transition_s','observation_limit_s'].map(key=>['payload_'+key,key])),
      max_pointing_error_deg:'max_pointing_error_deg',payload_max_pointing_error_deg:'max_pointing_error_deg',
      observation_power_w:'observation_power_w',standby_power_w:'standby_power_w'},
    payload_sensor:Object.fromEntries(['boresight_b','target_direction_b','field_of_view_half_angle_deg',
      'frame_rate_hz','bits_per_frame','integration_time_s'].map(key=>['payload_sensor_'+key,key])),
    antenna:{rf_peak_gain_dbi:'peak_gain_dbi',rf_half_power_beamwidth_deg:'half_power_beamwidth_deg',rf_max_pointing_loss_db:'max_pointing_loss_db',
      ...Object.fromEntries(['transmit_band_hz','polarization','peer_polarization','polarization_offset_deg','measured_pattern']
        .map(key=>['rf_antenna_'+key,key]))},
    transmitter:{rf_max_tx_power_w:'max_tx_power_w',rf_max_rate_bps:'max_rate_bps',rf_gain_db:'gain_db',rf_efficiency:'efficiency',rf_standby_power_w:'standby_power_w',rf_input_power_w:'input_power_w',rf_available_power_w:'available_power_w',
      ...Object.fromEntries(['rf_transmitter_startup_delay_s','rf_modcod_mode','rf_modcod_profile','rf_modcod_symbol_rate',
        'rf_modcod_upgrade_margin_db',...transmitterThresholds].map(key=>[key,key]))},
    ground_station:{rf_station_network:'station_network',rf_station_windows:'rf_station_windows',rf_station_receivers:'rf_station_receivers',
      rf_ground_lat_deg:'ground_lat_deg',rf_ground_lon_deg:'ground_lon_deg',rf_ground_alt_m:'ground_alt_m',
      rf_min_elevation_deg:'min_elevation_deg',rf_max_range_m:'max_range_m'},
    link_budget:{rf_freq_hz:'freq_hz',rf_raw_rate_bps:'raw_rate_bps',rf_rx_gain_dbi:'rx_gain_dbi',rf_misc_loss_db:'misc_loss_db',rf_noise_temp_k:'noise_temp_k',rf_downlink_eff:'downlink_eff',rf_required_ebn0_db:'required_ebn0_db',rf_required_margin_db:'required_margin_db'},
    radiator:{radiator_area_m2:'area_m2',radiator_emissivity:'emissivity',
      payload_radiator_area_m2:'area_m2',payload_radiator_emissivity:'emissivity',
      ...Object.fromEntries(['normal_b','space_view_factor','earth_view_factor','contact_conductance_w_k']
        .map(key=>['radiator_'+key,key]))},
    heater:{battery_heater_setpoint_k:'setpoint_k',heater_setpoint_c:'setpoint_k',heater_power_w:'max_power_w',
      battery_heater_power_w:'max_power_w',heater_initial_on:'initial_heater_on',
      heater_thermal_efficiency:'thermal_efficiency',heater_deadband_k:'hysteresis_k'},
    imu:{
      imu_gyro_scale:'gyro_scale', imu_accel_scale:'accel_scale',
      imu_measurement_period_s:'measurement_period_s', imu_measurement_delay_s:'measurement_delay_s',
      ...Object.fromEntries(['gyro_bias_rad_s','accel_bias_m_s2'].flatMap(name=>
        [...'xyz'].map(axis=>['imu_'+name+'_'+axis,name]))),
      ...Object.fromEntries(['gyro_white_noise_std_rad_s','accel_white_noise_std_m_s2',
        'gyro_bias_random_walk_std_rad_s_sqrt_s','accel_bias_random_walk_std_m_s2_sqrt_s',
        'gyro_quantization_lsb_rad_s','accel_quantization_lsb_m_s2','gyro_max_rad_s','accel_max_m_s2']
        .map(name=>['imu_'+name,'imu_'+name]))
    },
    reaction_wheel:{
      rw_max_torque_nm:'max_motor_torque_nm', rw_viscous_friction_nms:'damping_nms',
      rw_coulomb_friction_nm:'rw_coulomb_friction_nm', rw_command_deadband_nm:'rw_command_deadband_nm',
      rw_motor_response_time_constant_s:'rw_motor_response_time_constant_s',
      rw_motor_current_limit_a:'rw_motor_current_limit_a', rw_motor_torque_constant_nm_per_a:'rw_motor_torque_constant_nm_per_a'
    }
  };
  const hardwareFields={
    mtb:magneticBarInstallation,
    imu:/^(imu_(gyro|accel)_|gyro_base_noise_)/,
    star_tracker:/^star_tracker_(noise|earth_occlusion)_/,
    magnetometer:/^magnetometer_(bias|scale)_/,
    sun_sensor:/^sun_sensor_(fov|bias|scale|kelly|min_output|max_output)/,
    reaction_wheel:/^rw_(.*friction|motor_|command_deadband|max_torque_nm_|max_momentum_)/,
    pdu:/^(payload|adcs|heater|comm)_min_soc$|^(pdu_)?recovery_soc$/,
    thermal_node:/^(bus|battery)_thermal_capacity_j_k$/,
    solar_panel:/^solar_panel_area_m2$/
  };
  const installationScope=o=>o.object_id==='component.ground_station'?'subsystem.comm_data':o.parent_object_id;
  function deviceOwner(draft,key){
    const scope=draft.obj.object_id;
    if(scope.startsWith('component.'))return;
    return window.studioObjects.find(o=>{
      if(!o.object_id.startsWith('component.') || !o.execution_capability_id ||
          (scope!=='whole_spacecraft' && installationScope(o)!==scope))return false;
      const device=o.object_id.split('.').pop();
      return deviceFields[device]?.[key] || hardwareFields[device]?.test(key);
    });
  }
  function deviceRoute(obj){
    const device=obj.object_id.split('.').pop();
    return '#model/'+installationScope(obj).split('.').pop()+'/'+(device==='reaction_wheel'?'wheel':device);
  }
  const wheelSetting=key=>/^rw_(configuration$|geometry_mode$|mount_radius_m$|axis_b_|mount_b_|initial_speed_rad_s_)/.test(key);
  let revision=0, current, checked, checking=false;
  let liveRequest;
  const timing=get('objectTiming'), physical=get('physicalFields'), dialog=get('objectDialog');
  function make(tag,text){
    const node=document.createElement(tag);
    if(text)node.textContent=text;
    return node;
  }
  function wheelAxis(count,i,d){
    if(count===3)return Number(i===d);
    return [[1,1,1],[1,-1,-1],[-1,1,-1],[-1,-1,1]][i][d]/Math.sqrt(3);
  }
  function wheelSummary(values){
    const table=make('table');
    const header=table.createTHead().insertRow();
    for(const title of ['装机实例','安装位置 B（m）','旋转轴向 B','初始轮速（rad/s）'])header.append(make('th',title));
    const body=table.createTBody(),count=values.rw_configuration==='pyramid_4'?4:3;
    for(let i=0;i<count;i++){
      const axis=[...'xyz'].map((a,d)=>values['rw_axis_b_'+a+'_'+i]??wheelAxis(count,i,d));
      const mount=[...'xyz'].map((a,d)=>values['rw_mount_b_'+a+'_m_'+i]??axis[d]*(values.rw_mount_radius_m||0));
      const row=body.insertRow();
      for(const text of ['反作用轮 '+(i+1),mount.join(', '),axis.join(', '),String(values['rw_initial_speed_rad_s_'+i]??(i+1)*100*Math.PI/30)])row.insertCell().textContent=text;
    }
    return table;
  }
  function displayValue(field,value){
    if(typeof value==='boolean')return value?'启用':'关闭';
    return field?.enum_labels?.[String(value)] ?? (typeof value==='object'?JSON.stringify(value):String(value));
  }
  function displayUnit(unit){
    const labels={none:'','1':'',ratio:'',count:'个',unit_vector:'单位向量',deg:'°',degC:'°C',arcsec:'角秒'};
    return (labels[unit] ?? unit ?? '').replaceAll('*','·').replaceAll('^2','²').replace(/m2\b/g,'m²');
  }
  function control(field,value,displayScale=1,displayUnits=field.unit){
    const unit=displayUnit(displayUnits);
    const label=make('label',field.label+(unit?'（'+unit+'）':''));
    const choices=field.path==='parameters.values.propulsion_thruster_count'?[1,2]:null;
    const options=choices || field.enum || (['boolean','bool'].includes(field.type)?[true,false]:null);
    const input=make(options?'select':'input');
      const uniform=field.uniform_input_length;
    const complex=Array.isArray(value) || /array|object|vector|matrix/.test(field.type);
    if(options){
      if(!field.required && value==null)input.add(new Option('沿用模型默认值',''));
      options.forEach(v=>input.add(new Option(field.path==='parameters.values.use_simple_solar_panel'?
        (v?'按入射角计算':'恒定发电功率'):displayValue(field,v),JSON.stringify(v))));
      input.value=JSON.stringify(value);
    }else{
        input.type=uniform || ['integer','number'].includes(field.type)?'number':'text';
      input.step=field.type==='integer'?'1':'any';
      if(field.minimum!=null)input.min=field.minimum/displayScale;
      if(field.maximum!=null)input.max=field.maximum/displayScale;
        input.value=value==null?'':uniform?value[0]??'':complex?JSON.stringify(value):String(input.type==='number'?value/displayScale:value);
    }
      if((field.minimum!=null && field.minimum===field.maximum) || options?.length===1){
      input.disabled=true;
      label.append(make('small','当前模型固定值'));
    }
    input.required=field.required;
    const initial=input.value;
    const reset=make('button','恢复默认');reset.type='button';reset.hidden=true;reset.className='parameter-reset';
    let edited=false;
    input.oninput=()=>{edited=true;reset.hidden=false};
    reset.onclick=()=>{
      input.value=initial;input.dispatchEvent(new Event('input',{bubbles:true}));edited=false;reset.hidden=true;
      current?.refreshInstalled?.();input.focus();
    };
    input.name=field.path;label.append(input);
      if(field.input_hint)label.append(make('small',field.input_hint));
    label.append(reset);
    return {label,input,field,get edited(){return edited},read(){
      if(!input.value)return undefined;
        if(uniform)return Array(uniform).fill(input.valueAsNumber);
      if(options || complex){
        let parsed;
        try{parsed=JSON.parse(input.value)}catch{throw Error(field.label+'的格式无效')}
        if(['parameters.values.loads_w','parameters.values.branch_power_limits_w','parameters.values.pdu_branch_power_limits_w','parameters.values.mode_power_w'].includes(field.path) && (!parsed || Array.isArray(parsed) ||
            typeof parsed!=='object' || !Object.values(parsed).every(value=>Number.isFinite(value)&&value>=0)))
          throw Error('各项功率须为不小于 0 的有限数值');
        return parsed;
      }
      return input.type==='number'?input.valueAsNumber*displayScale:input.value;
    }};
  }
  function numberedRowsEditor(draft, control, options){
    const group=make('fieldset');group.className='power-branch-editor';group.dataset.parameterControl='';
    const count=make('select'),countLabel=make('label',options.countLabel),rows=make('div');
    rows.className='data-queue-streams';
    count.name=options.prefix+'-count';
    if(options.fixedRows){
      count.add(new Option('关闭','1'));
      if(options.fixedRows.length)count.add(new Option('启用',String(options.fixedRows.length)));
      else count.disabled=true;
    }else [1,2,3,4].forEach(n=>count.add(new Option(String(n),String(n))));
    const values=structuredClone(installedValue(draft,control.field.path.split('.').pop(),control)||[]);
    const active=options.fixedRows?Boolean(options.fixedRows.length&&values.length):Boolean(values.length);
    count.value=String(active?(options.fixedRows?.length||values.length):1);
    countLabel.append(count);
    const multi=(options.multi||[]).map(key=>draft.fields.get(key).label);
    const write=()=>{
      const configured=values.slice(0,Number(count.value));
      control.input.value=count.value==='1'?'':JSON.stringify(configured);
      control.input.dispatchEvent(new Event('input',{bubbles:true}));
      group.dispatchEvent(new Event('input',{bubbles:true}));
    };
    const render=()=>{
      const size=Number(count.value);
      for(const label of multi)label.hidden=size===1;
      for(const key of options.single)draft.fields.get(key)?.label.toggleAttribute('data-numbered-mode-hidden',size!==1);
      rows.replaceChildren();
      for(let i=0;size>1 && i<size;i++){
        const section=make('fieldset'),grid=make('div');
        grid.className='installed-grid';
        section.append(make('legend',options.itemLabel+' '+(i+1)),grid);
        values[i]??=options.defaults(i);
        options.fields.forEach(([title,min,max,step],column)=>{
          const label=make('label',title),input=make('input');
          input.name=options.prefix+'-'+(i+1)+'-'+column;
          input.type='number';input.step=step||'any';
          if(min!=null)input.min=min;
          if(max!=null)input.max=max;
          input.required=true;input.value=values[i][column];
          input.oninput=()=>{values[i][column]=input.valueAsNumber;write()};
          label.append(input);grid.append(label);
        });
        rows.append(section);
      }
    };
    count.onchange=()=>{render();write()};
    group.append(make('legend',options.title),countLabel,...multi,rows);
    if(options.hint)group.append(make('p',options.hint));
    render();
    return group;
  }
  const numberedRows={
    queue_streams:{
      title:'数据队列',itemLabel:'队列',countLabel:'队列数量',prefix:'data-queue',
      single:['capacity_bits','initial_queue_bits','generated_bps','generated_profile_bps'],
      multi:['queue_scheduler','queue_overflow_policy'],
      defaults:i=>[i+1,1000000,0,1000],
      fields:[['优先级',1,4,1],['容量（bit）',0],['初始积压（bit）',0],['生成速率（bit/s）',0]]
    },
    storage_partitions:{
      title:'存储分区',itemLabel:'分区',countLabel:'分区数量',prefix:'storage-partition',
      single:['capacity_bits','initial_stored_bits','generated_bps','downlink_bps','generated_profile_bps','downlink_profile_bps'],
      defaults:()=>[10000000,0,1000,0],
      fields:[['容量（bit）',0],['初始占用（bit）',0],['写入速率（bit/s）',0],['读取速率（bit/s）',0]]
    },
    station_network:{
      title:'地面站配置',itemLabel:'地面站',countLabel:'地面站数量',prefix:'ground-station',
      single:['ground_lat_deg','ground_lon_deg','ground_alt_m','min_elevation_deg','max_range_m'],
      defaults:i=>[0,i*15,0,5,2000000],
      fields:[['纬度（°）',-90,90],['经度（°）',-180,180],['海拔（m）',0],['最低仰角（°）',0,90],['最大斜距（m）',0]]
    }
  };
  numberedRows.rf_station_network={
    ...numberedRows.station_network,
    single:numberedRows.station_network.single.map(key=>'rf_'+key)
  };
  const groundConfiguration=key=>['rf_station_network','rf_station_windows','rf_station_receivers'].includes(key)||numberedRows.rf_station_network.single.includes(key);
  const installedStorageRows={
    ...numberedRows.storage_partitions,
    single:['storage_capacity_bits','initial_storage_bits'],
    multi:['storage_write_partition','storage_read_partition'],
    fields:[['容量（bit）',0],['初始占用（bit）',0],['写入上限（bit/s）',0],['读取上限（bit/s）',0]]
  };
  const storageRateLimits=['storage_max_write_rate_bps','storage_max_read_rate_bps'];
  const storageConfiguration=key=>['storage_partitions','storage_full_disk_policy',...storageRateLimits].includes(key)||
    installedStorageRows.single.includes(key)||installedStorageRows.multi.includes(key);
  const linkThreshold=key=>key==='rf_required_ebn0_db'||key==='rf_required_margin_db';
  const installedQueueFields=['storage_queue_scheduler','storage_queue_overflow_policy','storage_queue_packet_size_bits'];
  function installedQueueEditor(draft, control){
    const field=draft.fields.get('storage_partitions');
    const partitions=installedValue(draft,'storage_partitions',field)||[];
    const packet=draft.fields.get('storage_queue_packet_size_bits');
    if(packet && !packet.input.value){
      const inherited=installedValue(draft,'storage_queue_packet_size_bits',packet);
      packet.input.placeholder=inherited===undefined?'连续比特流':'沿用单机值 '+inherited;
    }
    return numberedRowsEditor(draft,control,{
      title:'下传队列',itemLabel:'队列与分区',countLabel:'多队列调度',prefix:'installed-queue',
      single:installedStorageRows.multi,multi:installedQueueFields,fixedRows:partitions,
      defaults:i=>[i+1,partitions[i][0],1],
      fields:[['优先级',1,4,1],['队列容量（bit）',0],['载荷分流权重',0,100]],
      hint:partitions.length?'队列与存储分区按编号对应。写入按权重比例分流，读取共享当前地面站的下行链路。':'请先在「星上存储」配置至少两个分区。'
    });
  }
  function recoveryEditor(control){
    const order=control.field.path.endsWith('.pdu_restore_order');
    const group=make('fieldset');group.className='power-branch-editor';group.dataset.parameterControl='';
    const rows=make('div');
    rows.className='pdu-branch-options';
    const reset=make('button','恢复默认');reset.type='button';reset.className='parameter-reset';
    group.append(make('legend',order?'支路恢复顺序':'初始断开的支路'),rows,reset);
    const hint=make('small',order?'按顺序恢复符合供电条件的支路。':'勾选的支路在仿真开始时断开，符合供电条件后参与恢复。平台母线常供。');
    hint.style.gridColumn='1/-1';
    group.insertBefore(hint,reset);
    function save(values){
      control.input.value=JSON.stringify(values);
      control.input.dispatchEvent(new Event('input',{bubbles:true}));
      reset.disabled=false;
    }
    function show(){
      const selected=control.read()||[];
      rows.replaceChildren();
      reset.disabled=!control.edited;
      if(order){
        const priority=[...selected,...protectedBranches.filter(key=>!selected.includes(key))];
        priority.forEach((branch,index)=>{
          const label=make('label','第 '+(index+1)+' 位');
          const select=make('select');
          select.setAttribute('aria-label','第 '+(index+1)+' 位');
          protectedBranches.forEach(key=>select.add(new Option(powerBranches[key],key)));
          select.value=branch;label.append(select);rows.append(label);
          select.onchange=()=>{
            const other=priority.indexOf(select.value);
            [priority[index],priority[other]]=[priority[other],priority[index]];
            save(priority);show();rows.children[index].querySelector('select').focus();
          };
        });
      }else{
        protectedBranches.forEach(branch=>{
          const label=make('label',powerBranches[branch]),check=make('input');
          check.type='checkbox';check.checked=selected.includes(branch);
          label.prepend(check);rows.append(label);
          check.onchange=()=>save(protectedBranches.filter((key,index)=>rows.children[index].querySelector('input').checked));
        });
      }
    }
    reset.onclick=()=>{control.label.querySelector('button').click();show()};
    show();
    return group;
  }
  function powerTableEditor(control, inherited=null){
    const group=make('fieldset');
    group.className='power-branch-editor';
    group.dataset.parameterControl='';
    const key=control.field.path.split('.').at(-1);
    const isLimit=key==='branch_power_limits_w'||key==='pdu_branch_power_limits_w';
    const isMode=key==='mode_power_w';
    const labels=isMode?{nominal:'标称',safe:'安全',standby:'待机',observation:'观测',downlink:'数传'}:powerBranches;
    group.append(make('legend',isMode?'各模式功率（W）':isLimit?'支路功率上限（W）':'支路功率（W）'));
    const rows=new Map();
    for(const [key,name] of Object.entries(labels)){
      const label=make('label',name),input=make('input');
      input.type='number';input.step='any';input.min='0';
      input.placeholder=isLimit?'不限功率':isMode?'沿用默认功率':'沿用装机默认值';
      label.append(input);group.append(label);rows.set(key,input);
    }
    function sync(){
      try{
        const values=control.read()||{};
        const base=inherited?.()||{};
        for(const [key,input] of rows){
          input.value=values[key]??'';
          if(inherited)input.placeholder=base[key]==null?'不限功率':'沿用单机 '+base[key]+' W';
        }
      }catch{/* The advanced field reports malformed input on validation. */}
    }
    for(const [key,input] of rows){
      input.addEventListener('input',event=>{
        event.stopPropagation();
        let values;
        try{values=JSON.parse(control.input.value||'{}')}catch{values={}}
        if(!values || Array.isArray(values) || typeof values!=='object')values={};
        if(input.value==='')delete values[key];
        else values[key]=input.valueAsNumber;
        control.input.value=JSON.stringify(values);
        control.input.dispatchEvent(new Event('input',{bubbles:true}));
      });
    }
    const advanced=make('details');
    advanced.append(make('summary',isMode?'完整模式表与恢复默认':'完整支路表与恢复默认'),control.label);
    group.append(advanced);
    control.input.addEventListener('input',sync);
    group.refresh=()=>{sync();return group};
    sync();
    return group;
  }
  const secondSensors=[
    ['imu','installed_imus','IMU'],['star_tracker','installed_star_trackers','星敏感器'],
    ['magnetometer','installed_magnetometers','磁强计'],['sun_sensor','installed_sun_sensors','粗太阳敏感器']
  ];
  const mountField=/^(?:second_)?(?:(?:imu|star_tracker|magnetometer)_mount_(?:yaw|pitch|roll)_deg|sun_sensor_normal_b_[xyz])$/;
  function renderMounts(body,draft){
    const panel=make('div');panel.className='sensor-mounts';
    const label=make('label','选择装机');const select=make('select');
    select.setAttribute('aria-label','选择装机');label.append(select);
    for(const [sensor,count,name] of secondSensors){
      for(let number=1;number<=(draft.fields.get(count)?.read()??1);number++){
        select.add(new Option(name+' · '+number+' 号',sensor+'/'+number));
      }
    }
    if([...select.options].some(o=>o.value===draft.selectedMount))select.value=draft.selectedMount;
    const card=make('fieldset'),legend=make('legend'),note=make('p'),axes=make('div');
    card.append(legend,note,axes);panel.append(label,card);body.append(panel);
    function show(){
      draft.selectedMount=select.value;
      const [sensor,number]=select.value.split('/');
      const second=number==='2',sun=sensor==='sun_sensor',mag=sensor==='magnetometer';
      legend.textContent=select.selectedOptions[0].textContent+' · 安装姿态';
      note.textContent=sun?'星体系敏感面法线，三个分量组成单位向量。':'星体系到敏感器系，按 Z、Y、X 顺序输入安装角。';
      const normal=drafts.get('component.sun_sensor')?.fields.get('n_hat_b');
      if(sun && !second && normal?.edited)
        note.textContent+=' 当前单机法线为 '+normal.input.value+'，在此编辑的分量优先。';
      if(second)note.textContent+=sun?' 默认与 1 号法线相反；自定义时填写全部三个分量。':mag?' 默认绕 1 号传感器 Z 轴转 180°。':' 空白角度沿用 1 号的对应值。';
      axes.replaceChildren();
      const components=sun?['x','y','z']:['yaw','pitch','roll'];
      components.forEach((axis,i)=>{
        const key=sensor+(sun?'_normal_b_'+axis:'_mount_'+axis+'_deg');
        const c=draft.fields.get((second?'second_':'')+key);
        const title=sun?'法线 '+axis.toUpperCase():['航向角（°）','俯仰角（°）','横滚角（°）'][i];
        c.label.firstChild.textContent=title;
        c.input.setAttribute('aria-label',select.selectedOptions[0].textContent+' '+title);
        if(second){
          const first=installedValue(draft,key,draft.fields.get(key))??(sun&&i===2?-1:0);
          const inherited=sun?-first:mag?(i===0?((first+360)%360)-180:-first):first;
          c.input.placeholder='默认 '+inherited;
        }
        axes.append(c.label);
      });
    }
    select.onchange=show;show();
  }
  function renderCalibration(body,entries,draft){
    const selector=make('select');selector.setAttribute('aria-label','标定对象');
    for(const [prefix,count,name] of secondSensors){
      if(draft.fields.get(count)?.read()===2)selector.add(new Option(name+' 2',prefix));
    }
    if(!selector.length){body.append(make('p','在「姿控装机与定姿」中将敏感器数量设为 2 后，可在此单独标定第二台。'));return}
    const card=make('div');card.className='sensor-calibration';
    function show(){
      card.replaceChildren();
      for(const [key,c] of entries)if(key.startsWith('second_'+selector.value+'_')){
        c.input.placeholder='沿用第一台标定值';card.append(c.label);
      }
    }
    selector.onchange=show;body.append(selector,card);show();
  }
  function renderMagneticBars(body,draft,mounted){
    const panel=make('div');panel.className='sensor-mounts';
    if(!mounted)panel.dataset.parameterControl='';
    const label=make('label','选择磁棒'),select=make('select');
    select.setAttribute('aria-label','选择磁棒');
    for(const unit of [1,2,3])select.add(new Option(unit+' 号磁棒',unit));
    select.value=draft.selectedMagneticBar||'1';
    label.append(select);
    const card=make('fieldset'),legend=make('legend'),grid=make('div');
    card.append(legend,grid);panel.append(label,card);body.append(panel);
    const prefix=mounted?'magnetic_bar_':'bar_';
    function update(){
      const unit=select.value;
      draft.selectedMagneticBar=unit;
      legend.textContent=select.selectedOptions[0].textContent;
      const axisKey=prefix+'axis_'+unit,polarityKey=prefix+'polarity_'+unit;
      const controls=[axisKey,polarityKey].map(key=>draft.fields.get(key));
      const alignment=[0,0,0];alignment[Number(unit)-1]=1;
      const source=mounted?drafts.get('component.mtb')?.fields:null;
      const axis=source?.get('bar_axis_'+unit)?.read();
      controls[0].input.placeholder=JSON.stringify(axis??alignment);
      const inheritedPolarity=source?.get('bar_polarity_'+unit)?.read();
      if(controls[1].input.options[0].value===''){
        controls[1].input.options[0].textContent=(mounted?'沿用单机值 · ':'默认 · ')+
          (inheritedPolarity==='reversed'?'反向':'正向');
      }
      if(mounted){
        const component='xyz'[Number(unit)-1];
        for(const field of ['limit','initial']){
          const key='magnetic_bar_'+field+'_am2_'+component,c=draft.fields.get(key);
          c.label.firstChild.textContent=field==='limit'?'磁矩上限（A·m²）':'初始磁矩（A·m²）';
          const value=installedValue(draft,key,c);
          c.input.placeholder=String(value??(field==='limit'?draft.fields.get('magnetic_bar_limit_am2').read():0));
          controls.push(c);
        }
      }
      grid.replaceChildren(...controls.map(c=>c.label));
    }
    select.onchange=update;update();
    if(mounted){
      const commonLimit=draft.fields.get('magnetic_bar_limit_am2');
      commonLimit.label.firstChild.textContent='磁棒默认磁矩上限（A·m²）';
      panel.append(commonLimit.label,draft.fields.get('magnetic_bar_lag_s').label);
      for(const key of ['magnetic_unloading_installed','magnetic_unloading_gain_per_s']){
        const field=draft.fields.get(key);
        if(field)panel.append(field.label);
      }
    }
  }
  function renderCmg(body,draft){
    const label=make('label','选择 CMG'),select=make('select');
    for(let i=0;i<4;i++)select.add(new Option((i+1)+' 号 CMG',i));
    select.value=String(draft.selectedCmg??0);label.append(select);
    const panel=make('div');panel.className='sensor-mounts';
    const card=make('fieldset'),heading=make('legend'),grid=make('div');
    card.append(heading,grid);panel.append(card);
    const hint=make('p',draft.fields.get('active_attitude_actuator')?.read()==='cmg_pyramid'||
      draft.fields.get('adcs_actuator_installation')?.read()==='wheels_and_cmg'
      ?'当前已装机四台 CMG。留空的参数沿用单机值。'
      :'请在「装机数量与定姿」中选择「反作用轮组与四机 CMG」以同时装机。');
    body.append(label,panel);card.insertBefore(hint,grid);
    function show(){
      draft.selectedCmg=Number(select.value);heading.textContent=select.selectedOptions[0].text;grid.replaceChildren();
      for(const key of ['wheel_inertia_kg_m2','wheel_speed_rad_s','initial_gimbal_angle_rad','gimbal_rate_limit_rad_s','wheel_speed_limit_rad_s',
                        'gimbal_travel_limit_rad','gimbal_accel_limit_rad_s2','gimbal_drive_torque_limit_nm','gimbal_inertia_kg_m2']){
        const field=draft.fields.get('cmg_'+select.value+'_'+key);
        const shared='cmg_'+key;
        const inherited=installedValue(draft,shared,draft.fields.get(shared));
        field.input.placeholder=inherited==null?'沿用模型默认值':'沿用单机值 '+inherited;
        grid.append(field.label);
      }
    }
    select.onchange=show;show();
  }
  function renderThrusters(body,draft){
    const count=draft.fields.get('propulsion_thruster_count');
    const label=make('label','选择装机'),select=make('select');
    select.setAttribute('aria-label','选择推力器');label.append(select);
    const panel=make('div');panel.className='sensor-mounts';
    const card=make('fieldset'),heading=make('legend'),grid=make('div');
    card.append(heading,grid);panel.append(card);body.replaceChildren(count.label,label,panel);
    function show(){
      const index=Number(select.value);draft.selectedThruster=index;
      heading.textContent='推力器 · '+(index+1)+' 号';grid.replaceChildren();
      for(const [suffix,title,unit] of [['thrust_n','额定推力','N'],['isp_s','比冲','s'],
          ...thrusterTransients.map(([key,title])=>[key,title,'s']),
          ...[...'xyz'].map(a=>['location_b_'+a+'_m','安装位置 '+a.toUpperCase(),'m']),
          ...[...'xyz'].map(a=>['direction_b_'+a,'推力方向 '+a.toUpperCase(),''])]){
        const c=draft.fields.get('propulsion_thruster_'+index+'_'+suffix);
        c.label.firstChild.textContent=title+(unit?'（'+unit+'）':'');
        c.input.setAttribute('aria-label',heading.textContent+' '+title);
        if(['thrust_n','isp_s'].includes(suffix) || thrusterTransients.some(([key])=>key===suffix)){
          const key='propulsion_'+suffix,shared=draft.fields.get(key);
          c.input.placeholder='沿用单机值 '+(installedValue(draft,key,shared)??0);
        }
        grid.append(c.label);
      }
    }
    function refresh(){
      select.replaceChildren();
      const installed=Math.max(0,Math.min(2,Math.trunc(count.read()||0)));
      for(let i=0;i<installed;i++)select.add(new Option('推力器 · '+(i+1)+' 号',i));
      panel.hidden=!installed;
      if(installed){select.value=String(Math.min(draft.selectedThruster||0,installed-1));show()}
    }
    select.onchange=show;body.oninput=e=>{if(e.target===count.input)refresh()};
    refresh();
  }
  function renderSchedule(body,key,c,draft){
    const pulse=key==='pulse_schedule';
    const count=pulse?(draft.fields.get('propulsion_thruster_count')?.read()??2):1;
    const rows=c.read()||[];
    const panel=make('div');panel.className='schedule-editor';
    const hint=make('p',pulse?'每行按编号设置各台点火时长。空表优先沿用单机页已编辑的脉冲指令，其余情况使用单次点火设置。':'在指定仿真时刻切换任务模式。首次切换前沿用初始模式。');
    const list=make('div'),add=make('button',pulse?'添加点火':'添加模式切换');
    add.type='button';panel.append(hint,list,add);body.append(panel);
    function save(){c.input.value=JSON.stringify(rows);c.input.dispatchEvent(new Event('input'));invalidate()}
    function draw(){
      list.replaceChildren();
      rows.forEach((row,i)=>{
        const line=make('fieldset');line.append(make('legend',pulse?'点火 '+(i+1):'切换 '+(i+1)));
        const columns=pulse?Math.max(count+1,row.length):2;
        for(let col=0;col<columns;col++){
          const title=col===0?'开始时间（s）':pulse?col+' 号时长（s）':'任务模式';
          const label=make('label',title);
          const input=make(!pulse&&col===1?'select':'input');
          input.setAttribute('aria-label',title);
          if(input.tagName==='SELECT'){
            ['待机','观测','数传','安全'].forEach((mode,code)=>input.add(new Option(mode,code)));
          }else{input.type='number';input.step='any';input.min='0'}
          input.value=col>=row.length&&pulse?0:row[col]??'';
          input.oninput=()=>{row[col]=input.value===''?null:Number(input.value);save()};
          label.append(input);line.append(label);
        }
        const remove=make('button','删除');remove.type='button';remove.setAttribute('aria-label','删除第 '+(i+1)+' 行');
        remove.onclick=()=>{rows.splice(i,1);save();draw();add.focus()};line.append(remove);list.append(line);
      });
    }
    add.onclick=()=>{
      const last=rows.at(-1),step=draft.times.get('step_s')?.read()||1;
      const next=last?Math.ceil((Number(last[0])+(pulse?Math.max(step,...last.slice(1)):step))/step-1e-9)*step:(pulse?step:0);
      rows.push(pulse?[next,step,...Array(count-1).fill(0)]:[next,0]);save();draw();list.lastElementChild.querySelector('input').focus();
    };
    draw();
  }
  function renderStationWindows(body,control,initial=control.read()){
    const rows=structuredClone(initial||[]), panel=make('div'), list=make('div'), add=make('button','添加可用窗口');
    panel.className='schedule-editor';
    add.type='button';
    panel.append(make('p','未添加窗口的地面站全程可用。已添加窗口的地面站仅在所列时段可用，包含开始时刻，不包含结束时刻。'),list,add);
    body.append(panel);
    const save=()=>{
      control.input.value=rows.length?JSON.stringify(rows):'';
      control.input.dispatchEvent(new Event('input',{bubbles:true}));
      invalidate();
    };
    const stationCount=()=>Number(body.querySelector('[name="ground-station-count"]')?.value||1);
    const draw=()=>{
      list.replaceChildren();
      rows.forEach((row,index)=>{
        const line=make('fieldset');
        line.append(make('legend','窗口 '+(index+1)));
        for(const [column,title] of ['地面站','开始时间（s）','结束时间（s）'].entries()){
          const label=make('label',title), input=make(column===0?'select':'input');
          input.name='station-window-'+(index+1)+'-'+column;
          if(column===0){
            for(let station=1;station<=stationCount();station++)input.add(new Option(station+' 号地面站',String(station)));
            if(row[column]>stationCount())input.add(new Option(row[column]+' 号地面站（未配置）',String(row[column])));
          }else{input.type='number';input.min='0';input.step='any'}
          input.value=row[column]??'';
          input.oninput=()=>{row[column]=input.value===''?null:Number(input.value);save()};
          label.append(input);line.append(label);
        }
        const remove=make('button','删除');remove.type='button';remove.setAttribute('aria-label','删除窗口 '+(index+1));
        remove.onclick=()=>{rows.splice(index,1);save();draw();add.focus()};
        line.append(remove);list.append(line);
      });
    };
    add.onclick=()=>{rows.push([1,0,null]);save();draw();list.lastElementChild.querySelector('select').focus()};
    body.onchange=event=>{if(event.target.name==='ground-station-count')draw()};
    draw();
  }
  function renderStationReceivers(body,control,initial=control.read()){
    const entries=structuredClone(initial||{}), panel=make('section'), line=make('fieldset');
    const select=make('select'), label=make('label','选择地面站'), fields=make('div');
    const clear=make('button','恢复本站默认值');
    panel.className='schedule-editor';fields.className='installed-grid';
    select.name='receiver-station-select';clear.type='button';
    label.append(select);
    line.append(make('legend','接收设备'),label,clear);
    panel.append(line,fields,make('p','留空的参数沿用当前模型默认值。修改一站只覆盖该站。'));
    body.append(panel);
    const save=()=>{
      control.input.value=Object.keys(entries).length?JSON.stringify(entries):'';
      control.input.dispatchEvent(new Event('input',{bubbles:true}));
      invalidate();
    };
    const draw=()=>{
      const station=select.value, selected=entries[station]||{};
      clear.disabled=!Object.hasOwn(entries,station);
      fields.replaceChildren();
      for(const [key,title] of [
        ['frequency_hz','接收中心频率（Hz）'],['bandwidth_hz','接收带宽（Hz）'],
        ['gain_dbi','接收天线峰值增益（dBi）'],['noise_temp_k','接收机等效噪声温度（K）'],
      ]){
        const caption=make('label',title),input=make('input');
        input.type='number';input.step='any';input.min=key==='gain_dbi'?'9':'0';
        input.name='receiver-'+station+'-'+key;
        input.placeholder='沿用默认值';
        input.value=selected[key]??'';
        input.oninput=()=>{
          if(input.value==='')delete selected[key];
          else selected[key]=input.valueAsNumber;
          if(Object.keys(selected).length)entries[station]=selected;
          else delete entries[station];
          clear.disabled=!Object.hasOwn(entries,station);
          save();
        };
        caption.append(input);fields.append(caption);
      }
    };
    const refresh=()=>{
      const current=select.value, count=Number(body.querySelector('[name="ground-station-count"]')?.value||1);
      select.replaceChildren();
      for(let n=1;n<=count;n++)select.add(new Option(n+' 号地面站',String(n)));
      for(const n of Object.keys(entries))if(Number(n)>count)select.add(new Option(n+' 号地面站（未配置）',n));
      if([...select.options].some(option=>option.value===current))select.value=current;
      draw();
    };
    clear.onclick=()=>{delete entries[select.value];save();refresh()};
    select.onchange=draw;
    const prior=body.onchange;
    body.onchange=event=>{prior?.(event);if(event.target.name==='ground-station-count')refresh()};
    refresh();
  }
  function renderThermalConnections(body, control, destinationField){
    const nodes=destinationField.enum, names=destinationField.enum_labels;
    const pairKey=(a,b)=>[a,b].sort().join(':');
    const values=Object.fromEntries(Object.entries(control.read()||{}).map(([key,value])=>[pairKey(...key.split(':')),value]));
    const panel=make('fieldset'),from=make('select'),to=make('select'),conductance=make('input'),summary=make('dl');
    panel.className='schedule-editor';
    panel.append(make('legend','节点间热导'));
    for(const [title,input,name] of [['节点 A',from,'thermal-link-from'],['节点 B',to,'thermal-link-to'],
      ['热导（W/K）',conductance,'thermal-link-conductance']]){
      const label=make('label',title); input.name=name; label.append(input); panel.append(label);
    }
    for(const select of [from,to])for(const node of nodes)select.add(new Option(names[node],node));
    from.value='electronics';to.value='payload';
    conductance.type='number';conductance.step='any';conductance.min='0';
    conductance.placeholder='沿用该连接的默认热导';
    const reset=make('button','恢复当前连接默认值');reset.type='button';reset.className='parameter-reset';
    panel.append(reset,make('small','填写 0 断开连接，清空输入沿用默认。热量从温度较高的节点流向温度较低的节点。'),summary);
    body.append(panel);
    const showValues=()=>{
      summary.replaceChildren();
      for(const [key,value] of Object.entries(values)){
        const [a,b]=key.split(':');
        summary.append(make('dt',names[a]+' — '+names[b]),make('dd',value+' W/K'));
      }
    };
    const refresh=()=>{
      for(const option of to.options)option.disabled=option.value===from.value;
      if(to.value===from.value)to.value=nodes.find(node=>node!==from.value);
      const key=pairKey(from.value,to.value);
      conductance.value=values[key]??'';
      reset.hidden=!Object.hasOwn(values,key);
    };
    const save=()=>{
      const key=pairKey(from.value,to.value);
      if(conductance.value==='')delete values[key];
      else values[key]=conductance.valueAsNumber;
      control.input.value=Object.keys(values).length?JSON.stringify(values):'';
      control.input.dispatchEvent(new Event('input',{bubbles:true}));
      invalidate();showValues();
      reset.hidden=!Object.hasOwn(values,key);
    };
    from.onchange=to.onchange=refresh;conductance.oninput=save;
    reset.onclick=()=>{conductance.value='';save();conductance.focus()};
    refresh();showValues();
  }
  async function loadDraft(obj,backend){
    const id=obj.object_id;
    let draft=backend?backendDrafts.get(id+":"+backend):drafts.get(id);
    if(!draft){
      const schema=(await json('/forms/capabilities/'+encodeURIComponent(obj.execution_capability_id)+(backend?'?physics_backend='+encodeURIComponent(backend):''))).form_schema;
      if(!backend && drafts.has(id))return drafts.get(id);
      const base=schema.default_form, fields=new Map(), times=new Map();
      for(const field of schema.fields){
        const key=field.path.replace(/^(?:parameters\.values|simulation)\./,'');
        if(field.path.startsWith('parameters.values.')){
          const shared=['whole_spacecraft','subsystem.adcs'].includes(id) && (wheelSetting(key) || /^rw_.*friction/.test(key) || cmgInstallation.test(key) || magneticBarInstallation.test(key));
          let displayField=id==='component.reaction_wheel' && key==='damping_nms'
            ? {...field,label:'轴承黏性摩擦系数',unit:'N·m·s/rad'}
            : field;
          if(id==='subsystem.payload' && key==='mode'){
            const value=base.parameters.values.mode ?? 'observation';
            displayField={...field,default:value,enum:[...new Set(['observation','standby',value])],
              enum_labels:{observation:'观测',standby:'待机',payload:'载荷工作',NOMINAL_OBSERVATION:'标称观测'}};
          }
          const value=base.parameters.values[key] ?? displayField.default;
          // Identical installed hardware controls are shared across both parent models.
          const hardwareID=!id.startsWith('component.') && Object.values(hardwareFields).some(pattern=>pattern.test(key))
            ? JSON.stringify([key,value,field.type,field.unit,field.minimum,field.maximum,field.enum]) : null;
          const sensorInstallation=['whole_spacecraft','subsystem.adcs'].includes(id) &&
            (/^installed_(imus|star_trackers|magnetometers|sun_sensors)$/.test(key) ||
             mountField.test(key) || /^second_(imu|star_tracker|magnetometer|sun_sensor)_/.test(key));
          const propulsionHardware=['whole_spacecraft','subsystem.propulsion'].includes(id) &&
            (key.startsWith('propulsion_thruster_') || key==='pulse_schedule');
          const binding=(shared||sensorInstallation||propulsionHardware||key==='power_sink_branch')?key:hardwareID;
          const scaleCarrier=id==='component.link_budget' && key==='freq_hz';
          const c=installed.get(binding) || (scaleCarrier?control(displayField,value,1e9,'GHz'):control(displayField,value));
          if(binding)installed.set(binding,c);
          fields.set(key,c);
        }else if(['simulation.duration_s','simulation.step_s','simulation.sample_s'].includes(field.path)){
          times.set(key,control(field,base.simulation[key]));
        }
      }
      draft={base,fields,times,obj,sections:schema.sections,recording:recordingFields(id,schema),outputs:schema.outputs?.trace_options||[],profiles:schema.backend_profiles||[],
        eventCatalog:schema.event_catalog,events:[]};
      if(draft.profiles.length)backendDrafts.set(id+":"+fields.get("physics_backend").read(),draft);
      if(!backend)drafts.set(id,draft);
    }
    return draft;
  }
  async function deviceSettings(draft,ticket){
    const obj=draft.obj,device=obj.object_id.split('.').pop();
    // These models expose their shared settings in their primary configuration area.
    if(device==='transmitter'||device==='link_budget')return;
    if(!deviceFields[device] && !hardwareFields[device])return;
    const scopes=window.studioObjects.filter(o=>[installationScope(obj),'whole_spacecraft'].includes(o.object_id));
    const parents=await Promise.all(scopes.map(scope=>loadDraft(scope)));
    if(ticket!==revision)return;
    const details=make('details');details.className='installed-settings';
    details.append(make('summary','装机参数'));
    if(device==='solar_panel')details.append(make('p','额定功率是参考太阳辐照度下、转换效率作用前的入射功率。等效面积（m²）= 额定功率（W）/ 1367。正入射、全光照时，输出功率等于入射功率乘以转换效率。'));
    if(device==='pdu')details.append(make('p','上层采用已编辑的支路值。加热器单机的额定功率优先。'));
    if(device==='thermal_node')details.append(make('p','热控分系统的母线节点使用质量与比热的乘积作为热容。整星使用载荷节点的质量、比热、表面积及光热物性。'));
    const entries=new Map(),groups=new Map(),updates=[];
    for(const parent of parents){
      for(const [key,c] of parent.fields){
        if(deviceOwner(parent,key)?.object_id!==obj.object_id)continue;
        if(!entries.has(c))entries.set(c,{key,parent,names:[]});
        entries.get(c).names.push(parent.obj.name_zh);
      }
    }
    if(!entries.size)return;
    if([...entries.values()].some(({key})=>draft.fields.has(deviceFields[device]?.[key]))){
      details.append(make('p','修改本页的共用物理参数后，上层仿真采用新值。恢复默认后，各模型使用自己的默认值。'));
    }
    for(const [c,{key,parent,names}] of entries){
      const scope=names.join('、');
      if(!groups.has(scope)){
        const section=make('details'),grid=make('div');grid.className='installed-grid';
        section.append(make('summary',scope),grid);details.append(section);groups.set(scope,grid);
      }
      const grid=groups.get(scope);
      const source=draft.fields.get(deviceFields[device]?.[key]);
      if(source && !source.input.disabled){
        const row=make('div'),value=make('output');
        row.className='installed-readout';
        const update=()=>{
          try{
            const reading=installedValue(parent,key,c);
            value.textContent=reading==null?'沿用仿真默认值':
              recoveryFields.slice(0,2).includes(key)?(reading.map(branch=>powerBranches[branch]).join(' → ')||'无'):
              [displayValue(c.field,reading),displayUnit(c.field.unit)].filter(Boolean).join(' ');
          }
          catch(e){value.textContent=e.message}
        };
        row.append(make('span',c.field.label),value);grid.append(row);update();updates.push(update);
      }else grid.append(c.label);
    }
    details.ontoggle=()=>updates.forEach(update=>update());
    draft.refreshInstalled=()=>updates.forEach(update=>update());
    if(details.children.length>1)return details;
  }
  function installedValue(draft,key,control,report){
    const local=()=>{
      const value=control.read();
      if(control.edited && value!==undefined)report?.('override');
      return value;
    };
    const inherited=(value,device)=>{
      report?.('inherited',device);
      return value;
    };
    if(magneticBarInstallation.test(key) && control.edited && control.input.value!=='')return local();
    if(key==='storage_queue_packet_size_bits' && control.edited && control.input.value!=='')return local();
    if(transmitterControl(key) && control.edited && control.input.value!=='')return local();
    if((groundConfiguration(key)||storageConfiguration(key)||linkThreshold(key)) && control.edited &&
        (!storageRateLimits.includes(key)||control.input.value!==''))return local();
    if(key==='pdu_branch_power_limits_w'){
      const single=drafts.get('component.pdu')?.fields.get('branch_power_limits_w');
      const shared=single?.edited?single.read():undefined;
      const override=control.read();
      if(shared||override){
        const inherits=Object.keys(shared??{}).some(branch=>!Object.hasOwn(override??{},branch));
        const overrides=Object.keys(override??{}).length>0;
        if(inherits)report?.(overrides?'mixed':'inherited',deviceOwner(draft,key));
        else if(overrides)report?.('override');
        return {...shared,...override};
      }
      return undefined;
    }
    if(draft.obj.object_id==='subsystem.eps' && control.edited && control.input.value!=='')return local();
    const owner=deviceOwner(draft,key);
    if(owner){
      if(['rw_coulomb_friction_nm','rw_viscous_friction_nms'].includes(key)){
        const mode=draft.fields.get('rw_friction_mode');
        if(mode?.read()==='per_wheel' || (mode?.edited && mode.read()==='disabled')){
          report?.('linked');
          return 0;
        }
      }
      const component=drafts.get(owner.object_id);
      if(key==='heater_power_w' || key==='battery_heater_power_w'){
        const heater=drafts.get('component.heater')?.fields.get('max_power_w');
        if(heater?.edited && heater.input.value!==''){
          if(!heater.input.checkValidity() || heater.read()>(control.field.maximum??Infinity))throw Error('加热器功率超过模型范围');
          return inherited(heater.read(),window.studioObjects.find(obj=>obj.object_id==='component.heater'));
        }
      }
      if(key==='bus_thermal_capacity_j_k'){
        const mass=component?.fields.get('mass_kg'),heat=component?.fields.get('specific_heat_j_per_kg_k');
        if(mass?.edited || heat?.edited){
          if(!mass.input.checkValidity() || !heat.input.checkValidity())throw Error('节点质量或比热超出允许范围');
          return inherited(mass.read()*heat.read(),owner);
        }
      }
      const source=component?.fields.get(deviceFields[owner.object_id.split('.').pop()]?.[key]);
      if(source?.edited && !source.input.checkValidity())throw Error(owner.name_zh+'的'+control.field.label+'输入无效');
      if(source?.edited && source.input.value!==''){
        let value=source.read();
        if(['heater_initial_on','radiator_normal_b','payload_sensor_boresight_b','payload_sensor_target_direction_b',
          'power_sink_mode_power_w','rf_station_network','rf_station_windows','rf_station_receivers',
          'storage_partitions','storage_full_disk_policy','rf_modcod_mode'].includes(key) ||
          /^rf_antenna_(transmit_band_hz|measured_pattern|polarization|peer_polarization)$/.test(key) ||
          magneticBarGeometry.test(key) || recoveryFields.slice(0,2).includes(key))return inherited(value,owner);
        if(key==='initial_bus_temp_c'||key==='heater_setpoint_c')value-=273.15;
        if(key==='solar_panel_area_m2')value/=1367; // Same reference flux as SolarPanelNativeConfig.
        if(owner.object_id==='component.pdu' && source.field.path.endsWith('.loads_w')){
          const channel=key==='downlink_power_w'?'comm':key==='battery_heater_power_w'?'heater':key.split('_')[0];
          if(!value || Array.isArray(value) || typeof value!=='object')throw Error('配电负载须为支路功率对象');
          if(!Object.hasOwn(value,channel))return local();
          value=value[channel];
        }
        if(/^sun_sensor_normal_b_[xyz]$/.test(key) && control.edited && control.input.value!=='')return local();
        if(key==='sun_sensor_fov_deg')value=value*180/Math.PI;
        if(key==='magnetometer_scale_factor'){
          if(!Array.isArray(value)||value.length!==3||!value.every(v=>v===value[0]))
            throw Error('装机磁强计使用统一比例系数，请将单机三轴比例设为相同值');
          value=value[0];
        }
        if(/^(magnetometer_bias_tesla|sun_sensor_normal_b)_[xyz]$/.test(key)){
          if(!Array.isArray(value)||value.length!==3||!value.every(Number.isFinite))
            throw Error(control.field.label+'需要三个有限数值');
          value=value['xyz'.indexOf(key.slice(-1))];
        }
        if((/^imu_(gyro|accel)_/.test(key) || /^magnetic_bar_(limit|initial)_am2_[xyz]$/.test(key)) && Array.isArray(value)){
          if(value.length!==3 || !value.every(Number.isFinite))throw Error(control.field.label+'需要三个有限数值');
          if(key.endsWith('_scale'))return inherited(value,owner);
          value=value['xyz'.indexOf(key.slice(-1))];
        }
        if(Array.isArray(value) && value.length!==1)throw Error(owner.name_zh+'的'+control.field.label+'需要单个装机值');
        const scalar=Array.isArray(value)?value[0]:value;
        if(typeof scalar!=='number' || !Number.isFinite(scalar) || scalar< (control.field.minimum??-Infinity) ||
            scalar>(control.field.maximum??Infinity))throw Error(owner.name_zh+'的'+control.field.label+'超出当前模型允许范围');
        return inherited(scalar,owner);
      }
    }
    return local();
  }
  function bindTransmitterControls(draft,entries,installed){
    const mode=draft.fields.get('rf_modcod_mode'),profile=draft.fields.get('rf_modcod_profile');
    const dependent=entries.filter(([key])=>transmitterControl(key)||key.startsWith('receiver_cn0_'));
    const value=(key,c=draft.fields.get(key))=>(c&&(installed?installedValue(draft,key,c):c.read()))??
      draft.base.parameters.values[key];
    const refresh=()=>{
      const selected=value('rf_modcod_mode',mode),limit=value('rf_modcod_profile',profile);
      const recordPacket=selected!=='legacy'&&value('rf_waveform_enabled')===true&&value('rf_fec_delivery_enabled')===true;
      if(profile)profile.label.firstChild.textContent=selected==='fixed'?'固定档位':
        selected==='adaptive'?'最高档位':'调制档位';
      for(const [key,control] of dependent){
        const index=transmitterThresholds.indexOf(key)+1;
        const inactive=(key.startsWith('rf_modcod_')&&key!=='rf_modcod_mode'||key.startsWith('receiver_cn0_'))&&
          (selected==='legacy'||(key==='rf_modcod_upgrade_margin_db'&&selected!=='adaptive')||
            (index>0&&(selected==='fixed'?index!==limit:index>limit)));
        control.label.toggleAttribute('data-transmitter-mode-hidden',(installed&&inactive)||
          (key==='downlink_waveform_packet_sequence'&&!recordPacket));
        if(!installed){
          control.input.disabled=inactive;
          control.label.toggleAttribute('data-transmitter-inactive',inactive);
          for(const reset of control.label.querySelectorAll('.parameter-reset'))reset.disabled=inactive;
          continue;
        }
        const inherited=value(key,control);
        const single=drafts.get('component.transmitter')?.fields.get(key);
        let automatic=control.input.querySelector('[data-transmitter-inheritance]');
        if(single?.edited && single.input.value!=='' && control.input.tagName==='SELECT'){
          if(!automatic){
            automatic=new Option('','');
            automatic.dataset.transmitterInheritance='';
            control.input.prepend(automatic);
          }
          automatic.textContent='沿用单机 · '+displayValue(control.field,single.read());
          if(!control.edited)control.input.value='';
          continue;
        }
        if(automatic){
          const selected=automatic.selected;
          automatic.remove();
          if(selected)control.input.value=JSON.stringify(draft.base.parameters.values[key]);
        }
        if(!control.inheritanceHint){
          control.inheritanceHint=make('small');
          control.label.append(control.inheritanceHint);
        }
        control.inheritanceHint.textContent=inherited!==control.read()?'沿用单机 · '+displayValue(control.field,inherited):'';
        control.inheritanceHint.hidden=!control.inheritanceHint.textContent;
      }
    };
    for(const [,control] of dependent){
      if(!control.refreshTransmitter)control.input.addEventListener('input',()=>queueMicrotask(()=>control.refreshTransmitter()));
      control.refreshTransmitter=refresh;
    }
    refresh();
  }
  window.configureObjectCreation=async (route,backend)=>{
    const ticket=++revision;
    current=null;physical.oninput=invalidate;physical.onchange=null;get('objectCreate').disabled=true;physical.replaceChildren();
    const [sys,part]=(route||'').split('/');
    const id=part?'component.'+(part==='wheel'?'reaction_wheel':part):sys==='orbit_environment'?sys:sys?'subsystem.'+sys:'whole_spacecraft';
    const monitor=get('resumeLiveMonitor');
    const mode=['limited','continuous'].find(mode=>sessionStorage.getItem('studio.live.whole_spacecraft.'+(mode==='continuous')));
    monitor.hidden=Boolean(sys)||!mode;
    if(mode)monitor.href='#live/'+(sessionStorage.getItem('studio.live.whole_spacecraft.monitorMode')||mode);
    const box=get('objectPhysics');
    box.querySelector('.installed-settings')?.remove();
    box.open=true;box.hidden=!part;get('editModelParameters').hidden=Boolean(part);
    try{
      await window.loadStudioModelTree();
      const obj=window.studioObjects.find(row=>row.object_id===id);
      if(ticket!==revision)return;
      if(!obj?.execution_capability_id)throw Error('当前对象尚无独立运行模型');
      const draft=await loadDraft(obj,backend);
      if(ticket!==revision)return;
      drafts.set(id,draft);current=draft;
      const fields=[...draft.fields].filter(([key])=>key!=='physics_backend');
      if(part){
        if(['transmitter','link_budget'].includes(part)){
          const linkBudget=window.studioObjects.find(row=>row.object_id==='component.link_budget');
          if(linkBudget)draft.linkBudget=await loadDraft(linkBudget);
          const parents=await Promise.all(window.studioObjects
            .filter(row=>['subsystem.comm_data','whole_spacecraft'].includes(row.object_id))
            .map(row=>loadDraft(row)));
          if(draft.linkBudget)draft.linkBudget.installedReading=(scope,key)=>{
            const route=parents.find(parent=>parent.obj.object_id===scope);
            const binding=Object.entries(deviceFields.link_budget).find(([,source])=>source===key)?.[0];
            const field=route?.fields.get(binding);
            return (field?installedValue(route,binding,field):undefined) ??
              (key==='freq_hz'?route?.fields.get('downlink_frequency_hz')?.read():undefined);
          };
          if(ticket!==revision)return;
        }
        const settings=await deviceSettings(draft,ticket);
        if(ticket!==revision)return;
        if(settings){
          box.append(settings);
          physical.oninput=()=>{invalidate();draft.refreshInstalled()};
        }
        for(const [key,c] of fields)c.label.dataset.wheelGroup=/damping|friction/.test(key)?'2':/inertia|speed/.test(key)?'0':/torque|motor|deadband/.test(key)?'1':'2';
        if(['transmitter','link_budget'].includes(part)){
          for(const [,c] of fields)c.label.firstChild.textContent=c.label.firstChild.textContent.replace(/^(发射机|链路预算)\s*·\s*/,'');
        }
        physical.replaceChildren(...fields.filter(([key])=>!['queue_scheduler','queue_overflow_policy','rf_station_windows','rf_station_receivers'].includes(key) &&
          !(part==='mtb' && magneticBarGeometry.test(key)))
          .map(([key,c])=>numberedRows[key]?(c.editor??=numberedRowsEditor(draft,c,numberedRows[key])):recoveryFields.slice(0,2).includes(key)?
          (c.editor??=recoveryEditor(c)):['loads_w','branch_power_limits_w','mode_power_w'].includes(key)?
            (c.editor??=powerTableEditor(c)):c.label));
        if(part==='mtb')renderMagneticBars(physical,draft,false);
        if(part==='transmitter')bindTransmitterControls(draft,fields,false);
        if(part==='ground_station'){
          renderStationWindows(physical,draft.fields.get('rf_station_windows'));
          const rx=draft.fields.get('rf_station_receivers');
          renderStationReceivers(physical,rx);
          physical.append(make('small','链路试验使用固定参考信号（2.2 GHz、1 MHz、1 W、发射增益 8 dBi、200 kbit/s，所需 Eb/N₀ 为 5 dB）。'));
        }
        if(draft.profiles.length){
          const selector=draft.fields.get('physics_backend');
          physical.prepend(selector.label);
          const switchBackend=()=>{
            const selected=selector.read(),previous=draft.base.parameters.values.physics_backend;
            if(selected===previous)return;
            selector.input.value=JSON.stringify(previous);
            invalidate();spacecraftStudio.openView(route,null,selected);
          };
          selector.input.onchange=switchBackend;
          selector.input.oninput=()=>{};
          selector.label.querySelector('button').hidden=true;
        }
        if(part==='wheel'){
          const friction=draft.fields.get('damping_nms');
          if(friction)physical.prepend(friction.label);
          const readout=make('output');readout.className='wheel-readout';readout.dataset.wheelGroup='0';
          function updateMomentum(){
            try{
              const inertia=draft.fields.get('wheel_inertia_kg_m2').read();
              const speed=draft.fields.get('initial_wheel_speeds_rad_s').read();
              const momentum=inertia*speed;
              readout.textContent=Number.isFinite(momentum)&&!Array.isArray(inertia)&&!Array.isArray(speed)?
                '初始角动量　'+Number(momentum.toPrecision(6))+' N·m·s':'初始角动量　—';
            }catch{readout.textContent='初始角动量　—'}
          }
          physical.append(readout);physical.oninput=()=>{invalidate();updateMomentum();draft.refreshInstalled?.()};updateMomentum();
        }
      }else{
        get('physicsBody').append(box);box.hidden=false;
        const picker=make('select');picker.setAttribute('aria-label','参数类别');
        const body=make('section');physical.replaceChildren(picker,body);
        const groups=new Map();
        const devices=new Map();
        for(const [key,c] of fields){
          const owner=deviceOwner(draft,key);
          if(owner && !mountField.test(key)){
            devices.set(owner.object_id,owner);
            if(owner.object_id==='component.power_sink')continue;
            if(id!=='subsystem.eps' && !groundConfiguration(key) && !storageConfiguration(key) && !linkThreshold(key) && !transmitterControl(key) &&
                !magneticBarInstallation.test(key))continue;
            c.input.title='本页修改后优先用于当前模型';
          }
          const registered=draft.sections.find(s=>s.field_paths?.includes(c.field.path));
          if(id==='whole_spacecraft' && wheelSetting(key))continue;
          const instance=wheelSetting(key);
          const downlink=linkThreshold(key) ||
            /^downlink_(packet_size_bits|max_retransmissions|feedback_delay_s|retransmission_timeout_s|window_size|fail_first_sequence|lose_first_ack_sequence|ground_buffer_packets|ground_gap_wait_s|ground_flow_control|window_probe_interval_s|drop_first_window_reopen|missing_sequence)$/.test(key) ||
            (id==='whole_spacecraft' && /^(downlink_|link_|spacecraft_antenna_orientation_b$)/.test(key));
          const epsGroup=id==='subsystem.eps' && (recoveryFields.includes(key)||key==='pdu_branch_power_limits_w'?'配电控制':key==='heater_power_w'?'用电负载':
            /^(battery_(charge|discharge)_efficiency|min_soc|max_soc)$/.test(key)?'蓄电池':null);
          if(installedStorageRows.multi.includes(key)||installedQueueFields.includes(key))continue;
          const transmitter=transmitterControl(key)||registered?.title==='发射机';
          const secondaryReadout=/^second_(?:imu_measurement_|star_tracker_(?:frame_period|exposure_time|output_delay|sun_exclusion_angle)|magnetometer_(?:measurement_range|resolution|noise))/.test(key);
          const name=/^spacecraft_antenna_(mount_|orientation_b$)/.test(key)?'星载天线':/^magnetic_unloading_/.test(key)?'磁力矩器装机':cmgInstallation.test(key)?'CMG 装机' :transmitter?'发射机调制编码':epsGroup|| (thermalNetworkSettings.test(key)?'热网络连接':/^heater_(sensor|target)_node$/.test(key)?'加热器接线':/^power_sink_(branch|mode)$/.test(key)?'功率负载接入':magneticBarInstallation.test(key)?'磁力矩器装机':secondaryReadout?'第二台敏感器标定':key==='storage_queue_routes'?'下传队列':groundConfiguration(key)?'地面站':storageConfiguration(key)?'星上存储':downlink?'下行链路':mountField.test(key)?'敏感器安装姿态':instance?'装机反作用轮':/^rw_.*friction|^rw_.*(?:motor|deadband)/.test(key)?'反作用轮驱动':registered?.title || '模型参数');
          if(!groups.has(name))groups.set(name,[]);
          groups.get(name).push([key,c]);
        }
        const ordered=new Set();
        for(const [title,labels] of [...configurationSections,['单机与模型',{}]]){
          const optgroup=make('optgroup');optgroup.label=title;
          const entries=[...groups.keys()]
            .filter(key=>title==='单机与模型'?!ordered.has(key):Object.hasOwn(labels,key))
            .map(key=>[key,labels[key]||key])
            .sort((a,b)=>a[1].localeCompare(b[1],'zh-CN-u-co-pinyin'));
          for(const [key,label] of entries){optgroup.append(new Option(label,key));ordered.add(key)}
          if(entries.length)picker.append(optgroup);
        }
        function render(){
          const entries=groups.get(picker.value)||[];
          body.replaceChildren();body.oninput=null;body.onchange=null;
          if(id==='subsystem.eps'){
            for(const [key,c] of entries){
              if(!deviceOwner(draft,key))continue;
              if(!c.refreshInheritanceHint){
                const hint=make('small');c.label.append(hint);
                c.refreshInheritanceHint=()=>{
                  try{
                    const inherited=installedValue(draft,key,c);
                    hint.textContent=!c.edited && inherited!==c.read()?
                      '当前沿用单机值 '+[displayValue(c.field,inherited),displayUnit(c.field.unit)].filter(Boolean).join(' '):'';
                  }catch(error){hint.textContent=error.message}
                  hint.hidden=!hint.textContent;
                };
                c.input.addEventListener('input',()=>queueMicrotask(c.refreshInheritanceHint));
              }
              c.refreshInheritanceHint();
            }
          }
          if(picker.value==='CMG 装机'){renderCmg(body,draft);return}
          if(picker.value==='热网络连接'){
            const key='thermal_conduction_overrides_w_k';
            body.append(...entries.filter(([name])=>name!==key).map(([,control])=>control.label));
            if(draft.fields.has(key))renderThermalConnections(body,draft.fields.get(key),draft.fields.get('thermal_payload_heat_node').field);
            return;
          }
          if(picker.value==='星上存储'){
            for(const key of storageRateLimits){
              const limit=draft.fields.get(key);
              if(!limit)continue;
              const effective=installedValue(draft,key,limit);
              limit.input.placeholder=effective===undefined?'不限速':'沿用单机值 '+effective;
            }
            const policy=draft.fields.get('storage_full_disk_policy');
            const inherited=drafts.get('component.onboard_storage')?.fields.get('full_disk_policy');
            const automatic=policy?.input.querySelector('option[value=""]');
            if(automatic)automatic.textContent=inherited?.edited
              ? '沿用单机 · '+displayValue(inherited.field,inherited.read()) : '沿用模型默认值';
          }
          if(picker.value==='发射机调制编码'){
            body.append(...entries.map(([,control])=>control.label));
            bindTransmitterControls(draft,entries,true);return;
          }
          if(picker.value==='下行链路'){
            const faults=entries.filter(([key])=>downlinkFaultFields.has(key));
            body.append(...entries.filter(([key])=>!downlinkFaultFields.has(key)).map(([,c])=>c.label));
            if(faults.length){
              const details=make('details');details.className='downlink-fault-options';
              const fields=make('section');
              fields.append(...faults.map(([,c])=>c.label));
              details.append(make('summary','故障注入设置'),fields);
              body.append(details);
            }
            return;
          }
          if(picker.value==='敏感器安装姿态'){renderMounts(body,draft);return}
          if(picker.value==='第二台敏感器标定'){renderCalibration(body,entries,draft);return}
          if(picker.value==='磁力矩器装机'){renderMagneticBars(body,draft,true);return}
          const schedule=entries.find(([key])=>key==='mission_schedule'||key==='pulse_schedule');
          if(schedule){renderSchedule(body,...schedule,draft);return}
          if(picker.value!=='装机反作用轮'){
            body.append(...entries.filter(([key])=>!['rf_station_windows','rf_station_receivers'].includes(key)).map(([key,c])=>key==='storage_queue_routes'?installedQueueEditor(draft,c):
              numberedRows[key]?(c.editor??=numberedRowsEditor(draft,c,key==='storage_partitions'?installedStorageRows:numberedRows[key])):
              recoveryFields.slice(0,2).includes(key)?(c.editor??=recoveryEditor(c)):
              key==='pdu_branch_power_limits_w'?(c.editor??=powerTableEditor(c,()=>installedValue(draft,key,c))).refresh():c.label));
            if(picker.value==='地面站'){
              const windows=draft.fields.get('rf_station_windows'),receivers=draft.fields.get('rf_station_receivers');
              if(windows)renderStationWindows(body,windows,installedValue(draft,'rf_station_windows',windows));
              if(receivers)renderStationReceivers(body,receivers,installedValue(draft,'rf_station_receivers',receivers));
            }
            if(picker.value==='姿控装机与定姿'){
              const policy=draft.fields.get('adcs_auto_handover');
              if(policy){
                const panel=make('fieldset');panel.className='fusion-selection';
                const settings=['adcs_cmg_enter_error_deg','adcs_wheels_return_error_deg','adcs_actuator_min_hold_s']
                  .map(key=>draft.fields.get(key).label);
                panel.append(make('legend','主用组切换策略'),policy.label,...settings);
                const help=make('small','自动切换需要同时装机两组。手动选组后保持手动，直到遥控恢复自动。');
                panel.append(help);body.append(panel);
                const showSettings=()=>settings.forEach(label=>{label.hidden=!policy.read()});
                panel.oninput=showSettings;
                showSettings();
              }
              const selectors=[['imu','installed_imus'],['star','installed_star_trackers'],
                               ['mag','installed_magnetometers'],['css','installed_sun_sensors']];
              const card=make('fieldset');card.className='fusion-selection';
              card.append(make('legend','参与定姿的装机'),draft.fields.get('attitude_sensor_combination').label);
              for(const [name] of selectors)card.append(draft.fields.get('fusion_'+name+'_units').label);
              const seed=make('fieldset');seed.className='fusion-selection';
              seed.append(make('legend','定姿初始值（惯性系到星体系，Z–Y–X）'));
              for(const axis of ['yaw','pitch','roll']){
                const c=draft.fields.get('navigation_initial_'+axis+'_deg');
                c.input.placeholder=axis==='roll'?'默认沿用初始星体姿态角':'默认 0°';
                seed.append(c.label);
              }
              card.append(seed);
              body.prepend(card);
              function updateChoices(){
                for(const [name,countKey] of selectors){
                  const c=draft.fields.get('fusion_'+name+'_units'),count=draft.fields.get(countKey).read();
                  for(const opt of c.input.options){
                    const value=JSON.parse(opt.value);
                    opt.disabled=(['second','both'].includes(value)&&count<2)||(value==='first'&&count===0);
                  }
                  if(c.input.selectedOptions[0]?.disabled)c.input.value=JSON.stringify(c.field.default);
                  const combo=draft.fields.get('attitude_sensor_combination').read();
                  const inertial=['imu_only','star_imu'].includes(combo);
                  seed.hidden=!inertial;
                  c.input.disabled=(name==='css'&&inertial)||(name==='star'&&combo==='imu_only')||(name==='mag'&&(combo==='star'||inertial))||(name==='star'&&(!count||['earth_magnetic','sun_magnetic','vectors'].includes(combo)));
                }
              }
              body.oninput=updateChoices;updateChoices();
            }
            if(picker.value==='推进装机')renderThrusters(body,draft);
            const notes={
              '推进装机':'当前模型支持 1 或 2 台。额定推力和比冲留空时沿用单机值。安装位置和推力方向均使用星体系，方向须为单位向量。',
              '配电控制':'本页可覆盖本次电源分系统仿真的配电设置。恢复默认后沿用单机页设置。',
              '用电负载':'修改本页的功率可覆盖单机页设置，并用于电源分系统仿真。',
              '太阳电池阵':id==='subsystem.eps'?'按入射角计算时使用发电效率；恒定功率模式直接采用设定的功率。':'',
              '空间环境':'简化环境采用地球中心引力。在星历环境下可选地球引力阶次和日月摄动。大气阻力还需要覆盖仿真日期的空间天气数据；启用光压时请填写面积和反射系数。',
            };
            if(notes[picker.value]){
              const note=make('p',notes[picker.value]);note.style.gridColumn='1/-1';body.prepend(note);
            }
            if(picker.value==='姿控装机与定姿'){
              const help=make('details');
              help.append(make('summary','定姿与执行机构说明'),
                make('p','在「敏感器安装」中逐台设置方向。「太阳方向与磁场」使用独立的太阳方向矢量。粗太阳敏感器用光强辅助修正，背光、全食或饱和时跳过。三根磁棒默认正交安装，可在「磁力矩器装机」中逐根设置方向。CMG 采用四机金字塔。'));
              body.append(help);
            }
            if(picker.value==='整星任务模式'){
              const hint=make('p');hint.style.gridColumn='1/-1';
              const mode=draft.fields.get('mission_mode');
              function describe(){
                const safe=mode.read()==='safe';
                hint.textContent=safe?'安全模式关闭观测、数传并禁止发出点火指令，保留姿控与温控供电请求。':
                  '待机默认关闭观测和数传。观测与数传模式默认仅请求对应任务，可分别调整。实际执行受配电和指向等条件限制。';
                for(const key of ['mission_payload_request','mission_downlink_request'])draft.fields.get(key).input.disabled=safe;
              }
              body.oninput=describe;describe();body.append(hint);
            }
            return;
          }
          const configuration=draft.fields.get('rw_configuration');
          for(const o of configuration.input.options)o.textContent=JSON.parse(o.value)==='pyramid_4'?'四轮 · 四面体构型':'三轮 · 正交构型';
          configuration.label.firstChild.textContent='轮组构型';configuration.input.onchange=render;
          body.append(configuration.label);
          const radius=draft.fields.get('rw_mount_radius_m');
          if(radius)body.append(radius.label);
          const wheel=make('select');wheel.setAttribute('aria-label','装机实例');
          const count=draft.fields.get('rw_configuration')?.read()==='pyramid_4'?4:3;
          for(let i=0;i<count;i++)wheel.add(new Option('反作用轮 '+(i+1),String(i)));
          const card=make('div');card.className='wheel-instance';body.append(wheel,card);
          function showWheel(){
            const i=Number(wheel.value);
            card.replaceChildren();
            for(const [prefix,title,suffix] of [['rw_mount_b_','安装位置 · 星体系（m）','_m'],['rw_axis_b_','旋转轴向 · 星体系','']]){
              const row=make('fieldset');row.append(make('legend',title));
              const keys=[...'xyz'].map(a=>prefix+a+suffix+'_'+i);
              keys.forEach((k,j)=>{
                const c=draft.fields.get(k);if(!c)return;
                c.label.firstChild.textContent='XYZ'[j];row.append(c.label);
                const defaultAxis=wheelAxis(count,i,j);
                c.input.placeholder=String(suffix?defaultAxis*(draft.fields.get('rw_mount_radius_m')?.read()||0):defaultAxis);
                c.input.onchange=()=>{
                  const mode=draft.fields.get('rw_geometry_mode'),radius=draft.fields.get('rw_mount_radius_m');
                  if(!mode)return;
                  if(radius?.read()){
                    for(let n=0;n<count;n++)for(const [d,a] of [...'xyz'].entries()){
                      const coord=draft.fields.get('rw_mount_b_'+a+'_m_'+n);
                      if(coord && !coord.input.value)coord.input.value=String(radius.read()*(wheelAxis(count,n,d)));
                    }
                    radius.input.value='0';
                  }
                  mode.input.value=JSON.stringify('per_wheel');
                };
              });
              if(row.children.length>1)card.append(row);
            }
            const speed=draft.fields.get('rw_initial_speed_rad_s_'+i);
            if(speed){speed.input.placeholder=String((i+1)*100*Math.PI/30);card.append(speed.label)}
          }
          wheel.onchange=showWheel;showWheel();
        }
        picker.onchange=render;
        for(const preferred of ['整星任务模式','通信任务请求','温控策略','姿控工作模式与参考姿态','点火请求','载荷工作模式与请求','装机反作用轮']){
          if(groups.has(preferred)){picker.value=preferred;break}
        }
        render();
        if(devices.size){
          const nav=make('details');nav.className='device-settings-links';nav.append(make('summary','前往单机设置'));
          for(const obj of devices.values()){
            const link=make('a',obj.name_zh);link.href=deviceRoute(obj);
            link.onclick=()=>get('physicsDialog').close();nav.append(link);
          }
          physical.append(nav);
        }
      }
      get('objectCreate').disabled=false;return draft;
    }catch(error){if(ticket===revision)physical.textContent=error.message}
  };
  let configurationRevision=0, liveConfigurationReview, creationFaultEditor, liveCreationPolicies=[];
  const eventKinds={fault:'故障',degradation:'退化',constraint:'运行约束'};
  function invalidate(){configurationRevision++;checked=null;liveConfigurationReview=null;get('checkObject').textContent='检查配置';get('objectCheck').textContent='';get('confirmedValues').replaceChildren()}
  function livePolicy(draft,continuous){
    return liveCreationPolicies.find(row=>row.capability_id===draft.obj.execution_capability_id&&
      row.continuous===Boolean(continuous)&&row.supported);
  }
  window.studioEventCatalogFor=async capabilityId=>{
    const response=await json('/forms/capabilities/'+encodeURIComponent(capabilityId));
    return response.form_schema.event_catalog;
  };
  function presetChoices(draft,liveTiming){
    const catalog=draft.eventCatalog;
    if(!catalog||catalog.unavailable_reason||draft.fields.get('physics_backend')?.read()==='basilisk_native')return {};
    const policy=liveTiming&&livePolicy(draft,liveTiming.continuous);
    const groups={};
    for(const kind of Object.keys(eventKinds)){
      const entries=catalog[kind+'s'];
      if(!entries?.length||liveTiming&&!policy?.['preset_'+kind+'s_supported'])continue;
      groups[kind]=[...entries].sort((a,b)=>a.label.localeCompare(b.label,'zh-CN-u-co-pinyin'));
    }
    return groups;
  }
  function eventValues(draft){
    const values={...draft.base.parameters.values};
    for(const key of ['num_wheels','rw_configuration','panel_count','loads_w','installed_star_trackers',
      'installed_imus','active_attitude_actuator','adcs_actuator_installation','magnetic_unloading_installed',
      'propulsion_enabled','propulsion_thruster_count','power_sink_branch',...protectedBranches.map(key=>key+'_power_w')]){
      const field=draft.fields.get(key);
      if(field)values[key]=installedValue(draft,key,field)??values[key];
    }
    return values;
  }
  function eventFields(template,values){
    if(!template)return [];
    const fields=template.parameter_fields.map(field=>({required:true,...field}));
    const numberOptions=(field,count,label,base=1)=>{
      field.enum=Array.from({length:count},(_,i)=>i+base);
      field.enum_labels=Object.fromEntries(field.enum.map((value,i)=>[value,(i+1)+' 号'+label]));
    };
    for(const field of fields){
      if(field.name==='wheel_index'){
        const count=values.num_wheels??(values.rw_configuration==='orthogonal_3'?3:
          values.rw_configuration==='pyramid_4'?4:(field.maximum??3)+1);
        field.label='目标轮';numberOptions(field,count,'反作用轮',0);
      }else if(field.name==='unit'){
        const id=template.effect;
        if(id.startsWith('adcs_imu_'))numberOptions(field,values.installed_imus??2,'惯性测量单元');
        if(id.startsWith('adcs_star_'))numberOptions(field,values.installed_star_trackers??2,'星敏感器');
        if(id.startsWith('adcs_cmg_'))numberOptions(field,4,'控制力矩陀螺');
        if(id.startsWith('adcs_mtb_'))numberOptions(field,3,'磁棒');
        if(id.startsWith('propulsion_thruster_'))numberOptions(field,values.propulsion_thruster_count??2,'推力器');
      }else if(field.name==='axis_index'){
        const magneticBar=template.owner==='mtb';
        field.label=magneticBar?'目标磁棒':template.owner==='imu'?'目标陀螺轴':'目标测量轴';
        field.enum=[0,1,2];
        field.enum_labels=magneticBar?{0:'1 号磁棒',1:'2 号磁棒',2:'3 号磁棒'}:{0:'X 轴',1:'Y 轴',2:'Z 轴'};
      }else if(field.name==='failed_panel_count'){
        field.maximum=values.panel_count??field.maximum;
      }else if(field.name==='branch'){
        if(template.effect==='eps_branch_trip'){
          if(template.owner==='unified_native_eps')field.enum=field.enum.filter(key=>
            values[key+'_power_w']!==0||values.power_sink_branch===key);
        }else{
          field.enum=Object.keys(values.loads_w??powerBranches);
          field.enum_labels=powerBranches;
        }
        if(!field.enum.includes(field.default))field.default=field.enum[0];
      }
    }
    if(template.magnitude_applicable&&template.default_event.magnitude!=null)
      fields.push({name:'magnitude',type:'number',required:true,
        label:template.kind==='degradation'?'退化幅值':template.effect==='rate_limit_fault'?'速率削减比例':'故障幅值',
        minimum:0,maximum:1,default:template.default_event.magnitude});
    return fields;
  }
  function eventUnavailable(effect,values){
    if(effect.startsWith('adcs_star_')&&values.installed_star_trackers===0)return '当前未装机星敏感器';
    if(effect.startsWith('adcs_imu_')&&values.installed_imus===0)return '当前未装机惯性测量单元';
    const primary=values.active_attitude_actuator;
    if(effect.startsWith('adcs_cmg_')&&primary&&primary!=='cmg_pyramid'&&
        values.adcs_actuator_installation&&values.adcs_actuator_installation!=='wheels_and_cmg')return '当前未装机控制力矩陀螺';
    if(effect.startsWith('adcs_mtb_')&&primary&&primary!=='magnetic_bars'&&
        values.magnetic_unloading_installed===false)return '当前未装机磁力矩器';
    if(['propulsion_thruster_valve_stuck_closed','propulsion_thruster_thrust_loss'].includes(effect)&&
        values.propulsion_enabled===false)return '当前整星未启用推进分系统';
    return '';
  }
  window.studioEventUnavailable=eventUnavailable;
  function checkEventValue(field,value){
    if(value==null || (field.enum && !field.enum.includes(value)) ||
        (field.type==='vector3_or_number' && (!Array.isArray(value) || value.length!==3 || !value.every(Number.isFinite))) ||
        (field.type==='integer'&&!Number.isInteger(value)) ||
        (typeof value==='number' && (!Number.isFinite(value) || value<(field.minimum??-Infinity) || value>(field.maximum??Infinity))))
      throw Error('请检查「'+field.label+'」。');
  }
  function parameterEditors(field,value,path){
    if(field.type==='vector3_or_number'){
      const editors=['X','Y','Z'].map((axis,index)=>control({...field,type:'number',
        label:field.label+' '+axis+' 轴',path:path+'.'+index},Array.isArray(value)?value[index]:value));
      return {editors,read:()=>editors.map(editor=>editor.read())};
    }
    const editor=control({...field,path},value);
    return {editors:[editor],read:editor.read};
  }
  window.studioEventControlsFor=(template,values,container)=>{
    const controls=eventFields(template,values).map(field=>{
      const {editors,read}=parameterEditors(field,field.default,'temporary.'+field.name);
      for(const editor of editors)container.append(editor.label);
      return {field,read};
    });
    return ()=>{
      const fault_parameters={};
      let magnitude;
      for(const {field,read} of controls){
        const value=read();
        checkEventValue(field,value);
        if(field.name==='magnitude')magnitude=value;
        else fault_parameters[field.name]=value;
      }
      return {fault_parameters,...(magnitude===undefined?{}:{magnitude})};
    };
  };
  function sampledFaultControls(draft,continuous){
    const policy=livePolicy(draft,continuous);
    const templates=(presetChoices(draft).fault??[]).filter(template=>policy?.sampled_temporary_faults?.includes(template.effect));
    if(!templates.length)return null;
    const values=eventValues(draft);
    return {target:draft.obj.object_id,templates,
      addFields:(template,container)=>window.studioEventControlsFor(template,values,container)};
  }
  function eventEditor(draft,liveTiming){
    const choices=presetChoices(draft,liveTiming),kinds=Object.keys(choices);
    if(!kinds.length)return null;
    const values=eventValues(draft),whole=draft.obj.object_id==='whole_spacecraft';
    const details=make('details'),summary=make('summary'),list=make('section'),add=make('button','添加事件');
    details.className='object-fault-events';add.type='button';
    const caption=kinds.map(kind=>eventKinds[kind]).join('、');
    function render(){
      summary.textContent=caption+' · '+(draft.events.length?'已添加 '+draft.events.length+' 项':'正常工况');
      list.replaceChildren(...draft.events.map((entry,index)=>{
        const row=make('fieldset'),category=make('select'),effect=make('select'),parameters=make('section');
        parameters.className='object-fault-parameters';
        row.append(make('legend','事件 '+(index+1)));
        function field(label,input){const group=make('label',label);group.append(input);row.append(group);return group}
        for(const kind of kinds)category.add(new Option(eventKinds[kind],kind));
        if(!choices[entry.kind])category.add(new Option(eventKinds[entry.kind]+'（当前模式不可用）',entry.kind));
        category.value=entry.kind;
        category.disabled=!whole&&draft.events.length>1;
        category.onchange=()=>{
          entry.kind=category.value;entry.effect='';entry.parameters={};render();invalidate();
          list.children[index].querySelector('[name="event.effect"]').focus();
        };
        if((kinds.length>1&&(whole||!index))||!choices[entry.kind])field('事件类别',category);
        if(!whole&&!index&&kinds.length>1&&draft.events.length>1)
          row.append(make('small','本次仿真可添加多项同类事件。要切换类别，请先保留一项。'));
        effect.add(new Option('选择'+eventKinds[entry.kind]+'类型',''));
        for(const template of choices[entry.kind]??[]){
          const unavailable=eventUnavailable(template.effect,values);
          const suffix=unavailable?'（'+unavailable+'）':template.implementation==='proxy'?'（简化模型）':'';
          const option=new Option(template.label+suffix,template.effect);
          option.disabled=Boolean(unavailable);effect.add(option);
        }
        effect.value=entry.effect;effect.required=true;effect.name='event.effect';
        let endField;
        const persistence=make('small',liveTiming?.continuous?'持续至本次会话结束。':'持续至本次仿真结束。');
        const note=make('small');
        const showParameters=()=>{
          const template=choices[entry.kind]?.find(choice=>choice.effect===entry.effect);
          endField.hidden=endField.querySelector('input').disabled=Boolean(template?.persistent);
          persistence.hidden=!template?.persistent;
          note.textContent=eventUnavailable(entry.effect,values)||template?.description||'';
          note.hidden=!note.textContent;
          parameters.replaceChildren(...eventFields(template,values).flatMap(field=>{
            const value=Object.hasOwn(entry.parameters,field.name)?entry.parameters[field.name]:field.default;
            const {editors,read}=parameterEditors(field,value,'event.'+field.name);
            return editors.map(editor=>{
              editor.input.addEventListener('input',()=>{entry.parameters[field.name]=read();invalidate()});
              return editor.label;
            });
          }));
        };
        effect.onchange=()=>{
          entry.effect=effect.value;entry.parameters={};showParameters();
          if(endField.hidden)entry.end=endField.querySelector('input').value='';
          invalidate();
        };
        field(eventKinds[entry.kind]+'类型',effect);
        row.append(note,parameters);
        for(const [key,label] of [['start','开始时刻（s）'],['end','结束时刻（s）']]){
          const input=make('input');input.type='number';input.min='0';input.step='any';input.value=entry[key];
          input.required=key==='start';if(key==='end')input.placeholder=liveTiming?.continuous?'会话结束':'仿真结束';
          input.oninput=()=>{entry[key]=input.value;invalidate()};
          const group=field(label,input);if(key==='end')endField=group;
        }
        row.append(persistence);
        showParameters();
        const remove=make('button','删除');remove.type='button';remove.setAttribute('aria-label','删除事件 '+(index+1));
        remove.onclick=()=>{draft.events.splice(index,1);render();invalidate();add.focus()};row.append(remove);
        return row;
      }));
    }
    add.onclick=()=>{
      const kind=draft.events.at(-1)?.kind??kinds[0];
      draft.events.push({kind,effect:'',parameters:{},start:'0',end:''});render();invalidate();
      list.lastElementChild.querySelector('select:not(:disabled)').focus();
    };
    details.append(summary,list,add);render();return details;
  }
  function buildPresetEvents(draft,form,liveTiming){
    const choices=presetChoices(draft,liveTiming);
    if(!draft.events.length)return;
    if(liveTiming?.continuous){
      for(const event of draft.events){
        const last=Math.max(Number(event.start),Number(event.end));
        if(Number.isFinite(last))form.simulation.duration_s=Math.max(form.simulation.duration_s,Math.ceil(last)+1);
      }
    }
    const duration=form.simulation.duration_s;
    const events={faults:[],degradations:[],constraints:[]};
    draft.events.forEach((entry,index)=>{
      const template=choices[entry.kind]?.find(choice=>choice.effect===entry.effect);
      const start=Number(entry.start),end=template?.persistent||entry.end===''?null:Number(entry.end);
      const title='事件 '+(index+1)+' · ';
      if(!choices[entry.kind])throw Error(title+'当前模式不支持预设'+eventKinds[entry.kind]+
        (liveTiming?'，请切回离线模式调整。':'，请切回项目参考模型调整。'));
      if(!template)throw Error(title+'请选择'+eventKinds[entry.kind]+'类型。');
      const unavailable=eventUnavailable(entry.effect,form.parameters.values);
      if(unavailable)throw Error(title+unavailable+'。');
      if(template.implementation==='proxy')form.assurance.allow_proxy=true;
      if(entry.start==='' || !Number.isFinite(start) || start<0 || start>=duration)throw Error(title+'开始时刻须在仿真时长内。');
      if(end!==null && (!Number.isFinite(end) || end<=start || end>duration))throw Error(title+'结束时刻须晚于开始时刻且不超过仿真时长。');
      const event={...template.default_event,id:entry.effect+'_'+(index+1),start_s:start,
        ...(end===null?{}:{end_s:end}),parameters:{...template.default_event.parameters}};
      for(const field of eventFields(template,form.parameters.values)){
        const value=Object.hasOwn(entry.parameters,field.name)?entry.parameters[field.name]:field.default;
        try{checkEventValue(field,value)}catch(error){throw Error(title+error.message)}
        if(field.name==='magnitude')event.magnitude=value;
        else event.parameters[field.name]=value;
      }
      if(entry.effect==='rw_motor_failure')event.parameters.remaining_torque_ratio=0;
      events[entry.kind+'s'].push(event);
    });
    const selected=Object.keys(eventKinds).filter(kind=>events[kind+'s'].length);
    if(selected.length>1&&draft.obj.object_id!=='whole_spacecraft')throw Error('单机和分系统每次仿真请选择一种事件类别。');
    for(const entries of Object.values(events))entries.sort((a,b)=>a.start_s-b.start_s);
    form.events=events;
    form.model.target.mode=selected.length===1?selected[0]:'mixed';
  }
  function buildForm(draft,liveTiming,sources){
      const form=structuredClone(draft.base);
      for(const [key,field] of draft.times)form.simulation[key]=liveTiming?.[key]??field.read();
      for(const [key,field] of draft.fields){
        const report=sources?(kind,device)=>sources.set(key,{kind,device}):undefined;
        const value=installedValue(draft,key,field,report);
        if(value!==undefined)form.parameters.values[key]=value;
        else delete form.parameters.values[key];
      }
      const wheelValues=form.parameters.values;
      const resolved=sources?structuredClone(wheelValues):null;
      for(const [key,defaultOptions] of Object.entries(numberedRows)){
        const installedPartition=key==='storage_partitions'&&!draft.obj.object_id.startsWith('component.');
        const options=installedPartition?installedStorageRows:defaultOptions;
        if(wheelValues[key])for(const hidden of options.single)delete wheelValues[hidden];
        else if(installedPartition)for(const key of options.multi)delete wheelValues[key];
      }
      if(wheelValues.storage_queue_routes)for(const key of installedStorageRows.multi)delete wheelValues[key];
      else delete wheelValues.storage_queue_packet_size_bits;
      if(draft.fields.has('rw_friction_mode') && !draft.fields.get('rw_friction_mode').edited &&
          wheelValues.rw_friction_mode==='disabled' && (wheelValues.rw_coulomb_friction_nm>0 || wheelValues.rw_viscous_friction_nms>0)){
        wheelValues.rw_friction_mode='coulomb_viscous';
      }
      if(['imu_only','star_imu'].includes(wheelValues.attitude_sensor_combination))wheelValues.fusion_css_units='off';
      for(const [prefix,count] of secondSensors)if(wheelValues[count]!==2){
        for(const key of Object.keys(wheelValues))if(key.startsWith('second_'+prefix+'_'))delete wheelValues[key];
      }
      if(wheelValues.pulse_schedule){
        const count=wheelValues.propulsion_thruster_count??2;
        const thruster=drafts.get('component.thruster');
        const profile=thruster?.fields.get('on_time_profile_s'),width=thruster?.fields.get('on_time_s');
        if(!wheelValues.pulse_schedule.length && (profile?.edited || width?.edited) &&
            (draft.obj.object_id==='subsystem.propulsion' || wheelValues.propulsion_enabled)){
          const values=profile?.read();
          const widths=values?.length?values:[width.read()];
          const period=thruster.times.get('sample_s').read(),duration=form.simulation.duration_s;
          if(!Number.isFinite(period) || !(period>0) || !Number.isFinite(duration) ||
              !widths.every(w=>Number.isFinite(w)&&w>=0&&w<=period))
            throw Error('单机脉冲时长须在 0 与单机指令周期之间，仿真时长须为有限数值');
          const step=form.simulation.step_s,stepsPerPeriod=period/step;
          if(duration>period && (!Number.isFinite(stepsPerPeriod) || stepsPerPeriod<1 ||
              Math.abs(stepsPerPeriod-Math.round(stepsPerPeriod))>1e-8))
            throw Error('单机指令周期须为上层积分步长的整数倍');
          for(let i=0;i<Math.ceil(duration/period-1e-10);i++){
            const start=i*period,span=Math.min(widths[Math.min(i,widths.length-1)],duration-start);
            if(span>0)wheelValues.pulse_schedule.push([start,...Array(count).fill(span)]);
          }
          if(!wheelValues.pulse_schedule.length){
            const prefix=draft.obj.object_id==='whole_spacecraft'?'propulsion_':'';
            wheelValues[prefix+'burn_start_s']=0;
            wheelValues[prefix+'burn_on_time_s']=0;
          }
        }
        wheelValues.pulse_schedule=wheelValues.pulse_schedule.map(row=>{
          if(row.slice(count+1).some(width=>width!==0))throw Error('点火计划含已卸载推力器的点火时长，请先改为 0 或删除该行');
          return [row[0],...Array.from({length:count},(_,i)=>row.length>i+1?row[i+1]:0)];
        });
      }
      if(wheelValues.propulsion_thruster_count===1){
        for(const key of Object.keys(wheelValues))if(key.startsWith('propulsion_thruster_1_'))delete wheelValues[key];
      }
      if(wheelValues.mission_mode==='safe'){
        wheelValues.mission_payload_request='off_request';wheelValues.mission_downlink_request='off_request';
      }
      if(wheelValues.rw_configuration==='orthogonal_3'){
        for(const key of Object.keys(wheelValues))if(/^rw_.*_3$/.test(key))delete wheelValues[key];
        if(!Object.keys(wheelValues).some(k=>/^rw_(axis_b_|mount_b_)/.test(k)))wheelValues.rw_geometry_mode='legacy_axis_offset';
      }
      if(wheelValues.rw_geometry_mode==='per_wheel'){
        const pyramid=wheelValues.rw_configuration==='pyramid_4';
        for(let i=0;i<(pyramid?4:3);i++){
          const keys=[...'xyz'].map(a=>'rw_axis_b_'+a+'_'+i);
          if(keys.some(k=>wheelValues[k]!=null))keys.forEach((k,d)=>{
            wheelValues[k]??=wheelAxis(pyramid?4:3,i,d);
          });
        }
      }
      if(sources){
        for(const [key,value] of Object.entries(wheelValues)){
          if(JSON.stringify(value)===JSON.stringify(resolved[key]))continue;
          const thruster=drafts.get('component.thruster');
          sources.set(key,key==='pulse_schedule'&&resolved.pulse_schedule?.length===0&&value.length&&thruster
            ?{kind:'inherited',device:thruster.obj}:{kind:'linked'});
        }
      }
      const streams=[];
      for(const row of draft.recording ?? []){
        const period=row.input.valueAsNumber;
        if(!row.input.value)continue;
        const ratio=period/form.simulation.sample_s;
        if(!Number.isFinite(period)||ratio<1||Math.abs(Math.round(ratio)-ratio)>1e-8)throw Error(row.name+'的记录周期须为基础记录周期的正整数倍');
        streams.push({stream_id:row.id,fields:row.fields,sample_s:period,format:'csv'});
      }
      form.outputs.telemetry_streams=[...(form.outputs.telemetry_streams||[]),...streams];
      buildPresetEvents(draft,form,liveTiming);
      return form;
  }
  function recordingFields(id,schema){
    const supported=new Set(schema.outputs.trace_fields);
    const groups=id.startsWith('component.')?[[id,'本机输出',schema.default_form.outputs.plots]]:
      [['battery','蓄电池',['eps.battery_soc']],['solar','太阳电池阵',['eps.solar_array_power_w']],
       ['imu','惯性测量单元',[...'xyz'].map(a=>'adcs.sensor.gyro_measured_rad_s_'+a)],
       ['imu2','IMU 2 原始角速度',[...'xyz'].map(a=>'adcs.imu_2.gyro_rad_s_'+a)],
       ['star','星敏感器组',[0,1,2,3].map(i=>'adcs.star_tracker.q'+i)],
       ['star2','星敏感器 2 原始姿态',[0,1,2,3].map(i=>'adcs.star_tracker_2.q'+i)],
       ['mag','磁强计',[...'xyz'].map(a=>'adcs.magnetometer.measured_body_tesla_'+a)],
       ['sun','太阳方向',[...'xyz'].map(a=>'adcs.sun_sensor.direction_b_'+a)],
       ['mag2','磁强计 2',[...'xyz'].map(a=>'adcs.magnetometer_2.field_sensor_t_'+a)],
       ['css2','粗太阳敏感器 2',['adcs.sun_sensor_2.cosine_output']],
       ['cmg','控制力矩陀螺组',[...'xyz'].map(a=>'adcs.cmg.body_torque_nm_'+a)],
       ['bars','磁力矩器',[...'xyz'].flatMap(a=>['adcs.magnetic_bars.dipole_am2_'+a,'adcs.magnetic_bars.torque_nm_'+a])],
       ...[0,1,2,3].map(i=>['rw'+(i+1),'反作用轮 '+(i+1),['adcs.rw.speed_rad_s_'+i]])];
    return groups.map(([id,name,keys])=>{
      const input=make('input');input.type='number';input.step='any';input.min='0';input.placeholder='沿用基础周期';
      const label=make('label',name+'（s）');label.append(input);
      return {id,name,input,label,fields:(keys||[]).filter(k=>supported.has(k)&&k!=='time_s')};
    }).filter(r=>r.fields.length);
  }
  function modeView(){
    liveRequest?.abort();
    invalidate();
    const mode=get('objectMode').value,live=mode!=='offline',panel=get('liveDesign');
    const open=creationFaultEditor?.open??false;
    creationFaultEditor?.remove();
    creationFaultEditor=eventEditor(current,live?{continuous:mode==='continuous'}:null);
    if(creationFaultEditor)creationFaultEditor.open=open;
    get('timeFields').hidden=live;panel.hidden=!live;get('checkObject').hidden=live;
    if(!live&&creationFaultEditor)get('timeFields').append(creationFaultEditor);
    if(live){
      const finite=mode==='limited';
      liveRequest=new AbortController();
      const obj=current.obj;
      const openMonitor=obj.object_id==='whole_spacecraft'?()=>{
        dialog.close();location.hash=finite?'live/limited':'live/continuous';
      }:null;
      const groundZ=current.outputs.some(field=>field.name===groundStationHeightField);
      const draft=current;
      const plannedFaults=creationFaultEditor;
      mountSessionConsole(panel,obj,!finite,liveRequest.signal,(timing,sources)=>buildForm(draft,timing,sources),
        {openMonitor,groundZ,plannedFaults,sampledFaults:sampledFaultControls(draft,!finite),
         checkConfiguration:plannedFaults?checkLiveConfiguration:undefined,
         reviewConfiguration:plannedFaults
           ?(form,sources)=>reviewLiveConfiguration(draft,form,sources):undefined});
      if(!plannedFaults&&draft.events.length)panel.append(make('p','当前模式不支持预设事件，请切回离线仿真调整。'));

    }
  }
  get('objectMode').onchange=modeView;
  get('editModelParameters').onclick=()=>{
    get('physicsDialog').showModal();
  };
  get('closePhysics').onclick=()=>get('physicsDialog').close();
  get('objectCreate').onclick=async ()=>{
    if(!current)return;
    get('createTarget').textContent=current.obj.name_zh;
    get('timeFields').replaceChildren(...[current.profiles.length?null:current.fields.get('physics_backend'),...current.times.values()].filter(Boolean).map(v=>v.label));
    const recording=make('details');recording.append(make('summary','多速率遥测 · 记录周期'));
    for(const r of current.recording){
      if((r.id==='mag2' && current.fields.get('installed_magnetometers')?.read()!==2) ||
         (r.id==='css2' && current.fields.get('installed_sun_sensors')?.read()!==2) ||
         (r.id==='imu2' && current.fields.get('installed_imus')?.read()!==2) ||
         (r.id==='star2' && current.fields.get('installed_star_trackers')?.read()!==2) ||
         (r.id==='star' && current.fields.get('installed_star_trackers')?.read()===0) ||
         (r.id==='cmg' && current.fields.get('active_attitude_actuator')?.read()!=='cmg_pyramid' &&
           current.fields.get('adcs_actuator_installation')?.read()!=='wheels_and_cmg') ||
         (r.id==='bars' && current.fields.get('active_attitude_actuator')?.read()!=='magnetic_bars')){r.input.value='';continue}
      if(r.id==='rw4' && current.fields.get('rw_configuration')?.read()!=='pyramid_4'){r.input.value='';continue}
      r.label.title=r.fields.join('、');recording.append(r.label);
    }
    if(recording.children.length>1)get('timeFields').append(recording);
    creationFaultEditor=null;liveCreationPolicies=[];
    const obj=current.obj, select=get('objectMode'),note=get('modeNote');
    select.value='offline';
    for(const o of [...select.options].slice(1))o.disabled=true;
    note.textContent='正在查询实时服务…';
    modeView();dialog.showModal();
    try{
      const policy=await json('/interactive/capabilities');
      if(!dialog.open || current?.obj!==obj)return;
      liveCreationPolicies=policy.creation||[];
      const backend=current.fields.get('physics_backend');
      function updateModes(){
        const nativeComponent=obj.object_id.startsWith('component.') && backend?.read()==='basilisk_native';
        for(const o of [...select.options].slice(1)){
          o.disabled=nativeComponent || !policy.enabled || !policy.creation?.some(row=>row.supported && row.capability_id===obj.execution_capability_id && row.continuous===(o.value==='continuous'));
        }
        note.textContent=nativeComponent?'当前单机后端仅支持离线正常工况。要设置故障、退化或运行实时仿真，请切换到项目参考模型。':
          select.options[1].disabled && select.options[2].disabled?'当前对象可运行离线仿真。此服务未开放该对象的独立实时会话。':
          select.options[2].disabled?'当前对象支持限时实时。当前服务未开放持续实时。':'';
      }
      updateModes();
      if(backend && !current.profiles.length)backend.input.onchange=()=>{updateModes();modeView()};
    }catch{note.textContent='实时服务能力暂时无法读取，离线仿真可用。'}
  };
  get('dismissObject').onclick=()=>dialog.close();
  dialog.addEventListener('close',()=>liveRequest?.abort());
  timing.oninput=invalidate;physical.oninput=invalidate;
  timing.addEventListener('invalid',event=>{
    const faults=event.target.closest('.object-fault-events');
    if(faults)faults.open=true;
  },true);
  physical.onsubmit=e=>e.preventDefault();
  function faultPreview(draft,spec,continuous=false){
    const choices=presetChoices(draft);
    const events=Object.keys(eventKinds).flatMap(kind=>(spec.events?.[kind+'s']??[]).map(event=>{
      const template=choices[kind]?.find(choice=>choice.effect===event.effect);
      return {...event,kind,label:template?.label??event.label,readings:eventFields(template,spec.parameters.values).map(field=>{
        const value=field.name==='magnitude'?event.magnitude:event.parameters?.[field.name];
        const unit=displayUnit(field.unit);
        const reading=Array.isArray(value)?value.join('、'):displayValue(field,value);
        return field.label+' '+reading+(unit?' '+unit:'');
      })};
    })).sort((a,b)=>a.start_s-b.start_s);
    return renderPlannedFaults(events,continuous);
  }
  function renderConfiguration(draft,spec,rows,continuous=false){
    const assembly=make('section');assembly.className='confirmed-assembly';
    if(draft.fields.has('rw_geometry_mode'))assembly.append(wheelSummary(spec.parameters.values));
    const preview=renderConfigurationRows(rows,draft.obj.name_zh+' · 本次参数取值',assembly,draft.obj.object_id);
    for(const stream of spec.outputs?.telemetry_streams||[]){
      const name=draft.recording.find(item=>item.id===stream.stream_id)?.name??stream.stream_id;
      preview.append(make('p',name+' · 每 '+stream.sample_s+' s 记录'));
    }
    const faults=faultPreview(draft,spec,continuous);
    get('confirmedValues').replaceChildren(...(faults?[faults,preview]:[preview]));
  }
  function configurationRows(draft,spec,sources){
    const rows=[];
    const sectionByPath=new Map();
    for(const section of draft.sections)for(const path of section.field_paths??[])sectionByPath.set(path,section.title);
    for(const [key,value] of Object.entries(spec.parameters.values)){
      const field=draft.fields.get(key)?.field;
      const source=sources.get(key)??{kind:'default'};
      const title=sectionByPath.get(field?.path);
      const device=source.device??deviceOwner(draft,key);
      const component=draft.obj.object_id.startsWith('component.')||device||cmgInstallation.test(key)||/^propulsion_thruster_\d+_/.test(key);
      const general=Object.hasOwn(configurationSections[0][1],title)&&
        (title!=='整星公共参数'||!/^(adcs_|comm_|data_|downlink_|eps_|heater_|magnetic_|payload_|pdu_|power_|propulsion_|rf_|rw_|solar_|storage_|thermal_)/.test(key));
      const level=component?'单机':general||/^initial_(pointing_error|omega|attitude)/.test(key)?'总体':'分系统';
      const unit=displayUnit(field?.unit);
      rows.push({key,level,name:field?.label||key,value,display:displayValue(field,value)+(unit?' '+unit:''),
        source:source.kind,device:source.device?.name_zh??null});
    }
    return rows;
  }
  async function reviewLiveConfiguration(draft,form,sources){
    const signature=JSON.stringify([form,[...sources].map(([key,source])=>[key,source.kind,source.device?.object_id])]);
    if(liveConfigurationReview?.signature===signature)return liveConfigurationReview;
    const result=await json('/tasks/parse',{input_kind:'form',form_data:form,compile_if_valid:false});
    if(!result.ok)throw Error(result.result?.validation?.errors?.[0]?.message || '配置校验未通过，请检查模型参数。');
    const spec=result.result.task_spec;
    return {signature,spec,rows:configurationRows(draft,spec,sources)};
  }
  async function checkLiveConfiguration(formForSession,signal,continuous){
    invalidate();
    const draft=current,ticket=configurationRevision,output=get('objectCheck');
    const isCurrent=()=>!signal.aborted&&dialog.open&&draft===current&&ticket===configurationRevision;
    try{
      const sources=new Map();
      const form=formForSession(sources);
      output.textContent='正在校验配置…';
      const review=await reviewLiveConfiguration(draft,form,sources);
      if(!isCurrent())return;
      liveConfigurationReview=review;
      const {duration_s,sample_s,step_s}=form.simulation;
      output.textContent='配置已校验 · '+(continuous?'持续运行':duration_s+' s')+
        ' · 记录间隔 '+sample_s+' s · 积分步长 '+step_s+' s';
      renderConfiguration(draft,review.spec,review.rows,continuous);
    }catch(error){
      if(isCurrent())output.textContent=error.message;
    }
  }
  timing.onsubmit=async e=>{
    e.preventDefault();
    if(checking || !current || get('objectMode').value!=='offline')return;
    const bad=[...current.fields.values()].find(c=>!c.input.checkValidity());
    if(bad){
      const owner=deviceOwner(current,bad.field.path.replace(/^parameters\.values\./,''));
      if(owner){
        const location=['component.transmitter','component.link_budget'].includes(owner.object_id)?'配置区':'装机参数';
        get('objectCheck').textContent='请在'+owner.name_zh+'的'+location+'中检查「'+bad.field.label+'」。';
        return;
      }
      dialog.close();get('objectPhysics').open=true;
      if(!physical.contains(bad.input)){physical.append(bad.label)}
      if(get('physicsBody').contains(physical))get('physicsDialog').showModal();
      bad.label.revealParameter?.();
      const invalid=bad.input;if(invalid?.closest('details'))invalid.closest('details').open=true;
      physical.reportValidity();return;
    }
    if(checked){reviewedRun=checked;checked=null;dialog.close();get('start').click();return}
    checking=true;
    const draft=current,submit=get('checkObject');
    submit.disabled=true;
    const snapshot=()=>JSON.stringify([...physical.elements,...timing.elements].filter(e=>e.name).map(e=>e.value));
    const initial=snapshot(),initialRevision=configurationRevision;
    try{
      const sources=new Map();
      const form=buildForm(draft,undefined,sources);
      const result=await json('/tasks/parse',{input_kind:'form',form_data:form,compile_if_valid:true});
      if(!dialog.open || current!==draft || initialRevision!==configurationRevision || initial!==snapshot() || get('objectMode').value!=='offline')return;
      if(!result.ok)throw Error(result.result?.validation?.errors?.[0]?.message || '配置校验未通过，请检查参数和时间设置。');
      checked={task_spec:result.result.task_spec,task_spec_json:result.result.task_spec_json,source_request_id:result.request_id,
        run_id:'workbench_'+randomWorkbenchId(),execute:true,execution_mode:'async'};
      get('objectCheck').textContent='配置已校验 · '+form.simulation.duration_s+' s · 记录间隔 '+form.simulation.sample_s+' s';
      renderConfiguration(draft,checked.task_spec,configurationRows(draft,checked.task_spec,sources));
      submit.textContent='启动离线仿真';
    }catch(error){get('objectCheck').textContent=error.message}
    finally{submit.disabled=false;checking=false}
  };
})();
