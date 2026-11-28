'use strict';
let sceneTreeRequest;
window.loadStudioModelTree = function() {
  if(!sceneTreeRequest)sceneTreeRequest=fetch('/workbench/scene/catalog').then(async res=>{
    if(!res.ok)throw new Error(String(res.status));
    const data=await res.json();
    window.studioObjects=data.catalog.objects;
    const root=data.tree.tree;
    if(!Array.isArray(root?.children))throw new Error('模型目录不可用');
    return root;
  }).catch(error=>{sceneTreeRequest=null;throw error});
  return sceneTreeRequest;
};
const attitudePortraits = ['imu','star_tracker','sun_sensor','magnetometer','reaction_wheel','mtb','cmg','controller'];
const spacecraftPortraits = [
  'fuel_tank','thruster','battery','pdu',
  'solar_panel','heater','radiator','payload',
  'payload_sensor','antenna','onboard_storage','transmitter'
];
// Shared by the whole-spacecraft inspector and both composition directories.
window.createEquipmentPortrait = function(key) {
  const attitude = attitudePortraits.includes(key);
  const index = (attitude ? attitudePortraits : spacecraftPortraits).indexOf(key);
  if (index < 0) return null;
  const image = document.createElement('i');
  image.className = 'comp-thumb' + (attitude ? '' : ' spacecraft-thumb');
  image.dataset.equipment = key;
  image.style.backgroundPosition = (index % 4 * 100 / 3) + '% ' +
    (Math.floor(index / 4) * (attitude ? 100 : 50)) + '%';
  image.setAttribute('aria-hidden','true');
  return image;
};
window.createCompositionView = function(host, openDemo, subsystemId) {
  const demos = {imu:'sensor',reaction_wheel:'wheel'};
  let root, pending, requestedSystem, requestedItem;
  function node(tag, text, cls) {
    const n=document.createElement(tag);
    if(text)n.textContent=text;
    if(cls)n.className=cls;
    return n;
  }
  function button(label, action) {
    const b=node('button',label);b.type='button';b.onclick=action;return b;
  }
  function render() {
    const systems=root.children.filter(n=>n.kind==='subsystem' && (!subsystemId || n.object_id===subsystemId));
    const tree=node('div',null,'comp-tree'), body=node('div',null,'comp-body');
    tree.append(node('strong','整星数字样机'));
    host.classList.toggle('comp-scoped',Boolean(subsystemId));
    host.replaceChildren(...(subsystemId?[body]:[tree,body]));
    function selectSystem(system) {
      for(const b of tree.querySelectorAll('button')) b.setAttribute('aria-pressed',String(b.dataset.id===system.object_id));
      const title=node('h3',system.name_zh);
      const caption=node('small','部件结构示意 · 装机型号与数量以任务配置为准');
      const grid=node('div',null,'comp-grid'), detail=node('div',null,'comp-detail');
      body.replaceChildren(...(subsystemId?[]:[title]),caption,grid,detail);
      const equipment=system.children.filter(c=>c.kind==='equipment');
      function selectItem(item, key, controller=false) {
        for(const b of grid.querySelectorAll('button'))b.setAttribute('aria-pressed',String(b.dataset.id===key));
        const name=controller?'姿态控制器':item.name_zh;
        detail.replaceChildren(node('strong',name));
        if(controller)detail.append(node('span','控制功能 · 根据指向偏差和测量角速度计算力矩指令。'));
        const groups=(item?.children || []).filter(g=>g.kind==='parameter_group' || g.kind==='observable_group');
        for(const group of groups){
          const box=node('details'), list=node('ul');
          box.append(node('summary',group.name_zh));
          for(const field of group.children) {
            list.append(node('li',field.display_name_zh+(field.unit && !['none','mixed'].includes(field.unit)?'（'+field.unit+'）':'')));
          }
          box.append(list);detail.append(box);
        }
        if(!groups.length && !controller)detail.append(node('span','目录已登记，暂无已审核参数或输出参量。'));
        const target=controller?'controller':demos[key];
        if(item){
          const link=node('a','打开单机详情','studio-link');
          const hash='#model/'+system.object_id.split('.').pop()+'/'+(key==='reaction_wheel'?'wheel':key);
          link.href=location.pathname.endsWith('workbench-v2.html')?hash:'workbench-v2.html'+hash;
          link.onclick=()=>host.closest('dialog')?.close();
          detail.append(link);
        }
        if(target)detail.append(button('查看'+name+'演示',()=>openDemo(target)));
      }
      function tile(item, key, container, controller=false) {
        const b=button('',()=>selectItem(item,key,controller));
        b.dataset.id=key;b.setAttribute('aria-pressed','false');
        const img=window.createEquipmentPortrait(key);
        if(img)b.append(img);
        b.append(node('span',controller?'姿态控制器':item.name_zh));
        container.append(b);
      }
      const ordered=[...equipment].sort((a,b)=>{
        const rank=n=>{const i=attitudePortraits.indexOf(n.object_id.split('.').pop());return i<0?attitudePortraits.length:i};
        return rank(a)-rank(b);
      });
      function equipmentTile(item,container) {
        const key=item.object_id.split('.').pop();
        tile(item,key,container);
      }
      if(system.object_id==='subsystem.adcs'){
        const sensors=new Set(['imu','star_tracker','sun_sensor','magnetometer']);
        const actuators=new Set(['reaction_wheel','mtb','cmg']);
        function section(title,cls){
          const box=node('div',null,'comp-family '+cls);
          box.setAttribute('role','group');box.setAttribute('aria-label',title);
          box.append(node('h4',title));grid.append(box);
          return box;
        }
        const group=(title,items,cls)=>{
          if(!items.length)return;
          const box=section(title,cls);
          items.forEach(item=>equipmentTile(item,box));
        };
        const key=item=>item.object_id.split('.').pop();
        group('姿态测量',ordered.filter(item=>sensors.has(key(item))),'sensors');
        group('姿态执行',ordered.filter(item=>actuators.has(key(item))),'actuators');
        tile(null,'controller',section('控制功能','control'),true);
        group('其他设备',ordered.filter(item=>!sensors.has(key(item)) && !actuators.has(key(item))),'other');
      }else{ordered.forEach(item=>equipmentTile(item,grid))}
      const selected=ordered.find(item=>item.object_id===requestedItem) || ordered[0];
      if(selected)selectItem(selected,selected.object_id.split('.').pop());
      else if(!grid.childElementCount)detail.textContent='当前目录尚未列出该分系统的设备。';
    }
    for(const system of systems){
      const b=button(system.name_zh,()=>selectSystem(system));
      b.dataset.id=system.object_id;tree.append(b);
    }
    if(!systems.length)throw new Error('missing subsystems');
    selectSystem(systems.find(s=>s.object_id===(requestedSystem || 'subsystem.adcs')) || systems[0]);
  }
  async function open(systemId,itemId) {
    if(typeof systemId==='string'){requestedSystem=systemId;requestedItem=itemId}
    if(root){if(typeof systemId==='string')render();return}
    if(pending)return;
    pending=true;
    host.textContent='读取整星部件目录…';
    try {
      root=await window.loadStudioModelTree();
      render();
    } catch {
      root=null;
      host.replaceChildren(node('span','部件目录暂时无法读取。'),button('重新读取',open));
    } finally {pending=false}
  }
  return open;
};
