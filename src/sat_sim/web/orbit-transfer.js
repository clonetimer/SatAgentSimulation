const byId = id => document.getElementById(id);
const endpoint = '/workbench/orbit-transfers';
const form = byId('transferForm');
const method = byId('transferMethod');
const archive = byId('transferArchive');
const slider = byId('transferFrame');
const status = byId('transferStatus');
const canvas = byId('transferOrbit');
const axes = ['x', 'y', 'z'];
const burnNames = ['出发点火', '入轨点火'];
let activeRecord;

const formatter = new Intl.NumberFormat('zh-CN', { useGrouping: false, maximumFractionDigits: 6 });
const number = value => formatter.format(value);
const residual = value => value > 0 && value < 1e-4 ? value.toExponential(3) : number(value);
const position = frame => axes.map(axis => frame.values[`orbit.position_m_${axis}`]);
const velocity = frame => axes.map(axis => frame.values[`orbit.velocity_m_s_${axis}`]);

function setBusy(busy) {
  for (const element of form.elements) element.disabled = busy;
  archive.disabled = busy;
}

function showStatus(text, error = false) {
  status.textContent = text;
  status.toggleAttribute('data-error', error);
}

function syncMethod() {
  const isLambert = method.value === 'lambert';
  byId('lambertInputs').hidden = !isLambert;
  byId('transferFlightTime').required = isLambert;
  byId('transferPhase').required = isLambert;
}

async function request(url, options) {
  const response = await fetch(url, options);
  if (response.ok) return response.json();
  const data = await response.json().catch(() => null);
  const detail = data?.detail;
  if (typeof detail === 'string') throw new Error(detail);
  if (response.status === 422) throw new Error('请检查轨道高度、飞行时间和相角。');
  throw new Error(`无法读取仿真数据（${response.status}）`);
}

function addOption(record, prepend = false) {
  const name = record.plan.method === 'hohmann' ? '霍曼' : '兰伯特';
  const height = `${number(record.plan.initial_altitude_m / 1000)} → ${number(record.plan.target_altitude_m / 1000)} km`;
  const timestamp = new Date(record.created_at).toLocaleString('zh-CN', {hour12: false});
  const option = new Option(`${name} · ${height} · ${timestamp}`, record.archive_id);
  if (prepend) archive.options[0].after(option);
  else archive.add(option);
}

function plot(frame) {
  const {clientWidth: width, clientHeight: height} = canvas;
  if (!width || !height) return;
  const density = Math.min(window.devicePixelRatio || 1, 2);
  const deviceWidth = Math.round(width * density);
  const deviceHeight = Math.round(height * density);
  if (canvas.width !== deviceWidth || canvas.height !== deviceHeight) {
    canvas.width = deviceWidth;
    canvas.height = deviceHeight;
  }
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(density, 0, 0, density, width * density / 2, height * density / 2);
  ctx.clearRect(-width / 2, -height / 2, width, height);

  const {plan, frames} = activeRecord;
  const initial = plan.earth_radius_m + plan.initial_altitude_m;
  const target = plan.earth_radius_m + plan.target_altitude_m;
  const extent = Math.max(initial, target, ...frames.map(point => point.values['orbit.radius_m']));
  const scale = (Math.min(width, height) / 2 - 17) / extent;
  ctx.beginPath();
  ctx.arc(0, 0, plan.earth_radius_m * scale, 0, Math.PI * 2);
  ctx.fillStyle = '#1e3d52';
  ctx.fill();
  ctx.fillStyle = '#c6deea';
  ctx.font = '12px system-ui';
  ctx.textAlign = 'center';
  ctx.fillText('地球', 0, 4);
  ctx.strokeStyle = '#7792a3';
  ctx.setLineDash([4, 4]);
  for (const radius of [initial, target]) {
    ctx.beginPath();
    ctx.arc(0, 0, radius * scale, 0, Math.PI * 2);
    ctx.stroke();
  }

  ctx.setLineDash([]);
  ctx.beginPath();
  frames.forEach((point, index) => {
    const [x, y] = position(point);
    if (index === 0) ctx.moveTo(x * scale, -y * scale);
    else ctx.lineTo(x * scale, -y * scale);
  });
  ctx.strokeStyle = '#88dccc';
  ctx.lineWidth = 2;
  ctx.stroke();

  for (const point of frames.filter(point => point.values['transfer.burn_index'])) {
    const [x, y] = position(point);
    ctx.beginPath();
    ctx.arc(x * scale, -y * scale, 4, 0, Math.PI * 2);
    ctx.fillStyle = '#ffd190';
    ctx.fill();
  }
  const [x, y] = position(frame);
  ctx.beginPath();
  ctx.arc(x * scale, -y * scale, 6, 0, Math.PI * 2);
  ctx.strokeStyle = '#effafa';
  ctx.stroke();
}

function renderFrame() {
  if (!activeRecord) return;
  const index = slider.valueAsNumber;
  const frame = activeRecord.frames[index];
  const v = velocity(frame);
  const burn = frame.values['transfer.burn_index'];
  byId('transferTime').textContent = `#${frame.sequence} · ${number(frame.time_s)} s`;
  slider.setAttribute('aria-valuetext', byId('transferTime').textContent);
  byId('frameAltitude').textContent = `${number(frame.values['orbit.altitude_m'] / 1000)} km`;
  byId('frameSpeed').textContent = `${number(Math.hypot(...v))} m/s`;
  byId('framePosition').textContent = `位置（X、Y、Z） ${position(frame).map(number).join(' / ')} m`;
  byId('frameVelocity').textContent = `速度（X、Y、Z） ${v.map(number).join(' / ')} m/s`;
  byId('frameBurnRow').hidden = !burn;
  byId('frameBurn').textContent = burn ? burnNames[burn - 1] : '';
  byId('transferPrevious').disabled = index === 0;
  byId('transferNext').disabled = index === activeRecord.frames.length - 1;
  plot(frame);
}

function showRecord(record) {
  activeRecord = record;
  const {plan, arrival, frames} = record;
  method.value = plan.method;
  byId('initialAltitude').value = plan.initial_altitude_m / 1000;
  byId('targetAltitude').value = plan.target_altitude_m / 1000;
  if (plan.method === 'lambert') {
    byId('transferFlightTime').value = plan.flight_time_s;
    byId('transferPhase').value = plan.target_phase_deg;
  }
  syncMethod();
  byId('transferEmpty').hidden = true;
  byId('transferReplay').hidden = false;
  byId('transferSummary').hidden = false;
  byId('transferTotalDeltaV').textContent = `${number(plan.total_delta_v_m_s)} m/s`;
  byId('transferPositionError').textContent = `${residual(arrival.position_error_m)} m`;
  byId('transferVelocityError').textContent = `${residual(arrival.velocity_error_m_s)} m/s`;
  byId('transferOriginal').href = `${endpoint}/${record.archive_id}/original`;

  const rows = plan.burns.map((burn, index) => {
    const frameIndex = frames.findIndex(frame => frame.values['transfer.burn_index'] === index + 1);
    const row = document.createElement('tr');
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = burnNames[index];
    button.addEventListener('click', () => {
      slider.value = frameIndex;
      renderFrame();
      slider.focus();
    });
    row.insertCell().append(button);
    row.insertCell().textContent = number(burn.time_s);
    row.insertCell().textContent = number(burn.magnitude_m_s);
    return row;
  });
  byId('transferBurns').replaceChildren(...rows);
  slider.max = frames.length - 1;
  slider.value = frames.findIndex(frame => frame.values['transfer.burn_index'] === 2);
  renderFrame();
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  const payload = {
    method: method.value,
    initial_altitude_m: byId('initialAltitude').valueAsNumber * 1000,
    target_altitude_m: byId('targetAltitude').valueAsNumber * 1000,
  };
  if (method.value === 'lambert') {
    payload.flight_time_s = byId('transferFlightTime').valueAsNumber;
    payload.target_phase_deg = byId('transferPhase').valueAsNumber;
  }
  setBusy(true);
  showStatus('正在求解和积分…');
  try {
    const record = await request(endpoint, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    });
    addOption(record, true);
    archive.value = record.archive_id;
    showRecord(record);
    showStatus(`仿真已归档 · ${record.frames.length} 帧`);
  } catch (error) {
    showStatus(error.message, true);
  } finally {
    setBusy(false);
  }
});

archive.addEventListener('change', async () => {
  if (!archive.value) {
    archive.value = activeRecord?.archive_id ?? '';
    return;
  }
  setBusy(true);
  showStatus('正在读取归档…');
  try {
    const record = await request(`${endpoint}/${archive.value}`);
    showRecord(record);
    showStatus(`正在查看归档 · ${record.frames.length} 帧`);
  } catch (error) {
    archive.value = activeRecord?.archive_id ?? '';
    showStatus(error.message, true);
  } finally {
    setBusy(false);
  }
});

method.addEventListener('change', syncMethod);
slider.addEventListener('input', renderFrame);
byId('transferPrevious').addEventListener('click', () => { slider.stepDown(); renderFrame(); });
byId('transferNext').addEventListener('click', () => { slider.stepUp(); renderFrame(); });
new ResizeObserver(renderFrame).observe(canvas);
syncMethod();

setBusy(true);
request(endpoint).then(records => records.forEach(record => addOption(record))).catch(error => {
  showStatus(error.message, true);
}).finally(() => setBusy(false));
