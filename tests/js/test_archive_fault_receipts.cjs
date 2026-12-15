'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/archive-replay.js'), 'utf8');
const context = vm.createContext({
  attitudeQuaternion: [], wholeGroundLinkFields: [], groundStationHeightField: '',
  HTMLElement: class {}, customElements: { define() {} },
});
vm.runInContext(source, context);
const describe = context.archiveFaultDescription;
const injection = { command_id: 'tc-1', start_s: 3, end_s: 5 };

const offline = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/workbench-v2.js'), 'utf8');
const changes = vm.runInNewContext(offline.slice(offline.indexOf('function replayEventChanges('),
  offline.indexOf('function renderReplayFaultEvents(')) + 'replayEventChanges');

test('offline replay tracks overlapping IDs, degrades and old per-category flags at actual sample times', () => {
  const timeline = changes([
    {time_s:0, 'event.active_fault_ids':['a'], 'label.degradation_active':1},
    {time_s:2, 'event.active_fault_ids':['a','b'], 'label.constraint_active':true},
    {time_s:3, 'event.active_fault_ids':['b'], 'label.degradation_active':0},
    {time_s:4, 'event.active_fault_ids':[], 'label.constraint_active':false},
  ], {a:'配电支路跳闸', b:'载荷仪器停机'});
  assert.deepEqual(Array.from(timeline, row => [row.index, row.time, row.description]), [
    [0,0,'首个生效帧 · 配电支路跳闸'], [0,0,'首个生效帧 · 退化'],
    [1,2,'首个生效帧 · 载荷仪器停机'], [1,2,'首个生效帧 · 运行约束'],
    [2,3,'首个解除帧 · 配电支路跳闸'], [2,3,'首个解除帧 · 退化'],
    [3,4,'首个解除帧 · 载荷仪器停机'], [3,4,'首个解除帧 · 运行约束'],
  ]);
});

test('runtime receipt keeps the acknowledgement time separate from the event window', () => {
  assert.equal(describe({...injection, ack_state: 'ACKED', ack_time_s: 3.5}),
    '运行中注入 · 3 s 至 5 s · 已执行 · 回执时刻 3.50 s');
  assert.match(describe({...injection, ack_state: 'ACKED', ack_time_s: 0}), /回执时刻 0\.00 s/);
});

test('archived presets and legacy commands do not acquire a synthetic receipt', () => {
  assert.equal(describe({ start_s: 2, readings: ['偏置 1 deg/s'] }), '预设 · 2 s 起，持续至结束 · 偏置 1 °/s');
  assert.equal(describe(injection), '运行中注入 · 3 s 至 5 s');
  assert.equal(describe({...injection, ack_state: 'ACKED', ack_time_s: null}), '运行中注入 · 3 s 至 5 s · 已执行');
  assert.doesNotMatch(describe({...injection, ack_state: 'QUEUED', ack_time_s: 5}), /已执行|回执时刻/);
});
