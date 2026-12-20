const $=id=>document.getElementById(id);
const limits={
  soc:['最低荷电状态（%）',30,0,100],storage:['最高存储占用（%）',90,0,100],
  hot:['电池高温（°C）',45,-50,150],cold:['电池低温（°C）',0,-100,100],
  capacity:['最低电池容量（Wh）',100,0,100000],efficiency:['最低发电效率（%）',20,0,100],
  fuel:['最低推进剂余量（kg）',.1,0,100],viscous:['黏性摩擦上限（μN·m·s/rad）',150,.001,10000],
  coulomb:['库仑摩擦上限（μN·m）',2000,.001,10000]
};
const fields={state_gain:['连续状态观测权重（0–1）',1,0,1],...limits};
const actions={pause:'暂停时间线',resume:'恢复时间线',cancel:'取消时间线'};
const statuses=['未编排','已加载','执行中','已暂停','已完成','已取消'];
const modes={standby:'待机',observation:'观测',downlink:'数传',safe:'安全',inertialPoint:'惯性指向'};
const colors=['#ffce88','#89e1d2','#94bfff','#e69be8'];
const name=i=>['基准','方案 A','方案 B','方案 C'][i];
const metrics={
 'eps.battery_energy_j':['蓄电池储能（Wh）',1/3600],
 'eps.net_power_w':['电池净功率（W）'],
 'thermal.battery.heater_heat_w':['蓄电池加热功率（W）'],
 'thermal.battery.conduction_net_w':['蓄电池净导热（W）'],
 'thermal.battery.radiation_net_w':['蓄电池净辐射（W）'],
 'thermal.battery.net_heat_w':['蓄电池净热流（W）'],
 'adcs.controller_k':['姿控比例增益'],'adcs.controller_p':['姿控微分增益'],
 'eps.battery_soc':['荷电状态（%）',100],'thermal.battery_temp_c':['电池温度（°C）'],
 'data.storage_bits':['星上存储（Mbit）',1e-6],'adcs.pointing_error_deg':['指向误差（°）'],
 'comm.downlink_rate_bps':['下传速率（Mbit/s）',1e-6],'payload.generated_bps':['数据生成率（Mbit/s）',1e-6],
 'eps.solar_array_power_w':['发电功率（W）'],'propulsion.fuel_mass_kg':['推进剂（kg）'],
 'thermal.comm_temp_c':['数传温度（°C）'],'thermal.payload_temp_c':['载荷温度（°C）'],
 'thermal.propulsion_temp_c':['推进温度（°C）'],'data.storage_capacity_bits':['存储容量（Mbit）',1e-6],
 'mission.mode_code':['任务模式'],'mission.timeline.status':['时间线状态'],
 'mission.timeline.completed_steps':['已执行任务'],'mission.timeline.remaining_steps':['剩余任务'],
 'mission.commands.executed':['已执行定时遥控'],'mission.commands.rejected':['被拒定时遥控'],'mission.commands.pending':['待发定时遥控'],'payload.active':['观测执行'],'comm.active':['下传执行'],
 'thermal.heater.heater_on':['加热器'],'propulsion.enabled':['推进使能'],'label.power_safe_mode_engaged':['低电保护']
};
for(const [i,a] of [...'xyz'].entries()){
 metrics['orbit.position_m_'+a]=['位置 '+a.toUpperCase()+'（km）',.001];
 metrics['orbit.velocity_m_s_'+a]=['速度 '+a.toUpperCase()+'（m/s）'];
 metrics['attitude.truth.omega_BN_B_'+a]=['角速率 '+a.toUpperCase()+'（rad/s）'];
 metrics['adcs.rw.viscous_friction_nms_'+i]=[(i+1)+' 号轮黏性摩擦（μN·m·s/rad）',1e6];
 metrics['adcs.rw.coulomb_friction_nm_'+i]=[(i+1)+' 号轮库仑摩擦（μN·m）',1e6];
 metrics['adcs.rw.actual_speed_rad_s_'+i]=[(i+1)+' 号轮实际轮速（rad/s）'];
 metrics['adcs.rw.actual_applied_torque_nm_'+i]=[(i+1)+' 号轮电机力矩（N·m）'];
 metrics['adcs.rw.actual_friction_torque_nm_'+i]=[(i+1)+' 号轮摩擦力矩（N·m）'];
 metrics['adcs.rw.speed_rad_s_'+i]=[(i+1)+' 号轮（rad/s）'];
}
for(let i=0;i<4;i++)metrics['attitude.truth.quaternion_BN_q'+i]=['姿态四元数 q'+i];
Object.assign(metrics,{
 'comm.cumulative_delivered_bits':['星上累计下传（Mbit）',1e-6],
 'data.cumulative_withdrawn_bits':['累计读出（Mbit）',1e-6],
 'adcs.imu_1.sample_time_s':['惯导采样时间（秒）'],
 'orbit.eclipse_factor':['日照比例'],'comm.geometric_access':['地面站可见'],
 'comm.radio.selected_station':['当前站号（0 无站）'],'comm.radio.visible_station_count':['可见站数'],
 'native_time_s':['原生时钟（秒）']
});
for(let i=0;i<3;i++)metrics['adcs.control.applied_torque_nm_'+i]=[(i+1)+' 号轮力矩（N·m）'];
for(let i=1;i<=2;i++){
 const prefix='comm.data_queue.stream_'+i+'.';
 for(const [k,title] of Object.entries({queue_bits:'积压',assembly_bits:'组包中',downlinked_bits:'已下传'}))
   metrics[prefix+k]=[i+' 号队列'+title+'（kbit）',.001];
}
for(let i=1;i<=2;i++)metrics['comm.data_queue.stream_'+i+'.waiting_ack_packets']=[i+' 号队列待确认包数'];
Object.assign(metrics,{
 'transfer.phase':['变轨执行阶段'],
 'payload.frame_count':['累计采集帧数'],'payload.dropped_frames':['累计丢帧数'],
 'payload.valid_frames':['累计保留帧数'],'payload.last_sample_s':['最近有效采样时刻（s）'],
 'payload.measurement_valid':['当前测量有效性'],'payload.last_truth_deg':['最近有效帧离轴角真值（°）'],
 'payload.last_measured_deg':['最近有效帧离轴角读数（°）'],'payload.last_error_deg':['最近有效帧测量误差（°）'],
 'payload.cumulative_bits':['累计生成量（Mbit）',1e-6],'payload.rate_ratio':['单帧数据保留比例（%）',100],
 'propulsion.rating_n':['单台额定推力（N）'],
 'propulsion.isp_s':['有效比冲（s）'],
 'propulsion.burned_kg':['点火消耗（g）',1000],
 'propulsion.leaked_kg':['累计泄漏（g）',1000],
 'propulsion.leak_rate_kg_s':['泄漏速率（g/s）',1000],
 'propulsion.total_thrust_n':['实际总推力（N）'],
 'propulsion.impulse_ns':['累计冲量（N·s）'],
 'propulsion.propellant_used_kg':['推进剂消耗（g）',1000],
 'propulsion.burn_permitted':['点火许可'],
 'transfer.position_error_m':['目标位置误差（m）'],
 'transfer.velocity_error_m_s':['目标速度误差（mm/s）',1000],
 'comm.transmitter.startup_elapsed_s':['发射机启动计时（s）'],
 'comm.transmitter.startup_ready':['发射机就绪'],
 'comm.transmitter.modcod_profile':['调制编码档位'],
 'comm.transmitter.modcod_rate_bps':['调制编码速率（kbit/s）',.001],
 'comm.link_budget.margin_db':['链路余量（dB）'],
 'comm.link_budget.link_active':['链路接通'],
 'ground_station.station_1.available':['1 号站窗口'],
 'ground_station.station_2.available':['2 号站窗口'],
 'comm.fec.ack_count':['累计确认次数'],'comm.fec.nack_count':['累计否定确认次数'],
 'comm.fec.timeout_count':['确认超时次数'],'comm.fec.retransmitted_packets':['累计重传包数'],
 'comm.fec.waiting_feedback_packets':['待反馈包数'],'comm.fec.window_slots_used':['在途窗口占用（包）'],
 'comm.ground_rx.buffered_packets':['地面乱序缓存（包）'],'comm.ground_rx.duplicate_packets':['地面重复包数'],
 'comm.ground_rx.delivered_bits':['地面累计交付（kbit）',.001]
});
for(let i=0;i<3;i++){
 const wheel='反作用轮 '+(i+1)+' · ';
 for(const [key,title,scale] of [['event_active','事件生效',1],['remaining_s','剩余时间（秒）',1],['progress','摩擦退化进度（%）',100],['effective_drag_nms','附加黏性摩擦（N·m·s/rad）',1],['effective_max_torque_nm','可用力矩上限（N·m）',1]])metrics['adcs.rw.'+key+'_'+i]=[wheel+title,scale];
}
metrics['adcs.star_tracker.valid']=['星敏感器 · 测量有效'];
metrics['adcs.sensor.imu_sample_valid']=['惯性测量单元 · 采样有效'];
for(let i=0;i<4;i++){
 metrics['adcs.star_tracker.q'+i]=['星敏感器 · 输出四元数 q'+i];
 metrics['adcs.star_tracker.raw_q'+i]=['星敏感器 · 原始四元数 q'+i];
}
for(const axis of 'xyz'){
 metrics['adcs.sensor.gyro_bias_rad_s_'+axis]=['陀螺 · '+axis.toUpperCase()+' 轴偏置（°/s）',180/Math.PI];
 metrics['adcs.sensor.gyro_measured_rad_s_'+axis]=['陀螺 · '+axis.toUpperCase()+' 轴测量（°/s）',180/Math.PI];
}
for(const [k,label] of [['star','星敏感器掉测'],['gyro','陀螺偏置突变']]){
 metrics['adcs.sensor.'+k+'_active']=[label+' · 生效状态'];
 metrics['adcs.sensor.'+k+'_remaining_s']=[label+' · 剩余时间（秒）'];
}
const vectorNames={sun:'太阳敏感器掉测',mag:'磁强计掉测',sun_drift:'太阳敏感器偏置漂移',mag_drift:'磁强计偏置漂移'};
for(const [kind,label] of Object.entries(vectorNames)){
 metrics['adcs.sensor.'+kind+'_active']=[label+' · 生效状态'];
 metrics['adcs.sensor.'+kind+'_remaining_s']=[label+' · 剩余时间（秒）'];
}
metrics['adcs.sun_sensor.valid']=['太阳敏感器 · 测量有效'];
metrics['adcs.magnetometer.valid']=['磁强计 · 测量有效'];
metrics['adcs.sensor.sun_bias_deg']=['太阳敏感器 · X 方向偏置（°）'];
metrics['adcs.sensor.mag_bias_ut']=['磁强计 · 偏置（μT）'];
for(const a of 'xyz'){
 const axis=a.toUpperCase();
 metrics['adcs.sun_sensor.direction_b_'+a]=['太阳敏感器 · 星体 '+axis+' 方向分量'];
 metrics['adcs.sun_sensor.raw_direction_b_'+a]=['太阳敏感器 · 原始 '+axis+' 方向分量'];
 metrics['adcs.magnetometer.tesla_'+a]=['磁强计 · '+axis+' 轴（μT）',1e6];
 metrics['adcs.magnetometer.raw_tesla_'+a]=['磁强计 · 原始 '+axis+' 轴（μT）',1e6];
}
Object.assign(metrics,{
 'comm.tx_power_ratio':['发射机射频功率保留比例（%）',100],
 'comm.outage':['下行链路中断']
});
for(const i of [1,2]){
 metrics['comm.partition_'+i+'.readable']=[i+' 号分区可读'];
 metrics['comm.partition_'+i+'.writable']=[i+' 号分区可写'];
}
const thermalNames={heater:'蓄电池加热器失效',radiator:'散热器性能下降',conductance:'蓄电池至结构热导退化',probe:'蓄电池测点偏差'};
Object.assign(metrics,{
 'thermal.probe_c':['蓄电池测点温度（°C）'],'thermal.probe_bias_c':['测温偏差（°C）'],
 'thermal.radiator_w':['散热器总排热功率（W）'],'thermal.radiator_ratio':['散热器性能保留比例'],
 'thermal.actual_heater_w':['蓄电池加热器实际热功率（W）'],'thermal.battery_link_w_k':['蓄电池至结构热导（W/K）']
});
const powerNames={solar:'太阳阵效率下降',capacity:'容量衰减',resistance:'内阻增长',trip:'支路跳闸'};
const branches={payload:'载荷',comm:'数传',adcs:'姿控',heater:'加热器'};
Object.assign(metrics,{
 'eps.effective_battery_capacity_wh':['蓄电池有效容量（Wh）'],
 'eps.solar_array_efficiency_ratio':['太阳阵剩余效率比例（%）',100],
 'eps.internal_resistance_ohm':['蓄电池内阻（mΩ）',1000],
 'eps.internal_loss_w':['内阻损耗（W）'],'eps.charge_w':['充电功率（W）'],
 'eps.discharge_w':['放电功率（W）'],'eps.restore_wait_s':['支路恢复倒计时（秒）']
});
for(const [k,label] of Object.entries(branches)){
 metrics['eps.pdu.'+k+'_enabled']=[label+'支路供电'];
 metrics['eps.branch.'+k+'_power_w']=[label+'支路功耗（W）'];
}
for(const [k,label] of Object.entries(powerNames)){
 metrics['eps.event.'+k+'_active']=[label+' · 生效状态'];
 metrics['eps.event.'+k+'_remaining_s']=[label+' · 剩余时间（秒）'];
}
const forecastMetrics={...metrics,'eps.branch.total_power_w':['总负载（W）']};
for(const [node,label] of Object.entries({battery:'蓄电池',electronics:'电子设备',payload:'载荷',adcs:'姿控',structure:'结构',solar_panel:'太阳电池阵',comm:'通信',propulsion:'推进'})){
 if(node!=='battery')forecastMetrics['thermal.'+node+'_temp_k']=[label+'温度（°C）',1,-273.15];
 forecastMetrics['thermal.node_heat_input_'+node+'_w']=[label+'输入热流（W）'];
 if(node!=='battery')forecastMetrics['thermal.node_conduction_net_'+node+'_w']=[label+'净导热（W）'];
}
const fmt=v=>Number.isFinite(v)?Number(v.toPrecision(7)).toString():'—';
const table=(heads,rows)=>'<div class="scroll"><table><thead><tr>'+heads.map(h=>'<th>'+h+'</th>').join('')+
 '</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(x=>'<td>'+x+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
function aligned(f){
 const a=f.analysis;
 if(!a)return '这份归档未记录状态修正。';
 const rows=[];
 for(const [k,[title,m=1]] of Object.entries(metrics)){
   if(![a.state,f.physical,f.simulation].some(v=>v[k]!=null))continue;
   const value=v=>v==null?'—':k==='mission.timeline.status'?statuses[v]:k==='mission.mode_code'?Object.values(modes)[v]??'未知':fmt(v*m);
   rows.push([title,value(f.physical[k]),value(f.simulation[k]),'<b>'+value(a.state[k])+'</b>',
     !(k in a.state)?'仅对照':!a.observed.includes(k)?'模型推算':k in a.innovation||k.includes('quaternion')?'连续修正':'直接采用']);
 }
 return '<p>同步帧 #'+f.sequence+' · 连续状态观测权重 '+fmt(a.gain)+' · 修正前姿态差 '+fmt(a.innovation.angle_deg)+'°。冷启动使用修正值，历史快照延续仿真域。'+(f.sample?'物理列为样机真值，轮速修正仅使用已接收的测量及模型增量。':'')+'</p>'+
 table(['状态','物理域','仿真域','修正后','处理方式'],rows);
}
function health(f){
 if(!f.health)return '这份归档未记录健康趋势。';
 const {trends,residuals}=f.health;
 const rows=Object.entries(trends).map(([key,t])=>{
   const wheel=key.startsWith('rw_');
   const field=wheel?(key.includes('viscous')?'viscous':'coulomb'):key;
   return [(wheel?(Number(key.at(-1))+1)+' 号轮 · ':'')+limits[field][0],fmt(t.value),fmt(t.limit),
    {limit:'<b class="warn">已达门限</b>',stable:'未明显接近',learning:'积累样本',approaching:'接近门限'}[t.status],fmt(t.rate),fmt(t.remaining_s)];
 });
 const notes=residuals.map(r=>{
   const [label,m=1]=metrics[r.channel];
   const hint={eps:'核对负载、发电与电池容量',thermal:'核对加热与散热',adcs:'核对目标姿态与轮系摩擦',
    comm:'核对可见窗口和队列积压',payload:'核对任务模式与载荷供电',propulsion:'核对初始装量、点火与消耗'}[r.channel.split('.')[0]];
   return [label,fmt(r.difference*m),fmt(r.threshold*m),r.frames,hint];
 });
 return (notes.length?table(['持续偏差','物理减仿真','偏差门限','连续帧','建议排查'],notes):'<p>当前可比通道未见连续 3 帧超差。</p>')+
 (rows.length?table(['监测项','当前','门限','趋势','每秒变化','预计剩余（秒）'],rows):'缺少可用测点')+
 '<p>按最近 6–21 帧的中位斜率估算到达门限的时间。轮系摩擦、电池容量和发电效率采用持续校准值。趋势外推不代表设备寿命，排查建议需结合工况确认。</p>';
}
function scenario(i){
 const box=document.createElement('fieldset');
 box.innerHTML='<legend>'+name(i)+'</legend><div class="cols"><label>分支开始后（秒）<input type="number" name="at_s" required min=".5" step=".5" value=".5"></label>'+
 '<label>任务模式<select name="mode"><option value="">保持</option>'+Object.entries(modes).map(([k,v])=>'<option value="'+k+'">'+v+'</option>').join('')+'</select></label>'+
 ['滚转','俯仰','偏航'].map(x=>'<label>'+x+'（°）<input type="number" step="any" min="-180" max="180" placeholder="保持"></label>').join('')+
 '<label>加热功率（W）<input type="number" min="0" max="100" step="any" placeholder="保持"></label><label>时间线<select name="timeline"><option value="">保持</option><option value="pause">暂停</option><option value="resume">恢复</option><option value="cancel">取消</option></select></label></div>';
 box.querySelector('select').value=['','observation','downlink','standby'][i];
 $('variantsBody').append(box);
 return box;
}
function request(box){
 const [at_s,mode,...values]=Array.from(box.elements,e=>e.value===''?null:e.tagName==='SELECT'?e.value:+e.value);
 const timeline=values.pop(),heater_w=values.pop();
 const attitude=values.every(x=>x==null)?null:values;
 if(attitude?.includes(null))throw Error('调整姿态时请填齐三个角度');
 if(!timeline&&!mode&&!attitude&&heater_w==null)throw Error('每种方案至少选择一项调整');
 return {at_s,timeline,mode,attitude,heater_w};
}
function longArc(arc){
 $('arc').hidden=!arc;
 if(!arc)return;
 const slider=$('arcSlider');
 slider.hidden=!arc.rows;
 $('arcPoint').textContent='';
 if(!arc.rows){$('arcNote').textContent=arc.error;return}
 slider.max=arc.rows.length-1;slider.value=0;
 $('arcNote').textContent='同一起点的无推力二体轨道，独立于整星预测。周期 '+fmt(arc.period)+' s · 最低高度 '+fmt(arc.minimum/1000)+' km。';
 slider.oninput=()=>{
   const r=arc.rows[+slider.value];
   $('arcPoint').textContent='+'+fmt(r.time_s)+' s · 高度 '+fmt(r.altitude_m/1000)+' km · 惯性系位置（km） '+r.position_m.map(x=>fmt(x/1000)).join(' / ')+' · 速率 '+fmt(Math.hypot(...r.velocity_m_s))+' m/s';
 };
 slider.oninput();
}
function decision(cases,l){
 $('decision').hidden=cases.length<2||!l;
 if($('decision').hidden)return;
 const risks=cases.map(c=>{
   const flags=[];
   if(c.receipts.some(r=>r.rejection))flags.push('指令被拒');
   if(c.summary.safe_s>0)flags.push('低电保护');
   if(c.summary.min_soc*100<=l.soc)flags.push('电量低');
   if(c.summary.min_temp<=l.cold||c.summary.max_temp>=l.hot)flags.push('温度越限');
   if(c.rows.some(r=>r['data.storage_bits']*100>=l.storage*r['data.storage_capacity_bits']))flags.push('存储高');
   if(c.rows.some(r=>r['propulsion.enabled']&&r['propulsion.fuel_mass_kg']<=l.fuel))flags.push('推进剂低');
   return flags;
 });
 const pick=$('objective');
 pick.onchange=()=>{
   const candidates=cases.map((c,i)=>({i,v:c.summary[pick.value]})).filter(x=>!risks[x.i].length);
   const best=(pick.value==='final_error'?Math.min:Math.max)(...candidates.map(x=>x.v));
   const tied=candidates.filter(x=>Math.abs(x.v-best)<1e-8).map(x=>name(x.i));
   const why=risks.flatMap((r,i)=>r.length?[name(i)+' · '+r.join('、')]:[]);
   $('advice').textContent=(tied.length?'符合所查条件且目标最优的有 '+tied.join('、'):'没有方案满足所查条件')+
     (why.length?'。排除 '+why.join('，'):'')+'。仅检查指令拒绝、低电保护、电量、温度、存储和推进剂门限。';
 };
 pick.onchange();
}
function chargeState(rows,j,key){
 if(!['eps.battery_energy_j','eps.net_power_w','eps.battery_soc'].includes(key))return '';
 const r=rows[j];
 if(Number.isFinite(r['eps.charge_w'])&&Number.isFinite(r['eps.discharge_w'])){
   const state=r['eps.charge_w']>0?'充电中':r['eps.discharge_w']>0?'放电中':'未充放电';
   return ' · '+state+' · 有效容量 '+fmt(r['eps.effective_battery_capacity_wh'])+' Wh';
 }
 if(!j)return '';
 const change=rows[j]['eps.battery_energy_j']-rows[j-1]['eps.battery_energy_j'];
 if(!Number.isFinite(change))return '';
 return change>0?' · 充电中':change<0?' · 放电中':' · 未充放电';
}
function radioReading(key,value){
 if(!Number.isFinite(value))return '无有效链路余量';
 if(key.startsWith('eps.pdu.')&&key.endsWith('_enabled'))return value?'已供电':'未供电';
 if(key==='mission.timeline.status')return statuses[value];
 if(key==='mission.mode_code')return Object.values(modes)[value];
 if(key==='transfer.phase')return ['未启用','首次调姿','首次点火','滑行调姿','二次点火','点火完成','点火中止','已取消','待执行','保持','指向超限'][value]??fmt(value);
 if(key==='propulsion.burn_permitted')return value?'允许':'禁止';
 if(key==='comm.transmitter.modcod_profile')return ['未选档','BPSK 1/2','QPSK 1/2','QPSK 3/4'][value]??fmt(value);
 if(key==='comm.transmitter.startup_ready')return value?'已就绪':'未就绪';
 if(key==='payload.measurement_valid')return value?'有效':'无当前读数';
 if(key==='comm.outage')return value?'中断中':'未注入中断';
 if(/^comm\.partition_[12]\.(readable|writable)$/.test(key))return value?'允许':'禁止';
 if(key==='comm.link_budget.link_active')return value?'已接通':'未接通';
 if(key.startsWith('ground_station.'))return value?'可用':'不可用';
 if(key==='thermal.heater.heater_on')return value?'开启':'关闭';
 return fmt(value);
}
function compare(cases){
 const rows=[['最低荷电（%）','min_soc',100],['末态荷电（%）','final_soc',100],['最低电池温度（°C）','min_temp'],
 ['最高电池温度（°C）','max_temp'],['末态指向误差（°）','final_error'],['观测（秒）','observed_s'],
 ['生成（Mbit）','generated',1e-6],['交付（Mbit）','delivered',1e-6],['末态存储（Mbit）','final_storage',1e-6],['低电保护（秒）','safe_s']];
 const comparison=rows.filter(([,k])=>cases.every(c=>k in c.summary))
   .map(([label,k,m=1])=>[label,...cases.map(c=>fmt(c.summary[k]*m))]);
 const arrivals=cases.map(c=>c.rows.find(r=>r['transfer.arrival_s']>0&&r.native_time_s===r['transfer.arrival_s']));
 if(arrivals.every(r=>r&&Number.isFinite(r['propulsion.impulse_ns']))){
   for(const [label,k,m] of [
     ['到达时刻（s）','transfer.arrival_s',1],
     ['到达位置误差（cm）','transfer.position_error_m',100],
     ['到达速度误差（mm/s）','transfer.velocity_error_m_s',1000],
     ['累计冲量（N·s）','propulsion.impulse_ns',1],
     ['推进剂消耗（g）','propulsion.propellant_used_kg',1000]
   ])comparison.push([label,...arrivals.map(r=>fmt(r[k]*m))]);
 }
 if(cases[0].mission_at_origin){
   comparison.push(['末态时间线',...cases.map(c=>statuses[c.mission_at_end.status])],
    ['已执行 / 总任务',...cases.map(c=>c.mission_at_end.index+' / '+c.mission_at_end.rows.length)],
    ['定时遥控被拒次数',...cases.map(c=>c.mission_at_end.log.filter(x=>x.rejection).length)]);
 }
 $('ranking').innerHTML=table(['指标',...cases.map((_,i)=>name(i))],comparison);
 $('receipts').replaceChildren();
 for(const [i,c] of cases.entries()){
   if(!i)continue;
   const s=c.request;
   const params=[actions[s.timeline],modes[s.mode],s.attitude?.join('° / ')+'°',s.heater_w+' W'].filter((_,j)=>[s.timeline,s.mode,s.attitude,s.heater_w][j]!=null);
   const p=document.createElement('p');
   p.textContent=name(i)+' · '+s.at_s+' s · '+params.join(' · ')+' ｜ '+c.receipts.map(r=>
    ({'mission.timeline.control.set':'时间线','session.mode.set':'模式','adcs.target.set':'姿态','thermal.heater.parameters.set':'加热器'}[r.operation])+
    (r.rejection?'被拒绝 '+(typeof r.rejection==='string'?r.rejection:JSON.stringify(r.rejection)):'已受理')).join(' · ');
   $('receipts').append(p);
 }
 for(const [i,c] of cases.entries()){
   const log=c.mission_at_end?.log;
   if(!log?.length)continue;
   const detail=document.createElement('details'),summary=document.createElement('summary');
   summary.textContent=name(i)+' · 定时遥控记录（含起点前）';
   detail.append(summary);
   for(const entry of log){
     const line=document.createElement('p');
     line.textContent=entry.at_s+' s · '+(actions[entry.action]??modes[entry.action])+' · '+(entry.rejection?'已拒绝，'+entry.rejection:'已执行');
     detail.append(line);
   }
   $('receipts').append(detail);
 }
 $('receipts').parentElement.hidden=!$('receipts').childElementCount;
 const prev=$('trace').value;
 $('trace').replaceChildren();
 for(const [k,[title]] of Object.entries(forecastMetrics))if(!(k.endsWith('_temp_k')&&cases[0].rows[0][k.slice(0,-1)+'c']!=null)&&cases.every(c=>k==='comm.link_budget.margin_db'?c.rows.some(r=>Number.isFinite(r[k])):c.rows.every(r=>Number.isFinite(r[k])||typeof r[k]==='boolean')))$('trace').add(new Option(title,k));
 if([...$('trace').options].some(o=>o.value===prev))$('trace').value=prev;
 const n=cases[0].rows.length-1,slider=$('fCursor');
 slider.max=n;slider.value=n;
 function draw(){
   const key=$('trace').value,[,m=1,offset=0]=forecastMetrics[key];
   const data=cases.map(c=>c.rows.map(r=>r[key]*m+offset)),flat=data.flat().filter(Number.isFinite),lo=Math.min(...flat),hi=Math.max(...flat);
   const y=v=>hi===lo?55:103-96*(v-lo)/(hi-lo);
   $('traces').innerHTML=data.map((values,i)=>{
     const d=values.map((v,j)=>Number.isFinite(v)?
       (Number.isFinite(values[j-1])?'L':'M')+(j*600/n).toFixed(2)+' '+y(v).toFixed(2):'').join(' ');
     return '<path stroke="'+colors[i]+'" fill="none" stroke-width="2" d="'+d+'"/>';
   }).join('')+'<path stroke="white" id="marker"/>';
   slider.oninput=()=>{
     const j=+slider.value;
     $('marker').setAttribute('d','M'+(600*j/n)+' 0v110');
     $('forecastTime').textContent='+'+cases[0].rows[j].time_s+' s';
     $('readingForecast').innerHTML=data.map((v,i)=>'<span style="color:'+colors[i]+'">'+name(i)+' '+radioReading(key,v[j])+chargeState(cases[i].rows,j,key)+'</span>').join('');
   };
   slider.oninput();
 }
 $('traces').onclick=e=>{const r=$('traces').getBoundingClientRect();slider.value=Math.round((e.clientX-r.left)*n/r.width);slider.oninput()};
 $('trace').onchange=draw;draw();
}

function audit(run,frames){
 const offset=run.request.sequence,source=$('reference').value;
 const rows=run.result.cases[0].rows;
 const count=Math.min(rows.length-1,frames.length-1-offset);
 if(count<1){$('accuracy').textContent='暂无可对照的后续帧';return}
 const stats=[];
 for(const [key,[title,m=1]] of Object.entries(forecastMetrics)){
   if(key.endsWith('_temp_k')&&rows[0][key.slice(0,-1)+'c']!=null)continue;
   let max=-1,worst=0,n=0;
   for(let i=1;i<=count;i++){
     const frame=frames[offset+i],v=key==='native_time_s'?frame.t:frame[source][key];
     if(!Number.isFinite(v)||!Number.isFinite(rows[i][key])||frame.t!==offset*.5+rows[i].time_s)continue;
     const err=Math.abs(v-rows[i][key])*m;
     n++;
     if(err>max){max=err;worst=frame.sequence}
   }
   if(n)stats.push([title,n,fmt(max),max?'#'+worst:'—']);
 }
 $('accuracy').innerHTML='<p>无指令基准 · 起点后 '+count+' 帧。只比较同一时刻的可用通道。</p>'+table(['通道','帧数','最大绝对差','首次最大'],stats);
}

export function createAnalysis(api){
 let archive=[],currentRun;
 function updateAudit(){if(currentRun&&$('audit').open)audit(currentRun,archive)}
 $('audit').ontoggle=$('reference').onchange=updateAudit;
 let events=[],planned=false,demand=false,queueHint="";
 const startupLabels={energy:'完整状态快照',loop:'仅姿控快照',incremental:'增量快照',history:'全历史重放',cold:'冷启动'};
 $('startup').onchange=()=>{
   const mode=$('startup').value;
   $('predict').textContent=mode==='auto'?'从当前状态预测':'验证 · '+startupLabels[mode];
   const loop=mode==='loop'||mode==='energy';
   for(const id of ['variants','orbits']){
     const hidden=loop&&!(id==='variants'&&mode==='energy'&&planned);
     $(id).parentElement.hidden=hidden;
     if(hidden)$(id).value='0';
   }
   $('horizon').max=loop?'60':'3600';
   if(loop){
     if(+$('horizon').value>60)$('horizon').value='60';
     $('variants').onchange();
   }
   $('preheat').hidden=$('hotTimes').hidden=demand||!['incremental','auto'].includes(mode);
   $('startupHint').textContent={
    auto:'系统自动选择启动方式。预测不使用后续观测，结果可能与持续校准的主线不同。',
    energy:queueHint||'从蓄电池和热网络快照直接启动，预测无指令基准，最长 60 秒。电池净功率为正表示供电有余，满电后储能不再增加。',
    loop:'仅预测姿控无指令基准，最长 60 秒。直接读取闭环快照，不重放历史，不预测电源、热控或通信。',
    incremental:demand?'按需创建分支，重放校准记录以恢复控制历史、队列和时钟，再校验并载入星体与轮速状态。启动时间随历史长度增加。':'运行时自动预热。每条分支独占一份快照。逐轮持续辨识缺少副本时按已提交的校准记录重建，其他任务从头重放。预测不读取未来观测。',
    history:'从零重放至选定帧，保留控制历史、队列和原生时钟。后续不再接收观测。',
    cold:'使用修正值重新初始化，时钟归零。双队列仅按总存储量均分。'
   }[mode];
 };
 $('startup').onchange();
 let key,frame,tab='aligned',ticket=0,timer;
 const tabs=[...document.querySelectorAll('#analysisHost [data-tab]')];
 const boxes=[1,2,3].map(scenario);
 $('variants').onchange=()=>boxes.forEach((b,i)=>b.disabled=b.hidden=i>=+$('variants').value);
 $('variants').onchange();
 $('thresholds').querySelector('.grid').innerHTML=Object.entries(fields).map(([k,[title,v,min,max]])=>
   '<label>'+title+'<input type="number" id="setting_'+k+'" required step="any" min="'+min+'" max="'+max+'" value="'+v+'"></label>').join('');
 function showCache(cache){
   const times=cache.times.filter(t=>t<=frame?.t);
   const label=cache.failed?'后台预热中断':cache.rolling?'自动预热中':'';
   $('hotTimes').textContent=[label,times.length?'可用 '+times.length+' 份 · 最近 '+Math.max(...times)+' s':'暂无可用快照'].filter(Boolean).join(' · ');
 }
 function paint(f,frames){
   if(frames){archive=frames;updateAudit()}
   frame=f;
   $('analysisHost').hidden=!f;
   if(!f)return;
   if(!demand&&tab==='plan'&&['incremental','auto'].includes($('startup').value)){
     const current=key;
     api('/'+key+'/snapshots').then(cache=>{if(current===key)showCache(cache)}).catch(()=>{});
   }
   const current=f.simulation;
   $('eventStatus').hidden=!events.length;
   $('eventStatus').textContent=events.map(e=>{
     if(['shutdown','rate_loss','angle_bias','drop'].includes(e.kind)){
       const key='payload.event.'+e.kind+'_';
       const label={shutdown:'载荷停机',rate_loss:'数据生成率',angle_bias:'离轴角偏差',drop:'采集丢帧'}[e.kind];
       return label+' · '+(f.t<e.start?'待生效':current[key+'active']?
         ({shutdown:'生效中',rate_loss:'下降 '+fmt(current[key+'progress']*e.percent)+'%',angle_bias:fmt(e.bias_deg)+'°',drop:'每 '+e.every+' 帧丢 1 帧'})[e.kind]+
         (e.duration?'，剩余 '+fmt(current[key+'remaining_s'])+' s':''):'已解除');
     }
     if(['thrust_loss','valve_closed','isp_loss','leak'].includes(e.kind)){
       const key='propulsion.event.'+e.kind+'_';
       const label={thrust_loss:'额定推力',valve_closed:'阀门卡闭',isp_loss:'比冲',leak:'推进剂泄漏'}[e.kind];
       return label+' · '+(f.t<e.start?'待生效':current[key+'active']?
         (e.kind==='leak'?fmt(e.grams_s)+' g/s':e.kind==='valve_closed'?'生效中':'下降 '+fmt(current[key+'progress']*e.percent)+'%')+
         (e.duration?'，剩余 '+fmt(current[key+'remaining_s'])+' s':''):'已解除');
     }
     if(['tx_loss','outage','storage'].includes(e.kind)){
       const key='comm.event.'+e.kind+'_';
       const label=e.kind==='tx_loss'?'发射机':e.kind==='outage'?'下行中断':
         (e.partition==='both'?'全部分区':e.partition+' 号分区')+({read:'禁读',write:'禁写',both:'禁读写'})[e.access];
       return label+' · '+(f.t<e.start?'待生效':current[key+'active']?
         (e.kind==='tx_loss'?'射频功率保留 '+fmt(current['comm.tx_power_ratio']*100)+'%':'生效中')+
         (e.duration?'，剩余 '+fmt(current[key+'remaining_s'])+' s':''):'已解除');
     }
     if(thermalNames[e.kind]){
       const key='thermal.event.'+e.kind+'_';
       return thermalNames[e.kind]+' · '+(f.t<e.start?'待生效':current[key+'active']?
         (['radiator','conductance'].includes(e.kind)?'保留 '+fmt(100-current[key+'progress']*e.percent)+'%':
           e.kind==='probe'?fmt(current['thermal.probe_bias_c'])+' °C':'生效中')+
         (e.duration?'，剩余 '+fmt(current[key+'remaining_s'])+' s':''):'已解除');
     }
     if(powerNames[e.kind]){
       const key='eps.event.'+e.kind+'_',trip=e.kind==='trip';
       const label=trip?branches[e.branch]+'支路':powerNames[e.kind];
       if(f.t<e.start)return label+' · 待生效';
       if(current[key+'active']){
         const value=trip?'已跳闸':fmt(current[key+'progress']*e.percent)+'%';
         return label+' '+value+(e.duration?'，剩余 '+fmt(current[key+'remaining_s'])+' s':'');
       }
       if(trip)return label+' · '+(current['eps.pdu.'+e.branch+'_enabled']?'已供电':
         current['eps.restore_wait_s']?'恢复倒计时 '+fmt(current['eps.restore_wait_s'])+' s':
         current['eps.battery_soc']<.65?'跳闸已解除，荷电状态低于恢复门限 65%':
         (e.branch==='comm'&&!current['mission.downlink_requested'])||(e.branch==='payload'&&!current['mission.payload_requested'])?'等待供电请求':'跳闸已解除，未供电');
       return label+' · 已解除';
     }
     if(e.kind==='gyro'||e.kind==='star'||vectorNames[e.kind]){
       const key='adcs.sensor.'+e.kind+'_';
       const status=current[key+'active']?(e.duration?'剩余 '+fmt(current[key+'remaining_s'])+' s':'保持到结束'):f.t<e.start?'待生效':'已解除';
       if(vectorNames[e.kind]){
         const bias=e.kind==='sun_drift'?fmt(current['adcs.sensor.sun_bias_deg'])+'°':e.kind==='mag_drift'?e.axis.toUpperCase()+' '+fmt(current['adcs.sensor.mag_bias_ut'])+' μT':'';
         return vectorNames[e.kind]+(bias&&current[key+'active']?' '+bias:'')+' · '+status;
       }
       return (e.kind==='star'?'星敏感器掉测':'陀螺 '+e.axis.toUpperCase()+' 轴偏置突变')+' · '+status;
     }
     const field=k=>current['adcs.rw.'+k+'_'+(e.wheel-1)];
     const state=field('event_active')?(e.kind==='drag'?fmt(field('progress')*100)+'%':'生效中')+(e.duration?'，剩余 '+fmt(field('remaining_s'))+' s':'，保持到结束'):f.t<e.start?'待生效':'已解除';
     return e.wheel+' 号轮'+({drag:'摩擦退化',jam:'卡滞',motor:'电机失效'})[e.kind]+' · '+state;
   }).join(' ｜ ');
   $('planStatus').hidden=!planned;
   if(planned)$('planStatus').textContent='仿真域 · '+radioReading('mission.mode_code',current['mission.mode_code'])+
    ' · 时间线'+statuses[current['mission.timeline.status']]+' · 已执行 '+current['mission.timeline.completed_steps']+
    ' / '+current['mission.timeline.total_steps']+' 项 · 定时遥控待发 '+current['mission.commands.pending']+' 条，已拒绝 '+current['mission.commands.rejected']+' 条';
   $('origin').textContent='起点 #'+f.sequence+' · '+f.t+' s';
   const alerts=Object.values(f.health?.trends??{}).filter(t=>t.status==='limit').length;
   $('healthCount').textContent=f.health?'达到门限 '+alerts+' 项 · 持续偏差 '+f.health.residuals.length+' 项':'';
   $('healthCount').className=alerts||f.health?.residuals.length?'warn':'';
   if(tab!=='plan')$(tab).innerHTML=tab==='aligned'?aligned(f):health(f);
 }
 for(const btn of tabs)btn.onclick=()=>{
   tab=btn.dataset.tab;
   for(const other of tabs){
     other.setAttribute('aria-pressed',String(other===btn));
     $(other.dataset.tab).hidden=btn!==other;
   }
   paint(frame);
 };
 tabs[0].click();
 const status=$('progress'),runs=$('runs');
 async function history(selected,delay=120){
   const t=++ticket;
   clearTimeout(timer);
   currentRun=null;
   $('stageTimes').hidden=$('comparison').hidden=true;
   try{
     const [list,cache]=await Promise.all([api('/'+key+'/forecasts'),api('/'+key+'/snapshots')]);
     if(t!==ticket)return;
     showCache(cache);
     runs.replaceChildren();
     runs.hidden=!list.length;
     $('preheat').disabled=$('predict').disabled=list.some(r=>r.state==='running');
     for(const {id,request:r} of list)runs.add(new Option((r.prepare_only?'预热':startupLabels[r.startup]??'冷启动')+' #'+r.sequence+(r.prepare_only?'':' · '+r.horizon+' s · '+r.scenarios.length+' 个备选')+' · '+id.slice(0,5),id));
     if(selected)runs.value=selected;
     if(!runs.value){status.textContent='';return}
     const cur=list.find(v=>v.id===runs.value);
     if(cur.state==='running'){
       status.textContent=cur.request.prepare_only?'正在预热…':'正在推演…';
       timer=setTimeout(()=>history(cur.id,Math.min(1200,delay*2)),delay);return;
     }
     if(cur.state==='interrupted'){status.textContent='服务重启，推演已中断';return}
     const {result,request:r}=await api('/'+key+'/forecasts/'+cur.id);
     if(t!==ticket)return;
     if(result.error)throw Error(result.error);
     status.textContent='已归档 · 起点 #'+r.sequence+' · '+r.sequence*.5+' s';
     if(result.cases[0].timing){
       $('stageTimes').hidden=false;
       $('stageTimes').textContent=result.cases.map((c,i)=>{
         const m=c.timing;
         if(m.reused_from)return name(i)+' · 复用同帧同方案结果 · 读取 '+(1000*m.startup_s).toFixed(1)+' ms';
         return name(i)+' · '+(m.energy_restored?'从当前状态预测':m.loop_restored?'仅姿控快照':r.startup==='history'?'全历史重放':m.hit?'命中 '+m.from_s+(m.rolling?' s 滚动快照':' s 快照'):m.schedule_verified?'已重建历史、核对调度并恢复动力学状态':m.native_restored?'已重建历史并恢复动力学状态':m.parameter_rebuild?'未命中，按校准记录重建':r.startup==='incremental'?'未命中':'')+
           ' 补算 '+m.replayed_s+' s · '+(r.prepare_only?'预热':'启动')+' '+(1000*m.startup_s).toFixed(1)+' ms'+
           (r.prepare_only?'':' · 预测 '+(1000*m.compute_s).toFixed(1)+' ms');
       }).join(' ｜ ')+' · 含历史读取总计 '+result.checkpoint.total_s.toFixed(3)+' s';
     }
     const cal=result.cases[0].calibration;
     if(cal?.phase){
       const phase={sampling:'采样',validating:'验证',accepted:'已通过',active:'已应用',watching:'观察',automatic:'自动回退',manual:'手动回退',rejected:'未通过',unavailable:'不可用'};
       $('stageTimes').textContent+=' ｜ 辨识'+(phase[cal.phase]??'未启用')+
         (cal.updates!=null?' · 更新 '+cal.updates+' 次':'')+
         (cal.confidence!=null?' · 置信度 '+(cal.confidence*100).toFixed(1)+'%':'')+
         (cal.rollback_s!=null?' · 回退于 '+cal.rollback_s+' s':'')+
         (Object.keys(cal.ci95??{}).length?' · 已保留 '+Object.keys(cal.ci95).length+' 项 95% 区间':'');
     }
     if(r.prepare_only)return;
     currentRun={result,request:r};updateAudit();
     longArc(result.arc);decision(result.cases,result.limits);
     compare(result.cases.map((c,i)=>({...c,request:r.scenarios[i-1]})));
     $('comparison').hidden=false;
   }catch(e){if(t===ticket){status.textContent=e.message;$('preheat').disabled=$('predict').disabled=false}}
 }
 runs.onchange=()=>history(runs.value);
 $('prediction').onsubmit=async e=>{
   e.preventDefault();
   clearTimeout(timer);
   const t=++ticket;
   $('stageTimes').hidden=true;
   $('preheat').disabled=$('predict').disabled=true;
   const prep=e.submitter===$('preheat');
   status.textContent=prep?'正在预热…':'正在提交…';
   try{
     const choice=$('startup').value;
     const fast=frame.sequence>0&&!$('startup').querySelector('[value=energy]').hidden&&
       +$('horizon').value<=60&&!+$('orbits').value&&(planned||!+$('variants').value);
     const startup=choice==='auto'?(fast&&!prep?'energy':'incremental'):choice;
     const r=await api('/'+key+'/forecasts',{startup,sequence:frame.sequence,prepare_only:prep,horizon:prep?2:+$('horizon').value,orbits:prep?0:+$('orbits').value,scenarios:prep?[]:boxes.filter(b=>!b.disabled).map(request)});
     if(t===ticket)history(r.id);
   }catch(e){if(t===ticket){status.textContent=e.message;$('preheat').disabled=$('predict').disabled=false}}
 };
 return {paint,reset(id,cfg,hasLoop,hasEnergy){
     demand=!!cfg?.on_demand;
     $('startup').querySelector('[value=loop]').hidden=!hasLoop||!demand||!!cfg?.simulation?.multi_pass||!!cfg?.simulation?.propellant_kg;
     $('startup').querySelector('[value=energy]').hidden=!hasEnergy||!demand||!!cfg?.simulation?.multi_pass||!!cfg?.simulation?.propellant_kg&&!cfg?.simulation?.short_transfer;
     $('startup').querySelector('[value=cold]').hidden=!!cfg?.simulation?.short_transfer;
     queueHint=cfg?.simulation?.short_transfer?'恢复贮箱、阀门、推力过渡、累计冲量和制导阶段。以 60 秒为到达时刻，误差相对独立双脉冲目标轨道。':cfg?.simulation?.radio_pass?'恢复选站、过境窗口、发射机启动计时和调制档位，同时保留队列、电源和热控状态。最长预测 60 秒，无新增指令。':cfg?.simulation?.ack_queue?'恢复分区、轮询位置、待确认包、重传计时和地面缓存，同时恢复电源与热控。仅支持 60 秒内的无指令预测。':cfg?.simulation?.dual_queue?'恢复分区、轮询位置和未发完的包，同时恢复电源与热控。仅支持 60 秒内的无指令预测。':'';
     planned=!!(cfg?.simulation?.timeline?.length||cfg?.simulation?.commands?.length);
     for(const box of boxes){
       const el=box.querySelector('[name=timeline]');
       el.value='';el.parentElement.hidden=!cfg?.simulation?.timeline?.length;
     }
     if(planned){
       queueHint='恢复任务进度、暂停时刻和定时遥控，最长预测 60 秒。备选指令只作用于预测分支。';
       for(const v of ['cold','loop'])$('startup').querySelector('[value='+v+']').hidden=true;
     }
     events=[...(cfg?.simulation?.payload_events??[]),...(cfg?.simulation?.prop_events??[]),...(cfg?.simulation?.comm_events??[]),...(cfg?.simulation?.thermal_events??[]),...(cfg?.simulation?.power_events??[]),...(cfg?.simulation?.wheel_events??[]),...(cfg?.simulation?.sensor_events??[])];
     if(events.length){
       queueHint='沿用故障计时、测量历史与退化进度，最长预测 60 秒。辨识参数保持起点值，归档主线可能继续校准。';
       for(const v of ['cold','loop'])$('startup').querySelector('[value='+v+']').hidden=true;
     }
     $('startup').querySelector('[value=energy]').textContent='完整状态快照（最长 60 秒）';
     startupLabels.incremental=demand?'按需重建':'增量快照';
     $('startup').querySelector('[value=incremental]').textContent=startupLabels.incremental;
     $('advancedValidation').open=false;
     $('startup').value='auto';
     if(!$('startup').querySelector('[value=energy]').hidden){
       $('variants').value='0';$('variants').onchange();$('horizon').value='60';
     }
     $('startup').onchange();
     key=id;archive=[];currentRun=null;paint(null);status.textContent='';runs.hidden=true;history()},
   configure(cfg){for(const [k,[,v]] of Object.entries(fields))$('setting_'+k).value=cfg?.limits?.[k]??cfg?.[k]??v},
   settings(){return {state_gain:+$('setting_state_gain').value,limits:Object.fromEntries(Object.keys(limits).map(k=>[k,+$('setting_'+k).value]))}}
 };
}
