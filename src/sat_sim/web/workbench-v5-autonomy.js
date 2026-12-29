// Task-specific settings and replay. Keep simulator state and policy weights on the server.
import { spacecraft } from './workbench-v5-attitude.js';
const $=id=>document.getElementById(id);
const stages={
  A:['执行机构选择','切换飞轮和 CMG，权衡精稳时间、交接代价与最近 4 秒的飞轮用电。'],
  B:['姿态机动规划','选择加速、滑行、制动或精稳，并选择主用执行机构。底层仍执行角速度和力矩保护。'],
  C:['姿态与能源','结合剩余电量和飞轮功耗，调整机动阶段、主用机构和飞轮出力。'],
  D:['故障重构','指定一台反作用轮暂时失去电机输出，学习把缺失的控制力矩分配给 CMG。'],
  E:['轨道机动','选择滑行、顺推或逆推及点火时长，用有限推进剂完成近圆轨道转移。'],
  F:['整星任务决策','在变轨、调姿观测、充电和下传之间分配时间。每项观测数据全部传回后才计入交付。']
};
const orbital=stage=>stage==='E'||stage==='F';
const defaults=stage=>orbital(stage)?{stage,delta_km:1}:{
  stage,profile:'normal',window_s:240,initial_soc:.5,fault:{wheel:3,start_s:16,end_s:100},
  targets_deg:stage==='A'?[[0,0,150],[0,0,135],[60,10,-15]]:stage==='D'?[[0,0,150]]:[[0,0,150],[60,10,-15]]
};
export const title=stage=>'RL-'+stage+' · '+stages[stage][0];
$('vaStage').replaceChildren(...Object.keys(stages).map(k=>new Option(title(k),k)));
const text=(tag,t)=>{const el=document.createElement(tag);el.textContent=t;return el};
const fmt=(v,p=2)=>v==null||!Number.isFinite(v)?'—':Number(v.toFixed(p)).toString();
const energyCue=e=>!e?'':' · 初始电量 '+fmt(100*e.initial_soc)+'% · '+
  (e.eclipse_lead_s==null?'随机相位':'预计 '+e.eclipse_lead_s+' s 入影')+
  (e.first_s==null?' · 常规窗口':' · 首窗中心 '+e.first_s+' s，间隔 '+e.spacing_s+' s')+
  (e.turn_budget==='current'?' · 按当前许可保发电':e.turn_budget==='recovery'?' · 出影发电优先':e.turn_budget==='measured'?' · 按实测预留回转时间':'');
const sunMode=key=>key==='early'?'地影背光时可提前起转':key==='step'?'日照分段起转':'直接对日';
const describe=s=>orbital(s.stage)?'550 → '+fmt(550+s.delta_km,3)+' km · '+(2*(s.energy?.blocks??1))+' h'+energyCue(s.energy)+(s.energy?.sun_start?' · '+sunMode(s.energy.sun_start):''):
  (s.profile==='normal'?'常规轮速':'X 轴高预载')+' · '+s.targets_deg.length+' 段 × '+s.window_s+' s'+
  (s.stage==='C'?' · 初始电量 '+fmt(100*s.initial_soc)+'%':s.stage==='D'?' · '+s.fault.wheel+' 号轮失效 '+s.fault.start_s+'–'+s.fault.end_s+' s':'');
function recipe(stage,curriculum){
  if(!['B','C','E','F'].includes(stage))return '';
  if(!curriculum)return '初版';
  return orbital(stage)?'多高度训练':stage==='C'?'电池净收支':'末段训练';
}
export function archiveLabel(item){
  const s=item.scenario;
  const cue=!s?'':orbital(s.stage)?fmt(550+s.delta_km)+' km':
    s.fault?s.fault.wheel+' 号轮 '+s.fault.start_s+'–'+s.fault.end_s+' s':
    (s.initial_soc!=null?fmt(100*s.initial_soc)+'% · ':'')+
    (s.profile==='preloaded'?'高预载 ':'')+s.targets_deg.length+' × '+s.window_s+' s';
  if(item.energy_seed!=null){
    const hours=2*(s?.energy?.blocks??1);
    const trained=item.energy_source?energyHours.get(item.energy_source):hours;
    const run=trained==null?'来源 '+item.energy_source?.slice(0,8)+' · '+hours+' h':
      trained===hours?hours+' h':trained+' h 模型 → '+hours+' h';
    const phase=item.energy_source?'复评 '+item.seed+' 起 · '+item.sample_count+' 组':'训练 '+item.energy_episodes+' 轮 · 初评 '+item.seed;
    return ['RL-F 能源协同',phase,(s?.energy?.sun_start==='early'?'提前 ':s?.energy?.sun_start==='step'?'分段 ':'直接 ')+run,'模型 '+item.energy_seed,cue+energyCue(s?.energy)].join(' · ');
  }
  if(item.joint){
    const phase=item.joint_source?'复评 '+item.seed+' 起 · '+item.sample_count+' 组':'训练 '+item.joint_episodes+' 轮 · 初评 '+item.seed;
    return ['RL-F 协同',item.joint_seed,phase,cue,'基础 '+item.training_seed].filter(Boolean).join(' · ');
  }
  const set=item.frozen?'复评 '+item.seed+' 起 · '+item.sample_count+' 组':'初评';
  const variant='curriculum' in item?recipe(item.stage,item.curriculum):'';
  const controller=item.arbitration==='rw-mission-v1'?'分层控制初版':item.hierarchy?'分层控制':'';
  return ['RL-'+item.stage,controller,variant,cue,'训练 '+item.training_seed,set,item.episodes+' 轮'].filter(Boolean).join(' · ');
}
const specialists=['A','B','C','D','E'];
let training=[],lastJoint;
const energyHours=new Map();
function teamLink(){
  // Link to a real trained planner. Never submit or start training on a page visit.
  const item=training.find(a=>a.stage==='F'&&a.curriculum)||training.find(a=>a.stage==='F');
  const link=$('vaTeamLink');
  link.hidden=!item||$('vaStage').value!=='F';
  $('vaEnergyLink').hidden=link.hidden||!lastJoint;
  if(lastJoint)$('vaEnergyLink').href='?archive='+lastJoint.id+'&team=energy#vaTeam';
  if(item)link.href='?archive='+item.id+'&team=on#vaTeam';
}
export function catalog(items){
  // Campaign length alone cannot distinguish independently fitted and transferred models.
  energyHours.clear();
  for(const a of items){
    if(a.energy_seed!=null&&!a.energy_source)energyHours.set(a.id,2*(a.scenario?.energy?.blocks??1));
  }
  lastJoint=items.find(a=>a.task==='autonomy'&&a.joint&&!a.joint_source);
  training=items.filter(a=>a.task==='autonomy'&&!a.frozen);
  teamLink();
}
export const teamActive=()=>!$('vaTeam').hidden && $('vaMode').value!=='single';
const energyActive=()=>teamActive()&&['energy','energyTrain'].includes($('vaMode').value);
const trainingJoint=()=>teamActive()&&['jointTrain','energyTrain'].includes($('vaMode').value);
const frozenJoint=()=>teamActive()&&$('vaMode').value==='joint';
export function teamRequest(data){
  const experts=expertIds();
  const request={training_seed:+$('vaJointSeed').value,episodes:+$('vaJointRounds').value};
  if(energyActive())return {experts,joint:{source:data.joint.source??data.id},
    energy:trainingJoint()?request:{source:data.energy.source??data.id}};
  if(trainingJoint())return {experts,joint:request};
  if(frozenJoint())return {experts,joint:{source:data.joint.source??data.id}};
  return {experts};
}
export function teamHint(){
  $('evaluate').textContent=trainingJoint()?'训练并初评':'复评已存策略';
  $('vaSampleLabel').textContent=trainingJoint()?'独立初评种子':'复评种子';
  $('repeatStatus').textContent=energyActive()?(trainingJoint()?
    '冻结原协同模型。每轮从同一初态试跑充电选择，学习收益差。初评另用新种子。':
    '冻结能源策略，同场复评传统控制、固定规则与原协同。可填 1～10 个种子。'):trainingJoint()?
    '冻结六个基础模型，逐轮同初态对照。初评种子请避开训练区间。':
    frozenJoint()?'冻结协同模型，与原分层、原 PPO 和传统规则同场复评。可填 1～10 个种子。':
    '冻结模型权重，另存复评。可用逗号分隔 1～10 个种子。';
}
export const expertIds=()=>Object.fromEntries(specialists.map(s=>[s,$('vaExpert'+s).value]));
function selectTeam(data){
  const panel=$('vaTeam'),mode=$('vaMode'),box=$('vaModels'),root=$('vaExperts');
  panel.hidden=data.task!=='autonomy'||data.stage!=='F';
  root.replaceChildren();
  teamLink();
  $('evaluate').textContent='复评已存策略';
  $('vaSampleLabel').textContent='复评种子';
  $('vaRepeat').querySelector('summary').firstChild.textContent='复评工况 ';
  if(panel.hidden)return;
  for(const o of mode.options){
    if(['joint','energyTrain','energy'].includes(o.value))o.hidden=o.disabled=o.value==='energy'?!data.energy:!data.joint;
  }
  $('vaJointSeed').value=((data.energy?.training_seed??data.joint?.training_seed??data.training_seed)+100000)%999999970;
  const requested=new URLSearchParams(location.search);
  const toEnergy=data.joint&&requested.get('archive')===data.id&&requested.get('team')==='energy';
  mode.value=toEnergy?'energyTrain':data.energy?'energy':data.joint?'joint':data.hierarchy||requested.get('archive')===data.id&&requested.get('team')==='on'?'hierarchy':'single';
  box.open=false;
  const initial=data.hierarchy?.version==='rw-mission-v1';
  mode.options[1].textContent=initial?'分层控制 · 按最新策略复评':'分层控制 · 对照原 PPO 与传统规则';
  const update=()=>{
    const active=teamActive(),frozen=frozenJoint()||energyActive();
    if(frozen)for(const s of specialists)$('vaExpert'+s).value=data.hierarchy.experts[s].id;
    const ids=expertIds();
    $('vaJoint').hidden=!trainingJoint();
    $('vaJointSeed').disabled=$('vaJointRounds').disabled=!trainingJoint();
    $('vaRepeat').querySelector('summary').firstChild.textContent=trainingJoint()?'训练与初评工况 ':'复评工况 ';
    teamHint();
    box.hidden=!active;
    const missing=specialists.filter(s=>!ids[s]);
    box.querySelector('span').textContent=missing.length?'待选 '+missing.join('、'):
      specialists.every(s=>training.find(a=>a.id===ids[s])?.training_seed===data.training_seed)?
      '已匹配种子 '+data.training_seed:'已选择 5 个模型';
    if(active && missing.length)box.open=true;
    for(const el of root.querySelectorAll('select'))el.disabled=!active||frozen;
  };
  for(const s of specialists){
    const label=text('label','RL-'+s+' · '+stages[s][0]);
    const select=document.createElement('select');
    select.id='vaExpert'+s;
    select.required=true;
    const choices=training.filter(r=>r.stage===s);
    // Prefer a matching seed and budget, and the current curriculum.
    // An archived binding is never silently replaced by a newer model.
    const saved=data.hierarchy?.experts[s].id;
    const matches=choices.filter(a=>a.training_seed===data.training_seed&&a.episodes===data.training.length);
    const chosen=saved??(matches.find(a=>a.curriculum)??matches[0])?.id;
    select.add(new Option(choices.length?'请选择训练归档':'请先训练 RL-'+s,''));
    for(const row of choices){
      const name=[row.training_seed,row.episodes+' 轮',recipe(s,row.curriculum),row.id.slice(0,7)].filter(Boolean).join(' · ');
      select.add(new Option(name,row.id));
    }
    select.value=choices.some(r=>r.id===chosen)?chosen:'';
    select.oninvalid=()=>{box.open=true};
    select.onchange=update;
    label.append(select);
    root.append(label);
  }
  root.append(text('p','各层使用已存 PPO 权重。仍按 RL-F 的三台飞轮执行，未装 CMG。无失效时不转移力矩。'));
  // This draft belongs to the selected archive. A non-energy evaluation
  // must neither submit the power settings nor discard them on the way back.
  let energyDraft=data.settings.energy;
  mode.onchange=()=>{
    const wasEnergy=Boolean($('vaTest-charge'));
    const values=widgets.get('vaTest')?.resolve()??data.settings;
    if(wasEnergy)energyDraft=values.energy;
    update();
    if(wasEnergy!==energyActive())form('vaTest',{...data.settings,delta_km:values.delta_km,energy:energyDraft});
    if(energyActive())$('vaRepeat').open=true;
  };
  update();
}
const widgets=new Map();
function form(id,values) {
  const root=$(id),stage=values.stage;
  root.replaceChildren();
  const formId=id==='vaFields'?'setup':'repeat';
  const wrapper=root.parentNode;
  root.classList.toggle('energyFields',formId==='repeat'&&stage==='F'&&energyActive());
  const read=()=>{throw new Error('请检查工况')};
  let resolve=read;
  const update=()=>{wrapper.querySelector('summary span').textContent=describe(resolve())};
  const field=(key,label,initial,choices=null,min=-180,max=180,step='any',host=root)=>{
    const control=document.createElement(choices?'select':'input');
    control.setAttribute('form',formId);
    control.required=true;
    control.id=id+'-'+key;
    if(choices) choices.forEach(([v,desc])=>control.add(new Option(desc,v)));
    else Object.assign(control,{type:'number',min,max,step});
    control.value=initial;
    const l=text('label',label);
    l.append(control);host.append(l);
    control.oninvalid=()=>{wrapper.open=true};
    return control;
  };
  if(orbital(stage)) {
    const mode=formId==='repeat'&&energyActive();
    const delta=field('delta','目标圆轨道高度（km）',550+values.delta_km,null,548,552,mode?'any':.01);
    const note=text('p','初始高度 550 km，允许升降 0.5～2 km。推力沿轨道切向，短脉冲 10 s，长脉冲 40 s。');
    if(formId==='setup')note.append('训练时按设定高度、随机升轨、随机降轨轮换，初评始终使用设定高度。');
    let profile=()=>({});
    if(mode){
      const defaults=values.energy??{initial_soc:.45,eclipse_lead_s:320,first_s:1200,spacing_s:160};
      const blocks=field('blocks','连续运行',defaults.blocks??1,[[1,'2 小时 · 3 项观测'],[2,'4 小时 · 6 项观测']]);
      const charge=field('charge','初始荷电状态（%）',+(defaults.initial_soc*100).toFixed(5),null,30,95);
      const start=field('sun','对日调姿',defaults.sun_start??(values.energy?'direct':'step'),[
        ['step','日照时分段起转'],['early','日照或地影背光时分段起转'],['direct','直接指向']
      ]);
      const turn=field('turn','地影内回转预留',defaults.blocks===2?(defaults.turn_budget??'fixed'):'current',[
        ['current','按当前许可，优先恢复发电'],['recovery','连续 40 s 受限时优先发电'],
        ['measured','按实测角速率估算'],['fixed','固定 160 s']
      ]);
      let customSun=Boolean(values.energy);
      start.addEventListener('change',()=>{customSun=true});
      blocks.addEventListener('change',()=>{
        if(!customSun)start.value=blocks.value==='2'?'early':'step';
      });
      const phase=field('phase','初始轨道相位',defaults.eclipse_lead_s==null?'seed':'lead',[['lead','按入影时刻设置'],['seed','按种子随机']]);
      const lead=field('lead','预计入影（s）',defaults.eclipse_lead_s??320,null,0,4800,1);
      const windows=field('windows','窗口分布',defaults.first_s==null?'normal':'dense',[['normal','常规分布'],['dense','密集分布']]);
      const first=field('first','首窗中心（s）',defaults.first_s??1200,null,640,3600,1);
      const spacing=field('spacing','窗口间隔（s）',defaults.spacing_s??160,null,120,480,1);
      // Keep the same controls in the same form. A hidden field must never
      // submit a stale value when a window or the mission duration changes.
      for(const [title,controls] of [
        ['轨道与电量',[delta,blocks,charge]],
        ['地影与对日调姿',[phase,lead,start,turn]],
        ['观测窗口',[windows,first,spacing]]
      ]){
        const group=document.createElement('fieldset');
        group.append(text('legend',title),...controls.map(control=>control.parentElement));
        root.append(group);
      }
      const hint='地影按实际轨道计算。每个观测窗口 72 s，低于 25% 触发低电保护。';
      profile=()=>{
        const energy={initial_soc:+(+charge.value/100).toFixed(7)};
        turn.disabled=turn.parentNode.hidden=blocks.value!=='2';
        if(blocks.value==='2'){
          energy.blocks=2;
          if(turn.value!=='fixed')energy.turn_budget=turn.value;
        }
        if(start.value!=='direct')energy.sun_start=start.value;
        note.textContent=hint+(energy.blocks?'两批任务连续运行，中途不重置。':'')+(energy.turn_budget==='current'?'最新一次飞轮加速受限时，优先检查出影后能否恢复充电。':energy.turn_budget==='recovery'?'连续 40 s 未获加速许可且出影充电有风险时，先转回对日。':energy.turn_budget?'首批在地影内按调姿速度预留至少 160 s 回转。':'')+(start.value==='early'?'已请求对日且太阳阵背光时，地影内也可评估 8° 起转。':start.value==='step'?'日照下对日起转受阻时，能源模型会单独评估 8° 的起转动作。':'');
        const dense=windows.value==='dense';
        for(const input of [lead,first,spacing]){
          input.disabled=input.parentNode.hidden=input===lead?phase.value==='seed':!dense;
        }
        if(phase.value==='lead')energy.eclipse_lead_s=+lead.value;
        spacing.setCustomValidity(dense&&+first.value+2*+spacing.value>3954?'末窗中心不得晚于 3954 s，请提前首窗或缩短间隔':'');
        if(dense)Object.assign(energy,{first_s:+first.value,spacing_s:+spacing.value});
        return {energy};
      };
    }
    root.append(note);
    resolve=()=>{
      const delta_km=+(Number(delta.value)-550).toFixed(mode?12:3);
      delta.setCustomValidity(Math.abs(delta_km)<.5?'目标高度与 550 km 至少相差 0.5 km':'');
      return {stage,delta_km,...profile()};
    };
  } else {
    const windowS=field('window','每段时长',values.window_s,[120,180,240,300,600].map(n=>[n,n+' 秒']));
    const profile=field('profile',formId==='setup'?'初评轮速':'复评轮速',values.profile,[['normal','常规'],['preloaded','X 轴高预载']]);
    const soc=stage==='C'&&field('charge',formId==='setup'?'初评电量（%）':'复评电量（%）',+(values.initial_soc*100).toFixed(5),null,30,95,.1);
    const outage=stage==='D'&&[
      field('wheel','失效飞轮',values.fault.wheel,[1,2,3].map(i=>[i,i+' 号 · '+'XYZ'[i-1]+' 轴'])),
      field('start','失效时刻（s）',values.fault.start_s,null,4,592,4),
      field('end','恢复时刻（s）',values.fault.end_s,null,8,596,4)
    ];
    const list=document.createElement('div');list.className='vaTargets';
    const head=text('div','目标姿态（°） · 惯性系 ZYX');
    head.className='vaBar';
    const add=text('button','添加目标');add.type='button';
    head.append(add);root.append(head,list);
    const rows=[];
    const render=()=>{
      list.replaceChildren();add.hidden=rows.length>=4;
      rows.forEach((row,i)=>{
        const area=document.createElement('div');
        row.forEach((v,j)=>field(i+'-'+j,['滚转','俯仰','偏航'][j],v,null,j===1?-90:-180,j===1?90:180,'any',area));
        const remove=text('button','移除');remove.type='button';remove.hidden=rows.length===1;
        remove.setAttribute('aria-label','移除第 '+(i+1)+' 段');
        remove.onclick=()=>{sync();rows.splice(i,1);render();update()};
        area.append(remove);list.append(area);
      });
    };
    const sync=()=>{rows.splice(0,rows.length,...[...list.children].map(el=>[...el.querySelectorAll('input')].map(c=>+c.value)))};
    add.onclick=()=>{sync();rows.push([0,0,0]);render();update();list.lastChild.querySelector('input').focus()};
    rows.push(...values.targets_deg);
    render();
    resolve=()=>{
      sync();
      const s={stage,profile:profile.value,window_s:+windowS.value,targets_deg:rows.map(r=>[...r])};
      if(soc) s.initial_soc=+(+soc.value/100).toFixed(5);
      if(outage) {
        const [wheel,start_s,end_s]=outage.map(v=>+v.value);
        s.fault={wheel,start_s,end_s};
        outage[2].setCustomValidity(start_s<end_s&&end_s<s.window_s?'':'请在失效后、首段结束前恢复电机');
      }
      return s;
    };
  }
  widgets.set(id,{stage,resolve});
  root.oninput=update;root.onchange=update;update();
}
export function setup(values){
  const active=$('task').value==='autonomy';
  $('vaSetup').hidden=$('vaStageField').hidden=!active;
  $('steps').parentNode.hidden=active;
  if(!active){lock(false);return}
  if(values) $('vaStage').value=values.stage;
  const stage=$('vaStage').value;
  if(values||widgets.get('vaFields')?.stage!==stage)form('vaFields',values??defaults(stage));
  $('vaGoal').textContent=stages[stage][1];
  teamLink();
  $('hint').textContent=stage==='F'?'已有 RL-A 至 RL-F 模型后，可进行分层复评和协同训练。':'同初态对照传统规则、示范预训练与 PPO。';
  $('cadence').textContent=orbital(stage)?'BSK-RL · 每 40 秒决策 · 1 秒原始帧':'BSK-RL · 每 4 秒决策 · 0.5 秒原始帧';
  $('train').textContent=stage==='F'?'训练基础策略':'训练并对照';
  lock(false);
}
$('vaStage').onchange=()=>setup();
export function lock(busy){
  $('vaMode').disabled=busy||$('vaTeam').hidden;
  for(const el of $('vaExperts').querySelectorAll('select'))el.disabled=busy||!teamActive()||frozenJoint()||energyActive();
  $('vaJointSeed').disabled=$('vaJointRounds').disabled=busy||!trainingJoint();
  for(const key of ['vaFields','vaTest']) {
    const area=$(key),inactive=key==='vaFields'?$('vaSetup').hidden:$('vaRepeat').hidden;
    for(const el of area.querySelectorAll('input,select,button'))el.disabled=busy||inactive||el.parentNode.hidden;
  }
}
export const scenario=(test=false)=>widgets.get(test?'vaTest':'vaFields').resolve();
export function prepare(data){
  selectTeam(data);
  // The RL-F form includes all five source policies and the full flight
  // scenario. Give it the whole width, keeping one shared evaluation form.
  const mission=!$('vaTeam').hidden;
  $('vaRepeatTitle').hidden=!mission;
  if(mission)$('result').append($('repeat'));
  else $('acRules').before($('repeat'));
  $('vaReplay').hidden=$('vaReport').hidden=$('vaRepeat').hidden=data.task!=='autonomy';
  if(data.task==='autonomy') {
    form('vaTest',data.settings);
    $('vaRepeat').open=energyActive()&&trainingJoint();
  }
}
const actions={rw:'反作用轮',cmg:'CMG',accelerate:'加速',coast:'滑行',brake:'制动',fine:'精稳',full:'全额',half:'半额',economy:'节电',nominal:'不转移',partial:'转移一半',reallocate:'全部转移',prograde:'顺推 40 s',prograde_short:'顺推 10 s',retrograde:'逆推 40 s',retrograde_short:'逆推 10 s',observe:'对地观测',charge:'对日充电',downlink:'对站下传'};
const terms={tracking:'跟踪',holding:'保持',damping:'阻尼',effort:'出力',energy:'用电',terminal:'段末',headroom:'动量余量',unloading:'卸载',rods:'磁力矩器',cmg:'CMG',handover:'交接',wheel_work:'飞轮高功率',reserve:'电量预留',balance:'电池净收支',agility:'精稳速度',continuity:'故障期间保持',progress:'轨道改进',fuel:'耗油',capture:'捕获',accuracy:'轨道误差',imaging:'成像',delivery:'完整交付',data:'传输',slew:'调姿',power:'用电',idle:'无效动作',chatter:'重复点火'};
function table(el,labels,rows) {
  function row(items,head){
    const r=document.createElement('tr');
    r.append(...items.map((t,i)=>text(head||!i?'th':'td',t)));
    return r;
  }
  const head=document.createElement('thead'),body=document.createElement('tbody');
  head.append(row(labels,true));
  body.append(...rows.map(r=>row(r,false)));
  el.replaceChildren(head,body);
}
// Match the backend comparison on the same set of successful legs in all
// three branches, even when only one comparison branch is visible.
function sampleMetrics(entry,arm,space){
  const m=entry[arm],one={...m,count:1,success:Number(m.success)};
  if(space)return {...one,orbit_success:Number(m.orbit_success)};
  const complete=m.legs.filter((_,i)=>['rule','prior','ppo'].every(a=>entry[a].legs[i]?.settled_s!=null));
  const mean=complete.length?complete.reduce((t,leg)=>t+leg.settled_s,0)/complete.length:null;
  return {...one,matched_s:mean,common_legs:complete.length};
}
export function energyCurve(model){
  // Replay the learned choices on their actual training branches. Do not pick
  // the best return in hindsight or present it as an independent evaluation.
  return model.history.map(r=>{
    function bit(path,stage){
      const x=r.decisions[path][stage];
      return x&&x.reduce((s,v,i)=>s+v*model.actor.weights[stage][i],0)>0?'1':'0';
    }
    const a=bit('00','launch'),b=bit(a+'0','daylight');
    return r.utilities[a+b]-r.utilities['00'];
  });
}
function jointDifference(label,[reference,current],single){
  if(reference.stopped||current.stopped)return '对照'+label+' · 存在电量耗尽的提前终止，耗时和用电只累计至实际结束。';
  const change=(v,p,unit)=>{
    const amount=fmt(Math.abs(v),p);
    return amount==='0'?'持平':(v<0?'减少 ':'增加 ')+amount+unit;
  };
  const slew=change(current.slew_s-reference.slew_s,2,' s');
  const power=change(current.attitude_wh-reference.attitude_wh,4,' Wh');
  return '对照'+label+' · '+(single?'当前样本':'本批平均')+'调姿时间'+slew+'，姿控用电'+power;
}
function energyNote(cases,ref,label,all){
  if(all){
    const stopped=cases.some(c=>['rule','fixed','joint','energy'].some(k=>c[k].stopped));
    return (cases.length>1?'曲线显示所选样本，表格汇总全批。':'曲线仅显示当前两种策略。')+
      (stopped?'有样本提前耗尽电量，耗时和用电仅统计至停机。':'最低电量取全批最低值。');
  }
  const full=cases.filter(c=>!c[ref].stopped&&!c.energy.stopped);
  if(full.length===cases.length)return '';
  if(!full.length)return '有策略提前耗尽电量，耗时和用电只计至各自结束，不能直接比较。';
  const mean=key=>full.reduce((total,c)=>total+c[key].attitude_wh,0)/full.length;
  return '含提前耗尽的样本。仅看双方跑满的 '+full.length+' 组，'+label+'姿控用电均值 '+
    fmt(mean(ref),4)+' Wh，能源协同 '+fmt(mean('energy'),4)+' Wh。';
}
const primaryMetrics=new Set(['全程达标','影像交付率','累计调姿 (s)','调姿 (s)','姿控用电 (Wh)','最低电量','累计奖励']);
function expandMetrics(expand){
  $('vaMore').setAttribute('aria-expanded',String(expand));
  $('vaMore').textContent=(expand?'收起':'展开')+'轨道与任务明细';
  for(const row of $('vaMetrics').querySelectorAll('.vaSecondary'))row.hidden=!expand;
}
$('vaMore').onclick=()=>expandMetrics($('vaMore').getAttribute('aria-expanded')!=='true');
function segmentReport(legs,traces){
  const ends=legs.map((leg,i)=>leg&&traces[i].frames.findLast(f=>f.seconds<=leg.end_s));
  const row=(name,read)=>[name,...legs.map((leg,i)=>leg?read(leg,ends[i]):'未执行')];
  return [
    row('段末判定',(leg,end)=>{
      if(!leg.complete)return '提前结束';
      if(leg.settled_s!=null)return '达标';
      if(end.inside)return '保持不足';
      const misses=[end.error_deg>0.1?'指向':'',end.rate_dps>0.01?'角速度':''];
      return misses.filter(Boolean).join('和')+'超限';
    }),
    row('收敛用时 (s)',l=>fmt(l.settled_s,1)),
    row('连续精稳 (s)',l=>fmt(l.hold_s,1)),
    row('段末误差 (°)',(_,f)=>fmt(f.error_deg,4)),
    row('段末角速度 (°/s)',(_,f)=>fmt(f.rate_dps,5)),
    row('交接次数',l=>l.switches.length),
    row('轮速峰值 (rpm)',l=>fmt(l.peak_rpm,1)),
    row('轮速保护 (s)',l=>fmt(l.guard_s,1)),
    row('增益降低 (s)',l=>fmt(l.rate_limited_s,1)),
    row('飞轮用电 (Wh)',l=>fmt(l.energy_wh,5)),
    row('CMG 用电 (Wh)',l=>fmt(l.cmg_wh,5)),
    row('磁卸载用电 (Wh)',l=>fmt(l.coil_wh,5)),
    row('姿控合计 (Wh)',l=>fmt(l.energy_wh+l.cmg_wh+l.coil_wh,5))
  ];
}
// The scope switch reuses the existing report. The chart still follows
// the selected sample and its chosen reference, even in the four-arm view.
function energyComparison(el,data){
  const arms=['rule','fixed','joint','energy'];
  const count=data.cases.length, tasks=data.mission.target_epochs_s.length*count;
  const row=(title,value)=>[title,...arms.map(key=>value(data.evaluation[key],key))];
  const completed=m=>Math.round(m.full_deliveries*count);
  const lowest=key=>Math.min(...data.cases.map(c=>c[key].min_soc));
  table(el,['指标','传统','固定','原协同','能源'],[
    row('完整交付',m=>completed(m)+'/'+tasks),
    row('交付率',m=>fmt(100*completed(m)/tasks,1)+'%'),
    row('全程达标',m=>m.success+'/'+count),
    row('调姿 (s)',m=>fmt(m.slew_s,1)),
    row('姿控 (Wh)',m=>fmt(m.attitude_wh,3)),
    row('最低电量',(_,k)=>fmt(lowest(k)*100,1)+'%'),
    row('低于 25%',(_,k)=>data.cases.filter(c=>c[k].min_soc<.25).length+'/'+count),
    row('电量耗尽',m=>Number(m.stopped)+'/'+count),
    row('累计奖励',m=>fmt(m.score,2))
  ]);
  const names=['传统控制','固定规则','原协同','能源协同'];
  names.forEach((name,i)=>{
    const cell=el.tHead.rows[0].cells[i+1];
    cell.title=name;
    cell.setAttribute('aria-label',name);
  });
}
function metrics(stage,meta){
  const fields=orbital(stage)?[
    ...(stage==='F'?[['入轨达标',m=>m.orbit_success+'/'+m.count],['影像交付率',m=>fmt(m.full_deliveries/(3*(meta.energy?.blocks??1))*100,1)+'%']]:[]),
    ['稳定入轨 (s)','captured_s'],
    ['末端半长轴绝对差 (m)','axis_error_m'],['偏心幅值 (m)','ecc_amplitude_m'],
    ['点火次数','firings'],['耗油 (g)','fuel_used_g',3],['累计 Δv (m/s)','dv_mps',4],
    ...(stage==='F'?[['完整交付 (项)','full_deliveries'],['下传 (MB)','delivered_mb'],['积压 (MB)','backlog_mb'],[meta.joint?'累计调姿 (s)':'调姿 (s)','slew_s']]:[])
  ]:[
    ['精稳达标',m=>m.passed+'/'+m.leg_count],
    ['收敛 (s)¹','matched_s'],['末段误差 (°)','leg_tail_rms_deg',4],
    ['交接次数','switch_count'],['低收益往返','low_return_count'],
    ['姿控用电 (Wh)','total_wh',4],['飞轮峰值 (W)','peak_wheel_w'],
    ...(stage==='A'?[['高功率用电 (Wh)','high_work_wh',4]]:[]),
    ...(stage==='C'?[['电池净变化 (Wh)',m=>fmt((m.final_soc-meta.initial_soc)*80,4)]]:[]),
    ...(stage==='D'?[['故障期误差 (°)','failed_rms_deg'],['请求转移 (N·m·s)','reassigned_nms',4],['恢复后精稳 (s)','recovery_s']]:[])
  ];
  if(stage==='F'&&meta.hierarchy)fields.push(['姿控用电 (Wh)','attitude_wh',4]);
  if(meta.energy)fields.push(['电量耗尽',m=>Number(m.stopped)+'/'+m.count],['仿真时长 (s)','elapsed_s']);
  if(stage==='F'&&meta.joint)fields.push(['末端电量',m=>fmt(m.final_soc*100)+'%']);
  return [[stage==='E'?'入轨达标':'全程达标',m=>m.success+'/'+m.count],...fields,['最低电量',m=>fmt(m.min_soc*100)+'%'],['累计奖励','score']];
}
function series(stage,meta) {
  const fields=orbital(stage)?[
   ['半长轴偏差','m','axis_error_m',2],['偏心幅值','m','ecc_amplitude_m',2],
   ['实际推力','N','thrust_n',3],['已用推进剂','g','fuel_used_g',3],['电池净功率','W','net_w'],
   ...(stage==='F'?[['对准误差','°','error_deg',3],['已下传','MB','delivered_mb'],['星上积压','MB','backlog_mb'],['载荷与数传功率','W','service_w']]:[])
  ]:[
   ['指向误差','°','error_deg',4],['角速度','°/s','rate_dps',4],['姿控功率','W','attitude_w'],
   ['姿控用电','Wh','total_wh',5],['飞轮功率','W',f=>f.wheel_w.reduce((a,b)=>a+b,0)],
   ['CMG 力矩','N·m',f=>Math.hypot(...f.cmg_torque_nm),5],
   ...(stage==='D'?[['转移力矩请求','N·m','redirect_nm',5]]:[]),
   ...[1,2,3].map(n=>[n+' 号轮力矩','N·m',f=>f.motor_nm[n-1],5])
  ];
  fields.push(['荷电状态','%',f=>100*f.soc,2,meta.energy?25:null],['太阳阵发电','W','solar_w']);
  if(stage==='C')fields.push(['累计发电','Wh','generatedWh',5],
    ['电池能量变化','Wh',f=>(f.soc-meta.initial_soc)*80,5]);
  if(stage==='D')fields.push(['失效轴 CMG 实际力矩','N·m',f=>f.cmg_torque_nm[meta.fault.wheel-1],5],
    ['失效电机未执行力矩','N·m','unavailable_nm',5]);
  return fields;
}
const colors=['#ffca80','#72e0ca'];
// Mark only discrete differences in issued modes, never tiny numeric noise in the state.
function intervals(stage,traces,total){
  function same(a,b){
    if(!a||!b)return false;
    if(orbital(stage))return a.executed===b.executed && a.service_w===b.service_w;
    if(a.cmg_active!==b.cmg_active || a.phase!==b.phase)return false;
    if(stage==='C'&&a.cmg_active)return a.share_request===b.share_request;
    if(stage==='D'&&a.offline_wheel&&a.cmg_active)return a.repair_request===b.repair_request;
    return true;
  }
  const output=[];
  for(let i=0;i<total;i++){
    if(same(traces[0].frames[i],traces[1].frames[i]))continue;
    const last=output.at(-1);
    if(last?.[1]===i)last[1]=i+1;
    else output.push([i,i+1]);
  }
  return output;
}
// A second view of the same two traces. The two attitude projections share
// the inertial camera and use the actual reference at the selected frame.
function activity(stage,f,rule) {
  if(!f)return '已结束';
  if(f.decision==null)return '初始';
  if(orbital(stage)){
    if(f.thrust_n)return f.thrust_n>0?'顺推':'逆推';
    if(f.service_w>0)return f.executed==='observe'?'成像':'下传';
    if(f.executed==='charge')return f.sunlight&&f.net_w>0&&f.soc<1?'充电':'对日';
    return f.executed==='coast'?'滑行':'等待';
  }
  if(stage==='D'&&f.offline_wheel)return f.cmg_active&&f.repair_request?'重构':'失效';
  if(!rule && (stage==='B'||stage==='C'))return actions[f.phase]||'初始';
  return f.cmg_active?'CMG':'飞轮';
}
const palette={'飞轮':'#719dd5',CMG:'#4ab9aa','加速':'#68abed','制动':'#ec9e66','精稳':'#67c5ab',
  '顺推':'#f2c47a','逆推':'#dc9876','重构':'#b197ef','失效':'#ed786c','成像':'#6cbaf4','下传':'#49beaf','充电':'#c2b868'};
function lanes(stage,traces){
  return traces.map(t=>{
    const runs=[];
    for(const [i,f] of t.frames.entries()){
      const name=activity(stage,f,t.strategy==='rule');
      const last=runs.at(-1);
      if(last?.name===name)last.end=i+1;
      else runs.push({name,start:i,end:i+1});
    }
    return runs;
  });
}
function orientation(canvas,buffer,data,traces,runs,point,total,ranges,label,primary) {
  const w=canvas.clientWidth,h=canvas.clientHeight;
  if(!w||!h)return;
  const dpr=Math.min(2,window.devicePixelRatio||1);
  canvas.width=w*dpr;canvas.height=h*dpr;
  const g=canvas.getContext('2d');g.scale(dpr,dpr);
  const top=h-58, scale=Math.min(w/2-2, (top-18)*1.35);
  const X=i=>4+(w-8)*Math.min(i/(total-1||1),1);
  g.textAlign='center';g.font='12px system-ui';
  g.fillStyle='#173142';g.fillRect(w/2,2,1,top-5);
  for(const [j,t] of traces.entries()){
    const f=t.frames[point],center=w*(.25+.5*j);
    if(f){
      const m=data.mission;
      const goal=f.goal_mrp??m.targets_mrp[m.timeline[f.stage].target];
      spacecraft(buffer,f.sigma_bn,goal,colors[j]);
      const height=scale*buffer.height/buffer.width;
      g.drawImage(buffer,center-scale/2,(top-height-16)/2,scale,height);
    }
    g.fillStyle=colors[j];
    g.fillText((j?primary:label)+' · '+activity(data.stage,f,t.strategy==='rule'),center,top-7,w/2-5);
    const y=top+j*17;
    for(const span of runs[j]){
      const left=X(span.start),width=X(span.end)-left;
      g.fillStyle=palette[span.name]||'#38546c';
      g.fillRect(left,y,Math.max(1,width),14);
      if(width>g.measureText(span.name).width+5){
        g.fillStyle=palette[span.name]?'#071725':'#e4efff';
        g.fillText(span.name,left+width/2,y+11);
      }
    }
    g.fillStyle=colors[j];g.fillRect(0,y,3,14);
  }
  for(const [a,b] of ranges){
    g.fillStyle='#87aaff';g.fillRect(X(a),top+33,Math.max(1,X(b)-X(a)),3);
  }
  g.fillStyle='#fff';g.fillRect(X(point)-1,top-2,2,40);
  g.fillStyle='#b9d4de';
  g.textAlign='left';g.fillText('0 s',4,h-4);
  g.textAlign='center';g.fillText('虚线为目标姿态',w/2,h-4);
  g.textAlign='right';g.fillText(fmt(Math.max(...traces.map(t=>t.frames.at(-1).seconds)),1)+' s',w-4,h-4);
}
// Window edges are timestamps on the same archive clock as the cursor.
// A point at opening still reports the interval that just ended.
function opportunities(m) {
  const bands=(epochs,half,name)=>epochs.map((centre,j)=>({
    name, number:j+1, from:centre-half, to:centre+half
  }));
  return [...bands(m.target_epochs_s,m.observation_half_s,'观测'),
    ...bands(m.station_epochs_s,m.pass_half_s,'过站')].sort((a,b)=>a.from-b.from);
}
function windowInput(a,m){
  if(!a)return '—';
  const x=a.observation;
  for(const [name,open,wait] of [['观测',13,18],['过站',14,19]]){
    if(x[open])return name+'窗已开';
    const gap=Math.round(600*x[wait]);
    if(gap<m.interval_s)return name+'窗 · '+gap+' s 后';
  }
  return '本步无窗口';
}
function opportunityBands(g,windows,X,duration,total) {
  g.save();
  g.textAlign='center';
  const bands=[];
  for(const win of windows){
    if(win.from>duration)continue;
    const x=X(win.from/duration*(total-1)),right=X(Math.min(1,win.to/duration)*(total-1));
    const color=win.name==='观测'?'#6cbaf4':'#7be1c5';
    g.fillStyle=color;
    g.fillRect(x,17,Math.max(1,right-x),3);
    // Only combine captions. Every exact time remains a separate bar and event.
    const last=bands.at(-1);
    if(last&&last.name===win.name&&x-last.right<g.measureText(win.name+win.number).width+5){
      last.right=right;last.end=win.number;
    }else bands.push({...win,x,right,color});
  }
  const edge=X(total-1);
  for(let i=0;i<bands.length;i++){
    const b=bands[i],next=bands[i+1],prev=bands[i-1];
    const l=prev?(prev.right+b.x)/2+2:4,r=next?(b.right+next.x)/2-2:edge;
    const title=b.name+b.number+(b.end?'–'+b.end:'');
    const half=Math.min(g.measureText(title).width,r-l)/2;
    g.fillStyle=b.color;
    g.fillText(title,Math.max(l+half,Math.min(r-half,(b.x+b.right)/2)),13,Math.max(1,r-l));
  }
  g.restore();
}
// Keep the timing of a sustained lock separate from the final success flag.
// Frame 0 has no attitude command. A target boundary closes the previous leg.
function withHistory(trace,stage,energy=false){
  const space=orbital(stage);
  let entered=null,generatedWh=0,attitudeWh=0,slewSeconds=0,settledScore=0;
  const frames=trace.frames.map((f,i,raw)=>{
    if(!space && i && raw[i-1].stage!==f.stage)entered=null;
    if(f.inside && (space||i))entered??=f.seconds;
    else entered=null;
    const continuous=entered===null?0:f.seconds-entered;
    if(stage==='F'){
      const wheelWatts=f.wheel_w.reduce((a,b)=>a+b,0);
      let settlement=null;
      if(i){
        const elapsed=f.seconds-raw[i-1].seconds;
        attitudeWh+=wheelWatts*elapsed/3600;
        if(f.error_deg>3||f.rate_dps>0.5)slewSeconds+=elapsed;
        // Settle at the last recorded frame of each action, including early battery stops.
        if(energy&&f.decision!==raw[i+1]?.decision){
          const action=trace.actions[f.decision];
          settledScore=action.cumulative;
          settlement=action.reward;
        }
      }
      return {...f,continuous,attitudeWh,wheelWatts,slewSeconds,settledScore,settlement};
    }
    if(stage!=='C')return {...f,continuous};
    // Incoming power is the sample for the interval ending at this frame.
    if(i)generatedWh+=f.solar_w*(f.seconds-raw[i-1].seconds)/3600;
    return {...f,continuous,generatedWh};
  });
  return {...trace,frames};
}
function plot(canvas,profiles,pick,x,total,ranges,windows,guide,discrete) {
  const w=canvas.clientWidth,h=canvas.clientHeight;
  if(!w||!h)return;
  const dpr=Math.min(2,window.devicePixelRatio||1);
  canvas.width=w*dpr;canvas.height=h*dpr;
  const g=canvas.getContext('2d');g.scale(dpr,dpr);
  const lines=profiles.map(r=>r.frames.map(pick));
  const values=lines.flat();
  const high=Math.max(...values,guide??-Infinity),low=Math.min(...values,guide??Infinity);
  const X=i=>4+(w-8)*i/(total-1||1);
  const top=windows.length?43:21;
  const extent=h-24-top;
  const Y=v=>high===low?top+extent/2:top+extent*(high-v)/(high-low);
  if(guide===25){
    // The two strategies can enter eclipse at slightly different times.
    // Draw a separate strip for each trace without inventing missing frames.
    profiles.forEach(({frames},k)=>{
      g.fillStyle=colors[k];
      let start=-1;
      for(let i=0;i<=frames.length;i++){
        if(frames[i]?.sunlight<1){if(start===-1)start=i}
        else if(start>=0){g.fillRect(X(start),top+k*4,Math.max(1,X(i-1)-X(start)),2);start=-1}
      }
    });
  }
  g.fillStyle='#7395e02e';
  for(const [from,to] of ranges)g.fillRect(X(from),top,Math.max(1.5,X(to)-X(from)),extent);
  g.fillStyle='#b9d4de';g.font='12px system-ui';
  for(const n of [0,.5,1]){
    const y=top+extent*n;
    g.fillRect(4,y,w-8,.28);
    if(n!==.5)g.fillText(fmt(high-(high-low)*n,4),5,n===0?top-7:h-6);
  }
  if(guide!=null){
    g.save();
    g.textAlign='right';g.fillStyle=g.strokeStyle='#bacbd3';g.setLineDash([2,4]);
    g.fillText(guide===25?'低电保护 25%':'持续门限 '+guide+' s',w-5,top-7);
    g.beginPath();g.moveTo(4,Y(guide));g.lineTo(w-4,Y(guide));g.stroke();
    g.restore();
  }
  lines.forEach((v,i)=>{
    g.strokeStyle=colors[i];g.lineWidth=1.6;g.setLineDash(i?[]:[5,3]);g.beginPath();
    v.forEach((y,j)=>{
      if(discrete&&j&&y!==v[j-1])g.lineTo(X(j),Y(v[j-1]));
      g.lineTo(X(j),Y(y));
    });
    g.stroke();
  });
  g.fillStyle='#b9d4de';g.textAlign='right';
  const right=Math.max(...profiles.map(t=>t.frames.at(-1).seconds));
  if(windows.length)opportunityBands(g,windows,X,right,total);
  g.fillText('0 – '+fmt(right,1)+' s',w-5,h-6);
  const xx=X(x);g.fillStyle='#d7ecf6';g.fillRect(xx,top,1,extent);
  lines.forEach((v,i)=>{
    if(x>=v.length)return;
    g.fillStyle=colors[i];g.beginPath();g.arc(xx,Y(v[x]),i?3:5,0,Math.PI*2);g.fill();
  });
}
function executing(frame,decision,previous){
  if(!decision)return '初始';
  if(frame.soc===0)return '电量耗尽';
  const cmd=frame.executed;
  if(frame.thrust_n)return (frame.thrust_n>0?'顺推 ':'逆推 ')+fmt(Math.abs(frame.thrust_n))+' N';
  if(cmd==='coast'){
    const request=decision.commands[0];
    const commanded=request!=='coast' && !(request.endsWith('_short')&&frame.seconds>decision.seconds+10);
    if(commanded&&decision.inhibited)return previous?.soc<.25?'低电保护':'推进剂不足';
    return '滑行';
  }
  if(cmd==='charge')return !frame.sunlight?'地影中':frame.soc>=1?'已充满':frame.net_w>0?'充电中':frame.solar_w>0?'发电未抵负载':'对日调姿';
  const image=cmd==='observe';
  if(frame.service_w>0)return image?'正在成像':'正在下传';
  if(frame.site_epoch_s==null)return image?'等待观测窗口':'等待过站';
  // The physical line of sight and angular rate are sampled before service.
  if(frame.elevation_sin<Math.sin(10*Math.PI/180))return '仰角不足';
  if(frame.sight_cos<Math.cos((image?25:70)*Math.PI/180))return '等待对准';
  if(previous?.rate_dps>0.5)return '等待角速度降低';
  return image?'目标已拍满':'无完整影像待传';
}
// Each option points at an existing telemetry frame. For spacecraft
// operations the timestamp is the end of the first powered interval.
const classification={necessary:'必要交接',partial:'部分收益',low_return:'低收益往返'};
function eventMenu(stage,traces,entry,arms,label,windows,contrast,primary) {
  const menu=$('vaMarker');
  const placeholder=new Option('关键时刻','');
  placeholder.disabled=true;
  menu.replaceChildren(placeholder);
  if(windows.length){
    const group=document.createElement('optgroup');
    group.label='任务窗口';
    for(const win of windows){
      for(const [t,edge] of [[win.from,'开始'],[win.to,'结束']]){
        const i=traces[1].frames.findIndex(f=>f.seconds===t);
        if(i<0)continue;
        const opt=new Option(t+' s · '+win.name+win.number+' '+edge,'time-'+i);
        opt.dataset.frame=i;
        group.append(opt);
      }
    }
    if(group.children.length)menu.append(group);
  }
  if(['hierarchy','joint','energy'].includes(arms[1])){
    const group=document.createElement('optgroup');
    group.label=arms[1]==='energy'?'能源协同 · 充电与对日':arms[1]==='joint'?'协同控制 · 充电与调姿选择':'分层控制 · 调整 RL-F 请求';
    const target=traces[1];
    let inSegment=false;
    for(const [step,a] of target.actions.entries()){
      const v=a.arbitration;
      if(v.energy){
        for(const ctrl of v.attitude){
          const applied=Boolean(ctrl.sun_step?.applied);
          if(applied&&!inSegment){
            // The first post-decision frame can still carry the previous motor command.
            const start=ctrl.seconds+1;
            const motor=target.frames.slice(start,start+4).find(f=>f.request_s>ctrl.seconds);
            const mark=new Option(motor?motor.seconds+' s · 分段起转对日（飞轮力矩）':
              ctrl.seconds+' s · 分段起转请求','sun-'+ctrl.seconds);
            mark.dataset.frame=motor?.seconds??start;
            group.append(mark);
          }
          inSegment=applied;
        }
      }
      const hold=v.energy?.return_reserve;
      const firstHold=hold&&(!target.actions[step-1]?.arbitration.energy?.return_reserve||hold.recovery?.carried===false);
      if(v.energy?!v.energy.stage&&!firstHold:v.joint?!v.joint.new_option&&v.mission===v.joint.base:v.mission===a.choice[0])continue;
      const opt=new Option(a.seconds+' s · '+decisionReason(v),'plan-'+step);
      opt.dataset.frame=a.seconds+1;
      group.append(opt);
    }
    if(group.children.length)menu.append(group);
  }
  if(contrast?.changes.length){
    // A decision is timestamped at the beginning of its interval. Jump to
    // the first frame produced by that request, not the last previous one.
    const group=document.createElement('optgroup');
    group.label='同一观测下的不同选择';
    const {frames,actions}=traces[1];
    let i=0, previous=-2;
    for(const {step} of contrast.changes){
      const start=step!==previous+1;
      previous=step;
      if(!start)continue;
      while(i<frames.length&&frames[i].decision!==step)i++;
      if(i===frames.length)break;
      const opt=new Option(fmt(actions[step].seconds,1)+' s · 决策分歧开始','contrast-'+step);
      opt.dataset.frame=i;
      group.append(opt);
    }
    if(group.children.length)menu.append(group);
  }
  for(const [side,{frames,actions}] of traces.entries()){
    const marks=[];
    const note=(i,caption)=>{
      if(i>=0&&frames[i])marks.push([i,caption]);
    };
    const summary=entry[arms[side]];
    if(orbital(stage)){
      if(arms[1]==='energy'){
        note(frames.reduce((m,f,i)=>f.soc<frames[m].soc?i:m,0),'最低电量');
        if(summary.stopped)note(frames.length-1,'电量耗尽 · 提前结束');
        if(frames.length>7201)note(7200,'第二批任务开始');
      }
      for(let i=1;i<frames.length;i++){
        const f=frames[i],last=frames[i-1];
        if(arms[1]==='energy'){
          if((f.sunlight<1)!==(last.sunlight<1))note(i,f.sunlight<1?'入影':'出影');
          if((f.soc<.25)!==(last.soc<.25))note(i,f.soc<.25?'低于保护线':'恢复至保护线');
        }
        if(f.thrust_n!==last.thrust_n)note(i,f.thrust_n===0?'停推':f.thrust_n>0?'顺推':'逆推');
        if(stage==='F'){
          if(f.service_w&&f.service_w!==last.service_w)note(i,f.executed==='observe'?'开始成像':'开始下传');
          if(f.full_deliveries>last.full_deliveries)note(i,'交付第 '+f.full_deliveries+' 项');
        }
      }
      if(summary.captured_s!=null)note(frames.findIndex(f=>f.seconds===summary.captured_s),'稳定入轨');
    }else{
      for(const [j,leg] of summary.legs.entries()){
        const settled=leg.settled_s!=null,when=settled?leg.start_s+leg.settled_s:leg.end_s;
        note(frames.findIndex(f=>f.seconds===when),'第 '+(j+1)+' 段'+(settled?'精稳':'未达标'));
      }
      frames.forEach((f,i)=>{
        if(f.cmg_switch){
          const event=actions[f.decision]?.handover;
          note(i,'切至'+(f.cmg_active?' CMG':'飞轮')+(event?' · '+classification[event.kind]:''));
        }
        if(stage==='D'&&i&&f.offline_wheel!==frames[i-1].offline_wheel)
          note(i,f.offline_wheel?'电机失效':'电机恢复');
      });
    }
    if(!marks.length)continue;
    const group=document.createElement('optgroup');
    group.label=side?primary:label;
    for(const [i,title]of marks.sort(([a],[b])=>a-b)){
      const opt=new Option(fmt(frames[i].seconds,1)+' s · '+title,side+'-'+i);
      opt.dataset.frame=i;
      group.append(opt);
    }
    menu.append(group);
  }
  menu.hidden=menu.options.length<2;
  menu.selectedIndex=0;
}
const reasons={
  reserve:'预留电量',window:'优先保留业务窗口',acquire:'提前对准',prepoint:'预留调姿时间',
  transit:'对准后利用空档点火',orbit:'按轨控建议修正',agree:'点火建议一致',idle:'按任务计划执行',coast:'取消点火并保持指向',resume:'取消点火，利用过站窗口续传'
};
const burnNames=['coast','prograde_short','prograde','retrograde_short','retrograde','observe','downlink','charge'];
function decisionReason(v){
  if(v.energy?.return_reserve?.recovery)return '暂缓对地调姿，优先恢复出影发电';
  if(v.energy?.return_reserve)return '暂缓对地调姿，保持对日以便出影发电';
  if(v.energy?.stage==='launch')return v.energy.bank?'先对日 40 秒，再评估点火':'保留本步点火';
  if(v.energy?.bank)return '放弃提前对地，继续对日蓄电';
  if(v.joint?.tracking)return '推迟充电，提前对地跟踪';
  if(v.joint?.tracking===false)return '保留对日充电';
  return reasons[v.reason];
}
function arbitrationCaption(a){
  const row=$('vaDecision'),v=a?.arbitration;
  row.hidden=!v;
  if(v)row.textContent=a.seconds+' s · RL-F 请求'+actions[burnNames[v.mission]]+'，RL-E 建议'+actions[burnNames[v.orbit]]+'。'+decisionReason(v)+'。';
}
function arbitrationDetail(detail,a,frame,end){
  const decision=a.arbitration.attitude[Math.floor((frame.seconds-1-a.seconds)/4)];
  const {votes,gain_scale,seconds,sun_step:segment}=decision;
  const levels=['全额','半额','节电'];
  const rows=document.createElement('table');
  table(rows,['姿控层','模型建议','本次处理'],[
    ['A · 机构',votes.A[0]?'CMG':'反作用轮',votes.A[0]?'仅有飞轮，限制指令角速率':'反作用轮'],
    ['B · 阶段',['加速','滑行','制动','精稳'][votes.B[1]],'保留速率阻尼'],
    ['C · 能源',levels[votes.C[2]],segment?.applied?'起转 8° · '+levels[segment.vote[2]]:'仅调节加速分量'],
    ['D · 重构',['不转移','转移一半','全部转移'][votes.D[1]],decision.recovery==='nominal'?'三轮正常，不转移':'未检测到失效，已拦截']
  ]);
  const e=a.arbitration.energy;
  if(segment){
    const pending=frame.request_s==null||frame.request_s<=seconds;
    detail.append(text('p',segment.applied?
      seconds+' s 决策沿原方向分段起转。'+(a.observation[10]<=0?'地影内太阳阵背光，提前调整对日方向。':'')+'用 8° 计算比例力矩，指向误差仍按完整目标统计。'+
        (pending?'本帧尚未执行这次起转指令。':''):
      'RL-C 已复核 8° 分段请求，继续按完整目标调姿。'));
  }
  if(e?.turn_estimate){
    const t=e.turn_estimate;
    detail.append(text('p',(t.carried?'沿用本次地影内测得的':'过去 40 s 测得的')+'对日偏角变化率 '+fmt(t.rate_rad_s*180/Math.PI,3)+'°/s，预留 '+fmt(t.budget_s,1)+' s 转回对日方向。'));
  }
  if(e?.return_reserve){
    const r=e.return_reserve;
    const risk=r.recovery;
    if(risk){
      const why=risk.carried?'沿用本次地影内的回转判断。':risk.restricted_steps!=null?
        '最近一次飞轮未获额外加速许可，最近 10 次中有 '+risk.restricted_steps+' 次受限。':
        '过去 40 s 飞轮一直未获额外加速许可。';
      detail.append(text('p',why+'按当时转速再转 40 s，预计对日偏角 '+fmt(risk.projected_angle_deg,1)+'°，在该方向恢复日照只可发电约 '+fmt(risk.projected_sun_w,1)+' W，低于待机所需的 23.2 W。预计出影电量 '+fmt(100*r.projected_soc)+'%。下个决策时刻仍检查采集和点火条件，见光后清除预留。'));
    }else{
      detail.append(text('p','地影中无法发电。若本步转向观测，预计 '+fmt(r.horizon_s,1)+' s 后电量降至 '+fmt(100*r.projected_soc)+'%，低于 25%。下个决策时刻重新评估。'));
    }
  }
  if(e?.stage)detail.append(text('p','原协同建议「'+actions[burnNames[e.proposed]]+'」。预计 '+fmt(e.entry_s,1)+' s 后入影。沿用原方案时预估出影电量 '+fmt(e.projected_soc*100)+'%，选择蓄电的预估收益差 '+fmt(e.value,4)+' 分。'));
  const j=a.arbitration.joint;
  if(j){
    const style=['常规调姿','时间优先','节电优先'][j.heads[1]];
    const before=fmt(decision.expert_gain*100,2),after=fmt(gain_scale*100,2);
    const gain=before===after?'沿用标称增益的 '+after+'%':'由标称增益的 '+before+'% 调至 '+after+'%';
    const base=actions[burnNames[j.base]],actual=actions[a.commands[0]];
    detail.append(text('p',(j.base===a.choice[0]?'沿用本步分层建议「'+base+'」':'本步分层建议「'+base+'」，协同策略选择「'+actual+'」')+'。'+style+'，'+gain+'。'));
  }
  const gain=(j?'':'目标增益为标称值的 '+fmt(gain_scale*100,2)+'%。')+(frame.request_s==null?'本帧尚无飞轮指令。':
    '本帧飞轮力矩来自 '+fmt(frame.request_s,1)+' s 的指令（K = '+fmt(frame.applied_k,4)+'），轮速变化在下一帧体现。');
  detail.append(text('p','姿控决策 '+seconds+'–'+Math.min(seconds+4,end)+' s。'+gain),rows);
}
function modelSources(data){
  const root=$('vaRules').querySelector('div');
  const links=document.createElement('div');
  links.className='vaSources';
  for(const s of [...specialists,'F']){
    const ref=s==='F'?{id:data.policy_source,training_seed:data.training_seed}:data.hierarchy.experts[s];
    const anchor=text('a','RL-'+s+' · '+ref.training_seed);
    anchor.href='?archive='+ref.id;
    anchor.title='打开 RL-'+s+' 的训练归档 '+ref.id;
    links.append(anchor);
  }
  if(data.energy){
    const link=text('a','原协同 · '+data.joint.training_seed);
    link.href='?archive='+data.joint.source;
    links.append(link);
  }
  const pass=data.hierarchy.version==='rw-mission-v1'?'初版在取消点火后保持指向。重新复评会采用最新的过站续传策略。':'取消点火时，若处于过站窗口且有完整影像待传，优先申请下传。';
  root.prepend(text('p','分层控制使用下列冻结模型。RL-F 安排业务，RL-E 决定推力。姿控按三台飞轮的装机条件执行，保留原力矩上限。'+pass),links);
}
function actuator(frame){
  const current=frame.cmg_active?'CMG':'反作用轮';
  if(frame.cmg_switch)return current+' · 已交接';
  if(frame.cmg_requested!=null && frame.cmg_requested!==frame.cmg_active && frame.cmg_hold_remaining_s>0)
    return current+' · 保持 '+fmt(frame.cmg_hold_remaining_s,1)+' s';
  return current;
}
export function mount(data,request){
  const combined=Boolean(data.hierarchy),joint=data.joint,energy=data.energy,primary=energy?'能源协同':joint?'协同控制':combined?'分层控制':'PPO';
  const stage=data.stage,space=orbital(stage),choices=series(stage,data.settings),metric=metrics(stage,{...data.settings,hierarchy:combined,joint});
  const main=energy?'energy':joint?'joint':combined?'hierarchy':'ppo';
  $('vaDecision').hidden=true;
  expandMetrics(false);
  if(stage==='F'){
    $('hint').textContent=energy?'比较低电量和连续地影下的观测交付与姿控耗电。':joint?'协同层同时权衡任务收益、调姿时长和飞轮用电。':combined?'分层控制与原 PPO、传统规则使用相同初态。':'同初态对照传统规则、示范预训练与 PPO。';
    $('cadence').textContent=combined?'任务与轨控 40 s · 姿控 4 s · 原始帧 1 s':'BSK-RL · 每 40 秒决策 · 1 秒原始帧';
  }
  $('vaAgainst').replaceChildren(...(energy?[
    new Option('对照原协同','joint'),new Option('对照固定规则','fixed'),new Option('对照传统控制','rule')]:combined?
    [...(joint?[new Option('对照原分层','hierarchy')]:[]),new Option('对照原 PPO','ppo'),new Option('对照传统规则','rule')]:
    [new Option('对照传统规则','rule'),new Option('对照示范预训练','prior')]));
  const windows=stage==='F'?opportunities(data.mission):[];
  const meta=data.settings,play=$('vaSeek'),canvas=$('vaPlot'),params=new URLSearchParams(location.search);
  $('vaTitle').textContent=title(stage)+(combined?' · '+primary:'');
  $('vaCondition').textContent=describe(meta)+(space?'': ' · 滚转 / 俯仰 / 偏航 '+meta.targets_deg.map(t=>'('+t.join(', ')+')°').join(' → '));
  const recipeName=recipe(stage,data.policy.curriculum);
  const modelHours=energy?2*(energy.history[0].energy.blocks??1):null;
  const runHours=energy?2*(data.settings.energy.blocks??1):null;
  const version=energy?(modelHours===runHours?' · 能源协同':' · '+modelHours+' h 模型 → '+runHours+' h 复评'):joint?' · 协同控制':combined?(data.hierarchy.version==='rw-mission-v1'?' · 分层控制初版':' · 分层控制'):recipeName?' · '+recipeName:'';
  const heights=joint?(energy??joint).history.map(r=>550+r.delta_km):data.policy.training_deltas_km?.map(km=>550+km);
  const scope=$('vaScope');
  scope.replaceChildren(new Option('当前样本','case'));
  if(data.cases.length>1)scope.prepend(new Option('本批统计','batch'));
  if(energy)scope.append(new Option(data.cases.length>1?'本批四策略':'四策略对照','all'));
  if(!space)scope.append(new Option('游标所在段','leg'));
  scope.hidden=scope.options.length<2;
  const desired=params.get('archive')===data.id?params.get('scope'):null;
  scope.value=[...scope.options].find(o=>o.value===desired)?.value??scope.options[0].value;
  let lastLeg=-1;
  function updateStats(){
    const all=scope.value==='all',single=scope.value!=='batch'&&!all,byLeg=scope.value==='leg';
    lastLeg=-1;
    $('vaMore').hidden=stage!=='F'||all;
    $('vaScopeNote').hidden=true;
    if(byLeg&&!traces.length){
      $('vaSummary').textContent='正在读取分段结果…';
      $('vaReport').querySelector('table').replaceChildren();
      return;
    }
    const entry=data.cases.find(c=>String(c.seed)===$('vaSeed').value);
    const summary=values.map(a=>{
      if(single)return sampleMetrics(entry,a,space);
      const batch=data.evaluation[a];
      // The stored aggregate averages per-flight minima. In the joint report
      // show the lowest physical reserve actually reached by any sample.
      return joint?{...batch,min_soc:Math.min(...data.cases.map(c=>c[a].min_soc))}:batch;
    });
    if(joint){
      const hint=all?'整批比较传统控制、固定规则、原协同与能源协同。':jointDifference(label,summary,single);
      $('hint').dataset.replay=hint;
      if($('acExpand').getAttribute('aria-expanded')==='false')$('hint').textContent=hint;
    }
    const stats=$('vaMetrics');
    stats.classList.toggle('vaCompare',all);
    if(energy){
      const note=energyNote(single?[entry]:data.cases,values[0],label,all);
      $('vaScopeNote').textContent=note;
      $('vaScopeNote').hidden=!note;
    }
    if(all){
      $('vaSummary').textContent=(energy.source?'独立复评':'训练后初评')+' · 共 '+data.cases.length+' 组';
      energyComparison(stats,data);
    }else if(byLeg){
      lastLeg=traces.find(t=>t.frames[point]).frames[point].stage;
      const legs=summary.map(item=>item.legs[lastLeg]);
      const leg=legs.find(Boolean);
      $('vaSummary').textContent='第 '+(lastLeg+1)+' 段 · '+leg.start_s+'–'+Math.max(...legs.map(l=>l?.end_s??0))+' s';
      table(stats,['整段结果',label,primary],segmentReport(legs,traces));
    }else{
      $('vaSummary').textContent=((energy?energy.source:joint?joint.source:data.policy_source)?'独立复评':'训练后初评')+' · '+
        (single?'种子 '+entry.seed:'共 '+data.cases.length+' 组')+version;
      const secondary=k=>stage==='F'&&!primaryMetrics.has(k)&&!(k==='电量耗尽'&&summary.some(m=>m.stopped));
      const fields=stage==='F'?[...metric].sort(([a],[b])=>Number(secondary(a))-Number(secondary(b))):metric;
      table(stats,['指标',label,primary],fields.map(([k,field,p=2])=>[
        joint&&!single&&k==='最低电量'?'全批最低电量':k,...summary.map(m=>
        typeof field==='string'?fmt(m[field],p):field(m)
      )]));
      if(stage==='F'){
        fields.forEach(([k],i)=>stats.tBodies[0].rows[i].classList.toggle('vaSecondary',secondary(k)));
        expandMetrics($('vaMore').getAttribute('aria-expanded')==='true');
      }
    }
    $('vaRules').querySelector('div').replaceChildren(...[
      stages[stage][1]+(stage==='C'?(data.policy.curriculum?'奖罚按每步实际电池储能变化计算，低电量时权重增加。':'此归档沿用初版的姿控负载计分。'):''),
      (joint?'四种策略使用同一初态与原 RL-F 评分。每秒对准误差超过 3° 或角速度超过 0.5°/s 计入调姿时长。姿控用电由三台飞轮逐秒功率积分。':combined?'传统规则、原 PPO 与分层控制各自从同一初态运行。任务和轨控每 40 秒决策，姿控每 4 秒更新。姿控用电按三台飞轮实测功率逐秒积分。':'传统规则和两版策略从同一初态出发。示范预训练用合成状态学习规则，PPO 在此基础上训练 '+data.training.length+' 轮。')+(single?'表中仅统计当前曲线对应的样本。':joint?'全批最低电量取所有样本的最低值。调姿时间、用电和末端电量按样本取平均。':'表中次数和用量为样本均值。')+'累计奖励仅适合同任务、同一记分方式比较。',
      ...(stage==='F'?['曲线上方标出观测和过站窗口。“关键时刻”可定位窗口起止。功率和传输量按刚结束的 1 秒结算。星上积压含未拍完整的影像，可下传量只计已拍完整的剩余数据。'+(data.policy.ppo.feature_map?'模型同时使用接下来 40 秒的开窗信息和可下传量。':'')]:[]),
      '连续时长从首个满足两项条件的原始帧起算，超限或切换目标即清零。「关键时刻」标出持续到末尾的达标区间起点。',
      ...(heights?['训练按指定目标、随机升轨、随机降轨轮换，目标高度范围 '+fmt(Math.min(...heights),3)+'～'+fmt(Math.max(...heights),3)+' km。评估使用页面所示目标，训练高度逐轮保存在导出包中。']:[]),
      space?'轨道以两体引力和有限时长切向推力计算。末尾 120 秒内半长轴偏差和偏心幅值均须不超过 100 m。稳定入轨时间取达标样本最后一次连续满足判据的起点。'+(stage==='F'?'全程达标还要求完成全部观测与下传。':''):
      (byLeg?'表中是游标所在目标段的最终结果。收敛用时从本段开始计，切换边界帧属于前一段。增益降低统计比例增益低于标称值的时间，包含主动滑行和制动。':'¹ 只统计三种策略均达标的 '+summary[1].common_legs+' 段。')+
      '指向误差不超过 0.1°、角速度不超过 0.01°/s，持续 20 秒并保持到段末。精稳达标按段计，全程达标要求每一段都通过。'+
      (stage==='A'?'高功率用电按飞轮总功率超过 40 W 的时段统计。':stage==='D'?'转移量是交给 CMG 的力矩请求。失效轴 CMG 实际力矩还包含该轴原有控制任务。故障起止时间及轴号在训练中随机变化。':stage==='C'?'训练初始电量在 40%～85% 内随机变化。飞轮正功分配只调整 CMG 主用时的飞轮加速部分，保留制动和动量保护。姿态同时影响受光。可在曲线中比较累计发电与电池能量变化，后者也包含平台 22 W 固定负载。':'')
    ].map(t=>text('p',t)));
    if(combined)modelSources(data);
    if(energy){
      const c=energy.costs;
      const split=data.settings.energy.sun_start;
      const learnedSplit=energy.history[0].energy.sun_start;
      $('vaRules').querySelector('div').prepend(
        ...(split!==learnedSplit?[text('p','模型训练采用「'+sunMode(learnedSplit)+'」，本次复评采用「'+sunMode(split)+'」，权重保持不变。')]:[]),
        ...(split?[text('p',(split==='early'?'日照下或地影内太阳阵背光时，':'仅在日照下，')+'若对日起转受阻、发电不足 22 W 且未触发低电保护，能源协同请求 RL-C 评估 8° 的同向起转。角速度阻尼、飞轮限制和最终对日目标不变。')]:[]),
        ...(data.settings.energy.blocks===2?[text('p','两批任务连续运行，共 6 项观测，存储仍为 72 MB。首批在地影内检查拍摄和回转的电量预算。'+(data.settings.energy.turn_budget?'回转至少预留 160 s。离开对日方向后按实测角速率和目标方向更新，暂缓观测后沿用估算，见光后清除。':'回转固定预留 160 s。')+(['current','recovery'].includes(data.settings.energy.turn_budget)?'若出影电量预计低于 25%、'+(data.settings.energy.turn_budget==='current'?'最近一次飞轮未获额外加速许可':'过去 40 s 飞轮持续受限')+'，且继续转向会使恢复日照时的发电不足以维持待机，优先回到对日方向。':'')+(data.settings.energy.turn_budget!==energy.history[0].energy.turn_budget?'本次复评更换了回转策略，训练权重保持不变。':''))]:[]),
        text('p','能源协同在原协同基础上学习是否先对日再点火，以及是否保留第一次可选的充电时段。固定规则采用相同专家模型，满足 58% 等提前跟踪条件即调姿，使用常规节奏。传统控制沿用原任务规则。'),
        text('p','荷电曲线上沿的两条色带分别标出两种策略的地影，含半影。虚线为低电保护线，发电量由实际光照和指向决定。'),
        text('p','训练曲线比较同一初态下学得的充电选择与两处均沿用原协同建议的收益。'+(modelHours===4?'两者都检查回转余量。':'')+(learnedSplit?'两者都允许分段起转。':'')+'训练额外扣除每秒调姿 '+c.slew_s+' 分、每 Wh 姿控用电 '+c.attitude_wh+' 分、最低电量低于 45% 和末电量低于 80% 的缺口比例乘 '+c.low_margin+' 和 '+c.terminal_deficit+' 分、跌破保护线 '+c.protection+' 分、未达标 '+c.failure+' 分。四种复评统一采用原任务奖励。')
      );
    }else if(joint){
      const {slew_s,attitude_wh,low_margin,final_deficit}=joint.costs;
      $('vaRules').querySelector('div').prepend(
        text('p','协同训练保留原六个模型，每 40 秒评估是否推迟非必要充电及调姿节奏。每 4 秒执行姿控，原有力矩、轮速和低电保护持续生效。'),
        text('p','训练曲线按同初态相对原分层的净收益绘制。两侧都从任务分中扣除调姿每秒 '+slew_s+' 分、飞轮每 Wh '+attitude_wh+' 分，并按每步最低电量低于 65% 和末端低于 75% 的缺口比例分别乘 '+low_margin+' 和 '+final_deficit+' 扣分。复评累计奖励不含这些额外扣分。')
      );
    }
  }
  $('vaSeed').replaceChildren(...data.cases.map(c=>new Option('种子 '+c.seed,c.seed)));
  $('vaSeries').replaceChildren(...choices.map(([name,unit],i)=>new Option(name+'（'+unit+'）',i)));
  const diagram=choices.length;
  choices.push(['姿态与动作时序','°','error_deg',4]);
  $('vaSeries').append(new Option('姿态与动作时序',diagram));
  if(stage==='F'){
    $('vaSeries').append(new Option('已采集（MB）',choices.length));
    choices.push(['已采集','MB','generated_mb',1]);
  }
  const dwell=space?'连续满足入轨条件':'连续精稳时长';
  $('vaSeries').append(new Option(dwell+'（s）',choices.length));
  choices.push([dwell,'s','continuous',1,space?data.mission.dwell_s:data.mission.hold_s]);
  if(stage==='F')for(const field of [['姿控功率','W','wheelWatts',3],['姿控用电','Wh','attitudeWh',5]]){
    $('vaSeries').append(new Option(field[0]+'（'+field[1]+'）',choices.length));
    choices.push(field);
  }
  if(stage==='F'){
    $('vaSeries').append(new Option('累计调姿（s）',choices.length));
    choices.push(['累计调姿','s','slewSeconds',0]);
  }
  if(energy){
    // Append groups so links saved with existing series indices retain their meaning.
    const group=(title,fields)=>{
      const opts=document.createElement('optgroup');
      opts.label=title;
      for(const field of fields){
        opts.append(new Option(field[0]+'（'+field[1]+'）',choices.length));
        choices.push(field);
      }
      $('vaSeries').append(opts);
    };
    group('任务结果',[['完整交付','项','full_deliveries',0],['已结算累计奖励','分','settledScore',3]]);
    group('飞轮实际力矩',[1,2,3].map(n=>[n+' 号轮力矩','N·m',f=>f.motor_nm[n-1],5]));
  }
  const buffer=document.createElement('canvas');
  buffer.width=352;buffer.height=310;
  const bookmarked=data.id===params.get('archive') && data.cases.some(c=>String(c.seed)===params.get('sample'));
  let traces=[],label,values=[],total=0,token=0,cache=new Map(),point=0,timer,ranges=[],runs=[],contrast;
  $('vaAgainst').value=energy?'joint':joint?'hierarchy':combined?'ppo':'rule';
  // New cooperative results open on the metric being optimised. A saved
  // series of zero is represented by the absence of the series parameter.
  if(joint && !bookmarked)$('vaSeries').value=choices.findIndex(s=>energy?s[0]==='荷电状态':s[2]==='slewSeconds');
  if(bookmarked){
    $('vaSeed').value=params.get('sample');
    if([...$('vaAgainst').options].some(o=>o.value===params.get('against')))$('vaAgainst').value=params.get('against');
    const seriesId=Number(params.get('series')),frame=Number(params.get('frame'));
    if(Number.isInteger(seriesId)&&choices[seriesId])$('vaSeries').value=seriesId;
    if(Number.isSafeInteger(frame)&&frame>=0)point=frame;
  }
  function bookmark(){
    if(!traces.length)return;
    const url=new URL(location.href);
    for(const k of ['t','compare'])url.searchParams.delete(k);
    const state={archive:data.id,sample:$('vaSeed').value,frame:point,scope:scope.value==='batch'?'':scope.value,series:+$('vaSeries').value,against:combined?values[0]:values[0]==='prior'?'prior':''};
    for(const [k,v] of Object.entries(state)){
      if(v)url.searchParams.set(k,v);else url.searchParams.delete(k);
    }
    if(url.href!==location.href)history.replaceState(null,'',url);
  }
  function pause(){
    clearInterval(timer);timer=null;$('vaPlay').textContent='播放';
  }
  function jump(n){
    pause();draw(n);bookmark();
  }
  function draw(n){
    if(!traces.length)return;
    point=Math.max(0,Math.min(total-1,n));play.value=point;
    const [name,unit,key,p=2,guide]=choices[+$('vaSeries').value];
    const pick=f=>typeof key==='string'?f[key]:key(f);
    const rows=traces.map(t=>t.frames[point]);
    const choicesAt=rows.map((f,i)=>f?.decision!=null?traces[i].actions[f.decision]:null);
    if(scope.value==='leg'&&rows.find(Boolean).stage!==lastLeg)updateStats();
    const now=rows.find(Boolean).seconds;
    $('vaNow').textContent=fmt(now,1)+' s';
    $('vaClock').textContent='原始帧 #'+point+' / '+(total-1);
    play.setAttribute('aria-valuetext',$('vaNow').textContent);
    $('vaBack').disabled=point===0;
    $('vaNext').disabled=$('vaEvent').disabled=point===total-1;
    $('vaNumbers').replaceChildren(...rows.map((f,i)=>text('span',(i?primary:label)+' · '+(f?fmt(pick(f),p)+' '+unit:'已结束'))));
    const titles=['本帧',label,primary];
    const field=(s,fn)=>[s,...rows.map((f,i)=>f?fn(f,choicesAt[i],i):'已结束')];
    const status=space?(f,a,i)=>executing(f,a,traces[i].frames[point-1]):actuator;
    table($('vaActions'),titles,[
      field(combined?'最终指令':'决策请求',(f,a,i)=>a?(i===0&&values[0]==='rule'&&['B','C'].includes(stage)?actions[a.commands[0]]+' · 常规控制':a.commands.map(k=>actions[k]).join(' · ')):'初始'),
      field(space?'动作执行':'主用机构',status),
      ...(energy?[field('光照 / 发电',f=>(f.sunlight===0?'地影':f.sunlight<1?'半影':'日照')+' · '+fmt(f.solar_w,1)+' W'),
        field('电池净功率',f=>fmt(f.net_w,1)+' W'+(f.soc<.25?' · 低电':''))]:[]),
      ...(stage==='C'?[field('飞轮正功分配',f=>f.cmg_applied_share==null?'独立控制':fmt(f.cmg_applied_share*100,1)+'%')]:[]),
      ...(stage==='D'?[field('电机状态',f=>f.offline_wheel?f.offline_wheel+' 号失效':'正常')]:[]),
      ...(stage==='F'?[field('已交付',f=>f.full_deliveries+' / '+f.image_mb.length+' 项')]:[]),
      ...(energy?[field('本帧结算',f=>fmt(f.settlement,3)),field('已结算累计',f=>fmt(f.settledScore,3))]:
        [field('步末奖励',(_,a)=>fmt(a?.reward,3)),field('步末累计',(_,a)=>fmt(a?.cumulative,3))])
    ]);
    const detail=$('vaDetail').querySelector('div');
    if(combined)arbitrationCaption(choicesAt[1]);
    if($('vaDetail').open){
      const grid=document.createElement('table');
      const keys=new Set(choicesAt.flatMap(a=>Object.keys(a?.terms??{})));
      table(grid,['奖罚项',label,primary],[...keys].map(k=>field(terms[k]||k,(_,a)=>fmt(a?.terms[k],5))));
      const action=choicesAt.find(Boolean);
      detail.replaceChildren(text('p',action?'决策区间 '+action.seconds+'–'+Math.min(total-1,action.seconds+(space?40:4))+' s。奖罚在区间末结算，图上读数对应游标所在的原始帧。':'初始帧尚无决策。'));
      if(energy&&choicesAt.some((a,i)=>a&&a.seconds+40>traces[i].frames.at(-1).seconds)){
        detail.append(text('p','电量耗尽的轨迹按实际停止时刻结算最后一步，不补帧。'));
      }
      if(combined&&choicesAt[1])arbitrationDetail(detail,choicesAt[1],rows[1],traces[1].frames.at(-1).seconds);
      if(values[0]==='prior'&&choicesAt[1]){
        const alternative=contrast?.changes.find(c=>c.step===rows[1].decision);
        const note=text('p',!contrast?'本次无法复算同一观测下的选择。':
          '用 PPO 的观测复算，'+contrast.steps+' 步中有 '+contrast.changes.length+' 步选择不同。'+
          (alternative?'本步预训练会选「'+alternative.prior.map(k=>actions[k]).join(' · ')+'」，PPO 选择「'+choicesAt[1].commands.map(k=>actions[k]).join(' · ')+'」。':'本步两者选择相同。'));
        note.className='vaContrast';
        detail.append(note);
      }
      if(!space&&choicesAt.some(a=>a?.handover)){
        const grants=document.createElement('table');
        const entry=(title,fn)=>field(title,(f,a,i)=>a?.handover?fn(a.handover,a,f,i):'—');
        table(grants,['本步交接',label,primary],[
          entry('交接时刻',e=>fmt(e.seconds,1)+' s'),
          entry('判定',e=>classification[e.kind]),
          entry('测量误差',e=>fmt(e.measured_error_deg,3)+'°'),
          entry('上步飞轮均功率',(_,a,f,i)=>a.seconds===0?'—':fmt(traces[i].actions[f.decision-1].wheel_work_wh*900,2)+' W')
        ]);
        detail.append(grants);
      }
      if(stage==='F'){
        const packets=document.createElement('table');
        table(packets,['影像',label,primary],metaRows(rows.find(Boolean).image_mb.length));
        function metaRows(count){
          return Array.from({length:count},(_,j)=>field('目标 '+(j+1),f=>
            fmt(f.image_mb[j],1)+' / '+fmt(f.received_mb[j],1)));
        }
        detail.append(text('p','已采集 / 已下传（MB），每项 '+data.mission.image_mb+' MB。'),packets);
        if(action){
          const forecast=document.createElement('table');
          forecast.className='vaOpportunity';
          table(forecast,['步首观测量',label,primary],[
            field('业务窗口',(_,a)=>windowInput(a,data.mission)),
            field('可下传',(_,a)=>a?fmt(a.observation[15]*data.mission.storage_mb,2)+' MB':'—')
          ]);
          detail.append(forecast);
        }
      }
      if(action)detail.append(grid);
    }
    const showBodies=+$('vaSeries').value===diagram;
    canvas.setAttribute('aria-label',showBodies?'原始帧姿态对照，上行是'+label+'，下行是'+primary+'。点选时序跳转。':name+'对照，点选跳转原始帧');
    if(showBodies)orientation(canvas,buffer,data,traces,runs,point,total,ranges,label,primary);
    else plot(canvas,traces,pick,point,total,ranges,windows,guide,key==='full_deliveries'||key==='settledScore');
  }
  async function refresh(){
    pause();
    const id=++token,seed=$('vaSeed').value,arm=$('vaAgainst').value;
    traces=[];values=[arm,main];label=energy?{rule:'传统控制',fixed:'固定规则',joint:'原协同'}[arm]:arm==='rule'?'传统规则':arm==='ppo'?'原 PPO':arm==='hierarchy'?'原分层':'预训练';
    $('vaLoad').hidden=false;$('vaLoad').textContent='正在读取归档原始帧…';$('vaTrack').hidden=true;
    updateStats();
    try{
      const comparison='/archives/'+data.id+'/autonomy/'+seed+'/ppo/contrast';
      if(arm==='prior'&&!cache.has(comparison)){
        // An unavailable diagnostic must not prevent original frame replay.
        cache.set(comparison,request(comparison).catch(()=>{cache.delete(comparison);return null}));
      }
      const pairs=await Promise.all(values.map(v=>{
        const path='/archives/'+data.id+'/autonomy/'+seed+'/'+v;
        if(!cache.has(path))cache.set(path,request(path).then(t=>withHistory(t,stage,energy)));
        return cache.get(path);
      }));
      const sameState=arm==='prior'?await cache.get(comparison):null;
      if(id!==token)return;
      contrast=sameState;
      traces=pairs;
      total=Math.max(...pairs.map(t=>t.frames.length));play.max=total-1;
      ranges=intervals(stage,traces,total);
      runs=lanes(stage,traces);
      eventMenu(stage,traces,data.cases.find(c=>String(c.seed)===seed),values,label,windows,contrast,primary);
      const difference=$('vaDifference'),first=ranges[0]?.[0];
      const type={A:'主用机构',B:'机动阶段或机构',C:'机动或出力分配',D:'机构或故障重构',E:'点火',F:'任务执行'}[stage];
      difference.classList.toggle('active',!!ranges.length);
      difference.querySelector('span').textContent=type+(ranges.length?'有差异的时段':'时序一致');
      $('vaJump').hidden=!ranges.length;
      if(ranges.length){
        const t=(traces[0].frames[first]??traces[1].frames[first]).seconds;
        $('vaJump').textContent='首处差异 '+fmt(t,1)+' s';
        $('vaJump').onclick=()=>jump(first);
      }
      $('vaLoad').hidden=true;$('vaTrack').hidden=false;jump(point);
    }catch(e){if(id===token){cache.clear();$('vaLoad').hidden=false;$('vaLoad').textContent='无法载入原始帧 · '+e.message}}
  }
  scope.onchange=()=>{updateStats();bookmark()};
  $('vaSeed').onchange=()=>{cache.clear();point=0;refresh()};
  $('vaAgainst').onchange=refresh;$('vaSeries').onchange=()=>jump(point);
  $('vaDetail').ontoggle=()=>draw(point);
  $('vaPlay').onclick=()=>{
    if(timer)return jump(point);
    if(point===total-1)draw(0);
    $('vaPlay').textContent='暂停';
    timer=setInterval(()=>{
      if(document.hidden||point>=total-2)return jump(document.hidden?point:total-1);
      draw(point+1);
    },100);
  };
  play.oninput=()=>{pause();draw(+play.value)};
  play.onchange=bookmark;
  $('vaNext').onclick=()=>jump(point+1);$('vaBack').onclick=()=>jump(point-1);
  $('vaMarker').onchange=e=>{
    const menu=e.target,frame=Number(menu.selectedOptions[0].dataset.frame);
    if(Number.isInteger(frame)){
      if(/^(contrast|plan)-/.test(menu.value))$('vaDetail').open=true;
      jump(frame);
    }
    menu.selectedIndex=0;
  };
  $('vaEvent').onclick=()=>{
    const sig=(t,i)=>{const f=t.frames[i];return f?[f.cmg_active,f.offline_wheel,f.executed,f.stage,f.phase,f.share_request,f.repair_request,f.service_w].join('/'):'-'};
    for(let j=point+1;j<total;j++)if(traces.some(t=>sig(t,j)!==sig(t,point)))return jump(j);
    jump(total-1);
  };
  canvas.onclick=e=>jump(Math.round((e.offsetX-4)/(canvas.clientWidth-8)*(total-1)));
  const resize=new ResizeObserver(()=>draw(point));resize.observe(canvas);
  const toTeam=params.get('archive')===data.id && ['on','energy'].includes(params.get('team')) && location.hash==='#vaTeam';
  refresh().then(()=>{
    if(toTeam && traces.length && teamActive() && !$('repeat').hidden){
      $('vaMode').focus({preventScroll:true});
      $('repeat').scrollIntoView({block:'start'});
    }
  });
  return ()=>{++token;pause();resize.disconnect();scope.onchange=null;traces=[];cache.clear()};
}
