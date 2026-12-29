function radioMode(links){
 const improved=links?.improved_predictor??links?.resilient;
 return links?.resilient?(improved?'on':'guard'):(improved?'predictor':'off');
}
import {createScene} from './formation-scene.js';
const $=id=>document.getElementById(id);
const roles=['chief','deputy'];
const fields=[
 ['altitude_km','轨道高度（km）',200,36000,500,500],
 ['inclination_deg','轨道倾角（°）',0,180,51.6,51.6],
 ['raan_deg','升交点赤经（°）',0,360,0,0],
 ['phase_deg','初始相位（°）',-360,360,0,-.1],
 ['mass_kg','质量（kg）',10,10000,100,80],
 ['spin_deg_s','自旋角速度（°/s）',-1,1,0,0]
];
const tabs=(id,attr,key)=>$(id).querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',b.dataset[attr]===key));
const note=text=>$('notice').textContent=text;
let holdStart=-1;
let scene,meta,rows,index=0,kind='r',playing=false,raf,chartList=[],historyOffset=0;
const helpText={};
// Explanations belong to the active view, not to every individual input.
// Build them on opening so a change of scenario cannot leave stale notes.
function addPair(list,name,value){
 const row=document.createElement('div'),dt=document.createElement('dt'),dd=document.createElement('dd');
 dt.textContent=name;
 if(Array.isArray(value)){
   for(const item of value){
     const cell=document.createElement('span');
     cell.textContent=item;
     dd.append(cell);
   }
 }else dd.textContent=value;
 row.append(dt,dd);
 list.append(row);
}
function replayTopics(add){
 add('三维视角',helpText.guide+'。拖动旋转，滚轮或双指缩放。');
 add('时间与曲线','点击曲线跳到对应原始帧。左右单步按钮每次移动一帧。');
 if(!$('fleetPanel').hidden){
   add('星间测距','距离和变化率按所选星对计算。RTN 表示目标星相对观测星的径向、沿轨和法向分量。');
   if(meta?.config.geometry_hold)add('队形合格','六条边同时满足各自的长度容差才算合格。整体旋转不计入误差。累计合格率统计至当前帧。');
   if(meta?.recapture)add('确认捕获','失形后连续合格 '+meta.recapture.confirm_window_s.toLocaleString()+' 秒才确认捕获。再次超限时重新计时。归档末帧汇总整次运行的结果。');
   if(meta?.config.mappo)add('逐星决策','选择决策时刻，再前进一步查看实际点火。');
   if(meta?.config.learning)add('本步奖励','取各从星的平均值。参考星不选择动作。');
   if(meta?.config.geometry_hold)add('推进剂寿命','按仿真开始至当前帧的平均耗油率外推，显示最先耗尽推进剂的卫星。失形期间的停推也会计入平均值。');
 }else{
   add('当前遥测',helpText.hint);
   if(!$('settling').hidden)add('稳定收敛',helpText.settling);
   if(!$('pulses').hidden&&$('pulses').querySelector('svg'))add('角速度微扰','事件采样值相对步首、步末线性趋势的最大偏差。');
 }
 if(!$('paired').hidden&&$('paired').open){
   const study=$('study').value;
   const note=study==='trio'?'复验 109、111、114 号样本。':study==='retry'?'复验原先未达标的 10 个样本。':
     ['stress','degrade','extended'].includes(study)?'分别改变从星高度、导航误差、推力器离散性，再叠加三者。每档 10 次，共 120 次。':'沿用本次装机和扰动幅度，共生成 60 条归档。';
   add('蒙特卡洛配对验证',note+'运行期间请保持页面打开。');
 }
}
const geometryNotes={
 recapture:'失形后分步修正，连续合格一圈（5,680 秒）才确认捕获。每星任意连续七天用油不超过 38.32 g。',
 safe:'每星连续七天预算 38.32 g。预判未来两个调度周期。严重超限且下一帧无法恢复时转入安全漂移，预测间距小于 350 m 时优先避让。',
 adaptive:'每星连续七天预算 38.32 g。每 8 分钟每星最多点火两次，队形或安全距离需要时可放宽次数。',
 weekly:'每星任意连续七天预算 38.32 g。预测偏差达到容差的 90% 时提前规划，按实际点火扣减。',
 fuel:'每 8 分钟规划未来约两圈，兼顾全队耗油和单星最大消耗。',
 auto:'每 120 秒预测未来 40 分钟。',
 free:'仅评估队形，不点火。',
 direct:'七天 J₂。各星参考邻星上轮点火意图，独立选择喷口和冲量。连续点火、反向抵消和监督接管会扣分。',
 mappo:'七天 J₂。三颗从星按本星测距、距离变化率和耗油独立提出修正请求，规划器校验后点火。',
 life:'七天冻结评估，使用训练以外的种子。按约两圈回报学习逐星冲量，计入最短剩余寿命。每星七天预算 38.32 g。',
 rl3:'联合学习滑行时机、优先修正星和冲量分配。按最高单星耗油和星间耗油差追加扣分。每星七天预算 38.32 g。',
 rl2:'在安全允许时学习滑行或修正。每 480 秒合格得 1 分，超限扣分。每克耗油扣 2 分，每次点火扣 0.01 分。每星七天预算 38.32 g。'
};
function archivedMode(c){
 if(c.timing_seed!=null){
   if(c.mappo)return c.agent_link?.direct?'direct':'mappo';
   return c.lifetime_model?'life':c.cooperative?'rl3':'rl2';
 }
 if(c.auto_recapture)return 'recapture';
 if(c.safety_first)return 'safe';
 if(c.adaptive_burns)return 'adaptive';
 if(c.weekly_budget)return 'weekly';
 if(c.geometry_fuel)return 'fuel';
 return c.geometry_hold?'auto':'free';
}
function geometryLabel(c){
 if(c.timing_seed!=null){
   const name=c.mappo?agentTitle(c):c.lifetime_model?'冻结评估 · 种子 ':c.cooperative?'寿命均衡 · 种子 ':'自主点火 · 种子 ';
   return name+c.timing_seed;
 }
 return {recapture:'自主恢复',safe:'提前修正',adaptive:'构型自适应',weekly:'滚动七天预算',fuel:'多轨节油',auto:'预测修正',free:'自由飞行'}[archivedMode(c)];
}
function fleetTopics(add){
 const archived=$('fleetRun').hidden?meta?.config:null;
 const criteria='允许编队旋转。六条星间距离均在容差内才算合格，安全距离为 100 m。';
 const focus='从零连续积分至第 63 天，保留此前的燃料记录。回放从第 52 天起打开。';
 if(archived&&['D','E'].includes(archived.natural_case)){
   add('队形判据',criteria);
   add(geometryLabel(archived),geometryNotes[archivedMode(archived)]);
   if(meta.focus_start_s)add('第 52～63 天',focus);
 }
 if($('naturalBox').open){
   add('自然编队','四星独立预设，轨道高度 500 km，倾角 51.6°，编队尺度 1 km。收起预设后可自定义配置。');
   if(!$('geometrySettings').hidden){
     add('队形判据',criteria);
     const mode=$('geometryMode').value;
     const direct=mode==='mappo'&&$('linkMode').value==='direct';
     add($('geometryMode').selectedOptions[0].textContent,geometryNotes[direct?'direct':mode]);
     if($('naturalSpan').value==='focus')add('第 52～63 天',focus);
     if(mode==='mappo')add('独立评估','使用同一执行方式训练，加载训练归档后更换种子评估。');
     if(!$('linkInputs').hidden)add('通信异常','中断时，或测距超过传输延迟再加 30 秒仍未更新时，沿用安全规划。');
     if(!$('lifeFields').hidden)add('训练归档','选择同组的 2～8 条寿命均衡归档，用逗号分隔编号。');
   }else if(['G','H'].includes($('naturalKind').value)){
     add('初态设计','保留模板初始位置，调整速度匹配升交点和平均纬度幅角变化率。允许形变，误差仍按原模板计算。');
   }
   return;
 }
 add('逐星参数','首星为参考星，不点火。各星总质量包含推进剂。');
 if($('layoutKind').value&&helpText.layoutHelp)add('构型初态',helpText.layoutHelp);
 if(!$('fleetRun').hidden)add('逐星初态',$('layoutKind').value?'生成后可逐星调整初态。再次生成会覆盖手动修改的轨道参数。':'自定义模式以所填的轨道初态为目标起点。');
 if(!$('rlSettings').hidden)add('跟飞任务',helpText.rlGoal+'星间安全距离为 100 m。独立评估使用冻结模型。');
 if($('switchBox').hidden)return;
 add('机动规划','起点和目标星数相同，各段沿用目标尺度。系统根据推力、燃料和星间距离选择窗口，窗口结束后保持末段构型。');
 add('捕获判据','所有从星同时满足位置误差 ≤ 3 cm、速度误差 ≤ 1 mm/s，持续 30 秒才确认捕获。');
 if($('jetMode').value!=='vector')add('脉冲推进','沿星体轴分时点火，最小脉宽 0.1 s，安装偏心 5 mm，姿控限矩 0.06 N·m。'+($('jetMode').value==='eco'?'节油调姿在机动结束前 180 s 开始恢复惯性定姿。':''));
 if(!$('arrayBox').hidden){
   add('单星电源','太阳阵 26 W，电池 40 Wh。电量降至 30% 触发保护，回到 35% 时恢复。');
   add('太阳阵跟踪','从星体 +X 起算安装角，单轴行程 ±160°，转速 2°/s，计入星体遮挡。预测时域 600 s。');
   if(!$('jobTime').parentElement.hidden)add('业务调度','各星按任务时长和星号错开轮换。优先级从高到低为 3、2、1。支持分段执行和跨星接续。');
   if(!$('linkParams').hidden)add('星间链路','逐星半双工。超距或地球遮挡时暂停，恢复后续传。已开工的任务还需传检查点。中断时刻与时长须对齐步长，时长为零表示不中断。');
 }
}
function scenarioTopics(add){
 const scenario=$('scenario').value;
 if(scenario!=='custom')add($('scenario').selectedOptions[0].textContent,helpText.caseInfo);
 if(scenario==='triangle'){
   add('目标与保持','自然周期构型按相对轨道根数生成旋转等边目标。协同控制由两颗从星分担修正。节油模式在捕获后每 2 秒比较滑行和点火。');
   if(!$('triWheelRow').hidden)add('轮组与磁卸载','单轮转动惯量 0.002 kg·m²，轮速上限 400 rad/s，黏性摩擦系数 1 μN·m·s/rad。磁矩上限 10 A·m²，20% 启动，10% 停止。');
   if(!$('triScatterFields').hidden)add('推力器误差','推力与方向逐喷口固定。阀门延时与响应时间逐次抽样，偏差限制在三倍标准差内。');
   if(!$('triNavFields').hidden)add('导航测量','输入值为高斯噪声标准差。首帧初始化后，按测量延迟接收，结合实际推力外推至当前时刻。');
   if(!$('triNavFields').hidden&&!$('triRadioFields').hidden)add('星间通信','各链路独立丢帧，通信延迟与测量延迟叠加。中断时丢弃在途帧，用本地推力和轨道模型外推。');
   add('能源调度','平台 10 W，业务 5 W，主星无轮组。电量降至 30% 暂停业务，恢复到 35% 后接通。自主调度预计出影电量不足 75% 时优先保障平台与姿控。');
 }else if(scenario==='custom'){
   add('轨道初态','初始相位从升交点沿运动方向量起。从星质量包含推进剂。');
   add('相对位置','主星为参考，R 径向、T 沿轨、N 法向。关闭保持仍按目标计算误差。');
   if(!$('mount').hidden)add('推力器布局','两台推力器沿本体 +X 施力，分别装在 +Y 和 −Y 侧，各承担总推力上限的一半。差动推力辅助偏航。');
   if($('bus').value==='on'){
     add('独立供电','地影内停止发电。低电时切除业务负载并禁止新点火，保留姿控。');
     if(!$('energyRow').hidden)add('自主编队','距保护门限 5 个百分点内逐步限制推力。追赶规划预留 5% 初始推进剂，恢复后检查剩余时间。');
     if(!$('row-hinge').hidden)add('太阳阵安装','安装角从星体 +X 按右手定则绕铰轴量起，跟踪行程以安装角为中心。按球形星体估算遮挡。');
   }else if(!$('thermalConfig').hidden)add('姿控供电','电池只为三轮和磁力矩器供电，不计发电和其他负载。');
   if(!$('safetyFields').hidden){
     add('安全距离','按星间距离筛选预调整和停推轨迹。全部备选轨迹都有风险时，提示风险并选择偏离约束较小的方案。');
     if(!$('scatterFields').hidden)add('推力器离散','推力与方向逐台抽样，阀门时序逐脉冲抽样，限制在三倍标准差内。联合补偿利用虚拟测力修正脉宽与指向。');
     if(!$('navFields').hidden)add('导航误差','两星独立采样，输入值为每轴零均值高斯噪声的标准差。首帧定位后按延迟接收。');
   }
 }
}
for(const button of document.querySelectorAll('[data-help]')){
 button.onclick=()=>{
   const panel=$('helpPanel'),list=$('helpTopics');
   $('helpTitle').textContent=button.getAttribute('aria-label');
   list.replaceChildren();
   const build={replay:replayTopics,fleet:fleetTopics,scenario:scenarioTopics}[button.dataset.help];
   build((name,text)=>{if(text)addPair(list,name,text)});
   panel.showModal();
   list.scrollTop=0;
 };
}
$('helpPanel').onclick=e=>{
 if(e.target!==e.currentTarget)return;
 const r=e.target.getBoundingClientRect();
 if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)e.target.close();
};
const guides={earth:'地心惯性系 · 地球纹理示意 · 浅色为本段轨道',pair:'编队几何中心 · 模型放大 · 固定比例尺',chief:'主星 RTN · 浅色为从星本段轨迹'};
function guide(view){
 tabs('views','view',view);
 helpText.guide=guides[view];
}
guide('pair');
try{scene=createScene($('viewport'),note)}catch{note('无法启动三维显示，请检查 WebGL 支持。遥测曲线仍可使用。')}
for(const b of $('views').children)b.onclick=()=>{guide(b.dataset.view);scene?.view(b.dataset.view)};
$('minus').onclick=()=>scene?.scale(1.25);
$('plus').onclick=()=>scene?.scale(.8);
$('reset').onclick=()=>scene?.reset();
$('fields').innerHTML='<span>构型参数</span><span class="name">主星</span><span class="name">从星</span>'+
 fields.map(([key,name,min,max])=>'<span>'+name+'</span>'+roles.map((role,i)=>
 '<input aria-label="'+(i?'从星':'主星')+name+'" type="number" step="any" required id="'+role+'-'+key+'" min="'+min+'" max="'+max+'">').join('')).join('');
const busFields=[
 ['array_w','太阳阵额定功率（W）',0,10000,23,26],['base_w','平台负载（W）',0,10000,9,10],
 ['service_w','业务负载（W）',0,10000,5,5],['capacity_wh','电池容量（Wh）',1,10000,40,40],
 ['initial_soc','初始电量（%）',0,100,90,90],['trip','保护门限（%）',0,99,30,30],['release','恢复门限（%）',.01,100,35,35]
];
const panelFields=[
 ['mount_deg','安装角（°）',-180,180,20,-15],
 ['travel_deg','单侧行程（°）',0,180,160,160],
 ['slew_deg_s','跟踪角速度（°/s）',.001,180,2,2],
 ['body_radius_m','星体半径（m）',.001,10,.4,.4],
 ['wing_span_m','单翼长度（m）',.001,50,1.2,1.2]
];
const busScale=k=>['initial_soc','trip','release'].includes(k)?100:1;
$('busFields').innerHTML='<span>电源参数</span><span>主星</span><span>从星</span>'+busFields.map(([k,n,min,max])=>'<span>'+n+'</span>'+roles.map((role,i)=>'<input type="number" required step="any" id="'+role+'-'+k+'" min="'+min+'" max="'+max+'" aria-label="'+(i?'从星':'主星')+n+'">').join('')).join('')+
 '<span>低电保护</span>'+roles.map((role,i)=>'<select aria-label="'+(i?'从星':'主星')+'低电保护" id="'+role+'-protect"><option value="on">开启</option><option value="off">关闭</option></select>').join('');
const wheelDefaults={battery_wh:40,initial_soc:.9,coil_am2_per_a:10,coil_ohm:2,wheel_capacity:180,wheel_conductance:.18,sink_c:20,wheel_js:.002,wheel_speed:400,wheel_limit_nm:.06,viscous:0,idle_w:.4,efficiency:.8,dipole_am2:10,start_fraction:.2,stop_fraction:.1};
const timing={open_s:40,close_s:30,min_pulse_s:100,rise_s:80,fall_s:60};
for(const [key,label,choices] of [['tracking','太阳阵模式',{ideal:'理想对日',fixed:'固定安装',single:'单轴跟踪'}],['hinge','星体铰轴',{Y:'Y 轴',Z:'Z 轴'}]]){
 $('busFields').insertAdjacentHTML('beforeend','<span id="row-'+key+'">'+label+'</span>'+roles.map((role,i)=>'<select id="'+role+'-'+key+'" aria-label="'+(i?'从星':'主星')+label+'">'+Object.entries(choices).map(([k,n])=>'<option value="'+k+'">'+n+'</option>').join('')+'</select>').join(''));
}
for(const [k,n,min,max] of panelFields){
 $('busFields').insertAdjacentHTML('beforeend','<span id="row-'+k+'">'+n+'</span>'+roles.map((role,i)=>'<input type="number" step="any" required min="'+min+'" max="'+max+'" id="'+role+'-'+k+'" aria-label="'+(i?'从星':'主星')+n+'">').join(''));
}
for(const role of roles)$(role+'-tracking').onchange=()=>options();
const jetFields=[['thrust_pct','推力偏差（%）',1,20],['axis_deg','安装方向偏差（每轴 °）',.1,10],['open_ms','开阀延迟波动（ms）',2,100],['close_ms','关阀延迟波动（ms）',2,100],['rise_ms','推力建立时间波动（ms）',4,100],['jet_seed','推力器随机种子',17,2147483647]];
$('scatterInputs').innerHTML=jetFields.map(([k,n,,max])=>'<label>'+n+'<input type="number" id="'+k+'" required min="0" max="'+max+'" step="'+(k==='jet_seed'?1:'any')+'"></label>').join('');
$('scatter').onchange=$('integration').onchange=()=>options();
const navFields=[
 ['range_sigma_m','测距标准差（m）',.05,100],
 ['position_sigma_m','位置标准差（m）',.1,100],
 ['velocity_sigma_m_s','速度标准差（m/s）',.001,1],
 ['nav_delay_s','导航延迟（s）',2,60],
 ['nav_seed','随机种子',42,2147483647]
];
$('navInputs').innerHTML=navFields.map(([id,n,,max])=>'<label>'+n+'<input type="number" required min="0" max="'+max+'" step="'+(id.startsWith('nav_')?1:'any')+'" id="'+id+'"></label>').join('');
$('navMode').onchange=()=>options();
function options(review=false){
 const custom=$('reference').value==='custom';
 $('target').hidden=!custom&&!review;
 $('drive').hidden=$('hold').value==='off';
 $('mount').hidden=$('drive').hidden||$('layout').value!=='fixed';
 for(const field of $('mount').querySelectorAll('input'))field.disabled=review||$('mount').hidden;
 $('engine').hidden=$('hold').value==='off';
 for(const field of $('target').querySelectorAll('input'))field.disabled=review||!custom;
 $('wheelConfig').hidden=$('mount').hidden||$('actuation').value!=='wheels';
 for(const k in wheelDefaults)$(k).disabled=review||$('wheelConfig').hidden;
 $('thermalConfig').hidden=$('wheelConfig').hidden;
 $('magConfig').hidden=$('wheelConfig').hidden||$('unload').value==='off';
 for(const el of $('magConfig').querySelectorAll('input'))el.disabled=review||$('magConfig').hidden;
 const dual=$('bus').value==='on';
 $('busConfig').hidden=!dual;
 for(const el of $('busConfig').querySelectorAll('input,select'))el.disabled=review||!dual;
 for(const k of ['hinge',...panelFields.map(row=>row[0])]){
   const use=roles.map(role=>{const m=$(role+'-tracking').value;return m==='single'||(m==='fixed'&&!['travel_deg','slew_deg_s'].includes(k))});
   $('row-'+k).hidden=!use.some(Boolean);
   roles.forEach((role,i)=>{const el=$(role+'-'+k);el.hidden=!use.some(Boolean);el.disabled||=!use[i];el.style.visibility=use[i]?'visible':'hidden'});
 }
 $('energyRow').hidden=!dual||$('mount').hidden||$('deputy-tracking').value!=='single'||$('deputy-protect').value!=='on';
 $('safetyFields').hidden=$('energyRow').hidden||$('energy').value!=='safe';
 for(const el of $('safetyFields').querySelectorAll('input'))el.disabled=review||$('safetyFields').hidden;
 $('navMode').disabled=review||$('safetyFields').hidden;
 $('navFields').hidden=$('navMode').value!=='noisy';
 for(const [k] of navFields)$(k).disabled||=$('navFields').hidden;
 $('energy').onchange=()=>options();
 $('deputy-protect').onchange=()=>options();
 for(const id of ['initial_soc','battery_wh']){
   $(id).parentElement.hidden=dual;
   $(id).disabled=dual||review||$('wheelConfig').hidden;
 }
 $('timing').hidden=$('mount').hidden||$('pulse').value!=='on';
 $('scatterBox').hidden=$('safetyFields').hidden||$('timing').hidden||$('integration').value!=='events';
 $('scatter').disabled=review||$('scatterBox').hidden;
 $('scatterFields').hidden=$('scatter').value!=='on';
 $('compensate').disabled=$('scatter').disabled||$('scatterFields').hidden;
 for(const [k] of jetFields)$(k).disabled=$('scatter').disabled||$('scatterFields').hidden;
 $('integration').disabled=review||$('timing').hidden;
 for(const key in timing)$(key).disabled=review||$('timing').hidden;
 for(const field of $('engine').querySelectorAll('input'))field.disabled=review||$('engine').hidden;
}
$('bus').onchange=$('unload').onchange=$('actuation').onchange=$('pulse').onchange=$('layout').onchange=$('reference').onchange=$('hold').onchange=()=>options();
function fill(config,drift=false){
 const h=config?.hold;
 $('compensate').value=config?.hold?.extended?'extended':config?.hold?.degrade?'degrade':config?.hold?.hard?'hard':config?.hold?.proactive?'predict':config?.hold?.compensate?'on':'off';
 $('scatter').value=config?.hold?.scatter?'on':'off';
 for(const [k,,v] of jetFields)$(k).value=config?.hold?.[k]??v;
 $('navMode').value=config?.hold?.navigation?'noisy':'truth';
 for(const [k,,val] of navFields)$(k).value=config?.hold?.[k]??val;
 $('maxError').value=config?.hold?.max_error_m??500;
 $('minRange').value=config?.hold?.min_range_m??11850;
 $('energy').value=config?.hold?.safety?'safe':config?.hold?.preposition?'pre':config?.hold?.rolling?'rolling':config?.hold?.recovery?'plan':config?.hold?.energy_aware?'on':'off';
 $('bus').value=config?.chief?.supply?'on':'off';
 roles.forEach((role,i)=>{
   const ps=config?.[role]?.supply;
   for(const [k,,,,a,b] of busFields)$(role+'-'+k).value=ps?ps[k]*busScale(k):(i?b:a);
   $(role+'-tracking').value=ps?.tracking??'ideal';
   $(role+'-hinge').value=ps?.hinge??'Z';
   for(const [k,,,,a,b] of panelFields)$(role+'-'+k).value=ps?.[k]??(i?b:a);
   $(role+'-protect').value=ps?.protect===false?'off':'on';
 });
 $('hold').value=h?.enabled?'on':'off';
 $('reference').value=h?.target_rtn_m?'custom':'initial';
 $('layout').value=h?.layout??'ideal';
 $('integration').value=h?.pulsed&&!h.event_integration?'mean':'events';
 $('unload').value=h?.unload?'on':'off';
 $('actuation').value=h?.wheels?'wheels':'equivalent';
 for(const k in wheelDefaults)$(k).value=h?.[k]??wheelDefaults[k];
 $('pulse').value=h?.pulsed?'on':'off';
 for(const key in timing)$(key).value=h?.[key]!=null?h[key]*1000:timing[key];
 $('arm').value=h?.arm_m??.25;
 $('torque').value=h?.torque_nm??.06;
 $('limit').value=h?.max_thrust_n??1;
 $('isp').value=h?.isp_s??220;
 $('fuel').value=h?.propellant_kg??2;
 [...'RTN'].forEach((k,i)=>$('target'+k).value=h?.target_rtn_m?.[i]??(config?rows[0].relative.r_rtn_m[i]:0));
 options();
 for(const [key, , , ,a,b] of fields){
   $('chief-'+key).value=config?.chief[key]??a;
   $('deputy-'+key).value=config?.deputy[key]??(drift&&key==='altitude_km'?501:b);
 }
 $('duration').value=config?.duration_s??6000;
 $('step').value=config?.step_s??2;
}
function preset(key){
 tabs('presets','case',key);
 if(key!=='custom')fill(null,key==='drift');
}
for(const btn of $('presets').children)btn.onclick=()=>preset(btn.dataset.case);
$('fields').oninput=()=>preset('custom');
function configureCase(){
 const sc=$('scenario').value, custom=sc==='custom', review=$('scenario').disabled;
 $('manual').hidden=$('manual').disabled=!custom;
 $('controller').disabled=review||custom;
 const recon=sc==='reconfig',mean=sc==='mean';
 const tri=sc==='triangle';
 $('triangleSettings').hidden=!tri;
 $('triangleSettings').disabled=review||!tri;
 $('algorithmBar').hidden=recon||tri;
 $('gravityBar').hidden=$('reconfigSpanBar').hidden=$('terminalBar').hidden=!recon;
 $('gravity').disabled=$('reconfigSpan').disabled=$('terminal').disabled=review;

 if(tri){
   $('limitBar').hidden=$('spanBar').hidden=true;
   helpText.caseInfo='主星圆轨道，倾角 51.6°。两颗从星与主星构成等边三角形，初始径向偏差分别取正、负值。主星 100 kg，从星各 80 kg，每 2 秒更新一次。J₂ 或脉冲模式下各从星独立跟踪本星 RTN，推进剂各 2 kg，比冲 220 s。指令上限 0.5 N，固定喷口最短脉宽 0.1 s。';
   return;
 }
 if(recon){
   $('limitBar').hidden=$('spanBar').hidden=true;
   helpText.caseInfo='Basilisk 编队重构 · 步长 1 s。主星半长轴 11000 km，偏心率 0.4，倾角 60°。从星 80 kg，推进剂 2 kg，两台推力器各 0.5 N。目标轨道按相同引力模型独立传播。原计划每次提前 400 s 调姿，三轮制动限速，力矩上限 0.06 N·m。姿态误差 ≤ 1° 且角速度 ≤ 0.01°/s 方可点火，关机后恢复惯性姿态。'+($('terminal').value==='on'?'原计划执行完毕并恢复姿态后，按实测相对状态修正位置和速度，随后每 30 s 预测漂移。':'');
   return;
 }
 $('limitBar').hidden=custom||mean||$('controller').value!=='official';
 $('spanBar').hidden=custom||mean;
 $('attSpan').disabled=review;
 $('controller').options[2].disabled=$('controller').options[2].hidden=custom||mean;
 $('matched').disabled=review;
 $('controller').options[0].textContent=mean?'V4 相对位置反馈':'V4 限速反馈';
 $('controller').options[1].textContent=mean?'Basilisk 平均根数反馈':'Basilisk 姿态反馈';
 if(mean){helpText.caseInfo='主星 500 km，从星 501 km，倾角 51.6°，初始相位差 −0.1°。目标为同轨跟飞，平均经度差 −0.1° 或对应的固定 RTN 弦位移。地球 J₂ 引力，理想全向推力上限 1 N，推进剂 2 kg，比冲 220 s。运行 12000 s，步长 2 s。';return}
 if(custom){$('controller').value='v4';return}
 const point=sc==='pointing';
 helpText.caseInfo=(point?'主星自由运动，从星本体系 [1, 2, 3] 轴对准主星。半长轴均为 8000 km，偏心率 0.1，真近点角 0° 和 −10°。从星直接施加力矩。':'双星跟踪同一惯性参考姿态。半长轴 10000、12000 km，偏心率 0.01、0.1，真近点角均为 85.3°。两星均用反作用轮。')+'双星各 750 kg，倾角 33.3°，步长 0.1 s。'+($('controller').value==='braking'?'按剩余转角制动，补偿轮组角动量，力矩上限 0.06 N·m。':$('controller').value==='v4'?'采用 V4 速率环，指令力矩上限 0.06 N·m。':($('matched').value==='yes'?'官方反馈输出在执行机构分配前统一限幅至 0.06 N·m。':'按官方示例设置反馈增益和执行机构。'));
}
$('scenario').onchange=()=>{
 const attitude=['pointing','basic'].includes($('scenario').value);
 $('controller').value=attitude?'braking':'official';
 $('attSpan').value=attitude?'1500':'600';
 configureCase();
};
$('terminal').onchange=$('matched').onchange=$('controller').onchange=configureCase;
function openConfig(review=false){
 pause();
 $('warning').textContent='';
 const config=meta?.config.satellites?null:meta?.config;
 fill(config?.scenario?null:config);
 tabs('presets','case',config?'custom':'same');
 $('heading').textContent=review?'本次配置':'配置仿真';
 for(const el of $('design').querySelectorAll('input,select'))el.disabled=review;
 $('presets').hidden=$('submit').hidden=review;
 $('gravity').value=config?.scenario==='reconfig'&&config.j2?'j2':'two';
 $('reconfigSpan').value=config?.scenario==='reconfig'&&[48000,172800,604800].includes(config.duration_s)?String(config.duration_s):'12000';
 $('terminal').value=config?.scenario==='reconfig'&&!config.terminal?'off':'on';
 $('attSpan').value=String(config?.duration_s===1500?1500:600);
 $('matched').value=config&&!config.matched?'no':'yes';
 const tri=config?.scenario==='triangle'?config:{};
 $('triSide').value=tri.side_m??1000;
 $('triHeight').value=tri.altitude_km??500;
 $('triOffset').value=tri.initial_error_m??5;
 const receiver=tri.triangle_nav;
 $('triNav').value=receiver?'on':'off';
 $('triRange').value=receiver?.range_mm??3;
 $('triPos').value=receiver?.position_mm??5;
 $('triVel').value=receiver?.velocity_mm_s??0.05;
 $('triDelay').value=receiver?.delay_s??2;
 $('triSeed').value=receiver?.seed??42;
 const links=receiver?.links;
 $('triRadio').value=links?'on':'off';
 $('radio1').value=links?.delay_1_s??2;
 $('radio2').value=links?.delay_2_s??4;
 $('radio12').value=links?.delay_12_s??2;
 $('radioLoss').value=links?.loss_pct??5;
 $('radioSeed').value=links?.seed??73;
 $('radioStart').value=links?.start_s??259200;
 $('radioSpan').value=links?.duration_s??60;
 $('radioGuard').value=radioMode(links);
 $('radioKey').value=links?.link??'all';
 $('triRadio').onchange=()=>{$('triRadioFields').hidden=$('triRadioFields').disabled=$('triRadio').value!=='on'};
 $('triRadio').onchange();
 $('triNav').onchange=()=>{$('triNavFields').hidden=$('triNavFields').disabled=$('triNav').value==='off'};
 $('triNav').onchange();
 $('triGeometry').value=tri.geometry||'fixed';
 $('triSchedule').value=tri.schedule_service?'on':'off';
 $('triDuration').value=String(tri.duration_s??18000);
 $('triGravity').value=tri.j2?'j2':'two';
 $('triDrive').value=tri.drive||'ideal';
 $('triOffsetMM').value=tri.drive==='events'?tri.offset_mm:5;
 $('triSupply').replaceChildren();
 ['主星','从星 1','从星 2'].forEach((name,i)=>{
   const cfg=tri.supplies?.[i]||{};
   const row=document.createElement('div');
   row.className='times';
   row.innerHTML='<strong>'+name+'</strong><label>太阳阵<select><option value="ideal">理想对日</option><option value="fixed">固定安装</option><option value="single">单轴跟踪</option></select></label>'+['峰值功率（W）','容量（Wh）','初始电量（%）'].map((label,k)=>'<label>'+label+'<input required type="number" step="any" min="'+[0,1,0][k]+'" max="'+[10000,10000,100][k]+'"></label>').join('');
   row.querySelector('select').value=cfg.tracking??'ideal';
   row.querySelectorAll('input').forEach((el,k)=>el.value=[cfg.array_w??26,cfg.capacity_wh??40,(cfg.initial_soc??.9)*100][k]);
   $('triSupply').append(row);
 });
 $('triWheel').value=tri.wheel_mode||'equivalent';
 $('triComp').value=tri.compensate_events?'on':'off';
 const scatter=tri.jet_scatter;
 $('triScatter').value=scatter?'on':'off';
 $('triGain').value=scatter?.thrust_pct??1;
 $('triTilt').value=scatter?.axis_deg??0.1;
 $('triOpen').value=scatter?.open_ms??2;
 $('triClose').value=scatter?.close_ms??2;
 $('triRise').value=scatter?.rise_ms??4;
 $('triFall').value=scatter?.fall_ms??4;
 $('triJetSeed').value=scatter?.seed??17;
 $('triScatter').onchange=()=>{
   $('triScatterRow').hidden=$('triDrive').value!=='events';
   $('triScatterFields').hidden=$('triScatterFields').disabled=$('triScatterRow').hidden||$('triScatter').value!=='on';
 };
 $('triDrive').onchange=()=>{$('triScatter').onchange();$('triWheelRow').hidden=$('triCompRow').hidden=$('triArm').hidden=$('triOffsetMM').disabled=$('triDrive').value!=='events'};
 $('triDrive').onchange();
 $('triHold').value=tri.maintain===false?'off':'on';
 $('triJoint').value=tri.fuel_predictive?'fuel':tri.coordinated?'on':'off';
 $('triJoint').onchange=()=>{
   $('radioGuard').parentElement.hidden=$('radioGuard').disabled=$('triJoint').disabled||$('triJoint').value!=='fuel';
 };
 $('triHold').onchange=()=>{$('triJoint').disabled=$('triHold').value!=='on';$('triJoint').onchange()};
 $('triHold').onchange();
 $('scenario').value=config?.scenario??'custom';$('controller').value=config?.controller??'v4';configureCase();options(review);for(const section of $('design').querySelectorAll('details'))section.open=section.contains($('fields'));
 $('config').showModal();$('design').querySelector('.formBody').scrollTop=0;
}
const layoutFields={altitude_km:'layoutAltitude',inclination_deg:'layoutInc',scale_km:'layoutScale',planes:'layoutPlanes',phasing:'layoutPhase'};
const layoutNotes={
 train:['相邻弧长','沿同一圆轨道等间隔排列。'],
 parallel:['横向间距','初始横向并排，沿轨错开间距的 20%。横向间距随轨道相位周期变化。'],
 triangle:['边长','至少 3 星。多出的卫星沿三边分配，三角形自然旋转。'],
 diamond:['长对角线','至少 4 星。短对角线为长对角线的 2/3，多出的卫星沿边分配。'],
 ring:['半径','至少 3 星。在倾斜圆环上等角分布，随轨道周期旋转。'],
 helix:['螺旋半径','至少 4 星。沿轨中心跨度为半径的 4 倍，星间距离周期变化。'],
 walker:['','Walker-Delta 星座以参考高度确定轨道尺度。面数须整除总星数，相位因子从 0 到面数减 1。自主保持仅修正长期沿轨相位，不能保证跨面相对位置精度。']
};
let generated=null;
function layoutSpec(){
 const kind=$('layoutKind').value;
 const spec={kind,count:+$('fleetCount').value,...Object.fromEntries(Object.entries(layoutFields).map(([k,id])=>[k,+$(id).value]))};
 if(kind==='walker')spec.scale_km=1;
 else {spec.planes=1;spec.phasing=0}
 return spec;
}
const switchNames={train:'跟飞',triangle:'三角形',diamond:'菱形',ring:'环形'};
function addLeg(kind){
 const field=document.createElement('label'),s=document.createElement('select');
 field.append('第 '+($('legList').children.length+2)+' 段目标',s);
 for(const [k,v] of Object.entries(switchNames))s.add(new Option(v,k));
 s.value=kind;
 $('legList').append(field);
}
$('addLeg').onclick=()=>{
 const prev=$('legList').lastElementChild?.querySelector('select').value||$('switchKind').value;
 addLeg(Object.keys(switchNames)[(Object.keys(switchNames).indexOf(prev)+1)%4]);switchForm();
};
$('removeLeg').onclick=()=>{$('legList').lastElementChild?.remove();switchForm()};
function switchForm(){
 const enabled=$('fleetControl').value==='switch',review=$('fleetRun').hidden;
 $('switchBox').hidden=!enabled;
 $('guardField').hidden=$('jetMode').value!=='eco';
 $('pulseGuard').disabled=review||$('guardField').hidden;
 $('fleetBusField').hidden=$('jetMode').value==='vector';
 $('addLeg').hidden=review||$('legList').children.length>=7;
 $('removeLeg').hidden=review||!$('legList').children.length;
 $('arrayBox').hidden=$('fleetBusField').hidden||$('fleetBus').value==='off';
 $('energyMode').parentElement.hidden=$('arrayTracking').value!=='single';
 $('wingWatts').parentElement.hidden=$('energyMode').parentElement.hidden||$('energyMode').value==='off';

 $('predictWheel').parentElement.hidden=$('fleetBus').value!=='adaptive';
 for(const id of ['arrayMount','arrayHinge'])$(id).parentElement.hidden=$('arrayTracking').value==='ideal';
 $('legHold').parentElement.hidden=!$('legList').children.length;
 for(const field of $('switchBox').querySelectorAll('input,select'))field.disabled=!enabled||review;
 $('wingWatts').disabled||=$('arrayBox').hidden||$('wingWatts').parentElement.hidden;
 const showJobs=!$('wingWatts').disabled||review;
 const hideJobs=!showJobs||!['local','shared'].includes($('energyMode').value)||$('energyMode').parentElement.hidden;
 for(const id of ['jobTime','jobWindow','jobOrder']){
   $(id).parentElement.hidden=hideJobs;
   $(id).disabled=review||hideJobs;
 }
 $('linkChoice').hidden=hideJobs||$('energyMode').value!=='shared';
 $('jobLink').disabled=review||$('linkChoice').hidden;
 $('linkParams').hidden=$('linkChoice').hidden||$('jobLink').value==='off';
 $('pairSetup').hidden=!['value','relay','joint','rolling','balanced','lifetime'].includes($('jobLink').value);
 $('cacheField').hidden=!['relay','joint','rolling','balanced','lifetime'].includes($('jobLink').value);
 for(const el of $('linkParams').querySelectorAll('input'))el.disabled=review||$('linkParams').hidden||!!el.closest('#pairSetup[hidden],#cacheField[hidden]');
 for(const option of $('fleetJump').options)if(option.value)option.hidden=!!$(option.value).closest('[hidden]');
 const target=$('switchKind');
 for(const o of target.options)o.disabled=o.value===$('layoutKind').value;
 if(target.selectedOptions[0]?.disabled)target.value=Array.from(target.options).find(o=>!o.disabled).value;
 $('switchSizeLabel').textContent='目标'+layoutNotes[target.value][0];
}
$('jobLink').onchange=()=>{switchForm();$('linkParams').open=true};
$('energyMode').onchange=$('arrayTracking').onchange=$('fleetBus').onchange=$('jetMode').onchange=$('switchKind').onchange=switchForm;
$('fleetControl').onchange=()=>{
 if($('fleetControl').value==='rl')$('layoutKind').value='train';
 if($('fleetControl').value==='switch'&&!switchNames[$('layoutKind').value]){
   $('layoutKind').value='train';
 }
 updateLayout();
};
function learningForm(){
 const base=$('rlMethod').value==='base',load=!base&&$('rlMode').value==='load';
 helpText.rlGoal=({precision:'达标奖励需同时满足 3 cm 和 1 mm/s，每克耗油扣 0.1 分。',economy:'达标奖励需同时满足 30 cm 和 10 mm/s，每克耗油扣 0.5 分。',legacy:'按原版位置、速度和耗油公式评分。'})[$('rlTask').value];
 $('rlModeBox').hidden=base;
 $('rlSource').hidden=!load;
 $('rlTrain').hidden=base||load;
 for(const x of $('rlSettings').querySelectorAll('input,select'))x.disabled=$('fleetRun').hidden||!!x.closest('[hidden]');
}
for(const id of ['rlMode','rlMethod','rlTask'])$(id).onchange=learningForm;
function updateLayout(){
 switchForm();
 const learning=$('fleetControl').value==='rl';
 $('rlSettings').hidden=!learning;
 $('layoutKind').disabled=learning||$('fleetRun').hidden;
 learningForm();
 const kind=$('layoutKind').value,walker=kind==='walker';
 $('layoutBox').hidden=!kind;
 $('fleetJump').querySelector('[value=layoutBox]').hidden=!kind;
 $('fleetResize').hidden=!!kind||$('fleetRun').hidden;
 for(const id of Object.values(layoutFields)){
   const active=!!kind&&(id==='layoutScale'?!walker:['layoutPhase','layoutPlanes'].includes(id)?walker:true);
   $(id).parentElement.hidden=!active;
   $(id).disabled=!active||$('fleetRun').hidden;
 }
 if(kind){
   [$('scaleLabel').textContent,helpText.layoutHelp]=layoutNotes[kind];
   $('layoutStatus').textContent=JSON.stringify(layoutSpec())===JSON.stringify(generated)?'初态已生成':'初态待生成';
 }
}
for(const id of ['layoutKind','fleetCount',...Object.values(layoutFields)])$(id).addEventListener('input',updateLayout);
$('generate').onclick=async()=>{
 const spec=layoutSpec();
 if(!resizeFleet(false))return;
 $('generate').disabled=true;
 try{
   const res=await fetch('/formations/layout',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(spec)});
   const data=await res.json();
   if(!res.ok)throw Error(data.detail?.[0]?.msg?.replace('Value error, ','')||'请检查构型参数');
   if(JSON.stringify(layoutSpec())!==JSON.stringify(spec))return;
   fleetSize(spec.count);
   data.forEach((values,i)=>{
     const card=$('fleetList').children[i];
     for(const [key,value] of Object.entries(values)){
       const input=card.querySelector('[name='+key+']');
       input.value=value;delete input.dataset.auto;
     }
     card.oninput();
   });
   generated=spec;updateLayout();
 }catch(e){$('layoutStatus').textContent=e.message}
 finally{$('generate').disabled=false}
};

function fleetSize(n){
 const list=$('fleetList');
 if(list.children.length!==n){
   list.querySelectorAll('[name=phase_deg]').forEach((x,i)=>{
     if(x.dataset.auto)x.value=+(360*i/n).toFixed(6);
   });
 }
 while(list.children.length>n)list.lastChild.remove();
 while(list.children.length<n){
   const i=list.children.length, spec=meta?.config.satellites?.[i];
   const card=document.createElement('details');
   card.open=false;
   card.innerHTML='<summary></summary><label>卫星名称<input maxlength="24" required></label><div class="times"></div>';
   const name=card.querySelector('input');
   name.value=spec?.name??('卫星 '+(i+1));
   const group=card.lastChild;
   for(const [key,label,min,max,value] of [...fields,['eccentricity','偏心率',0,.5,0],['periapsis_deg','近地点幅角（°）',-360,360,0],
     ['propellant_kg','初始推进剂（kg）',0,9999,2],['thrust_limit_n','推力上限（N）',0,100,.2],['isp_s','比冲（s）',10,10000,220]]){
     const field=document.createElement('label');
     field.textContent=key==='phase_deg'?'平均纬度幅角（°）':key==='altitude_km'?'半长轴减地球半径（km）':label;
     const input=document.createElement('input');
     Object.assign(input,{type:'number',required:true,min,max:key==='raan_deg'?359.99999999999994:max,step:'any',name:key});
     input.value=spec?.[key]??(key==='phase_deg'?+(360*i/n).toFixed(6):value);
     if(!spec&&key==='phase_deg'){
       input.dataset.auto='1';
       input.oninput=()=>delete input.dataset.auto;
     }
     field.append(input);group.append(field);
   }
   card.oninput=()=>card.firstChild.textContent=(i?'':'参考星 · ')+name.value+'　'+Number(Number(group.querySelector('input').value).toFixed(6))+' km';
   card.oninput();list.append(card);
 }
}
function geometrySettings(){
 const show=['D','E'].includes($('naturalKind').value);
 const mode=$('geometryMode').value;
 const guarded=mode==='safe'||mode==='recapture';
 $('geometrySettings').hidden=!show;
 const month=$('naturalSpan').querySelector('[value=month]');
 month.hidden=month.disabled=!show||!(guarded||['fuel','weekly','adaptive'].includes(mode));
 const quarter=$('naturalSpan').querySelector('[value=quarter]');
 const focus=$('naturalSpan').querySelector('[value=focus]');
 focus.hidden=focus.disabled=!show||!guarded;
 if(focus.disabled&&$('naturalSpan').value==='focus')$('naturalSpan').value='week';
 quarter.hidden=quarter.disabled=!show||!(guarded||mode==='adaptive');
 if(quarter.disabled&&$('naturalSpan').value==='quarter')$('naturalSpan').value='week';
 if(month.disabled&&$('naturalSpan').value==='month')$('naturalSpan').value='week';
 $('geometryPct').disabled=!show;
 $('timingField').hidden=$('timingSeed').disabled=!show||!['rl2','rl3','life','mappo'].includes($('geometryMode').value);
 const frozen=show&&$('geometryMode').value==='life';
 $('lifeFields').hidden=$('lifeModel').disabled=!frozen;
 const agents=show&&$('geometryMode').value==='mappo';
 $('agents').hidden=!agents;
 $('agentRef').hidden=$('agentPhase').value==='train';
 $('linkInputs').hidden=!agents||$('linkMode').value==='ideal';
 for(const input of $('linkInputs').querySelectorAll('input'))input.disabled=$('linkInputs').hidden;
 $('naturalSpan').disabled=frozen||agents;
 $('geometryPct').disabled=frozen||agents;
 if(agents){
   $('geometryPct').value='5';
   $('naturalSpan').value='week';
 }
 $('naturalSpan').querySelector('[value=orbit]').disabled=agents;
 if(frozen){$('naturalSpan').value='week';$('geometryPct').value='5'}
}
$('linkMode').onchange=$('agentPhase').onchange=$('geometryMode').onchange=$('naturalKind').onchange=geometrySettings;
$('recentLife').onclick=async()=>{
 const status=$('fitStatus'),kind=$('naturalKind').value;
 $('recentLife').disabled=true;
 try{
   const runs=await api('?limit=50'),ids=[],seeds=new Set();
   for(const run of runs){
     const c=run.config;
     if(c.natural_case!==kind||!c.cooperative||c.mappo||c.lifetime_model||c.duration_s!==604800||!c.j2||c.geometry_pct!==5||seeds.has(c.timing_seed))continue;
     ids.push(run.id);seeds.add(c.timing_seed);
     if(ids.length===3)break;
   }
   $('sources').value=ids.join(',');
   status.textContent=ids.length>=2?'已选 '+kind+' 组 · 种子 '+[...seeds].join('、'):'最近 50 次记录中样本不足，请先用「寿命均衡」运行两次不同种子的七天工况。';
 }catch(e){status.textContent=e.message}finally{$('recentLife').disabled=false}
};
$('fitLife').onclick=async()=>{
 const status=$('fitStatus');
 $('fitLife').disabled=true;
 $('lifeModel').value='';
 status.textContent='正在读取训练归档…';
 try{
 const model=await api('/life/train',$('sources').value.trim().split(/[,，\s]+/));
 $('lifeModel').value=model.id;
 status.textContent=model.spec.natural_case+' 组 · '+model.count+' 次决策 · 训练种子 '+model.seeds.join('、');
 }catch(e){status.textContent=e.message}finally{$('fitLife').disabled=false}
};
$('naturalRun').onclick=()=>{
 const shape=!$('geometrySettings').hidden;
 if(shape&&!$('geometryPct').reportValidity())return;
 const timing=shape&&['rl2','rl3','life','mappo'].includes($('geometryMode').value);
 if(timing&&!$('timingSeed').reportValidity())return;
 const active=shape&&$('geometryMode').value!=='free';
 const mode=$('geometryMode').value;
 const guarded=mode==='safe'||mode==='recapture';
 const adaptive=guarded||mode==='adaptive';
 const weekly=adaptive||mode==='weekly';
 const settings=shape?{geometry_hold:active,geometry_fuel:weekly||mode==='fuel',weekly_budget:weekly,
   adaptive_burns:adaptive,safety_first:guarded,auto_recapture:mode==='recapture',maintain:active,geometry_pct:+$('geometryPct').value}:{};
 if(timing)Object.assign(settings,{cooperative:$('geometryMode').value!=='rl2',geometry_fuel:true,weekly_budget:true,adaptive_burns:true,safety_first:true,timing_seed:+$('timingSeed').value});
 if(timing&&$('geometryMode').value==='mappo'){
   settings.mappo=$('agentPhase').value;
   if($('linkMode').value!=='ideal'){
     for(const input of $('linkInputs').querySelectorAll('input'))if(!input.reportValidity())return;
     if($('linkMode').value==='autonomous'&&settings.mappo!=='eval'){$('agentNote').textContent='自主点火请使用冻结评估和已续训模型。';return}
     settings.agent_link={direct:$('linkMode').value==='direct',autonomous:['direct','autonomous'].includes($('linkMode').value),delay_steps:+$('linkDelay').value/5,loss_pct:+$('linkLoss').value,outage_s:+$('linkOutage').value,local:$('linkMode').value==='local'};
   }
   if(settings.mappo!=='train'){
     settings.mappo_source=$('agentId').value.trim();
     if(!/^[0-9a-f]{32}$/.test(settings.mappo_source)){
       $('agentNote').textContent='请填写训练归档编号。';return
     }
   }
 }
 if(timing&&$('geometryMode').value==='life'){
   if(!/^[0-9a-f]{32}$/.test($('lifeModel').value.trim())){
     $('fitStatus').textContent='请先训练或填写有效的模型编号。';$('lifeModel').focus();return
   }
   settings.lifetime_model=$('lifeModel').value.trim();
 }
 const path='/natural/'+$('naturalKind').value+'/'+$('naturalSpan').value;
 $('fleetDialog').close();
 load(async()=>api('',{...await api(path),...settings}));
};
function fleetDialog(review){
 $('naturalBox').hidden=review;
 $('naturalBox').open=false;
 geometrySettings();
 pause();
 const cfg=review||!meta?.config.natural_case?(meta?.config.satellites?meta.config:null):null;
 const direct=cfg?.natural_case==='F'||cfg?.geometry_hold;
 $('fleetControl').querySelector('[value="direct"]')?.remove();
 if(direct){
   const name=cfg.geometry_hold?geometryLabel(cfg)+' · 容差 '+cfg.geometry_pct+'%':'P2 主动跟飞保持 · 无重构';
   $('fleetControl').add(new Option(name,'direct'));
 }
 $('fleetDuration').max=Math.max(604800,cfg?.duration_s||0);
 $('fleetDuration').value=cfg?.duration_s??6000;
 $('fleetStep').value=cfg?.step_s??5;
 const change=cfg?.switch;
 const study=cfg?.learning;
 $('rlMethod').value=study?study.episodes||study.model_id?study.method??'q':'base':'ppo';
 $('rlMode').value=study?.model_id?'load':'train';
 $('rlId').value=study?.model_id||(study?.episodes?meta.id:'');
 $('rlTask').value=study?study.task??'legacy':'precision';
 $('rlEpisodes').min=1;
 $('rlEpisodes').value=study?.episodes||8;
 $('rlSeed').value=cfg?.learning?.seed??42;
 $('fleetControl').value=cfg?.learning?'rl':direct?'direct':change?'switch':cfg?.maintain?'on':'off';
 $('switchKind').value=change?.kind??'ring';
 $('switchScale').value=change?.scale_km??1;
 $('switchStart').value=change?.earliest_s??300;
 $('legList').replaceChildren();
 (change?.following||[]).forEach(addLeg);
 $('arrayTracking').value=change?.tracking??'ideal';
 $('arrayHinge').value=change?.hinge??'Z';
 $('arrayMount').value=change?.mount_deg??0;
 $('jobLink').value=change?.link?.lifetime?'lifetime':change?.link?.balanced?'balanced':change?.link?.rolling?'rolling':change?.link?.joint?'joint':change?.link?.relay?'relay':change?.link?.value?'value':change?.link?.aware?'aware':change?.link?'on':'off';
 for(const el of $('linkParams').querySelectorAll('input'))el.value=change?.link?.[el.dataset.link]??el.defaultValue;
 $('jobTime').value=change?.job_s??300;
 $('jobWindow').value=change?.window_s??900;
 $('jobOrder').value=change?.priorities?.join('')??'321';
 $('energyMode').value=change?.jobs&&change.jobs!=='off'?change.jobs:change?.schedule_service?'scheduled':change?.drive_w!=null?'continuous':'off';
 $('wingWatts').value=change?.drive_w??2;
 $('planWindow').value=change?.maneuver_window_s??'';
 $('predictWheel').value=change?.predictive?'on':'off';
 $('fleetBus').value=change?.adaptive_unload?'adaptive':change?.wheel_power?'on':'off';
 $('legHold').value=change?.hold_s??120;
 $('pulseGuard').value=change?.roe_hold?'roe':change?.pulse_guard?'on':'off';
 $('jetMode').value=change?.economy?'eco':change?.pulsed?'pulse':'vector';
 $('switchGap').value=change?.clearance_m??100;
 $('fleetGravity').value=cfg?.j2?'j2':'two';
 $('fleetCount').value=cfg?.satellites.length??4;
 $('fleetWarning').textContent='';
 $('fleetList').replaceChildren();
 fleetSize(+$('fleetCount').value);
 $('fleetForm').querySelectorAll('input,select').forEach(x=>x.disabled=review);
 $('fleetRun').hidden=$('fleetResize').hidden=review;
 const cfgLayout=cfg?.layout;
 $('layoutKind').value=cfgLayout?.kind??'';
 const defaults={altitude_km:500,inclination_deg:51.6,scale_km:1,planes:2,phasing:1};
 for(const [k,id] of Object.entries(layoutFields))$(id).value=cfgLayout?.[k]??defaults[k];
 generated=cfgLayout?layoutSpec():null;
 $('generate').hidden=review;updateLayout();
 if(review)$('layoutStatus').textContent=cfg?.geometry_hold?'几何保持 · 安全距离 100 m':direct?'节油脉冲 · 单轴跟踪 · 自适应卸载':'';
 $('fleetJump').disabled=false;
 $('fleetJump').selectedIndex=0;
 for(const section of $('fleetForm').querySelectorAll('details'))section.open=false;
 $('fleetDialog').showModal();$('fleetForm').querySelector('.formBody').scrollTop=0;
}
$('fleetJump').onchange=({target})=>{
 const section=$({switchBox:'maneuverFields',arrayBox:'arrayGroup',layoutBox:'layoutGroup'}[target.value]||target.value);
 if(section!==$('naturalBox'))$('naturalBox').open=false;
 if(section.tagName==='DETAILS')section.open=true;
 section.scrollIntoView({block:'start'});
 target.selectedIndex=0;
};
$('fleetOpen').onclick=()=>fleetDialog(false);
$('fleetClose').onclick=()=>$('fleetDialog').close();
function resizeFleet(apply=true){
 const n=+$('fleetCount').value,d=+$('fleetDuration').value,s=+$('fleetStep').value;
 const error=!Number.isInteger(n)||n<2?'至少需要两颗卫星':!s||!d||d%s?'时长须为步长的整数倍':n*(1+d/s)>(['balanced','lifetime'].includes($('jobLink').value)?500000:120000)?(['balanced','lifetime'].includes($('jobLink').value)?'总采样数超过 50 万，请缩短时长或增大步长。':'总采样数超过 12 万，请缩短时长、增大步长或选择长期能源平衡。'):'';
 $('fleetWarning').textContent=error;
 if(error)return false;
 if(apply)fleetSize(n);return true;
}
$('fleetResize').onclick=resizeFleet;
for(const form of [$('fleetForm'),$('design')]){
 form.addEventListener('invalid',e=>{
   for(let p=e.target.parentElement;p!==form;p=p.parentElement)if(p.tagName==='DETAILS')p.open=true;
 },true);
}
$('fleetForm').onsubmit=e=>{
 e.preventDefault();
 if($('naturalBox').open)return;
 if($('layoutKind').value&&JSON.stringify(layoutSpec())!==JSON.stringify(generated)){
   $('layoutStatus').textContent='构型参数已改变，请先生成逐星初态。';$('generate').focus();return;
 }
 if(+$('fleetCount').value!==$('fleetList').children.length){
   $('fleetWarning').textContent='请先更新数量并核对各星初态。';return;
 }
 if(+$('fleetDuration').value>86400&&($('linkParams').hidden||!['balanced','lifetime'].includes($('jobLink').value))){
   $('fleetWarning').textContent='超过 24 小时，请在协同业务中选择「滚动优化 · 长期能源平衡」。';return;
 }
 if(!resizeFleet())return;
 const satellites=Array.from($('fleetList').children,d=>({
   name:d.querySelector('input').value.trim(),
   ...Object.fromEntries(Array.from(d.querySelectorAll('input[name]'),x=>[x.name,+x.value]))
 }));
 if(satellites.some(x=>!x.name)||new Set(satellites.map(x=>x.name)).size!==satellites.length){
   $('fleetWarning').textContent='卫星名称不能为空或重复。';return;
 }
 if(satellites.some(s=>s.mass_kg-s.propellant_kg<1)){
   $('fleetWarning').textContent='扣除推进剂后各星干质量不能低于 1 kg。';return;
 }
 const change=$('fleetControl').value==='switch';
 if(change&&(!switchNames[$('layoutKind').value]||$('layoutKind').value===$('switchKind').value)){
   $('fleetWarning').textContent='请选择不同的跟飞、三角形、菱形或环形构型。';return;
 }
 const config={scenario:'fleet',...($('fleetControl').value==='rl'?{learning:{method:$('rlMethod').value==='ppo'?'ppo':'q',task:$('rlTask').value,model_id:$('rlSource').hidden?null:$('rlId').value.trim(),episodes:$('rlTrain').hidden?0:+$('rlEpisodes').value,seed:$('rlTrain').hidden?42:+$('rlSeed').value}}:{}),maintain:$('fleetControl').value!=='off',layout:$('layoutKind').value?generated:null,duration_s:+$('fleetDuration').value,step_s:+$('fleetStep').value,j2:$('fleetGravity').value==='j2',satellites};
 if(change)config.switch={roe_hold:$('jetMode').value==='eco'&&$('pulseGuard').value==='roe',pulse_guard:$('jetMode').value==='eco'&&$('pulseGuard').value!=='off',link:$('linkParams').hidden?null:{aware:['aware','value','relay','joint','rolling','balanced','lifetime'].includes($('jobLink').value),value:['value','relay','joint','rolling','balanced','lifetime'].includes($('jobLink').value),relay:['relay','joint','rolling','balanced','lifetime'].includes($('jobLink').value),joint:['joint','rolling','balanced','lifetime'].includes($('jobLink').value),rolling:['rolling','balanced','lifetime'].includes($('jobLink').value),lifetime:$('jobLink').value==='lifetime',balanced:['balanced','lifetime'].includes($('jobLink').value),...Object.fromEntries([...$('linkParams').querySelectorAll('input:enabled')].map(x=>[x.dataset.link,+x.value]))},maneuver_window_s:+$('planWindow').value||null,...(!$('arrayBox').hidden&&$('arrayTracking').value==='single'&&$('energyMode').value!=='off'?{drive_w:+$('wingWatts').value,schedule_service:$('energyMode').value!=='continuous',...(['local','shared'].includes($('energyMode').value)?{jobs:$('energyMode').value,job_s:+$('jobTime').value,window_s:+$('jobWindow').value,priorities:Array.from($('jobOrder').value,Number)}:{})}:{}),tracking:$('arrayBox').hidden?'ideal':$('arrayTracking').value,hinge:$('arrayHinge').value,mount_deg:+$('arrayMount').value,predictive:!$('arrayBox').hidden&&$('fleetBus').value==='adaptive'&&$('predictWheel').value==='on',wheel_power:$('jetMode').value!=='vector'&&$('fleetBus').value!=='off',adaptive_unload:$('jetMode').value!=='vector'&&$('fleetBus').value==='adaptive',economy:$('jetMode').value==='eco',pulsed:$('jetMode').value!=='vector',following:Array.from($('legList').querySelectorAll('select'),x=>x.value),hold_s:+$('legHold').value,kind:$('switchKind').value,scale_km:+$('switchScale').value,earliest_s:+$('switchStart').value,clearance_m:+$('switchGap').value};
 $('fleetDialog').close();load(()=>api('',config));
};
function measure(f){
 const a=f[$('fleetA').value],b=f[$('fleetB').value];
 const r=b.r_n_m.map((x,i)=>x-a.r_n_m[i]),distance=Math.hypot(...r);
 return {a,distance,rate:distance?r.reduce((v,x,i)=>v+x*(b.v_n_m_s[i]-a.v_n_m_s[i]),0)/distance:null};
}
function wheelPeaks(rw){
 const peak=rw.speed_rad_s.map(Math.abs);
 for(const event of rw.events)for(let k=0;k<3;k++)peak[k]=Math.max(peak[k],Math.abs(event[k+1]));
 return peak;
}
function closestPair(f){
 let closest=Infinity;
 for(const [i,id] of meta.members.entries())for(const k of meta.members.slice(i+1)){
   closest=Math.min(closest,Math.hypot(...f[id].r_n_m.map((x,j)=>x-f[k].r_n_m[j])));
 }
 return closest;
}
function lifeReward(f){
 const score=f.relative.geometry.timing.score;
 if(meta.config.mappo||meta.config.lifetime_model)return score;
 const grams=meta.members.slice(1).map((id,i)=>1000*(meta.config.satellites[i+1].propellant_kg-f[id].propellant_kg));
 const days=f.time_ns/8.64e13;
 const remaining=Math.min(...grams.map((g,i)=>g>0?days*f[meta.members[i+1]].propellant_kg*1000/g:Infinity));
 const balance=meta.config.cooperative?0:7*Math.max(...grams)-Math.min(...grams);
 return score-balance-240*(1-Math.exp(-days))*365/(365+remaining);
}
function plotPair(){
 const a=$('fleetA'),b=$('fleetB');
 if(a.value===b.value)b.selectedIndex=(a.selectedIndex+1)%meta.members.length;
 for(const o of b.options)o.disabled=o.value===a.value;
 scene?.selectPair(a.selectedIndex,b.selectedIndex);
 const sma=x=>1/(2/Math.hypot(...x.r_n_m)-Math.hypot(...x.v_n_m_s)**2/meta.earth_mu_m3_s2);
 const component=(f,id,i)=>id==='chief'?0:f.relative.edges['chief-'+id].r_rtn_m[i];
 const baseline=i=>['m',f=>component(f,b.value,i)-component(f,a.value,i)];
 const signals={
   shape:['%',f=>f.relative.geometry.error_pct],
   timingScore:['分',lifeReward],
   qualified:['%',f=>f.relative.geometry.pass_pct],
   ignitions:['次',f=>f.relative.geometry.shots],
   consumed:['g',f=>1000*(meta.config.satellites[a.selectedIndex].propellant_kg-f[a.value].propellant_kg)],
   dailyFuel:['g/天',f=>f.seq?86400000*(meta.config.satellites[a.selectedIndex].propellant_kg-f[a.value].propellant_kg)/(f.seq*meta.config.step_s):0],
   closest:['m',closestPair],
   axisDelta:['m',f=>sma(f[b.value])-sma(f[a.value])],
   pairR:baseline(0),pairT:baseline(1),pairN:baseline(2),
   solar:['W',f=>f[a.value].power.solar_w],
   drive:['°',f=>f[a.value].power.drive_deg],
   motor:['W',f=>f[a.value].power.drive_w??0],
   business:['W',f=>f[a.value].power.service_w],
   linkPower:['W',f=>f[a.value].power.radio_w],
   jobsDone:['%',f=>jobPercent(f[a.value].power)],
   jobsPending:['项',f=>f[a.value].power.queued],
   jobsMissed:['项',f=>f[a.value].power.expired],
   loss:['s',f=>f[a.value].power.scheduled_loss_s+f[a.value].power.protection_loss_s],
   loads:['W',f=>f[a.value].power.load_w],
   net:['W',f=>f[a.value].power.battery_w],
   incidence:['°',f=>f[a.value].power.incidence_deg],
   shade:['%',f=>100*f[a.value].power.blocked_fraction],
   pred:['N·m·s',f=>f[a.value].wheels.forecast_nms??0],
   rw0:['rad/s',f=>f[a.value].wheels.speed_rad_s[0]],
   rw1:['rad/s',f=>f[a.value].wheels.speed_rad_s[1]],
   rw2:['rad/s',f=>f[a.value].wheels.speed_rad_s[2]],
   pw0:['W',f=>f[a.value].wheels.power_w[0]],
   pw1:['W',f=>f[a.value].wheels.power_w[1]],
   pw2:['W',f=>f[a.value].wheels.power_w[2]],
   momentum:['N·m·s',f=>Math.max(...wheelPeaks(f[a.value].wheels))*meta.fleet_wheels.wheel_js],
   adcs:['W',f=>f[a.value].power.adcs_w],
   coil:['W',f=>f[a.value].wheels.coil_w],
   soc:['%',f=>100*f[a.value].power.soc],
   att:['°',f=>f[a.value].attitude_deg??0],
   shots:['次',f=>f[a.value].pulses?.length??0],
   goal:['m',f=>f.relative.switch.final_error_m],
   gap:['m',f=>f.relative.switch.min_distance_m],
   distance:['km',f=>measure(f).distance/1000],
   error:['m',f=>f.relative.max_error_m],
   tracking:['m',f=>f.relative.edges['chief-'+a.value]?.error_m??0],
   force:['mN',f=>f[a.value].thrust_n*1000],
   fuel:['kg',f=>f[a.value].propellant_kg]
 };
 const [unit,read]=signals[$('fleetSignal').value];
 const values=rows.map(read);
 const lo=Math.min(...values),hi=Math.max(...values);
 const points=values.map((v,i)=>[360*i/(values.length-1),hi===lo?48:88-80*(v-lo)/(hi-lo)]).join(' ');
 $('fleetPlot').innerHTML='<polyline stroke="#83e5cf" fill="none" points="'+points+'"/><line id="fleetMarker" y2="96" stroke="#ffc87b"/>';
 $('fleetBounds').textContent='范围 '+lo.toFixed(6)+' – '+hi.toFixed(6)+' '+unit;
 seek(index);
}
$('fleetSignal').onchange=$('fleetA').onchange=$('fleetB').onchange=plotPair;
function chartSample(event,length,padding=0){
 const box=event.currentTarget.getBoundingClientRect();
 if(event.clientX<=Math.floor(box.left+padding*box.width))return 0;
 if(event.clientX>=Math.ceil(box.right-padding*box.width)-1)return length-1;
 // A click reports a whole CSS pixel. Use its center to avoid a systematic
 // early bias when several telemetry samples share the same pixel.
 const x=event.clientX+(Number.isInteger(event.clientX)?0.5:0);
 const fraction=((x-box.left)/box.width-padding)/(1-2*padding);
 return Math.round(Math.min(1,Math.max(0,fraction))*(length-1));
}
$('fleetPlot').onclick=e=>{
 pause();seek(chartSample(e,rows.length));
};
$('legSelect').onchange=()=>jumpFrame(+$('legSelect').value);
$('switchJump').onclick=()=>jumpFrame(+$('switchJump').value);
function jobPercent(p){return p.released?100*(p.released-p.queued-p.expired)/p.released:0}
function fleetPane(name){
 for(const button of $('fleetTabs').children)button.setAttribute('aria-pressed',String(button.dataset.pane===name));
 $('switchStatus').hidden=name!=='maneuver';
 $('fleetPower').hidden=name!=='power';
 $('relativeVector').hidden=name!=='measure';
 $('fleetPanel').dataset.pane=name;
}
for(const button of $('fleetTabs').children)button.onclick=()=>fleetPane(button.dataset.pane);
function fleetSeek(f){
 const change=f.relative.switch;
 if(change){
   const phase={waiting:'等待出发',transfer:'重构机动',settling:'捕获确认中',holding:'已捕获 · 保持中',missed:'结束时未保持'};
   const leg=change.stage||1;
   const option=$('legSelect').options[leg-1];
   $('legSelect').selectedIndex=leg-1;
   $('switchJump').hidden=!option?.dataset.cap;
   $('switchJump').value=option?.dataset.cap||'';
   $('switchPhase').textContent=(change.stage?'第 '+leg+' 段 · '+switchNames[change.kind]+' · ':'')+phase[change.phase];
   const obs=f[$('fleetA').value];
   $('burnLog').textContent=obs?.attitude_deg==null?'':((obs.primary!=null?'喷口调姿中 · 惯性偏转 ':'惯性指向误差 ')+obs.attitude_deg.toFixed(5)+'° · '+(meta.config.switch.pulsed?(obs.pulses.map(p=>['+X','+Y','+Z','−X','−Y','−Z'][p.nozzle]+' '+p.open_s.toFixed(3)+'–'+p.stop_s.toFixed(3)+' s').join(' / ')||'本步未点火'):'连续推力'));
   if(change.seats){
     const days=s=>(s/86400).toFixed(2)+' 天';
     $('switchPhase').textContent+=' · 站位 '+change.seats.map(i=>i+1).join('/')+(change.life_s==null?' · 寿命待估':' · 编队预计剩余 '+days(change.life_s)+(obs.life_s==null?'':' · 所选星 '+days(obs.life_s))+'（按近 '+(change.life_window_s/3600).toFixed(1)+' 小时耗油）');
   }
   if(obs?.predictive_hold)$('burnLog').textContent+=obs.roe?' · J₂ 跟飞 · 相对半长轴误差 '+(obs.roe.elements_m[0]*1000).toFixed(2)+' mm':' · 预测保持';
   const rw=obs?.wheels;
   const transient=rw&&Math.max(...wheelPeaks(rw))>=.9*meta.fleet_wheels.wheel_speed?' · 步内峰值 '+Math.max(...wheelPeaks(rw)).toFixed(2)+' rad/s':'';
   const axesWith=flags=>['X','Y','Z'].filter((_,i)=>flags[i]).join('/')+' 轮';
   const busPower=obs.power;
   $('energyRead').textContent=busPower?.drive_w==null?'':[
    busPower.shadow?'预计 '+Math.round(busPower.shadow_left_s)+' s 后出影':busPower.entry_in_s==null?'本圈无地影':'预计 '+Math.round(busPower.entry_in_s)+' s 后入影',
    '太阳翼 '+busPower.drive_w.toFixed(2)+' W',!f.seq?'初始状态':busPower.deferred?(busPower.completed==null?'业务主动让电':'业务暂停'):busPower.interval_protected?'低电停机':'业务执行中',
    '累计业务损失 '+(busPower.scheduled_loss_s+busPower.protection_loss_s)+' s'].join(' · ');
   $('jobPanel').hidden=busPower?.completed==null;
   if(!$('jobPanel').hidden){
     const phases={guard:'等待预留资源释放',send:'传输',resume:'续传',flight:'等待到达',busy:'等待收发机',protected:'供电保护',blocked:'不可见',outage:'中断'};
     const star=k=>k==='chief'?'主星':k.replace('sat','从星 ');
     $('linkRead').textContent=busPower.transfers?[
       busPower.outage?'上一步 · 全网中断':'上一步 · 星间通信',busPower.radio_w.toFixed(2)+' W',busPower.radio_wh.toFixed(3)+' Wh',
       ...(busPower.cache_mbit==null?[]:['中继缓存 '+busPower.cache_mbit.toFixed(1)+' Mbit']),
       ...busPower.transfers.map(x=>{
         const multi=x.path?.length>2;
         const route=multi?x.path.map(star).join(' → '):star(x.src)+' → '+star(x.dst);
         const label=x.rerouted?'改道':x.prefetch?'预分发':'转交';
         const details=['#'+x.id+' '+label+' '+route];
         if(multi)details.push('第 '+(x.hop+1)+' 跳');
         const state=x.status==='blocked'?'链路不可用':phases[x.status];
         details.push(state+' '+x.sent_mbit.toFixed(2)+' / '+x.size_mbit+' Mbit');
         if(multi&&x.hop+2<x.path.length&&x.final_sent_mbit>0)
           details.push('终点保留 '+x.final_sent_mbit+' Mbit');
         if(x.delay_s!=null)details.push('端到端 '+x.delay_s.toFixed(2)+' s');
         if(x.arrival_s!=null)details.push('到达 '+x.arrival_s.toFixed(2)+' s');
         else if(x.gain_s!=null&&!['blocked','guard','outage'].includes(x.status)){
           if(!x.reroutes)details.push('预计净收益 '+x.gain_s.toFixed(1)+' s');
           details.push('预约至 '+x.reserved_until_s+' s');
         }
         return details.join(' · ');
       })
     ].join(' · '):'';
     const {job,released,queued,expired,completed}=busPower;
     $('jobSummary').textContent='全队已完成 '+(released-queued-expired)+' / '+released+' 项'+(released?' · '+jobPercent(busPower).toFixed(1)+'%':'');
     $('jobStats').textContent='待办 '+queued+' 项 · 到期未完成 '+expired+' 项 · 本星发布的任务已完成 '+completed+' 项';
     const owner=job?.owner;
     const source=owner==='chief'?'主星':owner?.replace('sat','从星 ');
     $('jobDetail').textContent=job?[
       owner===$('fleetA').value?'本星执行':'接替'+source,
       '任务 #'+job.id,['','低','中','高'][job.priority]+'优先级',
       ...(job.score==null?[]:['调度得分 '+(job.utility??job.score).toFixed(2)]),
       ...(job.preempted_id?['抢占任务 #'+job.preempted_id]:[]),
       ...(job.resumed_from_s==null?[]:['从 '+job.resumed_from_s+' s 断点恢复']),
       '窗口 '+job.release_s+'–'+job.deadline_s+' s',
       f.time_ns/1e9>job.release_s+meta.config.switch.job_s?'延期执行':'当期执行',
       job.left_s?'剩余 '+job.left_s+' s':'已完成'].join(' · '):'本步未执行任务';
     const slot=busPower.execution_slot;
     if(slot&&(!busPower.execution_slots||slot.id!==job?.id)){
       const action={local:'本星',received:'接替',direct:'直传',wait:'等待直连恢复',relay:'中继'}[slot.mode];
       $('jobDetail').textContent+=' · #'+slot.id+' '+action+' · 预约执行 '+slot.start_s+'–'+slot.end_s+' s';
     }
     const balance=busPower.balance;
     if(balance?.node_wh!=null)$('energyRead').textContent+=' · 第 '+balance.orbit+' 次过升交点 '+balance.node_wh.toFixed(3)+' Wh · 储备修正 '+balance.trim_wh.toFixed(3)+' Wh';
     const queue=busPower.execution_slots;
     if(queue){
       $('jobSummary').textContent+=' · 加权收益 '+busPower.reward+' 分';
       const future=queue.slice(1).map(x=>'#'+x.id+' '+x.start_s+'–'+x.end_s+' s');
       const edits=busPower.booking_changes.map(x=>(x.action==='move'?'重排':'撤销')+' #'+x.id);
       const detail=[future.length?'后续预约 '+future.join('、'):'',busPower.slot_conflicts?'时段竞争 '+busPower.slot_conflicts+' 项':'',...edits].filter(Boolean);
       if(detail.length)$('jobDetail').textContent+=' · '+detail.join(' · ');
     }
     const guard=busPower.priority_guard;
     if(guard?.next_high_s!=null)$('jobDetail').textContent+=' · 高优先级时隙 '+guard.next_high_s+' s'+(guard.energy_wh>0?' · 预留 '+guard.energy_wh.toFixed(3)+' Wh':'')+(guard.held?' · 暂缓普通业务':'');
   }
   $('busReadout').textContent=rw?'轮速 X/Y/Z '+rw.speed_rad_s.map(v=>v.toFixed(1)).join(' / ')+' rad/s'+transient+' · '+((rw.saturated.some(Boolean)?axesWith(rw.saturated)+'动量饱和 · ':rw.speed_limited.some(Boolean)?axesWith(rw.speed_limited)+'限速 · ':'')+(rw.early?'提前卸载':rw.unloading?'磁卸载中':'未卸载'))+' · 姿控 '+rw.load_w.toFixed(2)+' W · '+(obs.power.shadow?'地影':'发电 '+obs.power.solar_w.toFixed(2)+' W')+' · 电量 '+(100*obs.power.soc).toFixed(2)+'%'+(obs.power.protected?' · 低电保护':''):'';
   $('switchWindow').textContent=meta.config.natural_case==='F'?'直接保持 · 无重构机动':'计划机动 '+change.start_s+'–'+change.end_s+' s'+(change.capture_s!=null?' · 首次捕获 '+change.capture_s+' s':'');
   $('switchMetrics').textContent='最近星距 '+change.min_distance_m.toFixed(2)+' m · 终点误差 '+change.final_error_m.toFixed(4)+' m · 速度误差 '+(change.velocity_error_m_s==null?'—':(1000*change.velocity_error_m_s).toFixed(3)+' mm/s');
 }
 const {a,distance,rate}=measure(f);
 const timing=f.relative.geometry?.timing;
 $('timingInfo').hidden=!timing;
 if(timing){
   const learned=meta.config.timing_seed!=null;
   const decision=timing.burn==null?'':timing.state!=null?(timing.burn?'策略选择修正':'策略选择滑行'):timing.burn?(learned?'受保护约束，执行修正':'计划修正'):'自然滑行';
   const joint=meta.config.cooperative;
   const plan=timing.version===6?(timing.fallback?(timing.fallback==='stale'?'监督接管 · 观测过期':'监督接管 · 预测越限'):timing.burn?'自主点火':'自主滑行'):joint&&timing.action>=2?'优先 '+(2+Math.floor((timing.action-2)/2))+' 号星 · '+(timing.accepted?'采纳分配':'沿用原方案'):decision;
   const rewardLabel=meta.config.mappo?'累计奖励 ':(meta.config.lifetime_model?'冻结评估':joint?'寿命均衡':learned?'自主点火':'传统控制')+' · 累计奖励 ';
   $('timingInfo').textContent=rewardLabel+lifeReward(f).toFixed(3)+(timing.net_score!=null?' · 扣罚后 '+timing.net_score.toFixed(3):'')+(plan?' · '+plan:'');
   if(meta.config.mappo)$('agentMetrics').textContent=timing.remaining_days==null?'':'最短预计剩余寿命 '+timing.remaining_days.toFixed(1)+' 天';
   if(!meta.config.mappo&&timing.remaining_days!=null)$('timingInfo').textContent+=' · 最短预计剩余寿命 '+timing.remaining_days.toFixed(1)+' 天';
   if(meta.config.mappo){
     if(meta.config.agent_link){
       const t=f.time_ns/1e9,reset=t-t%86400+43200+meta.config.agent_link.outage_s;
       const partial=meta.config.agent_link.outage_s&&t>=reset&&Math.max(...timing.rx_s)>=reset&&Math.min(...timing.rx_s)<reset;
       const link=timing.link_off?'星间中断':timing.stale?(partial?'部分测距已恢复':'等待新测距'):'链路正常';
       $('agentMetrics').textContent+=($('agentMetrics').textContent?' · ':'')+'累计随机丢帧 '+timing.lost;
       $('timingInfo').textContent+=' · '+link+(timing.fallback&&timing.version!==6?' · 安全规划接管':timing.local_scale?' · 本星微调':'');
     }
     $('agentJump').value=String(f.seq);
     if($('agentJump').selectedIndex<0)$('agentJump').value='';
     $('agentDetail').style.whiteSpace='pre-line';
     $('agentDetail').textContent=timing.local_action?timing.local_action.map((v,i)=>
       (i+2)+' 号星 · '+(timing.requested_body_ns?axisLabel(timing.requested_body_ns[i])+' · ':'')+(timing.axis_action?'邻星点火请求 '+timing.neighbor_ns[i].filter(q=>q.some(Boolean)).length+' 条':'修正意愿 '+v.toFixed(2))+' · 请求 '+(1000*timing.request_ns[i]).toFixed(2)+' mN·s').join('\n'):
       ($('agentJump').disabled?'本段自然滑行':timing.rx_s?'六条基线测距数据最大时龄 '+(timing.rx_s.includes(-1)?'未知':(f.time_ns/1e9-Math.min(...timing.rx_s))+' s'):'');
   }
   if(timing.action_cost!=null)$('agentDetail').textContent+='\n连续点火 '+timing.repeated+' 星 · 反向抵消 '+(1000*timing.cancel_ns).toFixed(2)+' mN·s · 本次扣分 '+timing.action_cost.toFixed(3);
   if(timing.request_ns&&timing.version!==6&&timing.action!==0)$('timingInfo').textContent+=' · '+(timing.accepted?(timing.local_scale?'微调已采纳':'连续分配已采纳'):'保留原计划');
   if(joint&&timing.burn&&timing.assigned_ns){
     $(meta.config.mappo?'agentMetrics':'timingInfo').textContent+=' · 计划冲量（2 / 3 / 4 号星） '+timing.assigned_ns.map(v=>(v*1000).toFixed(2)).join(' / ')+' mN·s';
   }
 }
 const rl=f.relative.learning,key=$('fleetA').value;
 $('rlReplay').hidden=!rl;
 if(rl){
   const o=rl.observation[key],action=rl.actions[key];
   const study=meta.config.learning;
   $('rlSaved').textContent=(study.episodes||study.model_id?(study.method==='ppo'?'PPO':'RL0')+(study.model_id?' · 独立评估':' · 已保存')+' · 模型编号 '+(study.model_id||meta.id):'传统控制对照');
   $('rlScore').textContent='本步奖励 '+rl.reward.toFixed(4)+' · 累计 '+rl.score.toFixed(3);
   $('rlObs').textContent=o?'跟飞误差 '+o.error_m.toFixed(5)+' m · 最近星距 '+o.nearest_m.toFixed(2)+' m · 误差变化率（RTN，mm/s） '+o.rate_rtn_m_s.map(x=>(1000*x).toFixed(3)).join(' / '):'参考星 · 无动作';
   $('rlAct').textContent=action?'依据第 '+rl.source_seq+' 帧 · '+(action.residual_rtn?'三轴残差（RTN） '+action.residual_rtn.map(x=>(x*100).toFixed(2)+'%').join(' / '):['滑行','半幅修正','标准修正'][action.index])+' · 实际推力 '+a.thrust_n.toFixed(6)+' N':o?'初始观测':'';
   $('rlTerms').textContent=action?'本星奖励 '+action.reward.toFixed(5)+'（跟踪 '+action.terms.tracking.toFixed(5)+'，速度 '+action.terms.velocity.toFixed(5)+'，燃料 '+action.terms.fuel.toFixed(5)+'）':'';
 }
 if(f.relative.max_error_m!=null){
   $('shapeFacts').hidden=!meta.config.natural_case||!f.relative.geometry;
   $('deviation').classList.remove('unsafe');
   const edge=f.relative.edges['chief-'+$('fleetA').value];
   $('fleetError').textContent=f.relative.max_error_m.toFixed(5)+' m';
   if(meta.config.natural_case){
     const closest=closestPair(f);
     const g=f.relative.geometry;
     if(g){
       const tol=meta.config.geometry_pct;
       const safe=g.error_pct<=tol && closest>=100 && !meta.stop_reason;
       $('fleetError').textContent=g.error_pct.toFixed(3)+'% / '+tol+'% · '+(g.error_pct<=tol?'合格':'超限');
       $('shapePass').textContent=g.pass_pct.toFixed(2)+'%';
       $('shapeGap').textContent=closest.toFixed(2)+' m';
       $('shapeMode').textContent=closest<100?'距离不足':meta.stop_reason?'保护中止':shapeMode(g);
       $('deviation').classList.toggle('unsafe',!safe);
       if(meta.stop_reason)$('fleetError').textContent+=' · '+meta.stop_reason;
     }else $('fleetError').textContent+=' · 最近 '+closest.toFixed(2)+' m'+(closest<100?' · 低于安全距离':'');
   }
   const spec=meta.config.satellites[$('fleetA').selectedIndex];
   const limit=!edge||!meta.config.maintain?'':a.propellant_kg<1e-12?' · 推进剂耗尽':
     !spec.thrust_limit_n?' · 无可用推力':a.thrust_n>=spec.thrust_limit_n-1e-10?' · 推力已达上限':'';
   const shape=f.relative.geometry;
   if(shape){
     const burns=meta.members.reduce((n,key)=>n+(f[key].pulses?.length||0),0);
     const used=meta.members.map((key,i)=>meta.config.satellites[i].propellant_kg-f[key].propellant_kg);
     const days=f.seq*meta.config.step_s/86400;
     const lifetimes=used.map((delta,i)=>delta>0?days*meta.config.satellites[i].propellant_kg/delta:Infinity);
     const life=Math.min(...lifetimes),limiting=lifetimes.indexOf(life);
     const parts=meta.config.geometry_hold?[
       burns?'本步点火 '+burns+' 次':'滑行','累计点火 '+shape.shots+' 次',
       '耗油 '+(1000*used.reduce((s,x)=>s+x,0)).toFixed(2)+' g'
     ]:['自由飞行','无推力'];
     if(meta.config.geometry_hold&&days>=1&&Number.isFinite(life)){
       parts.push((limiting+1)+' 号星日均 '+(used[limiting]*1000/days).toFixed(3)+' g','推进剂寿命估计 '+life.toFixed(1)+' 天');
     }
     $('fleetFuel').replaceChildren(...parts.map(text=>{
       const part=document.createElement('span');
       part.textContent=text;
       return part;
     }));
   }else $('fleetFuel').textContent=(edge?'观测星误差 '+edge.error_m.toFixed(5)+' m':'参考星 · 自由飞行')+
     ' · 步均推力 '+(a.thrust_n*1000).toFixed(4)+' mN · 余量 '+a.propellant_kg.toFixed(6)+' kg'+limit;
 }
 $('fleetDistance').textContent=(distance/1000).toFixed(5)+' km';
 $('fleetRate').textContent=rate===null?'—':(Math.abs(rate)<.0005?0:rate).toFixed(3)+' m/s';
 const x=360*index/(rows.length-1);
 for(const k of ['x1','x2'])$('fleetMarker').setAttribute(k,x);
 const r=a.r_n_m,v=a.v_n_m_s;
 const unit=x=>x.map(c=>c/Math.hypot(...x));
 const cross=([x,y,z],[u,v,w])=>[y*w-z*v,z*u-x*w,x*v-y*u];
 const R=unit(r),N=unit(cross(r,v)),T=cross(N,R);
 const delta=f[$('fleetB').value].r_n_m.map((x,i)=>x-r[i]);
 const link=meta.config.switch?.link;
 $('pairLink').hidden=!link;
 if(link){
   const u=Math.min(1,Math.max(0,-r.reduce((sum,x,i)=>sum+x*delta[i],0)/(distance**2||1)));
   const clear=Math.hypot(...r.map((x,i)=>x+u*delta[i]))>meta.earth_radius_m;
   const s=f.time_ns/1e9;
   const state=!clear?'地球遮挡':distance>1000*link.range_km?'超出通信距离':
     s>=link.outage_s&&s<link.outage_s+link.span_s?'可见 · 全网中断':
     s>=link.pair_start_s&&s<link.pair_start_s+link.pair_span_s&&[link.pair_a,link.pair_b].every(n=>[$('fleetA').value,$('fleetB').value].includes(meta.members[n-1]))?'可见 · 星对中断':'可见 · '+link.mbps+' Mbit/s';
   $('pairLink').textContent='当前星对 · '+state+' · 单向时延 '+(link.latency_s+distance/299792458).toFixed(6)+' s';
 }
 $('pairRTN').textContent=[R,T,N].map(axis=>(axis.reduce((s,x,i)=>s+x*delta[i],0)/1000).toFixed(6)).join(' / ');
 const fmt=(v,s=1)=>v.map(x=>(x*s).toFixed(4)).join(' / ');
 const tracking=f.relative.edges['chief-'+$('fleetA').value];
 const propulsion=tracking?.target_rtn_m?[
   ['相对参考星 · 目标 RTN（m）',fmt(tracking.target_rtn_m)],
   ['实际减目标 · RTN（m）',fmt(tracking.error_rtn_m)],
   ['上一步平均推力 · 惯性系（mN）',fmt(a.force_n,1000)],
   ['累计冲量 / 耗油量',a.impulse_ns.toFixed(5)+' N·s / '+((meta.config.satellites[$('fleetA').selectedIndex].propellant_kg-a.propellant_kg)*1000).toFixed(4)+' g']
 ]:[];
 $('fleetState').replaceChildren(...[
  ...propulsion,
  ['惯性系位置（km）',fmt(a.r_n_m,.001)],['惯性系速度（m/s）',fmt(a.v_n_m_s)],
  ['姿态（修正罗德里格参数）',fmt(a.sigma_bn)],['本体系角速度（°/s）',fmt(a.omega_bn_b_rad_s,180/Math.PI)]
 ].map(([title,text])=>{
   const d=document.createElement('div'),label=document.createElement('small');
   label.textContent=title;d.append(label,document.createElement('br'),text);return d;
 }));
 scene?.seek(index);
}

$('create').onclick=()=>openConfig();
$('details').onclick=()=>meta.config.satellites?fleetDialog(true):openConfig(true);
for(const b of document.querySelectorAll('[data-close]'))b.onclick=()=>b.closest('dialog').close();
async function api(path='',body,signal){
 const response=await fetch('/formations'+path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{signal});
 if(!response.ok){
   const detail=await response.json().then(v=>v.detail).catch(()=>null);
   throw Error(Array.isArray(detail)&&detail[0]?.msg?detail[0].msg.replace('Value error, ',''):typeof detail==='string'?detail:'请求失败，请检查仿真参数和服务状态（'+response.status+'）');
 }
 return response.json();
}
$('design').onsubmit=async event=>{
 event.preventDefault();
 if($('scenario').value==='triangle'){
   $('config').close();
   await load(()=>api('',{scenario:'triangle',
     jet_scatter:$('triDrive').value==='events'&&$('triScatter').value==='on'?{
       thrust_pct:+$('triGain').value,axis_deg:+$('triTilt').value,open_ms:+$('triOpen').value,close_ms:+$('triClose').value,
       rise_ms:+$('triRise').value,fall_ms:+$('triFall').value,seed:+$('triJetSeed').value}:null,
     triangle_nav:$('triNav').value==='on'?{range_mm:+$('triRange').value,position_mm:+$('triPos').value,velocity_mm_s:+$('triVel').value,delay_s:+$('triDelay').value,seed:+$('triSeed').value,
       links:$('triRadio').value==='on'?{delay_1_s:+$('radio1').value,delay_2_s:+$('radio2').value,delay_12_s:+$('radio12').value,loss_pct:+$('radioLoss').value,seed:+$('radioSeed').value,start_s:+$('radioStart').value,duration_s:+$('radioSpan').value,link:$('radioKey').value,resilient:!$('radioGuard').disabled&&['guard','on'].includes($('radioGuard').value),improved_predictor:!$('radioGuard').disabled&&['predictor','on'].includes($('radioGuard').value)}:null}:null,
     coordinated:$('triHold').value==='on'&&$('triJoint').value!=='off',fuel_predictive:$('triHold').value==='on'&&$('triJoint').value==='fuel',geometry:$('triGeometry').value,schedule_service:$('triSchedule').value==='on',supplies:[...$('triSupply').children].map(row=>{
     const [array_w,capacity_wh,pct]=[...row.querySelectorAll('input')].map(el=>+el.value);
     return {tracking:row.querySelector('select').value,array_w,capacity_wh,initial_soc:pct/100};
   }),j2:$('triGravity').value==='j2',drive:$('triDrive').value,wheel_mode:$('triDrive').value==='events'?$('triWheel').value:'equivalent',compensate_events:$('triDrive').value==='events'&&$('triComp').value==='on',offset_mm:$('triDrive').value==='events'?+$('triOffsetMM').value:0,duration_s:+$('triDuration').value,side_m:+$('triSide').value,altitude_km:+$('triHeight').value,initial_error_m:+$('triOffset').value,maintain:$('triHold').value==='on'}));
   return;
 }
 if($('scenario').value!=='custom'){
   $('config').close();
   await load(()=>api('',$('scenario').value==='reconfig'?{scenario:'reconfig',j2:$('gravity').value==='j2',duration_s:+$('reconfigSpan').value,terminal:$('terminal').value==='on'}:{scenario:$('scenario').value,controller:$('controller').value,...($('scenario').value==='mean'?{}:{duration_s:+$('attSpan').value,matched:$('controller').value!=='official'||$('matched').value==='yes'})}));
   return;
 }
 const payload={duration_s:+$('duration').value,step_s:+$('step').value};
 for(const role of roles)payload[role]=Object.fromEntries(fields.map(([k])=>[k,+$(role+'-'+k).value]));
 if($('bus').value==='on')for(const role of roles){
   const ps=payload[role].supply={protect:$(role+'-protect').value==='on'};
   ps.tracking=$(role+'-tracking').value;
   ps.hinge=$(role+'-hinge').value;
   for(const [k] of panelFields)if(!$(role+'-'+k).disabled)ps[k]=+$(role+'-'+k).value;
   for(const [k] of busFields)ps[k]=+$(role+'-'+k).value/busScale(k);
   if(ps.release<=ps.trip){$('warning').textContent='恢复门限须高于保护门限。';return}
 }
 payload.hold={enabled:$('hold').value==='on',target_rtn_m:$('reference').value==='initial'?null:[...'RTN'].map(k=>+$('target'+k).value)};
 if(payload.hold.enabled){
   payload.hold.energy_aware=!$('energyRow').hidden&&$('energy').value!=='off';
   payload.hold.recovery=payload.hold.energy_aware&&['plan','rolling','pre','safe'].includes($('energy').value);
   payload.hold.rolling=payload.hold.recovery&&['rolling','pre','safe'].includes($('energy').value);
   payload.hold.preposition=payload.hold.rolling&&['pre','safe'].includes($('energy').value);
   if(payload.hold.preposition&&$('energy').value==='safe')Object.assign(payload.hold,{safety:true,max_error_m:+$('maxError').value,min_range_m:+$('minRange').value});
   if(payload.hold.safety&&!$('scatterBox').hidden&&$('scatter').value==='on'){
     payload.hold.scatter=true;
     payload.hold.compensate=$('compensate').value!=='off';payload.hold.extended=$('compensate').value==='extended';payload.hold.degrade=payload.hold.extended||$('compensate').value==='degrade';payload.hold.hard=payload.hold.degrade||$('compensate').value==='hard';payload.hold.proactive=payload.hold.hard||$('compensate').value==='predict';
     for(const [k] of jetFields)payload.hold[k]=+$(k).value;
   }
   if(payload.hold.safety&&$('navMode').value==='noisy'){
     payload.hold.navigation=true;
     for(const [k] of navFields)payload.hold[k]=+$(k).value;
     if(payload.hold.nav_delay_s%payload.step_s){$('warning').textContent='导航延迟须为仿真步长的整数倍';return}
   }
   if(payload.hold.energy_aware&&Math.abs(payload.deputy.supply.mount_deg)>payload.deputy.supply.travel_deg){$('warning').textContent='从星单侧行程须覆盖安装角，才能转至星体 +X 方向';return}
   payload.hold.layout=$('layout').value;
   if(payload.hold.layout==='fixed')Object.assign(payload.hold,{arm_m:+$('arm').value,torque_nm:+$('torque').value});
   if(!$('wheelConfig').hidden){
     payload.hold.wheels=true;
     payload.hold.unload=$('unload').value==='on';
     for(const k in wheelDefaults)if(!$(k).disabled)payload.hold[k]=+$(k).value;
     if(payload.hold.unload&&payload.hold.start_fraction<=payload.hold.stop_fraction){
       $('warning').textContent='卸载启动占比须高于退出占比。';return;
     }
   }
   if(!$('timing').hidden){
     payload.hold.pulsed=true;
     payload.hold.event_integration=$('integration').value==='events';
     for(const key in timing)payload.hold[key]=+$(key).value/1000;
     if(payload.hold.open_s>=payload.hold.min_pulse_s+payload.hold.close_s){
       $('warning').textContent='开阀延迟须小于最小脉宽与关阀延迟之和。';return;
     }
   }
   Object.assign(payload.hold,{max_thrust_n:+$('limit').value,isp_s:+$('isp').value,propellant_kg:+$('fuel').value});
   if(payload.hold.propellant_kg>=payload.deputy.mass_kg){$('warning').textContent='推进剂须小于从星初始总质量。';return}
 }
 if(payload.duration_s%payload.step_s||payload.duration_s/payload.step_s>12000){
   $('warning').textContent='时长须为步长的整数倍，且不超过 12,000 步。';return;
 }
 if(roles.some(r=>payload[r].raan_deg>=360)){
   $('warning').textContent='升交点赤经应小于 360°。';return;
 }
 $('config').close();
 await load(()=>api('',payload));
};
function axisLabel(q){const i=q.findIndex(x=>Math.abs(x)>1e-9);return i<0?'滑行':(q[i]>0?'+':'−')+'XYZ'[i]+' 轴'}
function agentTitle(c){return (c.agent_link?.direct?'意图共享 · ':c.agent_link?.autonomous?'自主点火 · ':'')+'MAPPO '+(c.mappo==='train'?'训练':c.mappo==='resume'?'续训':'评估')+' · 种子\u00a0'}
function summary(config,run){
 if(config.natural_case)return (run.stop_reason?'安全保护中止 · ':'')+config.natural_case+' · '+({A:'二体同轨跟飞',B:'J₂ 同轨跟飞',C:'J₂ 同轨时间错位',D:'J₂ 自然三角形',E:'J₂ 自然环形',F:'J₂ 主动跟飞（P2）',G:'J₂ 不变根数设计（三角形）',H:'J₂ 不变根数设计（环形）'})[config.natural_case]+(['D','E'].includes(config.natural_case)?' · '+geometryLabel(config):'')+' · '+(run.focus_start_s?'第 52～63 天复验':config.duration_s%86400===0?config.duration_s/86400+' 天':config.duration_s+' s');
 if(config.switch)return switchNames[config.layout.kind]+' → '+[config.switch.kind,...(config.switch.following||[])].map(k=>switchNames[k]).join(' → ')+(config.switch.economy?' · 节油调姿':config.switch.pulsed?' · 脉冲':' · 连续')+(config.switch.tracking==='single'?' · 单轴跟踪':config.switch.tracking==='fixed'?' · 固定阵':'')+(config.switch.drive_w==null?'':config.switch.link?' · 星间传输':config.switch.jobs==='shared'?' · 跨星协同':config.switch.jobs==='local'?' · 本星任务':config.switch.schedule_service?' · 自主调度':' · 持续业务')+(config.switch.predictive?' · 提前卸载':config.switch.adaptive_unload?' · 自适应磁卸载':config.switch.wheel_power?' · 常规磁卸载':'')+' · '+config.satellites.length+' 星 · '+(config.j2?'J₂ 摄动':'二体')+' · 安全距离 '+config.switch.clearance_m+' m';
 if(config.satellites)return (config.layout?$('layoutKind').querySelector('[value='+config.layout.kind+']').textContent+' · ':'')+config.satellites.length+' 星 · '+(config.j2?'J₂ 摄动':'二体')+(config.learning?' · '+(config.learning.episodes||config.learning.model_id?(config.learning.method==='ppo'?'PPO':'RL0')+(config.learning.model_id?' 独立评估':' 训练 '+config.learning.episodes+' 轮'):'传统控制对照'):config.maintain?' · 自主保持':' · 自由飞行')+' · 步长 '+config.step_s+' s';
 if(config.scenario==='triangle')return (config.geometry==='periodic'?'自然周期三角形 · ':'固定 RTN 三角形 · ')+(config.triangle_nav?.links?'星间通信 · ':'')+(config.jet_scatter?'推力器离散 · ':'')+(config.triangle_nav?'含噪导航 · 延迟 '+config.triangle_nav.delay_s+' s · ':'')+(config.schedule_service?'自主调度 · ':'')+(config.j2?'J₂':'二体')+' · '+(config.drive==='events'?({wheels:'三轮不卸载 · ',unload:'主动磁卸载 · ',adaptive:'能源自适应卸载 · '}[config.wheel_mode]||'')+'事件积分 · 偏心 '+config.offset_mm+' mm'+(config.compensate_events?' · 联合补偿':' · 未补偿'):config.drive==='jets'?'步均脉冲':'理想全向')+' · '+(config.maintain?(config.fuel_predictive?'节油协同预测控制':config.coordinated?'三基线协同控制':'独立控制'):'自然漂移')+' · 边长 '+config.side_m+' m · '+config.altitude_km+' km · '+config.duration_s+' s';
 if(config.scenario==='reconfig')return 'Basilisk 编队重构 · '+(config.terminal?'RTN 修正与保持':'原计划')+' · '+(config.j2?'J₂ 摄动':'二体')+' · 0.06 N·m · '+config.duration_s+' s';
 if(config.scenario==='mean')return '异轨漂移 · '+(config.controller==='official'?'Basilisk 平均根数反馈':'V4 相对位置反馈')+' · 12000 s';
 if(config.scenario)return (config.matched?'统一限幅 0.06 N·m · ':'')+(config.scenario==='basic'?'双星惯性指向':'从星对主星指向')+' · '+(config.controller==='official'?'Basilisk 姿态反馈':config.controller==='braking'?'V4 制动限速反馈':'V4 限速反馈')+' · 0.1 s';
 const {chief:a,deputy:b}=config;
 return '主星 '+a.altitude_km+' km · 从星 '+b.altitude_km+' km · 步长 '+config.step_s+' s · '+(config.hold?.enabled?(config.hold.layout==='fixed'?(config.hold.pulsed?(config.hold.event_integration?'双机脉冲 · 事件积分':'双机脉冲 · 步均积分'):'双机连续'):'理想全向保持'):'自由漂移')+(config.chief.supply?' · 双星供电'+(config.deputy.supply?.protect?'（从星保护开）':'（从星保护关）'):'')+(config.hold?.wheels?(config.hold.unload?' · 三轮磁卸载':' · 三轮'):'');
}
const segmentSize=21600;
const eventIndex=new WeakMap();
async function reconfigEvents(run){
 if(eventIndex.has(run))return eventIndex.get(run);
 const events=[];
 let coast;
 for(const [i,b] of run.config.burns.entries()){
   const offset=Math.max(0,Math.floor(b.center_s-b.width_s/2));
   if(offset>=run.frame_count){events.push(null);continue}
   const limit=Math.min(1000,Math.ceil(b.width_s)+5);
   const batch=await api('/'+run.id+'/telemetry?offset='+offset+'&limit='+limit);
   const event=batch.frames.find(f=>f.relative.maneuver.number===i+1&&f.relative.valves.some(v=>v.ignition_s!=null));
   events.push(event);
   if(!coast&&event&&b.kind==='brake'){
     const epoch=Math.ceil(b.center_s+b.width_s/2);
     const probe=await api('/'+run.id+'/telemetry?offset='+epoch+'&limit=1000');
     coast=probe.frames.find(f=>f.relative.maneuver.stage==='coast');
   }
 }
 const index={events,coast};
 eventIndex.set(run,index);
 return index;
}
async function jumpFrame(seq,resume=false){
 pause();
 if(seq>=rows[0].seq&&seq<=rows.at(-1).seq)seek(seq-rows[0].seq);
 else await load(()=>meta,seq);
 if(resume&&rows[index].seq===seq)start();
}
function shapeMode(g){
 const protection=({drift:'安全漂移',separate:'安全分离',avoid:'主动避让'})[g.guard_mode];
 if(protection)return protection;
 if(g.capture_state==='lost'){
   const waiting=({budget:'预算受限',phase:'等待相位',minimum_pulse:'等待修正',natural:'自然回归'})[g.recovery_reason];
   return waiting||(['approach','track'].includes(g.guard_mode)?'分步恢复':'失形待修正');
 }
 if(g.capture_state==='confirming')return '整轨确认中';
 if(g.capture_state==='locked')return '已重新捕获';
 return ({hold:g.correction?'维形修正':'保持',advance:'提前修正',recover:'恢复受限'})[g.guard_mode]||(g.correction?'预测修正':'滑行');
}
function captureReplay(run){
 const h=run.recapture,box=$('captureReplay');
 box.hidden=!h;
 if(!h)return;
 const hasLoss=h.first_loss_s!=null;
 const state=!hasLoss?'未失形':h.locked?'已重新捕获':h.open_loss_s!=null?'仍失形':'确认未满一轨';
 $('captureTitle').textContent='归档末帧 · '+state;
 const details=$('captureSummary');
 details.replaceChildren();
 if(hasLoss){
   addPair(details,'失形 / 捕获',h.loss_count+' / '+h.capture_count+' 次');
   addPair(details,'最长连续失形',h.longest_loss_s.toLocaleString()+' s');
 }
 const metrics=run.geometry_result;
 if(metrics){
   addPair(details,'全程合格率',metrics.qualified_pct.toFixed(4)+'%');
   addPair(details,'帧间最小星距',metrics.min_swept_m.toFixed(2)+' m');
   // When the prefix is entirely good, all missed samples belong to the
   // focus interval. Otherwise do not infer a window rate from a total.
   const cut=run.focus_start_s;
   if(cut&&!run.stop_reason&&(!hasLoss||h.first_loss_s>cut)){
     const count=run.frame_count-1-cut/run.config.step_s;
     const missed=run.frame_count-Math.round(metrics.qualified_pct/100*run.frame_count);
     addPair(details,'第 52～63 天合格率',(100*(count-missed)/count).toFixed(4)+'%');
   }
   addPair(details,'累计耗油（g）',metrics.fuel_g.map((v,i)=>(i+1)+' 号 '+v.toFixed(3)));
 }
 const select=$('captureJump');
 $('captureNav').hidden=!hasLoss;
 select.replaceChildren(new Option('选择恢复事件',''));
 function mark(label,time){
   if(time!=null)select.add(new Option(label+' · '+time+' s',time/run.config.step_s));
 }
 mark('首次失形',h.first_loss_s);
 mark('首次回到容差内',h.first_return_s);
 if(h.first_confirmed_s!=null){
   mark('首次持续合格起点',h.first_confirmed_s-h.confirm_window_s);
   mark('首次确认捕获',h.first_confirmed_s);
   if(h.last_confirmed_s!==h.first_confirmed_s){
     mark('末次持续合格起点',h.last_confirmed_s-h.confirm_window_s);
     mark('末次确认捕获',h.last_confirmed_s);
   }
 }
 mark('归档末帧',(run.frame_count-1)*run.config.step_s);
}
$('captureJump').onchange=async e=>{
 const value=e.target.value;
 if(!value)return;
 e.target.value='';
 await jumpFrame(+value);
 if(rows[index]?.seq===+value)history.replaceState(null,'','#'+meta.id+'@'+value);
};
$('agentJump').onchange=e=>{if(e.target.value!=='')jumpFrame(+e.target.value)};
$('segment').onchange=e=>jumpFrame(+e.target.value);
let readController;
$('skipArchive').onclick=()=>{readController?.abort();$('skipArchive').disabled=true;note('正在停止读取…')};
async function load(get,target=null){
 readController=new AbortController();
 pause();
 $('fleetOpen').disabled=$('create').disabled=$('history').disabled=true;
 $('console').inert=true;
 note('正在准备编队轨道与遥测…');
 try{
   const run=await get(),frames=[];
   if(!run){note('暂无仿真归档');return}
   const sameRun=meta?.id===run.id;
   const leavingFleet=meta?.config?.scenario==='fleet' && run.config.scenario!=='fleet';
   const total=run.frame_count,step=run.config.step_s;
   // Share the raw frame number, independent of page size and replay speed.
   const pointer=archivePointer();
   const linked=target==null&&run.config.safety_first&&pointer.id===run.id&&Number.isInteger(pointer.seq)&&pointer.seq<total;
   if(linked)target=pointer.seq;
   target??=run.focus_start_s?Math.min(total-1,run.focus_start_s/step+1):0;
   const longTriangle=run.config.scenario==='triangle'&&total>18001;
   const longFleet=run.config.scenario==='fleet'&&total>18001;
   const paged=total>48001||longTriangle||longFleet;
   const pageSize=longFleet?Math.floor(43200/step):longTriangle?10800:segmentSize;
   const spans=[0];
   const brakeIndex=run.config.burns?.findIndex(b=>b.kind==='brake')??-1;
   const timingIndex=paged&&!longTriangle&&!longFleet?await reconfigEvents(run):null;
   const coast=timingIndex?.coast;
   if(coast){
       const period=2*Math.PI*Math.sqrt(run.config.chief.classic_m_rad[0]**3/run.earth_mu_m3_s2)/step;
       for(let j=0;coast.seq+Math.ceil(j*period)<total-1;j++)spans.push(coast.seq+Math.ceil(j*period));
   }
   const orbital=spans.length>1;
   if(paged&&!orbital)for(let i=pageSize;i<total-1;i+=pageSize)spans.push(i);
   const offset=spans.findLast(s=>s<=target);
   const count=(spans.find(s=>s>target)??total)-offset;
   while(frames.length<count){
     if(count>1000){
       const progress=$('archiveLoad').querySelector('progress');
       progress.max=count;progress.value=frames.length;
       $('archiveLoad').hidden=false;
       note('读取归档 · '+frames.length.toLocaleString()+' / '+count.toLocaleString()+' 帧');
     }
   const batch=await api('/'+run.id+'/telemetry?offset='+(offset+frames.length)+'&limit='+Math.min(1000,count-frames.length),undefined,readController.signal);
     readController.signal.throwIfAborted();
     if(!batch.frames.length||batch.frame_count!==total)throw Error('归档不完整');
     for(const f of batch.frames){
       if(f.seq!==offset+frames.length||f.time_ns!==f.seq*Math.round(step*1e9)||(run.members??roles).some(r=>f[r].time_ns!==f.time_ns))throw Error('归档时钟不一致');
       frames.push(f);
     }
   }
   if(frames.length!==count)throw Error('归档长度异常');
   const segment=$('segment');
   segment.hidden=!paged;
   segment.replaceChildren();
   if(paged){
     spans.forEach((s,j)=>{
       const title=orbital?(j?'保持第 '+j+' 圈'+(!spans[j+1]&&total-s<spans[2]-spans[1]-1?'（部分）':''):'编队重构'):'时段 '+(j+1);
       const scale=longTriangle||longFleet?step:1;
       segment.add(new Option(title+' · '+s*scale+'–'+((spans[j+1]??total)-1)*scale+' s',s));
     });
     segment.value=String(offset);
   }
   meta=run;rows=frames;
   const fleet=run.config.scenario==='fleet';
   $('fleetOpen').classList.toggle('primary',fleet);
   $('create').classList.toggle('primary',!fleet);
   document.querySelector('#console .legend').hidden=fleet;
   $('legacyPanel').hidden=fleet;$('fleetPanel').hidden=!fleet;
   if(fleet){
     $('paired').hidden=true;
     document.querySelector('h1').textContent='多星编队';
     $('fleetTabs').hidden=!run.config.switch;
     if(!sameRun)$('captureReplay').open=false;
     captureReplay(run);
     $('fleetPanel').scrollTop=0;
     $('fleetTabs').querySelector('[data-pane=power]').hidden=!run.config.switch?.wheel_power;
     fleetPane(sameRun?$('fleetPanel').dataset.pane:run.config.switch?'maneuver':'measure');
     $('legSelect').replaceChildren();
     if(run.config.switch)for(const row of rows){
       const s=row.relative.switch,n=s.stage||1;
       if(!$('legSelect').options[n-1])$('legSelect').options[n-1]=new Option('第 '+n+' 段 · '+switchNames[s.source||run.config.layout.kind]+' → '+switchNames[s.kind],s.start_s/run.config.step_s);
       if(s.capture_s!=null)$('legSelect').options[n-1].dataset.cap=s.capture_s/run.config.step_s;
     }
     for(const opt of $('legSelect').options)opt.hidden=!opt.text;
     $('legSelect').hidden=Array.from($('legSelect').options).filter(o=>o.text).length<2;
     $('peakWheel').hidden=true;
     $('busHistory').textContent='';
     if(run.config.switch?.wheel_power){
       const outages=run.members.flatMap((key,i)=>{
         const start=rows.find(r=>r[key].power.protected);
         return start?[(i+1)+' 号星 '+(start.seq*run.config.step_s)+' s 首次低电保护']:[];
       });
       for(const key of run.members){
         const first=rows.find(r=>r[key].wheels.speed_limited.some(Boolean));
         if(first)outages.push((run.members.indexOf(key)+1)+' 号星 '+first.seq*run.config.step_s+' s 首次限速');
       }
       let highest=0,at=0,axis,member;
       for(const row of rows)for(const [i,key] of run.members.entries()){
         const peaks=wheelPeaks(row[key].wheels);
         for(let k=0;k<3;k++)if(peaks[k]>highest){highest=peaks[k];at=row.seq;axis=k;member=i+1}
       }
       $('peakWheel').hidden=highest<.9*run.fleet_wheels.wheel_speed;
       $('peakWheel').textContent=member+' 号星 '+'XYZ'[axis]+' 轮峰值 '+highest.toFixed(2)+' / '+run.fleet_wheels.wheel_speed+' rad/s · 定位';
       $('peakWheel').onclick=()=>{$('fleetA').selectedIndex=member-1;$('fleetSignal').value='rw'+axis;plotPair();jumpFrame(at)};
       const lost=rows.find(r=>r.relative.switch.capture_s!=null&&r.relative.switch.phase!=='holding');
       if(lost)outages.push(lost.seq*run.config.step_s+' s 失去保持');
       $('busHistory').textContent=outages.length?'全程记录 · '+outages.join(' · '):'';
     }
     $('fleetSignal').querySelector('[value=pred]').hidden=!run.config.switch?.predictive;
     for(const opt of $('busPlots').querySelectorAll('[value^="jobs"]')){
       opt.hidden=opt.disabled=!['shared','local'].includes(run.config.switch?.jobs);
       if(opt.hidden&&$('fleetSignal').value===opt.value)$('fleetSignal').value='distance';
     }
     const radioPlot=$('fleetSignal').querySelector('[value=linkPower]');
     radioPlot.hidden=radioPlot.disabled=!run.config.switch?.link;
     if(radioPlot.hidden&&$('fleetSignal').value==='linkPower')$('fleetSignal').value='distance';
     const lossPlot=$('busPlots').querySelector('[value="loss"]');
     lossPlot.disabled=lossPlot.hidden=run.config.switch?.drive_w==null;
     const motorPlot=$('busPlots').querySelector('[value="motor"]');
     motorPlot.hidden=motorPlot.disabled=run.config.switch?.drive_w==null;
     if(motorPlot.hidden&&['motor','loss'].includes($('fleetSignal').value))$('fleetSignal').value='solar';
     $('busPlots').hidden=$('busPlots').disabled=!run.config.switch?.wheel_power;
     for(const id of ['att','shots'])$('fleetSignal').querySelector('[value='+id+']').hidden=!run.config.switch||(id==='shots'?!run.config.switch.pulsed:rows[0][run.members[1]].attitude_deg==null);
     for(const id of ['goal','gap'])$('fleetSignal').querySelector('[value='+id+']').hidden=!run.config.switch;
     $('controlStats').hidden=rows[0].relative.max_error_m==null;
     $('agentReplay').hidden=!run.config.mappo;
     if(run.config.mappo){
       const radio=run.config.agent_link;
       if(!sameRun){
         $('linkMode').value=radio?(radio.direct?'direct':radio.autonomous?'autonomous':radio.local?'local':'central'):'ideal';
         if(radio){
           $('linkLoss').value=radio.loss_pct;
           $('linkDelay').value=5*radio.delay_steps;
           $('linkOutage').value=radio.outage_s;
         }
       }
       const actions=rows.filter((f,i)=>{
         const t=f.relative.geometry.timing,prev=rows[i-1]?.relative.geometry.timing;
         const now=f.time_ns/1e9,reset=now-now%86400+43200+(radio?.outage_s||0);
         if(radio?.outage_s&&prev&&Math.max(...prev.rx_s)<reset&&Math.max(...t.rx_s)>=reset)return true;
         return t.local_action||t.fallback||(radio&&(t.link_off!==prev?.link_off&&t.link_off||prev?.link_off&&!t.link_off||prev?.stale&&!t.stale));
       });
       const jump=$('agentJump');
       jump.replaceChildren(new Option('选择决策或通信事件',''));
       for(const frame of actions){
         const t=frame.relative.geometry.timing;
         const time=frame.time_ns/1e9,reset=time-time%86400+43200+(radio?.outage_s||0);
         const label=t.link_off?'通信中断':t.stale?(Math.max(...t.rx_s)>=reset?'部分测距已恢复':'等待新测距'):t.version===6?(t.fallback?'监督接管':t.burn?'自主点火':'自主滑行'):!t.local_action?'测距恢复':!t.burn?'滑行':t.accepted?'采纳分配':'原计划';
         jump.add(new Option((frame.time_ns/1e9)+' s · '+label+(t.fallback?' · 接管':''),frame.seq));
       }
       jump.disabled=!actions.length;
       $('agentCount').textContent=actions.length?'本段 '+actions.length+' 项':'本段无决策';
       $('agentUsage').textContent=run.mappo_policy.decisions+' 次联合决策 · '+(run.config.mappo!=='eval'?run.mappo_policy.updates+' 次更新':'冻结评估')+'（全程）';
       if(radio)$('agentUsage').textContent+=' · 延迟 '+radio.delay_steps*5+' s · 丢帧率 '+radio.loss_pct+'% · 每日中断 '+radio.outage_s+' s';
       if(!sameRun)$('agentId').value=run.config.mappo==='eval'?run.config.mappo_source:run.id;
       $('agentPhase').value=run.mappo_policy.decisions?'eval':'train';
       $('agentNote').textContent=!run.mappo_policy.decisions?'本次未触发修正':run.config.natural_case+' 组 · '+run.mappo_policy.decisions+' 次联合决策 · '+(run.config.mappo!=='eval'?run.mappo_policy.updates+' 次更新，已填入训练归档编号':'模型已冻结');
     }
     if(run.config.lifetime_model){
       $('lifeModel').value=run.config.lifetime_model;
       $('fitStatus').textContent='已载入 '+run.config.natural_case+' 组归档模型 · 训练种子 '+run.lifetime_policy.seeds.join('、');
     }
     $('naturalPlots').disabled=$('naturalPlots').hidden=!run.config.natural_case;
     const geometric=!!rows[0].relative.geometry;
     const scoreOption=$('fleetSignal').querySelector('[value=timingScore]');
     scoreOption.hidden=scoreOption.disabled=!rows[0].relative.geometry?.timing;
     $('errorTitle').textContent=geometric?'最大边长偏差':'构型最大误差';
     for(const key of ['shape','qualified','ignitions','consumed','dailyFuel']){
       const opt=$('fleetSignal').querySelector('[value='+key+']');
       opt.hidden=opt.disabled=!geometric;
     }
     if(!sameRun||!run.config.natural_case)$('fleetSignal').value=geometric?'shape':run.config.maintain?'error':'distance';
     const keepPair=sameRun&&run.config.natural_case?[$('fleetA').selectedIndex,$('fleetB').selectedIndex]:null;
     const names=run.config.satellites.map(s=>s.name);
     for(const id of ['fleetA','fleetB'])$(id).replaceChildren(...run.members.map((m,i)=>new Option(names[i],m)));
     $('fleetB').selectedIndex=run.config.maintain?0:1;
     $('fleetA').selectedIndex=run.config.maintain?1:0;
     if(keepPair)[$('fleetA').selectedIndex,$('fleetB').selectedIndex]=keepPair;
     history.replaceState(null,'','#'+run.id+(linked?'@'+target:''));
     $('summary').textContent=summary(run.config,run);
     $('cursor').max=count-1;$('end').textContent='共 '+run.config.duration_s+' s';
     $('console').hidden=false;
     scene?.load(rows,run.earth_radius_m,run.members,names,run.config.layout?.kind);
     const view=run.config.layout&&run.config.layout.kind!=='walker'?'chief':'earth';
     guide(view);scene?.view(view);
     index=target-offset;plotPair();note(scene?'':'三维显示不可用');return;
   }
   for(const key of ['stress','degrade','retry','extended','trio']) $('study').querySelector('[value='+key+']').disabled=!run.config.hold?.hard;
   if(!run.config.hold?.hard&&$('study').selectedOptions[0].disabled)$('study').value='paired';
   $('paired').hidden=!(run.config.hold?.scatter&&run.config.hold.navigation);
   const triangle=run.config.scenario==='triangle';
   document.querySelector('h1').textContent=triangle?'三星编队':'双星编队';
   $('triStatus').hidden=$('lastDeputy').hidden=!triangle;
   $('firstDeputy').textContent=triangle?'从星 1':'从星';
   if(!longTriangle||!sameRun)$('baseline').selectedIndex=$('member').selectedIndex=0;
   for(const b of $('quantity').children)b.hidden=b.dataset.key==='triPower'?!(triangle&&frames[0].chief.power):b.dataset.key==='triHeat'?!(triangle&&frames[0].third.wheels?.wheel_c):b.dataset.key==='triRW'?!(triangle&&run.wheel_config):b.dataset.key==='jets'?!(triangle&&(run.config.j2||['events','jets'].includes(run.config.drive))):triangle?!['fleet','r','e','v'].includes(b.dataset.key):b.dataset.key==='fleet'?true:b.dataset.key==='t'?!frames[0].relative.error_v_rtn_m_s:b.dataset.key==='b'?run.config.scenario!=='reconfig':['m','n'].includes(b.dataset.key)?run.config.scenario!=='mean':b.dataset.key==='a'?!['basic','pointing'].includes(run.config.scenario):b.dataset.key==='p'?!(frames[0].chief.power&&frames[0].deputy.power):b.dataset.key==='w'?!frames[0].deputy.wheels:b.dataset.key==='j'?!frames[0].relative.jets_n:['e','c'].includes(b.dataset.key)&&!frames[0].relative.error_rtn_m;
   $('attSignal').value='rate';
   $('which').value='deputy';
 $('which').options[1].disabled=run.config.scenario==='pointing';
 const recon=run.config.scenario==='reconfig';
 $('quantity').querySelector('[data-key=c]').textContent=recon?'推进':'保持';
 $('burnBar').hidden=!recon;
 holdStart=-1;
 $('trackWindow').options.length=2;
 $('trackWindow').value='all';
 if(recon&&run.config.terminal){
   const brake=run.config.burns.findIndex(b=>b.kind==='brake');
   const last=brake<0?-1:rows.findLastIndex(f=>f.relative.maneuver.number===brake+1&&f.relative.thrust_n>0);
   if(last>=0)holdStart=rows.findIndex((f,i)=>i>last&&f.relative.maneuver.stage==='coast');
   if(offset&&brake>=0&&run.config.burns[brake].center_s<offset)holdStart=0;
   $('trackWindow').options[0].textContent=paged?'本段全部':'末端全过程';
   $('trackWindow').options[1].disabled=holdStart<0;
   $('trackWindow').hidden=paged;
   $('holdStats').textContent='';

 }
 if(recon){
   const jump=$('burnJump');
   jump.replaceChildren(new Option('跳至点火帧',''));
   for(const [i,b] of run.config.burns.entries()){
     const f=paged?timingIndex.events[i]:rows.find(x=>x.relative.maneuver.number===i+1&&x.relative.valves.some(v=>v.ignition_s!=null));
     const ignition=f?.relative.valves.find(v=>v.ignition_s!=null)?.ignition_s;
     if(b.kind==='intercept'&&brakeIndex>=0&&i>brakeIndex)
       jump.add(new Option('自动修正触发 · '+b.planned_at_s+' s',b.planned_at_s/run.config.step_s));
     jump.add(new Option((b.kind==='intercept'?'位置修正':b.kind==='brake'?'速度匹配':'第 '+(i+1)+' 次')+' · '+(f?ignition.toFixed(3)+' s':'未点火'),f?f.seq:Math.round(b.center_s)));
   }
   jump.onchange=()=>{if(jump.value){jumpFrame(+jump.value);jump.value=''}};
 }
 if(!sameRun)kind=triangle?'e':recon?'b':run.config.scenario==='mean'?'m':run.config.scenario?'a':run.config.hold?.enabled?'c':'r';
 tabs('quantity','key',kind);
   history.replaceState(null,'','#'+run.id);
   $('summary').textContent=summary(run.config,run);
   $('cursor').max=count-1;
   $('end').textContent='共 '+run.config.duration_s+' s';
   $('console').hidden=false;
   scene?.load(rows,run.earth_radius_m);
   // A constellation can force the chief/earth view. Start the smaller formation in its own frame.
   if(leavingFleet){guide('pair');scene?.view('pair')}
   buildCharts();seek(target-offset);
   note(scene?'':'当前设备未启用 WebGL，三维画面不可用。');
 }catch(e){note(e.name==='AbortError'?'已停止读取':e.message)}
 finally{$('archiveLoad').hidden=true;$('skipArchive').disabled=false;$('console').inert=false;$('fleetOpen').disabled=$('create').disabled=$('history').disabled=false}
}
function filterRuns(){
 const words=$('runQuery').value.trim().toLowerCase().split(/\s+/);
 const buttons=$('runs').querySelectorAll('button');
 let count=0;
 for(const btn of buttons){
   const key=(btn.textContent+' '+btn.dataset.id).toLowerCase();
   btn.hidden=!words.every(word=>key.includes(word));
   if(!btn.hidden)count++;
 }
 $('runCount').textContent=count+' / '+buttons.length;
 $('noMatch').hidden=!buttons.length||count>0;
}
$('runQuery').oninput=filterRuns;
async function list(){
 $('more').disabled=true;
 try{
   const runs=await api('?offset='+historyOffset+'&limit=20');
   if(!historyOffset&&!runs.length)$('runs').textContent='暂无归档';
   for(const run of runs){
     const item=document.createElement('button'),small=document.createElement('small');
     item.textContent=summary(run.config,run);
     if(run.id===meta?.id)item.setAttribute('aria-current','true');
     small.textContent=new Date(run.created).toLocaleString('zh-CN',{hour12:false})+(run.config.natural_case?'':' · '+run.config.duration_s+' s')+' · '+run.id.slice(0,8);
     item.append(small);item.dataset.id=run.id;
     item.onclick=()=>{$('archives').close();load(()=>api('/'+run.id))};
     $('runs').append(item);
   }
   filterRuns();historyOffset+=runs.length;$('more').hidden=runs.length<20;
 }catch(e){$('archives').close();note(e.message)}
 finally{$('more').disabled=false}
}
$('history').onclick=()=>{
 pause();historyOffset=0;$('runQuery').value='';$('runs').replaceChildren();filterRuns();$('archives').showModal();list();
};
$('more').onclick=list;

$('attSignal').onchange=$('which').onchange=$('craft').onchange=$('wheelView').onchange=$('wheel').onchange=()=>{buildCharts();seek(index)};
// Keep original sample indices and both extrema of each bin, including one-frame thrust.
function chartPath(series,x,y){
 const step=series.length>48001&&!series.includes(null)?Math.ceil(series.length/2000):1;
 const points=[];
 function append(i){
   if(series[i]!==null)points.push((i&&series[i-1]!==null?'L':'M')+x(i).toFixed(4)+' '+y(series[i]).toFixed(4));
 }
 for(let i=0;i<series.length;i+=step){
   append(i);
   if(step===1)continue;
   const end=Math.min(i+step,series.length)-1;
   let lo=i,hi=i;
   for(let j=i+1;j<=end;j++){
     if(series[j]<series[lo])lo=j;
     if(series[j]>series[hi])hi=j;
   }
   for(const j of [Math.min(lo,hi),Math.max(lo,hi)])if(j>i&&j<end)append(j);
   if(end>i)append(end);
 }
 return points.join('');
}
function edge(f){return f.relative.edges?.[$('baseline').value]??f.relative}
$('triAxis').onchange=$('baseline').onchange=$('member').onchange=()=>{buildCharts();seek(index)};
function buildCharts(){
 const fleet=kind==='fleet';
 const triPower=kind==='triPower',triHeat=kind==='triHeat';
 const triRW=kind==='triRW',axisIndex=$('triAxis').selectedIndex;
 $('triAxisRow').hidden=!(triRW||triHeat);$('triRWState').hidden=!triRW;$('triEnergy').hidden=!(triHeat||triPower);
 const propulsion=kind==='jets'||triRW||triHeat;
 $('memberSelect').hidden=!fleet&&!propulsion&&!triPower;
 $('member').options[0].disabled=propulsion;
 if(propulsion&&!$('member').selectedIndex)$('member').selectedIndex=1;
 function meanValue(r,i){
   const [a,p,q,u,v,l]=r.mean_error_m_pq_deg;
   return (kind==='m'?[a,l,r.error_m]:[Math.hypot(p,q),Math.hypot(u,v),r.thrust_n])[i];
 }
 const terminal=kind==='t',maneuver=kind==='b';
 $('trackBar').hidden=!terminal||holdStart<0;
 const track=$('trackWindow'),held=terminal&&holdStart>=0&&track.value!=='all';
 const first=held?holdStart:terminal?Math.max(0,rows.findLastIndex(f=>f.relative.maneuver.number===3)):0;
 const windowRows=terminal?rows.slice(first):rows;
 if(held||terminal&&holdStart>=0){
   const sample=rows.slice(holdStart);
   const peak=sample.reduce((v,f)=>Math.max(v,f.relative.error_m),0);
   const outside=sample.filter(f=>f.relative.error_m>=1).length;
   $('holdStats').textContent=(rows[0].seq?'本段峰值 ':'保持段峰值 ')+(peak<.01?(peak*1000).toFixed(3)+' mm':peak.toFixed(6)+' m')+' · '+(outside?'≥ 1 m 共 '+outside+' 帧':'段内均小于 1 m');
 }

 const oe=kind==='m'||kind==='n';
 const att=kind==='a',subject=$('which').value,point=meta.config.scenario==='pointing';
 $('whichBar').hidden=!att||point;
 const ratePlot=att&&rows[0][subject].rate_error_deg_s!=null;
 $('signalBar').hidden=$('settling').hidden=!ratePlot;
 const signal=ratePlot?$('attSignal').value:'command';
 function attitudeSeries(s,i){
   if(i===0)return s.pointing_deg;
   if(i===2)return Math.hypot(...s.applied_nm);
   if(signal==='rate')return Math.hypot(...s.omega_bn_b_rad_s)*180/Math.PI;
   if(signal==='error')return s.rate_error_deg_s;
   return Math.hypot(...(signal==='request'?s.raw_command_nm:s.command_nm));
 }
 if(ratePlot){
   let i=rows.length;
   while(i>0){
     const s=rows[i-1][subject];
     if(s.pointing_deg>1||s.rate_error_deg_s>0.01)break;
     i--;
   }
   const stable=i<rows.length&&rows.at(-1).time_ns-rows[i].time_ns>=30e9;
   $('settling').textContent=stable?'稳定收敛时刻 '+(rows[i].time_ns/1e9).toFixed(1)+' s':'本次未稳定收敛';
   helpText.settling='指向误差 ≤ 1°，'+(point?'视线横向':'本体')+'角速度误差 ≤ 0.01°/s。两项持续满足到结束且不少于 30 秒，取该段起始时刻。';
 }
 const bus=kind==='p',craft=$('craft').value;
 $('supplyBar').hidden=!bus;
 const wheels=kind==='w',wi=$('wheel').selectedIndex;
 $('wheelbar').hidden=!wheels;
 const extra=rows[0].deputy.wheels?.power_w;
 $('wheelView').hidden=!extra;
 const hasThermal=!!rows[0].deputy.wheels?.wheel_c;
 for(const opt of $('wheelView').options)opt.hidden=!hasThermal&&['battery','thermal'].includes(opt.value);
 if($('wheelView').selectedOptions[0].hidden)$('wheelView').value='state';
 const view=extra?$('wheelView').value:'state',power=view==='power',mag=view==='mag';
 const battery=view==='battery',thermal=view==='thermal';
 $('wheel').hidden=mag||battery;
 const names=battery?['姿控总功耗','磁力矩器功耗','蓄电池荷电状态']:thermal?['轮体温度','轮体发热功率','安装板温度']:power?['摩擦力矩','估算功耗','累计耗电']:mag?['最大动量占用','磁矩','卸载力矩']:['相对轮速','控制力矩','轮角动量'];
 function wheelValues(f){
   const w=f.deputy.wheels;
   if(battery)return [w.load_w,w.coil_w,w.soc*100];
   if(thermal)return [w.wheel_c[wi],w.heat_w[wi],w.plate_c];
   if(power)return [w.friction_nm[wi],w.power_w[wi],w.energy_wh[wi]];
   if(mag)return [100*Math.max(...w.speed_rad_s.map(Math.abs))/meta.config.hold.wheel_speed,Math.hypot(...w.dipole_am2),Math.hypot(...w.magnetic_nm)*1e6];
   return [w.speed_rad_s[wi],f.relative.actuator_nm[wi],w.momentum_nms[wi]];
 }
 const control=kind==='c',joint=kind==='j',fixed=meta.config.hold?.layout==='fixed';
 const pulsed=meta.config.hold?.pulsed;
 const jointNames=fixed?['指向误差',pulsed?'1 号平均推力':'1 号推力器',pulsed?'2 号平均推力':'2 号推力器']:['指向误差','全向推力','累计耗油'];
 const key={r:'r_rtn_m',v:'v_rtn_m_s',e:'error_rtn_m'}[kind];
 helpText.hint=triPower?'发电为当前帧，负载为上一积分步平均值。':triHeat?'磁力矩器功耗为整组线圈功耗。':triRW?'力矩取轮对星体的步均反力矩，摩擦损耗为步均功率。':propulsion?'相对本星 RTN 的姿态误差 · 合推力按上一积分步的冲量折算，耗油按各喷口分别累计。':fleet?'各星独立原始帧 · 控制推力为上一积分步施加的惯性系合力。':terminal&&rows[0].seq?'按初始半长轴对应的名义周期分圈。':held?'从速度匹配后首次恢复惯性指向开始，包含之后所有修正。':terminal?'从第三次关机开始。速度误差已扣除目标相对运动和 RTN 坐标系转动。':maneuver?'按当前参考姿态计算。推进页查看同一时刻的 RTN 位置误差、推力与耗油。':oe?'从星减主星，扣除目标差。P、Q 为平均赤道根数的偏心率与倾角分量，无量纲。':att?(point?'主星未控。误差为从星指定轴与主星视线的夹角。':'误差为相对惯性参考的最短旋转角。')+'力矩显示矢量模，实际值对应刚结束的动力学步。':bus?'地影与保护为当前状态，负载和充放电为上一周期平均值。':wheels?(battery?(rows[0].deputy.power?'功耗仅含姿控，电量为从星整机值。':'仅统计姿控负载，不含发电。'):thermal?'三台轮通过共用安装板散热。':mag?'卸载量对应上一控制周期。':power?'功耗含待机功率，制动不回收。':'控制力矩含摩擦反作用。'):joint?'指向误差为步末本体 +X 与本步需求方向的夹角。'+(fixed?'':'理想全向无需调姿。'):control?'推力为上一积分步实际施力。':kind==='e'?'误差为实际位置减目标位置。':meta.config.scenario==='triangle'?'按所选基线方向计算，分量均投影到主星 RTN 坐标系。':'R 为径向，T 为沿轨方向，N 为轨道面法向。';
 $('charts').replaceChildren();
 chartList=(triPower?['太阳阵发电','总负载','荷电状态']:triHeat?['单轮功耗','磁力矩器功耗','轮体温度']:triRW?['轮速','实际力矩','摩擦损耗']:propulsion?['姿态指向误差','步均合推力','累计耗油']:fleet?['地心距离','惯性速度','控制推力']:terminal?['RTN 位置误差','相对速度误差','实际合推力']:maneuver?['姿态误差','推力轴偏差','实际控制力矩']:oe?(kind==='m'?['平均半长轴误差','平均经度误差','RTN 位置误差']:['偏心率分量差模','倾角分量差模','实际推力']):att?[point?'视线指向误差':'姿态误差',ratePlot?$('attSignal').selectedOptions[0].textContent:'指令力矩','实际控制力矩']:bus?['太阳阵发电','总负载','荷电状态']:wheels?names:joint?jointNames:control?['位置误差',pulsed?'步均推力':'实际推力','累计耗油']:['R 径向','T 沿轨','N 法向']).map((name,axis)=>{
   const series=windowRows.map(f=>triPower?((p)=>[p.solar_w,p.load_w,100*p.soc][axis])(f[$('member').value].power):triHeat?((w)=>[w.power_w[axisIndex],w.coil_w,w.wheel_c[axisIndex]][axis])(f[$('member').value].wheels):triRW?((w)=>[w.speed_rad_s[axisIndex],w.actual_nm?.[axisIndex]??0,(w.loss_j?.[axisIndex]??0)/2][axis])(f[$('member').value].wheels):propulsion?((s)=>[s.pointing_deg,Math.hypot(...s.force_n),s.fuel_used_kg][axis])(f[$('member').value]):fleet?Math.hypot(...f[$('member').value][['r_n_m','v_n_m_s','force_n'][axis]]):terminal?[f.relative.error_m,f.relative.speed_error_m_s,f.relative.thrust_n][axis]:maneuver?[f.relative.maneuver.error_deg,f.relative.pointing_deg,Math.hypot(...f.relative.actuator_nm)][axis]:oe?meanValue(f.relative,axis):att?attitudeSeries(f[subject],axis):bus?[f[craft].power.solar_w,f[craft].power.load_w,100*f[craft].power.soc][axis]:wheels?wheelValues(f)[axis]:joint?(axis===0?f.relative.pointing_deg:fixed?f.relative.jets_n[axis-1]:axis===1?f.relative.thrust_n:f.relative.fuel_used_kg):control?f.relative[['error_m','thrust_n','fuel_used_kg'][axis]]:edge(f)[key][axis]);
   const km=kind==='r'&&series.some(v=>Math.abs(v)>=1000);
   const unit=triPower?['W','W','%'][axis]:triHeat?['W','W','°C'][axis]:triRW?['rad/s','N·m','W'][axis]:propulsion?['°','N','kg'][axis]:fleet?['m','m/s','N'][axis]:terminal?['m','m/s','N'][axis]:maneuver?(axis===2?'N·m':'°'):oe?(kind==='m'?['m','°','m']:['','','N'])[axis]:att?(axis===0?'°':axis===1&&['rate','error'].includes(signal)?'°/s':'N·m'):bus?['W','W','%'][axis]:wheels?(battery?['W','W','%']:thermal?['°C','W','°C']:power?['N·m','W','Wh']:mag?['%','A·m²','μN·m']:['rad/s','N·m','N·m·s'])[axis]:joint?['°','N',fixed?'N':'kg'][axis]:control?['m','N','kg'][axis]:km?'km':kind==='v'?'m/s':'m';
   const format=x=>{
     if(x===null)return '—';
     const fine=propulsion||fleet||terminal||maneuver||(kind==='e'&&meta.config.scenario==='reconfig');
     if(fine&&x&&Math.abs(x)<(terminal&&axis===1?1e-4:1e-6))return x.toExponential(3)+' '+unit;
     if(oe&&kind==='n'&&axis<2)return x===0?'0':x.toExponential(4);
     const v=(x/(km?1000:1)).toFixed(fine||oe||att||km||bus||wheels||joint||control||kind==='v'?6:3);
     return (Number(v)===0?'0':v)+' '+unit;
   };
   const valid=series.filter(x=>x!==null);
   let low=valid[0]??0,high=low;
   for(const v of valid){low=Math.min(low,v);high=Math.max(high,v)}
   // Keep round-off from looking like oscillation on a constant orbit.
   const mid=(high+low)/2,span=Math.max(high-low,oe?1e-12:kind==='r' ? .01 : .00001);
   const x=i=>5+390*i/(series.length-1),y=v=>48-76*(v-mid)/span;
   const node=document.createElement('section');
   node.className='chart';node.style.setProperty('--color',['#84e6d0','#ffc87b','#99bcff'][axis]);
   const path=chartPath(series,x,y);
   node.innerHTML='<div class="bar"><b>'+name+'</b><output></output></div>'+
     '<svg viewBox="0 0 400 96" preserveAspectRatio="none" aria-label="'+name+(bus||control||joint||wheels||att||oe||maneuver||terminal?'':kind==='e'?'误差':kind==='r'?'相对位置':'相对速度')+'曲线">'+
     '<path class="grid" d="M5 10H395M5 48H395M5 86H395"/><path d="'+path+'"/>'+
     '<line class="mark" y1="3" y2="93"/><circle r="4"/></svg>'+
     '<div class="axis bar"><span>'+windowRows[0].time_ns/1e9+' s</span><span>'+(high-low<(oe?1e-13:kind==='r' ? .001 : .000001)?'近似恒定':format(low)+' ～ '+format(high))+'</span><span>'+windowRows.at(-1).time_ns/1e9+' s</span></div>';
   const svg=node.querySelector('svg'),marker=svg.querySelector('circle'),line=svg.querySelector('line');
   svg.onclick=e=>{
     pause();seek(first+chartSample(e,series.length,5/400));
   };
   $('charts').append(node);
   return seq=>{
     const i=seq-first;
     line.style.display=i<0?'none':'';
     if(i<0){
       marker.style.display='none';node.querySelector('output').textContent=held?'尚未进入保持段':'尚未进入末端';
       node.dataset.seq=rows[seq].seq;node.dataset.value='';return;
     }
     node.querySelector('output').textContent=format(series[i]);
     marker.style.display=series[i]===null?'none':'';
     marker.setAttribute('cx',x(i));marker.setAttribute('cy',y(series[i]));
     line.setAttribute('x1',x(i));line.setAttribute('x2',x(i));
     node.dataset.seq=rows[seq].seq;node.dataset.value=series[i];
   };
 });
}
$('trackWindow').onchange=()=>{
 pause();buildCharts();
 seek(Math.max(index,$('trackWindow').value==='hold'?holdStart:rows.findLastIndex(f=>f.relative.maneuver.number===3)));
};
for(const b of $('quantity').children)b.onclick=()=>{
 kind=b.dataset.key;tabs('quantity','key',kind);buildCharts();
 if(kind==='t'){pause();seek(Math.max(index,$('trackWindow').value==='hold'?holdStart:rows.findLastIndex(f=>f.relative.maneuver.number===3)))}
 else seek(index);
};
function seek(i){
 index=Math.max(0,Math.min(rows.length-1,i));
 const f=rows[index],rel=f.relative;
 if(rel.maneuver){
   const m=rel.maneuver,b=meta.config.burns[m.number-1];
   const stage={slew:'调姿中',aligned:'已对准',blocked:'未获点火许可',burn:'点火中',restore:'恢复惯性姿态',coast:'惯性指向'};
   const name=b?.kind==='intercept'?'位置修正':b?.kind==='brake'?'速度匹配':b?'第 '+m.number+' 次':'';
   const holding=holdStart>=0&&index>=holdStart&&!b&&m.stage==='coast'&&rel.error_m<1&&rel.speed_error_m_s<.001;
   $('burnStatus').textContent=holding?'编队保持':(name?name+' · ':'')+stage[m.stage];
   const residual=rel.error_m<.01?(rel.error_m*1000).toFixed(3)+' mm':rel.error_m.toFixed(3)+' m';
   $('burnInfo').textContent=b?'计划中心 '+b.center_s.toFixed(3)+' s · 每台计划 '+b.width_s.toFixed(3)+' s · 本步平均推力 '+rel.thrust_n.toFixed(4)+' N':'当前 RTN 位置误差 '+residual;
   const check=rel.hold_check;
   if(check&&check.action!=='coast'){
     const action={intercept:'触发位置修正',brake:'计算速度匹配',below_minimum:'低于最小脉宽，暂不点火',insufficient_fuel:'推进剂不足'};
     $('burnStatus').textContent=action[check.action];
     const forecast=check.distance_m?' · 检查点最大误差 '+Math.max(...check.distance_m).toFixed(4)+' m':'';
     $('burnInfo').textContent='位置误差 '+residual+forecast+' · 所需脉宽 '+(check.requested_width_s*1000).toFixed(2)+' ms · 最小 '+(meta.config.hold.min_pulse_s*1000).toFixed(0)+' ms';
   }
 }
 $('time').textContent=f.time_ns/1e9+' s';
 $('seq').textContent='原始帧 #'+f.seq;
 if(meta.config.satellites){
   $('cursor').value=index;$('prev').disabled=!f.seq;$('next').disabled=f.seq===meta.frame_count-1;
   return fleetSeek(f);
 }
 const selected=edge(f);
 const craftState=f[$('member').value];
 if(kind==='triPower'||kind==='triHeat'){
   const p=craftState.power,w=craftState.wheels;
   $('triEnergy').textContent=(p.shadow?'地影':'日照')+' · '+p.remaining_wh.toFixed(3)+' Wh'+(p.deferred?' · 业务暂停':p.protected?' · 低电保护':'')+(p.scheduled_loss_s==null?'':' · 调度暂停 '+p.scheduled_loss_s+' s · 保护停机 '+p.protection_loss_s+' s')+(w?' · 线圈累计 '+w.coil_wh.toFixed(3)+' Wh':'');
 }
 if(kind==='triRW'){
   const w=craftState.wheels,k=$('triAxis').selectedIndex;
   const plan=craftState.unload_plan;
   $('triRWState').textContent='动量 '+w.momentum_nms[k].toFixed(5)+' N·m·s · '+(w.saturated[k]?'饱和':w.speed_limited[k]?'轮速限幅':'未限幅')+' · '+(w.unloading?'磁卸载中':'未卸载')+(plan?' · 磁矩比例上限 '+Math.round(plan.budget*100)+'%':'');
 }
 $('triRipple').hidden=kind!=='jets'||!craftState?.samples;
 if(!$('triRipple').hidden){
   const firing=craftState.jets.flatMap((j,i)=>j.impulse_ns>0?[['+X','+Y','+Z','−X','−Y','−Z'][i]+' '+j.impulse_ns.toFixed(5)+' N·s']:[]);
   $('triRipple').textContent='步内角速度微扰 '+(craftState.rate_ripple_rad_s*1e6).toFixed(2)+' μrad/s · '+(firing.join(' / ')||'无推力');
 }
 if(rel.edges){
   $('triMax').textContent=rel.max_error_m.toFixed(4)+' m'+['deputy','third'].map((key,i)=>f[key].fuel_empty?' · 从星 '+(i+1)+' 推进剂耗尽':'').join('');
   const fix=rel.triangle_nav;
   $('triFix').hidden=!fix;
   if(fix){
     const k=['chief-deputy','chief-third','deputy-third'].indexOf($('baseline').value);
     const [a,b]=fix.estimate_rtn;
     const delta=selected.r_rtn_m.map((x,j)=>(k===0?a[j]:k===1?b[j]:b[j]-a[j])-x);
     const radio=fix.links, received=radio?.source_seq[k]??fix.source_seq;
     const label=radio?({rx:'收到新帧',down:'通信中断 · 预测中',loss:'丢帧 · 预测中',wait:'等待新帧 · 预测中'}[radio.status[k]]+' · 数据龄期 '+((f.seq-received)*2)+' s · '):'';
     const guard=radio?.guard;
     const status=guard?({normal:'精密保持',degraded:'预测降级',recovering:'恢复中'}[guard.mode]+' · 位置不确定度 '+(guard.sigma_m[k]*1000).toFixed(2)+' mm · '):'';
     const strategy=radio?({off:'原策略',guard:'仅自主降级',predictor:'仅改进预测器',on:'联合策略'}[radioMode(meta.config.triangle_nav?.links)]+' · '):'';
     $('triFix').textContent=strategy+status+label+'测距 '+(radio??fix).ranges_m[k].toFixed(4)+' m（帧 #'+received+'） · 当前导航位置误差 '+(1000*Math.hypot(...delta)).toFixed(2)+' mm';
   }
   $('triEdge').textContent='实际边长 '+selected.range_m.toFixed(4)+' m · 跟踪误差 '+selected.error_m.toFixed(4)+' m';
 }
 $('distance').textContent=(selected.range_m/1000).toFixed(6);
 $('rate').textContent=selected.range_rate_m_s===null?'—':Number(selected.range_rate_m_s.toFixed(6)).toString();
 $('cursor').value=index;
 $('prev').disabled=!f.seq;$('next').disabled=f.seq===meta.frame_count-1;
 chartList.forEach(update=>update(index));
 $('pursuit').hidden=kind!=='c'||rel.delta_v_m_s==null;
 if(!$('pursuit').hidden){
   const plan=rel.recovery;
   const info=['累计 Δv '+rel.delta_v_m_s.toFixed(3)+' m/s','推进剂余量 '+rel.fuel_left_kg.toFixed(3)+' kg'];
   if(plan){
     info.unshift(({infeasible:'受限追赶',prepare:'入影预调整',hold:'编队保持',protected:'低电保护',return:'预计可返回 · 节油追赶',mitigate:'未找到可行返回方案 · 减小偏差',capture:'末端修正',reserve:'已达燃料保留线'})[plan.mode]);
     if(plan.lookahead&&!plan.gap)info.push('入影前预测 · 最大偏差 '+plan.lookahead.predicted_peak_m.toFixed(1)+' m · 最近距离 '+plan.lookahead.predicted_min_m.toFixed(1)+' m');
     if(plan.gap)info.push('预计保护 '+plan.gap.trip_s+'～'+plan.gap.release_s+' s','持续 '+(plan.gap.release_s-plan.gap.trip_s)+' s');
     if(plan.duration_s&&!plan.gap&&plan.mode!=='hold')info.push((plan.revision?'本段计划 ':'计划 ')+plan.duration_s+' s / '+plan.planned_m_s.toFixed(2)+' m/s','已追赶 '+(f.time_ns/1e9-(plan.origin_s??plan.start_s))+' s');
     if(plan.revision!=null&&!plan.gap&&plan.mode!=='hold')info.push('已重算 '+plan.revision+' 次','预计最低电量 '+(100*plan.min_soc).toFixed(1)+'%',plan.eclipse_in_s==null?'规划期内无地影':'预计入影 '+(plan.start_s+plan.eclipse_in_s)+' s');
     info.push('预留 '+plan.reserve_kg.toFixed(3)+' kg');
   }
   if(rel.safety){
     const {range_alert,error_alert,forecast:s}=rel.safety;
     info.unshift('星间距 '+rel.range_m.toFixed(1)+' m',...[range_alert?'距离越界':'',error_alert?'偏差越界':'',!range_alert&&!error_alert?'当前未越界':''].filter(Boolean));
     if(plan?.constraint_failure)info.push('无可行轨迹，转入限幅反馈');if(plan?.gap&&s)info.push('预调整评估 '+s.epoch_s+' s',s.conflict?'常规预调整无解':s.candidate?'已选规避轨迹':'预测未越界','预计最近 '+s.predicted_min_m.toFixed(1)+' m','预计最大偏差 '+s.predicted_peak_m.toFixed(1)+' m');
   }
   if(rel.navigation){
     const nav=rel.navigation,[a,b]=nav.estimate;
     const gap=Math.hypot(...a.slice(0,3).map((v,i)=>b[i]-v-rel.dr_n_m[i]));
     info.push('测距时刻 '+nav.source_seq*meta.config.step_s+' s','测距值 '+nav.range_m.toFixed(3)+' m','当前相对位置估计误差 '+gap.toFixed(3)+' m');
   }
   const state=rel.recovery?.degradation;
   if(state&&state.stage!=='hold') info.unshift(({release:'主动解编',drift:'安全漂移',reform:'重新编队'})[state.stage]+' · '+state.since_s+' s 起 '+({forecast:'预测约束冲突',distance:'距离保护',power:'低电保护',reserve:'燃料保护'}[state.reason]||''));
   $('pursuit').textContent=info.join(' · ');
 }
 if(kind==='p'){
   const ps=f[$('craft').value].power;
   $('busStatus').textContent=[ps.shadow?'地影':'日照',...(ps.incidence_deg==null?[]:['入射角 '+ps.incidence_deg.toFixed(2)+'°','星体遮挡 '+(100*ps.blocked_fraction).toFixed(2)+'%']),ps.protected?'低电保护':meta.config[$('craft').value].supply.protect?'正常':'保护关闭',!index?'初始帧':'上周期'+(ps.unmet_w>1e-8?'供电不足':Math.abs(ps.battery_w)<1e-8?'未充放电':(ps.battery_w>0?'充电 ':'放电 ')+Math.abs(ps.battery_w).toFixed(2)+' W'),ps.remaining_wh.toFixed(3)+' Wh',...($('craft').value==='deputy'&&rel.energy?['上周期'+(rel.energy.sun_hold?'对日保持':'编队保持')+' · 能源限额 '+rel.energy.limit_n.toFixed(2)+' N','实际推力 '+rel.thrust_n.toFixed(3)+' N'+(rel.fuel_left_kg<1e-9?'（推进剂耗尽）':''),'编队方向偏差 '+(rel.energy.formation_deg?.toFixed(2)??'—')+'°']:[])].join(' · ');
 }
 if(kind==='w'){
   const w=f.deputy.wheels,i=$('wheel').selectedIndex;
   const state=[w.saturated[i]?'已饱和':w.speed_limited[i]?'轮速保护':'',w.torque_limited[i]?'力矩限幅':''].filter(Boolean);
   if($('wheelView').value==='battery')$('wheelStatus').textContent='剩余 '+w.battery_left_wh.toFixed(4)+' Wh · 磁棒耗电 '+w.coil_wh.toFixed(4)+' Wh'+(w.unserved_wh>0?' · 供电不足':'');
   else if($('wheelView').value==='thermal')$('wheelStatus').textContent='单轮功耗 '+w.power_w[i].toFixed(4)+' W';
   else $('wheelStatus').textContent=!$('wheelView').hidden&&$('wheelView').value==='mag'?(meta.config.hold.unload?(w.unloading?'卸载中':'待机'):'未启用'):'动量占用 '+(100*Math.abs(w.speed_rad_s[i])/meta.config.hold.wheel_speed).toFixed(1)+'% · '+(state.join('、')||'正常');
 }
 const panel=$('pulses');
 panel.hidden=kind!=='j'||!rel.valves?.length;
 if(!panel.hidden){
   const dt=meta.config.step_s,start=f.seq*dt-dt,peak=meta.config.hold.max_thrust_n/2*Math.max(1,...rel.valves.map(v=>v.hardware?.gain??1));
   const stamp=t=>t==null?'—':t.toFixed(4)+' s';
   panel.innerHTML=(rel.prediction?'<small>预计饱和时间 · '+rel.prediction.eta_s.map((t,i)=>(i+1)+' 号轮 '+(t==null?'无趋势':Math.ceil(t)+' s')).join(' / ')+' · '+(rel.prediction.early?'提前卸载':'常规控制')+'</small><br>':'')+'<small>步内推力 · '+start+' 至 '+(start+dt)+' s · 满量程 '+Number(peak.toFixed(4))+' N</small>'+rel.valves.map((v,j)=>{
     const h=v.hardware;
     const detail=h?(h.estimate==null?'':('<br>在线辨识 · '+(h.samples?'推力偏差 '+((h.estimate-1)*100).toFixed(3)+'% · 已采样 '+h.samples+' 次':'等待稳定推力段')))+'<br>推力偏差 '+((h.gain-1)*100).toFixed(3)+'% · 安装偏角 '+(Math.acos(h.axis_b[0])*180/Math.PI).toFixed(3)+'°'+(h.open_s==null?'':'<br>开阀 / 关阀 / 建立 '+[h.open_s,h.close_s,h.rise_s].map(t=>(t*1000).toFixed(2)).join(' / ')+' ms'):'';
     const points=v.profile.map(([t,n])=>[(t-start)*300/dt,37-34*n/peak].join(',')).join(' ');
     return '<div class="bar"><b>'+(j+1)+' 号</b><span>累计 '+v.total_ns.toFixed(5)+' N·s</span></div>'+
       '<svg viewBox="0 0 300 40" preserveAspectRatio="none" aria-label="步内推力"><polyline fill="none" stroke="currentColor" stroke-width="1.6" points="'+points+'"/></svg>'+
       '<small>首次点火 '+stamp(v.first_s)+' · 本步点火 '+stamp(v.ignition_s)+detail+'</small>';
   }).join('');
   if(rel.events){
     const peak=rel.peak_ripple_rad_s;
     const w0=rel.events[0][6],dw=rel.events.at(-1)[6]-w0;
     const path=rel.events.map(e=>{
       const u=(e[0]-start*1e9)/(dt*1e9);
       return [300*u,20-18*(e[6]-w0-dw*u)/Math.max(peak,1e-8)].join(',');
     }).join(' ');
     panel.innerHTML+='<div class="bar"><b>本体 Z 轴角速度微扰</b><span>'+ (peak*1e6).toFixed(3)+' μrad/s</span></div>'+
       '<svg viewBox="0 0 300 40" preserveAspectRatio="none" aria-label="角速度微扰"><path stroke="#647789" d="M0 20H300"/><polyline fill="none" stroke="#ffc87b" points="'+path+'"/></svg>';
   }
 }
 scene?.seek(index);
}
function pause(){
 playing=false;cancelAnimationFrame(raf);$('play').textContent='播放';
}
function start(){
 if(index===rows.length-1)return jumpFrame((rows[index].seq+1)%meta.frame_count,true);
 playing=true;$('play').textContent='暂停';
 const begin=performance.now(),first=index,rate=parseInt($('speed').value,10);
 function tick(now){
   if(!playing)return;
   const i=first+Math.floor(Math.max(0,now-begin)*rate/(1000*meta.config.step_s));
   if(i!==index)seek(i);
   if(index===rows.length-1){pause();if(rows[index].seq+1<meta.frame_count)jumpFrame(rows[index].seq+1,true)}
   else raf=requestAnimationFrame(tick);
 }
 raf=requestAnimationFrame(tick);
}
$('speed').onchange=()=>{if(playing){pause();start()}};
$('cursor').oninput=e=>{pause();seek(+e.target.value)};
$('play').onclick=()=>playing?pause():start();
$('prev').onclick=()=>{jumpFrame(rows[index].seq-1)};
$('next').onclick=()=>{jumpFrame(rows[index].seq+1)};
document.addEventListener('visibilitychange',()=>{if(document.hidden)pause()});
function archivePointer(){
 const match=/^#([a-f0-9]{32})(?:@(\d{1,9}))?$/.exec(location.hash);
 return {id:match?.[1],seq:match?.[2]===undefined?undefined:+match[2]};
}
window.addEventListener('hashchange',()=>{
 const {id:requested,seq}=archivePointer();
 if(requested&&(requested!==meta?.id||seq!==undefined)){
   if($('history').disabled)location.reload();
   else load(()=>api('/'+requested));
 }
});
const {id}=archivePointer();
await load(async()=>{
 if(/^[a-f0-9]{32}$/.test(id))return api('/'+id);
 const [last]=await api('?limit=1');
 if(!last){openConfig();return null}
 return last;
});

$('pairStart').onclick=async()=>{
 const id=meta.id,button=$('pairStart'),status=$('pairStatus');
 button.disabled=true;
 const ids=[],trio=$('study').value==='trio',extended=trio||$('study').value==='extended',retry=$('study').value==='retry',degrade=retry||$('study').value==='degrade',stress=extended||degrade||$('study').value==='stress',hard=$('study').value==='hard',predict=hard||$('study').value==='proactive';$('study').disabled=true;
 try{
 for(let batch=trio?-2:retry?-1:0;batch<(trio?-1:retry?0:stress?12:6);batch++){
 status.textContent=trio?'正在复验三例':retry?'正在复验 10 例':stress?'已完成 '+batch*10+' / 120 次 · '+['轨道','导航','推力器','联合'][batch%4]+'第 '+(1+Math.floor(batch/4))+' 档':predict?(batch<3?'原组':'独立组')+' · 已完成 '+(batch%3)*10+' / 30 次':'已完成 '+batch*5+' / 30 组，正在计算';
 ids.push(...await api('/'+id+'/paired/'+batch+(extended?'?extended=true':degrade?'?degrade=true':stress?'?stress=true':hard?'?hard=true':predict?'?proactive=true':''),{}));
 status.dataset.ids=ids.join(',');
 }
 status.textContent=trio?'三例已归档':retry?'复验 10 例已归档':stress?'分级扰动 120 次已归档':predict?'原组与独立组共 60 次已归档':'30 组已归档';
 }catch(e){status.textContent=e.message;}finally{button.disabled=false;$('study').disabled=false;}
};
