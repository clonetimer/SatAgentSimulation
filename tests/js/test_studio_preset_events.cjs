'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');

class Element{
  constructor(tag){this.tag=tag;this.children=[];this.value='';this.listeners={};}
  append(...elements){this.children.push(...elements)}
  replaceChildren(...elements){this.children=elements}
  add(option){this.append(option)}
  addEventListener(name,fn){this.listeners[name]=fn}
  setAttribute(name,value){this[name]=value}
  focus(){}
  get lastElementChild(){return this.children.at(-1)}
  get valueAsNumber(){return this.value===''?NaN:Number(this.value)}
  querySelector(selector){
    return this.children.find(node=>selector==='[name="event.effect"]'?node.name==='event.effect':
      selector==='select:not(:disabled)'?node.tag==='select'&&!node.disabled:node.tag===selector)
      ||this.children.map(node=>node.querySelector(selector)).find(Boolean);
  }
}
function load(){
  const document={getElementById:()=>new Element('div'),createElement:tag=>new Element(tag)};
  const context={window:{},document,Option:class extends Element{
    constructor(label,value){super('option');this.label=label;this.value=value}
  }};
  const read=file=>fs.readFileSync(path.join(__dirname,'../../src/sat_sim/web',file+'.js'),'utf8');
  vm.runInNewContext(read('live-scenes').split('const previewSubsystemNames')[0],context);
  // Access the creation closure without exposing test hooks on production pages.
  vm.runInNewContext(read('object-creation').replace(/\}\)\(\);\s*$/,
    'Object.assign(window,{eventEditor,buildPresetEvents,faultPreview,setPolicies:list=>liveCreationPolicies=list});})();'),context);
  return context.window;
}
function template(kind,effect,fields=[],magnitude){
  return {kind,effect,label:'中文'+effect,parameter_fields:fields,magnitude_applicable:magnitude!=null,
    default_event:{effect,event_type:kind,parameters:{},...(magnitude==null?{}:{magnitude})}};
}
function draft(){
  return {obj:{object_id:'whole_spacecraft',execution_capability_id:'whole'},fields:new Map(),
    base:{parameters:{values:{installed_imus:2}}},events:[],eventCatalog:{
      faults:[template('fault','adcs_imu_unit_loss',[{name:'unit',type:'integer',default:1,label:'目标'}])],
      degradations:[template('degradation','solar_panel_efficiency_loss',[],.2)],
      constraints:[template('constraint','adcs_reaction_wheel_speed_limit',[
        {name:'wheel_index',type:'integer',default:0,label:'目标轮号'},
        {name:'max_speed_rad_s',type:'number',default:3,label:'最高转速',minimum:.001}])],
    }};
}
const form=()=>({model:{target:{mode:'nominal'}},simulation:{duration_s:60},
  parameters:{values:{rw_configuration:'orthogonal_3',installed_imus:2}}});
const entry=(kind,effect,start=0,parameters={})=>({kind,effect,start:String(start),end:'',parameters});

test('creation uses the Chinese categories and changes input controls when switching kind',()=>{
  const ui=load(),d=draft(),editor=ui.eventEditor(d);
  const [summary,list,add]=editor.children;
  assert.match(summary.textContent,/故障、退化、运行约束 · 正常工况/);
  add.onclick();
  const select=list.children[0].querySelector('select');
  select.value='degradation';select.onchange();
  const effect=list.children[0].querySelector('[name="event.effect"]');
  assert.equal(effect.children.length,2);
  effect.value=effect.children[1].value;effect.onchange();
  const magnitude=list.children[0].querySelector('input');
  assert.equal(magnitude.name,'event.magnitude');
  magnitude.value='.4';magnitude.listeners.input();
  const out=form();ui.buildPresetEvents(d,out);
  assert.equal(out.model.target.mode,'degradation');
  assert.equal(out.events.degradations[0].magnitude,.4);
  assert.equal(out.events.faults.length,0);
  assert.match(ui.faultPreview(d,out).children[1].children[0].textContent,/退化幅值 0.4/);
  list.children[0].lastElementChild.onclick();
  const cleared=form();ui.buildPresetEvents(d,cleared);
  assert.equal(cleared.model.target.mode,'nominal');
  assert.match(summary.textContent,/正常工况/);
});

test('continuous presets honor policy flags and preserve native indices in mixed tasks',()=>{
  const ui=load(),d=draft(),timing={continuous:true},out=form();
  const policy={capability_id:'whole',continuous:true,supported:true,preset_degradations_supported:true};
  ui.setPolicies([policy]);
  const editor=ui.eventEditor(d,timing);
  assert.equal(editor.children[0].textContent,'退化 · 正常工况');
  d.events=[entry('constraint','adcs_reaction_wheel_speed_limit',70,{wheel_index:2})];
  assert.throws(()=>ui.buildPresetEvents(d,out,timing),/不支持预设运行约束/);
  policy.preset_constraints_supported=true;
  ui.buildPresetEvents(d,out,timing);
  assert.equal(out.model.target.mode,'constraint');
  assert.equal(out.events.constraints[0].parameters.wheel_index,2);
  assert.ok(out.simulation.duration_s>70);
  assert.ok(!('magnitude' in out.events.constraints[0]));
  assert.match(ui.faultPreview(d,out,true).children[1].children[0].textContent,/3 号反作用轮.*会话结束/);
  policy.preset_faults_supported=true;
  d.events.push(entry('fault','adcs_imu_unit_loss',2,{unit:2}));
  ui.buildPresetEvents(d,out,timing);
  assert.equal(out.model.target.mode,'mixed');
  assert.equal(out.events.faults[0].parameters.unit,2);
  assert.match(ui.faultPreview(d,out,true).children[1].children[0].textContent,/2 号惯性测量单元/);
  out.parameters.values.installed_imus=1;
  assert.throws(()=>ui.buildPresetEvents(d,out,timing),/请检查/);
});

test('single-class tasks sort by time and exclude uninstalled EPS loads',()=>{
  const ui=load(),d=draft(),out=form();
  d.obj.object_id='subsystem.eps';
  const trip=template('fault','eps_branch_trip',[{name:'branch',type:'string',label:'支路',
    enum:['comm','adcs','heater','payload'],default:'payload'}]);
  trip.owner='unified_native_eps';
  d.eventCatalog.faults=[trip];
  out.parameters.values.heater_power_w=0;
  d.events=[entry('fault','eps_branch_trip',4,{branch:'heater'}),entry('fault','eps_branch_trip',1)];
  assert.throws(()=>ui.buildPresetEvents(d,out),/支路/);
  out.parameters.values.power_sink_branch='heater';
  ui.buildPresetEvents(d,out);
  assert.equal(out.model.target.mode,'fault');
  assert.equal(out.events.faults[0].start_s,1);
  assert.equal(out.events.faults[1].parameters.branch,'heater');
  const [,rows]=ui.eventEditor(d).children;
  assert.equal(rows.children[0].querySelector('select').disabled,true);
  assert.match(rows.children[0].querySelector('small').textContent,/同类事件/);
  assert.equal(rows.children[1].querySelector('select').name,'event.effect');
  d.events.push(entry('degradation','solar_panel_efficiency_loss'));
  assert.throws(()=>ui.buildPresetEvents(d,out),/一种事件类别/);
});

test('persistent presets clear a prior end time and display the session boundary',()=>{
  const ui=load(),d=draft(),out=form(),timing={continuous:true};
  ui.setPolicies([{capability_id:'whole',continuous:true,supported:true,preset_faults_supported:true}]);
  d.obj.object_id='component.battery';
  d.eventCatalog.faults.push({...template('fault','sudden_capacity_loss'),persistent:true});
  d.events=[{...entry('fault','adcs_imu_unit_loss'),end:'200'}];
  const [,rows]=ui.eventEditor(d,timing).children;
  const effect=rows.children[0].querySelector('[name="event.effect"]');
  effect.value='sudden_capacity_loss';effect.onchange();
  ui.buildPresetEvents(d,out,timing);
  assert.ok(!('end_s' in out.events.faults[0]));
  assert.equal(out.simulation.duration_s,60);
  assert.match(ui.faultPreview(d,out,true).children[1].children[0].textContent,/持续至会话结束/);
});

test('runtime editors split the vector and suppress unavailable installed drives',()=>{
  const ui=load(),container=new Element('div');
  const t=template('fault','gyro_bias_step',[{name:'bias_step_deg_s',type:'vector3_or_number',
    default:[.2,0,0],label:'零偏突变'}]);
  const read=ui.studioEventControlsFor(t,{},container);
  assert.equal(container.children.length,3);
  container.children[2].querySelector('input').value='.7';
  assert.deepEqual([...read().fault_parameters.bias_step_deg_s],[.2,0,.7]);
  assert.match(ui.studioEventUnavailable('adcs_cmg_rate_loss',
    {active_attitude_actuator:'wheels',adcs_actuator_installation:'auto'}),/未装机/);
  assert.equal(ui.studioEventUnavailable('adcs_cmg_rate_loss',{}),'');
});
