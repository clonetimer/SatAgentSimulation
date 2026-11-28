/* Offline workbench graphics. Navigation and submission stay with app.js. */
(() => {
  'use strict';
  const icons = {
    normal_run: 'sliders-horizontal', taskspec: 'braces', graph: 'workflow', scene: 'orbit', natural_language: 'messages-square',
    whole_spacecraft: 'satellite', subsystem: 'network', component: 'cpu', offline: 'play',
    limited_realtime: 'timer', continuous_realtime: 'infinity', component_native: 'cpu', subsystem_native: 'network',
    fault_run: 'triangle-alert', history: 'history', compare: 'git-compare-arrows', advanced: 'settings-2',
  };
  const node = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  };
  function decorate(button, attrs) {
    const key = attrs?.['data-creation-method'] || attrs?.['data-wizard-level'] || attrs?.['data-wizard-mode'] || attrs?.['data-wizard-goal'];
    if (!icons[key]) return;
    const art = node('span', 'mission-glyph');
    art.setAttribute('aria-hidden', 'true');
    const icon = node('i', 'mission-icon');
    icon.dataset.icon = icons[key];
    art.append(icon);
    if (attrs['data-creation-method']) {
      const miniature = node('span', 'tool-miniature');
      // Each miniature depicts the interaction available after selecting the tool.
      if (key === 'taskspec') {
        miniature.append(node('code', '', '{'), node('code', '', '  "task": { … }'), node('code', '', '}'));
      } else {
        for (let i = 0; i < 3; i++) miniature.append(node('i'));
      }
      art.append(miniature);
    }
    button.prepend(art);
    if (attrs['data-wizard-mode'] && !attrs.disabled) {
      const stages = {
        offline:['提交', '执行', '封存'],
        limited_realtime:['启动', '暂停 / 单步', '到时归档'],
        continuous_realtime:['启动', '持续遥测', '手动归档'],
      };
      const strip = node('span', 'mode-route');
      for (const stage of stages[key]) strip.append(node('span', '', stage));
      button.append(strip);
      button.title = button.querySelector('small').textContent;
    }
  }
  function sampling(fields) {
    const figure = node('figure', 'sampling-plan');
    const caption = node('figcaption');
    caption.append(node('strong', '', '计划采样时间轴'));
    const count = node('span'); caption.append(count);
    const track = node('div', 'sampling-track');
    track.setAttribute('aria-hidden', 'true');
    const axis = node('div', 'sampling-axis');
    const end = node('span');
    axis.append(node('span', '', '0 s'), end);
    figure.append(caption, track, axis);
    fields.append(figure);
    const update = () => {
      const duration = fields.querySelector('[data-wizard-field="simulation.duration_s"]').valueAsNumber;
      const step = fields.querySelector('[data-wizard-field="simulation.sample_s"]').valueAsNumber;
      track.replaceChildren();
      const intervals = duration / step;
      if (!(duration > 0 && step > 0 && Number.isSafeInteger(Math.floor(intervals)))) {
        count.textContent = '等待有效时间参数'; end.textContent = ''; return;
      }
      const last = Math.floor(intervals + Math.min(1e-9, intervals * Number.EPSILON * 4));
      count.textContent = '每 ' + step + ' s · ' + (last + 1).toLocaleString() + ' 个计划采样点';
      end.textContent = duration + ' s';
      const marks = Math.min(last, 40);
      for (let i = 0; i <= marks; i++) {
        const tick = node('i');
        const index = marks ? Math.round(last * i / marks) : 0;
        tick.style.left = Math.min(100, index * step / duration * 100) + '%';
        track.append(tick);
      }
      track.title = last > marks ? '等比例显示部分采样点' : count.textContent;
    };
    fields.addEventListener('input', update); fields.addEventListener('change', update); update();
  }
  function trends(host, points, series, label, unit, select, coverage) {
    if (!host) return;
    host.replaceChildren();
    for (const field of series) {
      const samples = points.filter(p => Number.isFinite(p.time) && Number.isFinite(p.row[field]));
      if (samples.length < 2) continue;
      const first = samples[0], last = samples[samples.length - 1];
      const values = samples.map(p => p.row[field]);
      const low = Math.min(...values), high = Math.max(...values);
      const button = node('button', 'mission-signal');
      button.type = 'button';
      button.title = [field, coverage, '打开原始数值曲线'].filter(Boolean).join(' · ');
      const fmt = n => String(Number(n.toPrecision(7)));
      const heading = node('span', 'signal-heading', label(field));
      const value = node('strong', '', fmt(last.row[field]));
      value.append(node('small', '', ' ' + unit(field)));
      const spark = node('canvas');
      spark.width = 480; spark.height = 72;
      spark.setAttribute('aria-hidden', 'true');
      const ctx = spark.getContext('2d');
      ctx.strokeStyle = '#147e79'; ctx.lineWidth = 3;
      ctx.beginPath();
      let move = true;
      for (const p of points) {
        if (!Number.isFinite(p.row[field]) || !Number.isFinite(p.time)) { move = true; continue; }
        const x = 3 + 474 * (p.time - first.time) / (last.time - first.time || 1);
        const y = high === low ? 36 : 65 - 58 * (p.row[field] - low) / (high - low);
        if (move) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        move = false;
      }
      ctx.stroke();
      button.append(heading, value, spark, node('span', 'signal-range', fmt(first.time) + ' – ' + fmt(last.time) + ' s'));
      button.addEventListener('click', () => select(field));
      host.append(button);
    }
  }
  function taskStates(host, tasks, select) {
    if (!host) return;
    host.replaceChildren();
    if (!tasks.length) return;
    const labels = { READY:'就绪', QUEUED:'排队', RUNNING:'运行中', COMPLETED:'已完成', FAILED:'失败', CANCELLED:'已取消' };
    const bar = node('div', 'task-state-bar');
    const legend = node('div', 'task-state-key');
    for (const [status, label] of Object.entries(labels)) {
      const count = tasks.filter(task => task.status === status).length;
      if (!count) continue;
      const segment = node('span');
      segment.dataset.status = status;
      segment.style.flexGrow = String(count);
      segment.title = label + ' · ' + count;
      bar.append(segment);
      const button = node('button', '', label + ' ' + count);
      button.type = 'button'; button.dataset.status = status;
      button.addEventListener('click', () => select(status)); legend.append(button);
    }
    if (bar.childElementCount) host.append(node('strong', '', '已加载任务的状态分布'), bar, legend);
  }
  function sessionPhases(host, session) {
    if (!host) return;
    const signature = (session?.state || '') + '/' + (session?.archive_status || '');
    if (host.dataset.signature === signature) return;
    host.dataset.signature = signature;
    host.replaceChildren();
    const failed = ['FAILED','ABORTED','INTERRUPTED'].includes(session?.state);
    const sealed = session?.archive_status === 'SEALED';
    const index = !session ? 0 : sealed ? 3 : session.state === 'READY' ? 1 : 2;
    const labels = ['创建会话', '准备就绪', session?.state === 'PAUSED' ? '已暂停' :
      failed ? '异常结束' : session?.state === 'COMPLETED' ? '运行结束' : '运行', '归档'];
    labels.forEach((label, i) => {
      const item = node('li', '', label);
      item.dataset.phase = failed && i === 2 ? 'failed' : i === index ? 'current' : i < index ? 'done' : 'next';
      if (i === index) item.setAttribute('aria-current', 'step');
      host.append(item);
    });
  }
  window.MissionDisplay = { decorate, sampling, trends, taskStates, sessionPhases };
})();
