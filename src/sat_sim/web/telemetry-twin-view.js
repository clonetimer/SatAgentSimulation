'use strict';
TelemetryTwin.mount = function(host,fields,{id,seek,config}){
  const channels=TelemetryTwin.available(fields);
  const root=host.shadowRoot??host.attachShadow({mode:'open'});
  root.innerHTML=`
    <link rel="stylesheet" href="/assets/telemetry-twin.css">
    <section aria-label="数字孪生">
      <div class="tools">
        <select aria-label="孪生信号"></select>
        <button type="button" class="compare" hidden>查看曲线估计</button>
        <button class="import" type="button">临时导入观测</button>
        <input type="file" hidden accept=".csv,.jsonl" aria-label="观测文件">
        <button class="clear" type="button" hidden>恢复物理域</button>
      </div>
      <p class="source" role="status"></p>
      <p role="alert" hidden></p>
      <div class="values">
        <div><span>仿真域</span><strong>—</strong></div>
        <div><span>观测</span><strong>—</strong></div>
        <div><span>曲线估计</span><strong>—</strong></div>
      </div>
      <canvas aria-label="原始仿真、观测和孪生估计随时间变化"></canvas>
      <div class="score"><span></span><button type="button" disabled>导出对照</button></div>
      <details><summary>观测格式与校正设置</summary>
        <div class="controls">
          <label>观测权重<select><option value="0.15">15%</option><option value="0.35" selected>35%</option><option value="0.7">70%</option></select></label>
          <label>校正截止（s）<input type="number" min="0" step="any" placeholder="持续校正"></label>
        </div>
        <p>按观测权重更新仿真偏差。填写截止时间后，固定偏差，用后续观测验证预测效果。留空时，先预测再用当前观测校正。误差按整个已读时间窗统计。</p>
        <p class="format"></p>
        <p>仅在本机处理文件。时间须与仿真同起点且严格递增，帧间观测按时间线性对齐仿真值，缺帧处重置估计。临时导入和调整仅影响当前曲线。重开任务后按保存的配置重算。</p>
      </details>
    </section>`;
  host.setAttribute('data-live','');
  const get=selector=>root.querySelector(selector);
  const channel=get('select'),file=get('[type=file]'),weight=get('label select'),until=get('[type=number]');
  const source=get('.source'),alert=get('[role=alert]'),score=get('.score span'),save=get('.score button');
  const canvas=get('canvas'),readings=root.querySelectorAll('strong');
  const fmt=x=>x==null?'—':String(Number(x.toFixed(5)));
  const preferred=config.wheel_tracking?'adcs.rw.viscous_friction_nms_0':config.attitude_tracking?'adcs.rw.viscous_friction_nms':config.thermal_tracking?'thermal.payload_capacity_j_k':config.power_tracking?'eps.effective_battery_capacity_wh':{capacity:'eps.battery_soc',solar:'eps.solar_array_power_w',thermal:'thermal.payload_temp_c',
    attitude:'adcs.pointing_error_deg',joint:'eps.battery_soc'}[config.fit_group];
  let c=channels.find(x=>x.key===preferred)??channels[0],frames=[],cursor=0,observations=null,revision=0,result=null,seed=null,chartRange;
  const compare=get('.compare');
  let modelView=!!(config.fit_group||config.power_tracking||config.thermal_tracking||config.attitude_tracking||config.wheel_tracking);
  compare.hidden=!modelView;
  compare.onclick=()=>{modelView=!modelView;refresh()};
  let series;
  let cutoff=config.cutoff??Infinity;
  weight.value=String(config.gain);
  until.value=config.cutoff??'';
  for(const item of channels)channel.add(new Option(item.label+'（'+item.unit+'）',item.key));
  channel.value=c.key;
  function refresh(){
    if(!observations||observations.kind==='physical'){
      observations={kind:'physical',data:frames.flatMap(({physical,t})=>{
        const v=physical?.[c.key];
        return Number.isFinite(v)?[{t,y:v*c.scale}]:[];
      })};
    }
    const points=observations.data;
    result=TelemetryTwin.track(frames,c,points,Number(weight.value),cutoff,seed);
    const n=result.matches.length,excluded=points.length-n+(observations?.skipped??0);
    get('.clear').hidden=observations.kind==='physical';
    source.textContent=(observations.kind==='physical'?'物理域观测':'外部观测 · '+observations.name)+
      ' · 已匹配 '+n+' 点'+(excluded?' · 未匹配 '+excluded+' 点':'')+
      (observations.skipped?'（含缺测 '+observations.skipped+' 点）':'')+
      (!modelView&&Number.isFinite(cutoff)?' · '+fmt(cutoff)+' s 后仅验证':'');
    get('.format').textContent='CSV 表头用 time_s,value，或每行一个 JSON 对象，value 的单位为 '+c.unit+
      '。也支持工作台导出的 '+c.key+' 列'+(c.scale===100?'（0 到 1）':'')+'。单个文件不超过 32 MB、10 万行。';
    compare.textContent=modelView?'查看曲线估计':'查看未校准基准';
    readings[0].previousElementSibling.textContent=modelView?'未校准基准':'仿真域';
    readings[2].previousElementSibling.textContent=modelView?'仿真域':'曲线估计';
    canvas.setAttribute('aria-label',modelView?'未校准基准、观测与仿真域对比':'仿真域、观测与曲线估计对比');
    series=modelView?{matches:result.matches,rows:result.rows.map((row,i)=>({
      ...row,base:frames[i].baseline[c.key]*c.scale,estimate:row.base
    }))}:result;
    get('.controls').hidden=modelView;
    get('.controls + p').hidden=modelView;
    save.disabled=!n;
    const unit=c.unit==='%'?' 个百分点':' '+c.unit;
    const label=Number.isFinite(cutoff)?'截止后验证':'逐点预测';
    score.textContent=!n?'暂无匹配点，请核对时间、信号及缺测情况。':
      !result.count?label+' · 等待后续观测':
      label+' · '+result.count+' 点均方根误差　仿真域 '+fmt(result.baseRmse)+' → 曲线估计 '+fmt(result.predictionRmse)+unit;
    if(modelView)score.textContent='虚线为未校准基准，实线为仿真域原始帧。';
    paint();
  }
  function reset(next=null){
    ++revision;observations=next;seed=null;alert.hidden=true;file.value='';refresh();
  }
  function settings(){
    if(!until.validity.valid){
      until.reportValidity();until.value=Number.isFinite(cutoff)?String(cutoff):'';
    }
    cutoff=until.value===''?Infinity:until.valueAsNumber;
    seed=null;refresh();
  }
  until.onchange=weight.onchange=settings;
  channel.onchange=()=>{c=channels[channel.selectedIndex];reset()};
  get('.clear').onclick=()=>reset();
  get('.import').onclick=()=>file.click();
  file.onchange=async()=>{
    const picked=file.files[0];if(!picked)return;
    const ticket=++revision;
    try{
      if(picked.size>32*1024*1024)throw Error('文件超过 32 MB，请先截取需要的时间段。');
      const text=await picked.text();
      if(ticket!==revision)return;
      reset({kind:'external',name:picked.name,...TelemetryTwin.parse(text,c)});
    }catch(error){
      if(ticket!==revision)return;
      reset();alert.hidden=false;alert.textContent='未导入观测。'+error.message;
    }
  };
  save.onclick=()=>{
    if(save.disabled||!until.reportValidity())return;
    const report={version:1,measurement:config.measurement,simulation:id,signal:c.key,display_unit:c.unit,
      ...(config.calibrate_heater||config.fit_group||config.power_tracking||config.thermal_tracking||config.attitude_tracking||config.wheel_tracking?{model_calibration:frames.map(f=>({t:f.t,...f.calibration,
        ...(f.sample?{sample:f.sample,received:f.received,zero_offsets:f.zero_offsets}:{}),
        ...(config.wheel_tracking||config.attitude_tracking?{attitude_frames:[f.physical,f.baseline,f.simulation].map(v=>
          Object.fromEntries(Object.entries(v).filter(([k])=>k.startsWith('adcs.'))))}:{}),
        ...(config.thermal_tracking?{physical_capacity_j_k:f.physical['thermal.payload_capacity_j_k'],
          physical_conductance_w_k:f.physical['thermal.solar_structure_conductance_w_k'],
          thermal_frames:[f.physical,f.baseline,f.simulation].map(v=>({temp_c:v['thermal.payload_temp_c'],
            net_heat_w:v['thermal.payload_net_heat_w'],flow_w:v['thermal.solar_to_structure_w']}))}:{}),
        ...(config.power_tracking?{physical_capacity_wh:f.physical['eps.effective_battery_capacity_wh'],
          physical_efficiency:f.physical['eps.panel_efficiency']}:{}),
        baseline:f.baseline[c.key]*c.scale,simulation:f.simulation[c.key]*c.scale,physical:f.physical[c.key]*c.scale}))}:{}),
      observation_source:observations.kind,observation_file:observations.name,
      gain:Number(weight.value),update_until_s:Number.isFinite(cutoff)?cutoff:null,
      scoring:Number.isFinite(cutoff)?'holdout':'one_step_ahead',...result};
    const url=URL.createObjectURL(new Blob([JSON.stringify(report)],{type:'application/json'}));
    const link=document.createElement('a');link.download='twin-'+c.key+'-'+observations.kind+'.json';link.href=url;link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1500);
  };
  function paint(){
    if(!result)return;
    const row=series.rows[cursor];
    const point=row?.last;
    for(const [i,value] of [row?.base,point?.y,row?.estimate].entries()){
      readings[i].textContent=fmt(value);
    }
    readings[1].previousElementSibling.textContent=point&&Math.abs(point.t-row.t)>1e-8?'观测 · '+fmt(point.t)+' s':'观测';
    chartRange=plot(canvas,series,row,modelView?Infinity:cutoff,fmt);
  }
  if(seek)canvas.onclick=e=>{
    if(!chartRange||!frames.length)return;
    const {left,width,start,end}=chartRange;
    const t=start+(e.clientX-canvas.getBoundingClientRect().left-left)/width*(end-start);
    const i=frames.reduce((best,p,j)=>Math.abs(t-p.t)<Math.abs(t-frames[best].t)?j:best,0);
    seek(i);
  };
  const observer=new ResizeObserver(paint);
  observer.observe(canvas);
  return {
    load(samples,index=0){
      frames=samples.slice();cursor=index;refresh();
    },
    seek(index){cursor=index;paint()},
    dispose(){++revision;observer.disconnect();root.replaceChildren()},
  };

  function plot(el,{rows,matches},current,stop,format){
    const w=el.clientWidth,h=el.clientHeight;
    if(!w||!h)return;
    const dpr=Math.min(window.devicePixelRatio||1,2);
    el.width=Math.round(w*dpr);el.height=Math.round(h*dpr);
    const ctx=el.getContext('2d'),style=getComputedStyle(el);
    const color=k=>style.getPropertyValue('--'+k).trim();
    ctx.scale(dpr,dpr);ctx.font='12px system-ui';ctx.fillStyle=color('label');
    let lo=Infinity,hi=-Infinity;
    function include(x){if(x!=null){lo=Math.min(lo,x);hi=Math.max(hi,x)}}
    for(const row of rows){include(row.base);include(row.estimate)}
    for(const m of matches)include(m.y);
    if(!Number.isFinite(lo)){ctx.fillText('等待有效遥测帧',10,30);return}
    const pad=Math.max((hi-lo)*0.1,0.00002);
    lo-=pad;hi+=pad;
    const start=rows[0].t,end=rows.at(-1).t;
    const left=Math.ceil(Math.max(...[lo,hi].map(x=>ctx.measureText(format(x)).width)))+10;
    const top=12,bottom=h-28,width=Math.max(1,w-left-9);
    const x=t=>left+width*(t-start)/(end-start||1);
    const y=v=>bottom-(v-lo)/(hi-lo)*(bottom-top);
    function line(a,b,u,v,ink,dashed=false){
      ctx.beginPath();ctx.moveTo(a,b);ctx.lineTo(u,v);
      ctx.setLineDash(dashed?[5,4]:[]);ctx.strokeStyle=ink;ctx.stroke();
    }
    ctx.textAlign='right';
    for(let i=0;i<=4;i++){
      const tick=lo+i*(hi-lo)/4;
      line(left,y(tick),left+width,y(tick),color('grid'));
      ctx.fillText(format(tick),left-7,y(tick)+4);
    }
    ctx.fillText(format(end)+' s',left+width,h-6);
    ctx.textAlign='left';
    if(end>start&&width>110)ctx.fillText(format(start)+' s',left,h-6);
    if(stop>=start&&stop<end){
      ctx.fillStyle=color('shade');ctx.fillRect(x(stop),top,x(end)-x(stop),bottom-top);
      line(x(stop),top,x(stop),bottom,color('obs'),true);
    }
    for(const [key,ink] of [['base','raw'],['estimate','est']]){
      ctx.beginPath();
      rows.forEach((row,i)=>{
        const value=row[key];
        if(value==null)return;
        if(row.joined&&rows[i-1]?.[key]!=null)ctx.lineTo(x(row.t),y(value));
        else ctx.moveTo(x(row.t),y(value));
      });
      ctx.lineWidth=key==='base'?1.7:2.2;ctx.setLineDash(key==='base'?[6,4]:[]);
      ctx.strokeStyle=color(ink);ctx.stroke();
    }
    function dot(t,v,ink,r){
      ctx.beginPath();ctx.arc(x(t),y(v),r,0,2*Math.PI);ctx.fillStyle=color(ink);ctx.fill();
    }
    for(const m of matches)dot(m.t,m.y,'obs',matches.length>width/5?1.25:2.6);
    if(current){
      ctx.lineWidth=1;line(x(current.t),top,x(current.t),bottom,color('label'));
      if(current.base!=null)dot(current.t,current.base,'raw',3.5);
      if(current.estimate!=null)dot(current.t,current.estimate,'est',3.5);
    }
    return {left,width,start,end};
  }
};
