import {mountTransferView} from './transfer-view.js';
const thrustKey = 'propulsion.total_thrust_n';
const axisKey = 'orbit.semi_major_axis_m';

export const maneuverOrbitFields = [
  'orbit.speed_m_s', axisKey, 'orbit.eccentricity',
  'orbit.perigee_altitude_m', 'orbit.apogee_altitude_m', 'orbit.inclination_deg',
];

const finite = Number.isFinite;
const consecutive = (a, b) => a && b && (
  !finite(a.sequence) || !finite(b.sequence) || b.sequence === a.sequence + 1
);
const number = (value, digits = 3) => finite(value)
  ? new Intl.NumberFormat('zh-CN', {maximumFractionDigits: digits,useGrouping:false}).format(value) : '—';
const reading = (value, unit, digits) => finite(value) ? number(value, digits) + ' ' + unit : '—';
const signed = (value, unit) => finite(value) ? (value > 0 ? '+' : '') + reading(value, unit, 3) : '—';

function lastBurn(frames) {
  let end = frames.length - 1;
  while (end >= 0 && !(frames[end].values[thrustKey] > 0)) end--;
  if (end < 0) return null;
  let start = end;
  while (consecutive(frames[start - 1], frames[start]) && frames[start - 1].values[thrustKey] > 0) start--;
  const earlier = frames[start - 1], later = frames[end + 1];
  const before = consecutive(earlier, frames[start]) && earlier.values[thrustKey] === 0 ? earlier : null;
  const after = consecutive(frames[end], later) && later.values[thrustKey] === 0 ? later : null;
  return {before, after, first: frames[start], last: frames[end]};
}

function propulsionState(values) {
  if (values?.['propulsion.enabled'] === 0) return '推进未启用';
  const thrust = values?.[thrustKey];
  if (thrust > 0) return '实际发力';
  if (values?.['propulsion.burn_permitted'] === 0) return '点火受限';
  if (values?.['propulsion.burn_request_status'] === 3) return '点火请求未执行';
  if (values?.['propulsion.burn_active'] || values?.['propulsion.burn_request_status'] === 1) return '等待实际推力';
  return finite(thrust) ? '未发力' : '暂无推进遥测';
}

function mountInspector(panel,plot){
  const grid=panel.querySelector('.maneuver-grid'),inspector=panel.querySelector('.maneuver-inspector');
  const [force,orbit]=grid.children;
  const attitude=inspector.querySelector('.maneuver-attitude');
  const pages=[inspector.querySelector('.transfer-details'),force,orbit,attitude,plot];
  const controls=inspector.querySelector('.maneuver-tabs');
  let active=false,selected=0;
  const buttons=['评估','推力','轨道','姿态','曲线'].map((name,i)=>{
    const button=document.createElement('button');
    button.type='button';button.textContent=name;
    button.onclick=()=>select(i);
    controls.append(button);
    return button;
  });
  function select(i){
    selected=i;
    for(const [k,button] of buttons.entries()){
      button.setAttribute('aria-pressed',String(k===i));
      pages[k].classList.toggle('detail-hidden',k!==i);
    }
  }
  function update(show,v){
    if(active!==show){
      active=show;
      grid.hidden=active;
      if(active){
        inspector.append(force,orbit,plot);
        select(0);
      }else{
        grid.append(force,orbit);grid.after(plot);
        for(const page of pages)page.classList.remove('detail-hidden');
      }
    }
    if(!active)return;
    const angles=liveEulerAngles(attitudeQuaternion.map(k=>v[k]));
    buttons[3].hidden=!angles;
    buttons[4].hidden=plot.hidden;
    if(buttons[selected].hidden)select(0);
    if(angles){
      const values=[...angles,v['adcs.pointing_error_deg']];
      attitude.querySelectorAll('dd').forEach((dd,i)=>{
        dd.textContent=finite(values[i])?number(Math.abs(values[i])<.0005?0:values[i],3)+'°':'—';
      });
    }
  }
  return update;
}

export function mountManeuverPanel(host, {openCommand, signal} = {}) {
  const panel = document.createElement('section');
  panel.className = 'maneuver-panel';
  panel.hidden = true;
  panel.setAttribute('aria-label', '推进与变轨');
  panel.innerHTML =
    '<div class="maneuver-heading"><h2>推进与变轨</h2><strong data-maneuver-state>暂无推进遥测</strong>' +
    '<a class="maneuver-transfer" href="/assets/orbit-transfer.html" target="_blank" rel="noopener">离线轨道转移</a></div>' +
    '<p data-maneuver-transfer hidden></p>'+
    '<section class="transfer-insight" hidden aria-label="轨道转移评估">'+
    '<div class="transfer-main"><div class="transfer-map"><div class="transfer-viewport"></div>'+
    '<div class="map-actions"><button type="button" data-follow></button><button type="button" data-reset>重置视角</button></div>'+
    '<div class="transfer-key" aria-label="轨迹显示"></div></div>'+
    '<div class="burn-timeline"></div></div>'+
    '<div class="maneuver-inspector"><div class="maneuver-tabs" role="group" aria-label="变轨详情"></div>'+
    '<div class="transfer-details"><h3>变轨评估</h3><dl class="transfer-metrics"></dl>'+
    '<p class="transfer-navigation"></p><small>位置与速度均对比同一时刻的目标。实际轨迹仅显示当前窗口内已飞过的部分。</small></div>'+
    '<div class="maneuver-attitude"><h3>三轴姿态</h3><dl class="transfer-metrics">'+
    ['滚转','俯仰','偏航','指向误差'].map(name=>'<div><dt>'+name+'</dt><dd>—</dd></div>').join('')+
    '</dl><small>惯性系 · ZYX 欧拉角</small></div></div></section>'+
    '<div class="maneuver-grid"><section class="maneuver-block" aria-label="推进器遥测">' +
    '<h3>实际发力</h3><dl class="maneuver-readings">' +
    '<div><dt>推力器推力之和</dt><dd data-maneuver-thrust>—</dd></div>' +
    '<div><dt>剩余推进剂</dt><dd data-maneuver-fuel>—</dd></div>' +
    '<div><dt>累计消耗</dt><dd data-maneuver-used>—</dd></div></dl>' +
    '<ul class="maneuver-thrusters" aria-label="逐台推力器状态"></ul></section>' +
    '<section class="maneuver-block" aria-label="瞬时轨道要素"><h3>瞬时轨道要素</h3>' +
    '<dl class="maneuver-readings maneuver-orbit">' +
    '<div><dt>半长轴</dt><dd data-maneuver-axis>—</dd></div>' +
    '<div><dt>偏心率</dt><dd data-maneuver-eccentricity>—</dd></div>' +
    '<div><dt>近地点高度</dt><dd data-maneuver-perigee>—</dd></div>' +
    '<div><dt>远地点高度</dt><dd data-maneuver-apogee>—</dd></div>' +
    '<div><dt>倾角</dt><dd data-maneuver-inclination>—</dd></div>' +
    '<div><dt>惯性速度</dt><dd data-maneuver-speed>—</dd></div></dl>' +
    '<p data-maneuver-comparison hidden></p></section></div>' +
    '<figure class="maneuver-plot" hidden><figcaption>实际推力与半长轴变化' +
    '<small data-maneuver-plan-key hidden>浅色区间 · 初始点火计划</small></figcaption>' +
    '<canvas role="img" aria-label="原始采样的实际推力与半长轴变化曲线"></canvas></figure>' +
    '<details class="maneuver-plan" hidden><summary>初始点火计划</summary><ul></ul></details>';
  const command = document.createElement('button');
  const transfer = document.createElement('button');
  if (openCommand) {
    command.type = 'button';
    command.textContent = '点火与停止';
    command.hidden = true;
    command.addEventListener('click', () => openCommand('propulsion.burn.set'));
    transfer.type='button';
    transfer.textContent='变轨遥控';
    transfer.hidden=true;
    transfer.onclick=()=>openCommand('propulsion.transfer.set');
    panel.querySelector('.maneuver-heading').append(transfer,command);
  }
  host.append(panel);
  const item = name => panel.querySelector('[data-maneuver-' + name + ']');
  const figure = panel.querySelector('figure');
  const canvas = panel.querySelector('canvas');
  const inspect=mountInspector(panel,figure);
  const thrusters = panel.querySelector('.maneuver-thrusters');
  const details = panel.querySelector('.maneuver-plan');
  let plotted = null, priorPlan;
  const watcher = new ResizeObserver(() => {
    if (plotted && !panel.hidden && !figure.hidden) drawManeuver(canvas, plotted);
  });
  watcher.observe(canvas);
  const insight=mountTransferView(panel.querySelector('.transfer-insight'));
  const dispose = () => {watcher.disconnect();insight.clear()};
  signal?.addEventListener('abort', dispose, {once: true});

  return {
    select(visible) { panel.hidden = !visible;if(!visible)insight.clear(); },
    dispose,
    paint({values, time, history = [], plan = null, canCommand = false}) {
      item('state').textContent = propulsionState(values);
      command.hidden = !openCommand || !canCommand;
      const phase=values?.['transfer.phase'];
      transfer.hidden=command.hidden||!finite(phase);
      if(!panel.hidden)insight.paint(values,time,history);
      const hasScene=!panel.querySelector('.transfer-insight').hidden;
      const state=item('transfer');
      state.hidden=!phase;
      if(phase){
        const stage=transferStage(values,time);
        const target=values['transfer.elements_mode']?'目标半长轴 '+reading(values['transfer.target_orbit']?.[0]/1000,'km'):
          '目标高度 '+reading(values['transfer.target_altitude_m']/1000,'km');
        if(hasScene){
          item('state').textContent=values['propulsion.total_thrust_n']>0?
            '点火中 · '+reading(values['propulsion.total_thrust_n'],'N'):propulsionState(values);
          state.textContent=target;
        }else state.textContent=stage+' · '+target;
        if(!hasScene&&[1,2,3,4,8,9].includes(phase))state.textContent+=' · 出发 '+reading(values['transfer.first_start_s'],'s')+' · 入轨点火 '+reading(values['transfer.second_start_s'],'s');
      }
      item('thrust').textContent = reading(values?.[thrustKey], 'N', 4);
      item('fuel').parentElement.hidden=hasScene;
      item('fuel').textContent = reading(values?.['propulsion.fuel_mass_kg'], 'kg', 6);
      item('used').textContent = reading(values?.['propulsion.propellant_used_kg'], 'kg', 6);
      for (const [index, name, unit, digits, divisor] of [
        [0, 'speed', 'm/s', 3, 1], [1, 'axis', 'km', 6, 1000], [2, 'eccentricity', '', 7, 1],
        [3, 'perigee', 'km', 6, 1000], [4, 'apogee', 'km', 6, 1000], [5, 'inclination', '°', 5, 1],
      ]) {
        const value = values?.[maneuverOrbitFields[index]];
        const output = item(name);
        if (finite(value)) {
          const numeral = document.createElement('span');
          numeral.className = 'maneuver-number';
          numeral.textContent = number(value / divisor, unit==='km'?3:digits);
          output.title=reading(value/divisor,unit,digits);
          output.replaceChildren(numeral, ...(unit ? [' ', unit] : []));
        } else output.textContent = '—';
      }
      const count = values?.['propulsion.thruster_count'] ?? plan?.thruster_count;
      const rows = Number.isInteger(count) && count > 0 ? Array.from({length: count}, (_, i) => {
        const row = document.createElement('li');
        const actual = values?.['propulsion.thrust_force_n_' + i];
        const allowed = values?.['propulsion.thruster_authorized_' + i];
        const commanded = values?.['propulsion.thruster_command_on_time_s_' + i];
        row.dataset.thruster = String(i + 1);
        row.dataset.firing = String(actual > 0);
        const name = document.createElement('span'), force = document.createElement('strong');
        name.textContent = (i + 1) + ' 号推力器';
        force.textContent = reading(actual, 'N', 4);
        row.append(name, force);
        if ([0, 1, true, false].includes(allowed)) {
          const state = document.createElement('small');
          state.textContent = allowed ? '已授权' : '已禁用';
          row.append(state);
        }
        if (commanded > 0) {
          const request = document.createElement('small');
          request.className = 'maneuver-thruster-request';
          request.textContent = '指令脉宽 ' + reading(commanded, 's');
          row.append(request);
        }
        return row;
      }) : [];
      thrusters.replaceChildren(...rows);

      const frames = history.filter(frame => finite(frame.time) && frame.time <= time && frame.values).slice(-1201);
      const burn = lastBurn(frames);
      const a0 = burn?.before?.values[axisKey], a1 = (burn?.after?.values ?? values)?.[axisKey];
      const canCompare = finite(a0) && finite(a1);
      const compare = item('comparison');
      compare.hidden = !canCompare;
      if (canCompare) compare.textContent =
        '最近点火 · 半长轴变化 ' + signed(a1 - a0, 'm') + '（' +
        number(burn.before.time) + ' → ' + number(burn.after?.time ?? time) + ' s' +
        (burn.after ? '）' : '，至当前帧）');
      const offset = finite(a0) ? a0 : frames.find(frame => finite(frame.values[axisKey]))?.values[axisKey];
      const windows = Array.isArray(plan?.windows) ? plan.windows : [];
      if (plan !== priorPlan) {
        priorPlan = plan;
        details.hidden = !windows.length;
        item('plan-key').hidden = !windows.length;
        details.querySelector('summary').textContent = '初始点火计划 · ' + windows.length + ' 个窗口';
        details.querySelector('ul').replaceChildren(...windows.map(({thruster_index, start_s, end_s}) => {
          const row = document.createElement('li');
          row.textContent = (thruster_index + 1) + ' 号推力器　' + number(start_s) + '–' + number(end_s) + ' s';
          return row;
        }));
      }
      figure.hidden = !frames.some(frame => finite(frame.values[thrustKey]) || finite(frame.values[axisKey]));
      inspect(hasScene,values);
      plotted = {frames, offset, windows};
      if (!figure.hidden && !panel.hidden) drawManeuver(canvas, plotted);
    },
  };
}

function drawManeuver(canvas, {frames, offset, windows}) {
  const {width, height} = canvas.getBoundingClientRect();
  if (width < 70 || height < 100 || !frames.length) return;
  const scale = Math.min(2, window.devicePixelRatio || 1);
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.scale(scale, scale);
  const colors = getComputedStyle(canvas);
  const ink = colors.getPropertyValue('--maneuver-ink').trim();
  const line = colors.getPropertyValue('--maneuver-line').trim();
  const force = colors.getPropertyValue('--maneuver-force').trim();
  const orbit = colors.getPropertyValue('--maneuver-orbit').trim();
  const left = 57, right = width - 9, bottom = height - 22;
  const start = frames[0].time, end = frames.at(-1).time;
  const x = time => left + (right - left) * (time - start) / (end - start || 1);
  ctx.font = '11px system-ui';
  ctx.fillStyle = colors.getPropertyValue('--maneuver-plan').trim();
  for (const {start_s, end_s} of windows) {
    const begin = Math.max(start, start_s), finish = Math.min(end, end_s);
    if (finish > begin) ctx.fillRect(x(begin), 4, x(finish) - x(begin), bottom - 4);
  }
  const lines = [
    {title: '推力（N）', color: force, value: frame => frame.values[thrustKey], zero: true},
    {title: '半长轴偏移（m）', color: orbit, value: frame => finite(frame.values[axisKey]) ? frame.values[axisKey] - offset : null},
  ];
  const valid = lines.filter(({value}) => frames.some(frame => finite(value(frame))));
  const space = bottom / valid.length;
  for (const [index, {title, color, value, zero}] of valid.entries()) {
    const values = frames.map(value).filter(finite);
    const minimum = zero ? Math.min(0, ...values) : Math.min(...values);
    const maximum = Math.max(...values);
    const top = index * space + 23, foot = (index + 1) * space - 8;
    const y = number => maximum === minimum ? (zero ? foot : (top + foot) / 2)
      : foot - (foot - top) * (number - minimum) / (maximum - minimum);
    ctx.fillStyle = ink;
    ctx.textAlign = 'left';
    ctx.fillText(title, left, top - 10);
    ctx.textAlign = 'right';
    ctx.strokeStyle = line;
    for (const level of new Set([minimum, maximum])) {
      const at = y(level);
      ctx.fillText(number(level, 4), left - 5, at + 3, left - 8);
      ctx.beginPath(); ctx.moveTo(left, at); ctx.lineTo(right, at); ctx.stroke();
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    let previous = null;
    for (const frame of frames) {
      const raw = value(frame);
      if (!finite(raw)) { previous = null; continue; }
      if (consecutive(previous, frame)) ctx.lineTo(x(frame.time), y(raw));
      else ctx.moveTo(x(frame.time), y(raw));
      previous = frame;
    }
    ctx.stroke();
    ctx.lineWidth = 1;
    if (previous) {
      ctx.fillStyle = color;
      ctx.beginPath(); ctx.arc(x(previous.time), y(value(previous)), 2.5, 0, Math.PI * 2); ctx.fill();
    }
  }
  ctx.fillStyle = ink;
  ctx.textAlign = 'left';
  ctx.fillText(reading(start, 's'), left, height - 5);
  if (end !== start) {
    ctx.textAlign = 'right';
    ctx.fillText(reading(end, 's'), right, height - 5);
  }
}
