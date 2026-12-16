// Read a bounded window of the sealed journal. Scrubbing selects an original sample.
const archiveOrbitFields=['orbit.position_m_x','orbit.position_m_y','orbit.position_m_z'];
// The scene's required replay contract is native orbit position plus
// truth attitude. Eclipse and ground-link overlays are optional decorations:
// their telemetry may live on different streams or be absent in a valid run.
const archiveSceneBatches=[archiveOrbitFields,attitudeQuaternion];
const archiveManeuverFields=[
  ...transferTelemetryFields,...attitudeQuaternion,'orbit.eclipse_factor','adcs.pointing_error_deg',
  'propulsion.enabled','propulsion.thruster_count','propulsion.burn_active','propulsion.burn_permitted',
  'propulsion.burn_request_status','propulsion.total_thrust_n','propulsion.fuel_mass_kg',
  'propulsion.propellant_used_kg','propulsion.fuel_mass_dot_kg_s','propulsion.electrical_power_w',
  ...[0,1].flatMap(i=>['propulsion.thrust_force_n_'+i,'propulsion.thruster_command_on_time_s_'+i,
    'propulsion.thruster_authorized_'+i,'propulsion.thrust_factor_'+i]),
  'orbit.semi_major_axis_m','orbit.eccentricity','orbit.perigee_altitude_m',
  'orbit.apogee_altitude_m','orbit.inclination_deg','orbit.altitude_m','orbit.speed_m_s',
];

function archiveManeuverChoice(catalog){
  let choice=null;
  for(const stream of catalog??[]){
    const fields=archiveManeuverFields.filter(field=>stream.fields?.includes(field));
    if(!fields.some(field=>field==='propulsion.total_thrust_n'||field.startsWith('propulsion.thrust_force_n_')))continue;
    if(!choice||fields.length>choice.fields.length)choice={stream,fields};
  }
  return choice;
}

const archiveEventKinds={fault:'故障',degradation:'退化',constraint:'运行约束'};
function archiveActiveIds(values){
  return Object.keys(archiveEventKinds).flatMap(kind=>values['event.active_'+kind+'_ids']??[]);
}
function archiveFaultDescription(fault){
  const interval=fault.start_s+' s'+(fault.end_s==null?' 起，持续至结束':' 至 '+fault.end_s+' s');
  const parts=[fault.command_id?'运行中注入':'预设',interval];
  if(fault.command_id&&fault.ack_state==='ACKED'){
    parts.push('已执行');
    if(Number.isFinite(fault.ack_time_s))parts.push('回执时刻 '+fault.ack_time_s.toFixed(2)+' s');
  }
  for(const reading of fault.readings??[])parts.push(reading.replace(/ deg\/s$/, ' °/s'));
  return parts.join(' · ');
}

function joinArchiveScene(records,sessionId,streamId){
  if(!records.length||records.some(record=>record.session_id!==sessionId||!record.exact_original_samples))
    throw new Error('归档来源不一致');
  // Native scene channels may be recorded by different subsystem streams.
  // Join exact original simulation timestamps only; never interpolate gaps.
  const indexes=records.slice(1).map(record=>new Map(record.frames.map(frame=>[
    Number(frame.sim_time_s).toPrecision(15),frame,
  ])));
  const frames=records[0].frames.flatMap(frame=>{
    const key=Number(frame.sim_time_s).toPrecision(15);
    const matches=indexes.map(index=>index.get(key));
    if(matches.some(match=>!match))return [];
    return [{...frame,stream:streamId,values:Object.assign({},frame.values,...matches.map(match=>match.values))}];
  });
  if(!frames.length)throw new Error('场景遥测流没有共同的原始仿真时间样本');
  return {...records[0],stream:streamId,frames,gaps:records.reduce((all,record)=>all.concat(record.gaps??[]),[])};
}

customElements.define('sat-archive-replay', class extends HTMLElement {
  disconnectedCallback(){this.archiveController?.abort();this.sessionId=null}
  setSession(session, api, catalog = session?.telemetry_catalog) {
    // Once a sealed session is mounted, a concurrent status poll can return
    // an earlier snapshot of that same session without its stream catalog.
    if(session?.session_id&&session.session_id===this.sessionId)return;
    const stream = catalog?.find(item => item.stream_id === 'whole.orbit')
      || catalog?.find(item => item.fields?.length);
    const id = session?.archive_status === 'SEALED' && stream?.fields?.length ? session.session_id : null;
    if (this.sessionId === id) return;
    this.archiveController?.abort();
    this.sessionId = id;
    this.replaceChildren();
    this.hidden = !id;
    if (!id) return;
    const controller=new AbortController();this.archiveController=controller;
    const {signal}=controller;
    this.innerHTML = `<details><summary>回放已封存遥测</summary>
      <p data-source></p><section class="archive-fault-events" hidden aria-label="本次仿真事件"></section>
      <section class="archive-window-controls">
      <label>起始时间（秒） <input type="number" min="0" step="any" value="0"></label>
      <button class="button button-secondary" type="button">读取时间窗</button></section>
      <p role="status"></p><section class="archive-scene-transport" hidden>
        <button class="button button-secondary" type="button" data-step="-1" aria-label="上一原始帧">‹</button>
        <button class="button button-secondary" type="button" data-scene-play>逐帧播放</button>
        <button class="button button-secondary" type="button" data-step="1" aria-label="下一原始帧">›</button>
        <output data-frame-label></output></section>
      <label class="archive-time-cursor" hidden>时间游标 <input type="range" min="0" step="1"></label>
      <section class="archive-flight is-overview" hidden></section>
      <section class="archive-maneuver" hidden aria-label="推进与变轨"></section>
      <section class="archive-scene-chart" hidden aria-label="原始帧遥测曲线">
        <dl class="archive-attitude-readouts" aria-label="三轴姿态（ZYX 欧拉角）">
          <div><dt>滚转</dt><dd data-scene-angle>—</dd></div>
          <div><dt>俯仰</dt><dd data-scene-angle>—</dd></div>
          <div><dt>偏航</dt><dd data-scene-angle>—</dd></div></dl>
        <label>曲线 <select aria-label="三维回放曲线">
          <option value="attitude">三轴姿态</option><option value="orbit">三维轨道位置</option>
          <option value="eclipse">光照</option><option value="ground">地面站切换</option>
        </select></label>
        <p class="archive-chart-legend"></p>
        <canvas tabindex="0" aria-label="时间曲线，点击或用方向键定位原始帧"></canvas>
      </section>
      <pre></pre></details>`;
    this.querySelector('[data-source]').textContent = id + ' · ' + stream.stream_id;
    const faultList=this.querySelector('.archive-fault-events');
    const replay=this.querySelector('details');
    const faultNames=new Map();
    let jumpFaultId=null;
    let maneuverPlan=session.propulsion_plan??null;
    api('/interactive/sessions/'+encodeURIComponent(id)+'/configuration-preview').then(record=>{
      if(signal.aborted||record.session_id!==id)return;
      if(Object.hasOwn(record,'propulsion_plan'))maneuverPlan=record.propulsion_plan;
      if(selector.value==='propulsion-maneuver'&&frames.length)showFrame();
      if(record.rows?.length){
        const details=document.createElement('details'),summary=document.createElement('summary');
        summary.textContent='查看本次仿真配置';
        details.append(summary,renderConfigurationRows(record.rows,'会话初始配置',null,session.capability_id));
        this.append(details);
      }
      const events=record.events??record.faults;
      if(!events?.length)return;
      const heading=document.createElement('h3'),list=document.createElement('ol');
      heading.textContent='本次仿真事件';
      faultList.append(heading,list);
      for(const fault of events){
        const kind=fault.kind??'fault';
        const shortName=archiveEventKinds[kind]+' · '+fault.label;
        if(fault.event_id)faultNames.set(fault.event_id,fault.label);
        const item=document.createElement('li'),title=document.createElement('strong'),info=document.createElement('p');
        title.textContent=shortName;
        info.textContent=archiveFaultDescription(fault);
        item.append(title,info);list.append(item);
        if(fault.event_id&&choices.get('fault-ids')?.fields.includes('event.active_'+kind+'_ids')){
          const locate=document.createElement('button');
          locate.type='button';locate.className='button button-secondary';locate.textContent='定位生效帧';
          locate.setAttribute('aria-label','定位'+shortName+'的生效帧');
          locate.onclick=()=>{
            if(button.disabled)return;
            selector.value='fault-ids';
            jumpFaultId=fault.event_id;
            start.value=String(Math.max(0,Math.min(session.sim_time_s,fault.start_s)));
            button.click();
          };
          item.append(locate);
        }
      }
      if(selector.value==='default'&&!frames.length&&!button.disabled&&(choices.has('fault-ids')||choices.has('fault-status')))
        selector.value=choices.has('fault-ids')?'fault-ids':'fault-status';
      updateFaultView();
    }).catch(()=>{
      if(signal.aborted)return;
      const notice=document.createElement('p');
      notice.setAttribute('role','status');
      notice.textContent='未能读取本次配置与事件记录，仍可回放遥测。';
      this.append(notice);
    });
    const start = this.querySelector('input[type=number]');
    const slider = this.querySelector('input[type=range]');
    const button = this.querySelector('button');
    const status = this.querySelector('[role=status]');
    const output = this.querySelector('pre');
    const viewport=this.querySelector('.archive-flight'),transport=this.querySelector('.archive-scene-transport');
    const maneuverViewport=this.querySelector('.archive-maneuver');
    const chartPanel=this.querySelector('.archive-scene-chart'),readouts=chartPanel.querySelectorAll('[data-scene-angle]');
    const play=transport.querySelector('[data-scene-play]'),frameLabel=transport.querySelector('output');
    const [previous,next]=transport.querySelectorAll('[data-step]');
    const selector = document.createElement('select');
    const choices = new Map([['default', { stream, fields: stream.fields.slice(0, 3) }]]);
    selector.add(new Option('默认遥测', 'default'));
    const sceneSources=archiveSceneBatches.map(fields=>{
      const stream=catalog?.find(item=>fields.every(field=>item.fields?.includes(field)));
      return stream?{stream,fields}:null;
    });
    if(sceneSources.every(Boolean)){
      const mergedSources=new Map();
      for(const source of sceneSources){
        const current=mergedSources.get(source.stream.stream_id)??{stream:source.stream,fields:[]};
        current.fields.push(...source.fields);
        mergedSources.set(source.stream.stream_id,current);
      }
      // Optional overlays must not narrow the common timeline of older archives.
      for(const {stream,fields} of mergedSources.values()){
        const extras=['orbit.eclipse_factor',...wholeGroundLinkFields,groundStationHeightField];
        if(stream.fields.includes('transfer.reference_m'))extras.push('transfer.reference_m',
          'transfer.phase','transfer.first_start_s','transfer.second_start_s','transfer.correction_start_s','transfer.arrival_s',
          'transfer.navigation_status','propulsion.total_thrust_n','attitude.truth.valid',
          ...['x','y','z'].map(axis=>'orbit.velocity_m_s_'+axis));
        fields.push(...extras.filter(key=>stream.fields.includes(key)&&!fields.includes(key)));
      }
      choices.set('scene',{streams:[...mergedSources.values()]});
      selector.add(new Option('整星三维回放','scene'));
    }
    const maneuverChoice=archiveManeuverChoice(catalog);
    if(maneuverChoice){
      choices.set('propulsion-maneuver',maneuverChoice);
      selector.add(new Option('推进与变轨','propulsion-maneuver'));
    }
    for (const [key, label, fields] of [
      ['flight', '轨道与三轴姿态', ['orbit.position_m_x', 'orbit.position_m_y',
        ...[0, 1, 2, 3].map(i => 'attitude.truth.quaternion_BN_q' + i)]],
      ['orbit_xyz', '三维轨道', ['orbit.position_m_x', 'orbit.position_m_y', 'orbit.position_m_z']],
      ['fault-ids','事件回放',['label.fault_active','event.active_fault_ids']],
      ['fault-status','故障回放',['label.fault_active']],
      ...[0,1,2,3].flatMap(i=>[
        ['component-wheel-speed-'+i,(i+1)+' 号反作用轮 · 轮速',['adcs.reaction_wheel.speed_rad_s_'+i]],
        ['component-wheel-torque-'+i,(i+1)+' 号反作用轮 · 指令与实际力矩',[
          'adcs.reaction_wheel.command_torque_nm_'+i,'adcs.reaction_wheel.applied_torque_nm_'+i]],
      ]),
      ['solar', '光照与发电', ['orbit.eclipse_factor', 'eps.solar_array_power_w']],
      ['actuator-handover', '姿控执行机构切换', actuatorFields],
      ...[0,1,2,3].map(i=>['wheel-drive-'+i,(i+1)+' 号反作用轮驱动',[
        'adcs.rw.effective_max_torque_nm_'+i,'adcs.control.applied_torque_nm_'+i,'adcs.rw.speed_rad_s_'+i]]),
      ...[0,1,2,3].map(i=>['cmg-drive-'+i,(i+1)+' 号 CMG 框架驱动',[
        'adcs.cmg.drive_limit_rad_s_'+i,'adcs.cmg.gimbal_rate_rad_s_'+i,'adcs.cmg.gimbal_angle_rad_'+i]]),
      ['actuator-initial','反作用轮摩擦与 CMG 框架角',[
        'adcs.rw.actual_friction_torque_nm_0','adcs.rw.speed_rad_s_0',cmgInstallField]],
      ['power', '发电、负载与蓄电池', ['orbit.eclipse_factor', 'eps.solar_array_power_w', 'eps.net_power_w',
        'eps.battery_soc', 'eps.battery_energy_j', 'eps.battery_capacity_j']],
      ['payload-instrument','载荷仪器模式与功耗',payloadInstrumentFields],
      ['payload-exposure','载荷传感器帧采集',payloadExposureFields],
      ...radiatorNodes.map(node=>['radiator-'+node,heaterLabel(node)+'散热器',
        [...radiatorControlFields(node),'thermal.'+node+'_temp_k']]),
      ...heaterCircuits.map(([circuit,label])=>['heater-loop-'+circuit,label+'加热回路',[
        'sensor_code','target_code','mode_code','node_temp_k','power_w','delivered_heat_w',
      ].map(field=>heaterLoopKey(circuit,field))]),
      ['pdu-recovery','配电支路恢复策略',pduRecoveryFields],
      ['pdu-shedding','低电量支路卸载顺序',pduSheddingFields],
      ['installed-load','独立功率负载',installedPowerLoadFields],
      ['battery-limits','蓄电池限值与端功率',['eps.net_power_w',...['terminal_power_w','rejected_charge_w',
        'unserved_demand_w','charge_limit_w','discharge_limit_w'].map(field=>'eps.battery.'+field)]],
      ['solar-tracking','太阳电池阵跟踪与发电',['eps.solar_tracker.tracking',
        ...[...'xyz'].map(axis=>'eps.solar_tracker.normal_b_'+axis),'eps.solar_tracker.slew_rate_rad_s',
        'eps.solar_array_power_w']],
      ['branch-power', '支路实际功耗', [wholeBranchTotal, ...wholePowerBranches.map(([key])=>key)]],
      ['thermal', '蓄电池控温与散热', ['thermal.battery_temp_c', 'thermal.heater.heater_on',
        'thermal.heater.delivered_heat_w', 'thermal.electronics_radiator_rejected_w', 'thermal.payload_radiator_rejected_w']],
      ['battery-heat', '蓄电池热收支', ['thermal.battery_temp_c', ...batteryHeatTerms.map(([key])=>key)]],
      ...Object.entries(liveSensorRouteLabels).map(([kind,label])=>['sensor-route-'+kind,label+'定姿选用',[
        ...['count','enabled_mask','used_mask','preferred'].map(field=>'adcs.sensor_route.'+kind+'.'+field),
        'adcs.fusion.source_mode','adcs.pointing_error_deg']]),
      ...Object.keys(liveSensorRouteLabels).flatMap(kind=>[1,2].map(i=>['sensor-timing-'+kind+'-'+i,
        i+' 号'+liveSensorRouteLabels[kind]+'输出',[
          ...['period_s','last_output_s','reset_count','valid'].map(field=>'adcs.sensor_timing.'+kind+'.'+i+'.'+field)]])),
      ...Object.entries(liveSensorCalibrationChannels).flatMap(([channel,[label,,axes]])=>
        [1,2].map(i=>['sensor-calibration-'+channel+'-'+i,i+' 号'+label+'标定',
          [...axes].map(axis=>calibrationPrefix(channel,i)+axis)])),
      ['magnetic-unloading','磁卸载与指向',['adcs.magnetic_unloading.enabled','adcs.magnetic_unloading.active',
        'adcs.magnetic_unloading.momentum_norm_nms','adcs.pointing_error_deg']],
      ['tank-feed','贮箱供给与推进剂消耗',tankFeedFields],
      ...[0,1,2,3].map(i=>['thruster-authorization-'+i,(i+1)+' 号推力器点火授权及推力',[
        'propulsion.thruster_authorized_'+i,'propulsion.thruster_command_on_time_s_'+i,
        'propulsion.thrust_force_n_'+i,'propulsion.burn_permitted']]),
      ['ground_link', '星地链路', ['comm.radio.selected_station', 'comm.active',
        'comm.radio.selected_station_position_m_x', 'comm.radio.selected_station_position_m_y']],
      ...[1,2,3,4].map(i=>['station-reception-'+i,i+' 号地面站接收计划',[
        ...stationReceptionFields(i),'comm.radio.selected_station']]),
      ['station-selection', '地面站选择与下传', ['comm.radio.requested_station', 'comm.radio.selected_station',
        'comm.active', 'comm.downlink_rate_bps', 'comm.cumulative_delivered_bits']],
      ...[1,2,3,4].map(i=>['storage-permission-'+i,i+' 号存储分区读写许可',storagePermissionFields(i)]),
      ...[1,2,3,4].map(i=>['storage-range-'+i,i+' 号存储分区下传范围',storageRangeFields(i)]),
      ...[1,2,3,4].map(i=>['routing-queue-'+i,i+' 号队列优先级与分流',[
        queueRoutingOverrideField,...queueRoutingFields(i),'comm.data_queue.stream_'+i+'.queue_bits']]),
      ...[1,2,3,4].map(i=>['queue-'+i, i+' 号队列调度与下传', [
        'comm.data_queue.requested_queue','comm.data_queue.active_queue','comm.data_queue.scheduler_policy',
        'comm.data_queue.stream_'+i+'.queue_bits','comm.data_queue.stream_'+i+'.downlinked_bits']]),
      ['modcod', '调制编码与下传', ['comm.transmitter.modcod_requested_profile','comm.transmitter.modcod_profile',
        'comm.link_budget.margin_db','comm.active','comm.downlink_rate_bps','comm.cumulative_delivered_bits']],
      ['mission', '任务模式与执行状态', ['mission.mode_code', 'mission.payload_requested', 'payload.active',
        'mission.downlink_requested', 'comm.downlink_rate_bps', 'label.power_safe_mode_engaged']],
      ['downlink', '下传与星上存储', ['comm.active', 'comm.downlink_rate_bps', 'data.storage_bits',
        'data.storage_capacity_bits', 'comm.cumulative_delivered_bits']],
      ['downlink-permits', '下传条件', ['mission.downlink_requested', 'comm.radio.selected_station',
        'eps.pdu.comm_enabled', 'comm.command_permitted', 'comm.link_budget.margin_ok', 'comm.active']],
      ['downlink-margin', '链路余量与下传速率', ['comm.geometric_access', 'comm.radio.selected_station',
        'comm.link_budget.predicted_ebn0_db', 'comm.link_budget.margin_db', 'comm.link_budget.margin_ok', 'comm.downlink_rate_bps']],
      ['downlink-startup','发射机状态与下传速率',[...transmitterStartupFields,'comm.downlink_rate_bps']],
      ['payload-sequence','载荷采集序列',[...payloadSequenceFields,'payload.generated_bps','payload.cumulative_observation_data_bits']],
      ['downlink-threshold','下行链路门限',linkThresholdFields],
      ['antenna-pointing','天线指向与下行链路',antennaPointingFields],
      ['downlink-rf-power','发射功率与链路',transmitterPowerFields],
      ['downlink-frequency','下行载波与链路',transmitterFrequencyFields],
      ['observation', '载荷观测与写入', ['payload.active', 'payload.generated_bps', 'data.storage_bits',
        'data.storage_capacity_bits', 'data.cumulative_admitted_bits']],
    ]) {
      if(key==='fault-status'&&choices.has('fault-ids'))continue;
      const available = catalog?.find(item => fields.every(field => item.fields?.includes(field)) &&
        (key!=='actuator-handover'||item.fields.includes(cmgInstallField)));
      if (!available) continue;
      if(key==='fault-ids'){
        for(const kind of ['degradation','constraint']){
          const pair=['label.'+kind+'_active','event.active_'+kind+'_ids'];
          if(pair.every(field=>available.fields.includes(field)))fields.push(...pair);
        }
      }
      const stationZ='comm.radio.selected_station_position_m_z';
      const selected=key==='ground_link'&&available.fields.includes(stationZ)?[...fields,stationZ]:
        key==='actuator-handover'&&actuatorEventFields.every(field=>available.fields.includes(field))?
          [...fields,...actuatorEventFields]:fields;
      const feedback=key==='downlink-startup'?transmitterModeField:
        key.startsWith('queue-')?'comm.data_queue.stream_'+key.slice(6)+'.waiting_ack_packets':null;
      if(feedback&&available.fields.includes(feedback))selected.push(feedback);
      choices.set(key, { stream: available, fields:selected });
      selector.add(new Option(label, key));
    }
    if (choices.size > 1) {
      const label = document.createElement('label');
      label.append('回放遥测 ', selector);
      start.parentElement.before(label);
    }
    let frames=[],angles=[],flight=null,chart=null,player=null,maneuverPanel=null,maneuverHistory=[];
    let playbackAnchorWallMs=null,playbackAnchorSimTimeS=null;
    function stop(){clearTimeout(player);player=null;playbackAnchorWallMs=null;playbackAnchorSimTimeS=null;play.textContent='逐帧播放'}
    function clearWindow(){
      stop();flight?.clear();viewport.hidden=true;transport.hidden=true;slider.parentElement.hidden=true;
      slider.removeAttribute('aria-valuetext');
      chartPanel.hidden=maneuverViewport.hidden=true;chart?.load([],[]);output.hidden=false;output.textContent='';
      maneuverPanel?.select?.(false);
      frames=[];angles=[];maneuverHistory=[];
    }
    signal.addEventListener('abort',()=>{stop();maneuverPanel?.dispose?.()},{once:true});
    replay.addEventListener('toggle',event=>{if(!event.target.open)stop()});
    function showFrame() {
      const index=Number(slider.value),frame=frames[index];
      if(isFaultView()&&frame){
        const {sim_time_s:t,sequence,quality,values}=frame;
        const ids=archiveActiveIds(values);
        const active=Object.keys(archiveEventKinds).filter(k=>values['label.'+k+'_active']);
        const known=ids.map(id=>faultNames.get(id)).filter(Boolean);
        const state=quality!=='GOOD'||values['label.fault_active']==null?'事件状态缺测':
          active.length?active.map(k=>archiveEventKinds[k]).join('、')+'生效':'当前无生效事件';
        const name=known.length?known.join('、'):'';
        output.textContent=[t.toFixed(2)+' s · 原始帧 #'+sequence,state,
          name,active.length&&known.length<Math.max(1,ids.length)?'此帧有未匹配到记录的事件':'' ].filter(Boolean).join('\n');
        slider.setAttribute('aria-valuetext',t.toFixed(2)+' s，'+state);
        return;
      }
      if(selector.value==='propulsion-maneuver'&&frame&&maneuverPanel){
        const {values,sim_time_s:time,sequence,quality}=frame;
        const missing=quality!=='GOOD';
        frameLabel.textContent=Number(time.toPrecision(9))+' s · 原始帧 #'+sequence+(missing?' · 遥测缺测':'');
        slider.setAttribute('aria-valuetext',frameLabel.textContent);
        previous.disabled=index===0;next.disabled=index===frames.length-1;play.disabled=frames.length<2;
        maneuverPanel.paint({values:missing?{}:values,time,history:maneuverHistory,plan:maneuverPlan});
        return;
      }
      if(selector.value==='scene'&&frame){
        const {values,sim_time_s:t,sequence,quality}=frame;
        const position=archiveOrbitFields.map(key=>values[key]);
        const q=attitudeQuaternion.map(key=>values[key]);
        frameLabel.textContent=`${t.toFixed(2)} s · 原始帧 #${sequence}`;
        slider.setAttribute('aria-valuetext',frameLabel.textContent);
        readouts.forEach((element,i)=>{element.textContent=angles[index]?`${angles[index][i].toFixed(2)}°`:'—'});
        chart.select(index);
        previous.disabled=index===0;next.disabled=index===frames.length-1;play.disabled=frames.length<2;
        if(quality!=='GOOD'||![...position,...q].every(Number.isFinite)){
          flight.clear();frameLabel.textContent+=' · 遥测缺测';return;
        }
        const track=[];
        for(let i=index;i>=0;i--){
          const sample=frames[i],point=archiveOrbitFields.map(key=>sample.values[key]);
          if(sample.sim_time_s<t-30||sample.sequence!==sequence-(index-i)||
             sample.quality!=='GOOD'||!point.every(Number.isFinite))break;
          track.unshift([sample.sim_time_s,...point]);
        }
        const light=values['orbit.eclipse_factor'];
        flight.paint({kind:'orbit'},{t,values,v:[...position.slice(0,2),...q],orbitPosition:position,
          solar:Number.isFinite(light)?[light]:null,groundLink:readLiveGroundLink(values)},track,[]);
        return;
      }
      if(/^(wheel|cmg)-drive-/.test(selector.value)&&frame){
        const cmg=selector.value.startsWith('cmg-');
        const [, ,index]=selector.value.split('-');
        const v=frame.values;
        const [limit,actual,rotation]=(cmg?
          ['adcs.cmg.drive_limit_rad_s_','adcs.cmg.gimbal_rate_rad_s_','adcs.cmg.gimbal_angle_rad_']:
          ['adcs.rw.effective_max_torque_nm_','adcs.control.applied_torque_nm_','adcs.rw.speed_rad_s_'])
          .map(key=>v[key+index]);
        const render=(value,unit)=>Number.isFinite(value)?Number(value.toPrecision(6))+' '+unit:'—';
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          '驱动上限 '+render(limit,cmg?'rad/s':'N·m'),
          (cmg?'实际框架速率 ':'实际驱动力矩 ')+render(actual,cmg?'rad/s':'N·m'),
          (cmg?'框架角 ':'实际轮速 ')+render(rotation,cmg?'rad':'rad/s')].join('\n');
        return;
      }
      if(selector.value==='actuator-handover'&&frame){
        const [primary,wheel,cmg,error]=actuatorFields.map(key=>frame.values[key]);
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence+' · '+frame.quality,
          '主用执行机构 '+(actuatorNames[primary]??'—'),
          actuatorSwitchLabel(frame.values),
          '反作用轮电机反力矩 '+actuatorTorque(wheel),
          'CMG 星体力矩 '+actuatorTorque(cmg),
          '指向误差 '+(Number.isFinite(error)?error.toFixed(3)+'°':'—')].filter(Boolean).join('\n');
        return;
      }
      if(selector.value==='actuator-initial'&&frame){
        const v=frame.values;
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence+' · '+frame.quality,
          '1 号反作用轮实际摩擦力矩 '+v['adcs.rw.actual_friction_torque_nm_0']+' N·m',
          '1 号反作用轮轮速 '+v['adcs.rw.speed_rad_s_0']+' rad/s',
          '1 号 CMG 框架角 '+v[cmgInstallField]+' rad'].join('\n');
        return;
      }
      if(selector.value==='battery-heat'&&frame){
        const temperature=frame.values['thermal.battery_temp_c'];
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence+' · '+frame.quality,
          '蓄电池温度 '+(Number.isFinite(temperature)?temperature.toFixed(3)+' °C':'—'),
          '正值流入蓄电池，负值流出',
          ...batteryHeatTerms.map(([key,label])=>label+' '+(Number.isFinite(frame.values[key])?batteryHeatUnit(frame.values[key]):'—')),
        ].join('\n');
        return;
      }
      if(selector.value==='branch-power'&&frame){
        const other=frame.values[wholeBranchTotal]-wholePowerBranches.reduce((sum,[key])=>sum+frame.values[key],0);
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence+' · '+frame.quality,
          ...[[wholeBranchTotal,'总负载'],...wholePowerBranches].map(([key,label])=>{
            const value=frame.values[key];
            return label+' '+(Number.isFinite(value)?value.toFixed(1)+' W':'—');
          }),
          ...(other>=0.1?['其他负载 '+other.toFixed(1)+' W']:[]),
        ].join('\n');
        return;
      }
      if(selector.value==='tank-feed'&&frame){
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          tankFeedSummary(frame.values)].join('\n');
        return;
      }
      if(selector.value.startsWith('storage-range-')&&frame){
        const i=Number(selector.value.split('-').at(-1));
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          storageRangeSummary(frame.values,i)].join('\n');
        return;
      }
      if(selector.value.startsWith('storage-permission-')&&frame){
        const i=Number(selector.value.split('-').at(-1));
        const [,,,,written,read]=storagePermissionFields(i).map(key=>frame.values[key]);
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          storagePermissionSummary(frame.values,i),'累计写入 '+written.toFixed(0)+' bit · 累计读取 '+read.toFixed(0)+' bit'].join('\n');
        return;
      }
      if(selector.value.startsWith('routing-queue-')&&frame){
        const i=Number(selector.value.split('-').at(-1));
        const queued=frame.values['comm.data_queue.stream_'+i+'.queue_bits'];
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          queueRoutingSummary(frame.values),Number.isFinite(queued)?'待传积压 '+queued.toFixed(0)+' bit':''].join('\n');
        return;
      }
      if(selector.value.startsWith('station-reception-')&&frame){
        const station=Number(selector.value.split('-').at(-1));
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          stationReceptionSummary(frame.values,station)].join('\n');
        return;
      }
      if(selector.value==='payload-sequence'&&frame){
        const bits=frame.values['payload.cumulative_observation_data_bits'];
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          payloadSequenceSummary(frame.values),Number.isFinite(bits)?'累计生成 '+bits.toFixed(0)+' bit':''].join('\n');
        return;
      }
      if(selector.value==='downlink-threshold'&&frame){
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          linkThresholdSummary(frame.values)].join('\n');
        return;
      }
      if(selector.value==='antenna-pointing'&&frame){
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          antennaPointingSummary(frame.values)].join('\n');
        return;
      }
      if(selector.value==='downlink-rf-power'&&frame){
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          transmitterPowerSummary(frame.values)].join('\n');
        return;
      }
      if(selector.value==='downlink-frequency'&&frame){
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          transmitterFrequencySummary(frame.values)].join('\n');
        return;
      }
      if(selector.value==='downlink-startup'&&frame){
        const rate=frame.values['comm.downlink_rate_bps'];
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          transmitterModeSummary(frame.values),
          '实际下传 '+(Number.isFinite(rate)?rate.toFixed(0)+' bit/s':'—')].join('\n');
        return;
      }
      if((selector.value==='payload-instrument'||selector.value==='payload-exposure')&&frame){
        const describe=selector.value==='payload-instrument'?payloadInstrumentEffect:payloadExposureEffect;
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,describe(frame.values)].join('\n');
        return;
      }
      if(selector.value.startsWith('radiator-')&&frame){
        const node=selector.value.slice('radiator-'.length),temperature=frame.values['thermal.'+node+'_temp_k'];
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          radiatorSummary(frame.values,node),
          '节点温度 '+(Number.isFinite(temperature)?(temperature-273.15).toFixed(2)+' °C':'—')].join('\n');
        return;
      }
      if(selector.value.startsWith('heater-loop-')&&frame){
        const circuit=selector.value.slice('heater-loop-'.length);
        const read=field=>heaterLoopValue(frame.values,circuit,field);
        const sensor=heaterNodes[read('sensor_code')-1]?.[1]??'—',target=heaterNodes[read('target_code')-1]?.[1]??'—';
        const measure=(value,unit)=>Number.isFinite(value)?value.toFixed(2)+' '+unit:'—';
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          heaterLabel(circuit)+'回路 · '+(heaterModeNames[read('mode_code')]??'模式缺测'),
          '测点 '+sensor+' '+measure(read('node_temp_k')-273.15,'°C')+' · 受热节点 '+target,
          '实际电功率 '+measure(read('power_w'),'W')+' · 实际供热 '+measure(read('delivered_heat_w'),'W')].join('\n');
        return;
      }
      if(selector.value==='pdu-shedding'&&frame){
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          pduSheddingSummary(frame.values)].join('\n');
        return;
      }
      if((selector.value==='pdu-recovery'||selector.value==='installed-load')&&frame){
        const recovery=selector.value==='pdu-recovery',values=frame.values;
        const mask=values[pduRecoveryFields[3]];
        const off=recovery&&pduRecoveryBranches.filter((_,i)=>(mask&(1<<i))!==0);
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          recovery?pduRecoverySummary(values):installedLoadSummary(values),
          ...(off?.length?['待恢复支路 '+off.join('、')]:[])].join('\n');
        return;
      }
      if(selector.value==='battery-limits'&&frame){
        const values=frame.values,watts=(key,missing='—')=>Number.isFinite(values[key])?
          Number(values[key].toPrecision(6))+' W':missing;
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          '充电上限 '+watts('eps.battery.charge_limit_w','未设置')+' · 放电上限 '+watts('eps.battery.discharge_limit_w','未设置'),
          '电源净功率 '+watts('eps.net_power_w')+' · 电池端功率 '+watts('eps.battery.terminal_power_w'),
          '未接纳充电功率 '+watts('eps.battery.rejected_charge_w')+' · 未供足负载功率 '+watts('eps.battery.unserved_demand_w')].join('\n');
        return;
      }
      if(selector.value==='solar-tracking'&&frame){
        const values=frame.values,mode=values['eps.solar_tracker.tracking'];
        const format=(value,unit='')=>Number.isFinite(value)?Number(value.toPrecision(6))+(unit?' '+unit:''):'—';
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          ({1:'跟踪太阳',0:'已停驻'}[mode]??'阵面模式缺测'),
          '星体系阵面法向 '+[...'xyz'].map(axis=>format(values['eps.solar_tracker.normal_b_'+axis])).join(' / '),
          '阵面角速度 '+format(values['eps.solar_tracker.slew_rate_rad_s'],'rad/s'),
          '发电功率 '+format(values['eps.solar_array_power_w'],'W')].join('\n');
        return;
      }
      if(selector.value.startsWith('thruster-authorization-')&&frame){
        const i=Number(selector.value.split('-').at(-1)),values=frame.values;
        const timing=values['propulsion.thruster_command_on_time_s_'+i],thrust=values['propulsion.thrust_force_n_'+i];
        const authorized=values['propulsion.thruster_authorized_'+i];
        const format=(value,unit)=>Number.isFinite(value)?Number(value.toPrecision(6))+' '+unit:'—';
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          (i+1)+' 号推力器 · '+({1:'已授权点火',0:'已禁止点火'}[authorized]??'授权遥测缺测'),
          '指令脉宽 '+format(timing,'s')+' · 实际推力 '+format(thrust,'N')].join('\n');
        return;
      }
      if(selector.value.startsWith('sensor-calibration-')&&frame){
        const [channel,i]=selector.value.slice('sensor-calibration-'.length).split('-');
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          liveCalibrationText(frame.values,channel,i)].filter(Boolean).join('\n');
        return;
      }
      if(selector.value.startsWith('sensor-timing-')&&frame){
        const [kind,i]=selector.value.slice(14).split('-'),v=frame.values,prefix='adcs.sensor_timing.'+kind+'.'+i+'.';
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          '输出周期 '+(v[prefix+'period_s']>0?v[prefix+'period_s']+' s':'随积分步'),
          v[prefix+'valid']?'测量有效':'等待有效测量',
          '最近输出 '+(v[prefix+'last_output_s']>=0?v[prefix+'last_output_s'].toFixed(2)+' s':'—'),
          '复位 '+v[prefix+'reset_count']+' 次'].join('\n');
        return;
      }
      if(selector.value.startsWith('sensor-route-')&&frame){
        const v=frame.values,prefix='adcs.sensor_route.'+selector.value.slice(13)+'.';
        const preferred=v[prefix+'preferred'];
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          '已接入 '+liveSensorUnits(v[prefix+'enabled_mask']),
          preferred?'指定主用 '+preferred+' 号':'装机策略',
          '实际采用 '+liveSensorUnits(v[prefix+'used_mask']),
          ...(v['adcs.fusion.source_mode']===8?['保持上次有效姿态']:[])].join('\n');
        return;
      }
      if(selector.value==='magnetic-unloading'&&frame){
        const v=frame.values;
        const scalar=(key,digits,unit)=>Number.isFinite(v[key])?v[key].toFixed(digits)+' '+unit:'—';
        const enabled=v['adcs.magnetic_unloading.enabled'],active=v['adcs.magnetic_unloading.active'];
        const state=active?'正在磁卸载':enabled?'等待磁卸载执行条件':'磁卸载已停止';
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,state,
          '轮组角动量 '+scalar('adcs.magnetic_unloading.momentum_norm_nms',4,'N·m·s'),
          '指向误差 '+scalar('adcs.pointing_error_deg',4,'°')].join('\n');
        return;
      }
      if(selector.value.startsWith('queue-')&&frame){
        const v=frame.values,queue=selector.value.slice(6),prefix='comm.data_queue.stream_'+queue+'.';
        const bits=key=>Number.isFinite(v[key])?v[key].toFixed(0)+' bit':'—';
        const selected=v['comm.data_queue.requested_queue'];
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          '最新请求 '+(selected>0?selected+' 号队列':selected===0?'自动调度':'—'),
          '实际调度 '+liveQueuePolicyLabel(v),
          '累计下传 '+bits(prefix+'downlinked_bits'),'待传积压 '+bits(prefix+'queue_bits'),
          ...(Number.isFinite(v[prefix+'waiting_ack_packets'])?['待确认 '+v[prefix+'waiting_ack_packets']+' 包']:[])].join('\n');
        return;
      }
      if(selector.value==='modcod'&&frame){
        const v=frame.values, requested=v['comm.transmitter.modcod_requested_profile'];
        const unit=(key,digits,suffix)=>Number.isFinite(v[key])?v[key].toFixed(digits)+' '+suffix:'—';
        output.textContent=[frame.sim_time_s+' s · 原始帧 #'+frame.sequence,
          '选档方式 '+(requested>0?'固定 '+liveModcodProfiles[requested]:requested===0?'自适应':'未启用'),
          '实际档位 '+(liveModcodProfiles[v['comm.transmitter.modcod_profile']]??'—'),
          '链路余量 '+unit('comm.link_budget.margin_db',2,'dB'),
          '下传速率 '+unit('comm.downlink_rate_bps',0,'bit/s'),
          '累计下传 '+unit('comm.cumulative_delivered_bits',0,'bit')].join('\n');
        return;
      }
      output.textContent = frame ? [frame.sim_time_s + ' s · #' + frame.sequence + ' · ' + frame.quality,
        ...Object.entries(frame.values).map(([field, value]) => field + ' = ' + (value ?? '缺测'))].join('\n') : '';
    }
    function move(index){slider.value=String(index);showFrame()}
    slider.addEventListener('input',()=>{stop();showFrame()});
    previous.onclick=()=>{stop();move(Number(slider.value)-1)};
    next.onclick=()=>{stop();move(Number(slider.value)+1)};
    play.onclick=()=>{
      if(player){stop();return}
      if(frames.length<2)return;
      if(Number(slider.value)===frames.length-1)move(0);
      const startIndex=Number(slider.value);
      playbackAnchorWallMs=performance.now();
      playbackAnchorSimTimeS=frames[startIndex].sim_time_s;
      play.textContent='暂停播放';
      function tick(){
        const i=Number(slider.value);
        if(i>=frames.length-1){stop();return}
        const nextTime=frames[i+1].sim_time_s;
        const currentTime=frames[i].sim_time_s;
        if(!Number.isFinite(nextTime)||!Number.isFinite(currentTime)||nextTime<=currentTime){
          stop();status.textContent='回放时间轴无效：原始仿真时间必须严格递增。';return;
        }
        // Anchor every frame to the original simulation clock. Scheduling
        // against the previous callback would accumulate timer/render drift.
        const targetWallMs=playbackAnchorWallMs+(nextTime-playbackAnchorSimTimeS)*1000;
        const delayMs=Math.max(0,targetWallMs-performance.now());
        player=setTimeout(()=>{player=null;move(i+1);tick()},delayMs);
      }
      tick();
    };
    const isFaultView=()=>selector.value==='fault-ids'||selector.value==='fault-status';
    const updateFaultView=()=>{
      const hasFaultStream=choices.has('fault-ids')||choices.has('fault-status');
      faultList.hidden=!faultList.children.length||(hasFaultStream&&!isFaultView());
      output.classList.toggle('archive-fault-frame',isFaultView());
      this.querySelector('[data-source]').hidden=isFaultView();
    };
    selector.addEventListener('change', () => {
      clearWindow();
      updateFaultView();
      status.textContent = '';
    });
    button.addEventListener('click', async () => {
      const from = start.valueAsNumber;
      clearWindow();
      if (!Number.isFinite(from) || from < 0 || from > session.sim_time_s) {
        status.textContent = '请输入会话时间范围内的起始时间（0～' + session.sim_time_s + ' 秒）。';
        return;
      }
      const selected=choices.get(selector.value);
      const selectedStream=selected.stream??selected.streams?.[0]?.stream;
      const fields=selected.fields;
      const scene=selector.value==='scene';
      const maneuver=selector.value==='propulsion-maneuver';
      const windowSeconds = Math.min(60, (selectedStream.sample_s || 1) * 1000);
      const readFields=(source,keys,transferWindow=maneuver)=>{
        const query=new URLSearchParams({start_s:from,end_s:from+windowSeconds,fields:keys.join(','),max_rows:3000});
        if(transferWindow){
          query.set('maneuver','true');
          query.set('max_rows','1001');
        }
        return api('/interactive/sessions/'+encodeURIComponent(id)+'/telemetry-history/'+encodeURIComponent(source.stream_id)+'?'+query);
      };
      button.disabled = true;
      selector.disabled = true;
      this.querySelector('[data-source]').textContent = id + ' · ' + selectedStream.stream_id;
      status.textContent = '正在核验归档…';
      try {
        const sceneBatches=scene?selected.streams.flatMap(({stream,fields})=>{
          // Read the vectors together: each request verifies the entire sealed journal.
          const transfer=fields.includes('transfer.reference_m')
            ?fields.filter(key=>archiveManeuverFields.includes(key)):[];
          const other=fields.filter(key=>!transfer.includes(key));
          const batches=transfer.length?[{stream,fields:transfer,transferWindow:true}]:[];
          for(let i=0;i<other.length;i+=6)batches.push({stream,fields:other.slice(i,i+6)});
          return batches;
        }):null;
        const record=scene
          ?joinArchiveScene(await Promise.all(sceneBatches.map(batch=>readFields(batch.stream,batch.fields,batch.transferWindow))),id,selectedStream.stream_id)
          :await readFields(selectedStream,fields);
        if(signal.aborted)return;
        if (record.session_id !== id || !record.exact_original_samples) throw new Error('归档来源不一致');
        if(maneuver&&record.frames.length&&!maneuverPanel){
          const {mountManeuverPanel}=await import('./propulsion-maneuver-view.js');
          if(signal.aborted)return;
          maneuverPanel=mountManeuverPanel(maneuverViewport);
        }
        frames = record.frames;
        if(maneuver&&frames.length){
          maneuverHistory=frames.map(({values,sim_time_s:time,sequence,quality})=>({
            time,sequence,values:quality==='GOOD'?values:{},
          }));
          maneuverViewport.hidden=false;transport.hidden=false;output.hidden=true;
          maneuverPanel.select?.(true);
        }
        if(scene&&frames.length){
          flight??=mountLiveFlightView(viewport,signal);
          chart??=mountArchiveSceneChart(chartPanel,signal,index=>{stop();move(index)});
          angles=frames.map(frame=>frame.quality==='GOOD'?liveEulerAngles(attitudeQuaternion.map(key=>frame.values[key])):null);
          flight.select(true,true,true,false,true);
          viewport.hidden=false;transport.hidden=false;chartPanel.hidden=false;output.hidden=true;
          chart.load(frames,angles);
        }
        status.textContent = frames.length + ' 条原始采样 · ' + (record.gaps.length ? '检测到序号缺口' : '序号连续');
        slider.max = String(Math.max(0, frames.length - 1));
        slider.value = '0';
        slider.parentElement.hidden = !frames.length;
        if(jumpFaultId){
          const index=frames.findIndex(frame=>archiveActiveIds(frame.values).includes(jumpFaultId));
          if(index>=0)slider.value=String(index);
          else status.textContent='当前时间窗内没有该事件的生效原始帧。';
        }
        showFrame();
      } catch (error) {
        status.textContent = '读取失败：' + error.message;
      } finally {
        jumpFaultId=null;
        button.disabled = false;
        selector.disabled = false;
      }
    });
  }
});
