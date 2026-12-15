(function () {
  'use strict';
  const stage = document.getElementById('wholeCraftStage');
  const transform = document.getElementById('modelTransform');
  const overlay = document.getElementById('wholeCraftCallouts');
  const zoomIn = document.getElementById('modelZoomIn');
  const zoomOut = document.getElementById('modelZoomOut');
  const fitButton = document.getElementById('modelFit');
  if (!stage || !transform || !overlay || !zoomIn || !zoomOut || !fitButton) return;

  const MIN = 1, MAX = 2.5, STEP = 0.25;
  let scale = 1;
  function render() {
    transform.style.transform = 'scale(' + scale.toFixed(2) + ')';
    transform.dataset.zoom = scale.toFixed(2);
    zoomOut.disabled = scale <= MIN;
    zoomIn.disabled = scale >= MAX;
    fitButton.setAttribute('aria-pressed', String(scale === MIN));
  }
  function setScale(value) {
    scale = Math.max(MIN, Math.min(MAX, Math.round(value * 100) / 100));
    render();
  }
  function zoomInByStep() { setScale(scale + STEP); }
  function zoomOutByStep() { setScale(scale - STEP); }
  function fit() { setScale(MIN); }
  zoomIn.addEventListener('click', zoomInByStep);
  zoomOut.addEventListener('click', zoomOutByStep);
  fitButton.addEventListener('click', fit);
  overlay.addEventListener('click', event => {
    const target = event.target.closest('.craft-callout');
    if (!target) return;
    overlay.querySelectorAll('.craft-callout[aria-pressed="true"]').forEach(node => node.setAttribute('aria-pressed', 'false'));
    target.setAttribute('aria-pressed', 'true');
  });
  const observer = new MutationObserver(records => {
    if (records.some(record => record.attributeName === 'data-view')) fit();
  });
  observer.observe(stage, { attributes: true, attributeFilter: ['data-view'] });
  render();
  window.liteSpacecraftModel = {
    getState: () => ({ scale }),
    zoomIn: zoomInByStep,
    zoomOut: zoomOutByStep,
    fit
  };
}());
