(() => {

  // Observe the workbench. Never send requests, edit fields or trigger actions.
  'use strict';
  const mode = new URLSearchParams(location.search).get('practice');
  const sessions = {
    offline: [2, 5], live: [2, 7], heater: [3, 7], same: [4, 5], drift: [4, 5],
    ring: [4, 5], attitude: [5, 6]
  };
  if (!Object.hasOwn(sessions,mode)) return;
  const [version,total] = sessions[mode];
  if (!location.pathname.endsWith(`/workbench-v${version}.html`)) return;

  const find = selector => document.querySelector(selector);
  const visible = el => !!el && !!el.getClientRects().length;
  const value = selector => find(selector)?.value;
  const label = selector => find(selector)?.textContent.trim() || '';
  const button = (scope, text) => [...document.querySelectorAll(scope+' button')]
    .find(el => visible(el) && el.textContent.trim()===text);
  const step = (number,control,copy,action) => ({
    number, control:typeof control==='string'?find(control):control, copy, action
  });
  function configure(number,fields) {
    for(const [selector,expected,tip] of fields) {
      const current=value(selector);
      if (typeof expected==='number' ? (current==='' || Number(current)!==expected) : current!==expected) {
        return step(number,selector,tip);
      }
    }
  }
  const completed = copy => ({number:total,copy,complete:true});
  const state = {};
  function newTask() {
    state.sent = true;
    state.before = location.hash.split('@')[0];
  }
  function single() {
    const live=mode==='live';
    if (find('#objectDialog[open]')) {
      if (!label('#createTarget').includes('整星')) {
        return step(1,'#dismissObject','关闭单机或分系统配置，回到整星工作台。');
      }
      if (value('#objectMode')!==(live?'limited':'offline')) {
        if (live && find('#objectMode option[value=limited]')?.disabled) {
          return step(2,'#modeNote','实时模式不可选。请查看运行模式提示，或先练习第 1 课。');
        }
        return step(2,'#objectMode',live?'选择「限时实时」。':'选择「离线仿真」。');
      }
      if (live) {
        const duration='#liveDesign input[type=number]';
        if (+value(duration)!==12) return step(2,duration,'把运行时长改为 12 秒。');
        if (!label('#objectCheck').includes('配置已校验')) {
          return step(3,button('#liveDesign','检查配置'),'先检查本次配置，确认取值后再创建会话。');
        }
        return step(4,button('#liveDesign','创建会话'),'创建限时会话，先不要离开这个标签页。',newTask);
      }
      const pending = configure(2,[
        ['[name="simulation.duration_s"]',60,'仿真时长设为 60 秒。'],
        ['[name="simulation.sample_s"]',10,'输出采样间隔设为 10 秒。'],
        ['[name="simulation.step_s"]',10,'积分步长设为 10 秒。']
      ]);
      if (pending) return pending;
      return label('#checkObject').includes('启动离线仿真')
        ? step(4,'#checkObject','核对本次取值后，启动离线仿真。',newTask)
        : step(3,'#checkObject','确认时长 60 秒、每 10 秒采样，点「检查配置」。');
    }
    if (state.sent && live && visible(find('#liveMonitor'))) return monitor();
    if (state.sent && !live && visible(find('#scrub'))) {
      const scrub=find('#scrub');
      if (+scrub.max!==6) return step(5,'#source','记录数与样例不同。请核对 60 秒时长和 10 秒采样间隔。');
      if (+scrub.value===6) return completed('到达 60 秒。第 0～6 帧共 7 帧，可在「仿真回放」找回记录。');
      return step(5,scrub,'把时间游标拖到最右端，核对最后一帧的时刻和帧号。');
    }
    if (state.sent && find('#objectCreate')?.disabled) return step(4,null,'正在准备本次仿真，请等待页面切换。');
    if (!visible(find('#objectCreate'))) return step(1,'#modelNav','回到「卫星浏览」，选择整星。');
    return step(1,'#objectCreate','从整星工作台点「创建仿真」。');
  }

  function monitor() {
    const b=text=>button('#liveMonitor',text);
    const status=label('#liveMonitor');
    const frame=Number(status.match(/原始帧\s*#(\d+)/)?.[1]);
    if (b('启动')) return step(5,b('启动'),'点「启动」，收到第一帧后暂停。');
    if (b('单步')) {
      if (state.pausedAt!=null && frame===state.pausedAt+1) state.stepped=true;
      if (state.stepped) return step(7,b('继续'),'已前进一帧。点「继续」，等待 12 秒限时会话结束。');
      return step(6,b('单步'),'记住原始帧号，再点一次「单步」。',()=>{ state.pausedAt=frame; });
    }
    if (b('暂停')) return state.stepped
      ? step(7,null,'等待会话结束，记住原始帧和画面时间。')
      : step(5,b('暂停'),'现在点「暂停」，锁定当前原始帧。');
    if (status.includes('已结束')) {
      return state.stepped ? completed('单步核对完成。可打开「实时归档回放」查看这次会话。')
        : step(6,'#liveWorkspace a[href="#model"]','会话已结束，本次未完成单步。回到整星可以重试。');
    }
    return step(5,null,'等候会话就绪，请留意实时监控状态。');
  }

  function twin() {
    if (find('#editor[open]') && visible(find('#save'))) {
      const pending=configure(2,[
        ['#transferMode','off','选择「沿用装机，不点火」。'],
        ['#config [name="duration"]',10,'运行时长填 10 秒。'],
        ['#config [name="source"]','','物理域来源选「模拟物理星」。'],
        ['#multiPass','normal','运行方式选「标准同步」。'],
        ['[name="calibrate_heater"]','on','在「模型在线校准」中选「蓄电池加热器功率」。']
      ]);
      if (pending) return pending;
      const first=find('[name="physical.temperature_c"]');
      const group=first?.closest('details');
      if (group && !group.open) return step(3,group.querySelector('summary'),'展开双域参数中的「热控」。');
      return configure(3,[
        ['[name="physical.temperature_c"]',7,'把物理域电池初温设为 7 °C。'],
        ['[name="simulation.temperature_c"]',7,'仿真域电池初温也设为 7 °C。'],
        ['[name="physical.battery_heater_power_w"]',65,'物理域加热器功率填 65 W。'],
        ['[name="simulation.battery_heater_power_w"]',12,'仿真域加热器功率填 12 W，保留功率差。']
      ]) || step(4,'#save','两域同温，功率相差 53 W。点「保存任务」。',newTask);
    }
    if (state.sent && state.before!==location.hash && visible(find('#monitor'))) {
      const start=find('[data-act=start]'), resume=find('[data-act=resume]');
      if (visible(start)) return step(5,start,'点「启动」，观察两域温度变化。');
      if (visible(resume)) return step(5,resume,'点「继续」，让这次 10 秒对照完成。');
      if (visible(find('#cursor')) && label('#state').includes('归档')) {
        if (+value('#cursor')!==4) return step(6,'#cursor','把回放游标移到 2 秒（原始帧 #4）。');
        const fit=find('[data-to=fit]');
        if (visible(fit) && !state.inspected) return step(7,fit,'点「在线辨识」，对照辨识值与模型采用值。',()=>{ state.inspected=true; });
        if (visible(find('#fit'))) return completed('已定位校准生效帧。查看辨识功率和温度误差，再到教程对照曲线。');
      }
      return step(6,null,'等待 10 秒孪生任务归档，留意两域温度。');
    }
    return step(1,'#create','点「新建孪生任务」，建立一组双域功率对照。');
  }

  function formation() {
    const ring=mode==='ring';
    if (!state.sent && (!find('#create')?.onclick || find('#history')?.disabled)) {
      return step(1,null,'正在准备编队工作台，等配置入口就绪。');
    }
    if (find('#config[open]')) {
      if (ring) return step(1,'#config button[data-close]','关闭双星配置，下一步进入「多星配置」。');
      if (value('#scenario')!=='custom') return step(2,'#scenario','仿真工况选「自定义编队」。');
      const preset=find(`[data-case="${mode}"]`);
      if (preset?.getAttribute('aria-pressed')!=='true') {
        return step(2,preset,mode==='same'?'选「同轨跟飞」，两星高度均为 500 km。':'选「异轨漂移」，让从星高 1 km。');
      }
      return configure(3,[
        ['#duration',600,'将时长从 6,000 秒改成 600 秒。'],
        ['#step',2,'积分步长设为 2 秒。'],
        ['#hold','off','编队保持选「关闭 · 自由漂移」。']
      ]) || step(4,'#submit','点「运行仿真」，采集 600 秒的双星轨迹。',newTask);
    }
    if (find('#fleetDialog[open]')) {
      if (!ring) return step(1,'#fleetClose','这次练习使用双星配置，先关闭多星配置。');
      if (!find('#naturalBox').open) return step(2,'#naturalBox summary','展开「自然编队与强化学习」。');
      return configure(3,[
        ['#naturalKind','E','选 E 组 J₂ 自然环形。'],
        ['#naturalSpan','orbit','先选「约一圈」，用短工况验证操作。'],
        ['#geometryMode','recapture','队形保持选「安全优先 · 自主恢复」。'],
        ['#geometryPct',5,'边长容差保持 5%。']
      ]) || step(4,'#naturalRun','点「运行预设工况」，本次只跑一圈。',newTask);
    }
    if (state.sent) {
      const cursor=find('#cursor');
      if (visible(cursor) && !find('#history').disabled && location.hash.split('@')[0]!==state.before) {
        if (ring && value('#fleetSignal')!=='shape') return step(5,'#fleetSignal','选择「最大边长偏差」曲线。');
        if (+cursor.max>0 && +cursor.value===+cursor.max) {
          return completed(ring?'一圈回放完成。长期失形与自主恢复请看第 14、15 课。'
            :'已定位第 300 帧。记下星间距离，再对比另一组相同时间的结果。');
        }
        return step(5,cursor,ring?'把游标移到末帧，核对边长偏差和最近星距。':'把游标移到 600 秒，核对星间距离和相对位置。');
      }
      if (find('#history').disabled) return step(4,null,'正在生成轨迹并读取本次归档。');
    }
    return ring?step(1,'#fleetOpen','点「多星配置」，准备一圈自然环形工况。')
      : step(1,'#create','点「双星 / 三星配置」，创建双星任务。');
  }

  function learning() {
    if (!state.sent && (!find('#task')?.onchange || find('#history')?.disabled)) {
      return step(1,null,'正在读取训练环境和评估记录。');
    }
    if (!state.sent && find('#task')?.disabled) {
      return step(1,'#status','当前环境不能选择姿控训练。请检查 BSK-RL 环境，或先用教程内的归档样例练习。');
    }
    const query=new URLSearchParams(location.search);
    const archive=query.get('archive');
    if (state.trained && state.trained!==archive) {
      if (state.assessing && query.get('sample')==='2042' && label('#status').includes('已复评')) {
        return completed('已另存种子 2042 的复评归档。对照初评与复评的收敛时间、耗电和奖励。');
      }
      return step(4,'#history','从评估归档切回刚完成的训练，再用种子 2042 复评。');
    }
    if (!state.trained && state.sent && archive && archive!==state.oldArchive &&
        visible(find('#acMoment')) && label('#status').includes('已归档')) {
      state.trained=archive;
    }
    if (!state.trained) {
      if (state.sent && find('#train').disabled) return step(3,'#status','正在训练并评估 10 组。等待归档后再操作。');
      if (visible(find('#acExpand')) && !visible(find('#task'))) return step(1,'#acExpand','点「新建训练」，保留原来所有归档。');
      const fields=configure(2,[
        ['#task','attitude','选择「姿态机动与精稳指向」。'],
        ['#episodes',4,'训练轮数选 4。'],
        ['#steps',45,'每轮时长选 180 秒。'],
        ['#seed',42,'起始种子填 42。'],
        ['#acRoll',60,'目标滚转角填 60°。'],
        ['#acPitch',10,'目标俯仰角填 10°。'],
        ['#acYaw',-15,'目标偏航角填 −15°。']
      ]);
      const closedGroup=fields?.control?.closest('details:not([open])');
      if (closedGroup) return step(2,closedGroup.querySelector('summary'),'展开训练目标姿态，核对三个角度。');
      if (fields) return fields;
      if (find('#train').disabled) return step(3,'#status','请查看训练环境状态。环境不可用时可用教程内的归档样例练习。');
      return step(3,'#train','点「训练并评估 10 组」，等待训练完成。',()=>{
        state.sent=true;
        state.oldArchive=archive;
      });
    }
    if (state.assessing && find('#evaluate').disabled) return step(6,'#repeatStatus','正在使用原模型独立复评。');
    if (query.get('sample')!=='42') return step(4,'#acSample','选择样本 42，回放这次调姿。');
    if (+value('#acMoment')===0) return step(4,'#acNext','前进一帧，对照传统姿控与 PPO 的指向误差。');
    if (!state.repeat && visible(find('#goRepeat'))) {
      return step(5,'#goRepeat','点「复评设置」，使用同一个模型。',()=>{ state.repeat=true; });
    }
    if (+value('#newSeed')!==2042) return step(5,'#newSeed','复评种子改为 2042。');
    return step(6,'#evaluate','点「复评已存策略」，检查新种子上的表现。',()=>{ state.assessing=true; });
  }

  const observe = [null,null,single,twin,formation,learning][version];
  const strip=document.createElement('div');
  strip.className='satCoach';
  strip.setAttribute('role','region');
  strip.setAttribute('aria-label','教程跟练');
  strip.innerHTML=`<span data-tag></span><span data-copy role="status"></span>
    <button type="button" data-find>定位</button>
    <button type="button" data-exit title="退出引导" aria-label="退出引导">×</button>`;
  const badge=strip.querySelector('[data-tag]'), copy=strip.querySelector('[data-copy]');
  const locate=strip.querySelector('[data-find]');
  let current=null, previous=null, closed=false;
  function point(control) {
    if (control===previous) return;
    previous?.removeAttribute('data-sat-target');
    control?.setAttribute('data-sat-target','');
    previous=control;
  }
  function place() {
    const anchor=find('#objectDialog[open] #objectTiming>.heading, #editor[open] #config>.toolbar, #config[open] form>.bar, #fleetDialog[open] form>.bar')
      || find('body>header');
    if (!anchor) return;
    if (anchor.nextElementSibling!==strip) anchor.after(strip);
  }
  function refresh() {
    if (closed || document.hidden) return;
    place();
    const next=observe();
    current=next;
    const tag=next.complete?'跟练完成':`跟着做　${next.number} / ${total}`;
    if (badge.textContent!==tag) badge.textContent=tag;
    if (copy.textContent!==next.copy) copy.textContent=next.copy;
    const active=visible(next.control) && !next.control.matches(':disabled') &&
      !next.control.closest('[inert]') && next.control.closest('dialog')===strip.closest('dialog');
    point(active?next.control:null);
    locate.hidden=!active;
    if (next.complete) {
      try { localStorage.setItem('sat.tutorial.lab.'+mode,'done'); } catch { /* private browser */ }
      detach();
    }
  }
  function beforeClick(event) {
    if (strip.contains(event.target) || closed) return;
    const hit=observe();
    if (hit.action && hit.control?.contains(event.target)) hit.action();
  }
  function detach() {
    clearInterval(timer);
    document.removeEventListener('click',beforeClick,true);
    document.removeEventListener('visibilitychange',refresh);
    point(null);
    closed=true;
  }
  locate.onclick=()=>{
    const field=current?.control;
    if (visible(field)) {
      field.focus({preventScroll:true});
      field.scrollIntoView({block:'center',inline:'nearest'});
    }
  };
  strip.querySelector('[data-exit]').onclick=()=>{
    detach();
    strip.remove();
    const url=new URL(location.href);
    if (url.searchParams.has('practice')) {
      url.searchParams.delete('practice');
      history.replaceState(history.state,'',url);
    }
  };
  // Keep asynchronous job changes and newly rendered modal controls in sync.
  let timer;
  // The guide loads before the workbench modules. Wait for module execution
  // before highlighting any control, even when all HTML is already parsed.
  document.addEventListener('DOMContentLoaded',()=>{
    timer=setInterval(refresh,300);
    document.addEventListener('click',beforeClick,true);
    document.addEventListener('visibilitychange',refresh);
    refresh();
  },{once:true});
})();
