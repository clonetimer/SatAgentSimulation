const thrust='propulsion.total_thrust_n', error='transfer.position_error_m', impulse='propulsion.impulse_ns';
const xyz=r=>[...'xyz'].map(k=>r['orbit.position_m_'+k]);
const colors=['#89e1d2','#ffc27a'];

export function divergence(a,b){
  if(!a.length||a.length!==b.length||a.some((r,k)=>r.native_time_s!==b[k].native_time_s))
    throw Error('样本时间轴不一致，无法逐帧对比');
  const first=a.findIndex((r,k)=>Math.abs(r[thrust]-b[k][thrust])>=.001);
  const last=a.length-1;
  let behind=last;
  while(behind>=0&&b[behind][error]>a[behind][error])behind--;
  return {first,behind:behind===last?-1:behind+1};
}

function plot(canvas,rows,key,index){
  const w=canvas.clientWidth,h=canvas.clientHeight;
  if(!w||!h)return;
  const ctx=canvas.getContext('2d'),ratio=window.devicePixelRatio||1;
  canvas.width=w*ratio;canvas.height=h*ratio;ctx.scale(ratio,ratio);
  const peak=Math.max(.001,...rows.flatMap(series=>series.map(r=>r[key])));
  const x=k=>6+(w-12)*k/(rows[0].length-1),y=v=>h-6-(h-24)*v/peak;
  ctx.fillStyle='#bed1df';ctx.font='11px sans-serif';
  ctx.fillText(peak.toFixed(2)+(key===thrust?' N':' m'),6,12);
  ctx.beginPath();ctx.moveTo(x(index),0);ctx.lineTo(x(index),h);ctx.strokeStyle='#fff';ctx.stroke();
  rows.forEach((series,i)=>{
    ctx.strokeStyle=ctx.fillStyle=colors[i];ctx.lineWidth=2;
    ctx.setLineDash(i?[5,3]:[]);ctx.beginPath();
    series.forEach((r,k)=>ctx.lineTo(x(k),y(r[key])));
    ctx.stroke();ctx.beginPath();ctx.arc(x(index),y(series[index][key]),i?2.5:4,0,2*Math.PI);ctx.fill();
  });
}

export function compareSamples(load,strategy,trials,options){
  const dialog=document.createElement('dialog');
  dialog.className='twin-pair';
  dialog.setAttribute('aria-label','成功与失败同步对比');
  dialog.innerHTML=`
    <div class="toolbar"><strong>${strategy===1?'继续':'延迟'}变轨 · 同步对比</strong><output></output><button data-close>关闭</button></div>
    <div class="pair-columns">${['成功','失败'].map(title=>`<section>
      <select aria-label="${title}样本"></select>
      <div class="pair-views"><div class="space" data-title="轨道"></div><div class="space" data-title="姿态"></div></div>
      <div data-value></div></section>`).join('')}</div>
    <div class="toolbar"><button data-prev>上一帧</button><button data-play>播放</button><button data-next>下一帧</button>
      <input type="range" aria-label="同步原始帧" min="0" value="0"></div>
    <div class="pair-columns plots">${['实际推力','同一时刻的位置误差'].map(title=>`<div>${title}<canvas class="plot" aria-label="${title}曲线"></canvas></div>`).join('')}</div>
    <div class="toolbar" data-jumps></div><p class="pair-note"></p>
    <div data-factors></div>
    <details><summary>扰动与重启记录</summary><div data-records></div></details>`;
  document.body.append(dialog);
  const get=q=>dialog.querySelector(q),all=q=>[...dialog.querySelectorAll(q)];
  const selects=all('select'),slider=get('input'),play=get('[data-play]'),charts=all('.plot');
  const controller=new AbortController(),{signal}=controller,models=[[],[]];
  let rows,index=0,timer,version=0;
  function stop(){clearInterval(timer);timer=null;play.textContent='播放'}
  function draw(){
    if(rows)charts.forEach((canvas,i)=>plot(canvas,rows,i?error:thrust,index));
  }
  function seek(k){
    if(!rows||!rows[0][k])return;
    slider.value=index=k;
    const time=rows[0][k].native_time_s;
    get('output').textContent='原始帧 #'+Math.round(time*2)+' · '+time+' s';
    get('[data-prev]').disabled=k===0;
    get('[data-next]').disabled=k===rows[0].length-1;
    rows.forEach((series,i)=>{
      const r=series[k];
      all('[data-value]')[i].textContent='推力 '+r[thrust].toFixed(3)+' N · 误差 '+r[error].toFixed(3)+' m';
      models[i][0]?.update(xyz(r),series.slice(Math.max(0,k-60),k+1).map(v=>[v.native_time_s,...xyz(v)]),null);
      models[i][1]?.update([0,1,2,3].map(j=>r['attitude.truth.quaternion_BN_q'+j]),r['orbit.eclipse_factor'],r[thrust]);
    });
    draw();
  }
  function describe(samples){
    const [a,b]=rows,{first,behind}=divergence(a,b);
    const jump=(label,k)=>{
      if(k<0)return;
      const btn=document.createElement('button');
      btn.textContent=label+' '+a[k].native_time_s+' s';
      btn.onclick=()=>{stop();seek(k)};
      get('[data-jumps]').append(btn);
    };
    jump('推力差首次 ≥ 0.001 N',first);
    jump('误差持续较大',behind);
    jump('到达',a.length-1);
    const reason=trials[samples[1].trial-1].plans[strategy].reasons.join('、');
    const peak=series=>Math.max(...series.map(r=>r[thrust])).toFixed(3);
    const total=series=>(series.at(-1)[impulse]-series[0][impulse]).toFixed(3);
    const losses=samples.map(s=>(100*s.draw.loss_fraction).toFixed(2)+'%');
    get('.pair-note').textContent='失败判据为'+reason+'。到达位置误差（成功 / 失败）'+a.at(-1)[error].toFixed(3)+' / '+b.at(-1)[error].toFixed(3)+' m，门限 '+options.tolerance_m+' m。额外推力下降 '+losses.join(' / ')+'，峰值推力 '+peak(a)+' / '+peak(b)+' N，起点后冲量 '+total(a)+' / '+total(b)+' N·s。';
    const deficit=+total(a)-Number(total(b));
    if(reason.includes('到达位置超差')&&deficit>0&&+peak(b)<+peak(a)&&samples[1].draw.loss_fraction>samples[0].draw.loss_fraction){
      get('.pair-note').textContent+=' 失败样本推力退化更重，少获得 '+deficit.toFixed(3)+' N·s 冲量，优先核查推力损失和点火时序。';
    }
    samples.forEach(({draw:d,rows:series},i)=>{
      const starts=[...new Set(series.map(r=>r['transfer.retry_start']).filter(t=>t>=0))];
      const p=document.createElement('p');
      p.textContent=selects[i].selectedOptions[0].text+' · 故障时长 ×'+d.duration_factor.toFixed(4)+' · 燃料偏差 '+(d.bias_kg*1000).toFixed(3)+' g · 额外稳定 '+d.settling_s.toFixed(3)+' s · 重启计划 '+(starts.length?starts.join('、')+' s':'无');
      get('[data-records]').append(p);
    });
  }
  const labels={
    duration_factor:'故障持续时间',loss_fraction:'额外推力退化',
    bias_kg:'燃料测量偏差',settling_s:'额外姿态稳定时间'
  };
  function value(key,v){
    if(key==='loss_fraction')return (100*v).toFixed(3)+'%';
    if(key==='bias_kg')return (1000*v).toFixed(3)+' g';
    return key==='settling_s'?v.toFixed(3)+' s':'×'+v.toFixed(4);
  }
  let revision=0;
  const caption=document.createElement('button');
  caption.hidden=true;
  selects[0].after(caption);
  function showPair(samples,label){
    stop();
    rows=samples.map(s=>s.rows);
    selects[0].hidden=!!label;
    caption.hidden=!label;
    caption.textContent=label+' · 返回原对比';
    get('[data-jumps]').replaceChildren();
    get('[data-records]').replaceChildren();
    describe(samples);
    if(label){
      get('.pair-note').textContent='左侧为'+label+'，右侧为原失败样本。到达位置误差 '+rows[0].at(-1)[error].toFixed(3)+' / '+rows[1].at(-1)[error].toFixed(3)+' m。';
      get('[data-records]').firstChild.textContent=get('[data-records]').firstChild.textContent.replace(selects[0].selectedOptions[0].text,label);
    }
    seek(index);
  }
  async function analyze(samples,id){
    const panel=get('[data-factors]');
    const args=[strategy,...samples.map(s=>s.trial)];
    panel.textContent='正在从同一快照逐项复算四类扰动，可继续查看回放…';
    try{
      const results=await load.factors(...args);
      if(version!==id)return;
      panel.innerHTML='<strong>单因素复算</strong><p class="pair-note">每次只把失败样本的一项改为成功样本的值。按影响幅度排序，正值表示误差减小，结果不可相加。点击一行对比原始帧。</p>';
      const status=document.createElement('small');
      function bindReplay(button,factor,label){
        button.onclick=async()=>{
          const serial=++revision;
          status.textContent='读取复算原始帧…';
          try{
            const data=await load.factors(...args,factor);
            if(version!==id||serial!==revision)return;
            showPair([data,samples[1]],label+'复算');
            status.textContent='';
            dialog.scrollTop=0;
          }catch(e){if(serial===revision)status.textContent=e.message}
        };
      }
      for(const {factor,plan,improvement_m:delta,draw} of results){
        const button=document.createElement('button');
        button.className='factor-row';
        const state=plan.passed?'成功':'失败 · '+plan.reasons.join('、');
        for(const text of [labels[factor],value(factor,samples[1].draw[factor])+' → '+value(factor,draw[factor]),
           '到达 '+plan.error_m.toFixed(4)+' m','改善 '+(delta>0?'+':'')+delta.toFixed(4)+' m',state]){
          const cell=document.createElement('span');cell.textContent=text;button.append(cell);
        }
        bindReplay(button,factor,labels[factor]);
        panel.append(button);
      }
      caption.onclick=()=>{revision++;status.textContent='';showPair(samples,'')};
      const joint=document.createElement('div');
      const controls=document.createElement('div');
      controls.className='toolbar';
      panel.append(controls,joint,status);
      for(const [mode,title] of [['joint','两两联合复算（6 组）'],['higher','三、四因素复算（5 组）']]){
        const launch=document.createElement('button');
        launch.textContent=title;
        controls.append(launch);
        launch.onclick=()=>calculate(mode);
      }
      async function calculate(mode){
        const higher=mode==='higher';
        for(const button of controls.children)button.disabled=true;
        joint.textContent='正在复算，可继续回放…';
        try{
          const pairs=await load.factors(...args,mode);
          if(id!==version)return;
          joint.innerHTML='<div class="toolbar"><strong>联合复算</strong><select aria-label="组合排序"><option value="improvement_m">按联合改善幅度</option><option value="interaction_m">按本阶交互幅度</option></select></div><p class="pair-note"></p><div data-pairs></div>';
          const order=joint.querySelector('select'),list=joint.querySelector('[data-pairs]');
          joint.querySelector('p').textContent=higher?
            '按绝对值排序，单位为米。各阶列为该组合内同阶贡献之和。本阶交互已扣除所有低阶贡献。点击组合查看同步回放。':
            '按绝对值排序。交互影响 = 联合改善 − 两项单独改善之和。点击组合查看同步回放。';
          if(higher){
            for(const [key,text] of [['single_sum_m','单因素'],['pair_sum_m','两两交互'],['triple_sum_m','三阶交互']]){
              order.add(new Option('按'+text+'合计幅度',key));
            }
          }
          const signed=v=>Math.abs(v)<1e-12?'0':(v>0?'+':'')+(Math.abs(v)<.00005?v.toExponential(2):v.toFixed(5));
          const single=new Map(results.map(x=>[x.factor,x.improvement_m]));
          function rank(){
            list.replaceChildren();
            const sorted=[...pairs].sort((a,b)=>Math.abs(b[order.value])-Math.abs(a[order.value]));
            sorted.forEach((item,n)=>{
              const label=item.factors.map(k=>labels[k]).join(' + ');
              const button=document.createElement('button');
              button.className='factor-row joint-row';
              const cells=[(n+1)+' · '+label,
                '单项 '+item.factors.map(k=>signed(single.get(k))).join('、')+' m',
                '联合改善 '+signed(item.improvement_m)+' m',
                '交互 '+signed(item.interaction_m)+' m',
                '到达 '+item.plan.error_m.toFixed(4)+' m · '+(item.plan.passed?'成功':'失败 · '+item.plan.reasons.join('、'))];
              if(higher){
                button.classList.add('high-order');
                cells.splice(1,3,'单项 '+signed(item.single_sum_m),'两两 '+signed(item.pair_sum_m),
                  '三阶 '+signed(item.triple_sum_m),item.factors.length===4?'四阶 '+signed(item.fourth_m):'四阶 —',
                  '联合改善 '+signed(item.improvement_m));
              }
              for(const text of cells){
                const span=document.createElement('span');
                span.textContent=text;
                button.append(span);
              }
              bindReplay(button,item.factor,label+'联合');
              list.append(button);
            });
          }
          order.onchange=rank;
          rank();
        }catch(e){
          if(id!==version)return;
          joint.textContent=e.message+'，可重新选择组合重试。';
        }finally{
          for(const button of controls.children)button.disabled=false;
        }
      }
    }catch(e){
      if(version!==id)return;
      panel.textContent=e.message;
      const retry=document.createElement('button');
      retry.textContent='重试复算';retry.onclick=()=>analyze(samples,id);panel.append(retry);
    }
  }
  async function refresh(){
    revision++;
    selects[0].hidden=false;
    caption.hidden=true;
    get('[data-factors]').replaceChildren();
    const id=++version;
    stop();rows=null;
    get('output').textContent='正在读取…';
    for(const e of all('[data-jumps],[data-records],.pair-note,[data-value]'))e.replaceChildren();
    for(const e of all('.pair-views,.plots'))e.hidden=true;
    for(const e of all('input,[data-prev],[data-next],[data-play]'))e.disabled=true;
    try{
      const samples=await Promise.all(selects.map(s=>load(+s.value,strategy)));
      if(id!==version)return;
      rows=samples.map(s=>s.rows);
      describe(samples);
      for(const e of all('.pair-views,.plots'))e.hidden=false;
      slider.disabled=play.disabled=false;
      slider.max=rows[0].length-1;seek(Math.min(index,+slider.max));
      analyze(samples,id);
    }catch(e){if(id===version){rows=null;get('output').textContent=e.message}}
  }
  selects.forEach((s,i)=>{
    trials.forEach((t,k)=>{
      if(t.plans[strategy].passed===!i)s.add(new Option((i?'失败 · 虚线':'成功 · 实线')+' · 第 '+(k+1)+' 轮',k+1));
    });
    s.onchange=refresh;
  });
  all('section').forEach(async(section,i)=>{
    for(const [j,host] of [...section.querySelectorAll('.space')].entries()){
      const fail=()=>{host.textContent='三维视图不可用'};
      try{
        const lib=await (j?import('./live-attitude.js?v=twin1'):import('./live-earth.js?v=twin1'));
        if(signal.aborted)return;
        const model=j?await lib.mountLiveAttitude(host,fail,signal,true):lib.mountLiveEarth(host,fail);
        if(signal.aborted){model?.dispose();return}
        models[i][j]=model;
        for(const event of ['pointermove','wheel','keydown'])host.addEventListener(event,()=>models[1-i][j]?.setCameraView(model.cameraView()),{signal});
        seek(index);
      }catch{fail()}
    }
  });
  slider.oninput=()=>{stop();seek(+slider.value)};
  get('[data-prev]').onclick=()=>{stop();seek(index-1)};
  get('[data-next]').onclick=()=>{stop();seek(index+1)};
  play.onclick=()=>{
    if(timer){stop();return}
    if(index===+slider.max)seek(0);
    play.textContent='暂停';
    timer=setInterval(()=>{seek(index+1);if(index===+slider.max)stop()},500);
  };
  charts.forEach(c=>{
    const move=e=>{stop();seek(Math.round(Math.max(0,Math.min(1,(e.clientX-c.getBoundingClientRect().left-6)/(c.clientWidth-12)))*slider.max))};
    c.onpointerdown=e=>{c.setPointerCapture(e.pointerId);move(e)};
    c.onpointermove=e=>{if(c.hasPointerCapture(e.pointerId))move(e)};
  });
  const resize=new ResizeObserver(draw);resize.observe(charts[0]);
  get('[data-close]').onclick=()=>dialog.close();
  dialog.onclose=()=>{version++;stop();controller.abort();resize.disconnect();models.flat().forEach(m=>m?.dispose());dialog.remove()};
  dialog.showModal();
  refresh();
}
