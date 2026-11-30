'use strict';
function interpolateLivePose(scene, before, after, fraction){
  const blend=(a,b)=>a+(b-a)*fraction;
  if(scene.kind==='orbit-position')return before.map((value,index)=>blend(value,after[index]));
  const offset=scene.kind==='orbit'?2:0;
  const a=before.slice(offset),b=after.slice(offset);
  const normA=Math.hypot(...a),normB=Math.hypot(...b);
  if(Math.abs(normA-1)>0.01||Math.abs(normB-1)>0.01)return null;
  const start=a.map(value=>value/normA),end=b.map(value=>value/normB);
  const dot=Math.max(-1,Math.min(1,start.reduce((sum,value,index)=>sum+value*end[index],0)));
  if(dot<0)for(let i=0;i<end.length;i++)end[i]=-end[i];
  let q;
  if(Math.abs(dot)>0.9995){
    q=start.map((value,index)=>blend(value,end[index]));
    const norm=Math.hypot(...q);q=q.map(value=>value/norm);
  }else{
    const angle=Math.acos(Math.abs(dot)),sin=Math.sin(angle);
    const left=Math.sin((1-fraction)*angle)/sin,right=Math.sin(fraction*angle)/sin;
    q=start.map((value,index)=>left*value+right*end[index]);
  }
  return [...before.slice(0,offset).map((value,index)=>blend(value,after[index])),...q];
}

function readLiveGroundLink(values){
  const [station,active,...position]=wholeGroundLinkFields.map(field=>values?.[field]);
  if(!Number.isInteger(station)||station<0||![0,1,false,true].includes(active))return null;
  if(station&&!position.every(Number.isFinite))return null;
  if(station&&Number.isFinite(values[groundStationHeightField]))position.push(values[groundStationHeightField]);
  return {station,active:Boolean(active),position};
}

const liveMissionModes=['待机','观测','数传','安全','观测与数传（兼容）'];
const liveMissionModeKeys=['standby','observation','downlink','safe','inertialPoint'];
const commandMonitorFields=['mission.mode_code','mission.downlink_requested','comm.active','comm.downlink_rate_bps',
  'mission.timeline.status','mission.timeline.completed_steps','mission.timeline.remaining_steps','mission.timeline.total_steps',
  'mission.payload_requested','payload.active','payload.generated_bps',
  'adcs.actuator.primary_code','adcs.control.strategy_code','adcs.control.loop_enabled','adcs.control.active',
  'eps.pdu.adcs_enabled','eps.loads.adcs_power_w','eps.battery_soc','label.power_safe_mode_engaged',
  'eps.pdu.payload_enabled','eps.pdu.comm_enabled','eps.pdu.heater_enabled',
  ...['bus','adcs','payload','comm','heater'].flatMap(branch=>[
    'eps.pdu.'+branch+'_limit_w','eps.pdu.'+branch+'_requested_power_w',
    'eps.pdu.'+branch+'_delivered_power_w','eps.pdu.'+branch+'_limited_power_w',
  ]),
  'thermal.heater.heater_on','thermal.heater.power_w','thermal.heater.delivered_heat_w',
  'thermal.heater.node_temp_k','thermal.heater.setpoint_k','thermal.heater.hysteresis_k','thermal.heater.max_power_w',
  'propulsion.enabled','propulsion.burn_active','propulsion.burn_permitted','propulsion.burn_request_status',
  'propulsion.thruster_count','propulsion.min_pulse_s','propulsion.burn_command_on_time_s',
  'propulsion.total_thrust_n','propulsion.fuel_mass_kg',
  ...wholePowerBranches.map(([key])=>key)];

function liveBatteryState(energy,capacity,previousEnergy,previousCapacity){
  if(![energy,capacity,previousEnergy,previousCapacity].every(Number.isFinite)||capacity!==previousCapacity)return null;
  return energy>previousEnergy?'充电中':energy<previousEnergy?'放电中':'未充放电';
}

function liveTimeline(canvas,lanes){
  const ctx=canvas.getContext('2d');
  const height=canvas.height;
  let lastSample,lastCount;
  return function draw(samples){
    const newest=samples.at(-1);
    const width=Math.max(160,Math.round(canvas.clientWidth));
    if(newest===lastSample&&samples.length===lastCount&&width===canvas.width)return;
    if(width!==canvas.width)canvas.width=width;
    lastSample=newest;lastCount=samples.length;
    ctx.clearRect(0,0,width,height);
    if(!newest)return;
    const start=samples[0].t,end=newest.t;
    const plots=lanes.map(lane=>{
      const series=lane.series??[lane];
      const values=series.flatMap(({read})=>samples.map(read).filter(Number.isFinite));
      const [min,max]=lane.bounds?.(values)??[0,Math.max(1,...values)];
      return {series,min,max,format:lane.format};
    });
    const laneHeight=(height-24)/lanes.length;
    ctx.font='13px system-ui';ctx.fillStyle='#b8ced8';
    const labelWidth=Math.max(...plots.flatMap(({format,min,max})=>[min,max].map(value=>ctx.measureText(format(value)).width)));
    const right=width-12,left=Math.min(width*.48,Math.max(54,Math.ceil(labelWidth)+10));
    const x=t=>left+(right-left)*(t-start)/(end-start||1);
    plots.forEach(({series,format,min,max},i)=>{
      const base=(i+1)*laneHeight-6,top=i*laneHeight+9;
      const y=value=>base-(base-top)*(value-min)/(max-min);
      ctx.fillStyle=series.length===1?series[0].color:'#b8ced8';
      ctx.fillText(format(max),3,top+4,left-7);ctx.fillText(format(min),3,base+4,left-7);
      ctx.lineWidth=1;ctx.strokeStyle='#415b69';ctx.beginPath();ctx.moveTo(left,base);ctx.lineTo(right,base);ctx.stroke();
      if(min<0&&max>0){ctx.beginPath();ctx.moveTo(left,y(0));ctx.lineTo(right,y(0));ctx.stroke()}
      for(const {read,color,stepped} of series){
        ctx.strokeStyle=ctx.fillStyle=color;ctx.lineWidth=2;ctx.beginPath();
        let previous=null;
        for(const point of samples){
          const value=read(point);
          if(!Number.isFinite(value)){previous=null;continue}
          const px=x(point.t),py=y(value);
          if(previous&&point.sequence===previous.sequence+1){
            if(stepped)ctx.lineTo(px,y(read(previous)));
            ctx.lineTo(px,py);
          }else ctx.moveTo(px,py);
          previous=point;
        }
        ctx.stroke();
        if(Number.isFinite(read(newest))){
          ctx.beginPath();ctx.arc(x(end),y(read(newest)),3,0,2*Math.PI);ctx.fill();
        }
      }
    });
    ctx.fillStyle='#b8ced8';ctx.fillText(start+' s',left,height-5);
    if(end!==start){ctx.textAlign='right';ctx.fillText(end+' s',right,height-5);ctx.textAlign='left'}
  };
}

function mountLiveSolarCard(host){
  const panel=document.createElement('section');
  panel.className='live-solar';panel.hidden=true;
  panel.innerHTML='<section class="live-solar-metrics"><p>光照 <strong data-solar-light>—</strong></p>'+
    '<p>太阳电池阵功率 <strong data-solar-power>—</strong></p></section>'+
    '<canvas width="560" height="104" aria-label="太阳电池阵功率曲线，使用原始遥测"></canvas>';
  host.append(panel);
  const lightLabel=panel.querySelector('[data-solar-light]'),powerLabel=panel.querySelector('[data-solar-power]');
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {read:point=>point.solar?.[1],format:value=>value.toFixed(0)+' W',color:'#78daca'},
  ]);
  return {
    select(available){panel.hidden=!available;this.paint(null,[])},
    paint(solar,samples){
      if(panel.hidden)return;
      const [light,power]=solar??[];
      const state=light==null?'missing':light===0?'umbra':light===1?'sunlit':'penumbra';
      if(panel.dataset.illumination!==state)panel.dataset.illumination=state;
      const labels={missing:'缺测',umbra:'全影',sunlit:'日照',penumbra:'半影'};
      const lightText=solar?labels[state]+' · '+(light*100).toFixed(1)+'%':'缺测';
      const powerText=solar?power.toFixed(1)+' W':'缺测';
      if(lightLabel.textContent!==lightText)lightLabel.textContent=lightText;
      if(powerLabel.textContent!==powerText)powerLabel.textContent=powerText;
      draw(samples);
    }
  };
}

function mountLivePowerView(host){
  const panel=document.createElement('section');
  panel.className='live-power';panel.hidden=true;
  panel.innerHTML='<section class="live-power-heading"><p class="live-power-soc">荷电状态 <strong data-power-soc>—</strong></p>'+
    '<strong data-battery-state title="依据相邻原始遥测帧的电池储能变化判定">—</strong></section>'+
    '<section class="live-power-metrics"><p class="live-power-generation">发电 <strong data-power-generation>—</strong></p>'+
    '<p class="live-power-load" title="实际供给各用电设备的总功率">总负载 <strong data-power-load>—</strong></p>'+
    '<small data-power-light hidden></small></section>'+
    '<section class="live-branch-power" hidden aria-label="支路实际功耗"><dl>'+
    [...wholePowerBranches,[null,'其他负载']].map(([,label])=>'<section><dt>'+label+'</dt><dd>—</dd></section>').join('')+
    '</dl><p data-branch-change></p></section>'+
    '<canvas height="190" aria-label="总负载功率和荷电状态，共用时间轴"></canvas>';
  host.append(panel);
  const soc=panel.querySelector('[data-power-soc]'),state=panel.querySelector('[data-battery-state]');
  const generation=panel.querySelector('[data-power-generation]'),load=panel.querySelector('[data-power-load]');
  const lightLabel=panel.querySelector('[data-power-light]');
  const branches=panel.querySelector('.live-branch-power'),branchReadings=branches.querySelectorAll('dd');
  const branchChange=panel.querySelector('[data-branch-change]');
  const genRead=point=>point.v[1],loadRead=point=>point.values?.[wholeBranchTotal]??Math.max(0,point.v[1]-point.v[2]);
  const watt=value=>value.toFixed(1)+' W',percent=value=>value.toFixed(3)+'%';
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {format:watt,read:loadRead,color:'#b8c5f2'},
    {read:point=>100*point.v[3],format:percent,color:'#78daca',bounds:values=>[
      Math.max(0,Math.floor((Math.min(...values)-.01)*100)/100),
      Math.min(100,Math.ceil((Math.max(...values)+.01)*100)/100),
    ]},
  ]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[])},
    paint(frame,samples){
      if(panel.hidden)return;
      const [light,,,ratio,energy,capacity]=frame?.v??[];
      const previous=samples.at(-2);
      const flow=frame&&previous?.sequence===frame.sequence-1?liveBatteryState(energy,capacity,previous.v[4],previous.v[5]):null;
      state.dataset.batteryState=({'充电中':'charging','放电中':'discharging','未充放电':'idle'})[flow]??'unknown';
      state.textContent=flow??(frame?'等待下一帧':'—');
      soc.textContent=frame?percent(ratio*100):'—';
      generation.textContent=frame?watt(genRead(frame)):'—';
      load.textContent=frame?watt(loadRead(frame)):'—';
      const actual=wholePowerBranches.map(([key])=>frame?.values?.[key]);
      branches.hidden=!actual.every(Number.isFinite);
      if(!branches.hidden){
        const other=Math.max(0,loadRead(frame)-actual.reduce((sum,value)=>sum+value,0));
        [...actual,other].forEach((value,index)=>branchReadings[index].textContent=watt(value));
        branchReadings[5].parentElement.hidden=other<0.1;
        branchChange.textContent='';
        for(let i=samples.length-1;i>0;i--){
          const after=samples[i],before=samples[i-1];
          if(after.sequence!==before.sequence+1)continue;
          const changes=wholePowerBranches.flatMap(([key,label])=>{
            const delta=after.values?.[key]-before.values?.[key];
            const switched=(before.values?.[key]>=0.1)!==(after.values?.[key]>=0.1);
            return Number.isFinite(delta)&&(switched||Math.abs(delta)>=5)
              ?[label+' '+(delta>0?'+':'')+watt(delta)]:[];
          });
          if(changes.length){
            branchChange.textContent='最近明显变化 · '+after.t.toFixed(2)+' s · '+changes.join('，');
            break;
          }
        }
      }
      lightLabel.hidden=!frame;
      lightLabel.textContent=light===0?'全影':light===1?'日照':'半影';
      draw(samples);
    }
  };
}

function mountLiveThermalView(host){
  const panel=document.createElement('section');
  panel.className='live-thermal';panel.hidden=true;
  panel.innerHTML='<section class="live-thermal-heading"><p>蓄电池温度 <strong data-thermal-temp>—</strong></p>'+
    '<p>蓄电池加热器 <strong data-thermal-heater>—</strong></p></section>'+
    '<section class="live-thermal-metrics"><p>加热器供热 <strong data-thermal-heat>—</strong></p>'+
    '<p>整星散热器排热 <strong data-thermal-radiator>—</strong></p></section>'+
    '<section class="live-thermal-metrics live-battery-heat" hidden aria-label="蓄电池热收支">'+
    batteryHeatTerms.map(([,label])=>'<p>'+label+' <strong>—</strong></p>').join('')+
    '<small>正值流入蓄电池，负值流出</small></section>'+
    '<canvas aria-label="蓄电池温度和热流，共用时间轴"></canvas>';
  host.append(panel);
  const temp=panel.querySelector('[data-thermal-temp]'),heater=panel.querySelector('[data-thermal-heater]');
  const heat=panel.querySelector('[data-thermal-heat]'),radiator=panel.querySelector('[data-thermal-radiator]');
  const budget=panel.querySelector('.live-battery-heat'),readings=budget.querySelectorAll('strong');
  const canvas=panel.querySelector('canvas');
  canvas.height=matchMedia('(max-width:540px)').matches?190:300;
  const celsius=value=>value.toFixed(3)+' °C',watt=value=>value.toFixed(1)+' W';
  const rejectedHeat=point=>point.v[3]+point.v[4];
  const temperatureLane={read:point=>point.v[0],format:celsius,color:'#78daca',bounds:values=>[
      Math.floor((Math.min(...values)-.01)*100)/100,Math.ceil((Math.max(...values)+.01)*100)/100,
    ]};
  const drawLegacy=liveTimeline(canvas,[temperatureLane,
    {format:watt,bounds:values=>[Math.min(0,...values),Math.max(1,...values)],
      series:[{read:point=>point.v[2],color:'#efd095',stepped:true},
      {read:rejectedHeat,color:'#b8c5f2'}]},
  ]);
  const drawBudget=liveTimeline(canvas,[temperatureLane,
    {read:point=>point.values?.['thermal.battery.net_heat_w'],format:batteryHeatUnit,color:'#efd095',
      bounds:values=>[Math.min(0,...values),Math.max(1,...values)]}]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[])},
    paint(frame,samples){
      if(panel.hidden)return;
      const [temperature,on,heatPower]=frame?.v??[];
      temp.textContent=frame?celsius(temperature):'—';
      heater.textContent=frame?(on?'已开启':'已关闭'):'—';
      heater.toggleAttribute('data-active',Boolean(on));
      heat.textContent=frame?watt(heatPower):'—';
      radiator.textContent=frame?watt(rejectedHeat(frame)):'—';
      const terms=batteryHeatTerms.map(([key])=>frame?.values?.[key]);
      const available=terms.every(Number.isFinite);
      budget.hidden=!available;
      heat.closest('section').hidden=available;
      if(available)terms.forEach((value,index)=>readings[index].textContent=batteryHeatUnit(value));
      (available?drawBudget:drawLegacy)(samples);
    }
  };
}

function mountLiveFlightView(host,signal){
  const board=document.createElement('section');
  board.className='live-flight';board.hidden=true;
  board.innerHTML='<section class="live-mobile-views" role="group" aria-label="主画面" hidden>'+
    '<button type="button" data-mobile-flight="attitude" aria-pressed="true">姿态</button>'+
    '<button type="button" data-mobile-flight="orbit" aria-pressed="false">轨道</button></section>'+
    '<section class="live-flight-visuals" hidden>'+
    '<section data-flight-orbit><h4>轨道 <small data-orbit-frame>地心惯性系</small></h4>'+
    '<section class="live-earth" hidden><section class="live-earth-controls" aria-label="地球视角">'+
    '<button type="button" aria-label="缩小地球">−</button><button type="button" aria-label="放大地球">＋</button>'+
    '<button type="button">重置视角</button></section></section>'+
    '<canvas width="640" height="410" aria-label="轨道位置、近期轨迹与星地连线"></canvas>'+
    '<p class="live-earth-note" hidden></p>'+
    '<p class="live-ground-link" data-ground-state="missing"></p></section>'+
    '<section data-flight-attitude><h4>姿态 <small>星体轴在惯性系中的方向</small></h4>'+
    '<section class="live-attitude-3d" hidden><section class="live-earth-controls" aria-label="姿态视角">'+
    '<button type="button" aria-label="缩小整星模型">−</button><button type="button" aria-label="放大整星模型">＋</button>'+
    '<button type="button" aria-label="重置姿态视角">重置视角</button></section></section>'+
    '<canvas width="640" height="410" aria-label="星体三轴姿态"></canvas>'+
    '<p class="live-attitude-error" hidden>姿态四元数无效</p><p class="live-earth-note" data-attitude-note hidden></p>'+
    '<p class="live-axis-key" hidden><span>星体轴 B</span><span>惯性轴 N</span></p></section></section>';
  host.append(board);
  const visuals=board.querySelector('.live-flight-visuals');
  const mobileViews=board.querySelector('.live-mobile-views');
  const mobileButtons=[...mobileViews.querySelectorAll('button')];
  const narrow=matchMedia('(max-width:540px)');
  board.dataset.mobileFlight='attitude';
  for(const button of mobileButtons)button.onclick=()=>{
    board.dataset.mobileFlight=button.dataset.mobileFlight;
    for(const item of mobileButtons)item.setAttribute('aria-pressed',String(item===button));
    paintOrbit();paintAttitude();
  };
  const orbit=board.querySelector('[data-flight-orbit]'),attitude=board.querySelector('[data-flight-attitude]');
  const fallback=orbit.querySelector(':scope > canvas'),earthHost=orbit.querySelector('.live-earth');
  const attitudeFallback=attitude.querySelector(':scope > canvas'),attitudeHost=attitude.querySelector('.live-attitude-3d');
  const attitudeNote=attitude.querySelector('[data-attitude-note]');
  const axisKey=attitude.querySelector('.live-axis-key');
  const frameLabel=orbit.querySelector('[data-orbit-frame]'),earthNote=orbit.querySelector('.live-earth-note');
  const orbitContext=fallback.getContext('2d'),attitudeContext=attitudeFallback.getContext('2d');
  orbitContext.scale(2,2);attitudeContext.scale(2,2);
  const link=orbit.querySelector('.live-ground-link'),attitudeError=attitude.querySelector('.live-attitude-error');
  const solar=mountLiveSolarCard(board);
  let latestFrame=null,recentTrack=[],earth=null,loading=false,unavailable=false;
  let attitudeFrame=null,attitudeModel=null,attitudeLoading=false,attitudeUnavailable=false,showAttitudeLight=false;
  const [zoomOut,zoomIn,reset]=earthHost.querySelectorAll('button');
  zoomOut.onclick=()=>earth?.zoom(1.22);zoomIn.onclick=()=>earth?.zoom(.82);reset.onclick=()=>earth?.reset();
  const [attitudeOut,attitudeIn,attitudeReset]=attitudeHost.querySelectorAll('button');
  attitudeOut.onclick=()=>attitudeModel?.zoom(1.22);attitudeIn.onclick=()=>attitudeModel?.zoom(.82);attitudeReset.onclick=()=>attitudeModel?.reset();
  function fallBack(){unavailable=true;earth?.dispose();earth=null;paintOrbit()}
  function fallBackAttitude(){attitudeUnavailable=true;attitudeModel?.dispose();attitudeModel=null;paintAttitude()}
  function paintAttitude(){
    if(board.hidden||attitude.hidden||!attitudeFrame||
      (!mobileViews.hidden&&narrow.matches&&board.dataset.mobileFlight!=='attitude'))return;
    if(!attitudeModel&&!attitudeLoading&&!attitudeUnavailable){
      attitudeLoading=true;
      import('./live-attitude.js?v=4').then(module=>module.mountLiveAttitude(attitudeHost,fallBackAttitude,signal)).then(model=>{
        if(signal.aborted){model?.dispose();return}
        attitudeModel=model;attitudeLoading=false;paintAttitude();
      }).catch(()=>{if(!signal.aborted)fallBackAttitude()});
    }
    const {quaternion,light}=attitudeFrame;
    attitudeHost.hidden=!attitudeModel;attitudeFallback.hidden=Boolean(attitudeModel);
    axisKey.hidden=!attitudeModel;
    attitudeError.hidden=attitudeModel?attitudeModel.update(quaternion,light):
      renderLiveScene(attitudeContext,{kind:'spacecraft-attitude'},quaternion,[],0,light);
    const illumination=typeof light!=='number'?'光照缺测':light===0?'全影':light===1?'日照':'半影';
    const note=attitudeModel?(showAttitudeLight?illumination:''):
      attitudeUnavailable?'三维模型不可用，已切换到姿态示意':'正在加载整星三维模型…';
    if(attitudeNote.textContent!==note)attitudeNote.textContent=note;
    attitudeNote.hidden=!note;
  }
  function paintOrbit(){
    if(board.hidden||orbit.hidden||!latestFrame||
      (!mobileViews.hidden&&narrow.matches&&board.dataset.mobileFlight!=='orbit'))return;
    const {v,groundLink,orbitPosition}=latestFrame;
    const eligible=Boolean(orbitPosition&&!unavailable);
    if(eligible&&!earth&&!loading){
      loading=true;
      import('./live-earth.js?v=3').then(module=>{
        if(signal.aborted)return;
        earth=module.mountLiveEarth(earthHost,fallBack);
        loading=false;paintOrbit();
      }).catch(()=>{if(!signal.aborted)fallBack()});
    }
    const showing=Boolean(eligible&&earth);
    earthHost.hidden=!showing;fallback.hidden=showing;
    frameLabel.textContent=showing?'地心惯性系 XYZ':'地心惯性系 XY';
    earthNote.hidden=false;
    const note=showing?'近 30 s 轨迹 · 地球纹理示意':!orbitPosition?'此会话仅有二维轨道数据':
      unavailable?'三维渲染不可用，已切换到二维轨道':'正在加载三维地球…';
    if(earthNote.textContent!==note)earthNote.textContent=note;
    if(showing)earth.update(orbitPosition,recentTrack,groundLink);
    else renderLiveScene(orbitContext,{kind:'orbit-position'},v,recentTrack,0,undefined,groundLink);
    const state=!groundLink?'missing':!groundLink.station?'unavailable':groundLink.active?'active':'inactive';
    const label=groundLink?.station?groundLink.station+' 号地面站 · '+(groundLink.active?'链路接通':'链路未接通')+
      (showing&&groundLink.position.length!==3?' · 缺少三维站位':''):
      state==='missing'?'星地链路缺测':'无可用地面站';
    if(link.dataset.groundState!==state)link.dataset.groundState=state;
    if(link.textContent!==label)link.textContent=label;
  }
  narrow.addEventListener('change',()=>{paintOrbit();paintAttitude()},{signal});
  signal.addEventListener('abort',()=>{earth?.dispose();attitudeModel?.dispose()},{once:true});
  return {
    select(visible,hasOrbit,hasAttitude,hasSolar,overview){
      board.hidden=!visible;orbit.hidden=!hasOrbit;attitude.hidden=!hasAttitude;
      mobileViews.hidden=!overview;
      visuals.classList.toggle('is-combined',hasOrbit&&hasAttitude);
      latestFrame=null;recentTrack=[];attitudeFrame=null;showAttitudeLight=overview;
      visuals.hidden=true;solar.select(hasSolar);
    },
    clear(){latestFrame=null;recentTrack=[];attitudeFrame=null;visuals.hidden=true;solar.paint(null,[])},
    paint(scene,frame,track,samples){
      visuals.hidden=orbit.hidden&&attitude.hidden;
      const {v}=frame;
      latestFrame=frame;recentTrack=track;paintOrbit();
      if(!attitude.hidden){
        const values=scene.kind==='orbit'?v.slice(2):v;
        attitudeFrame={quaternion:values,light:frame.solar?.[0]};paintAttitude();
      }
      solar.paint(frame.solar,samples);
    }
  };
}

function liveDownlinkStatus(values){
  if(!values)return '等待遥测';
  if(values['comm.downlink_rate_bps']>0)return '下传中';
  if(values['mission.downlink_requested']===0||values['mission.downlink_requested']===false)return '未请求下传';
  if(values['data.storage_bits']===0)return '星上无待传数据';
  if(values['label.power_safe_mode_engaged'])return '安全保护限制下传';
  if(values['comm.radio.selected_station']===0){
    return values['comm.geometric_access']?'等待地面站开放窗口':'等待可用地面站';
  }
  if([0,false].includes(values['eps.pdu.comm_enabled']))return '等待数传支路供电';
  if([0,false].includes(values['comm.command_permitted']))return '等待下传指向许可';
  if(values['comm.transmitter.startup_ready']===false)return '等待发射机启动';
  if(values['comm.active'])return '链路接通 · 暂无交付';
  if(values['comm.link_budget.margin_ok']===false){
    return Number.isFinite(values['comm.link_budget.margin_db'])?'链路余量不足':'等待有效射频链路';
  }
  return values['comm.link_budget.margin_ok']==null?'等待链路 · 当前帧缺少诊断遥测':'等待有效射频链路';
}

function mountLiveMissionView(host){
  const panel=document.createElement('section');
  panel.className='live-mission';panel.hidden=true;
  panel.innerHTML='<section class="live-mission-heading"><p>当前任务模式 <strong data-mission-mode>—</strong></p>'+
    '<span data-mission-protection hidden>供电保护生效</span></section>'+
    '<table aria-label="任务请求与实际执行"><thead><tr><th scope="col">任务</th><th scope="col">请求</th><th scope="col">实际执行</th></tr></thead>'+
    '<tbody><tr><th scope="row">载荷观测</th><td data-request="observation">—</td><td data-execution="observation">—</td></tr>'+
    '<tr><th scope="row">数据下传</th><td data-request="downlink">—</td><td data-execution="downlink">—</td></tr></tbody></table>'+
    '<p class="live-mission-legend"><span>观测执行</span><span>下传执行</span></p>'+
    '<canvas height="144" aria-label="观测和下传实际执行时序，共用时间轴"></canvas>';
  host.append(panel);
  const mode=panel.querySelector('[data-mission-mode]'),protection=panel.querySelector('[data-mission-protection]');
  const requests=panel.querySelectorAll('[data-request]'),executions=panel.querySelectorAll('[data-execution]');
  const requestLabel=value=>value==null?'—':value?'已请求':'未请求';
  const executionLabel=value=>value?'执行':'空闲';
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {read:point=>Number(Boolean(point.v[2])),format:executionLabel,color:'#78daca',stepped:true},
    {read:point=>Number(point.v[4]>0),format:executionLabel,color:'#efd095',stepped:true},
  ]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[])},
    paint(frame,samples){
      if(panel.hidden)return;
      const [code,observationRequested,observing,downlinkRequested,deliveredRate,protecting]=frame?.v??[];
      mode.textContent=frame?(liveMissionModes[code]??'未知模式'):'—';
      protection.hidden=!protecting;
      requests[0].textContent=requestLabel(observationRequested);
      requests[1].textContent=requestLabel(downlinkRequested);
      executions[0].textContent=frame?(observing?'观测中':'未观测'):'—';
      executions[1].textContent=frame?liveDownlinkStatus(frame.values):'—';
      executions[0].toggleAttribute('data-active',Boolean(observing));
      executions[1].toggleAttribute('data-active',deliveredRate>0);
      draw(samples);
    }
  };
}

function mountLiveTransferCard(host,kind){
  const observation=kind==='observation';
  const source=observation?'载荷观测':'星上存储',destination=observation?'星上存储':'地面接收';
  const rateTitle=observation?'实际数据生成率':'实际下传速率';
  const panel=document.createElement('section');
  panel.className='live-transfer live-'+kind;panel.hidden=true;
  panel.innerHTML='<section class="live-transfer-heading"><p class="live-transfer-flow"><span>'+source+'</span><i aria-hidden="true"></i><span>'+destination+'</span></p>'+
    '<strong data-transfer-state>等待遥测</strong></section>'+
    '<section class="live-transfer-metrics">'+
    '<p class="live-transfer-rate">'+rateTitle+'<strong data-transfer-rate>—</strong></p>'+
    '<p class="live-transfer-store">星上存储占用<strong data-transfer-storage>—</strong>'+
    (observation?'<small>累计写入 <b data-transfer-written>—</b></small>':'')+'</p></section>'+
    '<canvas height="144" aria-label="'+rateTitle+'与星上存储占用，共用时间轴"></canvas>';
  host.append(panel);
  const stateLabel=panel.querySelector('[data-transfer-state]'),rateLabel=panel.querySelector('[data-transfer-rate]');
  const storageLabel=panel.querySelector('[data-transfer-storage]'),writtenLabel=panel.querySelector('[data-transfer-written]');
  const rateUnit=value=>value.toFixed(1)+' kbit/s',storageUnit=value=>value.toFixed(3)+' Mbit';
  const draw=liveTimeline(panel.querySelector('canvas'),[
    {read:point=>point.v[1]/1000,format:rateUnit,color:'#78daca',stepped:true},
    {read:point=>point.v[2]/1e6,format:storageUnit,color:'#efd095'},
  ]);
  return {
    select(visible){panel.hidden=!visible;this.paint(null,[],false)},
    paint(frame,samples,running){
      if(panel.hidden)return;
      const [active,rate,stored,capacity,total]=frame?.v??[];
      const previous=samples.at(-2);
      const writing=observation&&active&&previous&&previous.sequence===frame.sequence-1&&total>previous.v[4];
      let status='等待遥测';
      if(frame){
        if(observation){
          status=active?'观测中':total>0||samples.some(sample=>sample.v[0])?'观测已结束':'等待观测';
        }else status=liveDownlinkStatus(frame.values);
      }
      stateLabel.textContent=status;
      rateLabel.textContent=frame?rateUnit(rate/1000):'—';
      storageLabel.textContent=frame?(stored/1e6).toFixed(3)+' / '+storageUnit(capacity/1e6):'—';
      if(writtenLabel)writtenLabel.textContent=frame?storageUnit(total/1e6):'—';
      panel.classList.toggle('is-delivering',Boolean(running&&(observation?writing:rate>0)));
      draw(samples);
    }
  };
}

function liveEulerAngles(quaternion){
  const norm=Math.hypot(...quaternion);
  if(!quaternion.every(Number.isFinite)||Math.abs(norm-1)>.01)return null;
  const [w,x,y,z]=quaternion.map(value=>value/norm);
  const pitch=Math.max(-1,Math.min(1,2*(w*y-z*x)));
  return [Math.atan2(2*(w*x+y*z),1-2*(x*x+y*y)),Math.asin(pitch),
    Math.atan2(2*(w*z+x*y),1-2*(y*y+z*z))].map(rad=>rad*180/Math.PI);
}

function liveAttitudeTarget(angles){
  const [r,p,y]=angles.map(deg=>deg*Math.PI/360);
  const [cr,cp,cy]=[r,p,y].map(Math.cos),[sr,sp,sy]=[r,p,y].map(Math.sin);
  let q=[cr*cp*cy+sr*sp*sy,sr*cp*cy-cr*sp*sy,cr*sp*cy+sr*cp*sy,cr*cp*sy-sr*sp*cy];
  if(q[0]<0)q=q.map(value=>-value);
  return {q,mrp:q.slice(1).map(value=>value/(1+q[0]))};
}

function mountLiveOverview(host,openDetail){
  const panel=document.createElement('nav');
  panel.className='live-overview-status';panel.setAttribute('aria-label','分系统状态与详情');panel.hidden=true;
  const rows=[['mission','任务'],['power','电源'],['thermal','热控'],['downlink','数传'],['spacecraft-attitude','三轴姿态']].map(([kind,label])=>{
    const button=document.createElement('button');button.type='button';button.dataset.overviewDetail=kind;
    button.innerHTML='<span>'+label+'</span><strong>—</strong><small hidden></small>';
    button.onclick=()=>openDetail(kind);
    panel.append(button);
    return {kind,button,primary:button.querySelector('strong'),secondary:button.querySelector('small')};
  });
  host.append(panel);
  return {
    select(visible){panel.hidden=!visible;this.paint(null)},
    setAvailable(kinds){
      for(const {button,kind} of rows)button.disabled=!kinds.has(kind);
    },
    paint(values){
      if(panel.hidden)return;
      const {mode,observation,protection,soc,batteryState,temperature,heater,rate,downlink,quaternion}=values??{};
      const angles=quaternion?liveEulerAngles(quaternion):null;
      const readings=[
        [Number.isFinite(mode)?(liveMissionModes[mode]??'未知模式'):null,protection?'供电保护':observation?'正在观测':null],
        [Number.isFinite(soc)?(soc*100).toFixed(1)+'%':null,batteryState],
        [Number.isFinite(temperature)?temperature.toFixed(2)+' °C':null,heater==null?null:heater?'加热器开':'加热器关'],
        [Number.isFinite(rate)?(rate>0?(rate/1000).toFixed(1)+' kbit/s':downlink):null,null],
        [angles?.map((value,index)=>['滚转','俯仰','偏航'][index]+' '+value.toFixed(1)+'°').join('　'),angles?'ZYX 欧拉角':null],
      ];
      rows.forEach(({primary,secondary},index)=>{
        const [value,detail]=readings[index];
        if(primary.textContent!==(value??'—'))primary.textContent=value??'—';
        secondary.hidden=!detail;
        if(secondary.textContent!==(detail??''))secondary.textContent=detail??'';
      });
    },
  };
}

function readLiveOverview(values,sequence,last){
  const energy=values['eps.battery_energy_j'],capacity=values['eps.battery_capacity_j'];
  const previous=last?.sequence===sequence-1?last.overview:null;
  return {energy,capacity,batteryState:liveBatteryState(energy,capacity,previous?.energy,previous?.capacity),
    quaternion:attitudeQuaternion.map(field=>values[field]),
    mode:values['mission.mode_code'],observation:values['payload.active'],protection:values['label.power_safe_mode_engaged'],
    soc:values['eps.battery_soc'],temperature:values['thermal.battery_temp_c'],heater:values['thermal.heater.heater_on'],
    rate:values['comm.downlink_rate_bps'],downlink:liveDownlinkStatus(values)};
}

function mountLiveObject(host, object, signal, sessionId, initialSnapshot, publishTime,showOverview=false,publishFrame){
  const picker=document.createElement('select'),canvas=document.createElement('canvas'),status=document.createElement('p');
  const whole=object.object_id==='whole_spacecraft';
  picker.setAttribute('aria-label','观测对象与遥测量');
  canvas.width=640;canvas.height=240;canvas.hidden=true;
  canvas.style.height='auto';canvas.setAttribute('aria-label','对象实时状态');
  const stage=document.createElement('section');stage.className='live-scene-stage';
  const art=object.object_id.startsWith('component.')&&window.createEquipmentPortrait?.(object.object_id.slice(10));
  if(art)stage.append(art);stage.append(canvas);
  const toolbar=document.createElement('section');toolbar.className='live-view-toolbar';
  const back=document.createElement('button');back.type='button';back.textContent='返回总览';back.hidden=true;
  toolbar.append(back,picker);
  host.append(toolbar,...(whole?[status,stage]:[stage,status]));
  if(whole)status.className='live-frame-status';
  status.textContent='读取会话遥测…';
  const display=document.createElement('section');display.className='live-primary-display';display.hidden=true;host.append(display);
  const flight=whole?mountLiveFlightView(display,signal):null;
  let openDetail=()=>{};
  const overview=showOverview?mountLiveOverview(display,kind=>openDetail(kind)):null;
  const mission=whole?mountLiveMissionView(host):null;
  const power=whole?mountLivePowerView(host):null;
  const thermal=whole?mountLiveThermalView(host):null;
  const actuators=document.createElement('section');
  actuators.className='live-actuator-view';actuators.hidden=true;
  actuators.innerHTML='<header>主用执行机构 <strong>—</strong><span data-switch-policy></span></header>'+
    '<p data-switch-event></p><dl>'+
    '<div><dt>反作用轮电机反力矩</dt><dd>—</dd></div>'+
    '<div><dt>CMG 星体力矩</dt><dd>—</dd></div><div><dt>指向误差</dt><dd>—</dd></div></dl>';
  host.append(actuators);
  const actuatorReadouts=actuators.querySelectorAll('strong,dd');
  const actuatorPolicy=actuators.querySelector('[data-switch-policy]');
  const actuatorEvent=actuators.querySelector('[data-switch-event]');
  function paintActuators(frame){
    const [primary,wheel,cmg,error]=frame?.v??[];
    const data=[actuatorNames[primary]??'—',actuatorTorque(wheel),actuatorTorque(cmg),
      Number.isFinite(error)?error.toFixed(3)+'°':'—'];
    actuatorReadouts.forEach((node,i)=>{node.textContent=data[i]});
    actuatorPolicy.textContent=frame?frame.values[actuatorAutomaticField]?'自动切换':'手动选组':'';
    actuatorEvent.textContent=actuatorSwitchLabel(frame?.values);
    actuatorEvent.hidden=!actuatorEvent.textContent;
  }
  const transferCards=whole?new Map(['downlink','observation'].map(kind=>[kind,mountLiveTransferCard(host,kind)])):new Map();
  const path='/interactive/sessions/'+encodeURIComponent(sessionId);
  const request=async url=>{
    const r=await fetch(url,{signal});if(!r.ok)throw Error();return r.json();
  };
  const narrow=matchMedia('(max-width:540px)'),reduceMotion=matchMedia('(prefers-reduced-motion: reduce)');
  const ctx=canvas.getContext('2d');
  let timer,animation,generation=0,snapshot=initialSnapshot,syncView=()=>{};
  const stopAnimation=()=>cancelAnimationFrame(animation);
  signal.addEventListener('abort',()=>{clearTimeout(timer);stopAnimation()},{once:true});
  function initialize(){
    const streams=initialSnapshot.telemetry_catalog||[];
    const legacyPower=!streams.some(stream=>wholePowerFields.every(field=>stream.fields.includes(field)));
    const legacyThermal=!streams.some(stream=>wholeThermalFields.every(field=>stream.fields.includes(field)));
    const scenes=liveScenes(object.object_id,{rw_configuration:'pyramid_4',active_attitude_actuator:'cmg_pyramid',propulsion_enabled:true,legacyPower,legacyThermal});
    const sceneStream=streams.find(stream=>stream.stream_id==='scene.'+object.object_id);
    const choices=scenes.map(scene=>({scene,stream:[sceneStream,...streams]
      .find(stream=>stream&&scene.fields.every(field=>stream.fields.includes(field)))})).filter(choice=>choice.stream);
    if(!choices.length){picker.hidden=true;status.textContent='此会话未发布对应的状态通道。';return}
    const flightChoice=choices.find(({scene})=>scene.kind==='orbit');
    if(overview&&flightChoice)choices.unshift({...flightChoice,scene:{...flightChoice.scene,name:'总览',overview:true}});
    const overviewIndex=choices.findIndex(({scene})=>scene.overview);
    overview?.setAvailable(new Set(choices.map(({scene})=>scene.kind)));
    const groups=new Map();
    choices.forEach(({scene},i)=>{
      if(scene.group&&!groups.has(scene.group)){
        const g=document.createElement('optgroup');g.label=scene.group;groups.set(scene.group,g);picker.append(g);
      }
      (groups.get(scene.group)||picker).append(new Option(scene.name,String(i)));
    });
    picker.hidden=choices.length===1;
    function selectView(){
      const ticket=++generation,{scene,stream}=choices[Number(picker.value)];
      const summarizing=Boolean(scene.overview);
      const orbit=scene.kind==='orbit'||scene.kind==='orbit-position';
      const pose=orbit||scene.kind==='spacecraft-attitude';
      const flightScene=whole&&(pose||scene.kind==='solar');
      const missionScene=scene.kind==='mission';
      const powerScene=scene.kind==='power';
      const thermalScene=scene.kind==='thermal';
      const actuatorScene=scene.kind==='actuators';
      const transfer=transferCards.get(scene.kind);
      const showGroundLink=orbit&&wholeGroundLinkFields.every(field=>stream.fields.includes(field));
      const showSolar=!summarizing&&flightScene&&wholeSolarFields.every(field=>stream.fields.includes(field));
      stage.hidden=Boolean(transfer)||flightScene||missionScene||powerScene||thermalScene||actuatorScene;
      actuators.hidden=!actuatorScene;paintActuators(null);
      display.hidden=!flightScene;display.classList.toggle('is-overview',summarizing);
      back.hidden=summarizing||overviewIndex<0;
      for(const card of transferCards.values())card.select(card===transfer);
      flight?.select(flightScene,orbit,pose&&scene.kind!=='orbit-position',showSolar,summarizing);
      overview?.select(summarizing);
      mission?.select(missionScene);
      power?.select(powerScene);
      thermal?.select(thermalScene);
      clearTimeout(timer);stopAnimation();canvas.hidden=true;status.textContent='等待有效遥测帧';
      publishTime(null);
      let seq=-1,phase=0,previous=null,history=[],last=null,polling=false,urgent=false;
      let seenTime=-Infinity,terminalPolls=0;
      const chartHistory=[];
      function paint(frame,raw){
        if(raw)publishFrame?.(frame);
        canvas.hidden=stage.hidden;
        // The pose may be interpolated, but its trail can only use samples already reached.
        const visibleHistory=orbit?history.filter(([t])=>t<=frame.t&&t>=frame.t-30):history;
        const label=stage.hidden?'':renderLiveScene(ctx,scene,frame.v,visibleHistory,phase);
        const samples=chartHistory.filter(point=>point.t<=frame.t&&point.t>=frame.t-600);
        transfer?.paint(frame,samples,snapshot.state==='RUNNING');
        if(flightScene)flight.paint(scene,frame,visibleHistory,samples);
        if(summarizing)overview.paint(frame.overview);
        if(missionScene)mission.paint(frame,samples);
        if(powerScene)power.paint(frame,samples);
        if(thermalScene)thermal.paint(frame,samples);
        if(actuatorScene)paintActuators(frame);
        const caption=whole?(label?label+' · ':'')+(raw?'原始帧 #'+frame.sequence:'帧间过渡'):
          label+'　'+Number(frame.t.toPrecision(9))+' s';
        if(status.textContent!==caption)status.textContent=caption;
        publishTime(frame.t);
      }
      function present(from,to){
        stopAnimation();
        if(!from||!pose||snapshot.state!=='RUNNING'||reduceMotion.matches||
          to.sequence!==from.sequence+1||to.t<=from.t){
          paint(to,true);return;
        }
        const duration=Math.min(450,1000*(to.t-from.t)/(snapshot.rate||1)),start=performance.now();
        function animate(now){
          const fraction=Math.min(1,(now-start)/duration);
          const values=interpolateLivePose(scene,from.v,to.v,fraction);
          if(fraction>=1||!values){paint(to,true);return}
          const orbitPosition=from.orbitPosition&&to.orbitPosition?values.slice(0,2).concat(
            from.orbitPosition[2]+(to.orbitPosition[2]-from.orbitPosition[2])*fraction):null;
          paint({v:values,t:from.t+(to.t-from.t)*fraction,solar:from.solar,groundLink:from.groundLink,overview:from.overview,orbitPosition},false);
          animation=requestAnimationFrame(animate);
        }
        animation=requestAnimationFrame(animate);
      }
      const isTerminal=()=>['COMPLETED','FAILED','ABORTED'].includes(snapshot.state);
      syncView=()=>{
        stopAnimation();
        if(last)paint(last,true);
        clearTimeout(timer);
        if(polling)urgent=true;else poll();
      };
      async function poll(){
        polling=true;
        try{
          const batch=await request(path+'/telemetry/'+encodeURIComponent(stream.stream_id)+'?after_sequence='+seq);
          if(signal.aborted||ticket!==generation)return;
          if(batch.gap){
            if(actuatorScene)paintActuators(null);
            previous=null;phase=0;history=[];last=null;stopAnimation();
            chartHistory.length=0;flight?.clear();overview?.paint(null);mission?.paint(null,[]);power?.paint(null,[]);thermal?.paint(null,[]);transfer?.paint(null,[],false);
            canvas.hidden=true;status.textContent='遥测缺测';publishTime(null);
          }
          const from=last;
          let changed=false;
          for(const f of batch.frames){
            if(f.sequence<=seq)continue;
            if(snapshot.state==='PAUSED'&&f.sim_time_s>snapshot.sim_time_s)break;
            seq=f.sequence;
            const t=f.sim_time_s,v=scene.fields.map(k=>f.values?.[k]).map(x=>typeof x==='boolean'?Number(x):x);
            if(Number.isFinite(t))seenTime=t;
            if(f.quality!=='GOOD'||!Number.isFinite(t)||!v.every(Number.isFinite)){
              if(actuatorScene)paintActuators(null);
              last=null;previous=null;phase=0;history=[];stopAnimation();
              chartHistory.length=0;flight?.clear();overview?.paint(null);mission?.paint(null,[]);power?.paint(null,[]);thermal?.paint(null,[]);transfer?.paint(null,[],false);
              canvas.hidden=true;status.textContent='遥测缺测';publishTime(null);continue;
            }
            if(scene.kind==='wheel'&&previous)phase+=(v[0]+previous[1])*(t-previous[0])/2;
            const z=f.values?.[orbitHeightField];
            const orbitPosition=orbit&&Number.isFinite(z)?[v[0],v[1],z]:null;
            previous=[t,...v];history.push(orbitPosition?[t,...orbitPosition]:orbit?previous.slice(0,3):previous);if(history.length>90)history.shift();
            const values=flightScene?wholeSolarFields.map(field=>f.values?.[field]):[];
            const solar=values.length&&values.every(Number.isFinite)&&values[0]>=0&&values[0]<=1?values:null;
            const groundLink=showGroundLink?readLiveGroundLink(f.values):null;
            const summary=summarizing?readLiveOverview(f.values,seq,last):null;
            last={t,v,sequence:seq,solar,groundLink,overview:summary,orbitPosition,values:f.values};
            if(showSolar||transfer||powerScene||thermalScene||missionScene){
              chartHistory.push(last);
              if(chartHistory.length>1201)chartHistory.shift();
            }
            changed=true;
          }
          if(changed&&last)present(from,last);
        }catch{
          if(signal.aborted||ticket!==generation)return;
          stopAnimation();if(last)paint(last,true);
          status.textContent='遥测连接中断';
        }finally{
          polling=false;
          const waitingForFinalFrame=isTerminal()&&seenTime<snapshot.sim_time_s&&terminalPolls++<3;
          if(!signal.aborted&&ticket===generation&&(!isTerminal()||waitingForFinalFrame)){
            timer=setTimeout(poll,urgent?0:500);urgent=false;
          }
        }
      }
      poll();
    }
    let manuallySelected=false;
    function goTo(index){
      if(index<0)return;
      manuallySelected=true;picker.value=String(index);selectView();
      picker.focus({preventScroll:true});
    }
    back.onclick=()=>goTo(overviewIndex);
    openDetail=kind=>goTo(choices.findIndex(({scene})=>scene.kind===kind));
    function chooseDefault(){
      const preferred=narrow.matches?'spacecraft-attitude':'orbit';
      const i=overviewIndex>=0?overviewIndex:choices.findIndex(choice=>choice.scene.kind===preferred);
      picker.value=String(Math.max(0,i));selectView();
    }
    picker.onchange=()=>{manuallySelected=true;selectView()};
    narrow.addEventListener('change',()=>{if(whole&&overviewIndex<0&&!manuallySelected)chooseDefault()},{signal});
    reduceMotion.addEventListener('change',()=>syncView(),{signal});
    chooseDefault();
  }
  try{initialize()}catch{if(!signal.aborted)status.textContent='无法读取实时会话'}
  return next=>{
    const changed=next.state!==snapshot.state||(next.state!=='RUNNING'&&next.sim_time_s!==snapshot.sim_time_s);
    snapshot=next;
    if(changed)syncView();
  };
}
function mountLiveCommands(scene,signal,send,readAcks,storageKey){
  const pendingStates=['RECEIVED','VALIDATED','QUEUED','EXECUTING'];
  const targets={
    'session.mode.set':['切换任务模式','whole_spacecraft'],
    'mission.timeline.load':['装载任务时间线','whole_spacecraft'],
    'mission.timeline.control.set':['启停或取消任务时间线','whole_spacecraft'],
    'adcs.target.set':['设置目标姿态','subsystem.adcs'],
    'adcs.strategy.set':['切换姿控策略','subsystem.adcs'],
    'adcs.actuator.set':['切换主用执行机构','subsystem.adcs'],
    'adcs.control.set':['启停姿态闭环','subsystem.adcs'],
    'eps.load.set':['接通或断开支路','subsystem.eps'],
    'eps.protection.set':['启停低荷电任务保护','subsystem.eps'],
    'eps.branch.limit.set':['调整配电支路功率上限','whole_spacecraft'],
    'comm_data.generate':['生成测试数据','subsystem.comm_data'],
    'comm_data.downlink.set':['开始或停止下传','subsystem.comm_data'],
    'payload.observation.set':['请求或停止载荷观测','whole_spacecraft'],
    'payload.data_rate.set':['设置载荷数据生成率','whole_spacecraft'],
    'thermal.heater.control.set':['热控加热器启停与模式','whole_spacecraft'],
    'thermal.heater.parameters.set':['调整热控加热器参数','whole_spacecraft'],
    'propulsion.burn.set':['推进点火与停止','whole_spacecraft'],
  };
  const loadOptions=[['adcs','姿控'],['payload','载荷'],['downlink','数传'],['heater','加热器']];
  const names=Object.fromEntries(loadOptions);
  const dialog=document.createElement('dialog'),openButton=document.createElement('button');
  const strip=document.createElement('section');
  openButton.type='button';openButton.textContent='遥控指令';openButton.className='live-open-command';
  openButton.setAttribute('aria-haspopup','dialog');
  dialog.className='live-command-dialog';dialog.setAttribute('aria-labelledby','liveCommandTitle');
  dialog.innerHTML='<header><h3 id="liveCommandTitle">遥控指令</h3><button type="button" data-close-command>关闭</button></header>'+
    '<form autocomplete="off"><label>指令<select name="operation" aria-label="指令"></select></label>'+
    '<section class="live-command-fields"></section><p data-command-hint></p>'+
    '<p data-command-error role="alert"></p><button type="submit">发送指令</button></form>';
  strip.className='live-command-status';
  strip.innerHTML='<strong data-current-mode>当前模式 · 等待遥测</strong>'+
    '<p data-command-ack role="status"></p><p data-command-effect></p>';
  scene.before(strip,dialog);
  const form=dialog.querySelector('form'),picker=form.elements.operation,submit=form.querySelector('[type=submit]');
  const fields=dialog.querySelector('.live-command-fields'),hint=form.querySelector('[data-command-hint]');
  const error=form.querySelector('[data-command-error]'),modeLine=strip.querySelector('[data-current-mode]');
  const receipt=strip.querySelector('[data-command-ack]'),effect=strip.querySelector('[data-command-effect]');
  let snapshot,frame,last,sending=false,readParameters,readExecuteAt;
  try{last=JSON.parse(sessionStorage.getItem(storageKey))}catch{}
  for(const [key,[label]] of Object.entries(targets))picker.add(new Option(label,key));
  const accepting=()=>['READY','RUNNING','PAUSED'].includes(snapshot?.state);
  const write=(node,value)=>{if(node.textContent!==value)node.textContent=value};
  function addField(key,title,input){
    const label=document.createElement('label');
    label.textContent=title;input.name=key;input.setAttribute('aria-label',title);
    label.append(input);fields.append(label);return input;
  }
  function select(key,title,options){
    const field=addField(key,title,document.createElement('select'));
    for(const [value,text] of options)field.add(new Option(text,value));
    return field;
  }
  function number(key,title,value,min,max,step='any'){
    const field=addField(key,title,document.createElement('input'));
    field.type='number';field.required=true;field.step=step;field.value=value;field.min=min;field.max=max;
    return field;
  }
  function render(){
    fields.replaceChildren();form.removeAttribute('data-attitude');error.textContent='';hint.textContent='';
    const operation=picker.value;
    if(operation==='mission.timeline.load'){
      const schedule=addField('schedule','任务时间线（每行：相对秒数,模式）',document.createElement('textarea'));
      schedule.rows=6;
      schedule.value=last?.operation===operation&&last.parameters?.schedule
        ?last.parameters.schedule.map(row=>row.join(',')).join('\n')
        :'5,observation\n30,downlink\n45,safe';
      hint.textContent='时间相对装载时刻，须严格递增并落在仿真积分步上。模式可用 standby、observation、downlink、safe。装载后需单独启动。';
      readParameters=()=>{
        const modes={standby:0,observation:1,downlink:2,safe:3};
        const rows=schedule.value.split(/\r?\n/).map((line,index)=>{
          const value=line.trim();
          if(!value)return null;
          const parts=value.split(/[，,\s]+/).filter(Boolean);
          if(parts.length!==2)throw new Error('第 '+(index+1)+' 行格式应为：秒数,模式');
          const time=Number(parts[0]);
          const mode=Object.prototype.hasOwnProperty.call(modes,parts[1])?modes[parts[1]]:Number(parts[1]);
          if(!Number.isFinite(time)||!Number.isInteger(mode)||mode<0||mode>3)
            throw new Error('第 '+(index+1)+' 行时间或模式无效');
          return [time,mode];
        }).filter(Boolean);
        if(!rows.length)throw new Error('至少需要一条任务时间线记录');
        return {schedule:rows};
      };
    }else if(operation==='mission.timeline.control.set'){
      const action=select('action','时间线操作',[
        ['start','启动'],['pause','暂停'],['resume','继续'],['cancel','取消剩余任务'],
      ]);
      const status=frame?.values?.['mission.timeline.status'];
      hint.textContent='当前状态：'+({0:'未装载',1:'已装载',2:'运行中',3:'已暂停',4:'已完成',5:'已取消'}[status]??'等待遥测')+
        '。暂停会冻结后续任务时间；继续时自动顺延剩余任务。取消会清除未执行任务。';
      readParameters=()=>({action:action.value});
    }else if(operation==='session.mode.set'){
      const mode=select('mode','目标任务模式',liveMissionModeKeys.map((key,i)=>[key,liveMissionModes[i]]));
      mode.value=liveMissionModeKeys[frame?.values?.['mission.mode_code']]??'standby';
      readParameters=()=>({mode:mode.value});
    }else if(operation==='adcs.strategy.set'){
      const strategy=select('strategy','姿控策略',[
        ['inertial_pointing','惯性指向'],['coast','关闭姿态反馈'],
      ]);
      strategy.value=frame?.values?.['adcs.control.strategy_code']===1?'coast':'inertial_pointing';
      hint.textContent='惯性指向使用当前参考姿态与姿控闭环；自由漂浮关闭姿态反馈但保留刚体动力学。';
      readParameters=()=>({strategy:strategy.value});
    }else if(operation==='adcs.actuator.set'){
      const options=[['wheels',actuatorNames[1]],['cmg_pyramid',actuatorNames[2]]];
      if(snapshot?.telemetry_catalog?.some(stream=>stream.fields.includes(actuatorAutomaticField)))
        options.push(['auto','恢复自动切换']);
      const primary=select('actuator','目标主用执行机构',options);
      primary.value=frame?.values?.['adcs.actuator.primary_code']===2?'wheels':'cmg_pyramid';
      hint.textContent='手动指定后保持主用。启用了自动策略的任务可在此恢复自动切换。';
      readParameters=()=>({actuator:primary.value});
    }else if(operation==='adcs.target.set'){
      form.dataset.attitude='';
      hint.textContent='目标姿态采用地心惯性系的 ZYX 欧拉角。';
      const inputs=['滚转','俯仰','偏航'].map((axis,i)=>number('attitude_'+i,axis+'（°）',
        last?.operation===operation?(last.angles?.[i]??0):0,i===1?-90:-180,i===1?90:180));
      readParameters=()=>{
        const angles=inputs.map(input=>input.valueAsNumber),target=liveAttitudeTarget(angles);
        return {sigma_rn:target.mrp,angles,q:target.q};
      };
    }else if(operation==='eps.load.set'){
      const load=select('load_id','供电支路',loadOptions);
      const action=select('enabled','供电请求',[['on','接通'],['off','断开']]);
      hint.textContent='实际供电和功耗由配电许可及设备状态决定。';
      readParameters=()=>({load_id:load.value,enabled:action.value==='on'});
    }else if(operation==='eps.branch.limit.set'){
      const labels={bus:'平台',adcs:'姿控',payload:'载荷',comm:'数传',heater:'加热器'};
      const available=Object.keys(labels).filter(branch=>
        Number.isFinite(frame?.values?.['eps.pdu.'+branch+'_limit_w']));
      const branch=select('branch','可调功率限制器',available.map(key=>[key,labels[key]]));
      const current=frame?.values?.['eps.pdu.'+branch.value+'_limit_w']??0;
      const initial=last?.operation===operation&&available.includes(last.parameters.branch)
        ?last.parameters.limit_w:current;
      const limit=number('limit_w','支路功率上限（W）',initial,0,500,0.1);
      branch.onchange=()=>{
        const value=frame?.values?.['eps.pdu.'+branch.value+'_limit_w'];
        if(Number.isFinite(value))limit.value=String(value);
      };
      hint.textContent='只调整当前会话已装载的动态支路限制器；不改变设备额定功率。调低后实际供电按比例受限，调高后仍受设备本身和电池能力约束。';
      readParameters=()=>({branch:branch.value,limit_w:limit.valueAsNumber});
    }else if(operation==='comm_data.downlink.set'){
      const action=select('enabled','下传操作',[['on','开始下传'],['off','停止下传']]);
      const rate=number('rate_bps','请求速率（bit/s）',1500000,1,1000000000);
      hint.textContent='实际下传速率受链路、配电和待传数据约束。';
      const updateRate=()=>{rate.disabled=action.value==='off';rate.parentElement.hidden=rate.disabled};
      action.onchange=updateRate;updateRate();
      readParameters=()=>({enabled:!rate.disabled,rate_bps:rate.disabled?0:rate.valueAsNumber});
    }else if(operation==='payload.observation.set'){
      const action=select('enabled','观测请求',[['on','请求观测'],['off','停止观测']]);
      hint.textContent='实际观测受任务保护、供电、热控和指向许可约束。';
      readParameters=()=>({enabled:action.value==='on'});
    }else if(operation==='payload.data_rate.set'){
      const current=frame?.values?.['payload.generated_bps'];
      const rate=number('rate_bps','数据生成率（bit/s）',last?.operation===operation?last.parameters.rate_bps:current>0?current:2500000,0,1000000000);
      hint.textContent='载荷获准观测后，按设定值生成数据。';
      readParameters=()=>({rate_bps:rate.valueAsNumber});
    }else if(operation==='comm_data.generate'){
      const bits=number('bits','测试数据量（bit）',1000000,0,1000000000,'1');
      hint.textContent='测试数据在载荷获准生成数据时写入。';
      readParameters=()=>({bits:bits.valueAsNumber});
    }else if(operation==='propulsion.burn.set'){
      const current=frame?.values??{};
      const action=select('action','推进操作',[['start','开始点火'],['stop','停止点火']]);
      const count=Math.max(0,Math.min(2,Math.floor(Number(current['propulsion.thruster_count']??2))));
      const thruster=select('thruster_index','推力器',Array.from(
        {length:Math.max(1,count)},(_,i)=>[String(i), '推力器 '+(i+1)],
      ));
      if(last?.operation===operation&&Number.isInteger(last.parameters?.thruster_index))
        thruster.value=String(last.parameters.thruster_index);
      const minPulse=Math.max(0.01,Number(current['propulsion.min_pulse_s']??0.05));
      const duration=number('duration_s','点火持续时间（s）',
        last?.operation===operation?Math.max(minPulse,last.parameters.duration_s):Math.max(0.5,minPulse),
        minPulse,10,0.01);
      const updateDuration=()=>{
        duration.disabled=action.value==='stop';
        duration.parentElement.hidden=duration.disabled;
      };
      action.onchange=updateDuration;updateDuration();
      hint.textContent='单次点火请求直接进入 Basilisk 原生推力器指令。实际执行受推进剂、低荷电保护和安全模式约束；停止操作会发送零点火指令并清除剩余点火计划。';
      readParameters=()=>({
        action:action.value,
        thruster_index:Number(thruster.value),
        duration_s:action.value==='start'?duration.valueAsNumber:0,
      });
    }else if(operation==='thermal.heater.control.set'){
      const mode=select('mode','加热器控制模式',[
        ['auto','自动温控'],['on','强制开启'],['off','强制关闭'],
      ]);
      mode.value=last?.operation===operation?last.parameters.mode:'auto';
      hint.textContent='仅控制整星模型中的蓄电池加热器。强制开启仍受 EPS 配电许可和支路限功率约束；自动模式恢复温控回差逻辑。';
      readParameters=()=>({mode:mode.value});
    }else if(operation==='thermal.heater.parameters.set'){
      const current=frame?.values??{};
      const setpoint=number('setpoint_k','目标温度（K）',
        last?.operation===operation?last.parameters.setpoint_k:(current['thermal.heater.setpoint_k']??286),240,310);
      const hysteresis=number('hysteresis_k','温控回差全宽（K）',
        last?.operation===operation?last.parameters.hysteresis_k:(current['thermal.heater.hysteresis_k']??5),0,20);
      const power=number('power_w','加热器请求功率（W）',
        last?.operation===operation?last.parameters.power_w:(current['thermal.heater.max_power_w']??12),0,100);
      hint.textContent='修改实际 Basilisk 热控加热器的温度设定、回差和请求功率；实际耗电及供热以遥测为准。';
      readParameters=()=>({
        setpoint_k:setpoint.valueAsNumber,
        hysteresis_k:hysteresis.valueAsNumber,
        power_w:power.valueAsNumber,
      });
    }else{
      const attitude=operation==='adcs.control.set';
      const action=select('enabled',attitude?'闭环控制':'低荷电任务保护',[['on','启用'],['off','停用']]);
      hint.textContent=attitude?'停用后，星体继续按动力学演化。':'支路的低荷电配电门限继续生效。';
      readParameters=()=>({enabled:action.value==='on'});
    }
    const now=Number.isFinite(frame?.t)?frame.t:Number(snapshot?.sim_time_s??0);
    const lastTime=last?.operation===operation?last.execute_at_sim_time_s:undefined;
    const executeAt=number('execute_at_sim_time_s','执行时刻（仿真秒）',
      Number.isFinite(lastTime)?Math.max(now,lastTime):now,now,86400,0.01);
    readExecuteAt=()=>executeAt.valueAsNumber;
    hint.textContent+=(hint.textContent?' ':'')+'可设为当前时刻立即执行，也可填写未来仿真时刻定时执行；定时指令进入会话队列后按仿真时钟触发。';
  }
  function updatePropulsionAvailability(){
    const option=[...picker.options].find(item=>item.value==='propulsion.burn.set');
    if(!option)return;
    const available=frame?.values?.['propulsion.enabled']===1;
    option.disabled=option.hidden=!available;
  }
  function updatePduLimitAvailability(){
    const option=[...picker.options].find(item=>item.value==='eps.branch.limit.set');
    if(!option)return;
    const branches=['bus','adcs','payload','comm','heater'];
    const available=branches.some(branch=>
      Number.isFinite(frame?.values?.['eps.pdu.'+branch+'_limit_w']));
    option.disabled=option.hidden=!available;
  }
  function updateMissionTimelineAvailability(){
    const available=Number.isFinite(frame?.values?.['mission.timeline.status']);
    for(const operation of ['mission.timeline.load','mission.timeline.control.set']){
      const option=[...picker.options].find(item=>item.value===operation);
      if(option)option.disabled=option.hidden=!available;
    }
  }
  function updateAck(command,ack){
    if(command!==last||ack.command_id!==command.command_id||ack.sequence<(command.sequence??-1))return;
    Object.assign(command,ack);
    try{sessionStorage.setItem(storageKey,JSON.stringify(command))}catch{}
    paint();
  }
  function actual(command){
    if(command.state!=='ACKED')return '';
    if(!frame||frame.t+1e-8<command.sim_time_s)return '等待执行后的原始遥测';
    const values=frame.values??{},p=command.parameters;
    if(command.operation==='adcs.actuator.set'){
      const primary=actuatorNames[values['adcs.actuator.primary_code']];
      if(p.actuator==='auto'&&values[actuatorAutomaticField])return '已恢复自动切换 · 当前主用 '+(primary??'—');
      return primary?'当前主用 · '+primary:'等待主用状态遥测';
    }
    if(command.operation==='adcs.target.set'){
      const q=attitudeQuaternion.map(field=>values[field]),norm=Math.hypot(...q);
      if(!Number.isFinite(norm)||norm<=0||!command.q)return '';
      const dot=Math.abs(q.reduce((sum,value,i)=>sum+value*command.q[i],0)/norm);
      const errorDeg=Math.acos(Math.min(1,dot))*360/Math.PI;
      return (errorDeg<=1?'姿态已到位':'姿态调整中')+' · 误差 '+errorDeg.toFixed(2)+'° / 门限 1°';
    }
    if(command.operation==='eps.branch.limit.set'){
      const labels={bus:'平台',adcs:'姿控',payload:'载荷',comm:'数传',heater:'加热器'};
      const prefix='eps.pdu.'+p.branch+'_';
      const limit=values[prefix+'limit_w'],requested=values[prefix+'requested_power_w'];
      const delivered=values[prefix+'delivered_power_w'],limited=values[prefix+'limited_power_w'];
      if(![limit,requested,delivered,limited].every(Number.isFinite))return '等待支路功率遥测';
      return labels[p.branch]+'支路 · 上限 '+limit.toFixed(1)+' W · 请求 '+requested.toFixed(1)+
        ' W · 实际供电 '+delivered.toFixed(1)+' W · 限制 '+limited.toFixed(1)+' W';
    }
    if(command.operation==='eps.load.set'){
      const branch=p.load_id==='downlink'?'comm':p.load_id;
      const allowed=values['eps.pdu.'+branch+'_enabled'];
      const watts=p.load_id==='adcs'?values['eps.loads.adcs_power_w']:values['eps.branch.'+branch+'_power_w'];
      if(allowed==null)return '';
      const state=allowed?'配电已许可':'支路未获供电';
      return names[p.load_id]+' · '+state+(Number.isFinite(watts)?' · 实耗 '+watts.toFixed(1)+' W':'');
    }
    if(command.operation==='eps.protection.set'){
      const safe=values['label.power_safe_mode_engaged'],soc=values['eps.battery_soc'];
      if(![0,1,false,true].includes(safe)||!Number.isFinite(soc))return '等待电源保护与荷电遥测';
      return '低荷电保护请求 · '+(p.enabled?'启用':'停用')+
        ' · 当前安全保护'+(safe?'已触发':'未触发')+' · 荷电 '+(100*soc).toFixed(1)+'%';
    }
    if(command.operation==='comm_data.generate'){
      const stored=values['data.storage_bits'],rate=values['payload.generated_bps'];
      if(!Number.isFinite(stored))return '等待星上存储遥测';
      return '测试数据请求 '+p.bits+' bit · 当前星上存储 '+stored.toFixed(0)+' bit'+
        (Number.isFinite(rate)?' · 当前生成率 '+rate.toFixed(0)+' bit/s':'');
    }
    if(command.operation==='comm_data.downlink.set'&&values['comm.downlink_rate_bps']!=null){
      return '实际下传 · '+liveDownlinkStatus(values)+' · '+(values['comm.downlink_rate_bps']/1000).toFixed(1)+' kbit/s';
    }
    if(['payload.observation.set','payload.data_rate.set'].includes(command.operation)){
      const requested=values['mission.payload_requested'],active=values['payload.active'],rate=values['payload.generated_bps'];
      if(requested==null||active==null||!Number.isFinite(rate))return '等待载荷遥测';
      const state=active?'正在观测':requested?'等待观测许可':'未请求观测';
      return state+' · 实际 '+(rate/1000).toFixed(1)+' kbit/s'+
        (command.operation==='payload.data_rate.set'?' · 设定 '+(p.rate_bps/1000).toFixed(1)+' kbit/s':'');
    }
    if(['adcs.strategy.set','adcs.control.set'].includes(command.operation)){
      const strategy=values['adcs.control.strategy_code'],loop=values['adcs.control.loop_enabled'];
      const active=values['adcs.control.active'];
      if(![strategy,loop,active].every(Number.isFinite))return '等待姿控状态遥测';
      return '当前策略 · '+(strategy===1?'关闭姿态反馈':'惯性指向')+
        ' · 闭环'+(loop?'已启用':'已停用')+(active?'':' · 控制输出关闭');
    }
    if(['mission.timeline.load','mission.timeline.control.set'].includes(command.operation)){
      const status=values['mission.timeline.status'];
      const completed=values['mission.timeline.completed_steps'],remaining=values['mission.timeline.remaining_steps'];
      const total=values['mission.timeline.total_steps'];
      if(![status,completed,remaining,total].every(Number.isFinite))return '等待任务时间线遥测';
      const labels={0:'未装载',1:'已装载',2:'运行中',3:'已暂停',4:'已完成',5:'已取消'};
      return '时间线'+(labels[status]??'状态未知')+' · 已完成 '+completed+'/'+total+' · 剩余 '+remaining+' 项';
    }
    if(command.operation==='propulsion.burn.set'){
      if(values['propulsion.enabled']!==1)return '推进分系统未装载';
      const status=values['propulsion.burn_request_status'];
      const permitted=values['propulsion.burn_permitted'];
      const active=values['propulsion.burn_active'];
      const thrust=values['propulsion.total_thrust_n'];
      const fuel=values['propulsion.fuel_mass_kg'];
      const fuelText=Number.isFinite(fuel)?' · 剩余推进剂 '+fuel.toFixed(4)+' kg':'';
      if(p.action==='stop'){
        if(active===0&&(!Number.isFinite(thrust)||thrust<=1e-8))
          return '推进点火已停止 · 当前推力 0 N'+fuelText;
        return '停止请求已提交 · 等待零点火指令生效';
      }
      if(status===3)return '点火请求未执行 · 点火许可或点火计划约束未满足'+fuelText;
      if(active===1&&Number.isFinite(thrust)&&thrust>0)
        return '点火执行中 · 当前推力 '+thrust.toFixed(4)+' N'+fuelText;
      if(status===5)return '本次点火已完成 · 请求 '+p.duration_s.toFixed(2)+' s'+fuelText;
      if(permitted===0)return '未获点火许可 · 安全模式或低荷电保护阻止点火';
      return '点火请求已提交 · 等待实际推力与燃料遥测';
    }
    if(command.operation==='thermal.heater.control.set'){
      const active=values['thermal.heater.heater_on'],power=values['thermal.heater.power_w'];
      if(active==null||!Number.isFinite(power))return '等待热控加热器遥测';
      const state=active?'加热器实际开启':'加热器实际关闭';
      return state+' · 实际电功率 '+power.toFixed(1)+' W'+
        (p.mode==='auto'?' · 自动温控':p.mode==='on'?' · 强制开启请求':' · 强制关闭请求');
    }
    if(command.operation==='thermal.heater.parameters.set'){
      const setpoint=values['thermal.heater.setpoint_k'],hysteresis=values['thermal.heater.hysteresis_k'];
      const limit=values['thermal.heater.max_power_w'],actual=values['thermal.heater.power_w'];
      if(![setpoint,hysteresis,limit,actual].every(Number.isFinite))return '等待热控参数与遥测';
      return '参数已生效 · 设定 '+setpoint.toFixed(1)+' K · 回差 '+hysteresis.toFixed(1)+' K'+
        ' · 功率上限 '+limit.toFixed(1)+' W · 当前实耗 '+actual.toFixed(1)+' W';
    }
    return '';
  }
  function paint(){
    const mode=liveMissionModes[frame?.values?.['mission.mode_code']]??'等待遥测';
    write(modeLine,'当前模式 · '+mode);
    submit.disabled=sending||!accepting()||pendingStates.includes(last?.state);
    if(!last)return;
    const labels={ACKED:'已执行',FAILED:'执行失败',REJECTED:'未受理',EXPIRED:'已过期',UNKNOWN:'待确认'};
    const state=labels[last.state]??(!accepting()?'会话已结束':snapshot.state==='PAUSED'?'已排队，单步或继续后执行':'等待执行');
    const scheduled=Number.isFinite(last.execute_at_sim_time_s)
      ?' · 预定 '+last.execute_at_sim_time_s.toFixed(2)+' s':'';
    const time=last.state==='ACKED'&&Number.isFinite(last.sim_time_s)?' · 实际 '+last.sim_time_s.toFixed(2)+' s':'';
    write(receipt,'回执 · '+last.title+' · '+state+scheduled+time);
    write(effect,last.state==='FAILED'?(last.detail||last.reason_code||''):actual(last));
  }
  openButton.onclick=()=>{render();dialog.showModal();picker.focus()};
  dialog.querySelector('[data-close-command]').onclick=()=>dialog.close();
  picker.onchange=render;
  form.onsubmit=async event=>{
    event.preventDefault();
    if(submit.disabled)return;
    const operation=picker.value, [label,target]=targets[operation];
    let angles,q,parameters;
    try{
      const parsed=readParameters();
      ({angles,q}=parsed);
      parameters={...parsed};
      delete parameters.angles;delete parameters.q;
    }catch(e){error.textContent=e.message;return}
    const executeAt=readExecuteAt(),now=Number.isFinite(frame?.t)?frame.t:Number(snapshot?.sim_time_s??0);
    if(!Number.isFinite(executeAt)||executeAt<now-1e-8||executeAt>86400){
      error.textContent='执行时刻必须是当前仿真时刻或未来的 0～86400 秒范围内数值。';return;
    }
    const title=operation==='mission.timeline.load'?'装载任务时间线 · '+parameters.schedule.length+' 项':
      operation==='mission.timeline.control.set'?'任务时间线 · '+({start:'启动',pause:'暂停',resume:'继续',cancel:'取消'}[parameters.action]):
      operation==='session.mode.set'?label+' · '+liveMissionModes[liveMissionModeKeys.indexOf(parameters.mode)]:
      operation==='eps.load.set'?names[parameters.load_id]+'支路'+(parameters.enabled?'接通':'断开'):
      operation==='eps.branch.limit.set'?({bus:'平台',adcs:'姿控',payload:'载荷',comm:'数传',heater:'加热器'}[parameters.branch]+'支路功率上限 '+parameters.limit_w.toFixed(1)+' W'):
      operation==='comm_data.downlink.set'?(parameters.enabled?'开始下传':'停止下传'):
      operation==='thermal.heater.control.set'?'热控加热器 · '+({auto:'自动温控',on:'强制开启',off:'强制关闭'}[parameters.mode]):
      operation==='thermal.heater.parameters.set'?'热控加热器 · 参数调整':
      operation==='propulsion.burn.set'?(parameters.action==='start'?'推力器 '+(parameters.thruster_index+1)+' · 点火 '+parameters.duration_s.toFixed(2)+' s':'停止推进点火'):
      operation==='adcs.strategy.set'?'姿控策略 · '+(parameters.strategy==='coast'?'自由漂浮':'惯性指向'):label;
    const command={command_id:'tc-'+crypto.randomUUID(),operation,title,parameters,angles,q,
      execute_at_sim_time_s:executeAt,state:'RECEIVED'};
    last=command;sending=true;error.textContent='';paint();
    try{
      const ack=await send(command.command_id,operation,target,parameters,executeAt);
      updateAck(command,ack);
      if(pendingStates.includes(ack.state)||ack.state==='ACKED'){if(dialog.open)dialog.close()}
      else error.textContent='指令提交未成功，'+(ack.reason_code||'请检查会话状态后重试。');
    }catch(e){command.state='UNKNOWN';error.textContent=e.message}
    finally{sending=false;paint()}
  };
  signal.addEventListener('abort',()=>{if(dialog.open)dialog.close()},{once:true});
  return {
    openButton,
    observe(next){
      snapshot=next;
      const option=[...picker.options].find(item=>item.value==='adcs.actuator.set');
      option.disabled=option.hidden=!snapshot?.telemetry_catalog?.some(stream=>
        [...actuatorFields,cmgInstallField].every(field=>stream.fields.includes(field)));
      for(const candidate of picker.options)if(candidate.value.startsWith('payload.')){
        candidate.disabled=candidate.hidden=!snapshot?.payload_telecommands_supported;
      }
      updatePropulsionAvailability();
      updatePduLimitAvailability();
      updateMissionTimelineAvailability();
      paint();
    },
    publishFrame(next){frame=next;updatePropulsionAvailability();updatePduLimitAvailability();updateMissionTimelineAvailability();paint()},
    async poll(){
      if(sending||!last||(!pendingStates.includes(last.state)&&last.state!=='UNKNOWN'))return;
      const command=last;
      try{
        const {acks}=await readAcks(command.command_id);
        if(acks.length)updateAck(command,acks.at(-1));
      }catch{/* Keep the last known receipt until the next poll. */}
    },
  };
}

async function mountSessionConsole(panel,obj,continuous,signal,buildForm,{openMonitor,monitorOnly=false,groundZ=false,checkConfiguration,reviewConfiguration}={}){
  const node=(tag,text)=>{const e=document.createElement(tag);e.textContent=text;return e};
  const states={READY:'就绪',RUNNING:'运行中',PAUSED:'已暂停',COMPLETED:'已结束',FAILED:'失败',STOPPING:'正在结束'};
  const whole=obj.object_id==='whole_spacecraft';
  const storageKey='studio.live.'+obj.object_id+'.'+continuous;
  let id=sessionStorage.getItem(storageKey),busy=false,timer,sceneId,sceneRequest,syncScene;
  let snapshot,displayedTime=null;
  const heading=node('h3',(monitorOnly?'':obj.name_zh+' · ')+(continuous?'持续实时':'限时实时'));
  const duration=node('input','');duration.type='number';duration.value='60';duration.min='1';duration.max='86400';
  const label=node('label','运行时长（s）');label.append(duration);label.hidden=continuous||monitorOnly;
  const status=node('p','等待创建会话'),error=node('p',''),actions=node('footer',''),scene=node('section','');
  error.setAttribute('role','alert');
  panel.replaceChildren(heading,label,status,actions,scene,error);
  const commands=monitorOnly&&whole?mountLiveCommands(scene,signal,sendCommand,
    commandId=>json(path()+'/commands?command_id='+encodeURIComponent(commandId)),storageKey+'.command.'+id):null;
  const noSession=()=>{status.textContent='当前浏览器未找到此模式的整星实时会话。';actions.replaceChildren()};
  const path=()=>'/interactive/sessions/'+encodeURIComponent(id);
  async function sendCommand(command_id,operation,target,parameters,execute_at_sim_time_s){
    const s=await json(path());
    return json(path()+'/commands',{command_id,session_id:id,session_revision:s.revision,operation,target,parameters,
      actor_id:'browser-operator',actor_role:'operator',execute_at_sim_time_s});
  }
  function updateStatus(){
    if(!snapshot)return;
    const time=whole?displayedTime:snapshot.sim_time_s;
    const heading=states[snapshot.state]||snapshot.state;
    const display=time==null?'等待遥测':whole?'画面时间 '+time.toFixed(2)+' s':time.toFixed(1)+' s';
    const text=heading+'　'+display;
    if(status.textContent!==text)status.textContent=text;
  }
  function observe(next){
    snapshot=next;syncScene?.(next);updateStatus();commands?.observe(next);
  }
  const button=(name,fn,container=actions)=>{
    const b=node('button',name);b.type='button';b.onclick=async()=>{
      if(busy)return;busy=true;clearTimeout(timer);actions.querySelectorAll('button').forEach(el=>el.disabled=true);
      error.textContent='';
      try{await fn()}catch(e){error.textContent=e.message}
      finally{busy=false;if(!signal.aborted)await refresh()}
    };container.append(b);
  };
  function sessionForm(sources){
    const t=continuous?60:duration.valueAsNumber;
    if(!Number.isInteger(t)||t<1||t>86400)throw Error('运行时长须为 1 至 86400 秒的整数');
    return buildForm({duration_s:t,sample_s:0.5,step_s:0.1},sources);
  }
  async function create(){
    const sources=reviewConfiguration?new Map():undefined;
    const form=sessionForm(sources),scenes=liveScenes(obj.object_id,form.parameters.values);
    const review=reviewConfiguration?await reviewConfiguration(form,sources):null;
    if(signal.aborted)return;
    const {duration_s:t,sample_s:sample,step_s:step}=form.simulation;
    const otherFields=scenes.filter(scene=>scene.kind!=='observation').flatMap(scene=>scene.fields);
    const autoFields=form.parameters.values.adcs_auto_handover?[actuatorAutomaticField]:[];
    if(scenes.some(scene=>scene.kind==='actuators'))otherFields.push(...actuatorEventFields,...autoFields);
    const spatialFields=whole?[...wholeSolarFields,...wholeGroundLinkFields,orbitHeightField,
      wholeBranchTotal,...commandMonitorFields,
      ...batteryHeatTerms.map(([key])=>key),
      'eps.pdu.comm_enabled','comm.command_permitted','comm.geometric_access','comm.link_budget.margin_ok',
      'comm.link_budget.margin_db','comm.link_budget.predicted_ebn0_db']:[];
    if(review)spatialFields.push('adcs.rw.actual_friction_torque_nm_0');
    if(whole&&form.parameters.values.rf_transmitter_startup_delay_s!=null){
      spatialFields.push(...['requested','powered','ready','elapsed_s'].map(key=>'comm.transmitter.startup_'+key));
    }
    if(whole&&groundZ)spatialFields.push(groundStationHeightField);
    const fields=[...new Set([...otherFields,...spatialFields])];
    const stream_id='scene.'+obj.object_id;
    if(!fields.length)throw Error('此对象缺少可观测的实时遥测量');
    const sid='studio-'+crypto.randomUUID();
    const streams=[{stream_id,fields,sample_s:sample}];
    // A missing storage counter must not invalidate the other views' frames.
    if(whole)streams.push({stream_id:stream_id+'.observation',fields:[...new Set([...wholeObservationFields,...attitudeQuaternion,...commandMonitorFields,...autoFields])],sample_s:sample});
    const task_spec={parameters:form.parameters,simulation:{duration_s:t,sample_s:sample,solver:{step_s:step}},
      outputs:{telemetry_streams:[...streams,...(form.outputs?.telemetry_streams ?? [])]}};
    await json('/interactive/sessions',{session_id:sid,capability_id:obj.execution_capability_id,
      ...(review?{configuration_preview:review.rows}:{}),
      continuous,quantum_s:0.5,rate:1,paced:true,max_sim_time_s:t,task_spec});
    sceneRequest?.abort();syncScene=null;displayedTime=null;
    id=sid;sessionStorage.setItem(storageKey,id);
    if(openMonitor&&!signal.aborted)openMonitor();
  }
  async function control(action){
    const next=await json(path()+'/control',{action});
    if(!signal.aborted)observe(next);
  }
  function modeControls(){
    const command=node('section','');command.className='live-mode-command';
    const select=node('select','');select.setAttribute('aria-label','切换整星任务模式');
    liveMissionModeKeys.forEach((key,index)=>select.add(new Option(liveMissionModes[index],key)));
    command.append(select);actions.append(command);
    button('发送模式指令',async()=>{
      const ack=await sendCommand('tc-'+crypto.randomUUID(),'session.mode.set','whole_spacecraft',{mode:select.value});
      if(!['QUEUED','ACKED'].includes(ack.state))throw Error('切换指令：'+ack.reason_code);
      error.textContent='指令已提交，可在「任务模式与执行状态」查看生效结果。';
    },command);
  }
  function newButton(){
    if(checkConfiguration){
      button('检查配置',()=>checkConfiguration(sessionForm,signal,continuous));
      actions.lastElementChild.classList.add('live-check-configuration');
    }
    button('创建会话',create);
    if(checkConfiguration)actions.lastElementChild.classList.add('live-create-session');
  }
  async function refresh(){
    clearTimeout(timer);
    if(signal.aborted)return;
    if(!id){if(monitorOnly)noSession();else{actions.replaceChildren();newButton()}return}
    try{
      const s=await json(path());
      if(signal.aborted||busy)return;
      const active=['READY','RUNNING','PAUSED','STOPPING'].includes(s.state);
      observe(s);
      await commands?.poll();
      if(signal.aborted)return;
      duration.disabled=active;
      if(openMonitor){
        status.textContent=active?'已有实时会话':'上次实时会话已结束';
        actions.replaceChildren();button('打开实时监控',openMonitor);
        if(!active)newButton();
        return;
      }
      // Preserve keyboard focus and clicks across successive clock updates.
      if(actions.dataset.state!==s.state || actions.querySelector('button:disabled')){
        actions.dataset.state=s.state;actions.replaceChildren();
        for(const [from,name,action] of [['READY','启动','start'],['RUNNING','暂停','pause'],['PAUSED','继续','resume'],['PAUSED','单步','step']]){
          if(s.state===from)button(name,()=>control(action));
        }
        if(['RUNNING','PAUSED'].includes(s.state))button('结束会话',()=>control('stop'));
        if(whole&&['READY','RUNNING','PAUSED'].includes(s.state)){
          if(commands){
            commands.openButton.disabled=false;
            actions.append(commands.openButton);
          }
          else modeControls();
        }
        if(!active&&!monitorOnly)newButton();
      }
      if(sceneId!==id){
        sceneRequest?.abort();sceneRequest=new AbortController();
        sceneId=id;scene.replaceChildren();
        syncScene=mountLiveObject(scene,obj,sceneRequest.signal,id,s,time=>{
          if(whole){displayedTime=time;updateStatus()}
        },monitorOnly&&whole,frame=>commands?.publishFrame(frame));
      }
      if(active)timer=setTimeout(refresh,650);
    }catch(e){
      if(signal.aborted)return;error.textContent=e.message;actions.replaceChildren();
      button('重新连接',async()=>{});if(!monitorOnly)button('新建会话',create);
    }
  }
  signal.addEventListener('abort',()=>{clearTimeout(timer);sceneRequest?.abort()},{once:true});
  await refresh();
}
