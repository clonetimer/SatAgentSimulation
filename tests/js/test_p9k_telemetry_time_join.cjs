'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/satellite-scene.js'), 'utf8');
const start = source.indexOf('function createStrictTelemetryTimeJoin(');
const end = source.indexOf('\nfunction ', start + 10);
assert.ok(start >= 0 && end > start, 'strict time join must be implemented in the scene module');
const context = vm.createContext({});
vm.runInContext(source.slice(start, end) + '\nglobalThis.createStrictTelemetryTimeJoin = createStrictTelemetryTimeJoin;', context);
const createJoin = context.createStrictTelemetryTimeJoin;
const meta = {sessionId:'session-A', epochUtc:'2026-01-01T00:00:00Z', frame:'N_INERTIAL', timeSystem:'UTC',
  orbitStreamId:'whole.orbit', adcsStreamId:'whole.adcs', maxPending:2};
function frame(stream, sequence, time, quality='GOOD', session='session-A') {
  return {stream, sequence, sim_time_s:time, quality, session_id:session, values:{sample:sequence}};
}
test('pairs orbit and ADCS frames only at exact simulation time in either arrival order', () => {
  for (const reverse of [false,true]) {
    const join=createJoin(meta);
    const a=frame('whole.orbit',0,1.0), b=frame('whole.adcs',0,1.0);
    const first=reverse?join.accept('adcs',b,meta):join.accept('orbit',a,meta);
    assert.equal(first,null);
    const pair=reverse?join.accept('orbit',a,meta):join.accept('adcs',b,meta);
    assert.equal(pair.sim_time_s,1.0);
    assert.equal(pair.orbit,a);
    assert.equal(pair.adcs,b);
  }
});
test('does not nearest-neighbor match different floating simulation times', () => {
  const join=createJoin(meta);
  assert.equal(join.accept('orbit',frame('whole.orbit',0,1.0),meta),null);
  assert.equal(join.accept('adcs',frame('whole.adcs',0,1.000000001),meta),null);
  assert.equal(join.pendingCount(),2);
});
test('rejects wrong session, epoch, reference frame and time system', () => {
  const join=createJoin(meta);
  assert.equal(join.accept('orbit',frame('whole.orbit',0,1,'GOOD','other'),meta),null);
  for (const patch of [{epochUtc:'2026-01-02T00:00:00Z'},{frame:'BODY'},{timeSystem:'TAI'}]) {
    assert.equal(join.accept('adcs',frame('whole.adcs',0,1),{...meta,...patch}),null);
  }
  assert.equal(join.pendingCount(),0);
});
test('reports sequence gaps independently for both streams', () => {
  const join=createJoin(meta);
  join.accept('orbit',frame('whole.orbit',0,1),meta);
  join.accept('adcs',frame('whole.adcs',0,1),meta);
  join.accept('orbit',frame('whole.orbit',2,3),meta);
  const pair=join.accept('adcs',frame('whole.adcs',1,3),meta);
  assert.equal(pair.orbit_sequence_gap,true);
  assert.equal(pair.adcs_sequence_gap,false);
  join.accept('orbit',frame('whole.orbit',3,4),meta);
  const next=join.accept('adcs',frame('whole.adcs',3,4),meta);
  assert.equal(next.orbit_sequence_gap,false);
  assert.equal(next.adcs_sequence_gap,true);
});
test('rejects non-GOOD quality, duplicate sequence and out-of-order frames', () => {
  const join=createJoin(meta);
  assert.equal(join.accept('orbit',frame('whole.orbit',0,1,'INVALID'),meta),null);
  assert.equal(join.accept('orbit',frame('whole.orbit',1,1),meta),null);
  assert.equal(join.accept('orbit',frame('whole.orbit',1,2),meta),null);
  assert.equal(join.accept('orbit',frame('whole.orbit',0,3),meta),null);
  assert.equal(join.pendingCount(),1);
});
test('bounds unmatched frame cache and evicts oldest unmatched simulation times', () => {
  const join=createJoin(meta);
  for (let i=0;i<4;i++) join.accept('orbit',frame('whole.orbit',i,i+1),meta);
  assert.equal(join.pendingCount(),2);
  assert.equal(join.accept('adcs',frame('whole.adcs',0,1),meta),null);
  assert.equal(join.pendingCount(),3); // two orbit entries plus the unmatched ADCS entry
});
test('zero-valued ADCS measurement is valid when frame quality is GOOD', () => {
  const join=createJoin(meta);
  const a=frame('whole.orbit',0,0), b=frame('whole.adcs',0,0);
  b.values.sample=0;
  join.accept('orbit',a,meta);
  const pair=join.accept('adcs',b,meta);
  assert.equal(pair.adcs.values.sample,0);
});

const appSource = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/app.js'), 'utf8');
const adcsStart = appSource.indexOf('function sceneAdcsStream(');
const adcsEnd = appSource.indexOf('\n  function setSceneAdcsJoinStatus', adcsStart);
assert.ok(adcsStart >= 0 && adcsEnd > adcsStart, 'ADCS stream selector must exist');
const adcsSelectorContext = vm.createContext({ADCS_SCENE_FIELDS:['adcs.rw.speed_rad_s_0','adcs.rw.speed_rad_s_1','adcs.rw.speed_rad_s_2']});
vm.runInContext(appSource.slice(adcsStart, adcsEnd)
  + '\nglobalThis.sceneAdcsStream = sceneAdcsStream;', adcsSelectorContext);
const selectAdcsStream = adcsSelectorContext.sceneAdcsStream;
test('selects the dedicated whole.adcs quality domain, never the INVALID whole.fast superset', () => {
  const catalog = [
    {stream_id:'whole.fast', fields:['adcs.rw.speed_rad_s_0','adcs.rw.speed_rad_s_1','adcs.rw.speed_rad_s_2']},
    {stream_id:'whole.adcs', fields:['adcs.rw.speed_rad_s_0','adcs.rw.speed_rad_s_1','adcs.rw.speed_rad_s_2']},
    {stream_id:'whole.orbit', fields:['orbit.position_m_x']},
  ];
  assert.equal(selectAdcsStream({telemetry_catalog:catalog}).stream_id, 'whole.adcs');
});
test('does not fall back to a mixed-quality stream when dedicated whole.adcs is absent', () => {
  const catalog = [{stream_id:'whole.fast', fields:['adcs.rw.speed_rad_s_0','adcs.rw.speed_rad_s_1','adcs.rw.speed_rad_s_2']}];
  assert.equal(selectAdcsStream({telemetry_catalog:catalog}), null);
});

const subscriptionStart = appSource.indexOf('function interactiveSubscriptionStreams(');
const subscriptionEnd = appSource.indexOf('\n  function connectInteractiveSocket', subscriptionStart);
assert.ok(subscriptionStart >= 0 && subscriptionEnd > subscriptionStart,
  'scene telemetry subscription helper must exist');
const subscriptionContext = vm.createContext({});
vm.runInContext(appSource.slice(subscriptionStart, subscriptionEnd)
  + '\nglobalThis.interactiveSubscriptionStreams = interactiveSubscriptionStreams;', subscriptionContext);
const sceneSubscriptionStreams = subscriptionContext.interactiveSubscriptionStreams;
test('always subscribes dedicated orbit and ADCS streams for whole-spacecraft scene independently of chart selection', () => {
  const session = {capability_id:'whole_spacecraft.unified_native.v1', telemetry_catalog:[
    {stream_id:'whole.fast'}, {stream_id:'whole.orbit'}, {stream_id:'whole.adcs'},
  ]};
  const streams = sceneSubscriptionStreams(session, ['whole.fast']);
  assert.deepEqual(Array.from(streams).sort(), ['whole.adcs','whole.fast','whole.orbit']);
});
test('does not invent missing scene streams or substitute whole.fast', () => {
  const session = {capability_id:'whole_spacecraft.unified_native.v1', telemetry_catalog:[
    {stream_id:'whole.fast'}, {stream_id:'whole.orbit'},
  ]};
  assert.deepEqual(Array.from(sceneSubscriptionStreams(session, ['whole.fast'])), ['whole.fast','whole.orbit']);
});

const continuousSource = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/continuous.js'), 'utf8');
const htmlSource = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/index.html'), 'utf8');
const continuousCssSource = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/continuous.css'), 'utf8');
const threeModelSource = fs.readFileSync(path.join(__dirname, '../../src/sat_sim/web/realtime-spacecraft-model.js'), 'utf8');
const clockStart=threeModelSource.indexOf('function simulationFrameDelta(');
const clockEnd=threeModelSource.indexOf('\nconst canvas =',clockStart+10);
assert.ok(clockStart>=0 && clockEnd>clockStart,'simulation clock helper must be standalone');
const clockContext=vm.createContext({});
vm.runInContext(threeModelSource.slice(clockStart,clockEnd)+'\nglobalThis.simulationFrameDelta=simulationFrameDelta;',clockContext);
const delta=clockContext.simulationFrameDelta;
const telemetryFrame=(sequence,simTime,overrides={})=>({
  session_id:'session-a',stream:'whole.adcs',quality:'GOOD',
  sequence,sim_time_s:simTime,...overrides,
});
test('R1.3 simulation clock advances only continuous GOOD same-source frames',()=>{
  const first=delta(null,telemetryFrame(0,0));
  assert.equal(first.delta,0);
  const next=delta(first.next,telemetryFrame(1,0.25));
  assert.equal(next.delta,0.25);
  assert.equal(delta(next.next,telemetryFrame(1,0.25)).delta,0,'pause must not advance');
  const duplicate=delta(next.next,telemetryFrame(1,0.25));
  assert.equal(duplicate.next.sequence,1,'duplicate poll must preserve baseline');
  const stale=delta(next.next,telemetryFrame(0,0.1));
  assert.equal(stale.next.sequence,1,'late old packet must not rewind clock');
  assert.equal(delta(stale.next,telemetryFrame(2,0.5)).delta,0.25,
    'late packet must not corrupt the following continuous step');
  assert.equal(delta(next.next,telemetryFrame(2,0.5)).delta,0.25,'single step advances');
  assert.equal(delta(next.next,telemetryFrame(3,0.1)).delta,0,'rewind must not integrate');
  assert.equal(delta(next.next,telemetryFrame(4,1.0)).delta,0,'sequence gap must not integrate');
  assert.equal(delta(next.next,telemetryFrame(2,0.5,{session_id:'session-b'})).delta,0,'session switch');
  assert.equal(delta(next.next,telemetryFrame(2,0.5,{stream:'whole.orbit'})).delta,0,'stream switch');
  assert.equal(delta(next.next,telemetryFrame(2,0.5,{sequence_gap_before:true})).delta,0,'explicit gap');
  for(const quality of ['INVALID','UNAVAILABLE',null]) {
    const invalid=delta(next.next,telemetryFrame(2,0.5,{quality}));
    assert.equal(invalid.delta,0);
    assert.equal(invalid.next,null);
  }
  assert.equal(delta(next.next,telemetryFrame(2,Number.NaN)).delta,0);
  assert.equal(delta(next.next,telemetryFrame(-1,0.5)).delta,0);
  const discontinuity=delta(next.next,telemetryFrame(3,0.75));
  assert.equal(discontinuity.delta,0,'gap frame must not synthesize motion');
  assert.equal(delta(discontinuity.next,telemetryFrame(4,1.0)).delta,0.25,
    'next contiguous frame may resume without bridging the gap');
  const switched=delta(next.next,telemetryFrame(2,0.5,{session_id:'session-b'}));
  assert.equal(delta(switched.next,telemetryFrame(3,0.75,{session_id:'session-b'})).delta,0.25,
    'new session resumes from its own first frame');
  const invalid=delta(next.next,telemetryFrame(2,0.5,{quality:'INVALID'}));
  assert.equal(delta(invalid.next,telemetryFrame(3,0.75)).delta,0,
    'recovery frame must not integrate through invalid interval');
});
test('continuous console independently polls whole.adcs and joins it with the whole.orbit scene stream', () => {
  assert.match(continuousSource, /sceneAdcsTelemetryRequest/);
  assert.match(continuousSource, /state\.sceneAdcsStream/);
  assert.match(continuousSource, /sceneTelemetryJoin\.accept\('orbit', frame, joinMeta\)/);
  assert.match(continuousSource, /sceneTelemetryJoin\.accept\('adcs', frame, joinMeta\)/);
  assert.match(continuousSource, /updateAdcsTelemetry\(pair/);
  assert.match(continuousSource, /invalidateAdcsTelemetry/);
  assert.match(continuousSource, /whole\.adcs/);
  assert.match(continuousSource, /state\.epsStream/);
  assert.match(continuousSource, /epsTelemetryRequest/);
  assert.match(continuousSource, /renderEpsDeviceModel/);
  assert.match(continuousSource, /state\.commStream/);
  assert.match(continuousSource, /state\.thermalStream/);
  assert.match(continuousSource, /commTelemetryRequest/);
  assert.match(continuousSource, /thermalTelemetryRequest/);
  assert.match(continuousSource, /renderCrossSubsystemModel/);
  assert.match(continuousSource, /alignedFrames\.every/);
  assert.match(continuousSource, /frame\.sim_time_s === alignedFrames\[0\]\.sim_time_s/);
  assert.match(continuousSource, /跨流尚未精确对齐/);
  assert.match(continuousSource, /eps\.branch\.adcs_power_w/);
  assert.match(continuousSource, /eps\.branch\.comm_power_w/);
  assert.match(continuousSource, /whole\.comm/);
  assert.match(continuousSource, /whole\.thermal/);
  assert.match(continuousSource, /whole\.eps/);
  assert.match(continuousSource, /operationalDevices = \[/);
  assert.match(continuousSource, /renderOperationalDeviceModel/);
  assert.match(continuousSource, /dataset\.deviceId/);
  assert.match(continuousSource, /dataset\.linkId/);
  assert.match(continuousSource, /selected\.links\.forEach/);
  assert.match(continuousSource, /selectedMechanismLink/);
  assert.match(continuousSource, /aria-pressed/);
  assert.match(continuousSource, /eps\.branch\.payload_power_w/);
  assert.match(continuousSource, /eps\.branch\.heater_power_w/);
  assert.match(continuousSource, /aria-pressed/);
  assert.match(continuousSource, /eps\.branch\.total_power_w/);
  assert.match(continuousSource, /adcs\.rw\.measured_speed_rad_s_0/);
  assert.match(continuousSource, /comm\.downlink_bps/);
  assert.match(continuousSource, /thermal\.node_heat_input_battery_w/);
  assert.match(htmlSource, /continuousDeviceModelList/);
  assert.match(htmlSource, /continuousMechanismTopology/);
  assert.match(htmlSource, /linearGradient id="spacecraftHull"/);
  assert.match(htmlSource, /linearGradient id="solarCell"/);
  assert.match(htmlSource, /mechanismNodePayload/);
  assert.match(htmlSource, /data-device-id="comm"/);
  assert.match(htmlSource, /data-link-id="comm-rate"/);
  assert.match(continuousCssSource, /mechanism-flow/);
  assert.match(continuousCssSource, /prefers-reduced-motion/);
  assert.match(continuousCssSource, /focus-visible/);
  assert.match(htmlSource, /realtimeSpacecraftCanvas/);
  assert.match(htmlSource, /realtime-spacecraft-model\.js/);
  assert.match(threeModelSource, /new THREE\.WebGLRenderer/);
  assert.match(threeModelSource, /new THREE\.PerspectiveCamera/);
  assert.match(threeModelSource, /new THREE\.Raycaster/);
  assert.match(threeModelSource, /intersectObjects\(root\.children,true\)/);
  assert.match(threeModelSource, /satellite-device-select/);
  assert.match(threeModelSource, /satellite-mechanism-link-select/);
  assert.match(continuousSource, /satellite-device-select/);
  assert.match(continuousSource, /satellite-mechanism-link-select/);
  assert.match(threeModelSource, /adcs\.rw\.measured_speed_rad_s_/);
  assert.match(threeModelSource, /comm\.downlink_bps/);
  assert.match(threeModelSource, /eps\.branch\.adcs_power_w/);
  assert.match(threeModelSource, /link\.observed/);
  assert.match(threeModelSource, /link\.flowActive=link\.observed/);
  assert.match(threeModelSource, /Math\.abs\(value\)>1e-9/);
  assert.match(threeModelSource, /function advanceFromFrame/);
  assert.match(threeModelSource, /incoming\.sim_time_s<=previous\.time/);
  assert.match(threeModelSource, /incoming\.sequence===previous\.sequence\+1/);
  assert.match(threeModelSource, /!incoming\.sequence_gap_before/);
  assert.match(threeModelSource, /wheel\.rotation\.z\+=speed\*dt/);
  assert.doesNotMatch(threeModelSource, /function animate\(now\)/);
  assert.doesNotMatch(threeModelSource, /requestAnimationFrame\(animate\)/);
  assert.match(continuousSource, /SatRealtimeSpacecraftModel\?\.update/);
  assert.match(continuousSource, /eps:frameFor\('eps'\), adcs:frameFor\('adcs'\)/);
  assert.match(continuousSource, /comm:frameFor\('comm'\), thermal:frameFor\('thermal'\)/);
  assert.match(htmlSource, /mechanismLinkCommDownlink/);
  assert.match(continuousSource, /topologyLinks/);
  assert.match(continuousSource, /classList\.toggle\('is-observed'/);
  assert.match(continuousSource, /classList\.toggle\('is-selected'/);
  assert.match(htmlSource, /不将参考 CAD 候选误认为实装身份或安装坐标/);
  assert.match(appSource, /invalidateAdcsTelemetry/);
  assert.match(appSource, /const ADCS_TELEMETRY_FIELDS = Object\.freeze/);
  assert.match(appSource, /\.\.\.ADCS_TELEMETRY_FIELDS/);
  assert.match(appSource, /rw_configuration === 'pyramid_4'/);
});
