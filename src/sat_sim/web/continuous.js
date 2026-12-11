/* R7 continuous native console: independent UI over the approved interactive REST API.
   No mock telemetry, hidden autoplay, client-side recovery or TC replay. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = {
    active: false, timer: null, refreshBusy: false,
    selectedId: null, snapshot: null, policy: null, metrics: null, endurance: null, recovery: null,
    focusSelectedStatus: false,
    lastTelemetrySeq: -1, lastEventSeq: -1,
    telemetry: [], events: [], acks: [], gap: null,
    rwConfiguration: null, telemetryStream: null, telemetryCatalog: [], creationPolicy: null,
    sceneTelemetryStream: null, sceneLastTelemetrySeq: -1, sceneSessionId: null,
    sceneAdcsStream: null, sceneAdcsLastTelemetrySeq: -1, sceneTelemetryJoin: null, sceneTelemetryJoinKey: null,
    epsStream: null, epsLastTelemetrySeq: -1, epsFrame: null, adcsFrame: null, orbitFrame: null,
    commStream: null, commLastTelemetrySeq: -1, commFrame: null,
    thermalStream: null, thermalLastTelemetrySeq: -1, thermalFrame: null,
    selectedMechanismDevice: 'battery', selectedMechanismLink: null,
    commandContracts: [], catalogLoading: false, commandSending: false,
    history: null,
  };
  const terminal = new Set(['COMPLETED', 'ABORTED', 'FAILED', 'INTERRUPTED']);
  const sessionStateLabels = {
    READY: '准备就绪', PREPARING: '准备中', RUNNING: '运行中', PAUSED: '已暂停',
    STOPPING: '停止中', STOPPED: '已停止', COMPLETED: '已完成',
    ABORTED: '已中止', FAILED: '失败', INTERRUPTED: '已中断',
  };
  const archiveStateLabels = {
    NOT_CONFIGURED: '未配置归档', NOT_READY: '尚未归档', SEALING: '封存中',
    SEALED: '已封存', FAILED: '归档失败', NOT_APPLICABLE: '不适用',
  };
  const valueText = (val, digits = 3) => {
    const n = Number(val);
    return Number.isFinite(n) ? n.toFixed(digits) : '—';
  };
  async function api(path, options = {}) {
    const token = sessionStorage.getItem('sat-sim-api-token') || '';
    const response = await fetch(path, {
      ...options,
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: 'Bearer ' + token } : {}),
        ...(options.headers || {}),
      },
    });
    const payload = (response.headers.get('content-type') || '').includes('application/json')
      ? await response.json() : await response.text();
    if (!response.ok) {
      const detail = payload?.detail || payload;
      throw new Error(typeof detail === 'string' ? detail : (
        detail?.reason_code || detail?.message || 'HTTP ' + response.status
      ));
    }
    return payload;
  }
  function setText(id, text) {
    const node = $(id);
    if (node) node.textContent = String(text);
  }
  function setStatusText(id, raw, labels, empty) {
    const node = $(id);
    if (!node) return;
    node.dataset.state = raw || '';
    node.title = raw || '';
    node.textContent = raw ? (labels[raw] || `未知状态（${raw}）`) : empty;
  }
  function notice(text, error = false) {
    const target = $('continuousNotice');
    target.classList.remove('hidden');
    target.classList.toggle('error', error);
    target.textContent = text;
  }
  function element(type, text, className) {
    const node = document.createElement(type);
    if (text !== undefined) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function resetTelemetrySelection() {
    state.telemetry = []; state.history = null; state.lastTelemetrySeq = -1; state.gap = null;
    setText('continuousHistoryStatus', '已切换会话或遥测流；需要重新查询原始历史。');
    renderChart(); renderVerifiedHistory();
  }
  function selectSession(sessionId) {
    if (state.selectedId !== sessionId) $('continuousArchiveReplay')?.setSession?.(null, api);
    state.selectedId = sessionId;
    const createDisclosure = $('continuousCreateDetails');
    if (createDisclosure) createDisclosure.open = false;
    state.focusSelectedStatus = true;
    state.snapshot = null; state.metrics = null; state.recovery = null; state.endurance = null;
    state.events = []; state.acks = []; state.lastEventSeq = -1;
    state.rwConfiguration = null; state.telemetryStream = null; state.telemetryCatalog = [];
    state.sceneTelemetryStream = null; state.sceneLastTelemetrySeq = -1; state.sceneSessionId = null;
    state.sceneAdcsStream = null; state.sceneAdcsLastTelemetrySeq = -1;
    state.epsStream = null; state.epsLastTelemetrySeq = -1; state.epsFrame = null; state.adcsFrame = null; state.orbitFrame = null;
    state.commStream = null; state.commLastTelemetrySeq = -1; state.commFrame = null;
    state.thermalStream = null; state.thermalLastTelemetrySeq = -1; state.thermalFrame = null;
    state.sceneTelemetryJoin = null; state.sceneTelemetryJoinKey = null;
    updateCommandAvailability();
    resetTelemetrySelection();
    refresh();
  }
  function renderCreationPolicy(policy) {
    state.creationPolicy = policy;
    const support = policy?.creation?.find(row => row.capability_id === 'whole_spacecraft.unified_native.v1' && row.continuous);
    const button = $('continuousCreateForm')?.querySelector('button[type="submit"]');
    if (button) button.disabled = !support?.supported;
    setText('continuousCreationPolicy', support?.supported
      ? '当前服务支持持续原生整星创建（' + policy.mode + '）；不会转换为限时或自动启动。'
      : '创建不可用：' + (support?.reason_code || 'CAPABILITY_CATALOG_UNAVAILABLE'));
  }
  function hasFourthWheelTelemetry() {
    return state.rwConfiguration === 'pyramid_4'
      && state.telemetryCatalog.find(row => row.stream_id === state.telemetryStream)
        ?.fields.includes('adcs.rw.speed_rad_s_3')
      && state.telemetry.some(frame => {
        const value = frame.values?.['adcs.rw.speed_rad_s_3'];
        return typeof value === 'number' && Number.isFinite(value);
      });
  }
  function continuousTelemetryLabel(field) {
    const labels = {
      'orbit.radius_m': '轨道半径（m）',
      'orbit.altitude_m': '轨道高度（m）',
      'adcs.pointing_error_deg': '姿态指向误差（°）',
      'eps.battery_soc': '电池荷电状态（SOC）',
      'adcs.rw.speed_rad_s_0': '飞轮 1 转速（rad/s）',
      'adcs.rw.speed_rad_s_1': '飞轮 2 转速（rad/s）',
      'adcs.rw.speed_rad_s_2': '飞轮 3 转速（rad/s）',
    };
    return labels[field] || field;
  }
  function renderStreamContract(info) {
    const catalog = info.telemetry_catalog || [];
    if (!catalog.length) throw new Error('SESSION_TELEMETRY_CATALOG_EMPTY');
    state.telemetryCatalog = catalog;
    const sceneStateFields = [
      'orbit.position_m_x', 'orbit.position_m_y', 'orbit.position_m_z',
      'attitude.truth.mrp_BN_x', 'attitude.truth.mrp_BN_y', 'attitude.truth.mrp_BN_z',
      'attitude.truth.quaternion_BN_q0', 'attitude.truth.quaternion_BN_q1',
      'attitude.truth.quaternion_BN_q2', 'attitude.truth.quaternion_BN_q3',
      'attitude.truth.valid',
    ];
    const orbitStream = catalog.find(row => row.stream_id === 'whole.orbit'
      && sceneStateFields.every(field => (row.fields || []).includes(field)));
    const nextSceneStream = orbitStream?.stream_id || null;
    const adcsStateFields = [
      'adcs.rw.speed_rad_s_0', 'adcs.rw.speed_rad_s_1', 'adcs.rw.speed_rad_s_2',
    ];
    const adcsStream = catalog.find(row => row.stream_id === 'whole.adcs'
      && adcsStateFields.every(field => (row.fields || []).includes(field)));
    const nextAdcsStream = adcsStream?.stream_id || null;
    const epsFields = ['eps.battery_soc','eps.solar_array_power_w','eps.net_power_w','eps.battery_energy_j','eps.battery_capacity_j'];
    const epsStream = catalog.find(row => row.stream_id === 'whole.eps'
      && epsFields.every(field => (row.fields || []).includes(field)));
    const nextEpsStream = epsStream?.stream_id || null;
    const commFields = ['comm.active','comm.tx_enabled','comm.downlink_bps','comm.cumulative_delivered_bits','data.storage_bits','data.cumulative_admitted_bits'];
    const commStream = catalog.find(row => row.stream_id === 'whole.comm'
      && commFields.every(field => (row.fields || []).includes(field)));
    const nextCommStream = commStream?.stream_id || null;
    const thermalFields = ['thermal.payload_temp_k','thermal.node_heat_input_battery_w','thermal.node_heat_input_adcs_w',
      'thermal.node_heat_input_payload_w','thermal.node_heat_input_comm_w','thermal.node_heat_input_structure_w','thermal.node_heat_input_solar_panel_w'];
    const thermalStream = catalog.find(row => row.stream_id === 'whole.thermal'
      && thermalFields.every(field => (row.fields || []).includes(field)));
    const nextThermalStream = thermalStream?.stream_id || null;
    if (state.commStream !== nextCommStream) { state.commStream = nextCommStream; state.commLastTelemetrySeq = -1; state.commFrame = null; renderCrossSubsystemModel(); }
    if (state.thermalStream !== nextThermalStream) { state.thermalStream = nextThermalStream; state.thermalLastTelemetrySeq = -1; state.thermalFrame = null; renderCrossSubsystemModel(); }
    if (state.epsStream !== nextEpsStream) {
      state.epsStream = nextEpsStream;
      state.epsLastTelemetrySeq = -1;
      state.epsFrame = null;
      renderEpsDeviceModel();
    }
    const nextSceneSessionId = info.session?.session_id || state.selectedId;
    const joinKey = JSON.stringify([
      nextSceneSessionId, info.orbit_epoch_utc, info.orbit_frame, info.orbit_time_system,
      nextSceneStream, nextAdcsStream,
    ]);
    if (state.sceneSessionId !== nextSceneSessionId || state.sceneTelemetryStream !== nextSceneStream) {
      state.sceneSessionId = nextSceneSessionId;
      state.sceneTelemetryStream = nextSceneStream;
      state.sceneLastTelemetrySeq = -1;
    }
    if (state.sceneAdcsStream !== nextAdcsStream) {
      state.sceneAdcsStream = nextAdcsStream;
      state.sceneAdcsLastTelemetrySeq = -1;
    }
    if (state.sceneTelemetryJoinKey !== joinKey) {
      state.sceneTelemetryJoinKey = joinKey;
      state.sceneTelemetryJoin = nextSceneStream && nextAdcsStream
        && info.orbit_epoch_utc && info.orbit_frame === 'N_INERTIAL' && info.orbit_time_system === 'UTC'
        ? window.SatScene?.createStrictTelemetryTimeJoin?.({
          sessionId: nextSceneSessionId, epochUtc: info.orbit_epoch_utc,
          frame: info.orbit_frame, timeSystem: info.orbit_time_system,
          orbitStreamId: nextSceneStream, adcsStreamId: nextAdcsStream, maxPending: 256,
        }) || null
        : null;
    }
    if (!catalog.some(row => row.stream_id === state.telemetryStream)) {
      state.telemetryStream = (catalog.find(row => row.stream_id === 'whole.continuous')
        || [...catalog].sort((a,b) => a.sample_s-b.sample_s)[0]).stream_id;
      resetTelemetrySelection();
    }
    const select = $('continuousStream');
    select.replaceChildren();
    catalog.forEach(row => {
      const option = element('option', (row.stream_id === 'whole.orbit' ? '轨道定位（场景）' : row.stream_id) + ' / ' + row.sample_s + ' s');
      option.value = row.stream_id; select.append(option);
    });
    select.value = state.telemetryStream;
    const fields = catalog.find(row => row.stream_id === state.telemetryStream).fields || [];
    const signal = $('continuousSignal');
    fields.forEach(field => {
      if (![...signal.options].some(option => option.value === field)) {
        const option = element('option', continuousTelemetryLabel(field)); option.value = field; option.title = field; signal.append(option);
      }
    });
    [...signal.options].forEach(option => {
      option.disabled = !fields.includes(option.value)
        || (option.id === 'continuousRw4SignalOption' && !hasFourthWheelTelemetry());
    });
    if (!fields.includes(signal.value)) signal.value = fields[0] || '';
    const channels = $('continuousHistoryChannels');
    fields.forEach(field => {
      if (![...channels.querySelectorAll('input')].some(input => input.value === field)) {
        const label = element('label'); const input = element('input');
        input.type = 'checkbox'; input.value = field; label.append(input, document.createTextNode(field)); channels.append(label);
      }
    });
    channels.querySelectorAll('input').forEach(input => {
      input.disabled = !fields.includes(input.value); if (input.disabled) input.checked = false;
    });
  }
  function renderSelectedSessionSummary() {
    const host = $('continuousSelectedSessionSummary');
    if (!host) return;
    const session = state.snapshot?.session;
    host.replaceChildren();
    const eyebrow = element('span', '当前会话');
    const title = element('strong', session?.session_id || '尚未选择会话');
    const level = {whole_spacecraft:'整星', subsystem:'分系统', component:'单机'}[session?.capability_id?.split('.')[0]];
    const detail = element('small', session
      ? [
          level,
          '持续实时',
          sessionStateLabels[session.state] || session.state || '状态未知',
          valueText(session.sim_time_s, 2) + ' s',
          valueText(session.rate || 1, 1) + '×',
        ].filter(Boolean).join(' · ')
      : '创建新会话或从列表中选择已有会话。');
    if (session?.terminal_error || session?.archive_error) detail.title = session.terminal_error || session.archive_error;
    host.append(eyebrow, title, detail);
    host.dataset.state = session?.state || 'NONE';
  }

  function renderSessionList(sessions) {
    const target = $('continuousSessionList');
    target.replaceChildren();
    if (!state.createDisclosureInitialized) {
      const disclosure = $('continuousCreateDetails');
      if (disclosure) disclosure.open = sessions.length === 0;
      state.createDisclosureInitialized = true;
    }
    renderSelectedSessionSummary();
    setText('continuousSessionCount', sessions.length);
    if (!sessions.length) {
      target.append(element('p', '尚无持续会话，填写上方表单创建。', 'continuous-muted'));
      return;
    }
    const orderedSessions = [...sessions].sort((a, b) =>
      Number(b.session_id === state.selectedId) - Number(a.session_id === state.selectedId));
    orderedSessions.forEach((session) => {
      const node = element('button', '', 'continuous-session' +
        (session.session_id === state.selectedId ? ' active' : ''));
      node.type = 'button';
      node.append(
        element('strong', session.session_id),
        element('span', session.state + ' · ' + valueText(session.sim_time_s, 1) + ' s'),
      );
      node.addEventListener('click', () => selectSession(session.session_id));
      target.append(node);
    });
  }
  function renderInterrupted(items) {
    const target = $('continuousInterruptedList');
    target.replaceChildren();
    if (!items.length) {
      target.append(element('p', '未发现待处理的中断工作区。', 'continuous-muted'));
      return;
    }
    items.forEach((item) => {
      const card = element('div', undefined, 'continuous-interrupted-item');
      card.append(element('strong', item.session_id), element('span',
        item.reason_code || item.state || '不可自动接管'));
      target.append(card);
    });
  }
  function formatBytes(bytes) {
    if (bytes === null || bytes === undefined || !Number.isFinite(Number(bytes))) return '—';
    const val = Math.max(0, Number(bytes));
    if (val < 1024) return val.toFixed(0) + ' B';
    if (val < 1048576) return (val / 1024).toFixed(1) + ' KiB';
    if (val < 1073741824) return (val / 1048576).toFixed(1) + ' MiB';
    return (val / 1073741824).toFixed(2) + ' GiB';
  }
  function renderObservability() {
    const data = state.metrics;
    const live = data && data.session_id === state.selectedId;
    setText('continuousWallElapsed', live ? valueText(data.wall_elapsed_s, 1) + ' s' : '—');
    setText('continuousResidentBytes', live && data.process.available
      ? formatBytes(data.process.resident_bytes) : '—');
    setText('continuousCpuTime', live && data.process.available
      ? valueText(data.process.cpu_time_s, 2) + ' CPU s' : '—');
    setText('continuousTelemetryLag', live && data.telemetry.lag_wall_s !== null
      ? valueText(data.telemetry.lag_wall_s, 2) + ' s' : '—');
    setText('continuousDurableFrames', live && data.telemetry.durable_frame_count !== null
      ? data.telemetry.durable_frame_count : '—');
    setText('continuousDiskStatus', live
      ? (formatBytes(data.telemetry.durable_bytes) + ' / ' +
          formatBytes(data.disk?.free_bytes))
      : '—');
    setText('continuousMonitorHealth', live ? data.telemetry.status : '尚无采样');
    setText('continuousMetricScope', live
      ? ((data.process.scope === 'BASILISK_CHILD'
          ? '采样对象：受管 Basilisk 子进程'
          : '采样对象：API 与 Basilisk 同一进程') +
          '；CPU 为累计核心秒（非使用率）；运行时长从会话对象创建算起，含准备/暂停；' +
          '不可用指标不会使用估算值替代。')
      : '数值来自操作系统与遥测账本；暂无采样。');
  }
  function renderEndurance() {
    const monitor = state.endurance;
    const active = monitor?.recording_status === 'RECORDING';
    const available = Boolean(state.selectedId);
    setText('continuousEnduranceStatus', monitor?.recording_status || '尚未采集');
    setText('continuousEnduranceSamples', monitor?.sample_count ?? 0);
    setText('continuousEnduranceAlerts', Object.values(monitor?.alerts || {})
      .reduce((a, b) => a + Number(b || 0), 0));
    setText('continuousEnduranceEligible', monitor?.summary?.eligible_for_manual_24h_review
      ? '待人工审核' : '未达到');
    setText('continuousEnduranceReason',
      monitor?.reason_code || (active
        ? '真实墙钟定时采样进行中；告警不会自动控制 Basilisk。'
        : monitor?.summary?.observed_wall_span_s !== undefined
          ? '已记录墙钟区间 ' + valueText(monitor.summary.observed_wall_span_s, 1) + ' s；24 小时资格不会自动判为通过。'
          : '证据与原生仿真相互独立，不会停止、恢复或重放遥控。'));
    $('continuousEnduranceStart').disabled = !available || active ||
      (monitor && monitor.recording_status !== 'NOT_STARTED');
    $('continuousEnduranceStop').disabled = !active;
    $('continuousEnduranceEvidence').disabled = !monitor?.evidence_available;
    $('continuousEnduranceSummary').disabled = !monitor?.summary;
  }
  async function changeEndurance(action) {
    if (!state.selectedId) return;
    const id = encodeURIComponent(state.selectedId);
    if (action === 'stop' && !confirm('停止监测并写出长稳验收摘要？这不会停止 Basilisk 持续仿真。')) return;
    const body = action === 'start'
      ? { sample_interval_s: Number($('continuousEnduranceInterval').value) } : {};
    try {
      state.endurance = await api('/interactive/continuous/sessions/' + id +
        '/endurance/' + action, { method: 'POST', body: JSON.stringify(body) });
      renderEndurance();
      notice(action === 'start' ? '长稳证据采集已启动。' :
        '采样已停止，正式摘要已生成；持续仿真不受影响。');
    } catch (e) { notice('长稳采集操作失败：' + e.message, true); }
  }
  async function auditEndurance() {
    if (!state.selectedId) return;
    try {
      const id = encodeURIComponent(state.selectedId);
      const report = await api('/interactive/continuous/sessions/' + id + '/endurance/audit');
      const label = ({
        INCOMPLETE: '采集尚未完成',
        BLOCKED: '证据不可信，禁止验收',
        NOT_QUALIFIED: '证据完整，但尚未满足 24h 验收条件',
        REVIEW_ELIGIBLE: '具备人工复核资格（尚未正式通过）',
      })[report.verdict] || '未知结果';
      const original = report.original_source_audit;
      const sourceInfo = report.original_sources_verified
        ? '；原始状态事件 ' + (original?.state?.events ?? '—') +
            ' 条；SQLite 遥控 ' + (original?.tc_ledger?.accepted_commands ?? '—') +
            ' 条；ACK/Outbox ' + (original?.tc_ledger?.outbox_events ?? '—') +
            ' 条；原始核验 ' + (original?.status || '不可确认')
        : '；原始事件/遥控账本：未完成一致性核验';
      setText('continuousEnduranceAuditResult',
        '独立复核：' + label + '；样本 ' + (report.samples ?? '—') +
        '；真实运行墙钟 ' + valueText(report.observed_running_wall_s, 1) + ' s' +
        '；原生 RSS 增长率 ' + valueText(report.rss_growth_mib_per_hour, 2) +
        ' MiB/h' + sourceInfo +
        '；原因：' + (report.reason_codes || []).join('、'));
    } catch (e) {
      setText('continuousEnduranceAuditResult', '证据核验失败：' + e.message);
    }
  }
  async function exportEndurance(format) {
    if (!state.selectedId) return;
    const id = encodeURIComponent(state.selectedId);
    const token = sessionStorage.getItem('sat-sim-api-token') || '';
    const path = '/interactive/continuous/sessions/' + id +
      '/endurance/' + format;
    try {
      const response = await fetch(path, {
        headers: token ? { Authorization: 'Bearer ' + token } : {},
      });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const file = await response.blob();
      const url = URL.createObjectURL(file);
      const link = document.createElement('a');
      link.href = url;
      link.download = state.selectedId + (format === 'summary'
        ? '-endurance-summary.json' : '-endurance-evidence.jsonl');
      link.click();
      URL.revokeObjectURL(url);
    } catch (e) { notice('证据导出失败：' + e.message, true); }
  }
  function renderRecovery() {
    const report = state.recovery;
    const sameSession = report?.session_id === state.selectedId;
    const data = sameSession ? report : null;
    const rows = $('continuousRecoveryOwners');
    rows.replaceChildren();
    setText('continuousRecoveryVerdict', data?.restart_readiness || '未检查');
    setText('continuousRecoveryOwnerTotal', data?.mandatory_owner_count ?? '—');
    setText('continuousRecoveryOwnerRestorable', data?.restorable_owner_count ?? '—');
    setText('continuousRecoveryAtSim', data ? valueText(data.sim_time_s, 2) + ' s' : '—');
    setText('continuousRecoveryMissing', data
      ? '恢复禁止原因：' + data.reason_code + '；尚缺 ' +
        (data.blocking_requirements || []).join('、') +
        '。现有部分原生状态仅用于观测，不是完整恢复检查点。'
      : '先暂停已经推进过的原生会话，再检查各状态所有者。自动恢复保持关闭。');
    (data?.owners || []).forEach((item) => {
      const line = element('div', undefined, 'continuous-log-item');
      line.append(element('strong', item.owner), element('small',
        item.status + ' · 原生导出：' + item.native_state_export +
        ' · 导入：' + item.native_state_import +
        ' · 对照：' + item.cross_process_restart_parity));
      rows.append(line);
    });
    $('continuousRecoveryAuditBtn').disabled =
      !state.selectedId || state.snapshot?.session?.state !== 'PAUSED';
    $('continuousRecoveryExportBtn').disabled = !data;
  }
  async function auditNativeRecovery() {
    if (!state.selectedId) return;
    try {
      const id = encodeURIComponent(state.selectedId);
      const report = await api('/interactive/continuous/sessions/' + id + '/recovery/readiness');
      state.recovery = { ...report, session_id: state.selectedId };
      renderRecovery();
      notice('已读取真实 Basilisk 暂停边界状态：自动恢复仍未获得准入。');
    } catch (e) {
      notice('原生恢复覆盖检查失败：' + e.message, true);
    }
  }
  function exportNativeRecovery() {
    if (!state.recovery || state.recovery.session_id !== state.selectedId) return;
    const file = new Blob([JSON.stringify(state.recovery, null, 2)], {
      type: 'application/json',
    });
    const url = URL.createObjectURL(file);
    const link = document.createElement('a');
    link.href = url;
    link.download = state.selectedId + '-native-recovery-readiness.json';
    link.click();
    URL.revokeObjectURL(url);
  }
  function syncSessionColumnOrder() {
    const grid = document.querySelector('#continuousView .continuous-grid');
    if (!grid) return;
    const primary = grid.querySelector('.continuous-main');
    const sidebar = grid.querySelector('.continuous-sidebar');
    const first = window.matchMedia('(max-width: 850px)').matches && state.selectedId ? primary : sidebar;
    // Reorder DOM as well as presentation, so keyboard and reading order agree.
    if (first && grid.firstElementChild !== first) grid.insertBefore(first, grid.firstElementChild);
    const session = state.snapshot?.session;
    const mobileControlsActive = window.matchMedia('(max-width: 760px)').matches && Boolean(session) && !terminal.has(session.state);
    const mobileSlot = $('continuousMobileControls');
    const toolbar = $('continuousSessionToolbar');
    const slot = mobileControlsActive ? mobileSlot : $('continuousSessionActionSlot');
    const focused = toolbar.contains(document.activeElement) ? document.activeElement : null;
    mobileSlot.classList.toggle('hidden', !mobileControlsActive);
    if (toolbar.parentElement !== slot) {
      slot.appendChild(toolbar);
      if (focused) focused.focus({preventScroll:true});
    }
    $('continuousView').dataset.mobileControlsActive = String(mobileControlsActive);
  }
  function renderStatus() {
    const info = state.snapshot;
    const session = info?.session;
    syncSessionColumnOrder();
    if (state.focusSelectedStatus && session?.session_id === state.selectedId) {
      state.focusSelectedStatus = false;
      if (state.active && window.matchMedia('(max-width: 850px)').matches) {
        requestAnimationFrame(() => {
          const heading = $('continuousStatusHeading');
          heading.focus({preventScroll:true});
          heading.scrollIntoView({block:'start'});
        });
      }
    }
    renderSelectedSessionSummary();
    const live = Boolean(session) && !terminal.has(session.state);
    const mode = info?.runtime_mode || state.policy?.mode || '未连接';
    setText('continuousRuntimeMode', mode === 'SUPERVISED_NATIVE_CHILD'
      ? '原生独立进程' : '原生进程内');
    setStatusText('continuousState', session?.state, sessionStateLabels, '未选择');
    setText('continuousSimTime', valueText(session?.sim_time_s, 2) + ' s');
    window.MissionDisplay?.sessionPhases($('continuousSessionPhases'), session);
    setText('continuousLiveRate', valueText(session?.rate || 1, 1) + '×');
    setStatusText('continuousArchive', session?.archive_status, archiveStateLabels, '—');
    $('continuousArchiveReplay')?.setSession?.(session, api, state.telemetryCatalog);
    setText('continuousChildPid', info?.native_child_pid ?? '进程内运行 / 未启动');
    setText('continuousWriterEpoch', info?.writer_epoch ?? '—');
    const fence = info?.parent_death_fence;
    const fenceLabel = fence?.kind === 'WINDOWS_JOB_KILL_ON_CLOSE'
      ? 'Windows 作业对象父进程退出保护：已安装'
      : fence?.kind === 'LINUX_PR_SET_PDEATHSIG_SIGKILL'
        ? 'Linux 内核父进程死亡栅栏：已安装'
        : '操作系统父进程退出保护：已安装';
    setText('continuousParentFence', fence?.supported
      ? fenceLabel
      : (mode === 'SUPERVISED_NATIVE_CHILD' ? '未证明有操作系统父进程死亡保护' : '进程内模式：不适用子进程死亡保护'));
    setText('continuousErrorDetail', session?.terminal_error || session?.archive_error || '');
    document.querySelectorAll('[data-continuous-action]').forEach((button) => {
      const action = button.dataset.continuousAction;
      button.disabled = state.controlSending || !live || (
        action === 'start' ? session.state !== 'READY'
          : action === 'pause' ? session.state !== 'RUNNING'
          : action === 'resume' ? session.state !== 'PAUSED'
          : action === 'step' ? session.state !== 'PAUSED'
          : !['READY', 'RUNNING', 'PAUSED'].includes(session.state)
      );
    });
    updateCommandAvailability();
  }
  function continuousEventLabel(event) {
    const labels = {
      READY: '会话已就绪', RUNNING: '仿真开始运行', PAUSED: '仿真已暂停',
      COMPLETED: '仿真正常完成', FAILED: '仿真执行失败', ABORTED: '仿真已中止',
      INTERRUPTED: '仿真发生中断', STOPPING: '正在停止仿真',
    };
    const stateLabel = labels[String(event.state || '').toUpperCase()] || event.state || '状态未知';
    const previous = event.previous_state
      ? (labels[String(event.previous_state).toUpperCase()] || event.previous_state) + ' → '
      : '';
    return previous + stateLabel;
  }

  function continuousAckLabel(ack) {
    const labels = {
      QUEUED: '已排队，等待执行',
      ACKNOWLEDGED: '服务端已确认',
      ACKED: '服务端已确认',
      ACCEPTED: '服务端已接收',
      REJECTED: '指令已拒绝',
      EXECUTED: '指令已执行',
      COMPLETED: '指令执行完成',
      FAILED: '指令执行失败',
      ABORTED: '指令已中止',
      CANCELLED: '指令已取消',
    };
    return (labels[String(ack.state || '').toUpperCase()] || ack.state || '状态未知')
      + ' · ' + (ack.operation || ack.command_id || '遥控指令');
  }

  function renderLog(id, rows, formatter) {
    const node = $(id);
    node.replaceChildren();
    const tail = rows.slice(-20).reverse();
    if (!tail.length) {
      node.append(element('p', '当前尚无记录。', 'continuous-muted'));
      return;
    }
    tail.forEach((row) => {
      const line = element('div', undefined, 'continuous-log-item');
      line.append(element('strong', formatter(row)), element('small',
        [row.state ? '原始状态 ' + row.state : '', row.reason_code,
          row.sim_time_s === null || row.sim_time_s === undefined
            ? '' : valueText(row.sim_time_s, 2) + ' s'].filter(Boolean).join(' · ')));
      node.append(line);
    });
  }
  function renderChart() {
    const canvas = $('continuousChart');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const ratio = Math.min(2, window.devicePixelRatio || 1);
    const width = Math.max(320, Math.round(canvas.clientWidth || 800));
    const height = Math.max(200, Math.round(canvas.clientHeight || 265));
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    ctx.scale(ratio, ratio);
    ctx.clearRect(0, 0, width, height);
    // Do not advertise RW4 from a UI form alone. Only expose it after an
    // actual stream frame contains the native fourth-wheel speed channel.
    const rw4Option = $('continuousRw4SignalOption');
    if (rw4Option) {
      const hasRw4Telemetry = hasFourthWheelTelemetry();
      rw4Option.disabled = !hasRw4Telemetry;
      rw4Option.hidden = !hasRw4Telemetry;
      if (!hasRw4Telemetry && $('continuousSignal').value === rw4Option.value) {
        $('continuousSignal').value = 'orbit.radius_m';
      }
    }
    const key = $('continuousSignal').value;
    // A missing/null/non-number TM sample is not a physical zero.
    // Preserve gaps in the drawn line rather than connecting across them.
    const samples = state.telemetry.map((frame) => {
      const t = frame.sim_time_s;
      const raw = frame.values?.[key];
      return typeof t === 'number' && Number.isFinite(t)
        && typeof raw === 'number' && Number.isFinite(raw)
        ? { t, v: raw } : null;
    });
    const points = samples.filter(Boolean);
    const padding = { left: 57, right: 20, top: 20, bottom: 30 };
    const x0 = padding.left, x1 = width - padding.right;
    const y0 = height - padding.bottom, y1 = padding.top;
    ctx.strokeStyle = 'rgba(130,145,160,.3)';
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i += 1) {
      const y = y1 + (y0 - y1) * i / 4;
      ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x1, y); ctx.stroke();
    }
    ctx.fillStyle = '#7890a6';
    ctx.font = '12px system-ui';
    if (!points.length) {
      ctx.fillText('尚无原生遥测数据，请启动会话。', x0 + 20, height / 2);
      return;
    }
    let minT = points[0].t, maxT = points[points.length - 1].t;
    let minV = Math.min(...points.map((p) => p.v));
    let maxV = Math.max(...points.map((p) => p.v));
    if (maxT <= minT) maxT = minT + 1;
    if (maxV <= minV) { minV -= 1; maxV += 1; }
    const margin = (maxV - minV) * 0.08;
    minV -= margin; maxV += margin;
    ctx.fillText(valueText(maxV, 2), 2, y1 + 8);
    ctx.fillText(valueText(minV, 2), 2, y0);
    ctx.fillText(valueText(minT, 1) + 's', x0, height - 7);
    ctx.fillText(valueText(maxT, 1) + 's', x1 - 38, height - 7);
    ctx.strokeStyle = '#24a7c8';
    ctx.lineWidth = 2.1;
    ctx.beginPath();
    let connected = false;
    samples.forEach((p) => {
      if (!p) { connected = false; return; }
      const x = x0 + (x1 - x0) * (p.t - minT) / (maxT - minT);
      const y = y0 - (y0 - y1) * (p.v - minV) / (maxV - minV);
      if (!connected) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      connected = true;
    });
    ctx.stroke();
  }
  function renderVerifiedHistory() {
    const canvas = $('continuousHistoryChart');
    const legend = $('continuousHistoryLegend');
    if (!canvas || !legend) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const ratio = Math.min(2, window.devicePixelRatio || 1);
    const width = Math.max(360, canvas.clientWidth || 800);
    const height = Math.max(180, canvas.clientHeight || 260);
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    ctx.scale(ratio, ratio);
    ctx.clearRect(0, 0, width, height);
    legend.replaceChildren();
    const record = state.history;
    const x0 = 52, x1 = width - 25, y0 = height - 28, y1 = 20;
    ctx.strokeStyle = 'rgba(130,145,160,.35)';
    ctx.fillStyle = '#7890a6';
    ctx.font = '11px system-ui';
    for (let i = 0; i <= 4; i += 1) {
      const y = y1 + (y0 - y1) * i / 4;
      ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x1, y); ctx.stroke();
    }
    ctx.fillText('100%', 3, y1 + 7);
    ctx.fillText('0%', 17, y0);
    if (!record || !record.frames?.length) {
      ctx.fillText('尚无经过校验的历史时间窗采样。', x0 + 15, height / 2);
      return;
    }
    const selected = record.selectedFields || [];
    const colors = ['#24a7c8', '#bf7de1', '#e2a14b'];
    selected.forEach((field, index) => {
      const values = record.frames.map(frame => frame.values?.[field])
        .filter(v => typeof v === 'number' && Number.isFinite(v));
      if (!values.length) return;
      const min = Math.min(...values), max = Math.max(...values);
      const line = document.createElement('p');
      line.textContent = field + '：真实 min=' + valueText(min, 6)
        + '；max=' + valueText(max, 6)
        + (min === max ? '（常量）' : '');
      line.style.color = colors[index];
      legend.append(line);
      ctx.strokeStyle = colors[index]; ctx.lineWidth = 2;
      ctx.beginPath();
      let connected = false, previousSeq = null;
      for (const frame of record.frames) {
        const value = frame.values?.[field];
        const valid = typeof value === 'number' && Number.isFinite(value)
          && !['GAP', 'INVALID'].includes(frame.quality);
        if (!valid) {
          connected = false;
          previousSeq = frame.sequence;
          continue;
        }
        const x = x0 + (x1 - x0) * (frame.sim_time_s - record.start_s)
          / (record.end_s - record.start_s);
        const normalized = min === max ? .5 : (value - min) / (max - min);
        const y = y0 - normalized * (y0 - y1);
        if (!connected || (previousSeq !== null && frame.sequence !== previousSeq + 1)) {
          ctx.moveTo(x, y);
        } else ctx.lineTo(x, y);
        connected = true;
        previousSeq = frame.sequence;
      }
      ctx.stroke();
    });
    ctx.fillStyle = '#7890a6';
    ctx.fillText(valueText(record.start_s, 2) + 's', x0, height - 6);
    ctx.fillText(valueText(record.end_s, 2) + 's', Math.max(x0, x1 - 56), height - 6);
  }

  async function queryVerifiedHistory() {
    const sessionId = state.selectedId;
    const streamId = state.telemetryStream;
    state.history = null;
    renderVerifiedHistory();
    if (!sessionId) {
      setText('continuousHistoryStatus', '请先选择持续仿真会话。'); return;
    }
    const stateName = state.snapshot?.session?.state;
    if (!['READY', 'PAUSED', 'COMPLETED', 'FAILED', 'ABORTED'].includes(stateName)) {
      setText('continuousHistoryStatus', '请先暂停或结束会话，再从稳定的持久化日志中核验精确历史。'); return;
    }
    const start_s = Number($('continuousHistoryStart').value);
    const end_s = Number($('continuousHistoryEnd').value);
    const fields = Array.from($('continuousHistoryChannels')
      .querySelectorAll('input:checked')).map(node => node.value);
    if (!Number.isFinite(start_s) || !Number.isFinite(end_s) || start_s < 0 || end_s <= start_s) {
      setText('continuousHistoryStatus', '时间区间无效，结束时间必须大于起始时间。'); return;
    }
    if (!fields.length || fields.length > 3) {
      setText('continuousHistoryStatus', '请勾选 1～3 个要对比的参量。'); return;
    }
    const query = new URLSearchParams({
      start_s: String(start_s), end_s: String(end_s),
      fields: fields.join(','), max_rows: '3000',
    });
    setText('continuousHistoryStatus', '正在读取并核验留存遥测的哈希链…');
    try {
      const response = await api('/interactive/sessions/'
        + encodeURIComponent(sessionId) + '/telemetry-history/' + encodeURIComponent(streamId) + '?'
        + query.toString());
      if (sessionId !== state.selectedId || streamId !== state.telemetryStream) return;
      state.history = { ...response, selectedFields: fields };
      setText('continuousHistoryStatus', response.frame_count
        + ' 条真实留存采样；时间窗 ' + start_s + '～' + end_s
        + ' s；哈希链已验证；无抽样/插值。'
        + (response.gaps?.length ? ' 检出序号缺口 ' + response.gaps.length + ' 处。' : ''));
      renderVerifiedHistory();
    } catch (error) {
      if (sessionId !== state.selectedId || streamId !== state.telemetryStream) return;
      const help = error.message === 'HISTORY_TOO_MANY_SAMPLES_NARROW_WINDOW'
        ? '此窗口内超过 3000 条记录，请缩小起止时间。'
        : error.message === 'HISTORY_REQUIRES_PAUSED_OR_TERMINAL_SESSION'
        ? '正在运行或状态发生变化，请先暂停后重试。'
        : '原始日志查询失败：' + error.message;
      setText('continuousHistoryStatus', help);
    }
  }

  function renderEpsDeviceModel() {
    const frame = state.epsFrame;
    const values = frame?.values || {};
    const valid = key => frame?.quality === 'GOOD'
      && typeof values[key] === 'number' && Number.isFinite(values[key]);
    setText('continuousEpsQuality', !state.epsStream ? '未提供 EPS 独立遥测'
      : (!frame ? '等待 EPS 遥测' : (frame.quality === 'GOOD' ? 'GOOD · ' + frame.sim_time_s.toFixed(2) + ' s'
        : '质量异常 · ' + frame.quality)));
    setText('continuousDeviceBatterySoc', valid('eps.battery_soc')
      ? (values['eps.battery_soc'] * 100).toFixed(1) + '%' : '—');
    setText('continuousDeviceSolarPower', valid('eps.solar_array_power_w')
      ? values['eps.solar_array_power_w'].toFixed(2) + ' W' : '—');
    setText('continuousDeviceNetPower', valid('eps.net_power_w')
      ? values['eps.net_power_w'].toFixed(2) + ' W' : '—');
    const solar = valid('eps.solar_array_power_w') ? values['eps.solar_array_power_w'].toFixed(2) + ' W' : '不可用';
    const net = valid('eps.net_power_w') ? values['eps.net_power_w'].toFixed(2) + ' W' : '不可用';
    const provenance = frame ? ' · whole.eps / seq ' + frame.sequence + ' / ' + frame.sim_time_s.toFixed(3) + ' s' : '';
    setText('continuousEpsLinks', '太阳电池阵 → 供电母线：' + solar
      + '；供电母线净功率平衡：' + net + provenance
      + '。');
    const branches = [
      ['姿控', 'eps.branch.adcs_power_w'],
      ['载荷', 'eps.branch.payload_power_w'],
      ['测控通信', 'eps.branch.comm_power_w'],
      ['热控加热器', 'eps.branch.heater_power_w'],
      ['母线交付', 'eps.branch.total_power_w'],
    ].map(([label, key]) => label + ' ' + (valid(key) ? values[key].toFixed(2) + ' W' : '不可用'));
    setText('continuousEpsBranches', branches.join(' · '));
    renderOperationalDeviceModel();
  }
  const operationalDevices = [
    {id:'battery',name:'蓄电池',streams:['eps','thermal'],fields:[['SOC','eps','eps.battery_soc','ratio'],['储能','eps','eps.battery_energy_j','J'],['接收热功率','thermal','thermal.node_heat_input_battery_w','W']],links:[['solar-to-bus','太阳阵输出','eps','eps.solar_array_power_w','W'],['bus-net','电源净功率','eps','eps.net_power_w','W'],['battery-heat','蓄电池节点热输入','thermal','thermal.node_heat_input_battery_w','W']]},
    {id:'solar',name:'太阳电池阵',streams:['eps','thermal'],fields:[['输出功率','eps','eps.solar_array_power_w','W'],['节点热输入','thermal','thermal.node_heat_input_solar_panel_w','W']],links:[['solar-output','太阳阵输出功率','eps','eps.solar_array_power_w','W'],['solar-heat','太阳阵节点热输入','thermal','thermal.node_heat_input_solar_panel_w','W']]},
    {id:'pdu',name:'配电单元 / 母线',streams:['eps'],fields:[['总交付功率','eps','eps.branch.total_power_w','W'],['姿控支路','eps','eps.branch.adcs_power_w','W'],['载荷支路','eps','eps.branch.payload_power_w','W'],['通信支路','eps','eps.branch.comm_power_w','W'],['热控支路','eps','eps.branch.heater_power_w','W']],links:[['bus-total','母线总交付功率','eps','eps.branch.total_power_w','W'],['bus-adcs','母线 → 姿控','eps','eps.branch.adcs_power_w','W'],['bus-payload','母线 → 载荷','eps','eps.branch.payload_power_w','W'],['bus-comm','母线 → 通信','eps','eps.branch.comm_power_w','W'],['bus-heater','母线 → 热控','eps','eps.branch.heater_power_w','W']]},
    {id:'adcs',name:'姿态控制 / 反作用轮',streams:['adcs','eps','thermal'],fields:[['轮 1 测量转速','adcs','adcs.rw.measured_speed_rad_s_0','rad/s'],['轮 2 测量转速','adcs','adcs.rw.measured_speed_rad_s_1','rad/s'],['轮 3 测量转速','adcs','adcs.rw.measured_speed_rad_s_2','rad/s'],['支路功率','eps','eps.branch.adcs_power_w','W'],['节点热输入','thermal','thermal.node_heat_input_adcs_w','W']],links:[['adcs-power','姿控支路实际功率','eps','eps.branch.adcs_power_w','W'],['adcs-heat','姿控节点热输入','thermal','thermal.node_heat_input_adcs_w','W']]},
    {id:'payload',name:'任务载荷',streams:['eps','comm','thermal'],fields:[['供电功率','eps','eps.branch.payload_power_w','W'],['存储占用','comm','data.storage_bits','bit'],['载荷温度','thermal','thermal.payload_temp_k','K']],links:[['payload-power','载荷支路实际功率','eps','eps.branch.payload_power_w','W'],['payload-heat','载荷节点热输入','thermal','thermal.node_heat_input_payload_w','W'],['payload-data','星上存储占用','comm','data.storage_bits','bit']]},
    {id:'comm',name:'测控通信 / 发射机',streams:['eps','comm'],fields:[['通信活动','comm','comm.active','flag'],['发射使能','comm','comm.tx_enabled','flag'],['下传速率','comm','comm.downlink_bps','bit/s'],['累计交付','comm','comm.cumulative_delivered_bits','bit'],['供电功率','eps','eps.branch.comm_power_w','W']],links:[['comm-power','通信支路实际功率','eps','eps.branch.comm_power_w','W'],['comm-rate','实际下传速率','comm','comm.downlink_bps','bit/s'],['comm-active','通信活动状态','comm','comm.active','flag']]},
    {id:'thermal',name:'热控系统',streams:['eps','thermal'],fields:[['载荷温度','thermal','thermal.payload_temp_k','K'],['电池节点热输入','thermal','thermal.node_heat_input_battery_w','W'],['姿控节点热输入','thermal','thermal.node_heat_input_adcs_w','W'],['加热器支路功率','eps','eps.branch.heater_power_w','W']],links:[['thermal-heater','加热器支路实际功率','eps','eps.branch.heater_power_w','W'],['thermal-payload','载荷节点热输入','thermal','thermal.node_heat_input_payload_w','W'],['thermal-battery','电池节点热输入','thermal','thermal.node_heat_input_battery_w','W']]},
  ];
  function renderOperationalDeviceModel() {
    const host = document.getElementById('continuousDeviceModelList');
    if (!host) return;
    if (!host.dataset.bound) {
      host.addEventListener('click', event => {
        const linkButton = event.target.closest('[data-link-id]');
        if (linkButton && host.contains(linkButton)) {
          state.selectedMechanismLink = linkButton.dataset.linkId;
          renderOperationalDeviceModel();
          return;
        }
        const button = event.target.closest('[data-device-id]');
        if (!button || !host.contains(button)) return;
        state.selectedMechanismDevice = button.dataset.deviceId;
        state.selectedMechanismLink = null;
        renderOperationalDeviceModel();
      });
      host.dataset.bound = 'true';
    }
    const topology = document.getElementById('continuousMechanismTopology');
    if (topology && !topology.dataset.bound) {
      const activate = target => {
        const node = target.closest('[data-device-id]');
        if (node && topology.contains(node)) { state.selectedMechanismDevice = node.dataset.deviceId; state.selectedMechanismLink = null; renderOperationalDeviceModel(); return true; }
        const link = target.closest('[data-link-id]');
        if (link && topology.contains(link)) { state.selectedMechanismLink = link.dataset.linkId; renderOperationalDeviceModel(); return true; }
        return false;
      };
      topology.addEventListener('click', event => { activate(event.target); });
      topology.addEventListener('keydown', event => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        const target = event.target.closest('[data-device-id],[data-link-id]');
        if (!target || !topology.contains(target)) return;
        event.preventDefault(); activate(target);
      });
      topology.dataset.bound = 'true';
    }
    const threeCanvas = document.getElementById('realtimeSpacecraftCanvas');
    if (threeCanvas && !threeCanvas.dataset.selectionBound) {
      window.addEventListener('satellite-device-select', event => {
        const id = event.detail?.deviceId;
        if (!operationalDevices.some(device => device.id === id)) return;
        state.selectedMechanismDevice = id; state.selectedMechanismLink = null; renderOperationalDeviceModel();
      });
      window.addEventListener('satellite-mechanism-link-select', event => {
        const id = ({solar:'solar-output',adcs:'bus-adcs',payload:'bus-payload',comm:'bus-comm',thermal:'bus-heater',downlink:'comm-rate'})[event.detail?.linkId];
        if (!id) return;
        state.selectedMechanismLink = id; renderOperationalDeviceModel();
      });
      threeCanvas.dataset.selectionBound = 'true';
    }
    const frames = {eps:state.epsFrame,adcs:state.adcsFrame,comm:state.commFrame,thermal:state.thermalFrame};
    const frameFor = key => frames[key] && frames[key].quality === 'GOOD' && frames[key].session_id === state.selectedId ? frames[key] : null;
    const selectedThreeLink = ({'solar-output':'solar','bus-adcs':'adcs','bus-payload':'payload','bus-comm':'comm','bus-heater':'thermal','comm-rate':'downlink','payload-data':'downlink','battery-heat':'thermal'})[state.selectedMechanismLink] || null;
    window.SatRealtimeSpacecraftModel?.update({
      eps:frameFor('eps'), adcs:frameFor('adcs'), comm:frameFor('comm'), thermal:frameFor('thermal'),
      selectedDevice:state.selectedMechanismDevice, selectedLink:selectedThreeLink,
    });
    const selected = operationalDevices.find(item => item.id === state.selectedMechanismDevice) || operationalDevices[0];
    state.selectedMechanismDevice = selected.id;
    host.replaceChildren();
    operationalDevices.forEach(device => {
      const good = device.streams.some(key => frameFor(key));
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'button button-ghost';
      button.dataset.deviceId = device.id; button.setAttribute('aria-pressed',String(device.id === selected.id));
      button.textContent = device.name + ' · ' + (good ? 'GOOD' : '不可用');
      host.append(button);
    });
    const fieldRows = selected.fields.map(([label,stream,key,unit]) => {
      const frame = frameFor(stream), value = frame?.values?.[key];
      if (!frame || value === undefined || value === null || (typeof value === 'number' && !Number.isFinite(value))) return label + '：不可用';
      let shown = value;
      if (unit === 'ratio') shown = (Number(value)*100).toFixed(2) + '%';
      else if (unit === 'K') shown = Number(value).toFixed(2) + ' K (' + (Number(value)-273.15).toFixed(2) + ' °C)';
      else if (unit === 'flag') shown = (value === true || value === 1) ? '是' : '否';
      else if (typeof value === 'number') shown = Number(value).toFixed(3) + (unit ? ' ' + unit : '');
      return label + '：' + shown + ' [' + stream + ' #' + frame.sequence + ' @ ' + frame.sim_time_s.toFixed(3) + ' s]';
    });
    const usedFrames = selected.streams.map(key=>frameFor(key)).filter(Boolean);
    const aligned = usedFrames.length === selected.streams.length && usedFrames.every(frame=>frame.sim_time_s === usedFrames[0].sim_time_s);
    setText('continuousDeviceModelQuality',aligned ? '设备关联流同刻 GOOD' : '独立质量域 · 未完全同刻');
    setText('continuousDeviceSelectedName',selected.name);
    setText('continuousDeviceSelectedQuality',usedFrames.length ? usedFrames.map(frame=>frame.stream+':'+frame.quality).join(' · ') : '不可用');
    setText('continuousDeviceSelectedTime',aligned ? usedFrames[0].sim_time_s.toFixed(3)+' s' : '各流独立时间');
    setText('continuousDeviceSelectedDetail',fieldRows.join('；') + '。');
    const linkHost = document.getElementById('continuousDeviceModelLinks');
    if (linkHost) {
      if (!linkHost.dataset.bound) {
        linkHost.addEventListener('click', event => {
          const button = event.target.closest('[data-link-id]');
          if (!button || !linkHost.contains(button)) return;
          state.selectedMechanismLink = button.dataset.linkId;
          renderOperationalDeviceModel();
        });
        linkHost.dataset.bound = 'true';
      }
      linkHost.replaceChildren();
      const heading = document.createElement('p'); heading.className = 'continuous-muted';
      heading.textContent = '关联机理链路（原生测量；状态关联不单独构成因果证明）：'; linkHost.append(heading);
      selected.links.forEach(([linkId,label,stream,key,unit]) => {
        const frame = frameFor(stream), value = frame?.values?.[key];
        let shown = '不可用';
        if (frame && value !== undefined && value !== null && !(typeof value === 'number' && !Number.isFinite(value))) {
          if (unit === 'flag') shown = (value === true || value === 1) ? '是' : '否';
          else if (unit === 'K') shown = Number(value).toFixed(2) + ' K';
          else if (typeof value === 'number') shown = Number(value).toFixed(3) + (unit ? ' ' + unit : '');
          else shown = String(value);
        }
        const button = document.createElement('button'); button.type = 'button'; button.className = 'button button-ghost';
        button.dataset.linkId = linkId; button.setAttribute('aria-pressed',String(state.selectedMechanismLink === linkId));
        button.textContent = label + ' · ' + shown + (frame ? ' · ' + stream + ' #' + frame.sequence : '');
        linkHost.append(button);
      });
    }
    const topologyLinks = {
      mechanismLinkSolarBus: ['solar-output','eps','eps.solar_array_power_w'],
      mechanismLinkBusAdcs: ['bus-adcs','eps','eps.branch.adcs_power_w'],
      mechanismLinkBusPayload: ['bus-payload','eps','eps.branch.payload_power_w'],
      mechanismLinkBusComm: ['bus-comm','eps','eps.branch.comm_power_w'],
      mechanismLinkBusThermal: ['bus-heater','eps','eps.branch.heater_power_w'],
      mechanismLinkPayloadData: ['payload-data','comm','data.storage_bits'],
      mechanismLinkCommDownlink: ['comm-rate','comm','comm.downlink_bps'],
      mechanismLinkThermalBattery: ['battery-heat','thermal','thermal.node_heat_input_battery_w'],
    };
    Object.entries(topologyLinks).forEach(([elementId,[linkId,stream,key]]) => {
      const element = document.getElementById(elementId);
      if (!element) return;
      const frame = frameFor(stream), value = frame?.values?.[key];
      const observed = Boolean(frame && value !== undefined && value !== null
        && !(typeof value === 'number' && !Number.isFinite(value)));
      element.classList.toggle('is-observed',observed);
      element.classList.toggle('is-selected',state.selectedMechanismLink === linkId);
      element.setAttribute('aria-label',observed ? linkId + ' 已观测' : linkId + ' 不可用');
      element.setAttribute('aria-pressed',String(state.selectedMechanismLink === linkId));
    });
    const nodeMap = {battery:'mechanismNodeBattery',solar:'mechanismNodeSolar',pdu:'mechanismNodeBus',
      adcs:'mechanismNodeAdcs',payload:'mechanismNodePayload',comm:'mechanismNodeComm',thermal:'mechanismNodeThermal'};
    Object.entries(nodeMap).forEach(([deviceId,elementId]) => {
      const element = document.getElementById(elementId);
      if (element) { element.classList.toggle('is-selected',state.selectedMechanismDevice === deviceId); element.setAttribute('aria-pressed',String(state.selectedMechanismDevice === deviceId)); }
    });
  }
  function renderCrossSubsystemModel() {
    const comm = state.commFrame, commValues = comm?.values || {};
    const thermal = state.thermalFrame, thermalValues = thermal?.values || {};
    const valid = (frame, values, key) => frame?.quality === 'GOOD'
      && typeof values[key] === 'number' && Number.isFinite(values[key]);
    const validFlag = (frame, values, key) => frame?.quality === 'GOOD'
      && (typeof values[key] === 'boolean' || values[key] === 0 || values[key] === 1);
    const thermalGood = thermal && thermal.quality === 'GOOD';
    const commGood = comm && comm.quality === 'GOOD';
    const alignedFrames = [state.epsFrame, state.adcsFrame, state.orbitFrame, thermal, comm];
    const completeSnapshot = alignedFrames.every(frame => frame && frame.quality === 'GOOD'
      && frame.session_id === state.selectedId);
    const alignedTime = completeSnapshot && alignedFrames.every(frame => frame.sim_time_s === alignedFrames[0].sim_time_s);
    setText('continuousMechanismQuality', [
      state.thermalStream ? (thermalGood ? '热控 GOOD' : '热控不可用') : '未提供热控流',
      state.commStream ? (commGood ? '测控 GOOD' : '测控不可用') : '未提供测控流',
      alignedTime ? '五流同刻快照' : '跨流尚未精确对齐',
    ].join(' · '));
    setText('continuousMechanismPayloadTemp', valid(thermal, thermalValues, 'thermal.payload_temp_k')
      ? (thermalValues['thermal.payload_temp_k'] - 273.15).toFixed(2) + ' °C' : '—');
    setText('continuousMechanismDownlink', valid(comm, commValues, 'comm.downlink_bps')
      ? commValues['comm.downlink_bps'].toFixed(2) + ' bit/s' : '—');
    setText('continuousMechanismStorage', valid(comm, commValues, 'data.storage_bits')
      ? commValues['data.storage_bits'].toFixed(0) + ' bit' : '—');
    const heat = ['battery','adcs','payload','comm','structure','solar_panel'].map(node => {
      const key = 'thermal.node_heat_input_' + node + '_w';
      return node + ' ' + (valid(thermal, thermalValues, key) ? thermalValues[key].toFixed(2) + ' W' : '不可用');
    }).join('；');
    const tx = validFlag(comm, commValues, 'comm.tx_enabled') ? (commValues['comm.tx_enabled'] ? '发射使能' : '发射未使能') : '发射状态不可用';
    const active = validFlag(comm, commValues, 'comm.active') ? (commValues['comm.active'] ? '通信活动' : '通信未活动') : '通信状态不可用';
    const source = [thermal && 'thermal seq ' + thermal.sequence + ' @ ' + thermal.sim_time_s.toFixed(3) + ' s',
      comm && 'comm seq ' + comm.sequence + ' @ ' + comm.sim_time_s.toFixed(3) + ' s'].filter(Boolean).join(' · ');
    const alignment = alignedTime ? '跨流仿真时刻严格一致：' + alignedFrames[0].sim_time_s.toFixed(3) + ' s（EPS #' + state.epsFrame.sequence + ' · ADCS #' + state.adcsFrame.sequence + ' · ORBIT #' + state.orbitFrame.sequence + ' · THERMAL #' + thermal.sequence + ' · COMM #' + comm.sequence + '）。' : '各流独立显示；未满足同会话、同仿真时刻时不建立跨流联动。';
    setText('continuousMechanismLinks', alignment + ' 热节点输入：' + heat + '。通信链路：' + active + ' / ' + tx + '。' + (source ? '来源：' + source : ''));
    renderOperationalDeviceModel();
  }
  function latest() {
    const frame = state.telemetry[state.telemetry.length - 1];
    const vals = frame?.values || {};
    const valid = (key) => typeof vals[key] === 'number' && Number.isFinite(vals[key]);
    setText('continuousOrbit', valid('orbit.radius_m') ?
      valueText(vals['orbit.radius_m'], 1) + ' m' : '—');
    setText('continuousPointing', valid('adcs.pointing_error_deg') ?
      valueText(vals['adcs.pointing_error_deg'], 3) + '°' : '—');
    setText('continuousSoc', valid('eps.battery_soc') ?
      valueText(vals['eps.battery_soc'] * 100, 1) + '%' : '—');
    setText('continuousGapBadge', state.gap ? '缓冲缺口 · ' +
      state.gap.dropped_count : (frame ? '遥测已同步' : '暂无遥测'));
    renderChart();
  }
  async function refresh() {
    if (!state.active || state.refreshBusy) return;
    state.refreshBusy = true;
    try {
      const [overview, creationPolicy] = await Promise.all([api('/interactive/continuous/overview'), api('/interactive/capabilities')]);
      renderCreationPolicy(creationPolicy);
      state.policy = overview;
      const sessions = overview.sessions || [];
      if (!state.selectedId && sessions.length) {
        const activeSession = sessions.find(session => !terminal.has(String(session.state || '').toUpperCase()));
        state.selectedId = (activeSession || sessions[0]).session_id;
      }
      if (state.selectedId && !sessions.some((s) => s.session_id === state.selectedId)) {
        state.selectedId = null;
        state.snapshot = null;
        state.rwConfiguration = null;
      }
      setText('continuousConnectionBadge', '服务已连接 · ' +
        (overview.mode === 'SUPERVISED_NATIVE_CHILD' ? '独立原生进程' : '进程内原生'));
      renderSessionList(sessions);
      renderInterrupted(overview.interrupted_workspaces || []);
      if (!state.selectedId) { state.metrics = null; state.endurance = null; state.recovery = null; renderStatus(); renderObservability(); renderEndurance(); renderRecovery(); return; }
      const selectedId = state.selectedId;
      const id = encodeURIComponent(selectedId);
      const info = await api('/interactive/continuous/sessions/' + id + '/status');
      if (selectedId !== state.selectedId) return;
      renderStreamContract(info);
      renderOperationalDeviceModel();
      const selectedStream = state.telemetryStream;
      const sceneStream = state.sceneTelemetryStream;
      const sceneTelemetryRequest = sceneStream && sceneStream !== selectedStream
        ? api('/interactive/sessions/' + id + '/telemetry/' + encodeURIComponent(sceneStream) + '?after_sequence=' + state.sceneLastTelemetrySeq)
        : Promise.resolve(null);
      const sceneAdcsTelemetryRequest = state.sceneAdcsStream && state.sceneAdcsStream !== selectedStream
        ? api('/interactive/sessions/' + id + '/telemetry/' + encodeURIComponent(state.sceneAdcsStream)
          + '?after_sequence=' + state.sceneAdcsLastTelemetrySeq)
        : Promise.resolve(null);
      const epsTelemetryRequest = state.epsStream && state.epsStream !== selectedStream
        ? api('/interactive/sessions/' + id + '/telemetry/' + encodeURIComponent(state.epsStream)
          + '?after_sequence=' + state.epsLastTelemetrySeq)
        : Promise.resolve(null);
      const commTelemetryRequest = state.commStream && state.commStream !== selectedStream
        ? api('/interactive/sessions/' + id + '/telemetry/' + encodeURIComponent(state.commStream) + '?after_sequence=' + state.commLastTelemetrySeq)
        : Promise.resolve(null);
      const thermalTelemetryRequest = state.thermalStream && state.thermalStream !== selectedStream
        ? api('/interactive/sessions/' + id + '/telemetry/' + encodeURIComponent(state.thermalStream) + '?after_sequence=' + state.thermalLastTelemetrySeq)
        : Promise.resolve(null);
      const [tm, sceneTm, sceneAdcsTm, epsTm, commTm, thermalTm, events, acks, metrics, endurance, nativeConfig] = await Promise.all([
        api('/interactive/sessions/' + id + '/telemetry/' + encodeURIComponent(selectedStream) + '?after_sequence=' + state.lastTelemetrySeq),
        sceneTelemetryRequest,
        sceneAdcsTelemetryRequest,
        epsTelemetryRequest,
        commTelemetryRequest,
        thermalTelemetryRequest,
        api('/interactive/sessions/' + id + '/events?after_sequence=' + state.lastEventSeq),
        api('/interactive/sessions/' + id + '/commands'),
        api('/interactive/continuous/sessions/' + id + '/observability'),
        api('/interactive/continuous/sessions/' + id + '/endurance/status'),
        state.rwConfiguration === null
          ? api('/interactive/continuous/sessions/' + id + '/configuration')
          : Promise.resolve(null),
      ]);
      if (info.session.session_id !== state.selectedId || selectedStream !== state.telemetryStream) return;
      if (nativeConfig) {
        state.rwConfiguration =
          nativeConfig.native_initial_values?.rw_configuration || 'orthogonal_3';
      }
      state.snapshot = info;
      state.metrics = metrics;
      renderRecovery();
      state.endurance = endurance;
      state.gap = tm.gap || null;
      const joinMeta = {
        sessionId: selectedId, epochUtc: info.orbit_epoch_utc,
        frame: info.orbit_frame, timeSystem: info.orbit_time_system,
        orbitStreamId: sceneStream, adcsStreamId: state.sceneAdcsStream,
      };
      const applyScenePair = pair => {
        if (pair) window.SatScene?.updateAdcsTelemetry(pair, {
          sourceId: selectedId, epochUtc: info.orbit_epoch_utc,
          timeSystem: info.orbit_time_system, frame: info.orbit_frame,
          orbitStreamId: sceneStream, adcsStreamId: state.sceneAdcsStream,
        });
      };
      window.SatScene?.setTelemetrySessionContext?.({
        sourceId: selectedId,
        capabilityId: info.session?.capability_id,
        lifecycleState: info.session?.state,
      });
      const applySceneFrame = frame => {
        if (!sceneStream || frame.sequence <= state.sceneLastTelemetrySeq) return;
        state.sceneLastTelemetrySeq = frame.sequence;
        const accepted = window.SatScene?.updateTelemetry(frame, {
          epochUtc: info.orbit_epoch_utc,
          timeSystem: info.orbit_time_system,
          frame: info.orbit_frame,
          sourceId: selectedId,
          streamId: sceneStream,
          sourceLabel: '持续原生 Basilisk 会话',
          capabilityId: info.session?.capability_id,
          lifecycleState: info.session?.state,
        });
        state.orbitFrame = accepted && frame.quality === 'GOOD' ? frame : null;
        if (accepted && state.sceneTelemetryJoin) {
          const pair = state.sceneTelemetryJoin.accept('orbit', frame, joinMeta);
          if (pair) applyScenePair(pair);
          else window.SatScene?.setAdcsTelemetryPending?.(
            `等待精确配对 · orbit seq ${frame.sequence} · pending ${state.sceneTelemetryJoin.pendingCount()}`
          );
        }
      };
      const applyAdcsFrame = frame => {
        if (!state.sceneAdcsStream || frame.sequence <= state.sceneAdcsLastTelemetrySeq) return;
        state.sceneAdcsLastTelemetrySeq = frame.sequence;
        state.adcsFrame = frame.quality === 'GOOD' ? frame : null;
        if (frame.quality !== 'GOOD') {
          window.SatScene?.invalidateAdcsTelemetry?.('ADCS 数据质量 ' + String(frame.quality || 'UNKNOWN'));
          return;
        }
        if (state.sceneTelemetryJoin) {
          const pair = state.sceneTelemetryJoin.accept('adcs', frame, joinMeta);
          if (pair) applyScenePair(pair);
          else window.SatScene?.setAdcsTelemetryPending?.(
            `等待精确配对 · ADCS seq ${frame.sequence} · pending ${state.sceneTelemetryJoin.pendingCount()}`
          );
        }
      };
      (tm.frames || []).forEach(frame => {
        if (frame.sequence > state.lastTelemetrySeq) {
          state.telemetry.push(frame);
          state.lastTelemetrySeq = frame.sequence;
          if (selectedStream === sceneStream) applySceneFrame(frame);
          if (selectedStream === state.sceneAdcsStream) applyAdcsFrame(frame);
          if (selectedStream === state.epsStream) { state.epsLastTelemetrySeq = frame.sequence; state.epsFrame = frame.quality === 'GOOD' ? frame : null; renderEpsDeviceModel(); }
          if (selectedStream === state.commStream) { state.commLastTelemetrySeq = frame.sequence; state.commFrame = frame.quality === 'GOOD' ? frame : null; renderCrossSubsystemModel(); }
          if (selectedStream === state.thermalStream) { state.thermalLastTelemetrySeq = frame.sequence; state.thermalFrame = frame.quality === 'GOOD' ? frame : null; renderCrossSubsystemModel(); }
        }
      });
      if (sceneTm?.gap) {
        // A dropped spatial frame breaks the physical-time association chain.
        window.SatScene?.invalidateAdcsTelemetry?.('轨道遥测序列缺口 ' + sceneTm.gap.dropped_count);
      }
      if (sceneAdcsTm?.gap) {
        window.SatScene?.invalidateAdcsTelemetry?.('ADCS 遥测序列缺口 ' + sceneAdcsTm.gap.dropped_count);
      }
      if (sceneTm) (sceneTm.frames || []).forEach(applySceneFrame);
      if (sceneAdcsTm) (sceneAdcsTm.frames || []).forEach(applyAdcsFrame);
      if (epsTm?.gap) {
        state.epsFrame = null;
        renderEpsDeviceModel();
      }
      if (epsTm) {
        (epsTm.frames || []).forEach(frame => {
          if (frame.sequence <= state.epsLastTelemetrySeq) return;
          state.epsLastTelemetrySeq = frame.sequence;
          state.epsFrame = frame.quality === 'GOOD' ? frame : null;
        });
        renderEpsDeviceModel();
      }
      if (commTm?.gap) state.commFrame = null;
      if (commTm) (commTm.frames || []).forEach(frame => {
        if (frame.sequence <= state.commLastTelemetrySeq) return;
        state.commLastTelemetrySeq = frame.sequence; state.commFrame = frame.quality === 'GOOD' ? frame : null;
      });
      if (thermalTm?.gap) state.thermalFrame = null;
      if (thermalTm) (thermalTm.frames || []).forEach(frame => {
        if (frame.sequence <= state.thermalLastTelemetrySeq) return;
        state.thermalLastTelemetrySeq = frame.sequence; state.thermalFrame = frame.quality === 'GOOD' ? frame : null;
      });
      if (commTm || thermalTm) renderCrossSubsystemModel();
      if (state.telemetry.length > 280) state.telemetry.splice(0, state.telemetry.length - 280);
      (events.events || []).forEach((ev) => {
        if (ev.sequence > state.lastEventSeq) {
          state.events.push(ev);
          state.lastEventSeq = ev.sequence;
        }
      });
      if (state.events.length > 60) state.events.splice(0, state.events.length - 60);
      state.acks = (acks.acks || []).slice(-60);
      renderStatus();
      renderObservability();
      renderEndurance();
      latest();
      renderLog('continuousEventList', state.events, continuousEventLabel);
      renderLog('continuousAckList', state.acks, continuousAckLabel);
    } catch (error) {
      renderCreationPolicy(null);
      setText('continuousConnectionBadge', '连接异常');
      notice('持续会话状态读取失败：' + error.message, true);
    } finally {
      state.refreshBusy = false;
    }
  }
  function updateRwNativeInitialLayout() {
    const four = document.querySelector('[data-native-key="rw_configuration"]')?.value === 'pyramid_4';
    $('continuousRw4InitialLabel')?.classList.toggle('hidden', !four);
    $('continuousRw4MomentumLabel')?.classList.toggle('hidden', !four);
    const rw4Momentum = document.querySelector('[data-native-key="rw_max_momentum_nms_3"]');
    if (rw4Momentum) {
      rw4Momentum.disabled = !four;
      rw4Momentum.required = four;
    }
    const rw4 = document.querySelector('[data-native-key="rw_initial_speed_rad_s_3"]');
    if (rw4) {
      rw4.disabled = !four;
      rw4.required = four;
    }
    updateRwFrictionNativeInitialLayout();
    updateRwTorqueInitialLayout();
    updateRwElectricalInitialLayout();
    updateRwGeometryInitialLayout();
  }
  function resetRwGeometryAxesForTopology() {
    const four = document.querySelector('[data-native-key="rw_configuration"]')?.value === 'pyramid_4';
    const scale = 1 / Math.sqrt(3);
    const pyramids = [[1, 1, 1], [1, -1, -1], [-1, 1, -1], [-1, -1, 1]];
    for (let i = 0; i < 4; i += 1) {
      for (let j = 0; j < 3; j += 1) {
        const component = ['x', 'y', 'z'][j];
        const field = document.querySelector('[data-native-key="rw_axis_b_' + component + '_' + i + '"]');
        if (field) field.value = four ? String(pyramids[i][j] * scale) : String(Number(i === j));
      }
    }
  }
  function updateRwGeometryInitialLayout() {
    const perWheel = document.querySelector('[data-native-key="rw_geometry_mode"]')?.value === 'per_wheel';
    const four = document.querySelector('[data-native-key="rw_configuration"]')?.value === 'pyramid_4';
    $('continuousRwGeometryEditor')?.classList.toggle('hidden', !perWheel);
    const sharedRadius = document.querySelector('[data-native-key="rw_mount_radius_m"]');
    if (sharedRadius) {
      sharedRadius.disabled = perWheel;
      sharedRadius.required = !perWheel;
    }
    for (let i = 0; i < 4; i += 1) {
      const visible = perWheel && (i < 3 || four);
      $('continuousRwGeometryWheel_' + i)?.classList.toggle('hidden', !visible);
      for (const kind of ['axis', 'mount']) for (const component of ['x', 'y', 'z']) {
        const key = kind === 'axis' ? 'rw_axis_b_' + component + '_' + i : 'rw_mount_b_' + component + '_m_' + i;
        const field = document.querySelector('[data-native-key="' + key + '"]');
        if (field) {
          field.disabled = !visible;
          field.required = visible;
        }
      }
    }
  }
  function handleRwTopologyChange() {
    resetRwGeometryAxesForTopology();
    updateRwNativeInitialLayout();
  }
  function updateRwTorqueInitialLayout() {
    const enabled = Boolean($('continuousRwTorqueIndependentToggle')?.checked);
    const four = document.querySelector('[data-native-key="rw_configuration"]')?.value === 'pyramid_4';
    for (let i = 0; i < 4; i += 1) {
      const visible = enabled && (i < 3 || four);
      $('continuousRwTorque_' + i)?.classList.toggle('hidden', !visible);
      const control = document.querySelector('[data-native-key="rw_max_torque_nm_' + i + '"]');
      if (control) {
        control.disabled = !visible;
        control.required = visible;
      }
    }
  }
  function updateRwElectricalInitialLayout() {
    const independent = Boolean($('continuousRwElectricalIndependentToggle')?.checked);
    const four = document.querySelector('[data-native-key="rw_configuration"]')?.value === 'pyramid_4';
    for (let i = 0; i < 4; i += 1) {
      const visible = independent && (i < 3 || four);
      $('continuousRwElectrical_' + i)?.classList.toggle('hidden', !visible);
      for (const base of ['rw_motor_current_limit_a', 'rw_motor_torque_constant_nm_per_a']) {
        const field = document.querySelector('[data-native-key="' + base + '_' + i + '"]');
        if (field) {
          // Seed each wheel from the operator's *current shared settings*
          // only the first time it is enabled. Subsequent mode/topology
          // toggles must preserve per-wheel edits instead of resetting them.
          if (visible && field.dataset.electricalSeeded !== 'true') {
            const shared = document.querySelector('[data-native-key="' + base + '"]');
            if (shared) field.value = shared.value;
            field.dataset.electricalSeeded = 'true';
          }
          field.disabled = !visible;
          field.required = visible;
        }
      }
    }
  }
  function updateRwFrictionNativeInitialLayout() {
    const mode = document.querySelector('[data-native-key="rw_friction_mode"]')?.value || 'disabled';
    const enabled = mode === 'coulomb_viscous';
    const perWheel = mode === 'per_wheel';
    const four = document.querySelector('[data-native-key="rw_configuration"]')?.value === 'pyramid_4';
    $('continuousRwPerWheelHelp')?.classList.toggle('hidden', !perWheel);
    for (const type of ['coulomb', 'viscous']) {
      for (let i = 0; i < 4; i += 1) {
        const visible = perWheel && (i < 3 || four);
        $('continuousRwFriction_' + type + '_' + i)?.classList.toggle('hidden', !visible);
        const suffix = type === 'coulomb' ? 'nm' : 'nms';
        const control = document.querySelector('[data-native-key="rw_' + type + '_friction_' + suffix + '_' + i + '"]');
        if (control) {
          control.disabled = !visible;
          control.required = visible;
        }
      }
    }
    for (const [key, labelId] of [
      ['rw_coulomb_friction_nm', 'continuousRwCoulombLabel'],
      ['rw_viscous_friction_nms', 'continuousRwViscousLabel'],
    ]) {
      $(labelId)?.classList.toggle('hidden', !enabled);
      const control = document.querySelector('[data-native-key="' + key + '"]');
      if (control) {
        control.disabled = !enabled;
        control.required = enabled;
      }
    }
  }
  function continuousCreationPayload() {
    const initial_configuration = {};
    document.querySelectorAll('#continuousCreateForm [data-native-group][data-native-key]').forEach((field) => {
      if (field.disabled) return;
      const group = field.dataset.nativeGroup;
      initial_configuration[group] ||= {};
      const value = field.type === 'checkbox' ? field.checked : (field.type === 'number' ? Number(field.value) : field.value);
      initial_configuration[group][field.dataset.nativeKey] = value;
    });
    return {
      session_id: $('continuousSessionId').value.trim(),
      initial_configuration,
      quantum_s: Number($('continuousQuantum').value),
      rate: Number($('continuousRate').value),
      paced: $('continuousPaced').checked,
      initial_horizon_s: Number($('continuousHorizon').value),
    };
  }
  async function createSession(event) {
    event.preventDefault();
    if (!$('continuousCreateForm').reportValidity()) return;
    try {
      const policy = await api('/interactive/capabilities');
      renderCreationPolicy(policy);
      const support = policy.creation?.find(row => row.capability_id === 'whole_spacecraft.unified_native.v1' && row.continuous);
      if (!support?.supported) throw new Error(support?.reason_code || 'CAPABILITY_CATALOG_UNAVAILABLE');
      const body = continuousCreationPayload();
      const review = $('continuousCreateReview');
      if (review.open && review.querySelector('pre').textContent !== JSON.stringify(body, null, 2)) {
        review.querySelector('pre').textContent = JSON.stringify(body, null, 2);
        throw new Error('参数已更新，请检查后再次创建。');
      }
      const result = await api('/interactive/continuous/sessions', {
        method: 'POST', body: JSON.stringify(body),
      });
      state.selectedId = result.session_id;
      review.open = false;
      const createDisclosure = $('continuousCreateDetails');
      if (createDisclosure) createDisclosure.open = false;
      state.telemetryStream = null;
      state.focusSelectedStatus = true;
      state.metrics = null;
      state.endurance = null;
      state.recovery = null;
      state.telemetry = []; state.history = null; state.events = []; state.acks = [];
      state.rwConfiguration = null;
      state.lastTelemetrySeq = -1; state.lastEventSeq = -1;
      setText('continuousInitialConfigStatus',
        '已将运行前参数写入本次原生会话；配置在模型创建后不可修改。');
      notice('已使用当前整星配置创建 Basilisk 原生持续会话；单机和分系统不可作为独立持续会话运行。');
      await refresh();
    } catch (e) { notice('创建失败：' + e.message, true); }
  }
  async function control(action) {
    if (!state.selectedId || state.controlSending) return;
    if (action === 'stop' && !confirm('确认停止持续仿真并归档？停止后不能继续当前物理状态。')) return;
    state.controlSending = true;
    renderStatus();
    try {
      await api('/interactive/sessions/' + encodeURIComponent(state.selectedId) + '/control', {
        method: 'POST', body: JSON.stringify({ action }),
      });
      notice({ start: '启动请求已提交', pause: '暂停请求已提交', resume: '继续请求已提交',
        step: '单步推进请求已提交', stop: '停止与归档请求已提交' }[action] || '控制请求已提交');
      await refresh();
    } catch (e) { notice('会话控制失败：' + e.message, true); }
    finally { state.controlSending = false; renderStatus(); }
  }
  const commandLabels = {
    'session.mode.set': '整星 · 切换运行模式',
    'mission.timeline.load': '整星 · 装载任务时间线',
    'mission.timeline.control.set': '整星 · 时间线启停与取消',
    'adcs.target.set': 'ADCS · 设置姿态目标',
    'adcs.strategy.set': 'ADCS · 切换姿控策略',
    'adcs.control.set': 'ADCS · 控制使能',
    'adcs.actuator.set': 'ADCS · 切换主用执行机构',
    'thermal.heater.control.set': '热控 · 加热器启停',
    'thermal.heater.parameters.set': '热控 · 加热器参数',
    'propulsion.burn.set': '推进 · 点火与停止',
    'adcs.fault.inject': 'ADCS · 注入故障',
    'eps.load.set': 'EPS · 负载开关',
    'eps.protection.set': 'EPS · 保护开关',
    'eps.fault.inject': 'EPS · 注入故障',
    'comm_data.generate': '通信数传 · 生成数据',
    'payload.observation.set': '请求或停止载荷观测',
    'payload.data_rate.set': '设置载荷数据生成率',
    'comm_data.downlink.set': '通信数传 · 下行设置',
    'comm_data.station.set': '通信数传 · 选择下传地面站',
    'adcs.wheel.operating_limit.set': '设置反作用轮轮速或动量上限',
    'adcs.wheel.drive.set': '设置反作用轮驱动',
    'adcs.sensor.timing.set': '设置敏感器输出周期或复位',
    'adcs.sensor.calibration.set': '设置敏感器标定修正',
    'propulsion.thruster.authorization.set': '设置推力器点火授权',
    'eps.solar_array.tracking.set': '设置太阳电池阵跟踪',
    'eps.battery.power_limit.set': '设置蓄电池充放电功率上限',
    'eps.power_sink.set': '控制独立功率负载',
    'eps.pdu.recovery.set': '设置配电恢复策略',
    'eps.pdu.shedding.set': '设置低电量卸载顺序',
    'thermal.heater.sensor.set': '选择加热器控温测点',
    'thermal.radiator.control.set': '设置散热器展开模式',
    'payload.instrument.mode.set': '设置载荷仪器模式',
    'payload.sensor.sequence.set': '执行载荷采集序列',
    'comm_data.transmitter.mode.set': '设置发射机开关',
    'comm_data.station.reception.set': '设置地面站接收计划',
    'comm_data.link_budget.threshold.set': '设置下行链路门限',
    'comm_data.antenna.pointing.set': '设置天线跟踪与停驻',
    'comm_data.transmitter.power.set': '设置发射功率',
    'comm_data.transmitter.frequency.set': '设置下行载波频率',
    'payload.sensor.exposure.set': '设置载荷传感器采集参数',
    'adcs.sensor.route.set': '设置姿控敏感器主备',
    'adcs.magnetic_unloading.set': '启停磁卸载',
    'adcs.magnetic_bar.drive.set': '设置磁棒驱动',
    'adcs.cmg.home.set': 'CMG 框架归位',
    'adcs.cmg.drive.set': '设置 CMG 框架驱动',
    'wheel.torque.set': '设置反作用轮力矩',
    'comm_data.queue.set': '通信数传 · 设置下传队列调度',
    'comm_data.queue.routing.set': '设置队列优先级与分流',
    'comm_data.storage.permission.set': '设置存储分区读写许可',
    'comm_data.storage.read_range.set': '设置分区下传范围',
    'propulsion.tank.feed.set': '设置贮箱供给',
    'comm_data.modcod.set': '通信数传 · 切换调制编码档位',
    'comm_data.fault.inject': '通信数传 · 注入故障',
  };
  const legacyCommands = new Set([
    'session.mode.set', 'adcs.target.set', 'adcs.control.set', 'adcs.fault.inject',
  ]);
  const commandContract = () => state.commandContracts.find(
    (item) => item.operation === $('continuousOperation').value
  );
  function updateCommandAvailability() {
    const session = state.snapshot?.session;
    $('continuousCommandSubmit').disabled = !(session
      && session.session_id === state.selectedId
      && ['READY', 'RUNNING', 'PAUSED'].includes(session.state)
      && commandContract() && !state.catalogLoading && !state.commandSending);
  }
  async function loadCommandCatalog() {
    if (state.catalogLoading) return;
    state.catalogLoading = true;
    updateCommandAvailability();
    setText('continuousCommandCatalogStatus', '正在从后端获取已注册命令…');
    try {
      const payload = await api('/interactive/commands/catalog');
      const contracts = Array.isArray(payload?.commands) ? payload.commands : [];
      if (!contracts.length) throw new Error('后端未提供已注册命令');
      state.commandContracts = contracts;
      const select = $('continuousOperation');
      const previous = select.value;
      select.replaceChildren();
      contracts.forEach((item) => {
        const option = document.createElement('option');
        option.value = item.operation;
        option.textContent = commandLabels[item.operation] || item.operation;
        select.append(option);
      });
      if (contracts.some((item) => item.operation === previous)) select.value = previous;
      setText('continuousCommandCatalogStatus',
        '已连接服务器遥控目录：' + contracts.length + ' 类指令；最终由后端执行权限与参数校验。');
      changeOperation();
    } catch (error) {
      state.commandContracts = [];
      updateCommandAvailability();
      setText('continuousCommandCatalogStatus', '遥控目录不可用，发送已禁用：' + error.message);
      notice('获取服务器遥控目录失败：' + error.message, true);
    } finally {
      state.catalogLoading = false;
      updateCommandAvailability();
    }
  }
  function changeOperation() {
    const op = $('continuousOperation').value;
    const contract = commandContract();
    const visibility = {
      continuousTargetFields: op === 'adcs.target.set' && Boolean(contract),
      continuousModeFields: op === 'session.mode.set' && Boolean(contract),
      continuousControlFields: op === 'adcs.control.set' && Boolean(contract),
      continuousFaultFields: op === 'adcs.fault.inject' && Boolean(contract),
    };
    Object.entries(visibility).forEach(([id, show]) => $(id).classList.toggle('hidden', !show));
    const host = $('continuousCatalogFields');
    host.replaceChildren();
    const dynamic = Boolean(contract) && !legacyCommands.has(op);
    host.classList.toggle('hidden', !dynamic);
    if (dynamic) {
      Object.entries(contract.parameter_schema?.properties || {}).forEach(([name, schema]) => {
        const label = document.createElement('label');
        const temperature = name === 'setpoint_k';
        label.textContent = name + (contract.units?.[name] ? ' / ' + contract.units[name] : '');
        if (temperature) label.textContent = '目标温度（°C）';
        if (name === 'queue') label.textContent = '队列编号（0 为恢复优先级调度）';
        if (name === 'thruster_index') label.textContent = '推力器编号（从 0 开始）';
        if (name === 'tracking') label.textContent = '跟踪太阳（取消勾选为停驻）';
        if (name === 'circuit') label.textContent = '加热回路';
        if (name === 'sensor' && contract.operation === 'thermal.heater.sensor.set') label.textContent = '控温测点';
        if (contract.operation === 'thermal.radiator.control.set') label.textContent = name === 'radiator' ? '散热器' : '散热器模式';
        if (contract.operation === 'payload.instrument.mode.set') label.textContent = '仪器模式';
        if (contract.operation === 'comm_data.transmitter.mode.set') label.textContent = '发射机模式';
        if (name === 'frequency_hz') label.textContent = '下行载波频率（GHz）';
        if (contract.operation === 'eps.pdu.shedding.set') label.textContent = name === 'action' ? '卸载策略操作' : '支路卸载顺序（逗号分隔）';
        if (contract.operation === 'propulsion.tank.feed.set') label.textContent = '接通贮箱供给';
        if (contract.operation === 'payload.sensor.sequence.set') label.textContent = name === 'action' ? '序列操作' : '采集帧数';
        if (contract.operation === 'comm_data.storage.read_range.set') label.textContent = ({partition:'存储分区编号',action:'范围操作',bits:'队首读取量（bit）'})[name];
        if (contract.operation === 'comm_data.storage.permission.set') label.textContent = ({partition:'存储分区编号',read_enabled:'允许读取',write_enabled:'允许写入'})[name];
        if (contract.operation === 'comm_data.queue.routing.set') label.textContent = ({action:'队列配置操作',priorities:'各队列优先级（逗号分隔）',weights:'各队列分流权重（逗号分隔）'})[name];
        if (contract.operation === 'comm_data.queue.set') label.textContent = name === 'queue' ? '下传队列（0 表示自动）' : '自动调度方式';
        if (contract.operation === 'comm_data.station.reception.set') label.textContent = ({station:'地面站编号',mode:'接收方式',start_s:'窗口开始（s）',end_s:'窗口结束（s）'})[name];
        if (contract.operation === 'comm_data.link_budget.threshold.set') label.textContent = linkThresholdParameterLabels[name];
        if (contract.operation === 'comm_data.antenna.pointing.set') label.textContent = '跟踪当前地面站';
        if (contract.operation === 'comm_data.transmitter.power.set') label.textContent = name === 'action' ? '功率操作' : '射频发射功率（W）';
        if (contract.operation === 'comm_data.transmitter.frequency.set' && name === 'action') label.textContent = '载波操作';
        if (contract.operation === 'payload.sensor.exposure.set') label.textContent = name === 'frame_rate_hz' ? '帧率（帧/s）' : '积分时间（s）';
        if (contract.operation === 'eps.pdu.recovery.set') label.textContent = {action:'恢复策略操作',order:'恢复顺序（1 姿控、2 加热器、3 数传、4 载荷）',delay_s:'逐支路恢复延时（s）'}[name];
        if (contract.operation === 'eps.battery.power_limit.set') label.textContent = {direction:'充放电方向',action:'功率限值操作',limit_w:'功率上限（W）'}[name];
      if (contract.operation === 'adcs.sensor.calibration.set') label.textContent = sensorCalibrationFieldLabels[name];
        let field;
        if (Array.isArray(schema.enum)) {
          field = document.createElement('select');
          schema.enum.forEach((value) => {
            const option = document.createElement('option');
            option.value = String(value);
            option.textContent = contract.operation === 'adcs.sensor.calibration.set' ? sensorCalibrationOptionLabel(value) : contract.operation === 'eps.battery.power_limit.set' ? batteryLimitOptionLabel(value) : String(value);
            if (name === 'circuit' || name === 'sensor' && contract.operation === 'thermal.heater.sensor.set') option.textContent = heaterLabel(value);
            if (contract.operation === 'thermal.radiator.control.set') option.textContent = name === 'radiator' ? heaterLabel(value) : radiatorModeLabels[radiatorModes.indexOf(value)];
            if (contract.operation === 'payload.instrument.mode.set') option.textContent = payloadInstrumentLabels[payloadInstrumentModes.indexOf(value)];
            if (contract.operation === 'comm_data.transmitter.mode.set') option.textContent = transmitterModeLabels[transmitterModes.indexOf(value)];
            if (contract.operation === 'comm_data.transmitter.frequency.set') option.textContent = transmitterFrequencyActions[value];
            if (contract.operation === 'comm_data.transmitter.power.set') option.textContent = transmitterPowerActions[value];
            if (contract.operation === 'comm_data.link_budget.threshold.set') option.textContent = linkThresholdActions[value];
            if (contract.operation === 'comm_data.station.reception.set') option.textContent = stationReceptionLabels[stationReceptionModes.indexOf(value)];
            if (contract.operation === 'comm_data.queue.set') option.textContent = value === 'round_robin' ? '轮询调度' : '优先级调度';
            if (contract.operation === 'comm_data.queue.routing.set') option.textContent = queueRoutingActions[value];
            if (contract.operation === 'comm_data.storage.read_range.set') option.textContent = storageRangeActions[value];
            if (contract.operation === 'eps.pdu.shedding.set') option.textContent = pduSheddingActions[value];
            if (contract.operation === 'payload.sensor.sequence.set') option.textContent = payloadSequenceActions[value];
            field.append(option);
          });
        } else {
          field = document.createElement('input');
          field.type = schema.type === 'boolean' ? 'checkbox'
            : ['number', 'integer'].includes(schema.type) ? 'number' : 'text';
          if (field.type === 'number') {
            if (schema.minimum !== undefined) field.min = String(schema.minimum);
            if (schema.maximum !== undefined) field.max = String(schema.maximum);
            field.step = schema.type === 'integer' ? '1' : 'any';
            field.value = String(schema.minimum != null && schema.minimum > 0 ? schema.minimum : 0);
            if (temperature) {
              field.min = (schema.minimum - 273.15).toFixed(2);
              field.max = (schema.maximum - 273.15).toFixed(2);
              field.value = '12.85';
            }
          } else if (schema.type === 'array') {
            field.value = contract.operation === 'eps.pdu.recovery.set' ? '1, 2, 3, 4' : Array(schema.minItems || 3).fill('0').join(', ');
          }
        }
        if (name === 'frequency_hz') { field.min = '0.03'; field.max = '60'; field.value = '2.2'; }
        field.dataset.commandField = name;
        field.dataset.schemaType = schema.type || 'string';
        if (field.type !== 'checkbox') field.required = true;
        label.append(field);
        host.append(label);
      });
    }
    updateCommandAvailability();
    setText('continuousCommandHelp', contract
      ? ('控制对象：' + contract.target + ' · 权限：' + contract.required_role
        + ' · 执行后观测：' + (contract.effect_fields || []).join('、'))
      : '尚未取得后端遥控目录；禁止发送。');
  }
  function numericCommandValue(field, schema, label) {
    const raw = field.value.trim();
    if (raw === '') throw new Error(label + ' 不能为空');
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error(label + ' 必须是有限数值');
    if (schema.type === 'integer' && !Number.isInteger(value)) {
      throw new Error(label + ' 必须是整数');
    }
    if (schema.minimum !== undefined && value < schema.minimum
        || schema.maximum !== undefined && value > schema.maximum) {
      throw new Error(label + ' 超出允许范围');
    }
    return value;
  }
  function commandParameters(contract) {
    const op = contract.operation;
    const values = {};
    const fields = contract.parameter_schema?.properties || {};
    if (op === 'adcs.target.set') {
      values.sigma_rn = ['continuousSigma1', 'continuousSigma2', 'continuousSigma3']
        .map((id) => numericCommandValue($(id), fields.sigma_rn?.items || {type:'number'}, id));
    } else if (op === 'session.mode.set') {
      values.mode = $('continuousMode').value;
    } else if (op === 'adcs.control.set') {
      values.enabled = $('continuousControlEnabled').value === 'true';
    } else if (op === 'adcs.fault.inject') {
      values.fault_id = $('continuousFault').value;
      values.severity = numericCommandValue($('continuousSeverity'), fields.severity, '严重程度');
    } else {
      $('continuousCatalogFields').querySelectorAll('[data-command-field]').forEach((field) => {
        const name = field.dataset.commandField, schema = fields[name];
        if (schema.type === 'boolean') values[name] = field.checked;
        else if (schema.type === 'number' || schema.type === 'integer') {
          if (name === 'frequency_hz') {
            const frequency = numericCommandValue(field, {type: 'number', minimum: .03, maximum: 60}, '载波频率');
            values[name] = Math.round(frequency * 1e9);
          } else if (name === 'setpoint_k') {
            const celsius = numericCommandValue(field, {type: 'number', minimum: Number(field.min),
              maximum: Number(field.max)}, '目标温度');
            values[name] = Number((celsius + 273.15).toFixed(10));
          } else values[name] = numericCommandValue(field, schema, name);
        } else if (schema.type === 'array') {
          const raw = field.value.trim().split(',').map((v) => v.trim());
          if (raw.some((v) => !v)) throw new Error(name + ' 的数组元素不能为空');
          values[name] = raw.map((v) => {
            const tmp = {value:v};
            return numericCommandValue(tmp, schema.items || {type:'number'}, name);
          });
        } else values[name] = field.value;
      });
    }
    for (const [name, schema] of Object.entries(fields)) {
      if (!(name in values)) throw new Error('缺少遥控参数：' + name);
      if (schema.enum && !schema.enum.includes(values[name])) {
        throw new Error('非法遥控枚举值：' + name);
      }
      if (schema.type === 'array') {
        const valuesArray = values[name];
        if (!Array.isArray(valuesArray)
          || valuesArray.length < (schema.minItems || 0)
          || (schema.maxItems != null && valuesArray.length > schema.maxItems)) {
          throw new Error(name + ' 数组长度不符合命令协议');
        }
      }
    }
    return values;
  }
  async function sendCommand(event) {
    event.preventDefault();
    if (!state.snapshot?.session || !state.selectedId) {
      notice('请先选择可操作的持续会话。', true); return;
    }
    const contract = commandContract();
    if (!contract) { notice('后端未注册此指令，拒绝发送。', true); return; }
    let parameters;
    try { parameters = commandParameters(contract); }
    catch (error) { notice('指令参数无效：' + error.message, true); return; }
    const when = Number($('continuousExecuteAt').value);
    if (!$('continuousExecuteAt').value.trim() || !Number.isFinite(when) || when < 0) {
      notice('执行时刻必须是非负仿真秒数。', true); return;
    }
    const command = {
      command_id: 'tc-' + crypto.randomUUID(),
      session_id: state.selectedId,
      session_revision: state.snapshot.session.revision,
      operation: contract.operation, target: contract.target, parameters,
      actor_id: 'browser-operator', actor_role: contract.required_role,
      execute_at_sim_time_s: when,
    };
    if (!confirm('确认发送遥控 ' + contract.operation + '，预定在仿真 '
      + when.toFixed(2) + ' 秒执行？')) return;
    state.commandSending = true;
    updateCommandAvailability();
    try {
      const ack = await api('/interactive/sessions/' + encodeURIComponent(state.selectedId) + '/commands', {
        method: 'POST', body: JSON.stringify(command),
      });
      notice('遥控 ' + ack.command_id + '：' + continuousAckLabel(ack) +
        (ack.reason_code ? ' / ' + ack.reason_code : ''), ack.state === 'REJECTED');
      await refresh();
    } catch (error) {
      notice('遥控发送失败：' + error.message, true);
    } finally {
      state.commandSending = false;
      updateCommandAvailability();
    }
  }
  function applyNativeConfiguration(grouped) {
    // Apply only server-reviewed fields, before creating a native session.
    // Do not silently ignore unavailable, disabled or invalid form controls.
    if (!grouped || typeof grouped !== 'object') throw new Error('导入配置无效');
    const form = $('continuousCreateForm');
    const fields = Array.from(form.querySelectorAll('[data-native-group][data-native-key]'));
    const saved = fields.map(field => ({
      field, value: field.type === 'checkbox' ? field.checked : field.value,
    }));
    const requested = [];
    for (const [group, values] of Object.entries(grouped)) {
      if (!values || typeof values !== 'object' || Array.isArray(values)) {
        throw new Error('无效配置分组：' + group);
      }
      for (const [key, value] of Object.entries(values)) {
        const field = fields.find(item =>
          item.dataset.nativeGroup === group && item.dataset.nativeKey === key);
        if (!field) throw new Error('界面不支持原生参数：' + group + '.' + key);
        requested.push({field, value, key});
      }
    }
    if (!requested.length) throw new Error('没有可导入参数');
    // Topology/mode controls enable the dependent RW fields; configure first
    // because topology changes can reset axis defaults.
    const first = ['rw_configuration', 'rw_geometry_mode', 'rw_friction_mode'];
    const ordered = [...requested].sort((a, b) =>
      (first.includes(a.key) ? first.indexOf(a.key) : 99)
      - (first.includes(b.key) ? first.indexOf(b.key) : 99));
    function assign(field, value) {
      if (field.type === 'checkbox') {
        if (typeof value !== 'boolean') throw new Error(field.dataset.nativeKey + ' 必须是布尔值');
        field.checked = value;
      } else {
        if (typeof value === 'number' && !Number.isFinite(value)) {
          throw new Error(field.dataset.nativeKey + ' 不可使用非有限数值');
        }
        field.value = String(value);
        if (field.tagName === 'SELECT' && field.value !== String(value)) {
          throw new Error(field.dataset.nativeKey + ' 非法选项');
        }
      }
      field.dispatchEvent(new Event('change', {bubbles: true}));
    }
    try {
      for (const {field, value, key} of ordered) {
        if (field.disabled) throw new Error(key + ' 当前未启用，需先完成对应配置开关');
        assign(field, value);
        if (!field.checkValidity()) throw new Error(key + ' 不满足实时表单参数限制');
      }
      if (!form.checkValidity()) {
        throw new Error('导入参数与实时初始化表单存在约束冲突');
      }
    } catch (error) {
      // All-or-nothing UI import, even if the error occurs after topology toggles.
      saved.filter(item => first.includes(item.field.dataset.nativeKey))
        .forEach(item => assign(item.field, item.value));
      saved.filter(item => !first.includes(item.field.dataset.nativeKey))
        .forEach(item => assign(item.field, item.value));
      throw error;
    }
    $('continuousInitialConfigStatus').textContent =
      '从离线整星导入的参数已在创建前写入实时表单；请核对后再创建会话。';
    form.querySelector('details.continuous-native-config')?.setAttribute('open', '');
    return requested.length;
  }

  function enter() {
    state.active = true;
    clearInterval(state.timer);
    refresh();
    loadCommandCatalog();
    state.timer = setInterval(refresh, 1400);
  }
  function exit() {
    state.active = false;
    clearInterval(state.timer);
    state.timer = null;
  }
  function initialize() {
    $('continuousCreateForm')?.addEventListener('submit', createSession);
    $('continuousCreateReview').addEventListener('toggle', (event) => {
      if (event.target.open) event.target.querySelector('pre').textContent = JSON.stringify(continuousCreationPayload(), null, 2);
    });
    $('continuousStream')?.addEventListener('change', () => {
      state.telemetryStream = $('continuousStream').value;
      resetTelemetrySelection();
      if (state.snapshot) renderStreamContract(state.snapshot);
      refresh();
    });
    $('continuousCommandForm')?.addEventListener('submit', sendCommand);
    $('continuousRefreshBtn')?.addEventListener('click', () => refresh());
    $('continuousOperation')?.addEventListener('change', changeOperation);
    $('continuousSignal')?.addEventListener('change', renderChart);
    $('continuousHistoryQueryBtn')?.addEventListener('click', queryVerifiedHistory);
    $('continuousEnduranceStart')?.addEventListener('click', () => changeEndurance('start'));
    $('continuousEnduranceStop')?.addEventListener('click', () => changeEndurance('stop'));
    $('continuousEnduranceEvidence')?.addEventListener('click', () => exportEndurance('evidence'));
    $('continuousEnduranceSummary')?.addEventListener('click', () => exportEndurance('summary'));
    $('continuousEnduranceAuditBtn')?.addEventListener('click', auditEndurance);
    $('continuousRecoveryAuditBtn')?.addEventListener('click', auditNativeRecovery);
    document.querySelector('[data-native-key="rw_configuration"]')
      ?.addEventListener('change', handleRwTopologyChange);
    resetRwGeometryAxesForTopology();
    updateRwNativeInitialLayout();
    document.querySelector('[data-native-key="rw_geometry_mode"]')
      ?.addEventListener('change', updateRwGeometryInitialLayout);
    updateRwGeometryInitialLayout();
    document.querySelector('[data-native-key="rw_friction_mode"]')
      ?.addEventListener('change', updateRwFrictionNativeInitialLayout);
    updateRwFrictionNativeInitialLayout();
    $('continuousRwTorqueIndependentToggle')?.addEventListener('change', updateRwTorqueInitialLayout);
    updateRwTorqueInitialLayout();
    $('continuousRwElectricalIndependentToggle')?.addEventListener('change', updateRwElectricalInitialLayout);
    updateRwElectricalInitialLayout();
    $('continuousRecoveryExportBtn')?.addEventListener('click', exportNativeRecovery);
    document.querySelectorAll('[data-continuous-action]').forEach((button) => {
      button.addEventListener('click', () => control(button.dataset.continuousAction));
    });
    window.addEventListener('resize', () => {
      syncSessionColumnOrder();
      if (state.active) { renderChart(); renderVerifiedHistory(); }
    });
    changeOperation();
    renderStatus();
    renderObservability();
    renderEndurance();
    renderRecovery();
    renderChart();
    renderVerifiedHistory();
  }
  window.SatContinuousConsole = {
    enter, exit, applyNativeConfiguration, selectSession,
    getSelectedSessionId: () => state.selectedId,
  };
  document.addEventListener('DOMContentLoaded', initialize);
})();
