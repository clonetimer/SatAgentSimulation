// Inertial metres. Reference curves and measured track never share samples.
const keys=[...'xyz'];
export const orbitVector=(v,key)=>keys.map(k=>v?.['orbit.'+key+'_'+k]);
const norm=a=>Math.hypot(...a);
const unit=a=>a.map(x=>x/norm(a));
const cross=([x,y,z],[a,b,c])=>[y*c-z*b,z*a-x*c,x*b-y*a];

export function ellipse(axis,e,[p,q]){
  if(!(axis>0&&e>=0&&e<1))return [];
  return Array.from({length:241},(_,i)=>{
    const a=i*Math.PI/120;
    return p.map((x,k)=>axis*(x*(Math.cos(a)-e)+q[k]*Math.sqrt(1-e*e)*Math.sin(a)));
  });
}
export function currentOrbit(values,mu=3.986004418e14){
  const r=orbitVector(values,'position_m'),v=orbitVector(values,'velocity_m_s');
  if(![...r,...v].every(Number.isFinite)||!norm(r))return [];
  const h=cross(r,v),radial=unit(r);
  if(!norm(h))return [];
  const ev=cross(v,h).map((x,i)=>x/mu-radial[i]),e=norm(ev);
  const p=e<1e-9?radial:unit(ev),q=unit(cross(h,p));
  return ellipse(1/(2/norm(r)-norm(v)**2/mu),e,[p,q]);
}
export function transferPaths(current,target,planned,actual){
  return [
    {title:'当前轨道',color:'#8dbbff',width:2.2,points:current},
    {title:'目标轨道',color:'#d9aaff',width:2.4,points:target},
    {title:'转移计划',color:'#ffc368',width:3,dashed:true,points:planned},
    {title:'实际轨迹',color:'#60f7dd',width:3.5,points:actual},
  ];
}
export function pathLegend(host,earth,series){
  const prior=Array.from(host.querySelectorAll('input'),el=>el.checked);
  host.replaceChildren(...series.map(({title,color},index)=>{
    const label=document.createElement('label'),toggle=document.createElement('input');
    toggle.type='checkbox';toggle.checked=prior[index]??true;label.style.setProperty('--path',color);
    label.style.color=color;
    if(!toggle.checked)earth.showPath(index,false);
    toggle.onchange=()=>earth.showPath(index,toggle.checked);
    label.append(toggle,title);
    return label;
  }));
}
export function craftFrame(v){
  const q=[0,1,2,3].map(i=>v['attitude.truth.quaternion_BN_q'+i]);
  const thrust=v['propulsion.total_thrust_n'];
  return {
    quaternion:v['attitude.truth.valid']===0?[]:q,
    illumination:v['orbit.eclipse_factor'],
    velocity:orbitVector(v,'velocity_m_s'),
    thrust,
  };
}

export function bindFollow(host,button,getEarth){
  const sync=()=>{
    const following=host.dataset.following==='true';
    button.setAttribute('aria-pressed',String(following));
    button.textContent=following?'全轨视角':'跟随卫星';
  };
  host.addEventListener('viewchange',sync);
  button.onclick=()=>getEarth()?.follow(host.dataset.following!=='true');
  sync();
}

const clock=t=>Number.isFinite(t)&&t>=0?Number(t.toFixed(3))+' s':'';
export function transferProgress(v,time,plan){
  const phase=v['transfer.phase'],nav=v['transfer.navigation_status'];
  const first=v['transfer.first_start_s']??plan?.burns[0].time_s;
  const last=v['transfer.second_start_s']??plan?.burns.at(-1).time_s;
  const finish=v['transfer.arrival_s']??(plan?.departure_s??0)+plan?.flight_time_s;
  const fix=v['transfer.correction_start_s'];
  const stages=[['调姿',''],['出发',clock(first)],['滑行','']];
  if(nav)stages.push(['修正',nav<0?'跳过':fix>0?clock(fix):'待定轨']);
  stages.push(['入轨',clock(last)]);
  const insertion=stages.length-1;
  const fired=v['propulsion.total_thrust_n']>0;
  const atFix=fix>0&&time<last;
  const stopped=[6,7,9,10].includes(phase);
  let index=0,status='',next;
  if(phase===8){index=-1;status='已规划 · 等待执行'}
  else if(stopped){
    index=-1;
    status=({6:'点火条件未满足或已错过窗口',7:'已取消变轨',9:'调姿已暂停',10:'姿态越限 · 点火已停止'})[phase];
  }else if(phase===1){status='出发调姿';next=first}
  else if(phase===2){index=1;status=fired?'出发点火':'等待出发推力'}
  else if(phase===3){
    index=fix>0&&time>fix?insertion:2;
    status=atFix&&time<=fix?'滑行 · 中途调姿':'滑行 · 入轨调姿';
    next=atFix&&time<=fix?fix:last;
  }else if(phase===4||phase===5&&fired){
    index=atFix?3:insertion;
    status=(fired?'':'等待')+(atFix?'中途修正':'入轨')+(fired?'点火':'推力');
    if(phase===5&&time>=finish)status+=' · 到达计划时刻';
  }else if(phase===5){
    index=stages.length;
    status='点火完成';
    if(time>=finish)status+=' · 到达计划时刻';
  }else{
    // Impulsive and standalone finite-thrust archives have no attitude controller.
    stages.shift();
    index=v['transfer.burn_index']?time<last?0:stages.length-1:time<first?-1:time<last?1:stages.length;
    status=index===0?'出发点火':index===1?'滑行':index<0?'等待出发':index>=stages.length?'转移结束':'入轨点火';
  }
  const detail=next>time?'距计划点火 '+clock(next-time):
    !stopped&&phase!==8&&finish>time?'距计划到达 '+clock(finish-time):'';
  return {stages,index,status,detail,stopped};
}

export function renderTimeline(host,v,time,plan){
  const {stages,index,status,detail,stopped}=transferProgress(v,time,plan);
  const signature=JSON.stringify([stages,index,status,detail]);
  if(host.dataset.signature===signature)return;
  host.dataset.signature=signature;
  const heading=document.createElement('div'),state=document.createElement('strong');
  state.textContent=status;
  heading.append(state,detail);
  const steps=document.createElement('ol');
  steps.setAttribute('aria-label','变轨阶段与计划时刻');
  for(const [i,[name,stamp]] of stages.entries()){
    const li=document.createElement('li'),label=document.createElement('span'),sub=document.createElement('small');
    label.textContent=name;sub.textContent=stamp;
    if(i===index)li.setAttribute('aria-current','step');
    li.dataset.state=stamp==='跳过'?'skip':i===index?'active':i<index?'done':'next';
    li.append(label,sub);steps.append(li);
  }
  host.classList.toggle('halted',stopped);
  host.replaceChildren(heading,steps);
}

export function transferMetrics(values){
  const x=name=>values['transfer.'+name];
  const interrupted=[6,7,10].includes(x('phase'));
  const distance=x('position_error_m');
  const fmt=(n,d=3)=>!Number.isFinite(n)?'—':Math.abs(n)<1e-9?0:
    Math.abs(n)<10**-d?n.toExponential(2):Number(n.toFixed(d));
  return [
    [interrupted?'未完成 Δv':'剩余 Δv',fmt(x('remaining_delta_v_m_s'))+' m/s'],
    [interrupted?'原计划到达时刻':'计划到达时刻',fmt(x('arrival_s'))+' s'],
    ['与目标位置差',distance>10000?fmt(distance/1000)+' km':fmt(distance,4)+' m'],
    ['与目标速度差',fmt(x('velocity_error_m_s'),5)+' m/s'],
  ];
}

export function mountTransferView(host){
  const viewport=host.querySelector('.transfer-viewport'),legend=host.querySelector('.transfer-key');
  const metrics=host.querySelector('.transfer-metrics'),reset=host.querySelector('[data-reset]');
  let earth,loading=false,failed=false,latest,revision;
  bindFollow(viewport,host.querySelector('[data-follow]'),()=>earth);
  const fallback=()=>{
    failed=true;earth?.dispose();earth=null;
    viewport.textContent='当前环境无法显示三维地球，仍可查看原始帧读数。';
    legend.hidden=reset.parentElement.hidden=true;
  };
  function draw(fit=false){
    if(!earth||!latest||host.hidden)return;
    const {values:v,time,history}=latest;
    const [axis,e,...basis]=v['transfer.target_orbit'];
    const position=orbitVector(v,'position_m');
    const track=[];
    for(let i=history.length-1;i>=0;i--){
      const frame=history[i];
      if(frame.time>time)continue;
      const point=orbitVector(frame.values,'position_m');
      if(!point.every(Number.isFinite)||frame.quality&&frame.quality!=='GOOD')break;
      if(track.length&&history[i+1].sequence!==frame.sequence+1)break;
      track.push(point);
    }
    track.reverse();
    const id=[v['transfer.first_start_s'],v['transfer.navigation_status'],axis,...v['transfer.reference_m'][0]].join('/');
    const current=currentOrbit(v);
    if(fit||revision!==id){
      const series=transferPaths(current,ellipse(axis,e,[basis.slice(0,3),basis.slice(3)]),v['transfer.reference_m'],track);
      earth.setPaths(series,fit||!revision);
      pathLegend(legend,earth,series);
      revision=id;
    }else{
      earth.updatePath(0,current);
      earth.updatePath(3,track);
    }
    earth.update(position,[],null,craftFrame(v));
  }
  reset.onclick=()=>earth?.reset();
  async function load(){
    if(loading||failed||earth)return;
    loading=true;
    try{
      const {mountLiveEarth}=await import('./live-earth.js');
      if(!latest||!host.isConnected)return;
      earth=mountLiveEarth(viewport,fallback);
      draw(true);
    }catch{fallback()}finally{loading=false}
  }
  const clear=()=>{host.hidden=true;latest=revision=null;earth?.dispose();earth=null};
  return {clear,paint(values,time,history){
    if(!values?.['transfer.phase']||!values['transfer.reference_m']?.length||
       values['transfer.target_orbit']?.length!==8||!orbitVector(values,'position_m').every(Number.isFinite)){
      clear();return;
    }
    latest={values,time,history};
    host.hidden=false;
    renderTimeline(host.querySelector('.burn-timeline'),values,time);
    const readings=transferMetrics(values);
    if(Number.isFinite(values['propulsion.fuel_mass_kg']))
      readings.splice(1,0,['剩余推进剂',Number(values['propulsion.fuel_mass_kg'].toFixed(6))+' kg']);
    metrics.replaceChildren(...readings.map(([key,value])=>{
      const line=document.createElement('div'),title=document.createElement('dt'),reading=document.createElement('dd');
      title.textContent=key;reading.textContent=value;line.append(title,reading);
      return line;
    }));
    const n=values['transfer.navigation_status'],fix=Number(values['transfer.correction_start_s']?.toFixed(6));
    host.querySelector('.transfer-navigation').textContent=[
      values['transfer.compensate_j2']?'J2 迭代补偿':values['transfer.j2']?'J2 摄动':'中心引力',
      n===-1?'沿用原计划 · '+(values['transfer.navigation_warning']||'定轨或修正未完成'):
      n===1?'五帧定轨至 '+Number(values['transfer.estimate_s'].toFixed(6))+' s':
      n===2?'五帧定轨完成 · 修正 '+fix+' s':'',
    ].filter(Boolean).join(' · ');
    if(earth)draw();else load();
  }};
}
