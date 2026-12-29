// A maneuver is a window in one uninterrupted native trajectory.
const $ = id => document.getElementById(id);
const targets=$('acTargets');
const names=['roll_deg','pitch_deg','yaw_deg'];
const choices=[30,45,60,75,90,120,150,225];
const read=field=>field.valueAsNumber;
export const legOptions=choices.map(n=>[n,n*4+' 秒']);
$('acLegSteps').replaceChildren(...legOptions.map(([v,t])=>new Option(t,v)));
$('acActuators').onchange=$('acTrainingLaw').onchange=preview;
let timer, windowController, serial=0;
function clearWindow(){
  clearTimeout(timer);
  windowController?.abort();
  serial++;
  $('acWindow').hidden=true;
  $('acShort').hidden=true;
  $('steps').setCustomValidity('');
}
async function estimateWindow([roll,pitch,yaw],profile,seed,disturbance,signal){
  const query=new URLSearchParams({roll,pitch,yaw,profile,seed,disturbance});
  const response=await fetch('/learning-v5/momentum/window?'+query,{signal});
  if(!response.ok) throw new Error('Window estimate unavailable');
  return response.json();
}
const learnsSwitch=()=>$('acActuators').value!=='wheels' && ['rla','rlac','rlad'].includes($('acTrainingLaw').value);
const usesBenefit=()=>learnsSwitch() && $('acTrainingLaw').value==='rlad';
const usesCost=()=>usesBenefit() || (learnsSwitch() && $('acTrainingLaw').value==='rlac');
$('acCost').oninvalid=()=>{$('acTargetSetup').open=true;};

function assessWindow(){
  clearWindow();
  if($('acSequence').hidden || !targets.firstChild) return;
  const fields=[...targets.firstChild.querySelectorAll('input')];
  const windowSeconds=4*+$('steps').value;
  const warn=(title,detail)=>{
    $('acShort').textContent=title;
    $('acWindow').textContent=detail;
    $('acShort').hidden=$('acWindow').hidden=false;
  };
  if(windowSeconds*targets.childElementCount>1800){
    const message='每轮训练最多 1800 秒。请缩短每段时长，或减少目标数量。';
    $('steps').setCustomValidity(message);
    warn('超过单轮时长',message);
    return;
  }
  if(![...fields,$('seed'),$('acLoad')].every(x=>x.validity.valid && x.value!=='')) return;
  const wheels=$('acActuators').value==='wheels';
  const request=serial;
  timer=setTimeout(async ()=>{
    windowController=new AbortController();
    try{
      const w=await estimateWindow(fields.map(read),$('acFirstWheel').value,read($('seed')),read($('acLoad')),windowController.signal);
      if(serial!==request || w.wheel_s<=windowSeconds) return;
      if(learnsSwitch()){
        if(w.hybrid_s>windowSeconds) warn('首段窗口偏短','双机构首段至少约需 '+Math.ceil(w.hybrid_s)+' 秒，含 '+w.hold_s+' 秒精稳保持。');
        return;
      }
      const hybrid=wheels?'':'按转子 '+w.nominal_spin_rad_s+' rad/s 估算，CMG 组合下限约 '+Math.ceil(w.hybrid_s)+' 秒。';
      warn(wheels||w.hybrid_s>windowSeconds?'首段窗口偏短':'首段纯飞轮窗口偏短',
        '初评首段 · 纯飞轮至少约需 '+Math.ceil(w.wheel_s)+' 秒。'+hybrid+'已含 '+w.hold_s+' 秒精稳保持。仅校核角动量，实际可能更久。');
    }catch(error){
      if(request===serial && !windowController.signal.aborted) warn('未估算首段时长','暂时无法估算首段时长，仍可训练并查看实际用时。');
    }
  },220);
}
for(const id of ['seed','acLoad','acFirstWheel','acTargets']) $(id).addEventListener('input',assessWindow);

function preview(){
  assessWindow();
  const wheels=$('acActuators').value==='wheels';
  $('acLawField').hidden=$('acTrainingLaw').disabled=wheels;
  const joint=!wheels && $('acTrainingLaw').value==='joint';
  $('acCostField').hidden=$('acCost').disabled=!usesCost();
  $('acCostName').textContent=usesBenefit()?'基础扣分':'每次切换扣分';
  $('hint').textContent=usesBenefit()?
    '每 4 秒选择一次主用机构。必要交接免扣，同一目标下切回时按机动进展计分。四组共用 10 秒保持保护。':usesCost()?
    '同频门限、原 RL-A 和新 RL-A 每 4 秒选择一次。只在实际切换时扣分，保持期内未执行的请求不扣分。':
    learnsSwitch()?
    'RL-A 每 4 秒选择主用机构。固定门限组每 0.5 秒判断，达到 25° 切入 CMG，降至 5° 切回飞轮。两组切换后均至少保持 10 秒。':
    '大角度转向可用控制力矩陀螺（CMG）。在「训练机动序列」的「PPO 学习项」中选择 RL-A，可学习何时切回飞轮。';
  $('acPreview').textContent=(usesBenefit()?'RL-A · 动态切换代价':usesCost()?'RL-A · 固定切换代价':learnsSwitch()?'RL-A · 主用机构切换':$('acActuators').selectedOptions[0].textContent)+(joint?' · 联合分配':'')+' · '+targets.childElementCount+' 个目标 · 每轮 '+(targets.childElementCount*4*+$('steps').value)+' 秒';
  orderTargets(targets,$('acAdd'));
}
const repeatTargets=$('acRepeatTargets'), repeatBox=$('acRepeatSequence');
function orderTargets(holder,add){
  add.disabled=holder.childElementCount>=6;
  [...holder.children].forEach((group,i)=>{
    group.querySelector('legend').textContent='目标 '+(i+1);
    group.querySelector('button').disabled=holder.childElementCount===1;
  });
}
function appendTarget(values,holder=targets){
  const isRepeat=holder===repeatTargets;
  const group=document.createElement('fieldset');
  group.append(document.createElement('legend'));
  ['滚转','俯仰','偏航'].forEach((text,j)=>{
    const label=document.createElement('label');
    label.textContent=isRepeat?text:text+'（°）';
    const input=document.createElement('input');
    input.type='number';
    input.step='any';
    input.max=j===1?90:180;
    input.min=-input.max;
    input.value=values[j];
    input.required=true;
    input.setAttribute('form',isRepeat?'repeat':'setup');
    input.oninvalid=()=>{(isRepeat?repeatBox:$('acTargetSetup')).open=true;};
    label.append(input);
    group.append(label);
  });
  const button=document.createElement('button');
  button.type='button';
  button.textContent='移除';
  button.onclick=()=>{group.remove();isRepeat?repeatBox.oninput():preview();};
  group.append(button);
  holder.append(group);
}
for(const [holder,add] of [[targets,'acAdd'],[repeatTargets,'acRepeatAdd']]){
  $(add).onclick=()=>{
    if (holder.childElementCount>=6) return;
    appendTarget([0,0,0],holder);
    holder===targets?preview():repeatBox.oninput();
    holder.lastChild.querySelector('input').focus();
  };
}
function readAngles(holder){
  return [...holder.children].map(group=>Object.fromEntries(
    [...group.querySelectorAll('input')].map((x,i)=>[names[i],read(x)])));
}
export function setSequence(on,angles){
  $('stepTitle').textContent=on?'每段时长':'每轮时长';
  $('train').textContent=on?'训练并对照':'训练并评估 10 组';
  $('acSetupTitle').textContent=on?'训练机动序列':'训练目标姿态';
  $('acAngles').hidden=$('acNoiseHelp').hidden=on;
  $('acSequence').hidden=!on;
  if(on && (angles || !targets.children.length)){
    targets.replaceChildren();
    for(const goal of angles??[[60,10,-15],[25,-8,30],[0,0,0]]) appendTarget(goal);
  }
  lockSequence(false);
}
export function lockSequence(busy){
  for(const el of $('acSequence').querySelectorAll('input,select,button')) el.disabled=busy || $('acSequence').hidden;
  for(const el of repeatBox.querySelectorAll('input,select,button')) el.disabled=busy || repeatBox.hidden;
  if(!busy) repeatBox.oninput?.();
  else cancelBounds();
  if(!busy && !$('acSequence').hidden) preview();
  else clearWindow();
}
const adaptive=mode=>['adaptive','reserve','cruise'].includes(mode);
function actuators(mode){
  return {include_cmg:mode!=='wheels',adaptive_slew:adaptive(mode),steering_reserve:mode==='reserve'||mode==='cruise',
    ...(mode==='cruise'?{cruise_steering:true}:{})};
}
export function readSequence(){
  return {
    targets:readAngles(targets),
    ...(learnsSwitch()?{autonomous_switching:true}:{}),
    ...(usesCost()?{handover_cost:read($('acCost'))}:{}),
    ...(usesBenefit()?{dynamic_cost:true}:{}),
    joint_allocation:$('acActuators').value!=='wheels' && $('acTrainingLaw').value==='joint',
    wheel_profile:$('acFirstWheel').value,...actuators($('acActuators').value)
  };
}
// The first window depends on each initial wheel speed and attitude.
let repeatTimer, pendingBounds;
function cancelBounds(){
  clearTimeout(repeatTimer);
  pendingBounds?.abort();
  $('acRepeatWarning').hidden=true;
}
function repeatBounds(seeds,goal,options,load){
  cancelBounds();
  if(!repeatBox.open || $('acGoalSource').disabled || seeds.length>10 || !seeds.every(s=>/^\d+$/.test(s) && +s<=1000000)) return;
  if(!goal.every(Number.isFinite) || ![...repeatTargets.querySelectorAll('input')].every(f=>f.validity.valid)) return;
  const profile=$('acWheel').value;
  // At ±120 r/min the pure-wheel angular momentum bound is below 120 s on all axes.
  if(profile==='normal') return;
  const output=$('acRepeatWarning');
  repeatTimer=setTimeout(async ()=>{
    const controller=new AbortController();
    pendingBounds=controller;
    try{
      const rows=await Promise.all(seeds.map(seed=>estimateWindow(goal,profile,+seed,load,controller.signal)));
      if(controller.signal.aborted) return;
      const brief=(label,key)=>{
        const short=rows.filter(w=>w[key]>options.steps*4);
        return short.length?label+' '+short.length+'/'+rows.length+' 组偏短，时长下限最高约 '+Math.ceil(Math.max(...short.map(w=>w[key])))+' 秒':'';
      };
      const notes=['2','3','4'].includes(repeatBox.dataset.branches)?[]:[brief('纯飞轮','wheel_s')];
      if(options.include_cmg) notes.push(brief('加装 CMG','hybrid_s'));
      if(!notes.some(Boolean)) return;
      output.textContent='复评首段 · '+notes.filter(Boolean).join('。')+'。按初始角动量估算，已含 '+rows[0].hold_s+' 秒精稳，实际可能更久。';
    }catch{
      if(controller.signal.aborted) return;
      output.textContent='首段时长暂时无法估算，仍可复评。';
    }
    output.hidden=false;
  },250);
}
export function assignRepeat(data){
  cancelBounds();
  const box=repeatBox;
  box.hidden=data.task!=='momentum';
  repeatTargets.replaceChildren();
  $('acTransfer').hidden=$('acTransfer').disabled=true;
  $('acCycles').setCustomValidity('');
  $('acOverTime').hidden=true;
  box.oninput=null;
  if (box.hidden) return;
  const m=data.mission, trained=data.policy.mission.targets_deg;
  const switching=!!m.switching;
  box.dataset.branches=data.settings.dynamic_cost?'4':m.handover_cost?'3':switching?'2':data.settings.joint_allocation?'10':'8';
  $('acRepeatDrive').value=data.cmg?.cruise?'cruise':data.cmg?.steering?'reserve':data.cmg?.rate_law?'adaptive':data.cmg?'pair':'wheels';
  $('acLegSteps').value=m.leg_steps;
  $('acCycles').value=m.cycles;
  $('acRest').value=m.rest_s;
  $('acGovernor').value=m.wheel_brake?'brake':m.governed?'on':'off';
  const source=$('acGoalSource');
  source.options[0].textContent='沿用训练目标（'+trained.length+' 个）';
  source.value=data.target_source==='custom'?'custom':'training';
  if(source.value==='custom') for(const goal of m.targets_deg) appendTarget(goal,repeatTargets);
  box.oninput=event=>{
    const governor=$('acGovernor'), drive=$('acRepeatDrive');
    governor.disabled=drive.disabled=switching || source.disabled;
    if(event?.target===governor && governor.value==='off' && adaptive(drive.value)) drive.value='pair';
    if(adaptive(drive.value) && governor.value==='off') governor.value='on';
    const hint=$('acBrakeHint');
    const quick=drive.value==='cruise';
    hint.hidden=governor.value!=='brake' && !quick;
    hint.textContent=(governor.value==='brake'?'纯飞轮根据剩余转角和可用力矩提前减速。':'')+
      (quick?'CMG 接管 4 秒后，按转轴和框架余量调整转速，保留动量和力矩保护。':
        !hint.hidden && drive.value!=='wheels'?'CMG 组合沿用原控制。':'');
    if(switching){
      hint.hidden=false;
      hint.textContent=data.settings.dynamic_cost?
        '冻结原 RL-A、固定代价和动态代价三套模型，与同频门限同场复评。四组按相同的动态代价计分。':m.handover_cost?
        '复评冻结两套 RL-A 权重，三组沿用相同装机和保护，每次实际切换均扣 '+m.handover_cost.points+' 分。':
        '固定门限与 RL-A 沿用训练时的装机和保护设置，仅比较主用机构的选择。';
    }
    drive.querySelector('[value="pair"]').textContent=governor.value==='off'?'CMG · 无动量限速':'CMG · 固定限速';
    const custom=source.value==='custom';
    $('acTransfer').hidden=$('acTransfer').disabled=!custom;
    if(custom && !repeatTargets.firstChild) appendTarget([0,0,150],repeatTargets);
    if(!source.disabled) orderTargets(repeatTargets,$('acRepeatAdd'));
    const s=repeatSequence(), count=(s.targets??trained).length;
    const duration=s.cycles*(s.steps*4*count+s.rest_s);
    $('acRepeatTime').textContent=Number.isFinite(duration)?' · '+(custom?'新目标 · ':'')+duration+' 秒':'';
    const seeds=$('newSeed').value.trim().split(/\s*[,，]\s*/);
    const n=seeds.length;
    const warning=duration>14400?'单组超过 4 小时，请减少目标或循环次数。':
      duration*n>28800?'本批超过 8 小时，请减少种子或缩短每段时长。':'';
    $('acCycles').setCustomValidity(warning);
    $('acOverTime').textContent=warning;
    $('acOverTime').hidden=!warning;
    if(warning) cancelBounds();
    else repeatBounds(seeds,s.targets?names.map(k=>s.targets[0][k]):trained[0],s,m.uncertainty.disturbance_mnm);
  };
  for (const field of box.querySelectorAll('input')) field.oninvalid=()=>box.open=true;
  box.oninput();
}
for(const id of ['newSeed','acWheel']) $(id).addEventListener('input',()=>repeatBox.oninput?.());
repeatBox.addEventListener('toggle',()=>repeatBox.oninput?.());
export function repeatSequence(){
  const limit=$('acGovernor').value;
  const options={...actuators($('acRepeatDrive').value),steps:+$('acLegSteps').value,cycles:read($('acCycles')),rest_s:read($('acRest')),governed:limit!=='off'};
  if(limit==='brake') options.brake_wheels=true;
  if($('acGoalSource').value==='custom') options.targets=readAngles(repeatTargets);
  return options;
}
export const sequenceLabels={
  baseline:'关闭卸载',fixed:'全功率卸载',projected:'磁场自适应',learned:'PPO 卸载',
  cmg_rla:'原 RL-A',cmg_dynamic:'动态代价',cmg_cost:'新 RL-A',cmg_cadence:'同频门限',cmg_eco:'节能规则',cmg_joint:'联合 PPO',
  cmg_learned:'CMG · PPO',cmg_projected:'CMG · 自适应',cmg_fixed:'CMG · 全功率',cmg_baseline:'CMG · 无卸载'
};
// A single menu selects two otherwise matched controllers. It also
// exposes the no-learning comparisons with the same hardware.
export const cmgPairs={
  dynamicFixed:['cmg_cost','cmg_dynamic','固定代价与动态代价'],
  dynamicOriginal:['cmg_rla','cmg_dynamic','原 RL-A 与动态代价'],
  dynamicRule:['cmg_cadence','cmg_dynamic','同频门限与动态代价'],
  costLearned:['cmg_rla','cmg_cost','原 RL-A 与新 RL-A'],
  costRule:['cmg_cadence','cmg_cost','同频门限与新 RL-A'],
  costReference:['cmg_cadence','cmg_rla','同频门限与原 RL-A'],
  switching:['cmg_projected','cmg_rla','固定门限与 RL-A'],
  paired:['learned','cmg_learned','飞轮与 CMG · 同一 PPO'],
  allocation:['cmg_learned','cmg_joint','CMG · 常规分配与联合 PPO'],
  eco:['cmg_eco','cmg_joint','CMG · 节能规则与联合 PPO'],
  rule:['cmg_learned','cmg_eco','CMG · 常规分配与节能规则'],
  combined:['learned','cmg_joint','飞轮与 CMG · 联合 PPO'],
  adaptive:['projected','cmg_projected','飞轮与 CMG · 磁场自适应'],
  off:['baseline','cmg_baseline','飞轮与 CMG · 关闭卸载'],
  full:['fixed','cmg_fixed','飞轮与 CMG · 全功率'],
  cmg_projected:['cmg_projected','cmg_learned','CMG · 自适应与 PPO'],
  cmg_baseline:['cmg_baseline','cmg_learned','CMG · 无卸载与 PPO'],
  cmg_fixed:['cmg_fixed','cmg_learned','CMG · 全功率与 PPO'],
  projected:['projected','learned','飞轮 · 自适应与 PPO'],
  baseline:['baseline','learned','飞轮 · 无卸载与 PPO'],
  fixed:['fixed','learned','飞轮 · 全功率与 PPO']
};

// A motor selected at t drives the NEXT integration interval. Compare both
// groups by the angular impulse they actually exchanged over the LAST one.
// The axial wheel speed is relative to the bus, so include the body rate.
function rotate(sigma,[a,b,c],inverse){
  const n=sigma.reduce((sum,x)=>sum+x*x,0);
  const [x,y,z]=sigma.map(v=>2*v/(1+n));
  const q=(inverse?1:-1)*(1-n)/(1+n);
  const u=2*(y*c-z*b),v=2*(z*a-x*c),t=2*(x*b-y*a);
  return [a+q*u+y*t-z*v,b+q*v+z*u-x*t,c+q*t+x*v-y*u];
}
export function wheelReaction(f,i,frames,mission){
  if(!i) return null;
  const before=frames[i-1], dt=f.seconds-before.seconds;
  const spin=p=>p.wheel_rad_s.map((r,k)=>(r+p.omega_rad_s[k])*mission.wheel_inertia);
  const initial=rotate(f.sigma_bn,rotate(before.sigma_bn,spin(before),true),false);
  return spin(f).map((h,k)=>(initial[k]-h)/dt);
}
export function totalReaction(f,i,frames,mission){
  return wheelReaction(f,i,frames,mission)?.map((v,k)=>v+(f.cmg_torque_nm?.[k]??0))??null;
}

// Retrospective, conditional on the observed rotor speed envelope. Allow
// even impossible simultaneous gimbal orientations, and give every wheel
// its full torque along with the most favorable external disturbance.
function cmgWindow(run,stage,{mission:m,cmg:hw}){
  const first=stage.start*m.period_s/m.sample_s, f=run.frames[first];
  if(!f || !f.cmg_total_h_nms || stage.kind!=='slew') return null;
  const stop=Math.min(run.frames.length-1,stage.end*m.period_s/m.sample_s);
  const {mass,width:w,depth:d,height:h,u_max}=m.spacecraft;
  const js=hw.spin_inertia,jt=hw.transverse_inertia,jg=jt+hw.gimbal_inertia;
  const axes=hw.gimbal_axes, idx=[0,1,2], jw=m.wheel_inertia;
  const body=[w*w+d*d,d*d+h*h,w*w+h*h].map((x,k)=>
    mass*x/12-jw-axes.length*jg-(js-jt)*hw.spin_axes.reduce((sum,s)=>sum+s[k]**2,0));
  const rw=f.wheel_rad_s.map((v,k)=>jw*(v+f.omega_rad_s[k]));
  const initial=body.map((x,k)=>x*f.omega_rad_s[k]+rw[k]+f.cmg_total_h_nms[k]);
  const wanted=rotate(m.targets_mrp[stage.target],rotate(f.sigma_bn,initial,true),false);
  const peaks=axes.map(()=>0);
  let slew=hw.max_rate_rad_s;
  for(let i=first;i<=stop;i++){
    const raw=run.frames[i];
    axes.forEach((_,k)=>{
      peaks[k]=Math.max(peaks[k],Math.abs(raw.cmg_spin_rad_s[k]));
      slew=Math.max(slew,Math.abs(raw.cmg_rate_rad_s[k]));
    });
  }
  const rad=Math.PI/180;
  const slack=2*Math.hypot(...initial)*Math.sin(rad*m.angle_deg/2)+
    (Math.max(...body)+axes.length*Math.max(js,jt,jg))*m.rate_dps*rad;
  const authority=u_max+m.uncertainty.disturbance_mnm/1000+m.magnetic.limit_am2*70e-6;
  const bounds=idx.map(k=>{
    const room=axes.reduce((sum,g,n)=>sum+js*peaks[n]*Math.sqrt(Math.max(0,1-g[k]**2))+jg*slew*Math.abs(g[k]),0);
    const delta=Math.abs(wanted[k]-rw[k]);
    return {axis:'XYZ'[k],delta,room,seconds:m.hold_s+Math.max(0,delta-room-slack)/authority};
  });
  return bounds.reduce((a,b)=>a.seconds>=b.seconds?a:b);
}

export function matchedTimes(cases,keys){
  const samples=[];
  for(const c of cases){
    const arms=keys.map(k=>c[k].legs);
    for(let j=0;j<Math.min(...arms.map(a=>a.length));j++){
      if(arms.every(a=>a[j].kind==='slew' && a[j].settled_s!=null))
        samples.push(arms.map(a=>a[j].settled_s));
    }
  }
  return {count:samples.length,means:keys.map((_,k)=>
    samples.length?samples.reduce((s,t)=>s+t[k],0)/samples.length:null)};
}

// Do not make an almost saturated wheel appear to be at its speed limit.
function wheelReading(value,limit,precise=false){
  if(Math.abs(value)<limit-1 && !precise) return String(Math.round(value));
  const text=value.toFixed(2);
  if(Math.abs(+text)===limit && +text!==value)
    return (value<+text?'<':'>')+String(+text);
  return text;
}

// Frame-driven instrumentation. The dials show gimbal position, not
// undersampled rotor phase. Positive rotation is counterclockwise about G.
export function actuatorPanel(canvas) {
  const panel=document.createElement('div');
  panel.className='acHardware';
  panel.hidden=true;
  canvas.after(panel);
  const make=(host,style,text='')=>{
    const el=document.createElement('span');
    el.className=style;
    el.textContent=text;
    host.append(el);
    return el;
  };
  const wheels=['X','Y','Z'].map(axis=>{
    const row=make(panel,'acRpm');
    make(row,'',axis);
    const fill=make(make(row,'acRpmScale'),'acRpmFill');
    const read=make(row,'acRpmValue');
    return {axis,fill,read};
  });
  const cluster=make(panel,'acGimbals');
  const missing=make(panel,'acNoCluster','未装 CMG');
  const dials=Array.from({length:4},(_,i)=>{
    const item=make(cluster,'acGimbal');
    const dial=make(item,'acDial',String(i+1));
    const read=make(item,'acDegrees');
    return {item,dial,read};
  });
  return {
    dispose(){panel.remove();canvas.hidden=false;},
    update(show,f,maxRpm){
      canvas.hidden=show;
      panel.hidden=!show || !f;
      if(panel.hidden) return;
      const rpm=f.wheel_rad_s.map(v=>v*30/Math.PI);
      wheels.forEach(({axis,fill,read},i)=>{
        const pct=Math.max(-50,Math.min(50,50*rpm[i]/maxRpm));
        fill.style.left=(50+Math.min(pct,0))+'%';
        fill.style.width=Math.abs(pct)+'%';
        read.textContent=wheelReading(rpm[i],maxRpm);
        read.title=axis+' 轴飞轮 '+wheelReading(rpm[i],maxRpm,true)+' r/min';
      });
      cluster.hidden=!f.cmg_angle_rad;
      missing.hidden=!cluster.hidden;
      if(cluster.hidden) return;
      dials.forEach(({item,dial,read},i)=>{
        const theta=f.cmg_angle_rad[i];
        const degrees=theta*180/Math.PI;
        dial.style.setProperty('--angle',(-theta)+'rad');
        read.textContent=Math.round(degrees)+'°';
        item.title=(i+1)+' 号框架 '+degrees.toFixed(2)+'° · '+f.cmg_rate_rad_s[i].toFixed(4)+' rad/s';
        item.setAttribute('role','img');
        item.setAttribute('aria-label',item.title);
      });
    }
  };
}

export function handoverLabel(event){
  return ({necessary:'必要交接',partial:'部分收益',low_return:'疑似无效往返'})[event?.kind]??'—';
}
function handoverCaption(event){
  if(!event) return '';
  const price=event.penalty<0.001?'<0.001':Number(event.penalty.toFixed(3));
  return handoverLabel(event)+(event.penalty===0?' · 免扣':' · 扣 '+price+' 分');
}
function selectorNames(keys){
  if(keys.includes('cmg_dynamic')) return keys.map(k=>k==='cmg_cost'?'固定代价':sequenceLabels[k]);
  return keys[0]==='cmg_projected'?['固定门限','RL-A']:keys.map(k=>sequenceLabels[k]);
}
function selectorMarkers(traces,keys,go){
  const names=selectorNames(keys);
  const list=[...new Set(traces.flatMap(t=>t.frames.flatMap((f,i)=>f.cmg_switch?[i]:[])))].sort((a,b)=>a-b);
  const status=$('acSwitch'), prev=$('acBefore'), next=$('acAfter');
  prev.hidden=next.hidden=!list.length;
  return i=>{
    const before=list.findLast(n=>n<i), after=list.find(n=>n>i);
    prev.disabled=before==null;
    next.disabled=after==null;
    prev.onclick=()=>go(before);
    next.onclick=()=>go(after);
    const at=list.findLast(n=>n<=i);
    const events=traces.map(t=>t.frames[at]?.cmg_switch);
    if(at==null) status.textContent=list.length?'初始飞轮主用':'全程飞轮主用';
    else{
      const describe=reason=>reason==='slew'?'CMG 接管':'飞轮接回';
      const label=events[0]===events[1]?'两组均'+describe(events[0]):
        events.flatMap((e,j)=>e?[names[j]+' · '+describe(e)]:[]).join('，');
      status.textContent=(traces[0].frames[at]??traces[1].frames[at]).seconds+' s · '+label;
      const grades=traces.map((t,j)=>{
        const event=t.actions[t.frames[at]?.decision]?.handover;
        return events[j]?handoverCaption(event):'';
      });
      if(grades.some(Boolean)) status.textContent+=' · '+(grades[0]===grades[1]?grades[0]:
        grades.flatMap((v,j)=>v?[(events[0] && events[1]?names[j]+' ':'')+v]:[]).join('，'));
    }
    const f=traces[1].frames[i], action=traces[1].actions[f?.decision];
    const choice=f?.cmg_requested?'CMG':'飞轮';
    const wait=f?.cmg_requested!==f?.cmg_active;
    $('acMode').textContent=!f?names[1]+' 已停止':!action?'等待首个决策生效':
      names[1]+' 最近请求 '+action.seconds+' s · '+choice+(wait?' · 还需保持 '+f.cmg_hold_remaining_s+' s':' · 已执行');
  };
}

export function switchMarkers(traces,keys,go,hw){
  const panel=$('acHandovers');
  const index=keys.findLastIndex(k=>k.startsWith('cmg_'));
  panel.hidden=index<0;
  if(panel.hidden) return ()=>{};
  if(['cmg_rla','cmg_cost','cmg_dynamic'].includes(keys[1])) return selectorMarkers(traces,keys,go);
  const frames=traces[index].frames;
  const list=frames.flatMap((f,i)=>f.cmg_switch?[i]:[]);
  const status=$('acSwitch');
  $('acBefore').hidden=$('acAfter').hidden=!list.length;
  if(!list.length){
    // The initial error can be above the entry angle while the wheels
    // still own the first hold interval. Only inspect eligible frames.
    let peak=-1;
    frames.forEach((f,i)=>{
      if(f.seconds>=hw.hold_s && (peak<0 || f.measured_error_deg>frames[peak].measured_error_deg)) peak=i;
    });
    status.textContent='全程飞轮主用 · 未满 '+hw.hold_s+' s';
    if(peak>=0){
      const max=frames[peak].measured_error_deg;
      const value=max<hw.enter_deg && Number(max.toFixed(2))>=hw.enter_deg?'< '+hw.enter_deg:max.toFixed(2);
      status.textContent='全程飞轮主用 · 保持期后最大角差 '+value+'°';
      frameLink(status,peak,'查看保持期后最大实测角差，'+frames[peak].seconds+' s','measured',go,'acHandovers');
    }
  }
  return i=>{
    const before=list.findLast(n=>n<i), after=list.find(n=>n>i);
    $('acBefore').disabled=before==null;
    $('acAfter').disabled=after==null;
    $('acBefore').onclick=()=>go(before);
    $('acAfter').onclick=()=>go(after);
    const j=list.findLast(n=>n<=i);
    if(list.length) status.textContent=j==null?'飞轮主用':frames[j].seconds+' s · '+(frames[j].cmg_switch==='slew'?'CMG 接管':'飞轮接回');
    const f=frames[i];
    if(!f){
      $('acMode').textContent='本组已停止';
      return;
    }
    const left=hw.hold_s-(f.seconds-(frames[j]?.seconds??0));
    const threshold=f.cmg_active?hw.leave_deg:hw.enter_deg;
    const crossing=f.cmg_active?f.measured_error_deg<=threshold:f.measured_error_deg>=threshold;
    const atLimit=f.cmg_switch==='slew'?' ≥ '+hw.enter_deg+'°':f.cmg_switch==='fine'?' ≤ '+hw.leave_deg+'°':'';
    const next=crossing && left>0?'保持期剩 '+left+' s':f.cmg_active?'降至 '+threshold+'° 交回飞轮':'达到 '+threshold+'° 用 CMG';
    $('acMode').textContent=(keys[0].startsWith('cmg_')?'右侧':'')+'实测角差 '+f.measured_error_deg.toFixed(2)+'°'+(atLimit || ' · '+next);
  };
}
export function stageName(stage) {
  return '第 '+(stage.cycle+1)+' 轮 · '+(stage.kind==='rest'?'末尾保持':'目标 '+(stage.target+1));
}
export function legStatus(leg){
  if(!leg) return '未执行';
  if(!leg.complete) return '中途停止';
  if(leg.kind==='rest') return (leg.settled_s==null?'未达标':'精稳')+' · '+leg.hold_s.toFixed(1)+' s';
  if(leg.settled_s!=null) return leg.settled_s.toFixed(1)+' s';
  if(leg.window_short) return '窗口不足';
  return '未达精稳';
}
export async function fetchSequence(data,selected,keys,signal,previous){
  const pair={...selected,period:data.mission.period_s,sequence:true,measured:true};
  await Promise.all(keys.map(async key=>{
    const old=previous?.seed===selected.seed && previous[key];
    if(old?.frames){pair[key]=old;return;}
    const res=await fetch('/learning-v5/archives/'+data.id+'/momentum/'+selected.seed+'/'+key,{signal});
    if(!res.ok) throw new Error('未找到该组原始帧');
    const run=await res.json();
    if(run.seed!==selected.seed || run.strategy!==key || run.frames.length!==1+selected[key].elapsed_s/data.mission.sample_s)
      throw new Error('原始帧与选中样本不符');
    pair[key]={...selected[key],...run};
    if(key.startsWith('cmg_')) pair[key].limits=data.mission.timeline.map(stage=>cmgWindow(run,stage,data));
  }));
  return pair;
}
// Links always refer to a single archive sample. A batch mean has no
// unique native timestamp and must never seek an arbitrary spacecraft.
const seekMetric={
  peak_rpm:['rpm','最高轮速'],
  min_soc:['soc','最低荷电状态',true],
  guard_s:['guard','首次轮速保护'],
  cmg_peak_nm:['cmgTorque','CMG 峰值力矩'],
  gimbal_peak_rad_s:['cmgRate','最高框架速率'],
  steering:['cmgMargin','CMG 主用期间的最小奇异值',true],
  assist:['cmgAssist','低余量增速补偿峰值']
};
export function frameLink(cell,frame,title,signal,go,focus='acSeries') {
  const button=document.createElement('button');
  button.type='button';
  button.textContent=cell.textContent;
  button.title=title;
  button.setAttribute('aria-label',title+'，'+cell.textContent);
  button.onclick=()=>{
    if(signal){
      $('acSignal').value=signal;
      $('acSignal').onchange();
    }
    go(frame);
    $(focus).scrollIntoView({block:focus==='acBodies'?'start':'nearest'});
  };
  cell.replaceChildren(button);
}
function peakFrame(frames,key,read,minimum){
  let index=-1, value=minimum?Infinity:-Infinity;
  for(let i=0;i<frames.length;i++){
    const f=frames[i];
    if(key==='steering' && !f.cmg_active) continue;
    if(!i && (key==='cmg_peak_nm' || key==='guard_s')) continue;
    const next=read(f);
    if(minimum?next<value:next>value){
      index=i;
      value=next;
    }
  }
  return {index,value};
}
// Match the interval convention used by physical commands. A terminal
// sample alone does not contribute time to a held condition.
function conditionDuration(frames,condition){
  let start=-1, seconds=0;
  for(let i=0;i<frames.length-1;i++){
    const f=frames[i];
    if(condition(f)){
      if(start<0) start=i;
      seconds+=frames[i+1].seconds-f.seconds;
    }
  }
  return {start,seconds};
}
// Both runs start on wheels. Their first unequal grant is also the first
// different active actuator. Use grants, not requests blocked by the guard.
function handoverDifference(cases,keys,sampleS,reviewFrame){
  let first;
  for(const c of cases){
    const [a,b]=keys.map(k=>c[k].legs.flatMap(l=>l.switches.map(e=>e.seconds)));
    const end=Math.min(...keys.map(k=>c[k].elapsed_s));
    for(let i=0;i<Math.max(a.length,b.length);i++){
      if(a[i]===b[i]) continue;
      const t=Math.min(a[i]??Infinity,b[i]??Infinity);
      if(t<=end && (!first || t<first.t)) first={t,seed:c.seed};
      break;
    }
  }
  if(!first) return;
  const jump=document.createElement('button');
  jump.type='button';
  jump.id='acSwitchDiff';
  jump.textContent='首次切换差异 '+first.t+' s';
  jump.title='定位样本 '+first.seed+' 两组主用机构首次不同的原始帧';
  jump.setAttribute('aria-label',jump.textContent+'，'+jump.title);
  jump.onclick=()=>reviewFrame(first.seed,'cmgMode',Math.round(first.t/sampleS));
  return jump;
}
// Keep hardware and allocation effects separate. Compare the same
// unloading policy and only time the maneuvers that both sides settled.
function compareEquipment(cases,keys,metrics,paired,reviewFrame){
  const installation=keys[1]==='cmg_'+keys[0];
  const switching=['cmg_rla','cmg_cost','cmg_dynamic'].includes(keys[1]);
  const allocation=keys[0].startsWith('cmg_') && ['cmg_eco','cmg_joint'].includes(keys[1]);
  if(!installation && !allocation && !switching) return '';
  const used=cases.filter(c=>c[keys[1]].cmg_s>0).length;
  const detail=[switching?selectorNames(keys).reverse().join(' 相对'):allocation?(keys[1]==='cmg_joint'?'联合 PPO 相对':'节能规则相对')+(keys[0]==='cmg_eco'?'节能规则':'常规分配'):
    !used?'CMG 未接管':cases.length===1?'已用 CMG':'CMG 接管 '+used+'/'+cases.length+' 组'];
  if(paired.count){
    const seconds=paired.means[0]-paired.means[1];
    const duration=Math.abs(seconds)<0.005?'精稳用时相同':
      (seconds>0?'提前 ':'推迟 ')+Math.abs(seconds).toFixed(2)+' s 进入精稳';
    detail.push('共同达标 '+paired.count+' 段'+(paired.count>1?'，平均':'，')+duration);
  }else detail.push('无共同达标段');
  const comparable=cases.every(c=>!c[keys[0]].stopped && !c[keys[1]].stopped &&
    c[keys[0]].elapsed_s===c[keys[1]].elapsed_s);
  const note=document.createElement('span');
  if(comparable){
    const wh=metrics[0].total_wh-metrics[1].total_wh;
    const magnitude=Math.abs(wh);
    const amount=magnitude<0.01?(magnitude*1000).toFixed(2)+' mWh':magnitude.toFixed(3)+' Wh';
    const precision=0.00001;
    detail.push((cases.length>1?'每组平均':'全程')+(magnitude<precision?'耗电差 < 0.01 mWh':
      (wh>0?'少用 ':'多用 ')+amount));
    note.textContent=detail.join(' · ');
    // A small average saving can be the result of one unusually good slew.
    // Link to the strongest example running counter to the batch mean.
    const change=c=>c[keys[0]].total_wh-c[keys[1]].total_wh;
    const saved=cases.filter(c=>change(c)>=precision);
    const spent=cases.filter(c=>change(c)<=-precision);
    if(saved.length && spent.length){
      const opposite=wh>=0?spent:saved;
      const sample=opposite.reduce((a,b)=>Math.abs(change(a))>=Math.abs(change(b))?a:b);
      const jump=document.createElement('button');
      jump.id='acEnergyCase';
      jump.type='button';
      jump.textContent=opposite.length+'/'+cases.length+' 组'+(wh>=0?'多耗电':'更省电');
      jump.title='查看'+(wh>=0?'额外耗电':'节电')+'最多的样本 '+sample.seed+'，定位累计耗电末帧';
      jump.setAttribute('aria-label',jump.textContent+'，'+jump.title);
      jump.onclick=()=>reviewFrame(sample.seed,'allEnergy',c=>c[keys[1]].frames.length-1);
      note.append('，',jump);
    }
  }else note.textContent=detail.concat('不比较整程耗电').join(' · ');
  return note;
}
function wheelWarning(cases,keys,mission,read,reviewFrame){
  const limit=mission.spacecraft?.maxWheelSpeed;
  if(!Number.isFinite(limit)) return;
  let worst;
  for(const sample of cases){
    for(const [side,key] of keys.entries()){
      const margin=limit-sample[key].peak_rpm;
      if(margin<=(mission.guard_rpm??0) && (!worst || margin<worst.margin))
        worst={seed:sample.seed,key,side,margin};
    }
  }
  if(!worst) return;
  const {seed,key,side,margin}=worst;
  const name=document.querySelectorAll('#acBodies strong')[side].textContent;
  const jump=document.createElement('button');
  jump.id='acWheelLimit';
  jump.type='button';
  const distance=Math.abs(margin)<0.001?'< 0.001':Math.abs(margin).toFixed(3);
  const status=margin===0?'轮速已达上限':(margin>0?'轮速余量 ':'轮速超限 ')+distance+' r/min';
  jump.textContent=(cases.length>1?'样本 '+seed+' · ':'')+name+' · '+status;
  jump.title='定位轮速峰值原始帧，上限 '+limit+' r/min';
  jump.onclick=()=>reviewFrame(seed,'rpm',sample=>peakFrame(sample[key].frames,'peak_rpm',read,false).index);
  $('acOutcome').append(jump);
}
function legConsumption(cell,leg,trace,m,signals,go){
  const start=Math.round(leg.start_s/m.sample_s),end=Math.round(leg.end_s/m.sample_s);
  const {frames}=trace;
  const wh=signals.legEnergy.read(frames[end],end,frames,m);
  cell.textContent=wh.toFixed(4);
  frameLink(cell,end,'查看本段姿控耗电（Wh） · '+leg.end_s+' s','legEnergy',go);
  if(!leg.complete){
    const stop=document.createElement('small');
    stop.textContent='中途停止';
    cell.append(stop);
  }
  if(frames[0].cmg_active==null) return;
  // A command applies from its timestamp until the following sample.
  // A CMG already active at the boundary need not have a new switch event.
  let first=-1, active=0;
  for(let i=start;i<end;i++){
    if(!frames[i].cmg_active) continue;
    if(first<0) first=i;
    active++;
  }
  const duty=document.createElement('small');
  duty.textContent=active?'CMG '+(active*m.sample_s).toFixed(1)+' s':'飞轮主用';
  if(first>=0) frameLink(duty,first,'查看本段首次 CMG 主用 · '+frames[first].seconds+' s','cmgMode',go);
  cell.append(duty);
}
export function sequenceStats(data,pair,row,go,keys,fmt,signals,{reviewMiss,reviewFrame,legEnergy}){
  const batch=$('acScope').value==='batch', ev=data.evaluation;
  const cost=data.mission.handover_cost;
  const dynamic=!!data.settings.dynamic_cost;
  const columns=cost?['cmg_cadence','cmg_rla','cmg_cost',...(dynamic?['cmg_dynamic']:[])]:keys;
  const get=k=>(batch?ev:pair)[k];
  const metrics=keys.map(get), overview=columns.map(get);
  const mixed=!keys[0].startsWith('cmg_') && keys[1].startsWith('cmg_');
  const stops=columns.map((k,i)=>{
    const arm=pair[k];
    const label=data.mission.switching?selectorNames(columns)[i]:mixed?(i?'CMG + 飞轮':'仅飞轮'):sequenceLabels[k];
    return arm.stop_reason?label+' · '+arm.elapsed_s+' s '+(arm.stop_reason==='battery'?'电量耗尽':'飞轮超速'):'';
  }).filter(Boolean);
  $('acOutcome').textContent=batch?(cost?'':'全序列达标 · '+metrics.map(r=>r.success+' / '+ev.count).join(' 对 ')):
    stops.join('，')||'样本 '+pair.seed+' · '+(overview.every(r=>r.success)?'均完成精稳指向':'有未达标段，点达标段数查看');
  const cases=batch?data.cases:[pair];
  const paired=matchedTimes(cases,keys);
  const delta=compareEquipment(cases,keys,metrics,paired,reviewFrame);
  if(delta && cost){
    const jump=handoverDifference(cases,keys,data.mission.sample_s,reviewFrame);
    if(jump) delta.append(' · ',jump);
  }
  if(delta) $('acOutcome').append(delta);
  wheelWarning(cases,keys,data.mission,signals.rpm.read,reviewFrame);
  const main=[
    ['段末 RMS（°）','leg_tail_rms_deg',4],['峰值轮速（r/min）','peak_rpm',batch?1:2],
    ['姿控耗电（Wh）','total_wh',4],['最低荷电状态（%）','min_soc',2,100],
    ['累计奖励','score',2]
  ];
  const detail=[
    ...(cost?main.filter(([,name])=>!['total_wh','score'].includes(name)):[]),
    ['各自达标段用时（s）','settle_mean_s',1],['轮速保护（s）','guard_s',1],
    ['末帧轮组动量（N·m·s）','final_h_nms',3],['卸载投影冲量（N·m·s）','impulse_nms',4],
    ...(keys.some(k=>k.startsWith('cmg_'))?[
      ['CMG 主用（s）','cmg_s',1],['CMG 峰值（N·m）','cmg_peak_nm',3],
      ['框架峰值（rad/s）','gimbal_peak_rad_s',4],...(!cost?[['切换次数','switch_count',batch?1:0]]:[]),
      ['框架超速（s）','gimbal_over_s',1],['CMG 耗电（Wh）','cmg_wh',4],
      ...(!batch?[
        ['框架电机触限（s）','motor_limit_s',1],
        ['主用期最小奇异值（N·m·s）','steering',3],
        ['主用期余量 < 1 N·m·s（s）','weak_s',1],
        ...(data.mission.allocation && keys.some(k=>pair[k].frames.some(f=>f.cmg_share_relief>0))
          ?[['低余量增速补偿峰值（百分点）','assist',2]]:[])
      ]:[])
    ]:[]),
    ['磁卸载通电（s）','active_s',1],['线圈耗电（Wh）','coil_wh',4],['飞轮耗电（Wh）','energy_wh',4]
  ];
  const item=([label,key,d,scale=1])=>{
    const tr=row([label,...metrics.map((r,j)=>
      r[key]==null || (/^(cmg_|gimbal_|switch_count)/.test(key) && !keys[j].startsWith('cmg_'))
        ?'—':fmt(r[key]*scale,d))]);
    if(!batch && key==='active_s'){
      keys.forEach((arm,j)=>{
        const frames=pair[arm].frames;
        const start=frames.findIndex((f,i)=>i>0 && f.coil_w>1e-12);
        const cell=tr.cells[j+1];
        if(start>=0) frameLink(cell,start,'首次磁卸载通电区间结束 · '+frames[start].seconds+' s','coil',go);
        else cell.textContent=arm.endsWith('baseline')?'已关闭':'未通电';
      });
      return tr;
    }
    if(!batch && (key==='weak_s' || key==='motor_limit_s')){
      const motor=key==='motor_limit_s';
      const threshold=data.cmg.max_motor_nm;
      const condition=motor?f=>signals.cmgMotor.read(f)>=threshold-1e-10:f=>f.cmg_active && f.cmg_steering_margin<1;
      const label=motor?'框架电机首次达到 '+threshold+' N·m':'首次低于 1 N·m·s';
      keys.forEach((arm,j)=>{
        if(!arm.startsWith('cmg_') || (!motor && !metrics[j].cmg_s)) return;
        const frames=pair[arm].frames;
        if(motor && (!Number.isFinite(threshold) || !frames[0].cmg_ug_nm)) return;
        const {start,seconds}=conditionDuration(frames,condition);
        const cell=tr.cells[j+1];
        cell.textContent=fmt(seconds,d);
        if(start>=0) frameLink(cell,start,label+' · '+frames[start].seconds+' s',motor?'cmgMotor':'cmgMargin',go);
      });
      return tr;
    }
    if(batch || !seekMetric[key] || !signals?.[seekMetric[key][0]]) return tr;
    const [signal,title,minimum]=seekMetric[key];
    const spec=signals[signal];
    keys.forEach((arm,j)=>{
      if(spec.cmgOnly && !arm.startsWith('cmg_')) return;
      if(key==='guard_s' && !metrics[j].guard_s) return;
      const frames=pair[arm].frames;
      const {index,value}=peakFrame(frames,key,spec.read,minimum);
      if(index<0) return;
      const cell=tr.cells[j+1];
      if(key==='steering' || key==='assist') cell.textContent=fmt(value,d);
      if(key==='assist' && !value) return;
      frameLink(cell,index,'定位到'+title+' · '+frames[index].seconds+' s',signal,go);
    });
    return tr;
  };
  const settled=row(['精稳达标段',...overview.map(r=>r.passed+' / '+r.leg_count)]);
  columns.forEach((branch,j)=>{
    if(!cases.some(c=>c[branch].legs.some(l=>l.kind==='slew' && l.settled_s==null))) return;
    const cell=settled.cells[j+1], jump=document.createElement('button');
    jump.type='button';
    jump.textContent=cell.textContent;
    jump.title=batch?'定位本批首个未达标段':'定位当前样本下一未达标段';
    jump.setAttribute('aria-label',(data.mission.switching?selectorNames(columns)[j]:sequenceLabels[branch])+'，'+jump.textContent+'，'+jump.title);
    jump.onclick=()=>reviewMiss(cases,branch);
    cell.replaceChildren(jump);
  });
  const table=$('acStats').closest('table');
  if(cost){
    // The current pair controls the charts, never the denominator of this table.
    const common=matchedTimes(cases,columns);
    const values=(label,key,d)=>{
      const tr=row([label,...overview.map(r=>fmt(r[key],d))]);
      if(dynamic && ['necessary_count','partial_count','low_return_count'].includes(key)) tr.classList.add('acKind');
      return tr;
    };
    table.tHead.replaceChildren(row(['指标',...selectorNames(columns)],'th'));
    $('acStats').replaceChildren(
      ...(batch?[row(['全序列达标',...overview.map(r=>r.success+' / '+ev.count)])]:[]),
      settled,
      row(['精稳达标率',...overview.map(r=>fmt(100*r.passed/r.leg_count,1)+'%')]),
      row(['收敛用时（s）',...common.means.map(v=>fmt(v,2))]),
      values('切换次数','switch_count',batch?1:0),
      ...(dynamic?[
        values('必要交接','necessary_count',batch?1:0),
        values('部分收益','partial_count',batch?1:0),
        values('疑似无效往返','low_return_count',batch?1:0)
      ]:[]),
      values('姿控耗电（Wh）','total_wh',4),
      values('扣分前奖励','score_before_cost',2),
      values('切换扣分','switch_penalty',2),
      values('累计奖励','score',2));
    if(dynamic){
      for(const tr of table.rows) [...tr.cells].forEach((cell,i)=>{
        cell.classList.toggle('acUnpaired',i>0 && !keys.includes(columns[i-1]));
      });
    }
    table.dataset.left=keys[0];
    table.dataset.right=keys[1];
  }else{
    $('acStats').replaceChildren(
      settled,
      row(['共同达标段用时（s）',...paired.means.map(v=>fmt(v,1))]),
      ...main.map(item));
  }
  if(overview.some(r=>r.stopped)){
    $('acStats').append(row(['提前停止',...overview.map(r=>batch?r.stopped+' 组':r.stopped?r.elapsed_s+' s':'无')]));
  }
  $('acDriveStats').replaceChildren(...detail.map(item));
  const m=data.mission;
  $('acCriterion').textContent='段末误差 ≤ '+m.angle_deg+'°、角速度 ≤ '+m.rate_dps+'°/s，连续保持 '+m.hold_s+
    ' 秒。'+(dynamic?'收敛用时只取四组均达标的段。四组统一按动态代价计分。同一目标下切回时，若机动进展未超过测量容差，标为疑似无效往返。':cost?'用时取三组均达标的机动段。每次实际切换扣 '+cost.points+' 分。':'')+(delta?'':paired.count?'平均用时取双方均达标的 '+paired.count+' 段。':'没有共同达标段。')+
    (settled.querySelector('button')?(batch?'点带下划线的达标段数，定位本批首个未达标段。':'点达标段数，逐个查看未达标段的末帧。'):'')+
    (overview.some(r=>r.stopped)?'提前停止时能耗计至各自末帧。':'')+
    (keys.includes('cmg_learned') && !keys.some(k=>k==='cmg_joint' || k==='cmg_eco') &&
      metrics.every(r=>r.active_s===0)?'两侧线圈均未通电，磁卸载未参与本次控制。':'')+
    (m.rest_s?(m.hold_history?'末尾保持沿用上段连续在限时间，不计入机动段数。':'旧归档的末尾保持单独计时。'):'');
  $('acLegTimingHint').hidden=legEnergy;
  $('acLegReference').textContent=data.mission.switching?'点机构名称和时刻，定位到实际切换帧。':'纯飞轮的时间下限根据段初角动量和电机限矩估算。';
  $('acLegEnergyHint').hidden=!legEnergy;
  $('acLegDutyHint').hidden=!keys.some(k=>k.startsWith('cmg_'));
  $('acCmgBound').hidden=legEnergy || $('acLegDutyHint').hidden;
  $('acLegStats').replaceChildren(...m.timeline.map((stage,i)=>{
    const legs=keys.map(k=>pair[k].legs[i]);
    const limits=keys.map(k=>pair[k].limits?.[i]);
    const short=limits.map((limit,j)=>limit && limit.seconds>(stage.end-stage.start)*m.period_s && legs[j]?.complete);
    const tr=row(['',...legs.map((leg,j)=>short[j]?'窗口不足':legStatus(leg))]);
    const jump=document.createElement('button');
    jump.type='button';
    jump.textContent=stageName(stage);
    jump.disabled=!legs.some(Boolean);
    jump.onclick=()=>{go(stage.start*m.period_s/m.sample_s+1);($('acPhase').hidden?$('acBodies'):$('acPhase')).scrollIntoView({block:'nearest'});};
    tr.cells[0].append(jump);
    legs.forEach((item,k)=>{
      if(!item) return;
      if(legEnergy) return legConsumption(tr.cells[k+1],item,pair[keys[k]],m,signals,go);
      const missed=item.settled_s==null;
      // A successful hold may have inherited dwell from the previous slew.
      const at=missed?item.end_s:item.start_s+Math.max(item.settled_s,m.sample_s);
      frameLink(tr.cells[k+1],Math.round(at/m.sample_s),
        (missed?'定位到段末':'定位到进入精稳的原始帧')+' · '+at+' s','rate',go,'acBodies');
      const tip=document.createElement('small');
      if(stage.kind==='rest' && !(dynamic && item.switches.length)) return;
      const limit=limits[k];
      tip.textContent=limit?(short[k]?limit.axis+' 轴下限约 '+limit.seconds.toFixed(1)+' s':'切换 '+item.switches.length+' 次'):
        '下限 '+item.lower_bound_s.toFixed(1)+' s';
      if(data.mission.switching && item.switches.length){
        const times=short[k]?document.createElement('small'):tip;
        if(short[k]) tip.append(times);
        times.className='acSwitchTimes';
        times.replaceChildren(...item.switches.map(event=>{
          const point=document.createElement('span');
          const name=event.reason==='slew'?'CMG':'飞轮';
          point.textContent=name+' '+event.seconds+' s';
          const index=Math.round(event.seconds/m.sample_s);
          const arm=pair[keys[k]];
          const grade=dynamic?handoverCaption(arm.actions[arm.frames[index].decision]?.handover):'';
          frameLink(point,index,'定位到'+name+'接管的原始帧'+(grade?' · '+grade:''),'cmgMode',go,'acHandovers');
          return point;
        }));
      }
      if(short[k]){
        const explanation=document.createElement('small');
        explanation.textContent='需 '+limit.delta.toFixed(1)+'，CMG 至多 '+limit.room.toFixed(1)+' N·m·s';
        tip.append(explanation);
      }
      tr.cells[k+1].append(tip);
    });
    return tr;
  }));
}
