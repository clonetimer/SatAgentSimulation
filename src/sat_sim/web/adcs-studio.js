'use strict';
function mountAttitudeStudio(root) {
  const get=id=>root.getElementById(id);
  const read=id=>get(id).valueAsNumber;
  const cases={
    aligned:{angle:0,rate:0,bias:0,kp:0.04,kd:0.06,limit:0.02},
    offset:{angle:18,rate:0.4,bias:0,kp:0.04,kd:0.06,limit:0.02},
    limited:{angle:-30,rate:-0.4,bias:0,kp:0.04,kd:0.06,limit:0.008}
  };
  const parts={sensor:['惯性测量单元','0%'],controller:['姿态控制器','50%'],wheel:['反作用轮','100%']};
  const radians=degrees=>degrees*Math.PI/180;
  const signed=(value,places)=>(value>0?'+':'')+Number(value.toFixed(places));
  function selectPart(id){
    for(const button of root.querySelectorAll('[data-part]')){
      button.setAttribute('aria-pressed',String(button.dataset.part===id));
      get(button.dataset.part).hidden=button.dataset.part!==id;
    }
    get('component').textContent=parts[id][0];
    get('selectedDevice').style.setProperty('--pos',parts[id][1]);
  }
  function drawDial(){
    const angle=read('angle'),theta=radians(angle),canvas=get('scale'),side=canvas.clientWidth;
    if(!side)return;
    const ratio=window.devicePixelRatio||1;
    canvas.width=canvas.height=Math.round(side*ratio);
    const ctx=canvas.getContext('2d'),radius=side*.4;
    ctx.scale(ratio,ratio);ctx.translate(side/2,side/2);
    for(const factor of [1,.74,.43]){
      ctx.beginPath();ctx.arc(0,0,radius*factor,0,2*Math.PI);ctx.strokeStyle=factor===1?'#517383':'#2c4858';ctx.stroke();
    }
    for(let tick=0;tick<360;tick+=5){
      ctx.save();ctx.rotate(radians(tick));ctx.beginPath();ctx.moveTo(0,-radius);
      ctx.lineTo(0,-radius+(tick%30===0?9:4));ctx.strokeStyle=tick%30===0?'#bdd6df':'#577080';ctx.stroke();ctx.restore();
    }
    ctx.font='12px system-ui';ctx.textAlign='center';ctx.fillStyle='#c4dbe3';ctx.fillText('0°',0,-radius-8);
    ctx.beginPath();ctx.setLineDash([4,4]);ctx.moveTo(0,0);ctx.lineTo(0,-radius);
    ctx.strokeStyle='#92c8db';ctx.stroke();ctx.setLineDash([]);
    ctx.beginPath();ctx.arc(0,0,radius*.80,-Math.PI/2,theta-Math.PI/2,angle<0);
    ctx.lineWidth=2;ctx.strokeStyle='#f3bb72';ctx.stroke();
    ctx.rotate(theta);ctx.beginPath();ctx.moveTo(0,0);ctx.lineTo(0,-radius+3);ctx.stroke();
    ctx.beginPath();ctx.moveTo(0,-radius-2);ctx.lineTo(-4,-radius+8);ctx.lineTo(4,-radius+8);
    ctx.closePath();ctx.fillStyle='#f3bb72';ctx.fill();
    get('satellite').style.setProperty('--angle',angle+'deg');get('angleValue').textContent=signed(angle,0)+'°';
  }
  function update(){
    drawDial();
    const rate=read('rate')+read('bias');
    const command=-read('kp')*radians(read('angle'))-read('kd')*radians(rate);
    const limit=read('limit'),applied=Math.max(-limit,Math.min(limit,command));
    const valid=Array.from(root.querySelectorAll('.inputs input')).every(input=>input.validity.valid) && Number.isFinite(command);
    const saturated=valid && Math.abs(command)>limit;
    get('rateOut').textContent=Number.isFinite(rate)?signed(rate,3)+' °/s':'—';
    get('commandOut').textContent=valid?signed(command,5)+' N·m':'—';
    get('bodyOut').textContent=valid?signed(applied,5)+' N·m':'—';
    get('torqueState').textContent=valid?(saturated?'达到上限':'限幅范围内'):'请检查输入';
    get('torqueNote').textContent=get('limit').validity.valid?'执行范围 ±'+limit+' N·m':'请输入非负力矩上限';
    get('torqueFill').style.width=(valid && limit>0?Math.abs(applied)/limit*100:0)+'%';
    get('torqueState').closest('.authority').classList.toggle('alert',saturated);
    for(const button of root.querySelectorAll('[data-case]')){
      const matches=Object.entries(cases[button.dataset.case]).every(([id,v])=>read(id)===v);
      button.setAttribute('aria-pressed',String(matches));
    }
  }
  for(const button of root.querySelectorAll('[data-part]'))button.onclick=()=>selectPart(button.dataset.part);
  for(const button of root.querySelectorAll('[data-case]'))button.onclick=()=>{
    for(const [id,v] of Object.entries(cases[button.dataset.case]))get(id).value=v;
    update();
  };
  root.querySelectorAll('input').forEach(input=>input.oninput=update);
  new ResizeObserver(drawDial).observe(get('scale').parentElement);
  selectPart('sensor');update();
  const params=new URLSearchParams(location.search);
  if(root===document && params.get('scope')==='whole'){
    get('scopeTrail').textContent='整星视图 / 姿态控制 / 参数演示';
    root.querySelector('header a').href='workbench-v2.html';
  }
  if(Object.hasOwn(parts,params.get('part')))selectPart(params.get('part'));
  const loadComposition=window.createCompositionView(get('partsPanel'),id=>{
    switchTab(false);
    selectPart(id);
    root.querySelector('[data-part="'+id+'"]').focus();
  },'subsystem.adcs');
  function switchTab(composition){
    get('partsPanel').hidden=!composition;get('pointingPanel').hidden=composition;
    root.querySelector('.presets').hidden=composition;
    for(const tab of [get('partsTab'),get('pointingTab')]){
      const active=(tab===get('partsTab'))===composition;
      tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;
    }
    if(composition)loadComposition();else drawDial();
  }
  if(params.get('view')==='parts')switchTab(true);
  for(const tab of [get('partsTab'),get('pointingTab')]){
    tab.onclick=()=>switchTab(tab===get('partsTab'));
    tab.onkeydown=e=>{
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
      e.preventDefault();
      const target=e.key==='Home'?get('pointingTab'):e.key==='End'?get('partsTab'):tab===get('partsTab')?get('pointingTab'):get('partsTab');
      target.click();target.focus();
    };
  }
}
if(document.getElementById('pointingPanel'))mountAttitudeStudio(document);
