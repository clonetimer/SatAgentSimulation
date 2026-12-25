const $ = id => document.getElementById(id);
const api = '/learning-v5';
const tasks = {dynamic:'P4 · 动态观测与下传',ppo:'P3 · PPO 自主调度',joint:'姿态机动与观测调度',targets:'多目标观测调度',survey:'对地观测与数传调度', pointing:'对地指向与充电'};
const strategies = ['baseline','learned'];
const labels = ['基准','学习'];
const metrics = {
  delivered: f => f.total_downlinked_mbit,
  storage: f => f.storage_mbit,
  charge: f => 100*f.soc,
  angle: f => f.angle
};
let experiments = [];
let targets, run, survey, url, times, series, archiveId, enabled = false, legacy = false;

function row(values, tag='td') {
  const tr = document.createElement('tr');
  for (const value of values) {
    const td = document.createElement(tag);
    td.textContent = value;
    tr.append(td);
  }
  return tr;
}

function plot(id, lines, cursor, windows=[]) {
  const values = lines.flat().map(p => p.value);
  const low = Math.min(...values), delta = Math.max(1e-6, Math.max(...values)-low);
  const end = Math.max(1,...lines.map(line => line.at(-1).t));
  const x = t => 5+590*t/end;
  const y = v => 96-84*(v-low)/delta;
  // Each shaded interval starts at a sampled decision with station access.
  const bands = windows.slice(0,-1).map((f,i) => f.visible.length
    ? '<rect fill="#89b9ff26" x="'+x(f.seconds)+'" width="'+(x(windows[i+1].seconds)-x(f.seconds))+'" height="108"/>'
    : '').join('');
  const curves = lines.map((line,k) => {
    // An event occurs at the recorded endpoint. Between endpoints keep
    // the last observed value, just as the raw telemetry table does.
    const points = line.flatMap((p,i) => {
      const point = [x(p.t),y(p.value)].join(',');
      return run?.case && cursor!=null && i
        ? [[x(p.t),y(line[i-1].value)].join(','),point] : [point];
    }).join(' ');
    return '<polyline fill="none" stroke="'+(k||id==='scores'?'#83e5cf':'#ffc87b')+'" stroke-width="'+(k?2:4)+'" points="'+points+'"/>';
  }).join('');
  $(id).innerHTML = bands + curves + (cursor==null?'':'<path stroke="#fff" d="M'+x(cursor)+' 0v108"/>');
}

function draw() {
  const t = times[+$('moment').value];
  $('clock').textContent = t+' s';
  const frames = strategies.map(k => {
    const history = run[k].frames;
    return t>history.at(-1).seconds ? null : history.findLast(f=>f.seconds<=t);
  });
  const visible = frames.find(f=>f?.seconds===t).visible;
  $('contact').textContent = !survey ? '' : visible.length ? visible.join('、')+' 号站可见' : '无可见站';
  for (const [id,lines] of Object.entries(series)) {
    plot(id,lines,t,id==='delivered' ? (run.case ? run.contacts : run.baseline.frames) : []);
    const format = metrics[id];
    $(id+'Value').replaceChildren(...frames.map(f => {
      const span = document.createElement('span');
      span.textContent = f ? format(f).toFixed(['charge','angle'].includes(id) ? 2 : 0) : '—';
      return span;
    }).reverse());
  }
  const actions = survey ? ['充电','观测','下传'] : ['充电','对地'];
  $('readout').replaceChildren(...frames.map((f,j) => {
    const action = f?.target ?? (f ? actions[f.action]??'初态' : '已结束');
    const values = survey ? [f?.collected_mbit??'—',f?.downlinked_mbit??'—'] : [];
    return row([labels[j],action,...values,f?.reward.toFixed(2)??'—',run[strategies[j]].score.toFixed(2)]);
  }));
  if (targets) {
    $('jobs').replaceChildren(...targets.map(job => {
      const status = f => !f?'—':f.completed.includes(job.id)?'已完成':
        f.captured.includes(job.id)?'待传':f.seconds>=job.end_s?'错过':
        f.target===job.id?'调姿中':f.seconds<job.start_s?'未开始':'窗口内';
      const tr = row([job.id,['','低','中','高'][job.priority],run.case ? job.start_s+'–'+job.end_s : job.start_s/60+'–'+job.end_s/60,...frames.map(status)]);
      tr.title = (job.city ? job.city+' · ' : '')+'纬度 '+job.lat.toFixed(3)+'° · 经度 '+job.lon.toFixed(3)+'° · 收益 '+job.value;
      if(job.city) {
        const city = document.createElement('small');
        city.className = 'city';
        city.textContent = job.city;
        tr.cells[0].append(city);
      }
      return tr;
    }));
  }
  const notes = frames.map((f,j) => {
    if (!f) return labels[j]+'已结束';
    if (run.case) {
      const reason = {end:'结束',interval:'到时',open:'开窗',close:'关窗',capture:'成像',empty:'传完'}[f.event] ?? '初态';
      return labels[j]+' · '+f.seconds+' s '+reason+' · 调姿 '+(f.slew_s??0)+' s · 已完成 '+f.completed.length+'/'+targets.length;
    }
    if ((run.p1 || run.p2) && t) return labels[j]+' · 调姿 '+f.slew_s+' s · 飞轮 '+f.slew_wh.toFixed(3)+' Wh · 完成 '+f.completed.length+'/'+targets.length;
    if (targets) return labels[j]+' · '+(f.plan==null?'初态':['截止优先','价值优先','截止优先并集中下传','价值优先并集中下传'][f.plan])+' · 已完成 '+f.completed.length+'/'+targets.length;
    if (!survey) return labels[j]+'充电 '+run[strategies[j]].frames.filter(p => p.action===0).length+' 步';
    const terms = f.reward_terms;
    const reasons = [];
    if (terms.low_soc) reasons.push('低电量');
    if (terms.full) reasons.push('存储已满');
    if (terms.idle_transmission) reasons.push('未传出数据');
    if (terms.failure) reasons.push('提前失效');
    return labels[j]+'视轴偏差 '+f.angle.toFixed(1)+'°'+(reasons.length?' · '+reasons.join('、'):'');
  });
  if (run.p2 || run.case) {
    const decision = frames[1]?.decision;
    const previous = run.case && decision ? run[strategies[1]].frames[run[strategies[1]].frames.indexOf(frames[1])-1] : null;
    const names = ['充电','下传',...(previous?.opportunities??targets).map(t=>'观测 '+t.id)];
    $('options').textContent = decision ? names.flatMap((name,i) => decision.valid[i]
      ? [name+' · '+(decision.probabilities[i]<.0005?'<0.1':(100*decision.probabilities[i]).toFixed(1))+'%'+(i===decision.index?'　已选':'')]
      : []).join('\n') : '初态，尚未决策';
    const plan = decision?.forecast;
    if (run.reserved) {
      $('selection').textContent = plan ? plan.at_s+' s · '+(plan.proposal===decision.index
        ? '执行'+names[decision.index] : names[plan.proposal]+' → '+names[decision.index]) : '初态，尚未决策';
      $('reason').textContent = '';
      $('budget').replaceChildren();
    }
    if (plan) {
      const reason = {policy:'沿用策略建议',low_soc:'电量低于 35%',last_pass:'剩余过站时间紧张',
        protect_delivery:'优先传完已有数据',opportunity:'避免错过更高收益的目标',
        batch:'后续可传完，先观测高优先级目标', reserve:'预留下传资源',prepare:'利用窗口余量提前充电'}[plan.reason];
      const edge = !!plan.pass_s !== !!previous.visible.length;
      $('reason').textContent = reason+(edge ? ' · 窗口边缘以决策时实际可见性为准' : '');
      for (const [title,value] of [
        ['预计本次过站剩余',plan.pass_s+' s'],['预计剩余总容量',plan.remaining_mbit+' Mbit'],
        ['已积压',plan.queued_mbit+' Mbit'],['下传预留',plan.reserve_wh.toFixed(2)+' Wh'],
        ['门限以上可用',Math.max(0,plan.available_wh).toFixed(2)+' Wh'],
        ['整批预计需电',plan.batch_wh==null?'—':plan.batch_wh.toFixed(2)+' Wh']
      ]) {
        const cell = document.createElement('div');
        const titleNode = document.createElement('dt'), valueNode = document.createElement('dd');
        titleNode.textContent = title;
        valueNode.textContent = value;
        cell.append(titleNode,valueNode);
        $('budget').append(cell);
      }
      const changes = plan.candidates.map(c =>
        c.target+' · 预计耗电 '+c.observe_wh.toFixed(2)+' Wh · 计入新图后预留 '+c.reserve_wh.toFixed(2)+' Wh · 机会成本 '+c.opportunity_cost+' 分');
      $('options').textContent = [...changes, 'PPO 动作概率', $('options').textContent].join('\n');
    }
    if (frames[1]?.training_credit!=null) $('options').textContent += '\n分配后训练分 '+frames[1].training_credit.toFixed(2)+' · 原始单步分 '+frames[1].reward.toFixed(2);
    if (previous) {
      $('options').textContent+='\n'+previous.seconds+' s 决策时的观测机会\n'+(previous.opportunities.map(o=>
        o.id+' · '+(o.opens_in_s>0?Math.ceil(o.opens_in_s)+' s 后开启':'已开启')+' · '+Math.ceil(o.closes_in_s)+' s 后关闭 · 夹角 '+(o.angle_rad*180/Math.PI).toFixed(1)+'°'
      ).join('\n')||'本轮无剩余机会');
    }
  } else if (run.p1) {
    const list = frames[1]?.candidates??[];
    $('options').textContent = list.map(c=>c.id+' · 剩余 '+c.window_s+' s · 预计调姿 '+c.estimate_s.toFixed(1)+' s · '+c.estimate_wh.toFixed(3)+' Wh · '+(c.contact_s==null?'预测期内无站':c.contact_s+' s 后可下传')).join('\n') || '无候选目标';
  }
  $('observations').hidden = !frames.some(f => f?.observation);
  if (!$('observations').hidden) {
    $('observed').replaceChildren(...frames.map((f,j) => {
      if (!f?.observation) return row([labels[j],'—','—','—','—']);
      const state = f.observation;
      return row([labels[j],(state.battery_charge_fraction*100).toFixed(1)+'%',
        (state.storage_level/1e6).toFixed(1),f.visible.join('、')||'无',f.image_reward]);
    }));
  }
  $('actions').textContent = notes.join(targets?'\n':'　');
}

function selectRun(pair) {
  run = pair;
  $('caseInfo').hidden = !pair.case;
  $('windowUnit').textContent='逐目标进度 · 观测窗口（'+(pair.case?'秒':'分钟')+'）';
  if (pair.case) {
    const {orbit,distribution,initial_soc}=pair.case;
    targets=pair.case.targets;
    $('caseInfo').textContent=(distribution==='city'?'新城市目标':'双簇随机目标')+' · '+orbit.altitude_km.toFixed(1)+' km · 倾角 '+orbit.inclination_deg.toFixed(1)+'° · 初始电量 '+(100*initial_soc).toFixed(1)+'%';
  }
  times = [...new Set(strategies.flatMap(k => run[k].frames.map(f => f.seconds)))].sort((a,b) => a-b);
  if(pair.case) {
    const observations = new Map(strategies.flatMap(k=>pair[k].frames.map(f=>[f.seconds,f])));
    run.contacts = times.map(t=>observations.get(t));
  }
  const changes = run.reserved?.frames.filter(f=>f.decision && f.decision.index!==f.decision.forecast.proposal) ?? [];
  $('jumpPlan').hidden = !changes.length;
  $('jumpPlan').onclick = () => {
    const current = times[+$('moment').value];
    const next = changes.find(f=>f.seconds>current) ?? changes[0];
    $('moment').value = times.indexOf(next.seconds);
    draw();
  };
  $('moment').max = times.length-1;
  $('moment').value = times.length-1;
  $('endTime').textContent = times.at(-1)+' s';
  series = {};
  for (const id of survey ? ['delivered','storage','charge'] : ['charge','angle']) {
    series[id] = strategies.map(k => run[k].frames.map(f => ({t:f.seconds,value:metrics[id](f)})));
  }
  draw();
}

function show(data,against=data.reserved?'learned':'baseline',peer=null) {
  const primary = data.reserved ? 'reserved' : 'learned';
  strategies[1] = primary;
  const dynamic=data.task==='dynamic';
  const ppo = !!data.p2 || dynamic;
  const joint = ppo || !!data.p1;
  $('against').replaceChildren(new Option('传统策略','baseline'),
    ppo ? new Option('P2 联合调度','p2') : new Option('P1 批次调度','p1'));
  if (dynamic) $('against').replaceChildren(new Option('P3 · 每 60 秒','baseline'),new Option('P3 · 事件驱动','p3'));
  if (data.reserved) $('against').add(new Option('原 P4 · 同一权重','learned'),0);
  if (data.p2 && data.policy_source) {
    const rounds = new Set([data.training.length]);
    for (const item of experiments) {
      if (!item.frozen || item.task!=='ppo' || item.training_seed!==data.training_seed ||
          item.steps!==data.steps || item.seed!==data.seed || rounds.has(item.episodes)) continue;
      rounds.add(item.episodes);
      $('against').add(new Option('PPO · '+item.episodes+' 轮',item.id));
    }
  }
  $('choiceTitle').textContent = ppo ? 'PPO 可用动作与策略概率 · '+data.training.length+' 轮' : '本步候选目标与预测';
  $('dynamicRules').hidden = !dynamic;
  $('forecast').hidden = $('reserveRules').hidden = !data.reserved;
  if (data.reserved) $('choiceTitle').textContent = '过站预测与调度依据';
  $('fixedCatalog').hidden = $('fixedBaseline').hidden = dynamic;
  $('ppoRules').hidden = !ppo || dynamic;
  $('extendedRules').hidden = !data.mission?.pretraining;
  $('batchRule').hidden = ppo;
  strategies[0] = against;
  labels[0] = peer ? peer.training.length+' 轮' : against==='p2'?'P2':against==='p1'?'P1':joint?'传统':'基准';
  labels[1] = peer ? data.training.length+' 轮' : ppo?'P3':joint?'P2':'学习';
  $('compareBox').hidden = $('choices').hidden = $('jointRules').hidden = !joint;
  if(dynamic) {
    labels[0] = against==='learned'?'原 P4':against==='p3'?'P3 事件':'P3';
    labels[1] = data.reserved?'P4 预留':'P4';
    $('jointRules').hidden = true;
  }
  $('against').value=against;
  $('against').onchange=async ()=>{
    const i=$('sample').value,t=times[+$('moment').value],seed=$('newSeed').value;
    const choice = $('against').value;
    let other=null;
    if (/^[0-9a-f]{32}$/.test(choice)) {
      $('against').disabled=true;
      try {
        other=await request('/archives/'+choice);
        if (archiveId!==data.id) return;
        const cases=[other,...other.holdouts];
        if (cases.length!==samples.length || cases.some((item,index) =>
          item.seed!==samples[index].seed ||
          JSON.stringify(item.baseline.frames[0])!==JSON.stringify(samples[index].baseline.frames[0])) ||
          ['satellite','targets','epoch','stations','min_elevation_deg','step_s'].some(k =>
            JSON.stringify(other.mission[k])!==JSON.stringify(data.mission[k]))) {
          throw Error('初态或任务配置不一致，无法配对比较');
        }
      } catch (err) {
        $('against').value=against;
        $('status').textContent=err.message;
        return;
      } finally { $('against').disabled=false; }
    }
    show(data,choice,other);
    $('newSeed').value=seed;
    $('sample').value=i;
    $('sample').onchange();
    $('moment').value=times.findLastIndex(v=>v<=t);
    draw();
  };
  document.querySelectorAll('#metrics th,#ledger th').forEach(th=>{
    if (th.cellIndex>=th.parentElement.cells.length-2) th.textContent=labels[th.cellIndex-th.parentElement.cells.length+2];
  });
  document.querySelectorAll('.legend span').forEach((span,i)=>span.textContent=labels[1-i]);
  archiveId = data.id;
  const address = new URL(location.href);
  if (address.searchParams.has('archive')) {
    address.searchParams.set('archive',archiveId);
    window.history.replaceState(null,'',address);
  }
  $('repeat').hidden = legacy || !enabled || !data.policy;
  $('newSeed').type = dynamic ? 'text' : 'number';
  $('newSeed').inputMode = dynamic ? 'text' : 'numeric';
  $('newSeed').value = (data.seed + (data.mission?.pretraining ? 2000 : 100)) % 1000001;
  $('repeatStatus').textContent = dynamic ? '单个种子复评 10 组。指定工况可输入 2 至 10 个种子，用逗号分隔。' : '沿用当前策略和时长，另存 10 组评估。';
  const samples = [data,...(data.holdouts??[])].map(s=>({...s}));
  if (peer) [peer,...peer.holdouts].forEach((s,i)=>{samples[i][against]=s.learned;});
  targets = data.mission?.targets;
  survey = data.task==='survey'||!!targets;
  $('targetRules').hidden = $('ledger').hidden = !targets;
  $('surveyRules').hidden = !!targets || !survey;
  const summary = data.evaluation && {...data.evaluation};
  if (peer) summary[against]=peer.evaluation.learned;
  if (joint && (data.reserved || against!=='baseline')) {
    const gains=samples.map(p=>p[primary].score-p[against].score);
    summary.wins=gains.filter(v=>v>1e-9).length;
    summary.losses=gains.filter(v=>v< -1e-9).length;
    summary.ties=gains.length-summary.wins-summary.losses;
    summary.mean_gain=gains.reduce((a,b)=>a+b,0)/gains.length;
  }
  $('replay').textContent = tasks[data.task??'pointing']+'回放'+(ppo?' · '+data.training.length+' 轮':'');
  $('comparison').textContent = samples.length+' 组同初态评估';
  $('outcome').textContent = summary
    ? (joint?labels[1]+' 对 '+labels[0]+' · ':'')+summary.wins+' 胜 · '+summary.ties+' 平 · '+summary.losses+' 负　平均分差 '+summary.mean_gain.toFixed(3)
    : '单组归档';
  for (const id of ['deliveryPlot','storagePlot','metrics']) $(id).hidden = !survey;
  for (const id of ['pointingRules','pointingPlot']) $(id).hidden = survey;
  if (survey) {
    const comparison = (title,format) => row([title,...strategies.map(k => format(summary[k]))]);
    $('statistics').replaceChildren(
      ...(targets ? [
        comparison('任务完成率',s => (100*s.completion).toFixed(2)+'%'),
        comparison('高优先级完成率',s => (100*s.high_completion).toFixed(2)+'%'),
        comparison('平均累计奖励',s => s.score.toFixed(2)),
        ...(data.learned.image_score != null ? [row(['平均首次成像分（单列）',...strategies.map(k =>
          (samples.reduce((sum,s) => sum+s[k].image_score,0)/samples.length).toFixed(2))])] : []),
      ]:[]),
      ...(joint ? [comparison('调姿耗时（s）',s=>s.slew_s.toFixed(1)),comparison('调姿电耗（Wh）',s=>s.slew_wh.toFixed(3))]:[]),
      comparison('平均下传量（Mbit）',s => s.mean_downlinked_mbit.toFixed(1)),
      comparison('平均入库量（Mbit）',s => s.mean_collected_mbit.toFixed(1)),
      ...(dynamic ? [row(['平均末帧积压（Mbit）',...strategies.map(k =>
        (samples.reduce((sum,s)=>sum+s[k].frames.at(-1).storage_mbit,0)/samples.length).toFixed(1))])] : []),
      ...(targets ? [row(['平均末帧电量',...strategies.map(k =>
        (100*samples.reduce((sum,s) => sum+s[k].frames.at(-1).soc,0)/samples.length).toFixed(2)+'%')])] : []),
      comparison('最低荷电状态',s => (100*s.minimum_soc).toFixed(1)+'%'),
      comparison('提前失效（组）',s => s.failures)
    );
  }
  $('headings').replaceChildren(...row(['策略','动作',...(survey?['入库','下传']:[]),'单步分','总分'],'th').children);
  if (survey) {
    for (const index of [2,3]) {
      const unit = document.createElement('small');
      unit.textContent = 'Mbit';
      $('headings').children[index].append(unit);
    }
  }
  $('sample').replaceChildren(...samples.map((s,i) => {
    const gain = s[primary].score-s[against].score;
    return new Option('种子 '+s.seed+' · 分差 '+(gain>0?'+':'')+gain.toFixed(2),i);
  }));
  $('sample').onchange = () => {
    const current=samples[+$('sample').value];
    if(address.searchParams.has('archive')) {
      address.searchParams.set('sample',current.seed);
      window.history.replaceState(null,'',address);
    }
    selectRun(current);
  };
  $('result').hidden = false;
  const smooth = data.training.length >= 300;
  const heading = smooth ? '训练回报 · 近 20 轮均值' : '训练回报';
  $('scoreLabel').textContent = heading;
  $('scores').setAttribute('aria-label',heading);
  let rolling = 0;
  const trend = data.training.map((value,t) => {
    rolling += value - (data.training[t-20] ?? 0);
    return {t,value:smooth ? rolling/Math.min(t+1,20) : value};
  });
  plot('scores',[trend]);
  const trainingSeed = data.training_seed ?? data.seed;
  $('summary').textContent = '训练种子 '+(trainingSeed+1)+'–'+(trainingSeed+data.training.length)+' · '+data.training.length+' 轮 · 每轮 '+data.steps+' 分钟 · 单轮回报 '+Math.min(...data.training).toFixed(2)+' 至 '+Math.max(...data.training).toFixed(2);
  if(dynamic) {
    const {levels}=data.policy.curriculum;
    $('summary').textContent+=' · 三级课程 '+[0,1,2].map(k=>levels.filter(l=>l===k).length).join(' / ')+' 轮';
    $('repeatStatus').textContent='冻结 P4 与 P3 权重，在 10 条新轨道上复评。';
  }
  if (url) URL.revokeObjectURL(url);
  url = URL.createObjectURL(new Blob([JSON.stringify(data)],{type:'application/json'}));
  $('download').href = url;
  $('download').download = 'v5-'+(data.task??'pointing')+'-'+data.id+'.json';
  const requested = address.searchParams.get('sample');
  const index = requested ? samples.findIndex(s=>String(s.seed)===requested) : 0;
  $('sample').value = Math.max(0,index);
  $('sample').onchange();
}

$('moment').oninput = draw;
for (const id of Object.keys(metrics)) $(id).onclick = e => {
  const r = $(id).getBoundingClientRect();
  const t = ((e.clientX-r.left)*600/r.width-5)/590*times.at(-1);
  $('moment').value = times.reduce((best,v,i) => Math.abs(v-t)<Math.abs(times[best]-t)?i:best,0);
  draw();
};
async function request(path='', options) {
  const response = await fetch(api+path,options);
  if (path==='/archives' && response.status===404) {
    // A running older workbench can serve the new static page before restart.
    legacy = true;
    $('task').value = 'pointing';
    for (const option of $('task').options) option.disabled = option.value!=='pointing';
    $('hint').textContent = '当前服务仅支持对地指向与充电。观测数传和复评需使用新版服务。';
    return [];
  }
  const data = await response.json();
  if (!response.ok) throw Error(typeof data.detail==='string' ? data.detail : '请检查训练参数');
  return data;
}

async function historyList(selected) {
  const items = await request('/archives');
  experiments=items;
  $('library').hidden = items.length===0;
  $('history').replaceChildren(...items.map(a => {
    const date = new Date(a.created_ms).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
    const task = a.task==='dynamic'?(a.reserved?'P4 预留 · '+a.sample_count+' 组':'P4')+' · '+a.episodes+' 轮':a.task==='ppo'?'P3 '+a.episodes+' 轮':a.task==='joint'?'联合调度':a.task==='targets'?'多目标':a.task==='survey'?'观测数传':'指向充电';
    const seedLabel = a.frozen && a.training_seed!=null
      ? '训练 '+a.training_seed+' · 复评 '+a.seed : (a.frozen?'复评 ':'种子 ')+a.seed;
    return new Option(task+' · '+seedLabel+' · '+date,a.id);
  }));
  if (selected) $('history').value = selected;
}

function lock(busy) {
  for (const el of $('setup').elements) el.disabled = busy;
  $('history').disabled = busy;
  $('newSeed').disabled = busy;
  $('evaluate').disabled = busy || !enabled;
  $('task').disabled = busy || legacy;
  $('train').disabled = busy || !enabled;
}

$('history').onchange = async () => {
  lock(true);
  try {
    const data = await request('/archives/'+$('history').value);
    show(data);
    $('status').textContent = '已载入归档 · BSK-RL '+data.version;
  } catch (err) {
    $('result').hidden = true;
    $('status').textContent = err.message;
  } finally {lock(false)}
};

$('task').onchange = () => {
  const dynamic=$('task').value==='dynamic';
  const ppo = dynamic || $('task').value==='ppo';
  $('cadence').textContent=dynamic?'BSK-RL · 事件驱动，最长 60 秒':'BSK-RL · 每 60 秒决策一次';
  for (const option of $('episodes').options) {
    if (+option.value>30) option.hidden = option.disabled = !ppo;
  }
  if (!ppo && +$('episodes').value>30) $('episodes').value='30';
  if (dynamic) {
    $('hint').textContent='P4 下传预留 · 同权重对照 · 未见轨道与目标';
    return;
  }
  if (ppo && +$('episodes').value>30) {
    $('hint').textContent='P2 示范 · 传完后分配收益'+(+$('episodes').value===1000?' · 同存 300 轮':'');
    return;
  }
  $('hint').textContent = ['ppo','joint','targets'].includes($('task').value)
    ? '本轮 '+({10:4,30:8,60:12}[$('steps').value])+' 个目标，按完整下传的任务价值计分。'
    : $('task').value==='survey'
    ? '在观测、充电和过站下传之间选择，尽量多传回数据。'
    : '在充电与对地指向之间选择，尽量延长有效指向时间。';
};
$('episodes').onchange = $('steps').onchange = () => { if (!legacy) $('task').onchange(); };
$('task').onchange();

$('repeat').onsubmit = async e => {
  e.preventDefault();
  const entries = $('newSeed').value.trim().split(/\s*[,，]\s*/);
  const seeds = entries.map(Number);
  if (entries.some(s=>!/^\d+$/.test(s)) || seeds.some(s=>s>1000000) ||
      new Set(seeds).size !== seeds.length || seeds.length>10) {
    $('repeatStatus').textContent='请输入 0 至 1000000 之间的整数，最多 10 个，不能重复。';
    return;
  }
  const seed = seeds[0];
  const body = seeds.length===1 ? {seed} : {seed,samples:seeds};
  lock(true);
  $('repeatStatus').textContent = '正在用已存策略评估 '+(body.samples?.length??10)+' 组样本…';
  try {
    const data = await request('/archives/'+archiveId+'/evaluate',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)
    });
    await historyList(data.id);
    show(data);
    $('repeatStatus').textContent = '已另存复评结果 · '+(1+data.holdouts.length)+' 组 · 起始种子 '+seed;
    $('status').textContent = '已复评 · 策略权重不变';
  } catch (err) {
    $('repeatStatus').textContent = err.message;
  } finally {lock(false)}
};

$('setup').onsubmit = async e => {
  e.preventDefault();
  const body = {task:$('task').value, seed:+$('seed').value, episodes:+$('episodes').value, steps:+$('steps').value};
  if (legacy) delete body.task;
  lock(true);
  $('status').textContent = body.task==='dynamic' ? '正在匹配或训练 P3 对照并训练 P4…' : body.task==='ppo' ? '正在训练 PPO 和 P2，并与传统策略同初态评估…' : '正在训练并独立评估…';
  const poll = body.episodes>30 ? setInterval(async () => {
    try {
      const state = await request('/progress');
      if (!state.busy || !$('train').disabled) return;
      $('status').textContent = state.completed==null ? (body.task==='dynamic'?'正在准备 P3 对照与动态观测示范…':'正在训练 P2 并采集专家示范…')
        : state.completed===body.episodes ? '训练完成，正在评估并保存归档…'
        : 'PPO 训练 · '+state.completed+' / '+body.episodes+' 轮';
    } catch { /* The training request reports any terminal error. */ }
  },3000) : null;
  try {
    const data = await request('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    show(data);
    $('status').textContent = '已归档 · BSK-RL '+data.version;
    if (!legacy) await historyList(data.id);
  } catch (err) {
    $('status').textContent = err.message;
  } finally {clearInterval(poll);lock(false)}
};

lock(true);
try {
  const data = await request();
  enabled = data.enabled;
  const id = new URLSearchParams(location.search).get('archive');
  if (id && /^[0-9a-f]{32}$/.test(id) && id!==data.latest?.id) {
    data.latest = await request('/archives/'+id);
  }
  await historyList(data.latest?.id);
  if (data.latest) {
    const last = data.latest;
    $('task').value = last.task ?? 'pointing';
    if (!legacy) $('task').onchange();
    $('episodes').value = last.training.length;
    $('steps').value = last.steps;
    $('seed').value = last.training_seed ?? last.seed;
    if (!legacy) $('task').onchange();
    show(last);
  }
  $('status').textContent = enabled ? (data.latest?(id?'已载入指定评估':'已载入最近一次评估'):'请选择训练参数') : '尚未启用独立的 BSK-RL 环境';
} catch {
  $('status').textContent = '无法读取评估记录';
} finally {lock(false)}
