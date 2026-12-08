(function () {
  'use strict';
  const overview = document.getElementById('wholeOverview');
  const splitter = document.getElementById('workspaceSplitter');
  const inspector = document.getElementById('inspector');
  const toggle = document.getElementById('toggleInspector');
  const resetButton = document.getElementById('resetWorkspaceLayout');
  if (!overview || !splitter || !inspector || !toggle || !resetButton) return;

  const KEY = 'satagent.lite.workspace-layout.v1';
  const DEFAULT = Object.freeze({ ratio: 68, inspectorCollapsed: false });
  const MIN = 35, MAX = 78;
  let state = { ...DEFAULT };
  let dragging = false;

  function boundedRatio(value) {
    return Number.isFinite(value) ? Math.max(MIN, Math.min(MAX, value)) : DEFAULT.ratio;
  }
  function persist() {
    try { localStorage.setItem(KEY, JSON.stringify({ version: 1, ...state })); } catch (_) { /* Storage is optional. */ }
  }
  function read() {
    try {
      const raw = localStorage.getItem(KEY);
      if (!raw) return;
      const value = JSON.parse(raw);
      if (!value || value.version !== 1 || !Number.isFinite(value.ratio) ||
          value.ratio < MIN || value.ratio > MAX || typeof value.inspectorCollapsed !== 'boolean') return;
      state = { ratio: value.ratio, inspectorCollapsed: value.inspectorCollapsed };
    } catch (_) { /* Invalid or blocked storage falls back to defaults. */ }
  }
  function render(save) {
    overview.style.setProperty('--workspace-model-ratio', state.ratio + 'fr');
    overview.style.setProperty('--workspace-inspector-ratio', (100 - state.ratio) + 'fr');
    overview.classList.toggle('inspector-collapsed', state.inspectorCollapsed);
    inspector.hidden = state.inspectorCollapsed;
    splitter.hidden = state.inspectorCollapsed;
    splitter.setAttribute('aria-valuenow', String(Math.round(state.ratio)));
    splitter.setAttribute('aria-valuetext', '模型区域 ' + Math.round(state.ratio) + '%');
    toggle.setAttribute('aria-expanded', String(!state.inspectorCollapsed));
    toggle.textContent = state.inspectorCollapsed ? '展开设备面板' : '折叠设备面板';
    if (save) persist();
  }
  function setRatio(value) {
    state.ratio = boundedRatio(value);
    render(true);
  }
  function setInspectorCollapsed(value) {
    state.inspectorCollapsed = Boolean(value);
    render(true);
  }
  function reset() {
    state = { ...DEFAULT };
    render(true);
  }

  splitter.addEventListener('pointerdown', event => {
    if (window.matchMedia('(max-width: 900px)').matches || state.inspectorCollapsed) return;
    dragging = true;
    splitter.setPointerCapture(event.pointerId);
    event.preventDefault();
  });
  splitter.addEventListener('pointermove', event => {
    if (!dragging) return;
    const bounds = overview.getBoundingClientRect();
    if (bounds.width > 14) setRatio(((event.clientX - bounds.left - 7) / (bounds.width - 14)) * 100);
  });
  function stopDrag(event) {
    if (!dragging) return;
    dragging = false;
    if (event && splitter.hasPointerCapture(event.pointerId)) splitter.releasePointerCapture(event.pointerId);
  }
  splitter.addEventListener('pointerup', stopDrag);
  splitter.addEventListener('pointercancel', stopDrag);
  splitter.addEventListener('lostpointercapture', () => { dragging = false; });
  splitter.addEventListener('keydown', event => {
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      setRatio(state.ratio + (event.key === 'ArrowRight' ? 2 : -2));
    } else if (event.key === 'Home') {
      event.preventDefault(); setRatio(MIN);
    } else if (event.key === 'End') {
      event.preventDefault(); setRatio(MAX);
    }
  });
  toggle.addEventListener('click', () => setInspectorCollapsed(!state.inspectorCollapsed));
  resetButton.addEventListener('click', reset);
  read();
  render(false);
  window.liteWorkspaceLayout = {
    getState: () => ({ ...state }),
    setRatio,
    setInspectorCollapsed,
    reset
  };
}());
