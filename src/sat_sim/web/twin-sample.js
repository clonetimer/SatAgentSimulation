// Each dialog owns exactly one WebGL scene and one loaded random branch.
export function openSample(load, strategy, ids, trials){
  const dialog=document.createElement('dialog');
  dialog.setAttribute('aria-label','随机样本三维回放');
  dialog.innerHTML=`
    <div class="toolbar"><strong></strong><select aria-label="抽样轮次"></select>
      <button data-close>关闭</button></div>
    <small data-draw></small>
    <div class="toolbar"><button data-mode>查看轨道</button><output></output></div>
    <div class="space"></div>
    <div class="toolbar"><button data-prev>上一帧</button><button data-play>播放</button>
      <button data-next>下一帧</button></div>
    <input type="range" aria-label="样本原始帧" min="0" value="0" style="width:100%">
    <p data-now></p><small data-events></small><p data-end></p>`;
  document.body.append(dialog);
  const el=q=>dialog.querySelector(q);
  const select=el('select'), slider=el('input'), host=el('.space'), play=el('[data-play]');
  for(const id of ids)select.add(new Option('第 '+id+' 轮',id));
  let rows=[], timer, scene, generation=0, orbit=false, controller;
  const position=r=>[...'xyz'].map(k=>r['orbit.position_m_'+k]);
  const thrust=r=>r['propulsion.total_thrust_n'];
  const fuel=r=>((rows[0]['propulsion.fuel_mass_kg']-r['propulsion.fuel_mass_kg'])*1000).toFixed(3);
  const miss=r=>r['transfer.position_error_m'].toFixed(3);
  function stop(){clearInterval(timer);play.textContent='播放';timer=null}
  function clear(){
    generation++;
    stop();
    controller?.abort();
    scene?.dispose();
    scene=null;
    host.replaceChildren();
  }
  function seek(k){
    const r=rows[k];
    if(!r)return;
    slider.value=k;
    el('[data-prev]').disabled=k===0;
    el('[data-next]').disabled=k===rows.length-1;
    el('output').textContent='原始帧 #'+Math.round(r.native_time_s*2)+' · '+r.native_time_s+' s';
    el('[data-now]').textContent='推力 '+thrust(r).toFixed(3)+' N · 累计消耗 '+fuel(r)+' g · 位置误差 '+miss(r)+' m';
    if(orbit)scene?.update(position(r),rows.slice(Math.max(0,k-60),k+1).map(v=>[v.native_time_s,...position(v)]),null);
    else scene?.update([0,1,2,3].map(i=>r['attitude.truth.quaternion_BN_q'+i]),r['orbit.eclipse_factor'],thrust(r));
  }
  async function mount(){
    clear();
    const version=generation;
    controller=new AbortController();
    const fail=()=>{if(version===generation)host.textContent='三维视图不可用，仍可核对原始帧'};
    el('[data-mode]').textContent=orbit?'查看姿态':'查看轨道';
    try{
      const lib=await (orbit?import('./live-earth.js?v=twin1'):import('./live-attitude.js?v=twin1'));
      if(version!==generation)return;
      const model=orbit?lib.mountLiveEarth(host,fail):await lib.mountLiveAttitude(host,fail,controller.signal,true);
      if(version!==generation){model?.dispose();return}
      scene=model;
      seek(+slider.value);
    }catch{fail()}
  }
  async function show(){
    clear();
    const version=generation, id=+select.value, plan=trials[id-1].plans[strategy];
    rows=[];
    for(const e of dialog.querySelectorAll('button:not([data-close]),input'))e.disabled=true;
    for(const q of ['[data-now]','[data-end]','[data-draw]','[data-events]','output'])el(q).textContent='';
    el('strong').textContent=['终止','继续','延迟'][strategy]+'变轨 · '+(plan.passed?(strategy?'成功':'安全'):'失败');
    host.textContent='正在读取归档…';
    try{
      const sample=await load(id,strategy);
      if(version!==generation)return;
      const d=sample.draw;
      rows=sample.rows;
      el('[data-draw]').textContent='故障时长 ×'+d.duration_factor.toFixed(4)+' · 推力下降 '+(100*d.loss_fraction).toFixed(3)+'% · 燃料偏差 '+(1000*d.bias_kg).toFixed(3)+' g · 额外稳定 '+d.settling_s.toFixed(3)+' s';
      const starts=[...new Set(rows.map(r=>r['transfer.retry_start']).filter(t=>t>=0))];
      const rises=rows.filter((r,k)=>k&&thrust(r)>0&&thrust(rows[k-1])<=0).map(r=>r.native_time_s);
      el('[data-events]').textContent='重启点火计划 '+(starts.length?starts.join('、')+' s':'无')+' · 推力由零转正的采样帧 '+(rises.length?rises.join('、')+' s':'无');
      const last=rows.at(-1);
      el('[data-end]').textContent=last.native_time_s+' s 到达 · 耗油含泄漏 '+fuel(last)+' g · 位置误差 '+miss(last)+' m'+(plan.reasons.length?' · '+plan.reasons.join('、'):'');
      for(const e of dialog.querySelectorAll('button,input'))e.disabled=false;
      slider.max=rows.length-1;
      seek(0);
      mount();
    }catch(e){if(version===generation)host.textContent=e.message}
  }
  select.onchange=show;
  slider.oninput=()=>{stop();seek(+slider.value)};
  el('[data-prev]').onclick=()=>{stop();seek(+slider.value-1)};
  el('[data-next]').onclick=()=>{stop();seek(+slider.value+1)};
  el('[data-mode]').onclick=()=>{orbit=!orbit;mount()};
  play.onclick=()=>{
    if(timer){stop();return}
    if(+slider.value===rows.length-1)seek(0);
    play.textContent='暂停';
    timer=setInterval(()=>{seek(+slider.value+1);if(+slider.value===rows.length-1)stop()},500);
  };
  el('[data-close]').onclick=()=>dialog.close();
  dialog.onclose=()=>{clear();dialog.remove()};
  dialog.showModal();
  show();
}
