const $ = id => document.getElementById(id);
import { attitudeTarget, attitudeNoise, isAttitude, compactTraining, configureTask, mountAttitude } from './workbench-v5-attitude.js';

import { readSequence, repeatSequence, lockSequence, assignRepeat } from './workbench-v5-momentum.js';
import * as autonomous from './workbench-v5-autonomy.js';
const api = '/learning-v5';
const tasks = {momentum:'机动与动量管理（含 CMG）',robust_attitude:'鲁棒姿态控制',attitude:'姿态机动与精稳指向',distributed:'P5.2 · 多星分布式协同',cooperative:'P5 · 双星协同观测与下传',dynamic:'P4 · 动态观测与下传',ppo:'P3 · PPO 自主调度',joint:'姿态机动与观测调度',targets:'多目标观测调度',survey:'对地观测与数传调度', pointing:'对地指向与充电'};
const strategies = ['baseline','learned'];
const labels = ['基准','学习'];
const resources = {
  normal:['常规',0,100,null], light:['轻度受限',4,75,240],
  medium:['中度受限',8,50,150], heavy:['高度受限',12,25,90]
};
const fleetName = count=>({2:'双星',3:'三星',4:'四星'}[count]);
let distributedReplay=false;
let firstChange, deliveryOrder;
const priorityHelp=$('priorityRules').textContent;
function updateResources() {
  $('resourceLevel').hidden=!distributedReplay && ($('fleetComparison').hidden || $('fleetBaseline').value!=='v4_dispatch');
  const [, ,windowPct,seconds]=resources[$('pressure').value];
  $('limits').textContent=seconds ? '观测窗口保留中间 '+windowPct+'% · 地面接收 3 × '+seconds/3+' s，仍须可见' :
    '完整观测窗口 · 可见时共享一个接收通道';
}
$('fleetBaseline').onchange=$('pressure').onchange=updateResources;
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
  const bands = windows.map(([a,b]) =>
    '<rect fill="#89b9ff26" x="'+x(a)+'" width="'+(x(b)-x(a))+'" height="108"/>'
  ).join('');
  const curves = lines.map((line,k) => {
    // An event occurs at the recorded endpoint. Between endpoints keep
    // the last observed value, just as the raw telemetry table does.
    const points = line.flatMap((p,i) => {
      const point = [x(p.t),y(p.value)].join(',');
      return run?.case && cursor!=null && i
        ? [[x(p.t),y(line[i-1].value)].join(','),point] : [point];
    }).join(' ');
    const stroke = id==='scores'?'#83e5cf':k===2?'#bdaaff':k?'#83e5cf':'#ffc87b';
    return '<polyline fill="none" stroke="'+stroke+'" stroke-width="'+(k && id!=='scores'?2:4)+'" points="'+points+'"/>';
  }).join('');
  $(id).innerHTML = bands + curves + (cursor==null?'':'<path stroke="#fff" d="M'+x(cursor)+' 0v108"/>');
}

function deductions(frame) {
  const names={low_soc:'低电',idle_transmission:'空传',full:'满存',failure:'失效',expired:'错过窗口',pending:'未传完'};
  return Object.entries(names).filter(([key])=>frame.reward_terms[key]<0)
    .map(([key,label])=>label+' '+frame.reward_terms[key].toFixed(4));
}

function budgetValues(items) {
  $('budget').replaceChildren(...items.map(([title,value])=>{
    const cell = document.createElement('div');
    const term = document.createElement('dt'), amount = document.createElement('dd');
    term.textContent=title;
    amount.textContent=value;
    cell.append(term,amount);
    return cell;
  }));
}

function drawService(frame,index) {
  const outlook=frame?.decision?.service?.outlook;
  const closed=run.learned.frames.slice(0,index+1).flatMap(f=>f.contacts_closed??[]);
  const recent=closed.at(-1);
  const settlement=frame?.contacts_closed?.at(-1);
  const forecast=settlement??outlook?.next??recent;
  const rows=[];
  if (forecast) {
    const done=forecast.actual_mbit!=null;
    $('selection').textContent=(done?'已结算':'预计可接收')+' · '+forecast.begin_s+'–'+forecast.end_s+' s';
    rows.push(['接收上限',forecast.ceiling_mbit+' Mbit'],
      ['反馈前估计',forecast.uncorrected_mbit+' Mbit'],
      ['修正后估计',forecast.predicted_mbit.toFixed(1)+' Mbit']);
    if (done) rows.push(['实际收到',forecast.actual_mbit+' Mbit'],
      ['实收减预计',forecast.error_mbit.toFixed(1)+' Mbit'],
      ['已用 / 空闲',forecast.busy_s+' / '+forecast.idle_s+' s']);
    $('reason').textContent=distributedReplay?forecast.at_s+' s 全队估计 · 决策只用本星过站记录':forecast.at_s+' s 作出预测'+
      (done?' · 结果仅用于后续决策':recent?' · 上次实收减预计 '+recent.error_mbit.toFixed(1)+' Mbit':' · 尚无已结束的过站');
  } else {
    $('selection').textContent=outlook?'没有可用的接收时段':'共享接收容量';
    $('reason').textContent=outlook?'':'开始决策后显示预测。';
  }
  budgetValues(rows);
}

function drawCoordination(team, at) {
  const d=team?.decision;
  $('reservation').textContent=d ? d.service.at_s+'–'+team.seconds+' s · 预约顺序 '+d.order.join(' → ') : '尚未发出预约';
  $('radio').textContent='';
  $('agentPlans').replaceChildren();
  if (!d) return;
  const radio=d.radio ? d.radio+' 星获下传权' + (d.service.sender ? '' : ' · 本步未发送') : '本步没有下传申请';
  $('radio').textContent=radio+' · 共广播 '+d.payload_bytes+' 字节';
  for (const n of d.order) {
    const history=run.learned.members[n].frames;
    const f=history[at], before=history[at-1], decision=f.decision;
    const label=i=>['充电','下传'][i]??before.opportunities[i-2].id;
    const avoids=Object.entries(decision.excluded).filter(([,v])=>v==='claimed').map(([i])=>label(i));
    const line=document.createElement('li');
    const star=document.createElement('strong');
    star.textContent=n+' 星';
    const activity=decision.index===1?(f.downlinked_mbit?'发送 ':'尝试发送 ')+decision.partition+' · '+f.downlinked_mbit+' Mbit':
      decision.index===0?'充电':'观测 '+f.target+(f.collected_mbit?' · 已成像':' · 调姿中');
    const bid=decision.delivery?.bids.find(v=>v.index===decision.index);
    const detail=bid ? '帧首预计还需 '+bid.delay_s+' s · 窗口余量 '+bid.slack_s+' s' :
      decision.delivery ? (decision.index===1 ? (f.completed.includes(decision.partition)?'已传完':'剩余 '+f.buffers[decision.partition]+' Mbit') :
        decision.delivery.bids.some(v=>v.blocked)?'让原星继续调姿':decision.delivery.bids.some(v=>v.displaced)?'保留预约':'等待可执行任务') :
      decision.options.length===1?'唯一可选':'策略概率 '+(decision.probability*100).toFixed(1)+'%';
    let note=avoids.length?'避开已预约的 '+avoids.join('、'):'';
    if (run.delivery?.format==='v5-delivery-2' && d.radio===n && bid) {
      const required=d.service.queued_mbit+d.service.image_mbit;
      note+=(note?' · ':'')+'先观测，推迟下传。后续接收容量 '+d.service.after_pass_mbit+' Mbit，含本次影像需 '+required+' Mbit';
    } else if (bid?.fits_next) note+=(note?' · ':'')+'预计可在下一可用时段传完';
    if (decision.delivery && decision.delivery.actor_index!==decision.index) {
      note+=(note?' · ':'')+'本步 PPO 首选 '+label(decision.delivery.actor_index);
    }
    if (decision.valid[1] && d.radio!==n) note+=(note?' · ':'')+'让出通道，待传 '+before.storage_mbit+' Mbit';
    if (decision.index===1 && !f.downlinked_mbit) {
      const contact=before.visible.length && !f.visible.length?'帧末地面站已不可见':'本步没有传出数据';
      note+=(note?' · ':'')+contact+' · 待传 '+f.storage_mbit+' Mbit';
    }
    if (decision.forecast.reason==='low_soc') {
      const charge=(before.soc*100).toFixed(2);
      note=(+charge<35?'帧首电量 '+charge+'%，低于 35%':'帧首电量略低于 35%')+
        (before.storage_mbit?' · 待传 '+before.storage_mbit+' Mbit':'');
    }
    line.append(star,document.createTextNode(activity+' · '+detail));
    if (note) {
      const sub=document.createElement('small');
      sub.textContent=note;
      line.append(sub);
    }
    $('agentPlans').append(line);
  }
}

function drawFleet(frames,t) {
  const [base,team] = frames;
  const paired = !!run.baseline.members;
  const members = run.learned.members;
  const frameAt = team ? run.learned.frames.indexOf(team) : -1;
  const rows = Object.entries(members).map(([name,m])=>[name,m.frames[frameAt]]);
  const act = f=>f?.target ?? (f?['充电','观测','下传'][f.action]??'初态':'—');
  const fmt = f=>f?(100*f.soc).toFixed(1)+'%':'—';
  const reference=run[strategies[0]];
  const priorAt=base?reference.frames.indexOf(base):-1;
  const traditional=paired?Object.entries(reference.members).map(([n,m])=>[n,m.frames[priorAt]]):[];
  const readings=paired ? [...traditional.map(([n,f])=>[labels[0]+' '+n,f]),...rows.map(([n,f])=>[labels[1]+' '+n,f])] : [['P4',base],...rows];
  if (distributedReplay) {
    // One row per agent. Both values have the same order as the plot legend.
    const cells=f=>[act(f),f?.visible.join('、')||'—',f?.total_downlinked_mbit??'—',f?.storage_mbit??'—',fmt(f)];
    $('readout').replaceChildren(...rows.map(([n,f])=>{
      const tr=row([n]);
      const prior=cells(reference.members[n].frames[priorAt]);
      cells(f).forEach((v,j)=>{
        const td=tr.insertCell();
        for(const [value,k] of [[v,1],[prior[j],0]]) {
          const part=document.createElement('span');
          part.textContent=value;
          part.setAttribute('aria-label',labels[k]+' '+value);
          td.append(part);
        }
      });
      return tr;
    }));
    drawCoordination(team,frameAt);
  } else $('readout').replaceChildren(...readings.map(([name,f])=>
    row([name,act(f),f?.visible.join('、')||'—',f?.total_downlinked_mbit??'—',f?.storage_mbit??'—',fmt(f)])));
  const decision = team?.decision;
  if (run.learned.credit) drawService(team,frameAt);
  const link = (d,entries) => {
    const s=d.service;
    if(s) return '决策前 '+s.at_s+' s · 共享接收余量 '+s.remaining_mbit+' Mbit · 已积压 '+s.queued_mbit+' Mbit · 高优先级预留 '+s.high_reserve_mbit+' Mbit'+
      (s.sender?'\n'+s.sender+' 星下传 '+s.target+' · 本步已传 '+entries.find(([n])=>n===s.sender)[1].downlinked_mbit+' Mbit':' · 本步未安排下传');
    const tx=entries.find(([,f])=>f.action===2);
    return d.protected_link ? '末次过站优先保障 '+d.protected_link+' 星下传' :
      tx ? tx[0]+' 星占用下传通道' : '下传通道空闲';
  };
  const explanation = [];
  if(paired && !distributedReplay) {
    if(base?.decision) {
      explanation.push(labels[0]+' · '+base.decision.alternatives+' 组可行动作 · '+link(base.decision,traditional));
      for(const [name,f] of traditional) {
        const choice=f.decision.queue?.find(j=>j.index===f.decision.index);
        explanation.push(name+' 星 · '+act(f)+(choice?' · 排序分 '+choice.utility.toFixed(2)+' · 预计还需 '+choice.left_s+' s':''));
      }
    } else explanation.push(labels[0]+(base?' · 初态，尚未决策':' · 已结束'));
  }
  if (distributedReplay) {
    if (decision) {
      const s=decision.service;
      explanation.push('决策前积压 '+s.queued_mbit+' Mbit · 高优先级预留 '+s.high_reserve_mbit+' Mbit');
    }
  } else if (decision) explanation.push(
    labels[1]+' · '+decision.alternatives+' 组可行动作 · 所选概率 '+(100*decision.probability).toFixed(1)+'%',
    link(decision,rows),
    ...rows.map(([n,f])=>{
      const prior=members[n].frames[frameAt-1];
      const name=i=>['充电','下传'][i]??prior.opportunities[i-2].id;
      const d=f.decision;
      return n+' 星 · 单星建议 '+name(d.advice)+' → 执行 '+act(f)+(decision.service?'':' · 预计剩余容量 '+d.forecast.remaining_mbit+' Mbit');
    })
  );
  else explanation.push(labels[1]+(team?' · 初态，尚未决策':' · 已结束'));
  if (decision?.service?.outlook) {
    if (!distributedReplay && decision.service.borrowed_images>0) explanation.push('本步动用了高优先级任务的预计预留容量。');
    if (team.training_credit!==team.reward || team.credit_sources) {
      explanation.push((run.delivery?'归因后得分 ':'本步训练分 ')+team.training_credit.toFixed(2)+' · 实际得分 '+team.reward.toFixed(2));
      for (const c of team.credit_sources??[]) {
        explanation.push(c.owner+' 星 '+c.target+' 于 '+run.learned.frames[c.capture].seconds+' s 成像 · 前序动作分得 '+c.shifted.toFixed(2)+' 分');
      }
    }
  }
  $('options').textContent = explanation.join('\n');
  $('contact').textContent=run.case.pressure ? (run.case.pressure.slots_s.some(([a,b])=>a<=t && t<b)?'地面接收时段内':'地面接收时段外') : '';
  $('observations').hidden=true;
  $('actions').textContent = frames.map((f,i)=> f ? labels[i]+' · '+f.seconds+' s · 已交付 '+f.completed.length+'/'+targets.length+
    ' · 本步 '+f.reward.toFixed(2)+' · 累计 '+run[strategies[i]].frames.slice(0,run[strategies[i]].frames.indexOf(f)+1).reduce((sum,x)=>sum+x.reward,0).toFixed(2)+
    (paired?deductions(f).map(label=>' · '+label).join(''):'') :
    labels[i]+'已结束').join('\n');
}

function draw() {
  const t = times[+$('moment').value];
  $('clock').textContent = t+' s';
  $('changeNote').hidden=!distributedReplay || !['initial','original'].includes(strategies[0]) ||
    (!!firstChange && t!==firstChange.end);
  const frames = strategies.map(k => {
    const history = run[k].frames;
    return t>history.at(-1).seconds ? null : history.findLast(f=>f.seconds<=t);
  });
  const visible = frames.find(f=>f?.seconds===t).visible;
  $('contact').textContent = !survey ? '' : visible.length ? visible.join('、')+' 号站可见' : '无可见站';
  for (const [id,lines] of Object.entries(series)) {
    plot(id,lines,t,id==='delivered' ? run.contacts : []);
    if (id==='charge' && run.learned.members && !run.baseline.members) {
      const index=frames[1]?run.learned.frames.indexOf(frames[1]):-1;
      const levels=[frames[0],run.learned.members.A.frames[index],run.learned.members.B.frames[index]];
      $('chargeValue').replaceChildren(...levels.map((f,i)=>{
        const span=document.createElement('span');
        span.textContent=['P4','A','B'][i]+' '+(f?(100*f.soc).toFixed(2):'—');
        return span;
      }));
      continue;
    }
    const format = metrics[id];
    $(id+'Value').replaceChildren(...frames.map((f,k) => {
      if(id==='charge' && run.baseline.members && f) {
        const record=run[strategies[k]];
        f=record.members[$('socMember').value].frames[record.frames.indexOf(f)];
      }
      const span = document.createElement('span');
      span.textContent = f ? format(f).toFixed(['charge','angle'].includes(id) ? 2 : 0) : '—';
      return span;
    }).reverse());
  }
  const actions = survey ? ['充电','观测','下传'] : ['充电','对地'];
  if (!run.learned.members) $('readout').replaceChildren(...frames.map((f,j) => {
    const action = f?.target ?? (f ? actions[f.action]??'初态' : '已结束');
    const values = survey ? [f?.collected_mbit??'—',f?.downlinked_mbit??'—'] : [];
    return row([labels[j],action,...values,f?.reward.toFixed(2)??'—',run[strategies[j]].score.toFixed(2)]);
  }));
  if (targets) {
    const jobs=run.delivery ? [...targets].sort((a,b)=>{
      const done=k=>deliveryOrder[1].get(k)?.rank??Infinity;
      return done(a.id)-done(b.id);
    }):targets;
    $('jobs').replaceChildren(...jobs.map(job => {
      const status = f => !f?'—':f.completed.includes(job.id)?'已完成':
        f.captured.includes(job.id)?'待传':f.seconds>=job.end_s?'错过':
        f.target===job.id?'调姿中':f.seconds<job.start_s?'未开始':'窗口内';
      const tr = row([job.id,['','低','中','高'][job.priority],run.case ? job.start_s+'–'+job.end_s : job.start_s/60+'–'+job.end_s/60,...frames.map(status)]);
      tr.title = (job.city ? job.city+' · ' : '')+'纬度 '+job.lat.toFixed(3)+'° · 经度 '+job.lon.toFixed(3)+'° · 收益 '+job.value;
      if(run.learned.members) {
        const windows=Object.entries(run.learned.members).map(([n,m])=>[n,m.targets.find(t=>t.id===job.id)]);
        const windowText=t=>t.access_s?t.start_s+'–'+t.end_s:'不可见';
        tr.cells[2].textContent=windows.map(([n,t])=>n+' '+windowText(t)).join('\n');
        for (const k of run.baseline.members?[0,1]:[1]) {
          const team=frames[k],owner=team?.owners[job.id];
          if (!team) continue;
          const record=run[strategies[k]];
          const active=Object.entries(record.members).find(([,m])=>m.frames[record.frames.indexOf(team)].target===job.id);
          const live=windows.some(([,t])=>t.access_s && t.start_s<=team.seconds && team.seconds<t.end_s);
          tr.cells[3+k].textContent=owner?owner+'\n'+status(team):
            team.seconds>=record.deadlines[job.id]?'错过':active?active[0]+'\n调姿中':live?'窗口内':'未开始';
          const completed=deliveryOrder?.[k].get(job.id);
          if (completed && team.seconds>=completed.seconds) {
            const jump=document.createElement('button');
            jump.className='completionTime';
            jump.type='button';
            jump.textContent=completed.seconds+' s';
            jump.setAttribute('aria-label',labels[k]+' · '+owner+' 星 '+job.id+' · 第 '+completed.rank+' 项交付，跳到 '+completed.seconds+' 秒');
            jump.onclick=()=>{
              seekMoment(times.indexOf(completed.seconds));
              $('choices').open=true;
              $('clock').scrollIntoView({block:'center'});
            };
            tr.cells[3+k].replaceChildren(owner+' · '+completed.rank,document.createElement('br'),jump);
          }
        }
      }
      if(job.city) {
        const city = document.createElement('small');
        city.className = 'city';
        city.textContent = job.city;
        tr.cells[0].append(city);
      }
      return tr;
    }));
  }
  if (run.learned.members) {
    drawFleet(frames,t);
    return;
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
      budgetValues([
        ['预计本次过站剩余',plan.pass_s+' s'],['预计剩余总容量',plan.remaining_mbit+' Mbit'],
        ['已积压',plan.queued_mbit+' Mbit'],['下传预留',plan.reserve_wh.toFixed(2)+' Wh'],
        ['门限以上可用',Math.max(0,plan.available_wh).toFixed(2)+' Wh'],
        ['整批预计需电',plan.batch_wh==null?'—':plan.batch_wh.toFixed(2)+' Wh']
      ]);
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

// Keep the original event time, not the slider index. Comparison traces can
// have different event grids. Only update the address on a committed change.
function saveMoment() {
  if (!distributedReplay) return;
  const address=new URL(location.href);
  address.searchParams.set('archive',archiveId);
  address.searchParams.set('sample',run.seed);
  address.searchParams.set('t',times[+$('moment').value]);
  if (strategies[0]!==(run.delivery?'original':'baseline')) address.searchParams.set('compare',strategies[0]);
  else address.searchParams.delete('compare');
  window.history.replaceState(null,'',address);
}

function seekMoment(index) {
  $('moment').value=index;
  draw();
  saveMoment();
}

// Training and frozen-initial trajectories share a clock up to the first
// changed command. Their next event may arrive at different times.
function firstPolicyChange({initial,learned,original}) {
  if (original) initial=original;
  const command=f=>f.action===1?'观测 '+f.target:
    f.action===2?'下传 '+f.decision.partition:'充电';
  for (let i=1;i<Math.min(initial.frames.length,learned.frames.length);i++) {
    const start=learned.frames[i-1].seconds;
    if (start!==initial.frames[i-1].seconds) break;
    const changes=[];
    for (const n of Object.keys(learned.members)) {
      const old=command(initial.members[n].frames[i]);
      const current=command(learned.members[n].frames[i]);
      if (old!==current) changes.push(n+' 星 '+old+' → '+current);
    }
    const end=learned.frames[i].seconds, prior=initial.frames[i].seconds;
    if (changes.length) {
      const note=changes.join('，')+(prior===end?'':original?'。原策略帧末 '+prior+' s，优化后帧末 '+end+' s':'。训练前帧末 '+prior+' s，训练后帧末 '+end+' s');
      return {start,end,note};
    }
  }
}

const solverLabels = {traditional:'传统调度',baseline:'集中式 PPO',learned:'分布式 PPO',planner:'收益方案',volume:'数量方案'};
function drawFirstPass(pair,batch) {
  $('deliveryDetail').hidden=!pair.delivery;
  if (!pair.delivery) return;
  const info=batch?pair.batchEvaluation.delivery:pair.delivery;
  const qty=v=>batch?v.toFixed(2):String(v);
  const pairValue=k=>qty(info.original[k])+' → '+qty(info.learned[k]);
  const interval=batch?'平均首窗':info.window?'首窗':'无可用过站';
  $('deliveryHeadline').textContent=interval+' · 备妥 '+pairValue('ready_count')+' · 交付 '+pairValue('sent_count')+' 项';
  $('deliveryRows').replaceChildren(...['original','learned'].map(k=>{
    const m=info[k];
    const tr=row([k==='learned'?'交付优化':'原分布式',qty(m.ready_count),qty(m.sent_count),
      qty(m.high_count)+' / '+qty(m.high_total),qty(m.backlog_mbit)]);
    if (k==='learned') tr.className='local';
    return tr;
  }));
  const note=batch?info.active+' 组启用优化，'+(info.count-info.active)+' 组沿用原策略。':
    (info.active?'接收容量受限，已启用交付优化。':'接收容量充足，沿用原策略。');
  const when=!batch && info.window?'首个接收窗口为 '+info.window.join('–')+' s。':'';
  $('deliveryBasis').textContent=note+when+'对照顺序为原分布式 → 交付优化。备妥只计开窗时已存于本窗口可联络卫星的完整影像，交付也含窗口内新拍并传完的任务。';
  const jump=$('jumpWindow');
  jump.hidden=batch || !info.window;
  jump.onclick=()=>{
    const end=info.window[1];
    seekMoment(times.findLastIndex(v=>v<=end));
    $('choices').open=true;
    $('clock').scrollIntoView({block:'center'});
  };
}

function drawBenchmark(pair) {
  const bench=pair.benchmark;
  $('solverReport').hidden=!bench;
  if (!bench) return;
  const batch=$('solverScope').value==='batch';
  const group=pair.batchEvaluation.optimization, item=bench.result;
  const data=batch ? group : item;
  const totals=batch ? group.totals : item;
  const count=batch ? group.count : 1;
  const units=n=>batch?(n/count).toFixed(2):String(n);
  const interval=(lo,hi,d,unit='')=>Math.abs(lo-hi)<1e-8 ? lo.toFixed(d)+unit :
    lo.toFixed(d)+'～'+hi.toFixed(d)+unit;
  const pct=range=>range==null?'—':Array.isArray(range)?
    interval(range[0]*100,range[1]*100,1,'%'):(100*range).toFixed(1)+'%';
  const span=(b,d)=>interval(b.lower,b.upper,d);
  drawFirstPass(pair,batch);
  const title=k=>pair.delivery && k==='learned'?'交付优化':k==='original'?'原分布式':solverLabels[k];
  const limits=batch ?
    [group.count+' 组 · 已证最优','交付数 '+group.exact.count+' 组','净收益 '+group.exact.net+' 组'] :
    ['可观测 '+item.observable+'/'+item.targets+' 项','最大交付 '+span(item.count,0)+' 项','最高净收益 '+span(item.net,2)+' 分'];
  $('solverLimits').replaceChildren(...limits.map(text=>{
    const el=document.createElement('span');
    el.textContent=text;
    return el;
  }));
  const arms=['traditional','baseline',...(pair.delivery?['original']:[]),'learned','planner'];
  if (!batch && pair.volume) arms.push('volume');
  const rates=[],losses=[],fragments=[];
  for (const k of arms) {
    const s=data.scores[k];
    const sent=batch ? pair.batchEvaluation[k].mean_downlinked_mbit :
      pair[k].frames.at(-1).total_downlinked_mbit;
    const image=Object.values(pair[k].members)[0].pass_budget.image_mbit;
    const partial=sent-image*s.done;
    if (partial>1e-6) fragments.push(title(k)+' '+Number(partial.toFixed(2))+' Mbit');
    const line=row([title(k),pct(s.observation),pct(s.delivery),pct(s.attainment)]);
    for (const cell of [line.cells[2],line.cells[3]]) {
      const [left,right]=cell.textContent.split('～');
      if (right) {
        const part=document.createElement('span');
        part.textContent='～'+right;
        cell.replaceChildren(left+'%',part);
      }
    }
    const qty=batch ? v=>v.toFixed(2) : String;
    const detail=row([title(k),qty(s.captured),qty(s.done),qty(s.recoverable),s.score.toFixed(2),s.regret.toFixed(2)]);
    if (k==='learned') line.className=detail.className='local';
    rates.push(line);
    losses.push(detail);
  }
  $('solverRows').replaceChildren(...rates);
  $('lossRows').replaceChildren(...losses);
  const causes=[];
  if (totals.inaccessible) causes.push(units(totals.inaccessible)+' 项没有观测窗口');
  if (totals.capacity_loss) causes.push('至少 '+units(totals.capacity_loss)+' 项受时序和接收容量限制');
  if (totals.unresolved) causes.push(units(totals.unresolved)+' 项原因未定');
  const evidence=causes.length ?
    (batch?'平均每组 ':'本组 ')+units(totals.targets)+' 项中，'+causes.join('，')+'。':
    (batch?'本批各组均有全部交付的记录。':'本组已有全部交付的记录。');
  $('solverEvidence').textContent=evidence+'少交和少得分别按同工况交付数和净收益的最佳实绩计算。';
  const valid=group.scores.learned.valid;
  $('solverExplain').textContent=batch?
    '各样本等权。有效样本数为观测 '+valid.observation+' 组、交付 '+valid.delivery+' 组、收益 '+valid.attainment+' 组。':
    '本组已验证交付 '+item.count.lower+' 项（'+title(item.count.witness)+'），最高实测净收益 '+item.net.lower.toFixed(2)+' 分（'+title(item.net.witness)+'）。'+
    (pair.volume?'数量和收益方案分别实跑。':'交付数已达到上界，数量对照沿用'+title(bench.quantity_plan)+'。');
  if (fragments.length) {
    $('solverExplain').textContent+=(batch?'平均每组':'本组')+'已下传但未形成完整交付的数据量为'+fragments.join('、')+'。';
  }
}
$('solverScope').onchange=()=>drawBenchmark(run);

function selectRun(pair) {
  run = pair;
  deliveryOrder=pair.delivery ? strategies.map(k=>{
    // Native event frames record complete tasks. No ordering is inferred
    // across partitions drained together by the older unpartitioned sender.
    const completed=new Map();
    if (k!=='traditional') for(const f of pair[k].frames) {
      for (const key of f.completed) if (!completed.has(key))
        completed.set(key,{rank:completed.size+1,seconds:f.seconds});
    }
    return completed;
  }):null;
  drawBenchmark(pair);
  const checkTraining=distributedReplay && ['initial','original'].includes(strategies[0]);
  $('jumpChange').title=pair.delivery?'定位到交付优化首次改变动作的原始帧':'定位到训练后首次改变动作的原始帧';
  firstChange=checkTraining ? firstPolicyChange(pair) : null;
  $('jumpChange').hidden=!firstChange;
  $('jumpChange').onclick=null;
  if (checkTraining) {
    $('changeNote').textContent=firstChange?.note??(pair.delivery?'本组优化前后动作相同':'本组训练前后动作相同');
    if (firstChange) {
      $('jumpChange').textContent='首次动作变化 · '+firstChange.start+' s';
      $('jumpChange').onclick=()=>seekMoment(times.indexOf(firstChange.end));
    }
  }
  $('caseInfo').hidden = !pair.case;
  $('windowUnit').textContent='逐目标进度 · 观测窗口（'+(pair.case?'秒':'分钟')+'）';
  if (pair.case) {
    const {orbit,distribution,initial_soc}=pair.case;
    targets=pair.case.targets;
    $('caseInfo').textContent=(distribution==='city'?'新城市目标':'双簇随机目标')+' · '+orbit.altitude_km.toFixed(1)+' km · 倾角 '+orbit.inclination_deg.toFixed(1)+'° · 初始电量 '+(100*initial_soc).toFixed(1)+'%';
  }
  times = [...new Set(strategies.flatMap(k => run[k].frames.map(f => f.seconds)))].sort((a,b) => a-b);
  let contacts=pair.baseline.frames;
  if(pair.case && !pair.learned.members) {
    const observations = new Map(strategies.flatMap(k=>pair[k].frames.map(f=>[f.seconds,f])));
    contacts = times.map(t=>observations.get(t));
  }
  const p=pair.case?.pressure;
  $('delivered').setAttribute('aria-label',p?'累计下传量，阴影表示地面接收预约时段':'累计下传量，阴影表示地面站可见');
  if (pair.learned.members) {
    contacts=pair.learned.frames;
    $('caseInfo').textContent+=distributedReplay?' · '+fleetName(Object.keys(pair.learned.members).length)+'同轨 · 相邻间隔 4°':' · B 星落后 4°';
    $('shadeRule').textContent=p?'下传曲线阴影为接收预约时段（'+p.slots_s.map(([a,b])=>a+'–'+b+' s').join('、')+'），实际下传还需地面站可见。':'阴影表示至少一颗卫星可见地面站。';
    if (p) {
      const budget=pair.learned.members.A.pass_budget;
      const ceiling=Math.floor(p.receiver_s*budget.rate_mbit_s/budget.image_mbit);
      $('caseInfo').textContent+=' · '+resources[p.profile][0]+' · '+targets.length+' 个目标 · 窗口 '+p.window_fraction*100+'% · 接收 '+p.receiver_s+' s'+
        (!pair.benchmark && ceiling<targets.length?'（理论最多交付 '+ceiling+' 项）':'');
    }
    $('windowUnit').textContent=distributedReplay?'逐目标交付与各星观测窗口（秒）':'逐目标交付与两星观测窗口（秒）';
    if (pair.delivery) $('windowUnit').textContent='按优化后交付顺序查看 · 点击秒数回放';
  }
  run.contacts=p?.slots_s ?? contacts.slice(0,-1).flatMap((f,i)=>
    f.visible?.length ? [[f.seconds,contacts[i+1].seconds]] : []);
  if (pair.benchmark && !p) {
    // Use measured station access rather than the coarse decision snapshots.
    const intervals=Object.values(pair.benchmark.access).flat(2).sort((a,b)=>a[0]-b[0]);
    run.contacts=[];
    for (const [a,b] of intervals) {
      const end=Math.min(times.at(-1),b);
      if (a>=end) continue;
      const last=run.contacts.at(-1);
      if (last && last[1]>=a) last[1]=Math.max(last[1],end);
      else run.contacts.push([a,end]);
    }
  }
  const changes = run.learned.credit ? run.learned.frames.filter(f=>f.contacts_closed?.length)
    : run.reserved?.frames.filter(f=>f.decision && f.decision.index!==f.decision.forecast.proposal) ?? [];
  $('jumpPlan').textContent=run.learned.credit?'下次过站结算':'下次调整';
  if (distributedReplay) {
    const histories=Object.values(run.learned.members).map(m=>m.frames);
    const jumpTo=(id,matches)=>{
      const events=run.learned.frames.filter((f,i)=>i && matches(histories.map(h=>h[i].decision)));
      $(id).hidden=!events.length;
      $(id).onclick=()=>{
        const next=events.find(f=>f.seconds>times[+$('moment').value])??events[0];
        seekMoment(times.indexOf(next.seconds));
      };
    };
    jumpTo('jumpConflict',entries=>entries.some(d=>Object.values(d.excluded).includes('claimed')));
    jumpTo('jumpRadio',entries=>entries.filter(d=>d.valid[1]).length>1);
  }
  const penalties=pair.baseline.members ? strategies.flatMap(k=>pair[k].frames.filter(f=>deductions(f).length).map(f=>f.seconds)).sort((a,b)=>a-b) : [];
  $('nextPenalty').hidden=!penalties.length;
  $('nextPenalty').onclick=()=>{
    const next=penalties.find(t=>t>times[+$('moment').value])??penalties[0];
    seekMoment(times.indexOf(next));
  };
  $('jumpPlan').hidden = !changes.length;
  $('jumpPlan').onclick = () => {
    const current = times[+$('moment').value];
    const next = changes.find(f=>f.seconds>current) ?? changes[0];
    seekMoment(times.indexOf(next.seconds));
  };
  $('moment').max = times.length-1;
  $('moment').value = times.length-1;
  $('endTime').textContent = times.at(-1)+' s';
  series = {};
  for (const id of survey ? ['delivered','storage','charge'] : ['charge','angle']) {
    series[id] = strategies.map(k => run[k].frames.map(f => ({t:f.seconds,value:metrics[id](f)})));
  }
  if (pair.learned.members) setChargeSeries();
  draw();
}

function setChargeSeries() {
  const records = run.baseline.members
    ? strategies.map(k=>run[k].members[$('socMember').value])
    : [run.baseline,run.learned.members.A,run.learned.members.B];
  series.charge = records.map(record=>record.frames.map(f=>({t:f.seconds,value:100*f.soc})));
}
$('socMember').onchange=()=>{setChargeSeries();draw();};

let closeAttitude;
function setDownload(data) {
  if (url) URL.revokeObjectURL(url);
  const link=$('download');
  if(data.task==='momentum' || data.task==='autonomy'){
    url=null;
    link.href=api+'/archives/'+data.id+'/'+data.task+'.zip';
    link.download='v5-'+data.task+'-'+data.id+'.zip';
    link.textContent='导出策略与全部原始帧（ZIP）';
    return;
  }
  link.textContent='导出评估与原始帧（JSON）';
  url = URL.createObjectURL(new Blob([JSON.stringify(data)],{type:'application/json'}));
  $('download').href = url;
  $('download').download = 'v5-'+(data.task??'pointing')+'-'+data.id+'.json';
}

function linkMomentumTraining(){
  const link=$('acOrigin');
  if(!link || link.hasAttribute('href')) return;
  if(!experiments.some(x=>x.id===link.dataset.source && x.task==='momentum' && !x.frozen)) return;
  link.href='?archive='+link.dataset.source;
  link.target='_blank';
  link.rel='noopener';
  link.title='查看原训练归档与原始帧';
  link.setAttribute('aria-label',link.title+'，'+link.textContent);
  link.textContent+=' ↗';
}

function showAttitude(data) {
  archiveId=data.id;
  distributedReplay=false;
  $('result').classList.remove('team','paired','distributed');
  $('result').hidden=false;
  $('repeat').hidden=!enabled;
  $('fleetComparison').hidden=$('solverField').hidden=$('resourceLevel').hidden=$('courseBands').hidden=true;
  $('newSeed').type='text';
  $('newSeed').inputMode='text';
  $('newSeed').value=(data.seed+2000)%1000001;
  $('repeatStatus').textContent=data.task==='momentum'?'权重和扰动强度固定。输入 1～10 个新种子，用逗号隔开。':(data.task==='robust_attitude'?'冻结策略、目标与扰动强度。':'冻结姿控策略和目标。')+'单个种子复评 10 组，或用逗号指定 2 至 10 组。';
  $('scoreLabel').textContent='训练回报 · '+data.training.length+' 轮';
  $('scores').setAttribute('aria-label','姿控策略逐轮累计奖励');
  plot('scores',[data.training.map((value,t)=>({value,t}))],null);
  const origin='训练种子 '+data.training_seed;
  if(data.task==='momentum' && data.policy_source){
    const link=document.createElement('a');
    link.id='acOrigin';
    link.textContent=origin;
    link.dataset.source=data.policy_source;
    const label=data.target_source==='custom'?'新目标复评':'独立复评';
    $('summary').replaceChildren(link,' · '+label+' '+data.cases.length+' 组 · 每组 '+data.mission.duration_s+' 秒');
    linkMomentumTraining();
  }else{
    $('summary').textContent=data.task==='momentum'?
      origin+' · 初评 · 每组 '+data.mission.duration_s+' 秒':
      origin+' · 每轮 '+data.mission.duration_s+' 秒 · '+(data.policy_source?'独立复评':'初评')+' '+data.seed;
  }
  setDownload(data);
  closeAttitude=mountAttitude(data,row);
}

let displayedAutonomy=null;
// Scroll within the replay without changing the archive bookmark or its raw frame.
function focusPanel(panel,control){
  control?.focus({preventScroll:true});
  panel.scrollIntoView({block:'start'});
}
$('vaToReport').onclick=()=>focusPanel($('vaReport'),$('vaSummary'));
$('vaToReplay').onclick=()=>focusPanel($('vaReplay'),$('vaTitle'));
$('goRepeat').onclick=()=>{
  const panel=$('repeat');
  const first=[...panel.querySelectorAll('h2,summary,select:enabled,input:enabled')].find(el=>el.getClientRects().length);
  focusPanel(panel,first);
};
function showAutonomy(data){
  displayedAutonomy=data;
  $('vaSettings').open=false;
  distributedReplay=false;
  archiveId=data.policy_source||data.id;
  $('result').classList.remove('team','paired','distributed');
  $('result').hidden=false;
  $('repeat').hidden=!enabled;
  $('fleetComparison').hidden=$('solverField').hidden=$('resourceLevel').hidden=$('courseBands').hidden=true;
  $('newSeed').type='text';
  $('newSeed').inputMode='text';
  $('newSeed').value=(data.seed+2000)%1000001;
  autonomous.teamHint();
  const curve=data.energy?autonomous.energyCurve(data.energy):data.joint?data.joint.history.map(r=>r.objective):data.training;
  $('scoreLabel').textContent=(data.energy?'训练集内净收益 · '+(2*(data.energy.history[0].energy.blocks??1))+' h':data.joint?'协同训练净收益':'训练回报')+' · '+curve.length+' 轮';
  $('scores').setAttribute('aria-label',data.energy?'训练样本中改变充电选择带来的净收益':data.joint?'逐轮相对原分层的训练净收益，含时间和能耗代价':'PPO 逐轮累计奖励');
  plot('scores',[curve.map((value,t)=>({value,t}))],null);
  const parent=data.energy?data.energy.source:data.joint?data.joint.source:data.policy_source;
  const origin=document.createElement(parent?'a':'span');
  origin.textContent=data.energy?'能源训练种子 '+data.energy.training_seed:data.joint?'协同训练种子 '+data.joint.training_seed:'训练种子 '+data.training_seed;
  if(parent) origin.href='?archive='+parent;
  $('summary').replaceChildren(origin,' · BSK-RL '+data.packages['bsk-rl']);
  setDownload(data);
  closeAttitude=autonomous.mount(data,request);
}
function restoreSetup(data) {
  $('task').value=data.task??'pointing';
  if (data.task==='distributed') $('fleetSize').value=data.fleet_size;
  if (data.task==='cooperative') $('course').value=data.policy?.format==='v5-cooperative-3'
    ?'feedback':data.policy?.format==='v5-cooperative-2'?'resource':'standard';
  configureTask(isAttitude(data.task),isAttitude(data.task)?data.mission.target_deg:null,data.mission?.uncertainty,data.policy?.mission?.targets_deg??data.mission?.targets_deg);
  if(data.task==='momentum') {
    $('acFirstWheel').value=data.wheel_profile;
    $('acCost').value=data.settings.handover_cost??2;
    $('acTrainingLaw').value=data.settings.dynamic_cost?'rlad':data.settings.handover_cost?'rlac':data.settings.autonomous_switching?'rla':data.settings.joint_allocation?'joint':'rods';
    $('acActuators').value=data.settings.steering_reserve?'reserve':data.settings.adaptive_slew?'adaptive':data.settings.mixed_platforms || data.settings.autonomous_switching?'pair':'wheels';
  }
  if(data.task==='autonomy') autonomous.setup(data.training_settings);
  $('episodes').value=data.training.length;
  if(data.task!=='autonomy') $('steps').value=data.task==='momentum'?data.policy.mission.leg_steps:data.steps;
  $('seed').value=data.training_seed??data.seed;
  if(!legacy) $('task').onchange();
}

function show(data,against=data.delivery?'original':data.reserved?'learned':'baseline',peer=null) {
  const exampleUrl = new URL(location.href);
  if (data.task==='autonomy' || ['cmg-slew','rl-a','rl-a-cost','rl-a-benefit'].includes(exampleUrl.searchParams.get('example'))) {
    exampleUrl.searchParams.delete('example');
    window.history.replaceState(null,'',exampleUrl);
  }
  if (displayedAutonomy && displayedAutonomy.id!==data.id) {
    const address=new URL(location.href);
    for (const name of ['sample','frame','series','against','scope','team']) address.searchParams.delete(name);
    if(address.hash==='#vaTeam')address.hash='';
    address.searchParams.set('archive',data.id);
    window.history.replaceState(null,'',address);
  }
  closeAttitude?.();
  closeAttitude=null;
  const attitude=isAttitude(data.task);
  assignRepeat(data);
  $('acProfile').hidden=!['robust_attitude','momentum'].includes(data.task);
  $('acWheel').value=data.wheel_profile??'normal';
  displayedAutonomy=null;
  const auto=data.task==='autonomy';
  autonomous.prepare(data);
  $('acExpand').hidden=false;
  for(const id of ['hint','cadence']){
    $(id).dataset.draft=$(id).textContent;
    delete $(id).dataset.replay;
  }
  compactTraining();
  for(const id of ['missionReplay','missionReport','missionRules']) $(id).hidden=attitude||auto;
  for(const id of ['acReplay','acReport','acRules']) $(id).hidden=!attitude;
  if (auto) return showAutonomy(data);
  if (attitude) return showAttitude(data);
  const primary = data.reserved ? 'reserved' : 'learned';
  strategies[1] = primary;
  distributedReplay=data.task==='distributed';
  $('solverField').hidden=!distributedReplay;
  $('priorityRules').hidden=!data.delivery;
  if (data.delivery) {
    $('priorityRules').textContent=data.delivery.format==='v5-delivery-1'
      ? '初版交付优化在接收容量受限时，获下传权的卫星立即发送。新复评会先核对后续时段能否容纳待传数据和新影像。'
      : priorityHelp;
  }
  $('solverMode').value=data.delivery?'delivery':data.benchmark?'solve':'standard';
  if (archiveId!==data.id) {
    $('solverScope').value='case';
    $('lossDetail').open=false;
    $('deliveryDetail').open=false;
  }
  const fleet=data.task==='cooperative' || distributedReplay;
  if (!fleet) $('shadeRule').textContent='阴影表示决策时地面站可见。';
  const members=Object.keys(data.learned.members??{});
  $('coordination').hidden=$('distributedRules').hidden=$('distributedScore').hidden=!distributedReplay;
  $('result').classList.toggle('distributed',distributedReplay);
  const paired=fleet && !!data.baseline.members;
  const feedback=distributedReplay || (fleet && data.policy?.format==='v5-cooperative-3');
  const course=feedback || (fleet && data.policy?.format==='v5-cooperative-2');
  $('courseRules').hidden=!course || distributedReplay;
  const dynamic=data.task==='dynamic';
  $('teamRules').hidden = !fleet || distributedReplay;
  $('fleetComparison').hidden = !fleet || distributedReplay;
  $('dispatchRules').hidden = !paired || distributedReplay;
  $('socMember').hidden = !paired;
  if (fleet) $('socMember').replaceChildren(...members.map(n=>new Option(n+' 星',n)));
  $('fleetBaseline').value = 'v4_dispatch';
  $('pressure').replaceChildren(...Object.entries(resources).map(([key,[name,extra]])=>
    new Option(name+' · '+({10:4,30:8,60:12}[data.steps]+extra)+' 个目标',key)));
  $('pressure').value=data.pressure??'normal';
  updateResources();
  $('socMember').value = 'A';
  $('result').classList.toggle('team',fleet);
  $('result').classList.toggle('paired',paired);
  $('chargeTitle').textContent='荷电状态（%）';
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
  $('reserveRules').hidden = !data.reserved;
  $('forecast').hidden = !data.reserved && !feedback;
  $('feedbackRules').hidden = !feedback || distributedReplay;
  if (data.reserved) $('choiceTitle').textContent = '过站预测与调度依据';
  $('fixedCatalog').hidden = $('fixedBaseline').hidden = dynamic || fleet;
  $('ppoRules').hidden = !ppo || dynamic;
  $('extendedRules').hidden = !data.mission?.pretraining;
  $('batchRule').hidden = ppo || fleet;
  strategies[0] = against;
  labels[0] = peer ? peer.training.length+' 轮' : against==='p2'?'P2':against==='p1'?'P1':joint?'传统':'基准';
  labels[1] = peer ? data.training.length+' 轮' : ppo?'P3':joint?'P2':'学习';
  $('compareBox').hidden = $('choices').hidden = $('jointRules').hidden = !joint;
  if(dynamic) {
    labels[0] = against==='learned'?'原 P4':against==='p3'?'P3 事件':'P3';
    labels[1] = data.reserved?'P4 预留':'P4';
    $('jointRules').hidden = true;
  }
  if (fleet) {
    if (paired) {
      $('compareBox').hidden=!(data.previous || data.initial || data.benchmark);
      $('against').replaceChildren(new Option(distributedReplay?'集中式 PPO':'传统调度','baseline'));
      if (data.delivery) $('against').add(new Option('原分布式 PPO · 同权重','original'),0);
      if (data.previous) $('against').add(new Option(feedback?'资源课程 PPO':'原 PPO','previous'));
      if (data.initial) $('against').add(new Option(distributedReplay?'分布式 · 训练前':'反馈 PPO · 训练前','initial'));
      if (data.benchmark) {
        $('against').add(new Option('传统调度','traditional'));
        $('against').add(new Option('求解器 · 收益优先','planner'));
        $('against').add(new Option('求解器 · 交付数优先','quantity'));
      }
    }
    labels[0]=against==='initial'?'训练前':against==='previous'?(feedback?'课程 PPO':'原 PPO'):paired?'传统':'P4 单星';
    labels[1]=feedback?'反馈 PPO':course?'课程 PPO':paired?'PPO':'P5 双星';
    $('choices').hidden=false;
    $('choiceTitle').textContent='协同分派与下传预约';
    if (distributedReplay) {
      labels[0]=({original:'原分布式',initial:'训练前',traditional:'传统',planner:'收益方案',quantity:'数量方案'})[against]??'集中式';
      labels[1]=data.delivery?'交付优化':against==='initial'?'训练后':'分布式';
      $('choiceTitle').textContent='星间消息与下传预约';
    }
  }
  $('against').value=against;
  $('against').onchange=async ()=>{
    const i=$('sample').value,t=times[+$('moment').value],seed=$('newSeed').value;
    const choice = $('against').value;
    const member=$('socMember').value, pressure=$('pressure').value, mode=$('solverMode').value;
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
    if (paired) {
      $('socMember').value=member;
      $('pressure').value=pressure;
      $('solverMode').value=mode;
      updateResources();
    }
    $('newSeed').value=seed;
    $('sample').value=i;
    $('sample').onchange();
    seekMoment(times.findLastIndex(v=>v<=t));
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
  $('newSeed').type = (dynamic || fleet) ? 'text' : 'number';
  $('newSeed').inputMode = (dynamic || fleet) ? 'text' : 'numeric';
  $('newSeed').value = (data.seed + ((data.mission?.pretraining || fleet) ? 2000 : 100)) % 1000001;
  $('repeatStatus').textContent = (dynamic || fleet) ? '单个种子复评 10 组。指定工况可输入 2 至 10 个种子，用逗号分隔。' : '沿用当前策略和时长，另存 10 组评估。';
  const samples = [data,...(data.holdouts??[])].map(s=>({...s}));
  if (data.benchmark) for (const p of samples) {
    p.batchEvaluation=data.evaluation;
    p.quantity=p[p.benchmark.quantity_plan];
  }
  // Permit a one-click change of load without changing the held-out missions.
  const reuseSamples=paired && samples.length>1 && !!data.policy_source;
  if (reuseSamples) {
    const defaultBatch=samples.length===10 && samples.every((s,i)=>s.seed===data.seed+(i?30+i:0));
    $('newSeed').value=defaultBatch?data.seed:samples.map(s=>s.seed).join(',');
  }
  if (peer) [peer,...peer.holdouts].forEach((s,i)=>{samples[i][against]=s.learned;});
  targets = data.mission?.targets;
  survey = data.task==='survey'||!!targets;
  $('targetRules').hidden = $('ledger').hidden = !targets;
  $('ledger').open = !distributedReplay && !data.case?.pressure;
  $('surveyRules').hidden = !!targets || !survey;
  const summary = data.evaluation && {...data.evaluation};
  if (peer) summary[against]=peer.evaluation.learned;
  if ((joint && (data.reserved || against!=='baseline')) || against==='previous' || against==='initial' || (data.benchmark && against!=='baseline')) {
    const gains=samples.map(p=>p[primary].score-p[against].score);
    summary.wins=gains.filter(v=>v>1e-9).length;
    summary.losses=gains.filter(v=>v< -1e-9).length;
    summary.ties=gains.length-summary.wins-summary.losses;
    summary.mean_gain=gains.reduce((a,b)=>a+b,0)/gains.length;
  }
  $('replay').textContent = distributedReplay?'P5.2 · '+fleetName(data.fleet_size)+'协同回放':paired?'P5.1 · 双星调度对照回放':tasks[data.task??'pointing']+'回放'+(ppo?' · '+data.training.length+' 轮':'');
  $('comparison').textContent = (data.pressure?resources[data.pressure][0]+' · ':'')+samples.length+(distributedReplay?' 组同初态对照':paired?' 组双星同初态对照':fleet?' 组同任务对照':' 组同初态评估');
  $('outcome').textContent = summary
    ? (paired?labels[1]+' 对 '+labels[0]+' · 累计奖励 · ':joint?labels[1]+' 对 '+labels[0]+' · ':'')+summary.wins+' 胜 · '+summary.ties+' 平 · '+summary.losses+' 负　平均分差 '+summary.mean_gain.toFixed(3)
    : '单组归档';
  for (const id of ['deliveryPlot','storagePlot','metrics']) $(id).hidden = !survey;
  for (const id of ['pointingRules','pointingPlot']) $(id).hidden = survey;
  if (survey) {
    const comparison = (title,format) => row([title,...strategies.map(k => format(summary[k]))]);
    $('statistics').replaceChildren(
      ...(targets ? [
        comparison('任务完成率',s => (100*s.completion).toFixed(2)+'%'),
        comparison('高优先级完成率',s => (100*s.high_completion).toFixed(2)+'%'),
        ...(fleet ? [comparison('重复观测率',s=>(100*s.duplicate_rate).toFixed(2)+'%')]:[]),
        comparison('平均累计奖励',s => s.score.toFixed(paired?4:2)),
        ...(!fleet && data.learned.image_score != null ? [row(['平均首次成像分（单列）',...strategies.map(k =>
          (samples.reduce((sum,s) => sum+s[k].image_score,0)/samples.length).toFixed(2))])] : []),
      ]:[]),
      ...(joint ? [comparison('调姿耗时（s）',s=>s.slew_s.toFixed(1)),comparison('调姿电耗（Wh）',s=>s.slew_wh.toFixed(3))]:[]),
      comparison('平均下传量（Mbit）',s => s.mean_downlinked_mbit.toFixed(1)),
      comparison('平均入库量（Mbit）',s => s.mean_collected_mbit.toFixed(1)),
      ...((dynamic || fleet) ? [row(['平均末帧积压（Mbit）',...strategies.map(k =>
        (samples.reduce((sum,s)=>sum+s[k].frames.at(-1).storage_mbit,0)/samples.length).toFixed(1))])] : []),
      ...(paired ? [row(['平均峰值积压（Mbit）',...strategies.map(k =>
        (samples.reduce((sum,s)=>sum+peakBacklog(s[k].members),0)/samples.length).toFixed(1))])] : []),
      ...(fleet ? members.map(n=>comparison(n+' 星平均末帧电量',s=>s.satellites[n]?(100*s.satellites[n].end_soc).toFixed(2)+'%':'—')):[]),
      ...(targets && !fleet ? [row(['平均末帧电量',...strategies.map(k =>
        (100*samples.reduce((sum,s) => sum+s[k].frames.at(-1).soc,0)/samples.length).toFixed(2)+'%')])] : []),
      ...(paired ? members.map(n=>comparison(n+' 星最低电量',s=>(100*s.satellites[n].minimum_soc).toFixed(2)+'%'))
        : [comparison('最低荷电状态',s => (100*s.minimum_soc).toFixed(1)+'%')]),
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
  if (fleet) $('headings').replaceChildren(...row(['星号','动作','可见站','已传 Mbit','积压 Mbit','电量'],'th').children);
  $('sample').replaceChildren(...samples.map((s,i) => {
    const gain = s[primary].score-s[against].score;
    return new Option('种子 '+s.seed+' · 分差 '+(gain>0?'+':'')+gain.toFixed(2),i);
  }));
  $('sample').onchange = () => {
    const current=samples[+$('sample').value];
    if(distributedReplay || address.searchParams.has('archive')) {
      address.searchParams.set('archive',archiveId);
      address.searchParams.set('sample',current.seed);
      address.searchParams.delete('t');
      if (distributedReplay && against!==(data.delivery?'original':'baseline')) address.searchParams.set('compare',against);
      else address.searchParams.delete('compare');
      window.history.replaceState(null,'',address);
    }
    selectRun(current);
  };
  $('result').hidden = false;
  const smooth = data.training.length >= 300;
  const grouped=smooth && feedback;
  const heading = grouped ? '训练回报 · 各档近 20 轮均值' : smooth ? '训练回报 · 近 20 轮均值' : '训练回报';
  $('scoreLabel').textContent = heading;
  $('scores').setAttribute('aria-label',heading);
  // Never average rewards across a change in target count or receiver time.
  const segments=grouped ? Object.keys(resources).map(key=>({
    key,count:data.policy.curriculum.filter(c=>c.profile===key).length
  })) : [{count:data.training.length}];
  $('courseBands').hidden=!grouped;
  $('courseBands').replaceChildren();
  let offset=0;
  const shades=[];
  const curves=segments.map(({key,count},i)=>{
    const start=offset;
    offset+=count;
    if (grouped) {
      const name=document.createElement('span');
      name.style.flex=count+' 1 0';
      name.textContent=resources[key][0].slice(0,2);
      name.title=resources[key][0]+' · 第 '+(start+1)+'–'+offset+' 轮';
      $('courseBands').append(name);
      if (i%2===1) shades.push([start-0.5,offset-0.5]);
    }
    let total=0;
    return data.training.slice(start,offset).map((v,j)=>{
      total+=v-(j>=20?data.training[start+j-20]:0);
      return {t:start+j,value:smooth?total/Math.min(j+1,20):v};
    });
  });
  plot('scores',curves,null,shades);
  const trainingSeed = data.training_seed ?? data.seed;
  $('summary').textContent = '训练种子 '+(trainingSeed+1)+'–'+(trainingSeed+data.training.length)+' · '+data.training.length+' 轮 · 每轮 '+data.steps+' 分钟 · 单轮回报 '+Math.min(...data.training).toFixed(2)+' 至 '+Math.max(...data.training).toFixed(2);
  if(dynamic) {
    const {levels}=data.policy.curriculum;
    $('summary').textContent+=' · 三级课程 '+[0,1,2].map(k=>levels.filter(l=>l===k).length).join(' / ')+' 轮';
    $('repeatStatus').textContent='冻结 P4 与 P3 权重，在 10 条新轨道上复评。';
  }
  if (fleet) {
    $('summary').textContent+=' · PPO 沿用 '+data.policy.p4.episodes+' 轮 P4 模型';
    if (course) {
      const counts=Object.keys(resources).map(k=>data.policy.curriculum.filter(c=>c.profile===k).length);
      $('summary').textContent+=' · 常规至高度受限各 '+counts.join(' / ')+' 轮';
      if (grouped) $('summary').textContent+=' · 各档任务数量和窗口不同，回报按档比较';
      if (distributedReplay) $('summary').textContent+=data.policy.central.source?' · 沿用同条件 P5.1 集中式模型':' · 集中式与分布式使用相同训练工况';
      else if (data.previous) $('summary').textContent+=' · 传统调度和'+(feedback?'资源课程':'原')+' PPO 来自同工况归档';
      else if (paired && data.policy_source) $('summary').textContent+=feedback?' · 未找到同工况的资源课程归档':' · 未匹配到同模型、同种子和同档位的原 PPO 归档，仅对照传统调度';
      if (data.initial) $('summary').textContent+=' · 训练前对照沿用相同规则和初始权重';
    }
    $('repeatStatus').textContent=(reuseSamples?'保留原种子可切换工况对照。':'冻结 PPO 权重。')+'单个种子复评 10 组，或用逗号分隔指定工况。';
  }
  setDownload(data);
  const requested = address.searchParams.get('sample');
  const index = requested ? samples.findIndex(s=>String(s.seed)===requested) : 0;
  $('sample').value = Math.max(0,index);
  $('sample').onchange();
}

$('moment').oninput = draw;
$('moment').onchange = saveMoment;
function peakBacklog(members) {
  const histories=Object.values(members).map(m=>m.frames);
  let peak=0;
  for(let i=1;i<histories[0].length;i++) {
    const samples=histories.map(h=>h[i].storage_samples_mbit);
    for(let j=0;j<samples[0].length;j++) peak=Math.max(peak,samples.reduce((s,a)=>s+a[j],0));
  }
  return peak;
}
for (const id of Object.keys(metrics)) $(id).onclick = e => {
  const r = $(id).getBoundingClientRect();
  const t = ((e.clientX-r.left)*600/r.width-5)/590*times.at(-1);
  seekMoment(times.reduce((best,v,i) => Math.abs(v-t)<Math.abs(times[best]-t)?i:best,0));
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

function momentumArchiveName(a) {
  const targets=a.targets_deg || [];
  const first=targets[0] || [];
  const axes=['滚转','俯仰','偏航'];
  const nonzero=first.flatMap((deg,i)=>deg?[axes[i]+' '+deg+'°']:[]);
  const angle=nonzero.length>1?first.join(' / ')+'°':nonzero[0]||'零姿态';
  const target=!targets.length?'':(targets.length>1?targets.length+' 个目标 · '+angle+' 起':angle)+' · ';
  const quick=a.cruise_mode==='cruise-v1'?'CMG 快速转向（初版）':'CMG 快速转向';
  const mode=!a.include_cmg?'仅飞轮':a.cruise_steering?quick:a.steering_reserve?'CMG 余量优先':
    a.adaptive_slew?'CMG 自适应':a.governed?'CMG 固定':'CMG 不限速';
  const trial=a.frozen?(a.new_targets?'新目标复评 ':'复评 ')+a.seed+
    (a.sample_count>1?' 等 '+a.sample_count+' 组':''):'训练 '+a.training_seed;
  return (a.dynamic_cost?'RL-A · 动态计分（基础 '+a.handover_cost+' 分）· ':a.handover_cost?'RL-A · 每次扣 '+a.handover_cost+' 分 · ':a.autonomous_switching?'RL-A · ':'')+target+mode+(a.joint_allocation?' 联合':'')+(a.brake_wheels?' · 飞轮提前制动':'')+
    ' · '+trial+' · '+(a.wheel_profile==='preloaded'?'高预载':'常规')+
    ' · '+a.duration_s+' s'+(a.frozen?' · 训练 '+a.training_seed:'')+' · '+a.episodes+' 轮';
}

// Search the option labels already in memory. Keep the active replay and
// training source unchanged until the user selects a different archive.
let filterState;
const archiveText=s=>s.normalize('NFKC').toLowerCase().replace(/[-·\s]/g,'');
function describeArchive(){
  const select=$('history');
  select.title=select.value?select.selectedOptions[0].text:'';
}
function matchArchives(){
  const select=$('history');
  const tokens=$('findArchive').value.trim().split(/\s+/).map(archiveText).filter(Boolean);
  if(!tokens.length){
    select.replaceChildren(...filterState.groups);
    select.value=filterState.active;
    $('matchCount').textContent='';
    return;
  }
  const matches=filterState.entries.filter(e=>tokens.every(t=>e.key.includes(t)));
  const prompt=new Option(matches.length?'选择匹配的归档':'没有匹配的归档','');
  prompt.disabled=true;
  // Native select popups do not consistently honor hidden on an option.
  const result=document.createDocumentFragment();
  result.append(prompt);
  let group=null;
  for(const {option,section} of matches){
    if(section && group?.label!==section){
      group=document.createElement('optgroup');
      group.label=section;result.append(group);
    }
    (section?group:result).append(option.cloneNode(true));
  }
  select.replaceChildren(result);
  select.value=matches.some(x=>x.option.value===filterState.active)?filterState.active:'';
  $('matchCount').textContent=matches.length+' 条';
}
function closeSearch(selected){
  if(!filterState)return;
  const select=$('history');
  select.replaceChildren(...filterState.groups);
  select.value=selected??filterState.active;
  describeArchive();
  filterState=null;
  $('findArchive').hidden=true;$('findArchive').value='';
  $('matchCount').textContent='';
  $('toggleSearch').textContent='查找';$('toggleSearch').setAttribute('aria-expanded','false');
}
$('toggleSearch').onclick=()=>{
  if(filterState){closeSearch();return}
  const select=$('history'),search=$('findArchive');
  const entries=Array.from(select.options).filter(o=>o.value).map(option=>{
    const section=option.closest('optgroup')?.label;
    return {option,section,key:archiveText([section,option.text,option.value].join(' '))};
  });
  filterState={active:select.value,groups:Array.from(select.children),entries};
  $('toggleSearch').textContent='收起';$('toggleSearch').setAttribute('aria-expanded','true');
  search.hidden=false;search.focus();
};
$('findArchive').oninput=()=>{matchArchives();describeArchive()};
$('findArchive').onkeydown=e=>{
  if(e.isComposing)return;
  if(e.key==='Escape'){e.preventDefault();closeSearch();$('toggleSearch').focus()}
  if(e.key==='Enter'){e.preventDefault();$('history').focus()}
};

async function historyList(selected) {
  closeSearch();
  const items = await request('/archives');
  experiments=items;
  autonomous.catalog(items);
  linkMomentumTraining();
  $('library').hidden = items.length===0;
  // Keep the model and the replay seeds visible even in a narrow closed select.
  // The picker groups records only. Model matching still uses the full timeline.
  const training='P5.2 · 分布式训练';
  const groups=new Map([...'ABCDEF'].map(k=>[autonomous.title(k),null]).concat([[tasks.momentum,null],['鲁棒姿态控制',null],['姿态机动与精稳指向',null],[training,null]])), previous=[];
  for (const a of items) {
    const date = new Date(a.created_ms).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
    if(a.task==='autonomy'){
      const category=autonomous.title(a.stage);
      if(!groups.get(category)){
        const group=document.createElement('optgroup');
        group.label=category;groups.set(category,group);
      }
      const label=autonomous.archiveLabel(a);
      groups.get(category).append(new Option(label+' · '+date,a.id));
      continue;
    }
    if (isAttitude(a.task)) {
      const category=tasks[a.task];
      if (!groups.get(category)) {
        const group=document.createElement('optgroup');
        group.label=category;
        groups.set(category,group);
      }
      const label=a.task==='momentum'?momentumArchiveName(a):
        (a.task==='robust_attitude'?(a.wheel_profile==='preloaded'?'高预载':'常规轮速'):'姿控')+' · 训练 '+a.training_seed+(a.frozen?' · 复评 '+a.seed:'')+' · '+a.episodes+' 轮 · '+a.steps*4+' s';
      groups.get(category).append(new Option(label+' · '+date,a.id));
      continue;
    }
    if (a.task==='distributed') {
      const fleet=fleetName(a.fleet_size), pressure=resources[a.pressure??'normal'][0];
      const immediate=a.delivery==='v5-delivery-1';
      const category=immediate?'交付优化初版':a.delivery?'交付优化':a.solver?'优化基准':'复评';
      const group=a.frozen ? 'P5.2 · '+fleet+category+' · '+pressure : training;
      if (!groups.get(group)) {
        const heading=document.createElement('optgroup');
        heading.label=group;
        groups.set(group,heading);
      }
      const label=a.frozen ? fleet+' '+pressure+(a.delivery?' · 交付优化 ':a.solver?' · 基准 ':' · 复评 ')+a.seed+' · 训练 '+a.training_seed : fleet+' · 训练 '+a.seed;
      groups.get(group).append(new Option(label+(immediate?' · 初版':'')+' · '+a.episodes+' 轮 · '+a.steps+' 分钟 · '+a.sample_count+' 组 · '+date,a.id));
      continue;
    }
    const task = a.task==='cooperative'?'P5 双星 · '+a.episodes+' 轮':a.task==='dynamic'?(a.reserved?'P4 预留 · '+a.sample_count+' 组':'P4')+' · '+a.episodes+' 轮':a.task==='ppo'?'P3 '+a.episodes+' 轮':a.task==='joint'?'联合调度':a.task==='targets'?'多目标':a.task==='survey'?'观测数传':'指向充电';
    const seedLabel = a.frozen && a.training_seed!=null
      ? '训练 '+a.training_seed+' · 复评 '+a.seed : (a.frozen?'复评 ':'种子 ')+a.seed;
    const title=a.comparison==='v4_dispatch'?'P5.1 '+(a.feedback?'反馈 PPO '+a.episodes+' 轮 · ':a.course?(a.frozen?'课程 PPO · ':'课程训练 · '):'原 PPO · ')+resources[a.pressure??'normal'][0]+' · '+a.sample_count+' 组':task;
    previous.push(new Option(title+' · '+seedLabel+' · '+date,a.id));
  }
  const byType=[...groups.values()].filter(Boolean);
  if (byType.length && previous.length) {
    const other=document.createElement('optgroup');
    other.label='其他训练与评估';
    other.append(...previous);
    byType.push(other);
  }
  $('history').replaceChildren(...(byType.length ? byType : previous));
  if (selected) $('history').value = selected;
  describeArchive();
  matchP4();
}

function lock(busy) {
  for (const el of $('setup').elements) el.disabled = busy;
  $('history').disabled = busy;
  $('toggleSearch').disabled=$('findArchive').disabled=busy;
  $('newSeed').disabled = busy;
  $('fleetBaseline').disabled = busy;
  $('solverMode').disabled = busy;
  $('pressure').disabled = busy;
  $('evaluate').disabled = busy || !enabled;
  $('task').disabled = busy || legacy;
  $('train').disabled = busy || !enabled;
  for (const input of $('acAngles').querySelectorAll('input')) input.disabled=busy || !isAttitude($('task').value) || $('task').value==='momentum';
  for (const input of $('acNoiseFields').querySelectorAll('input')) input.disabled=busy || !['robust_attitude','momentum'].includes($('task').value);
  lockSequence(busy);
  autonomous.lock(busy);
  $('acCompareDrive').disabled=busy || !enabled;
  $('acWheel').disabled=busy;
}

$('history').onchange = async () => {
  closeSearch($('history').value);
  describeArchive();
  lock(true);
  try {
    const data = await request('/archives/'+$('history').value);
    if(data.task==='autonomy'||$('task').value==='autonomy'||isAttitude(data.task) || isAttitude($('task').value)) restoreSetup(data);
    show(data);
    $('status').textContent = '已载入归档 · BSK-RL '+(data.version??data.packages?.['bsk-rl']);
  } catch (err) {
    $('result').hidden = true;
    compactTraining(false);
    $('status').textContent = err.message;
  } finally {lock(false)}
};

function matchP4() {
  const local=$('task').value==='distributed';
  $('sizeBox').hidden=!local;
  $('courseBox').hidden=local;
  const team = local || $('task').value==='cooperative';
  $('p4Reference').hidden=!team;
  if(!team) return;
  const matches=experiments.filter(x=>x.task==='dynamic' && !x.frozen &&
      x.steps===+$('steps').value && x.seed===+$('seed').value).sort((a,b)=>b.episodes-a.episodes);
  const key=[$('steps').value,$('seed').value].join('/');
  const previous=$('p4Ref').value;
  $('p4Ref').replaceChildren(...matches.map(x=>new Option('沿用 '+x.episodes+' 轮 · '+new Date(x.created_ms).toLocaleString('zh-CN'),x.id)),
    new Option('新训 P4 · 与协同训练轮数相同',''));
  if ($('p4Ref').dataset.key===key && [...$('p4Ref').options].some(o=>o.value===previous)) $('p4Ref').value=previous;
  $('p4Ref').dataset.key=key;
}
$('seed').oninput=matchP4;
$('acCompareDrive').onclick=()=>{
  if(!['robust_attitude','attitude'].includes($('task').value))return;
  if($('acExpand').getAttribute('aria-expanded')==='false')$('acExpand').click();
  for(const field of $('acAngles').querySelectorAll('input')) if(!field.reportValidity()) return;
  const target=attitudeTarget(), steps=$('steps').value, episodes=$('episodes').value;
  const noisy=$('task').value==='robust_attitude';
  const noise=noisy?attitudeNoise():{attitude_sigma_deg:0,gyro_sigma_dps:0,disturbance_mnm:0};
  const profile=noisy && !$('acProfile').hidden?$('acWheel').value:'normal';
  $('task').value='momentum';
  $('task').onchange();
  $('acActuators').value='adaptive';
  $('acTrainingLaw').value='rods';
  $('acCost').value=2;
  $('acFirstWheel').value=profile;
  $('steps').value=steps;
  $('episodes').value=episodes;
  configureTask(true,null,noise,[[target.roll_deg,target.pitch_deg,target.yaw_deg]]);
  $('acTargetSetup').open=true;
  document.querySelector('#acTargets input').focus();
};
$('task').onchange = () => {
  const attitude=isAttitude($('task').value);
  configureTask(attitude);
  if ($('task').value!=='autonomy') autonomous.setup();
  matchP4();
  const dynamic=$('task').value==='dynamic';
  const ppo = dynamic || $('task').value==='ppo';
  const local=$('task').value==='distributed';
  const feedback = local || ($('task').value==='cooperative' && $('course').value==='feedback');
  $('cadence').textContent=dynamic?'BSK-RL · 事件驱动，最长 60 秒':'BSK-RL · 每 60 秒决策一次';
  for (const option of $('episodes').options) {
    if (+option.value===60) option.hidden=option.disabled=$('task').value!=='momentum';
    else if (+option.value>30) option.hidden = option.disabled = attitude ? +option.value>300
      : +option.value===120 || (!ppo && !(feedback && +option.value===300));
  }
  if ($('episodes').selectedOptions[0]?.disabled) $('episodes').value='30';
  if ($('task').value==='autonomy') return autonomous.setup();
  if ($('task').value==='momentum'){
    $('cadence').textContent='BSK-RL · 每 4 秒决策一次 · 0.5 秒原始帧';
    // The sequence preview describes the current learning objective.
    return;
  }
  if (attitude) {
    $('cadence').textContent='BSK-RL · 每 4 秒调参 · 0.5 秒原始帧';
    $('hint').textContent=$('task').value==='robust_attitude'?'按真实姿态评估。自动匹配同目标、种子、时长和轮数的原 PPO，缺少时先训练对照。':'PPO 根据姿态误差、角速度和轮速调整增益，与固定增益姿控同初态对照。';
    return;
  }
  if (local) {
    $('cadence').textContent='BSK-RL · '+fleetName($('fleetSize').value)+'独立决策';
    $('hint').textContent='同轨相邻 4°，共享一个下传通道。每星每步广播 19 字节，与同星数集中式 PPO 对照。';
    return;
  }
  if ($('task').value==='cooperative') {
    $('cadence').textContent='BSK-RL · 双星同步决策';
    $('hint').textContent='同轨相差 4° · 共用一个下传通道。选择 P5 归档后，可用 P5.1 对照双星传统调度。';
    if ($('course').value==='resource') $('hint').textContent='从常规逐级训练至高度受限，预测共享接收容量，优先完整交付高价值任务。初评使用常规工况。';
    if (feedback) $('hint').textContent='用已结束的过站修正后续容量预测。整幅交付后，将收益分配给成像和发送动作。可训练 300 轮。';
    return;
  }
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
$('fleetSize').onchange = $('course').onchange = $('episodes').onchange = $('steps').onchange = () => { if (!legacy) $('task').onchange(); };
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
  if(displayedAutonomy) return runAutonomy(seeds);
  const body = seeds.length===1 ? {seed} : {seed,samples:seeds};
  const sequence=!$('acRepeatSequence').hidden;
  if(sequence) Object.assign(body,repeatSequence());
  if (!$('acProfile').hidden) body.wheel_profile=$('acWheel').value;
  if (!$('fleetComparison').hidden) body.comparison=$('fleetBaseline').value;
  if (distributedReplay) body.comparison='centralized';
  if (distributedReplay && $('solverMode').value!=='standard') body.with_solver=true;
  if (distributedReplay && $('solverMode').value==='delivery') body.with_delivery=true;
  if (distributedReplay || body.comparison==='v4_dispatch') body.pressure=$('pressure').value;
  lock(true);
  $('repeatStatus').textContent = (body.with_delivery?'正在对照优化前后的观测与完整交付，共 ':body.with_solver?'正在核对三种调度策略和整数规划上界，共 ':'正在用已存策略评估 ')+(body.samples?.length??(sequence?1:10))+' 组样本…';
  const poll=sequence?setInterval(async ()=>{
    try{
      const state=await request('/progress');
      if(state.busy && state.completed!=null && $('evaluate').disabled)
        $('repeatStatus').textContent='连续机动 · 已评估 '+state.completed+' / '+seeds.length*(body.include_cmg?+$('acRepeatSequence').dataset.branches:4)+' 条轨迹';
    } catch { /* Primary request reports failures. */ }
  },3000):null;
  try {
    const data = await request('/archives/'+archiveId+(sequence?'/momentum':'/evaluate'),{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)
    });
    await historyList(data.id);
    show(data);
    $('repeatStatus').textContent = '已另存复评结果 · '+(sequence?data.cases.length:1+data.holdouts.length)+' 组 · 起始种子 '+seed;
    $('status').textContent = '已复评 · 策略权重不变';
  } catch (err) {
    $('repeatStatus').textContent = err.message;
  } finally {clearInterval(poll);lock(false)}
};

async function runAutonomy(samples=null){
  const status=samples?$('repeatStatus'):$('status');
  const body={settings:autonomous.scenario(Boolean(samples)),samples:samples??[(+$('seed').value+1001)%1000001]};
  if(!samples)Object.assign(body,{training_seed:+$('seed').value,episodes:+$('episodes').value});
  else if(autonomous.teamActive())Object.assign(body,autonomous.teamRequest(displayedAutonomy));
  const rounds=body.energy?.episodes??body.joint?.episodes??body.episodes??0;
  const count=body.joint?4:3;
  const path=samples?'/archives/'+archiveId+'/autonomy':'/autonomy';
  lock(true);
  status.textContent=body.experts?'正在核对六个训练归档…':samples?'正在加载已存策略…':'正在准备示范预训练和 PPO 环境…';
  let active=true;
  const poll=setInterval(async()=>{
    try{
      const s=await request('/progress');
      if(!active || !s.busy || s.completed==null)return;
      const remaining=rounds-s.completed;
      status.textContent=remaining>0?(body.energy?'能源协同训练 · ':body.joint?'协同训练 · ':'PPO 训练 · ')+s.completed+' / '+rounds+' 轮':
        (body.joint?'四种策略':'三种策略')+'对照 · 已完成 '+(-remaining)+' / '+(count*body.samples.length)+' 条轨迹';
    } catch { /* The main request owns failures. */ }
  },2500);
  try{
    const data=await request(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    active=false;
    show(data);
    await historyList(data.id);
    $('status').textContent=autonomous.title(data.stage)+(data.energy?' · 能源协同':data.joint?' · 协同控制':data.hierarchy?' · 分层控制':'')+(samples&&!body.joint?.episodes&&!body.energy?.episodes?' · 已另存独立复评 '+samples.length+' 组':' · 训练及初评已归档');
  }catch(err){status.textContent=err.message}
  finally{active=false;clearInterval(poll);lock(false)}
}
$('setup').onsubmit = async e => {
  e.preventDefault();
  if($('task').value==='autonomy')return runAutonomy();
  const body = {task:$('task').value, seed:+$('seed').value, episodes:+$('episodes').value, steps:+$('steps').value};
  const local=body.task==='distributed';
  const attitude=isAttitude(body.task);
  if (body.task==='momentum') Object.assign(body,readSequence());
  else if (attitude) body.target=attitudeTarget();
  if (['robust_attitude','momentum'].includes(body.task)) body.uncertainty=attitudeNoise();
  if (local) body.fleet_size=+$('fleetSize').value;
  if ((local || body.task==='cooperative') && $('p4Ref').value) body.p4_id=$('p4Ref').value;
  if (body.task==='cooperative' && $('course').value==='resource') body.resource_course=true;
  if (body.task==='cooperative' && $('course').value==='feedback') body.feedback_course=true;
  if (legacy) delete body.task;
  lock(true);
  $('status').textContent = body.dynamic_cost?'正在匹配原 RL-A 和固定代价模型…':body.handover_cost?'正在匹配原 RL-A 训练归档…':attitude?'正在准备三轴姿控环境…':local?'正在准备多星环境和集中式对照…':body.task==='cooperative'?'正在准备 P4 对照与双星协同训练…':body.task==='dynamic' ? '正在匹配或训练 P3 对照并训练 P4…' : body.task==='ppo' ? '正在训练 PPO 和 P2，并与传统策略同初态评估…' : '正在训练并独立评估…';
  const poll = attitude || local || body.episodes>30 || body.task==='cooperative' ? setInterval(async () => {
    try {
      const state = await request('/progress');
      if (!state.busy || !$('train').disabled) return;
      $('status').textContent = state.completed==null ? (body.dynamic_cost?'正在准备两套对照，缺少同种子模型时会先补训。':body.handover_cost?'正在准备同条件原 RL-A 对照，缺少匹配模型时会先训练原策略。':body.task==='robust_attitude'?'正在准备原 PPO 对照和鲁棒姿控环境…':attitude?'正在初始化飞轮和姿控策略…':local?'正在准备 P4 模型与多星环境…':body.task==='cooperative'?'正在准备 P4 对照与双星环境…':body.task==='dynamic'?'正在准备 P3 对照与动态观测示范…':'正在训练 P2 并采集专家示范…')
        : state.completed>=body.episodes ? '训练完成，正在评估并保存归档…'
        : 'PPO 训练 · '+state.completed+' / '+body.episodes+' 轮';
    } catch { /* The training request reports any terminal error. */ }
  },3000) : null;
  try {
    const data = await request(body.task==='momentum'?'/momentum':'',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    show(data);
    $('status').textContent = '已归档 · BSK-RL '+data.version;
    if (!legacy) await historyList(data.id);
  } catch (err) {
    $('status').textContent = err.message;
  } finally {clearInterval(poll);lock(false)}
};

lock(true);
try {
  const params = new URLSearchParams(location.search);
  const id = params.get('archive');
  const selected = id && /^[0-9a-f]{32}$/.test(id);
  const dynamic=params.get('example')==='rl-a-benefit';
  const cost=dynamic || params.get('example')==='rl-a-cost';
  const rla=cost || params.get('example')==='rl-a';
  const stage=/^rl-([a-f])(?:-energy)?$/i.exec(params.get('example')??'')?.[1].toUpperCase();
  const autoExample=!id && !rla && stage;
  const example = !id && (autoExample || rla || params.get('example')==='cmg-slew');
  const data = await request(selected || example ? '?include_latest=false' : '');
  enabled = data.enabled;
  if (selected && id!==data.latest?.id) {
    data.latest = await request('/archives/'+id);
  }
  // P5 contains all comparison traces in the selected archive. Its cursor
  // and plots can be used even during the first scan of a large library.
  const independent = ['attitude','robust_attitude','momentum','cooperative','distributed'].includes(data.latest?.task);
  if (!independent) await historyList(data.latest?.id);
  // A portable example opens an editable form, even in a fresh installation.
  // It never creates a run or overwrites an explicitly selected archive.
  if(autoExample && !legacy && !data.latest){
    $('task').value='autonomy';
    $('vaStage').value=stage;
    $('task').onchange();
    $('episodes').value='12';
    $('seed').value='6105';
    $('vaSettings').open=true;
    if(experiments.length){
      const prompt=new Option('选择已有归档','',true,true);
      prompt.disabled=true;
      $('history').prepend(prompt);
      $('history').value='';
    }
  }else if (example && !legacy && !data.latest) {
    $('task').value='momentum';
    $('task').onchange();
    $('episodes').value=cost?'30':'12';
    $('steps').value=rla?'60':'45';
    $('seed').value=rla?'6105':'5105';
    $('acFirstWheel').value='normal';
    $('acActuators').value=rla?'reserve':'adaptive';
    $('acTrainingLaw').value=dynamic?'rlad':cost?'rlac':rla?'rla':'rods';
    configureTask(true,null,{attitude_sigma_deg:0.012,gyro_sigma_dps:0.002,disturbance_mnm:1},
      rla?[[0,0,150],[0,0,135],[60,10,-15]]:[[0,0,150]]);
    $('acTargetSetup').open=true;
    if (experiments.length) {
      const prompt=new Option('选择已有归档','',true,true);
      prompt.disabled=true;
      $('history').prepend(prompt);
      $('history').value='';
    }
  }
  describeArchive();
  if (data.latest) {
    const last = data.latest;
    restoreSetup(last);
    const query=params;
    const bookmark=selected && last.task==='distributed';
    const compare=query.get('compare');
    const validCompare=(last.delivery && ['original','baseline'].includes(compare)) ||
      (last.initial && compare==='initial') ||
      (last.benchmark && ['traditional','planner','quantity'].includes(compare));
    show(last,bookmark && validCompare?compare:undefined);
    if (bookmark && query.has('t') && query.get('sample')===String(run.seed)) {
      const t=Number(query.get('t'));
      if (t>=0 && t<=times.at(-1)) {
        $('choices').open=true;
        seekMoment(times.findLastIndex(v=>v<=t));
      }
    }
    if (independent) {
      $('status').textContent='回放已就绪，正在读取归档列表…';
      delete $('p4Ref').dataset.key;
      await historyList(last.id);
      const prior = last.policy?.p4?.id;
      if (prior && [...$('p4Ref').options].some(o=>o.value===prior)) $('p4Ref').value=prior;
    }
  }
  const setupText=autoExample?'准备训练 · '+autonomous.title(stage):example && !legacy?(rla?'已填入大角度转向、微调和跨轴转向三个目标。':'已填入 150° 偏航示例，可调整参数后开始训练。'):'请选择训练参数';
  $('status').textContent = enabled ? (data.latest?(id?'已载入指定评估':'已载入最近一次评估'):setupText) : '尚未启用独立的 BSK-RL 环境';
} catch {
  $('status').textContent = '无法读取评估记录';
} finally {lock(false)}
