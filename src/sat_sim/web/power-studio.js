'use strict';
function mountPowerStudio(root) {
  const el = id => root.getElementById(id);
  const loads = [
    {id:'payload', name:'有效载荷', value:'30'},
    {id:'obc', name:'星务', value:'10'},
    {id:'adcs', name:'姿控', value:'10'},
    {id:'thermal', name:'热控', value:'5'},
    {id:'comm', name:'通信', value:'5'}
  ];
  const components = {solar:'太阳翼', bus:'配电单元', battery:'蓄电池'};
  const number = value => new Intl.NumberFormat('zh-CN',{maximumFractionDigits:3}).format(value);
  let selected = 'solar';

  function selectPart(id) {
    selected = id;
    const load = loads.find(item=>item.id===id);
    for (const part of [...Object.keys(components),'consumer']) {
      el(part).hidden = part !== (load ? 'consumer' : id);
    }
    el('partTitle').textContent = load ? load.name : components[id];
    if (load) el('branchInput').value = load.value;
    for (const button of root.querySelectorAll('[data-part]')) {
      button.setAttribute('aria-pressed', String(button.dataset.part===id));
    }
  }
  for (const load of loads) {
    const button = document.createElement('button');
    button.type='button'; button.className='branch'; button.dataset.part=load.id;
    const name=document.createElement('span'), value=document.createElement('output');
    name.textContent=load.name;
    const rail=document.createElement('span'), fill=document.createElement('i');
    rail.className='rail';rail.append(fill);
    button.append(name,rail,value);
    el('branchList').append(button);
    load.button=button;load.fill=fill;load.reading=value;
  }
  function render() {
    const light=el('light').valueAsNumber, soc=el('soc').valueAsNumber;
    el('lightReading').textContent=light+'%';el('socReading').textContent=soc+'%';
    for(const button of root.querySelectorAll('[data-light]')) {
      button.setAttribute('aria-pressed',String(Number(button.dataset.light)===light));
    }
    const validLoads=loads.every(load=>load.value!=='' && Number.isFinite(Number(load.value)) && Number(load.value)>=0);
    const valid=validLoads && ['rated','capacity','busLimit'].every(id=>el(id).validity.valid);
    const demand=loads.reduce((total,load)=>total+Number(load.value),0);
    const generated=el('rated').valueAsNumber*light/100;
    const limit=el('busLimit').valueAsNumber;
    const shed=new Set();
    let connected=demand;
    // EPS sheds payload, then communications. The preview has no thruster load.
    for (const id of ['payload','comm']) {
      const watts=Number(loads.find(load=>load.id===id).value);
      if (watts>0 && (soc<=30 || connected>limit)) {shed.add(id);connected-=watts}
    }
    const net=generated-connected;
    const balanced=Math.abs(net)<1e-9;
    const full=net>0 && soc===100, depleted=net<0 && soc===20;
    const idle=!valid || balanced || full || depleted;
    const discharge=!idle && net<0;
    const power=v=>valid ? number(v)+' W' : '—';
    el('generation').textContent=power(generated);
    el('connected').textContent=power(connected);
    el('exchange').textContent=power(idle?0:Math.abs(net));
    el('exchange').classList.toggle('reverse',discharge);
    el('storageMode').textContent=idle?'电池支路':discharge?'电池放电':'电池充电';
    el('sourceLine').classList.toggle('idle',!valid || !generated);
    el('storageLine').classList.toggle('idle',idle);
    el('storageLine').classList.toggle('reverse',discharge);
    el('stored').textContent=el('capacity').validity.valid ? number(el('capacity').valueAsNumber*soc/100)+' Wh' : '—';
    el('cells').firstElementChild.style.width=soc+'%';
    el('shedState').textContent=valid?'需求 '+number(demand)+' W / 母线上限 '+number(limit)+' W':'参数待修正';
    const alerts=[];
    if (soc<=30 && shed.size) alerts.push('低荷电状态保护');
    if (connected>limit) alerts.push('剩余负载超过母线上限 '+number(connected-limit)+' W');
    if (full) alerts.push('电池已满，剩余功率 '+number(net)+' W');
    if (depleted) alerts.push('达到放电下限，供电缺口 '+number(-net)+' W');
    el('message').textContent=valid?alerts.join('。'):'请检查'+[
      ...[['rated','额定输出功率'],['capacity','额定容量'],['busLimit','母线功率上限']].filter(([id])=>!el(id).validity.valid).map(([,name])=>name),
      ...loads.filter(load=>load.value==='' || Number(load.value)<0).map(load=>load.name+'请求功率')
    ].join('、');
    for (const load of loads) {
      const watts=Number(load.value);
      load.button.classList.toggle('shed',valid && shed.has(load.id));
      load.fill.style.width=(valid && demand>0?watts/demand*100:0)+'%';
      load.reading.textContent=valid && shed.has(load.id)?'已切除':power(watts);
    }
  }
  el('cells').append(document.createElement('i'));
  for (const button of root.querySelectorAll('[data-part]')) button.onclick=()=>selectPart(button.dataset.part);
  for (const button of root.querySelectorAll('[data-light]')) button.onclick=()=>{
    el('light').value=button.dataset.light;
    render();
  };
  for(const input of root.querySelectorAll('input')) input.oninput=()=>{
    if(input.id==='branchInput')loads.find(load=>load.id===selected).value=input.value;
    render();
  };
  selectPart('solar');render();
  if(root===document && new URLSearchParams(location.search).get('scope')==='whole'){
    root.querySelector('.title small').textContent='整星视图 / 电源 / 参数演示';
    root.querySelector('header a').href='workbench-v2.html';
  }
}
if(document.getElementById('branchList'))mountPowerStudio(document);
