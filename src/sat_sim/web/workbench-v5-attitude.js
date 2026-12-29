// Inertial pointing is a separate task family. Its native sample clock is
// independent of the imaging scheduler's event/decision grid.
import { setSequence, legOptions, sequenceLabels, cmgPairs, handoverLabel, switchMarkers, actuatorPanel, fetchSequence, stageName, sequenceStats, frameLink, wheelReaction, totalReaction } from './workbench-v5-momentum.js';
const $ = id => document.getElementById(id);
export const isAttitude = task => task==='attitude' || task==='robust_attitude' || task==='momentum';
const noiseFields = {attitude_sigma_deg:$('acNoise'),gyro_sigma_dps:$('acGyro'),disturbance_mnm:$('acLoad')};
export const attitudeNoise = () => Object.fromEntries(Object.entries(noiseFields).map(([key,f])=>[key,f.valueAsNumber]));
function describeNoise(cfg) {
  return '姿态 '+cfg.attitude_sigma_deg+'° · 陀螺 '+cfg.gyro_sigma_dps+'°/s · 外扰≤'+cfg.disturbance_mnm+'\u00a0mN·m';
}
for (const field of Object.values(noiseFields)) {
  field.oninput=()=>$('acNoisePreview').textContent=Object.values(noiseFields).every(f=>f.validity.valid)
    ?describeNoise(attitudeNoise()):'请检查取值范围';
  field.oninvalid=()=>$('acUncertainty').open=true;
}
const colors = ['#ffc87b','#83e5cf'];
const fmt = (n,d=3) => n==null?'—':Math.abs(n)>0 && Math.abs(n)<10**(-d)
  ? n.toExponential(1).replace('e-','e−') : n.toFixed(d);
const norm = v => Math.hypot(...v);
const sum = v => v.reduce((a,b)=>a+b,0);
const targetLabel = ([r,p,y]) => '滚转 '+r+'° · 俯仰 '+p+'° · 偏航 '+y+'°';
const angles = ['acRoll','acPitch','acYaw'].map($);
const setupButton=$('acExpand');
export function compactTraining(active=true) {
  setupButton.setAttribute('aria-expanded',String(!active));
  setupButton.textContent=active?'新建训练':'收起训练';
}
setupButton.onclick=()=>{
  const closing=setupButton.getAttribute('aria-expanded')==='true';
  for (const id of ['hint','cadence']) {
    const field=$(id);
    if(closing){
      field.dataset.draft=field.textContent;
      field.textContent=field.dataset.replay??field.textContent;
    }else{
      field.dataset.replay=field.textContent;
      field.textContent=field.dataset.draft??field.textContent;
    }
  }
  compactTraining(closing);
};
export function attitudeTarget() {
  const [roll_deg,pitch_deg,yaw_deg] = angles.map(input=>input.valueAsNumber);
  return {roll_deg,pitch_deg,yaw_deg};
}
for (const field of angles) {
  field.oninput=()=>$('acPreview').textContent=targetLabel(angles.map(e=>e.value||'—'));
  field.oninvalid=()=>$('acTargetSetup').open=true;
}

const options = {
  momentum:legOptions,
  attitude:[[30,'120 秒'],[45,'180 秒'],[60,'240 秒']],
  mission:[[10,'10 分钟'],[30,'30 分钟'],[60,'1 小时']]
};
const saved = {momentum:['75','30'],attitude:['45','120'],mission:['30','12']};
let current;
export function configureTask(isAttitude, target, noise, sequenceGoals) {
  const sequence=$('task').value==='momentum';
  const robust=sequence || $('task').value==='robust_attitude';
  $('acUncertainty').hidden=!robust;
  for (const [key,field] of Object.entries(noiseFields)) {
    field.disabled=!robust;
    if (noise) field.value=noise[key];
  }
  $('acNoise').oninput();
  const next=sequence?'momentum':isAttitude?'attitude':'mission';
  if (next!==current) {
    if (current) saved[current]=[$('steps').value,$('episodes').value];
    current=next;
    $('steps').replaceChildren(...options[next].map(([id,label])=>new Option(label,id)));
    [$('steps').value,$('episodes').value]=saved[next];
    $('acTargetSetup').hidden=!isAttitude;
    for(const field of angles) field.disabled=!isAttitude || sequence;
  }
  if (target && !sequence) angles.forEach((field,i)=>field.value=target[i]);
  angles[0].oninput();
  setSequence(sequence,sequenceGoals);
}

function mrpQuaternion(sigma) {
  const n=sigma.reduce((a,v)=>a+v*v,0);
  return [(1-n)/(1+n),...sigma.map(v=>2*v/(1+n))];
}
// Opposite quaternion signs encode one attitude. The shorter chord
// also stays accurate for near-identical goals, including wrapped yaw.
function targetTurn(m,stage) {
  if(!stage || m.timeline[stage].kind!=='slew' || !m.targets_mrp) return null;
  const a=mrpQuaternion(m.targets_mrp[m.timeline[stage-1].target]);
  const b=mrpQuaternion(m.targets_mrp[m.timeline[stage].target]);
  const chord=Math.min(...[-1,1].map(sign=>norm(a.map((x,i)=>x+sign*b[i]))));
  return +(4*Math.asin(chord/2)*180/Math.PI).toFixed(2);
}

// Project body axes into a shared fixed inertial view. sigma_BN is passive;
// rotate each body vertex by the inverse DCM. Dimensions are illustrative.
export function spacecraft(canvas, actual, target, ink) {
  const ctx=canvas.getContext('2d'), w=canvas.width, h=canvas.height;
  ctx.clearRect(0,0,w,h);
  ctx.save();
  ctx.translate(w/2,h/2);
  function projection(sigma) {
    const [q,x,y,z]=mrpQuaternion(sigma);
    return ([a,b,c])=>{
      const u=2*(y*c-z*b),v=2*(z*a-x*c),t=2*(x*b-y*a);
      const i=a+q*u+y*t-z*v,j=b+q*v+z*u-x*t,k=c+q*t+x*v-y*u;
      return [25*(.8*i+.6*j),-25*(-.36*i+.48*j+.8*k),.48*i-.64*j+.6*k];
    };
  }
  function trace(pts,stroke,fill,weight=2) {
    ctx.beginPath();
    pts.forEach(([x,y],i)=>i?ctx.lineTo(x,y):ctx.moveTo(x,y));
    if (pts.length>2) ctx.closePath();
    if (fill) {ctx.fillStyle=fill;ctx.fill();}
    ctx.strokeStyle=stroke;
    ctx.lineWidth=weight;
    ctx.stroke();
  }
  const project=projection(actual), ghost=projection(target);
  const faces=[];
  function box(center,extent,palette,border) {
    const pts=Array.from({length:8},(_,i)=>center.map((c,j)=>c+((i>>j)&1?1:-1)*extent[j]));
    const order=[[0,2,6,4],[1,5,7,3],[0,4,5,1],[2,3,7,6],[0,1,3,2],[4,6,7,5]];
    for(const [id,f] of order.entries()) {
      const corners=f.map(i=>project(pts[i]));
      const z=sum(corners.map(p=>p[2]))/4;
      if(z>=project(center)[2]) faces.push({z,draw:()=>trace(corners,border,palette[id],1.6)});
    }
  }
  for(const sign of [-1,1]) {
    for(let i=0;i<4;i++) {
      box([sign*(1.77+i*1.04),0,0],[.49,1.06,.065],
        ['#31597c','#567eaf','#204563','#618bbc','#193b63','#265183'],'#89a9cd');
      const x=sign*(1.77+i*1.04);
      for (const z of [-.066,.066]) {
        const verts=[[x,-1,z],[x,1,z]].map(project);
        faces.push({z:sum(verts.map(p=>p[2]))/2,draw:()=>trace(verts,'#8aaacd77',null,1)});
      }
    }
  }
  box([0,0,0],[1.19,1.24,1.10],['#7992ad','#c6d8e8','#869eb1','#acbecb','#987a49','#ddba6e'],'#e1eff9');
  box([0,0,1.31],[.48,.48,.21],['#17293b','#334961','#34516d','#8ca5b9','#1b2d43','#132538'],'#ddedfb');
  faces.sort((a,b)=>a.z-b.z).forEach(item=>item.draw());
  const projected=project([0,0,3.25]);
  trace([[0,0],projected],ink,null,3);
  ctx.fillStyle=ink;
  ctx.beginPath();ctx.arc(projected[0],projected[1],5,0,Math.PI*2);ctx.fill();
  ctx.setLineDash([8,6]);
  trace([[-5.4,-1,0],[5.4,-1,0],[5.4,1,0],[-5.4,1,0]].map(ghost),'#e8f6fd99',null,2.2);
  trace([[0,0],ghost([0,0,3.25])],'#e8f6fdc0',null,2.2);
  ctx.restore();
}

const signals={
  angle:{read:f=>f.error_deg,log:true,gate:'angle_deg'},
  rate:{read:f=>f.rate_dps,log:true,gate:'rate_dps'},
  torque:{read:f=>norm(f.torque_nm)},power:{read:f=>sum(f.wheel_w)},
  rpm:{read:f=>Math.max(...f.wheel_rad_s.map(Math.abs))*30/Math.PI},
  clipped:{read:f=>Number(f.motor_nm.some(x=>Math.abs(x)>=0.2-1e-10)),binary:true},
  guard:{read:f=>Number(f.speed_limited.some(Boolean)),binary:true},
  measured:{read:f=>f.measured_error_deg,log:true,gate:'angle_deg'},
  disturbance:{read:f=>1000*norm(f.disturbance_nm)},
  wanted:{read:f=>Math.max(...f.request_nm.map(Math.abs))},
  momentum:{read:f=>f.momentum_nms},magnetic:{read:f=>1000*norm(f.magnetic_nm)},
  coil:{read:f=>f.coil_w},dipole:{read:f=>norm(f.dipole_am2)},impulse:{read:f=>f.impulse_nms},
  scale:{read:f=>f.rate_scale},
  drive:{read:(...args)=>norm(totalReaction(...args)??[0]),interval:true},
  rwReaction:{read:(...args)=>norm(wheelReaction(...args)??[0]),interval:true},
  cmgShare:{read:f=>100*f.cmg_wheel_share,cmgOnly:true,stepped:true,
    hint:'显示请求的增速权重。它只在 CMG 主用时生效，保护可能改变最终采用值。实际出力见反力矩。'},
  cmgAssist:{read:f=>100*f.cmg_share_relief,cmgOnly:true,stepped:true,
    hint:'预计转向余量偏低时，恢复一部分飞轮增速权重。这里只计转向保护额外增加的百分点。展开原始帧可对照请求和采用值。'},
  cmgCruise:{read:f=>norm(f.cmg_cruise_rad_s??[0]),cmgOnly:true,stepped:true,
    hint:'四个框架利用转向矩阵零空间调整朝向的附加速率向量模长。实际转速见最高框架速率。'},
  cmgExtra:{read:f=>f.cmg_extra_nm??0,cmgOnly:true,stepped:true,
    hint:'在 0.34 N·m 基础上额外分给陀螺耦合的预算，最多增加 0.04 N·m。电机限矩仍为 0.4 N·m。'},
  cmgMargin:{read:f=>f.cmg_steering_margin??0,cmgOnly:true,
    hint:'转向余量取转向矩阵最小奇异值。越接近零，越难沿最弱方向出力。小于 1 N·m·s 的时段用于复查，不改变精稳判据。'},
  cmgNull:{read:f=>norm(f.cmg_null_rad_s??[0]),cmgOnly:true,stepped:true,
    hint:'四台框架为改善转向余量而额外分配的速率指令向量长度。实际转速见最高框架速率。'},
  cmgDeflect:{read:f=>norm(f.cmg_guard_rad_s??[0]),cmgOnly:true,stepped:true,
    hint:'为保留转向余量而修正的四台框架速率指令的向量长度。产生的力矩差由飞轮在限幅内补偿。'},
  cmgCut:{read:f=>f.cmg_scale_cut??0,cmgOnly:true,stepped:true,
    hint:'为保留转向余量而从调姿增益系数中额外扣减的量。零表示本帧未额外减速。'},
  cmgOpposition:{read:(f,...args)=>{
    const rw=wheelReaction(f,...args);
    if(!rw || !f.cmg_torque_nm) return 0;
    const total=rw.map((w,i)=>w+f.cmg_torque_nm[i]);
    return Math.max(0,(norm(rw)+norm(f.cmg_torque_nm)-norm(total))/2);
  },interval:true,cmgOnly:true,hint:'取两组反力矩模长之和与合反力矩模长之差的一半。方向完全相反时，等于较小的一组力矩。'},
  cmgTorque:{read:f=>f.cmg_torque_nm?norm(f.cmg_torque_nm):0,interval:true,cmgOnly:true},
  cmgMotor:{read:f=>Math.max(...(f.cmg_ug_nm??[0]).map(Math.abs)),cmgOnly:true,stepped:true,
    hint:'显示四台框架电机中最大的指令绝对值。到达限矩时，电机仍可出力。逐台正负方向见原始帧。'},
  cmgRate:{cmgOnly:true,read:f=>f.cmg_rate_rad_s?Math.max(...f.cmg_rate_rad_s.map(Math.abs)):0},
  cmgH:{cmgOnly:true,read:f=>f.cmg_h_nms?norm(f.cmg_h_nms):0},
  cmgMode:{cmgOnly:true,read:f=>Number(!!f.cmg_active),binary:true},
  cmgRequest:{cmgOnly:true,read:f=>Number(!!f.cmg_requested),binary:true,
    hint:'保持期内可更新请求。保持期满后采用最新请求，实际切换时刻看「主用执行机构」。'},
  cmgPower:{cmgOnly:true,read:f=>f.cmg_w??0},allPower:{read:f=>sum(f.wheel_w)+f.coil_w+(f.cmg_w??0)},
  allEnergy:{read:f=>f.energy_wh+f.coil_wh+(f.cmg_wh??0),
    hint:'从起始帧累计飞轮、磁力矩器及已装机 CMG 的耗电，包含待机功耗。'},
  legEnergy:{byStage:true,read:(f,i,frames,m)=>{
    const base=Math.round(m.timeline[f.stage].start*m.period_s/m.sample_s);
    return signals.allEnergy.read(f)-signals.allEnergy.read(frames[base]);
  },hint:'每段从零累计飞轮、磁力矩器和 CMG 的耗电。交界帧显示上一段总量，下一帧显示新一段首个采样区间的耗电。'},
  energy:{read:f=>f.energy_wh},soc:{read:f=>100*f.soc}
};
function seriesSpec(key,m){
  const signal=signals[key];
  if(m.switching && (key==='cmgMode' || key==='cmgRequest')) return {...signal,actuator:true};
  if(!m.timeline || !['power','coil','cmgPower','allPower'].includes(key)) return signal;
  if(!m.motor_work){
    if(key==='allPower' || key==='power')
      return {...signal,hint:'旧版归档沿用当时的飞轮瞬时功率。'};
    return signal;
  }
  const hint=(key==='allPower'?'合计各执行机构。':'')+'显示游标前 '+m.sample_s+' s 的平均功率，起始帧暂无读数。';
  return {...signal,hint,interval:true,preceding:true};
}
function chart(id,signal,mission,traces,go) {
  const svg=$(id), width=Math.max(240,svg.clientWidth), left=48, span=width-left-8;
  svg.setAttribute('viewBox','0 0 '+width+' 110');
  const sets=traces.map(({frames})=>signal.cmgOnly && !frames[0].cmg_h_nms?[]:
    frames.map((f,i)=>signal.read(f,i,frames,mission)));
  const values=sets.flat(), gate=mission[signal.gate];
  // The handover is decided on the measured angle. Dwell is judged on
  // the true error shown in the upper chart, not on these measurements.
  const thresholds=signal.handover?[signal.handover.enter_deg,signal.handover.leave_deg]:[];
  const transform=x=>signal.log?Math.log10(Math.max(1e-5,x)):x;
  const min=signal.log?-5:signal.binary?0:Math.min(...values);
  const max=signal.log?Math.max(0,Math.ceil(transform(Math.max(...values,...thresholds)))):signal.binary?1:Math.max(...values);
  const size=Math.max(...sets.map(s=>s.length))-1;
  const x=i=>left+span*i/Math.max(1,size);
  const y=v=>96-(transform(v)-min)*82/Math.max(max-min,1e-10);
  const tick=v=>signal.actuator?(v?'CMG':'飞轮'):signal.log?(v===min?'≤1e−5':String(10**v)):fmt(v,2);
  const labels=[[14,tick(max)],[96,tick(min)]];
  if(gate) labels.push([y(gate),String(gate)+'°'+(signal.gate==='rate_dps'?'/s':'')]);
  const grid=labels.map(([pos,label],i)=>
    '<path stroke="'+(i===2?'#889fb9':'#263e53')+'" stroke-dasharray="'+(i===2?'4 4':'none')+'" d="M'+left+' '+pos+'h'+span+'"/>'+
    '<text x="2" y="'+(pos+4)+'" font-size="11" fill="#b4c8da">'+label+'</text>').join('');
  const gates=thresholds.map((v,i)=>
    '<path data-cmg-gate="'+v+'" stroke="#b4c8da" stroke-dasharray="'+(i?'2 4':'9 4')+'" d="M'+left+' '+y(v)+'h'+span+'"/>').join('');
  const vertex=(index,value)=>x(index).toFixed(2)+','+y(value).toFixed(2);
  const curves=sets.map((s,i)=>{
    const style='" stroke="'+colors[i]+'" stroke-width="'+(i?1.8:2.4)+'" fill="none" stroke-linejoin="round"/>';
    if(signal.byStage){
      // The shared boundary is the previous leg's last telemetry frame.
      // Leave a gap so a reset is never drawn as a discharge reversal.
      const frames=traces[i].frames;
      return '<path d="'+s.map((v,j)=>
        (!j || frames[j].stage!==frames[j-1].stage?'M':'L')+vertex(j,v)
      ).join('')+style;
    }
    return '<polyline points="'+s.map((v,j)=>{
      if(signal.interval && !j) return '';
      // Interval power belongs to (t-dt,t]. Commands remain left-held.
      if(signal.preceding) return vertex(j-1,v)+' '+vertex(j,v);
      return ((signal.binary || signal.stepped) && j?vertex(j,s[j-1])+' ':'')+vertex(j,v);
    }).join(' ')+style;
  }).join('');
  // Shade intervals driven by the right-hand CMG controller, including a
  // final partial band when protection terminates the trace during a slew.
  const right=traces[1].frames;
  const bands=[];
  if(right[0].cmg_active!=null && !signal.binary){
    let start=null;
    right.forEach((frame,j)=>{
      if(frame.cmg_active && start==null) start=j;
      if(start!=null && (!frame.cmg_active || j===right.length-1)){
        bands.push('<rect x="'+x(start)+'" y="12" width="'+(x(j)-x(start))+'" height="84" fill="#74e7cc" opacity=".09"/>');
        start=null;
      }
    });
  }
  svg.innerHTML=bands.join('')+grid+gates+curves+'<line y1="6" y2="104" stroke="#eef8ffb0"/>'+colors.map(c=>'<circle r="3.2" fill="'+c+'"/>').join('');
  const cursor=svg.querySelector('line'),dots=svg.querySelectorAll('circle');
  // Click clientX is rounded down in Chrome. One CSS pixel can represent
  // several native frames on a phone. Keep the unrounded pointer coordinate.
  let point;
  svg.onpointerdown=e=>{point=e.clientX;};
  svg.onpointercancel=()=>{point=null;};
  svg.onclick=e=>{
    const client=point!=null && Math.abs(point-e.clientX)<=1 ? point : e.clientX;
    point=null;
    const local=new DOMPoint(client,e.clientY).matrixTransform(svg.getScreenCTM().inverse());
    go(Math.round((local.x-left)*size/span));
  };
  return i=>{
    cursor.setAttribute('x1',x(i));
    cursor.setAttribute('x2',x(i));
    dots.forEach((dot,k)=>{
      dot.style.display=i>=sets[k].length || (signal.interval && !i)?'none':'';
      if(i>=sets[k].length) return;
      dot.setAttribute('cx',x(i));
      dot.setAttribute('cy',y(sets[k][i]));
    });
  };
}

const statFields = [
  ['末段误差 RMS（°）','tail_rms_deg',5], ['平均误差（°）','mean_error_deg',3],
  ['力矩 RMS（N·m）','torque_rms_nm',4], ['峰值力矩（N·m）','torque_peak_nm',4],
  ['飞轮耗电（Wh）','energy_wh',4], ['累计奖励','score',2]
];
const wheelFields = [
  ['力矩限幅（s）','saturated_s',2],['峰值轮速（r/min）','peak_rpm',2],
  ['轮速保护（s）','guard_s',2],['轮速饱和（s）','speed_saturated_s',2]
];
function violation(frame,mission) {
  const reason=[frame.error_deg>mission.angle_deg?'角差':'',frame.rate_dps>mission.rate_dps?'角速度':''].filter(Boolean).join('和');
  return reason+'超限';
}
function missedHold(run,mission) {
  const end=run.frames.at(-1);
  if (!end.inside) return '末帧'+violation(end,mission);
  const start=run.frames.findLastIndex(f=>!f.inside)+1;
  return '连续达标 '+(end.seconds-run.frames[start].seconds).toFixed(1)+' / '+mission.hold_s+' s';
}
function statistics(data,pair,row,go,keys) {
  const batch=$('acScope').value==='batch', ev=data.evaluation;
  const metrics=batch?ev:pair;
  const robust=data.task==='robust_attitude';
  const matched=[data,...data.holdouts].filter(p=>keys.every(k=>p[k].settled_s!=null));
  const settled=keys.map(k=>batch && !robust?ev[k].paired_settled_s:metrics[k].settled_s);
  const delta=batch && matched.length
    ? sum(matched.map(p=>p[keys[0]].settled_s-p.learned.settled_s))/matched.length
    : settled[0]-settled[1];
  const gap=Math.abs(delta)<.05?'同时收敛':
    (robust?'鲁棒 PPO ':'PPO ')+(delta>0?'提前 ':'晚 ')+Math.abs(delta).toFixed(1)+' 秒';
  $('acOutcome').textContent=batch
    ? (matched.length?'共同收敛 '+matched.length+' 组 · '+gap:'无共同收敛样本，无法比较用时')
    : '样本 '+pair.seed+' · '+(settled.includes(null)?'未全部收敛':gap);
  if(robust && !batch && settled.includes(null)) {
    const labels=document.querySelectorAll('#acBodies strong');
    const reasons=keys.map((k,i)=>settled[i]==null
      ?labels[i].textContent+' '+missedHold(pair[k],data.mission):'').filter(Boolean);
    $('acOutcome').textContent='样本 '+pair.seed+' · '+reasons.join('，');
  }
  const count=k=>batch?metrics[k].settled_count+' / '+ev.count:pair[k].settled_s==null?'未收敛':'已收敛';
  const time=row(['收敛时间（s）',...settled.map(t=>t==null?'—':fmt(t,1))]);
  const jump=(cell,frame,title,signal)=>frameLink(cell,frame,title+' · '+frame*data.mission.sample_s+' s',signal,go);
  if(!batch) settled.forEach((t,i)=>{
    if(t!=null) jump(time.cells[i+1],Math.round(t/data.mission.sample_s),'定位到收敛原始帧');
  });
  const rows=[...statFields,...(robust?wheelFields:[])].map(([label,key,d])=>{
    const tr=row([label,...keys.map(k=>fmt(metrics[k][key],d))]);
    if (!batch && key==='guard_s') keys.forEach((k,i)=>{
      const first=pair[k].frames.findIndex(f=>f.speed_limited.some(Boolean));
      if(first>=0) jump(tr.cells[i+1],first,'定位到首次轮速保护','guard');
    });
    return tr;
  });
  $('acStats').replaceChildren(row([batch?'精稳达标':'精稳判定',...keys.map(count)]),time,...rows);
  const m=data.mission;
  $('acCriterion').textContent='误差 ≤ '+m.angle_deg+'°、角速度 ≤ '+m.rate_dps+'°/s，持续至少 '+m.hold_s+
    ' 秒至终点。'+(batch
      ? robust?'表内用时为各自达标样本的均值，时间差只计共同达标样本。':'收敛时间只统计双方都收敛的样本。'
      : robust?'点击收敛时间或轮速保护时长可定位原始帧。':'点击收敛时间可定位。');
}

function details(pair,i,row,keys,mission) {
  const frames=keys.map(k=>pair[k].frames[i]);
  const actions=keys.map((k,n)=>pair[k].actions[frames[n]?.decision]);
  const measured=pair.measured || pair.nominal;
  const rows=[];
  for(const [label,key,precision] of [
    ['本体角速度（rad/s）','omega_rad_s',5],[pair.sequence?'飞轮电机反力矩（N·m）':'星体力矩（N·m）','torque_nm',5],
    ['飞轮转速（rad/s）','wheel_rad_s',3],['飞轮功率（W）','wheel_w',4],
    ['姿态参数（MRP）','sigma_bn',5],
    ...(pair.sequence?[
      ['磁场（T）','field_b_t',7],['磁矩指令（A·m²）','dipole_am2',4],
      ['磁力矩（N·m）','magnetic_nm',7],['卸载前馈（N·m）','feedforward_nm',7],
      ['惯性位置（m）','position_m',1]
    ]:[]),
    ...(measured?[
      ['姿态测量（MRP）','measured_sigma_bn',6],
      ['陀螺测量（rad/s）','measured_omega_rad_s',6],
      ['外扰（N·m）','disturbance_nm',7],
      ['电机请求（N·m）','request_nm',5],
      ['保护后指令（N·m）','safe_nm',5],
      ['电机实际（N·m）','motor_nm',5]
    ]:[]),
  ]) rows.push(row([label+'\nX / Y / Z',...frames.map(f=>f?f[key].map(v=>fmt(v,precision)).join('\n'):'—')]));
  if (measured) {
    rows.push(row(['轮速保护轴',...frames.map(f=>!f?'—':['X','Y','Z'].filter((_,j)=>f.speed_limited[j]).join(' / ')||'无')]));
    rows.push(row(['请求时刻（s）',...frames.map(f=>fmt(f?.request_s,1))]));
  }
  rows.push(row(['比例 K / 阻尼 P',...actions.map(a=>a?fmt(a.k,2)+' / '+fmt(a.p,2):'—')]));
  if(pair.sequence) {
    if(keys.some(k=>k.startsWith('cmg_'))){
      for(const [label,read] of [['合反力矩',totalReaction],['飞轮反力矩',wheelReaction]]){
        rows.push(row([label+'（N·m）\nX / Y / Z',...frames.map((f,k)=>
          f && i?read(f,i,pair[keys[k]].frames,mission).map(v=>fmt(v,5)).join('\n'):'—')]));
      }
      if(mission.switching){
        rows.push(row(['请求主用',...frames.map(f=>!f || !i?'—':f.cmg_requested?'CMG':'反作用轮')]));
        rows.push(row(['保持期剩余（s）',...frames.map(f=>fmt(f?.cmg_hold_remaining_s,1))]));
        const native=j=>!j && !mission.handover_cost;
        rows.push(row(['机构决策时刻（s）',...actions.map((a,j)=>fmt(native(j)?(i?frames[j]?.seconds:null):a?.seconds,1))]));
        rows.push(row(['决策角差（°）',...actions.map((a,j)=>fmt(native(j)?(i?frames[j]?.measured_error_deg:null):
          a?4*Math.atan(norm(a.input.slice(0,3))/2)*180/Math.PI:null,3))]));
        rows.push(row(['选择 CMG 概率（%）',...actions.map(a=>a?.cmg_probability!=null?fmt(100*a.cmg_probability,2):'—')]));
        if(mission.handover_cost?.mode){
          const grants=actions.map((a,j)=>frames[j]?.cmg_switch?a?.handover:null);
          rows.push(row(['本帧交接',...grants.map(handoverLabel)]),
            row(['切换扣分',...grants.map(e=>e?fmt(e.penalty,4):'—')]),
            row(['接管需求（%）',...grants.map(e=>e?fmt(100*e.need,2):'—')]),
            row(['同目标前次交接（s）',...grants.map(e=>fmt(e?.previous_s,1))]),
            row(['剩余机动量减少值（°）',...grants.map(e=>fmt(e?.gain_deg,3))]),
            row(['机动进展（%）',...grants.map(e=>e?.progress!=null?fmt(100*e.progress,2):'—')]));
        }
      }
      rows.push(row(['主用机构',...frames.map(f=>!f?'—':f.cmg_active?'CMG':'反作用轮')]));
      rows.push(row(['转向余量（N·m·s）',...frames.map(f=>fmt(f?.cmg_steering_margin,4))]));
      const guarded=frames.some(f=>f?.cmg_null_rad_s);
      const quick=frames.some(f=>f?.cmg_cruise_rad_s);
      if(quick) rows.push(row(['附加陀螺力矩预算（N·m）',...frames.map(f=>fmt(f?.cmg_extra_nm,5))]));
      if(guarded) rows.push(row(['预测减速量',...frames.map(f=>fmt(f?.cmg_scale_cut,5))]));
      if (mission.allocation) {
        const applied=frames.some(f=>f && 'cmg_applied_share' in f);
        rows.push(row([applied?'飞轮增速权重（%）\n请求 → 采用':'飞轮增速权重请求（%）',...frames.map(f=>{
          if(!f?.cmg_active) return '—';
          const request=fmt(100*f.cmg_wheel_share,2);
          return applied?request+' → '+fmt(100*f.cmg_applied_share,2):request;
        })]));
      }
      for(const [label,field,d] of [
        ['CMG 反力矩（N·m）','cmg_torque_nm',5],['CMG 合动量（N·m·s）','cmg_h_nms',4],
        ['框架角（°）','cmg_angle_rad',2],['框架速率（rad/s）','cmg_rate_rad_s',5],
        ['转子转速（rad/s）','cmg_spin_rad_s',5],['框架指令（N·m）','cmg_ug_nm',5],
        ...(quick?[['快速转向附加指令（rad/s）','cmg_cruise_rad_s',5]]:[]),
        ...(guarded?[['冗余速率指令（rad/s）','cmg_null_rad_s',5]]:[]),
        ...(frames.some(f=>f?.cmg_guard_rad_s)?[['低余量修正指令（rad/s）','cmg_guard_rad_s',5]]:[]),
        ['转子指令（N·m）','cmg_us_nm',5],['逐台功率（W）','cmg_unit_w',4]
      ]) rows.push(row([label+(field==='cmg_torque_nm'||field==='cmg_h_nms'?'\nX / Y / Z':'\n1 / 2 / 3 / 4'),
        ...frames.map(f=>!i && field==='cmg_torque_nm'?'—':f?.[field]?.map(v=>fmt(field==='cmg_angle_rad'?v*180/Math.PI:v,d)).join('\n')??'—')]));
    }
    rows.push(row(['卸载强度（%）',...actions.map(a=>a?fmt(a.throttle*100,2):'—')]));
    rows.push(row(['实际 K',...actions.map((a,n)=>a?fmt(a.k*frames[n].rate_scale,4):'—')]));
  }
  $('acRaw').replaceChildren(...rows);
  const a=actions.find(Boolean);
  const end=a && Math.min(a.seconds+pair.period,Math.max(...keys.map(k=>pair[k].frames.at(-1).seconds)));
  $('acRewardTime').textContent=a?'决策区间 '+a.seconds+'–'+end+' s · 按实际运行区间结算':'初始帧，尚未执行指令';
  if(a && mission.handover_cost){
    // A decision can be granted later within its step, even after the cursor.
    // Show the actual frame time instead of implying a fee at request time.
    const start=Math.round(a.seconds/mission.sample_s)+1;
    const stop=Math.round(end/mission.sample_s)+1;
    const granted=keys.map(k=>pair[k].frames.slice(start,stop).find(f=>f.cmg_switch)?.seconds);
    if(granted.some(t=>t!=null)){
      const label=granted[0]===granted[1]?'两组均在 '+granted[0]+' s 切换':
        granted.flatMap((t,j)=>t==null?[]:[(mission.handover_cost.mode && keys[j]==='cmg_cost'?'固定代价':sequenceLabels[keys[j]])+' 在 '+t+' s 切换']).join('，');
      $('acRewardTime').textContent='决策区间 '+a.seconds+'–'+end+' s · '+label;
    }
  }
  $('acRewards').replaceChildren(...[
    ['指向误差','tracking'],['精稳保持','holding'],['角速度','damping'],
    ['力矩开销','effort'],['附加电耗','energy'],...(measured?[['轮速保护','headroom']]:[]),
    ...(keys.some(k=>k.startsWith('cmg_'))?[['CMG 电耗','cmg']]:[]),
    ...(pair.sequence?[['动量卸载','unloading'],['线圈耗电','rods']]:[]),
    ...(mission.handover_cost?[['实际切换','handover']]:[]),['末段达标','terminal']
  ].map(([label,name])=>row([label,...actions.map(x=>x?fmt(x.terms[name]??0,3):'—')])),
    row(['本步合计',...actions.map(x=>x?fmt(x.reward,3):'—')]),
    row(['至步末累计',...actions.map((x,j)=>frames[j]?fmt(x?.cumulative??0,3):'—')]));
}

export function mountAttitude(data,row) {
  const sequence=data.task==='momentum';
  const samples=sequence?data.cases:[data,...data.holdouts], m=data.mission;
  const select=$('acSample'), scrub=$('acMoment');
  const address=new URL(location.href), query=address.searchParams;
  const bookmark=query.get('archive')===data.id;
  const robust=data.task==='robust_attitude', against=$('acAgainst'),extended=robust||sequence;
  const keys=['baseline','learned'];
  const switching=!!m.switching;
  const cost=m.handover_cost;
  const dynamic=!!data.settings?.dynamic_cost;
  const comparison=$('acStats').closest('table');
  comparison.classList.toggle('acTriple',!!cost);
  comparison.classList.toggle('acFour',dynamic);
  if(!cost && comparison.tHead.rows[0].cells.length!==3)
    comparison.tHead.replaceChildren(row(['指标','对照','学习'],'th'));
  const labels=dynamic?{...sequenceLabels,cmg_cost:'固定代价'}:cost?sequenceLabels:switching?{cmg_projected:'固定门限',cmg_rla:'RL-A'}:sequence?sequenceLabels:robust?{baseline:'传统 · 已整定',nominal:'原 PPO',compensated:'仅补偿',learned:'鲁棒 PPO'}
    :{baseline:'传统姿控',learned:'PPO 调参'};
  $('acTitle').textContent=dynamic?'RL-A · 动态切换代价':cost?'RL-A · 切换代价':switching?'RL-A · 主用机构切换':sequence?(m.targets_deg.length===1?'单次机动与动量管理':'连续机动与动量管理'):robust?'鲁棒姿态控制':'姿态机动与精稳指向';
  against.hidden=!extended || (switching && !cost);
  $('acScenario').hidden=!extended;
  $('acRobustRule').hidden=!robust;
  $('acClassicRule').hidden=extended;
  $('acSingleRule').hidden=sequence;
  $('acRobustSignals').hidden=$('acRobustSignals').disabled=!extended;
  $('acRodSignals').hidden=$('acRodSignals').disabled=!sequence;
  $('acPowerSignals').hidden=$('acPowerSignals').disabled=!sequence;
  const multiple=sequence && m.timeline.length>1;
  $('acLegEnergySignal').hidden=$('acLegEnergySignal').disabled=$('acLegView').hidden=!multiple;
  $('acLegHeading').textContent=multiple?'当前样本 · 逐段精稳与耗电':'当前样本 · 精稳与窗口';
  $('acPhase').hidden=$('acDriveDetails').hidden=$('acLegDetails').hidden=$('acRodRule').hidden=!sequence;
  $('acCmgBound').hidden=$('acCmgRule').hidden=!data.cmg;
  $('acActuationNote').hidden=!data.cmg;
  if(sequence){
    const method=x=>x==='bsk-dop853-fixed-v1'?'DOP853':x?'未识别':'RK4';
    const trained=method(data.policy?.mission?.integrator), current=method(m.integrator);
    $('acIntegration').textContent='动力学积分 '+current+(trained!==current?'（训练时为 '+trained+'）':'')+
      ' · 原始帧 '+m.sample_s+' s · 策略周期 '+m.period_s+' s'+
      (m.motor_work?' · 按电机正功与待机功耗计算耗电'+(data.policy.mission.motor_work?'':'（训练时使用旧版功耗模型）'):'')+
      (m.wheel_brake?'。纯飞轮采用提前制动，按剩余转角和各轴可用力矩限制参考角速度。':'');
  }
  $('acCmgEnvelope').textContent=data.cmg?.rate_law?
    '自适应限速根据框架朝向、机动轴惯量和当前动量调整 CMG 主用时的参考角速度，最高 2.98°/s。高动量下沿用 1.66°/s 上限并保留制动余量。':
    m.governed?'固定限速将 CMG 主用时的参考角速度限制在 1.66°/s 以内。':'本次关闭动量限速，仍执行电机限矩和飞轮轮速保护。';
  const joint=!!(data.cmg && m.allocation);
  $('acShareRule').hidden=!joint;
  const assisted=joint && data.cmg?.steering?.mode==='share-guard-v4';
  const bounded=['bounded-guard-v3','share-guard-v4'].includes(data.cmg?.steering?.mode);
  const guarded=bounded || data.cmg?.steering?.mode==='margin-guard-v2';
  $('acSteeringRule').hidden=!data.cmg?.steering;
  const quick=data.cmg?.cruise;
  const quickName=quick?.mode==='cruise-v1'?'CMG 快速转向（初版）':'CMG 快速转向';
  $('acSteeringRule').textContent=(quick?
    '快速转向在 CMG 接管 4 秒后调整框架朝向，余量充足时把陀螺力矩预算从 0.34 N·m 逐步提高到最多 0.38 N·m。'+
    (quick.null_accel_nm?'附加框架运动按每台 '+fmt(1000*quick.null_accel_nm,0)+' mN·m 的加速力矩预算平滑调整。':
      '这份初版归档没有平滑处理。再次复评将采用平滑版。'):'')+
    '余量优先通过冗余框架运动和机动限速改善转向能力。'+
    (bounded?'余量仍不足时修正框架指令。若某台达到修正速率上限，其余框架分担修正。飞轮在限幅内补偿剩余力矩。':
      (guarded?'这份归档按相同比例缩小四台框架的修正量。':'这份旧归档未启用低余量修正。')+
      '复评选「余量优先」会采用逐台限速与重新分配。')+
    (assisted?'根据框架角和速率预测未来 1 秒的余量，低于 6 N·m·s 时逐步恢复飞轮增速权重，降至 4 N·m·s 时完全恢复。':'')+
    '机动时间可能延长，仍需检查转向余量。';
  $('acUnloadRule').textContent=dynamic?'四组均按有效磁场分配卸载电流。':cost?'三组按有效磁场分配卸载电流。':switching?'两组按有效磁场分配卸载电流。':
    'PPO 每 4 秒决定磁卸载强度。可对照关闭卸载、回差内全功率和按有效磁场分配电流。';
  $('acGateRule').textContent=(cost?'同频门限组每 4 秒检查实测角差，':switching?'固定门限组每 0.5 秒检查实测角差，':'实测误差')+'达到 25° 时切入 CMG，降至 5° 以内交还飞轮。';
  $('acCmgTraining').textContent=dynamic?
    '四组均每 4 秒决策，每 0.5 秒检查保护。仅按实际交接计分，基础扣分 '+cost.points+' 分。'+
    '角差从 5° 增至 25° 时，CMG 接管需求从 0% 升至 100%，飞轮相反。按需求不足的比例平方扣分。'+
    '将实测角差和按当前角速度转动 10 秒的角度取平方和的平方根，估算剩余机动量。'+
    '同一目标下切回时，减少量先扣除 '+fmt(cost.noise_band_deg,3)+'° 的测量容差，再与前次机动量的一半（最低 5°）比较，得到 0% 到 100% 的机动进展。'+
    '按进展不足的比例平方追加扣分。进展为零记作疑似无效往返。更换目标后重新计算。单次最多扣 '+Number((2*cost.points).toFixed(4))+' 分。分类依据是当时的测量，不能单凭往返判定无效。':cost?
    '三组每 4 秒决策，保护每 0.5 秒检查。新 RL-A 在原精稳和能耗奖罚上，每次实际交接再扣 '+cost.points+' 分。初始飞轮主用、持续请求和未执行的请求均不扣分。'+
    (data.reference?.id?'原 RL-A 复用同种子、同目标的训练归档 '+data.reference.id.slice(0,8)+'。':'原 RL-A 用相同种子和轮数独立训练。')+'复评时冻结两套权重，三组按同一标准计分。':
    switching?
    'RL-A 先用合成样本学习门限策略，再用 PPO 在仿真中训练。每 4 秒根据实测角差、角速度、动量和剩余时间选择主用机构，下一原始帧起检查保持时间。复评时冻结权重。两组决策间隔不同，也会影响切换时刻和耗电。':
    joint?
    '每四轮训练中一轮用纯飞轮，三轮用飞轮和 CMG。复评时各分配方案使用同一套冻结权重计算磁卸载强度。':
    data.cmg && data.settings.mixed_platforms?
    '训练交替使用纯飞轮和加装 CMG 的配置。复评使用同一个冻结的 PPO 判断磁卸载强度。':
    'PPO 在纯飞轮方案训练，此处冻结后移用到 CMG 对照。学习策略仅调节磁卸载。';
  $('acAgainst').setAttribute('aria-label',data.cmg?'选择配对对照':'左侧对照策略');
  const comparisons=data.cmg?Object.keys(cmgPairs).filter(id=>(!dynamic || id.startsWith('dynamic')) && cmgPairs[id].slice(0,2).every(k=>k in data.evaluation)):sequence?['baseline','fixed','projected']:robust?['baseline','nominal','compensated']:['baseline'];
  against.replaceChildren(...comparisons.map(key=>new Option(data.cmg?cmgPairs[key][2]:labels[key],key)));
  against.value=extended && bookmark && comparisons.includes(query.get('compare'))?query.get('compare'):joint && comparisons.includes('allocation')?'allocation':comparisons[0];
  if (robust) {
    const id=data.policy.reference.id, high=data.wheel_profile==='preloaded';
    $('acScenario').textContent=(high?'高预载':'常规轮速')+' · '+describeNoise(m.uncertainty);
    $('acProvenance').textContent=id?'原 PPO 来自同种子、同任务的训练归档 '+id+'。':'未匹配到原 PPO 归档，本次按原方法同种子、同轮数训练对照。';
  }
  let pair, traces, currentIndex=0, last, markers=[], timer, pending, moveSwitch=()=>{};
  select.replaceChildren(...samples.map(s=>new Option('样本 '+s.seed,s.seed)));
  if(bookmark && samples.some(s=>String(s.seed)===query.get('sample'))) select.value=query.get('sample');
  $('acGoal').textContent='目标 · '+targetLabel(m.target_deg);
  $('acEnd').textContent=m.duration_s+' s';
  $('acScope').value=(extended && bookmark && query.get('scope')==='case') || (sequence && samples.length===1)?'case':'batch';
  $('acScope').hidden=sequence && samples.length===1;
  const views=$('acView');
  const instruments=['acFixed','acPpo'].map(name=>actuatorPanel($(name)));
  let hardware=bookmark && query.get('view')==='actuators';
  function showHardware(on){
    hardware=on && !views.hidden;
    $('acLegend').textContent=hardware?'轮速 r/min · 框架角 °':'虚线为目标姿态';
    Array.from(views.children).forEach((button,i)=>button.setAttribute('aria-pressed',String(i===+hardware)));
  }
  Array.from(views.children).forEach((button,i)=>{
    button.onclick=()=>{
      showHardware(i===1);
      if(!traces) return;
      render(currentIndex);
      save();
    };
  });
  function cmgSignals(){
    const has=!!data.cmg && cmgPairs[against.value][1].startsWith('cmg_');
    $('acActuationNote').hidden=$('acCmgSignals').hidden=$('acCmgSignals').disabled=!has;
    $('acSignal').querySelector('[value="cmgMode"]').textContent=switching?'主用执行机构':'CMG 主用（0 / 1）';
    $('acRequestSignal').hidden=$('acRequestSignal').disabled=!switching;
    $('acShareSignal').hidden=$('acShareSignal').disabled=!(has && joint);
    for(const option of [$('acCruiseSignal'),$('acExtraSignal')])
      option.hidden=option.disabled=!(has && data.cmg.cruise);
    $('acAssistSignal').hidden=$('acAssistSignal').disabled=!(has && assisted);
    $('acDeflectSignal').disabled=$('acDeflectSignal').hidden=!(has && guarded);
    for(const option of [$('acNullSignal'),$('acCutSignal')])
      option.hidden=option.disabled=!(has && data.cmg.steering);
    if(sequence) {
      const law=!m.governed?'未限速':has?(quick?quickName:data.cmg.steering?(bounded?'CMG 余量优先':guarded?'CMG 余量优先（等比限速）':'CMG 余量优先（旧版）'):data.cmg.rate_law?'CMG 自适应限速':'CMG 固定限速'):'飞轮动量限速';
      const one=m.timeline.length===1;
      const reference=!has && m.wheel_brake?'飞轮提前制动':law;
      $('acLeg').hidden=one;
      $('acScenario').textContent=(data.target_source==='custom'?'新目标复评':data.policy_source?'复评':'初评')+' · '+reference+' · '+
        (data.wheel_profile==='preloaded'?'高预载':'常规轮速')+' · '+m.leg_steps*4+(one?' s':' s / 段')+
        (m.cycles>1?' · '+m.cycles+' 轮':'');
    }
    if(!has && $('acSignal').selectedOptions[0]?.closest('#acCmgSignals')) $('acSignal').value='momentum';
    views.hidden=!has;
    showHardware(hardware);
    return has;
  }
  const hybrid=cmgSignals();
  const signal=extended && bookmark?query.get('signal'):null;
  let legEnergy=multiple && signal==='legEnergy';
  if(legEnergy) $('acLegDetails').open=true;
  const legViews=Array.from($('acLegView').children);
  legViews.forEach((button,i)=>{
    button.onclick=()=>{legEnergy=!!i;stats();};
  });
  $('acSignal').value=signal && Array.from($('acSignal').options).some(o=>o.value===signal && !o.disabled && !o.closest('optgroup[disabled]'))?signal:switching?'cmgMode':hybrid?'drive':sequence?'momentum':'rate';
  function save(){
    if (!traces) return;
    query.set('archive',data.id);
    query.set('sample',pair.seed);
    query.set('t',currentIndex*m.sample_s);
    if (extended) query.set('compare',against.value);
    else query.delete('compare');
    if(extended && $('acScope').value==='case') query.set('scope','case');
    else query.delete('scope');
    // Momentum defaults to torque or momentum. Preserve an explicit rate trace on reload.
    if(sequence || (robust && $('acSignal').value!=='rate')) query.set('signal',$('acSignal').value);
    else query.delete('signal');
    if(hardware) query.set('view','actuators');
    else query.delete('view');
    history.replaceState(null,'',address);
  }
  function stop(){
    clearInterval(timer);
    timer=null;
    $('acPlay').textContent=currentIndex===last?'重播':'播放';
  }
  function render(next){
    const i=currentIndex=Math.max(0,Math.min(last,next));
    scrub.value=i;
    $('acPrev').disabled=i===0;
    $('acNext').disabled=i===last;
    $('acFrame').textContent='原始帧 #'+i+' / '+last;
    $('acTime').textContent=(i*m.sample_s).toFixed(1)+' s';
    const frames=traces.map(t=>t.frames[i]);
    if(sequence){
      const stage=frames.find(Boolean).stage;
      const leg=m.timeline[stage];
      $('acGoal').textContent=targetLabel(leg.target_deg);
      $('acLeg').value=String(stage);
      const window=(leg.end-leg.start)*m.period_s;
      const limits=traces.map(t=>t.limits?.[stage]?.seconds??t.legs[stage]?.lower_bound_s??0);
      const warnings=[];
      if(leg.kind==='slew') limits.forEach((bound,j)=>{
        if(bound<=window || !traces[j].legs[stage]?.complete) return;
        const same=keys[0].startsWith('cmg_')===keys[1].startsWith('cmg_');
        const arm=same?(j?'右侧':'左侧'):j?'联合':'纯飞轮';
        warnings.push(arm+'下限约 '+Math.ceil(bound)+' s');
      });
      if(switching && warnings.length===2 && Math.ceil(limits[0])===Math.ceil(limits[1]))
        warnings.splice(0,2,'两组下限约 '+Math.ceil(limits[0])+' s');
      const one=m.timeline.length===1;
      $('acPhase').hidden=one && !warnings.length;
      const span=one?[]:[leg.start*m.period_s+' – '+leg.end*m.period_s+' s'];
      const separation=targetTurn(m,stage);
      if(separation!=null) span.push('目标间转角 '+separation+'°');
      $('acLegStatus').textContent=[...span,...warnings].join(' · ');
    }
    ['acFixed','acPpo'].forEach((name,n)=>{
      const f=frames[n], leg=sequence && f && traces[n].legs[f.stage];
      instruments[n].update(hardware,f,m.spacecraft?.maxWheelSpeed);
      if(!f){
        $(name+'State').textContent=traces[n].stop_reason==='battery'?'电量耗尽':'飞轮超速';
        const canvas=$(name);
        canvas.getContext('2d').clearRect(0,0,canvas.width,canvas.height);
        return;
      }
      const settle=leg?(leg.settled_s==null?null:leg.start_s+leg.settled_s):traces[n].settled_s;
      let state=f.speed_limited?.some(Boolean)?'轮速保护':
        settle!=null && f.seconds>=settle?'精稳保持':i===last?'未达精稳':f.inside?'已入门限':'调姿中';
      if(leg && f.seconds===leg.end_s && settle==null){
        if(!leg.complete) state=traces[n].stop_reason==='battery'?'电量耗尽':'飞轮超速';
        else state=f.inside?'保持 '+leg.hold_s.toFixed(1)+'/'+m.hold_s+' s':violation(f,m);
      }
      const drive=f.cmg_active!=null?(f.cmg_active?'CMG':'飞轮')+' · ':'';
      $(name+'State').textContent=drive+state;
      if(!hardware) spacecraft($(name),f.sigma_bn,leg?m.targets_mrp[m.timeline[f.stage].target]:m.target_mrp,colors[n]);
    });
    const read=$('acSignal').value;
    for(const [id,kind] of [['acAngleText','angle'],['acSeriesText',read]]){
      const sig=seriesSpec(kind,m);
      $(id).replaceChildren(...frames.map((f,k)=>{
        const tag=document.createElement('span');
        const valid=f && !(sig.interval && !i) && !(sig.cmgOnly && !f.cmg_h_nms);
        const value=valid?sig.read(f,i,traces[k].frames,m):null;
        tag.textContent=!valid || (!i && kind==='cmgRequest')?'—':sig.actuator?
          (value?'CMG':'飞轮'):fmt(value,kind==='soc'?2:4);
        return tag;
      }));
    }
    moveSwitch(i);
    markers.forEach(move=>move(i));
    details(pair,i,row,keys,m);
    if(!timer || i===last) stop();
  }
  function go(i){
    if(!traces) return;
    stop();
    render(i);
    save();
  }
  function charts(){
    if(!traces) return;
    let signal=seriesSpec($('acSignal').value,m);
    if(signal===signals.measured && data.cmg && traces[1].frames[0].cmg_active!=null) {
      const hw=data.cmg;
      signal={...signal,gate:null,handover:hw,
        hint:(cost?'仅同频门限组采用以下判据。':switching?'仅固定门限组采用以下判据。':'')+'长虚线为 CMG 接管门限（≥ '+hw.enter_deg+'°），短虚线为飞轮接回门限（≤ '+hw.leave_deg+'°）。两次切换至少间隔 '+hw.hold_s+' s。'};
    }
    $('acSignalHint').hidden=!signal.hint;
    $('acSignalHint').textContent=signal.hint||'';
    markers=[chart('acAngle',signals.angle,m,traces,go),chart('acSeries',signal,m,traces,go)];
    render(currentIndex);
  }
  async function reviewFrame(seed,signal,frame) {
    $('acScope').value='case';
    $('acSignal').value=signal;
    select.value=String(seed);
    await loadSample(frame);
    if(traces && pair.seed===seed) $('acBodies').scrollIntoView({block:'start'});
  }
  function reviewMiss(cases,branch) {
    // Only consider observed legs. A stopped branch has no frame for future goals.
    let target;
    for(const c of cases){
      const missed=c[branch].legs.filter(l=>l.kind==='slew' && l.settled_s==null);
      if(!missed.length) continue;
      const leg=cases.length===1 && missed.find(l=>l.end_s>currentIndex*m.sample_s);
      target={seed:c.seed, end:(leg||missed[0]).end_s};
      break;
    }
    if(target && cost && !keys.includes(branch))
      against.value=dynamic?({cmg_cadence:'dynamicRule',cmg_rla:'dynamicOriginal',cmg_cost:'dynamicFixed'})[branch]:
        branch==='cmg_cadence'?'costRule':'costLearned';
    if(target) return reviewFrame(target.seed,'rate',Math.round(target.end/m.sample_s));
  }
  function stats(){
    if (!traces) return;
    if(sequence){
      legViews.forEach((button,i)=>button.setAttribute('aria-pressed',String(!!i===legEnergy)));
      sequenceStats(data,pair,row,go,keys,fmt,signals,{reviewMiss,reviewFrame,legEnergy});
    }
    else statistics(data,pair,row,go,keys);
  }
  function loading(message){
    $('acFetch').hidden=!message;
    $('acFetch').textContent=message;
    for(const el of [$('acBodies'),document.querySelector('.acPlayback'),$('acReport')]) el.hidden=!!message;
    $('acPhase').hidden=!!message || !sequence;
    $('acHandovers').hidden=true;
  }
  async function loadSample(start){
    stop();
    pending?.abort();
    const selected=samples.find(s=>String(s.seed)===select.value);
    if(data.cmg){
      [keys[0],keys[1]]=cmgPairs[against.value];
      const enabled=cmgSignals();
      if(enabled && !traces && !bookmark && $('acSignal').value==='momentum') $('acSignal').value='drive';
    } else keys[0]=against.value;
    if(sequence){
      traces=null;
      loading('正在读取两组原始帧…');
      pending=new AbortController();
      const signal=pending.signal;
      try{
        const fresh=await fetchSequence(data,selected,[...keys],signal,pair);
        if(signal.aborted) return;
        pair=fresh;
      } catch(err){
        if(!signal.aborted) {
          loading('原始帧读取失败，请重新选择样本。');
          const retry=document.createElement('button');
          retry.textContent='重试';
          retry.onclick=()=>loadSample(start);
          $('acFetch').append(retry);
        }
        return;
      }
    }else pair={...selected,period:m.period_s};
    loading('');
    const names=data.cmg && !keys[0].startsWith('cmg_') && keys[1].startsWith('cmg_')
      ?[m.wheel_brake?'飞轮提前制动':'仅飞轮',keys[1]==='cmg_joint'?'CMG 联合 PPO':'CMG + 飞轮']
      :keys.map(k=>k==='cmg_learned' && ['allocation','rule'].includes(against.value)?'常规分配':labels[k]);
    document.querySelectorAll('#acBodies strong').forEach((el,i)=>el.textContent=names[i]);
    $('acFixed').setAttribute('aria-label',names[0]+'下的星体朝向');
    $('acPpo').setAttribute('aria-label',names[1]+'下的星体朝向');
    for (const tr of document.querySelectorAll('#acReport thead tr,#acReplay thead tr')) {
      if(!tr.closest('.acTriple')) names.forEach((name,i)=>tr.cells[i+1].textContent=name);
    }
    traces=keys.map(k=>pair[k]);
    moveSwitch=switchMarkers(traces,keys,go,data.cmg);
    last=Math.max(...traces.map(t=>t.frames.length))-1;
    if(sequence){
      $('acEnd').textContent=last*m.sample_s+' s';
      $('acLeg').replaceChildren(...m.timeline.map((leg,i)=>{
        const o=new Option(stageName(leg),i);
        o.disabled=leg.start*m.period_s>=last*m.sample_s;
        return o;
      }));
      $('acLeg').onchange=()=>go(m.timeline[+$('acLeg').value].start*m.period_s/m.sample_s+1);
    }
    scrub.max=last;
    // A batch extremum has to be resolved against the selected raw trace,
    // after both branches have loaded and stale requests have been dropped.
    currentIndex=Math.min(typeof start==='function'?start(pair):start,last);
    charts();
    stats();
    save();
  }
  $('acScope').onchange=()=>{stats();save();};
  against.onchange=()=>loadSample(currentIndex);
  select.onchange=()=>loadSample(0);
  scrub.oninput=()=>{stop();render(+scrub.value);};
  scrub.onchange=save;
  $('acSignal').onchange=()=>{charts();save();};
  $('acPrev').onclick=()=>go(currentIndex-1);
  $('acNext').onclick=()=>go(currentIndex+1);
  function play(){
    if(currentIndex===last) render(0);
    $('acPlay').textContent='暂停';
    timer=setInterval(()=>{
      render(currentIndex+1);
      if(currentIndex===last) save();
    },1000*m.sample_s/+$('acSpeed').value);
  }
  $('acPlay').onclick=()=>timer?go(currentIndex):play();
  $('acSpeed').onchange=()=>{if(timer){stop();play();}};
  const t=bookmark?Number(query.get('t')):0;
  loadSample(Number.isFinite(t) && t>=0 && t<=m.duration_s?Math.floor(t/m.sample_s):0);
  const observer=new ResizeObserver(charts);
  observer.observe($('acAngle'));
  return ()=>{
    stop();
    pending?.abort();
    observer.disconnect();
    instruments.forEach(panel=>panel.dispose());
    Array.from(views.children).forEach(button=>button.onclick=null);
    legViews.forEach(button=>button.onclick=null);
    traces=pair=null;
    markers=[];
    moveSwitch=()=>{};
    $('acBefore').onclick=$('acAfter').onclick=null;
    for(const id of ['acAngle','acSeries','acLegStats']) $(id).replaceChildren();
    $('acFetch').replaceChildren();
  };
}
