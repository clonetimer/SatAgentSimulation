'use strict';
function mountWheelStudio(root) {
  const el=id=>root.getElementById(id), names=['转子','电机','机座'];
  let selected=0, assembled=false;
  function read(id){return el(id).valueAsNumber}
  function render(){
   el('art').classList.toggle('assembled',assembled);
   el('assemble').setAttribute('aria-pressed',assembled);el('explode').setAttribute('aria-pressed',!assembled);
   const coords=assembled?[[60,50],[48,38],[72,78]]:[[65,22],[63,50],[66,78]];
   for(const b of root.querySelectorAll('[data-part]')){const i=Number(b.dataset.part);b.setAttribute('aria-pressed',selected===i);b.style.left=coords[i][0]+'%';b.style.top=coords[i][1]+'%'}
   el('name').textContent=names[selected];['rotor','motor','mount'].forEach((id,i)=>el(id).hidden=i!==selected);el('metric').hidden=selected===2;
   if(selected===2)return;
   const rotor=selected===0;const val=rotor?read('inertia')*read('speed'):Math.abs(read('command'));const max=rotor?1000*read('inertia'):read('limit');
   const valid=Number.isFinite(val)&&Number.isFinite(max)&&(rotor?read('inertia')>=0.000001:max>=0);
   el('metricName').textContent=rotor?'初始角动量':'指令力矩幅值';
   el('value').textContent=valid?Number(val.toPrecision(5))+(rotor?' N·m·s':' N·m'):'请检查输入';
   el('bar').style.width=(valid&&max>0?Math.min(100,Math.abs(val)/max*100):0)+'%';
   el('low').textContent='0';el('high').textContent=rotor?'轮速上限 1000 rad/s':(valid&&val>max?'超出力矩上限':'力矩上限')+(valid?' '+max+' N·m':'');
  }
  root.querySelectorAll('[data-part]').forEach(b=>b.onclick=()=>{selected=Number(b.dataset.part);render()});el('explode').onclick=()=>{assembled=false;render()};el('assemble').onclick=()=>{assembled=true;render()};root.querySelectorAll('input').forEach(i=>i.oninput=render);render();
}
if(document.getElementById('explode'))mountWheelStudio(document);
