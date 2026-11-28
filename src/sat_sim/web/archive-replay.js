// Read a bounded window of the sealed journal. Scrubbing selects an original sample.
const archiveOrbitFields=['orbit.position_m_x','orbit.position_m_y','orbit.position_m_z'];
const archiveSceneBatches=[[...archiveOrbitFields,'orbit.eclipse_factor'],attitudeQuaternion,
  [...wholeGroundLinkFields,groundStationHeightField]];

function joinArchiveScene(records,sessionId,streamId){
  const first=records[0];
  if(records.some(record=>record.session_id!==sessionId||record.stream!==streamId||!record.exact_original_samples||
    record.frames.length!==first.frames.length||record.frames.some((frame,index)=>{
      const base=first.frames[index];
      return frame.sequence!==base.sequence||frame.sim_time_s!==base.sim_time_s||frame.quality!==base.quality;
    })))throw new Error('原始帧不一致');
  return {...first,frames:first.frames.map((frame,index)=>({
    ...frame,values:Object.assign({},...records.map(record=>record.frames[index].values)),
  }))};
}

customElements.define('sat-archive-replay', class extends HTMLElement {
  disconnectedCallback(){this.archiveController?.abort();this.sessionId=null}
  setSession(session, api, catalog = session?.telemetry_catalog) {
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
      <p data-source></p><section class="archive-window-controls">
      <label>起始时间（秒） <input type="number" min="0" step="any" value="0"></label>
      <button class="button button-secondary" type="button">读取时间窗</button></section>
      <p role="status"></p><section class="archive-scene-transport" hidden>
        <button class="button button-secondary" type="button" data-step="-1" aria-label="上一原始帧">‹</button>
        <button class="button button-secondary" type="button" data-scene-play>逐帧播放</button>
        <button class="button button-secondary" type="button" data-step="1" aria-label="下一原始帧">›</button>
        <output data-frame-label></output></section>
      <label class="archive-time-cursor" hidden>时间游标 <input type="range" min="0" step="1"></label>
      <section class="archive-flight is-overview" hidden></section>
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
    api('/interactive/sessions/'+encodeURIComponent(id)+'/configuration-preview').then(record=>{
      if(signal.aborted||record.session_id!==id||!record.rows?.length)return;
      const details=document.createElement('details'),summary=document.createElement('summary');
      summary.textContent='查看本次仿真配置';
      details.append(summary,renderConfigurationRows(record.rows,'会话初始配置'));
      this.prepend(details);
    }).catch(()=>{});
    const start = this.querySelector('input[type=number]');
    const slider = this.querySelector('input[type=range]');
    const button = this.querySelector('button');
    const status = this.querySelector('[role=status]');
    const output = this.querySelector('pre');
    const viewport=this.querySelector('.archive-flight'),transport=this.querySelector('.archive-scene-transport');
    const chartPanel=this.querySelector('.archive-scene-chart'),readouts=chartPanel.querySelectorAll('[data-scene-angle]');
    const play=transport.querySelector('[data-scene-play]'),frameLabel=transport.querySelector('output');
    const [previous,next]=transport.querySelectorAll('[data-step]');
    const selector = document.createElement('select');
    const choices = new Map([['default', { stream, fields: stream.fields.slice(0, 3) }]]);
    selector.add(new Option('默认遥测', 'default'));
    const sceneStream=catalog?.find(item=>archiveSceneBatches.flat().every(field=>item.fields?.includes(field)));
    if(sceneStream){
      choices.set('scene',{stream:sceneStream});
      selector.add(new Option('整星三维回放','scene'));
    }
    for (const [key, label, fields] of [
      ['flight', '轨道与三轴姿态', ['orbit.position_m_x', 'orbit.position_m_y',
        ...[0, 1, 2, 3].map(i => 'attitude.truth.quaternion_BN_q' + i)]],
      ['orbit_xyz', '三维轨道', ['orbit.position_m_x', 'orbit.position_m_y', 'orbit.position_m_z']],
      ['solar', '光照与发电', ['orbit.eclipse_factor', 'eps.solar_array_power_w']],
      ['actuator-handover', '姿控执行机构切换', actuatorFields],
      ['actuator-initial','反作用轮摩擦与 CMG 框架角',[
        'adcs.rw.actual_friction_torque_nm_0','adcs.rw.speed_rad_s_0',cmgInstallField]],
      ['power', '发电、负载与蓄电池', ['orbit.eclipse_factor', 'eps.solar_array_power_w', 'eps.net_power_w',
        'eps.battery_soc', 'eps.battery_energy_j', 'eps.battery_capacity_j']],
      ['branch-power', '支路实际功耗', [wholeBranchTotal, ...wholePowerBranches.map(([key])=>key)]],
      ['thermal', '蓄电池控温与散热', ['thermal.battery_temp_c', 'thermal.heater.heater_on',
        'thermal.heater.delivered_heat_w', 'thermal.electronics_radiator_rejected_w', 'thermal.payload_radiator_rejected_w']],
      ['battery-heat', '蓄电池热收支', ['thermal.battery_temp_c', ...batteryHeatTerms.map(([key])=>key)]],
      ['ground_link', '星地链路', ['comm.radio.selected_station', 'comm.active',
        'comm.radio.selected_station_position_m_x', 'comm.radio.selected_station_position_m_y']],
      ['mission', '任务模式与执行状态', ['mission.mode_code', 'mission.payload_requested', 'payload.active',
        'mission.downlink_requested', 'comm.downlink_rate_bps', 'label.power_safe_mode_engaged']],
      ['downlink', '下传与星上存储', ['comm.active', 'comm.downlink_rate_bps', 'data.storage_bits',
        'data.storage_capacity_bits', 'comm.cumulative_delivered_bits']],
      ['downlink-permits', '下传条件', ['mission.downlink_requested', 'comm.radio.selected_station',
        'eps.pdu.comm_enabled', 'comm.command_permitted', 'comm.link_budget.margin_ok', 'comm.active']],
      ['downlink-margin', '链路余量与下传速率', ['comm.geometric_access', 'comm.radio.selected_station',
        'comm.link_budget.predicted_ebn0_db', 'comm.link_budget.margin_db', 'comm.link_budget.margin_ok', 'comm.downlink_rate_bps']],
      ['downlink-startup', '发射机启动与下传速率', ['comm.transmitter.startup_requested',
        'comm.transmitter.startup_powered', 'comm.transmitter.startup_ready', 'comm.transmitter.startup_elapsed_s',
        'comm.radio.selected_station', 'comm.downlink_rate_bps']],
      ['observation', '载荷观测与写入', ['payload.active', 'payload.generated_bps', 'data.storage_bits',
        'data.storage_capacity_bits', 'data.cumulative_admitted_bits']],
    ]) {
      const available = catalog?.find(item => fields.every(field => item.fields?.includes(field)) &&
        (key!=='actuator-handover'||item.fields.includes(cmgInstallField)));
      if (!available) continue;
      const stationZ='comm.radio.selected_station_position_m_z';
      const selected=key==='ground_link'&&available.fields.includes(stationZ)?[...fields,stationZ]:
        key==='actuator-handover'&&actuatorEventFields.every(field=>available.fields.includes(field))?
          [...fields,...actuatorEventFields]:fields;
      choices.set(key, { stream: available, fields:selected });
      selector.add(new Option(label, key));
    }
    if (choices.size > 1) {
      const label = document.createElement('label');
      label.append('回放遥测 ', selector);
      start.parentElement.before(label);
    }
    let frames=[],angles=[],flight=null,chart=null,player=null;
    function stop(){clearTimeout(player);player=null;play.textContent='逐帧播放'}
    function clearWindow(){
      stop();flight?.clear();viewport.hidden=true;transport.hidden=true;slider.parentElement.hidden=true;
      slider.removeAttribute('aria-valuetext');
      chartPanel.hidden=true;chart?.load([],[]);output.hidden=false;output.textContent='';frames=[];angles=[];
    }
    signal.addEventListener('abort',stop,{once:true});
    this.querySelector('details').addEventListener('toggle',event=>{if(!event.target.open)stop()});
    function showFrame() {
      const index=Number(slider.value),frame=frames[index];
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
        flight.paint({kind:'orbit'},{v:[...position.slice(0,2),...q],orbitPosition:position,
          solar:Number.isFinite(light)?[light]:null,groundLink:readLiveGroundLink(values)},track,[]);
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
      output.textContent = frame ? [frame.sim_time_s + ' s · #' + frame.sequence + ' · ' + frame.quality,
        ...Object.entries(frame.values).map(([field, value]) => field + ' = ' + (value ?? '缺测'))].join('\n') : '';
    }
    function move(index){slider.value=String(index);showFrame()}
    slider.addEventListener('input',()=>{stop();showFrame()});
    previous.onclick=()=>{stop();move(Number(slider.value)-1)};
    next.onclick=()=>{stop();move(Number(slider.value)+1)};
    play.onclick=()=>{
      if(player){stop();return}
      if(Number(slider.value)===frames.length-1)move(0);
      play.textContent='暂停播放';
      function tick(){
        const i=Number(slider.value);
        if(i>=frames.length-1){stop();return}
        player=setTimeout(()=>{move(i+1);tick()},Math.max(100,(frames[i+1].sim_time_s-frames[i].sim_time_s)*1000));
      }
      tick();
    };
    selector.addEventListener('change', () => {
      clearWindow();
      status.textContent = '';
    });
    button.addEventListener('click', async () => {
      const from = start.valueAsNumber;
      clearWindow();
      if (!Number.isFinite(from) || from < 0 || from > session.sim_time_s) {
        status.textContent = '请输入会话时间范围内的起始时间（0～' + session.sim_time_s + ' 秒）。';
        return;
      }
      const { stream: selectedStream, fields } = choices.get(selector.value);
      const scene=selector.value==='scene';
      const windowSeconds = Math.min(60, (selectedStream.sample_s || 1) * 1000);
      const readFields=keys=>{
        const query=new URLSearchParams({start_s:from,end_s:from+windowSeconds,fields:keys.join(','),max_rows:3000});
        return api('/interactive/sessions/'+encodeURIComponent(id)+'/telemetry-history/'+encodeURIComponent(selectedStream.stream_id)+'?'+query);
      };
      button.disabled = true;
      selector.disabled = true;
      this.querySelector('[data-source]').textContent = id + ' · ' + selectedStream.stream_id;
      status.textContent = '正在核验归档…';
      try {
        const record=scene?joinArchiveScene(await Promise.all(archiveSceneBatches.map(readFields)),id,selectedStream.stream_id):
          await readFields(fields);
        if(signal.aborted)return;
        if (record.session_id !== id || !record.exact_original_samples) throw new Error('归档来源不一致');
        frames = record.frames;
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
        showFrame();
      } catch (error) {
        status.textContent = '读取失败：' + error.message;
      } finally {
        button.disabled = false;
        selector.disabled = false;
      }
    });
  }
});
