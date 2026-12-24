import * as T from './vendor/globe/three.module.js';
import {GLTFLoader} from './vendor/globe/loaders/GLTFLoader.js';
import {bindLiveCameraInput} from './live-camera-input.js';

const vector=([x,y,z])=>new T.Vector3(x,z,-y);
const colors=['#83e5cf','#ffc87b','#bfabff'];
const clamp=T.MathUtils.clamp;
const roles=['chief','deputy','third'];
const linear=(a,b,t)=>a.clone().lerp(b,t);

export function createScene(host,fail){
 const renderer=new T.WebGLRenderer({alpha:true,antialias:true});
 const canvas=renderer.domElement;
 canvas.tabIndex=0;
 canvas.setAttribute('aria-label','三维编队，拖动旋转，滚轮或双指缩放，Home 复位');
 host.append(canvas);
 renderer.setPixelRatio(Math.min(2,devicePixelRatio));
 const scene=new T.Scene(), camera=new T.PerspectiveCamera(38,1,.001,100);
 const sun=new T.DirectionalLight(0xfff2dc,2.4);
 scene.add(new T.HemisphereLight(0xe7f5ff,0xa1b8e2,1.8),sun);
 const globe=new T.Mesh(new T.SphereGeometry(1,128,80),new T.MeshBasicMaterial({color:0x1c4160}));
 scene.add(globe);
 let frames,points,earthRadius,formationRadius,orbitNormal,orbitRadial,view='pair',index=0,yaw=0,pitch=0,zoom=1;
 const stars=[];
 for(let n=1;n<=2000;n++){
   const y=1-2*n/2001,a=n*2.399963,r=Math.sqrt(1-y*y);
   stars.push(new T.Vector3(r*Math.cos(a),y,r*Math.sin(a)));
 }
 const sky=new T.Points(new T.BufferGeometry().setFromPoints(stars),
   new T.PointsMaterial({size:1.5,sizeAttenuation:false,transparent:true,opacity:.68,color:0xbcd9ff}));
 scene.add(sky);
 function label(text,color){
   const el=document.createElement('span');
   el.className='tag'; el.style.color=color;el.textContent=text;
   host.append(el);return el;
 }
 function line(color,opacity=1){
   const obj=new T.Line(new T.BufferGeometry(),new T.LineBasicMaterial({color,transparent:true,opacity}));
   obj.frustumCulled=false;scene.add(obj);return obj;
 }
 function replace(obj,vertices){
   obj.geometry.dispose();
   obj.geometry=new T.BufferGeometry().setFromPoints(vertices);
 }
 let layout;
 const outline=line('#83e5cf',.68);
 const chord=line('#ffffff',.8);
 chord.name='separation';
 let modelTemplate,labels,selection;
 function makeShip(role,i){
   colors[i]??=`hsl(${(i*137)%360} 80% 75%)`;
   const group=new T.Group();
   const dot=new T.Mesh(new T.SphereGeometry(1,20,12),new T.MeshBasicMaterial({color:colors[i]}));
   group.name=role;dot.name=role+'-marker';
   scene.add(group,dot);
   if(modelTemplate)group.add(modelTemplate.clone());
   return {role,group,dot,tag:label(i?'从星':'主星',colors[i]),path:line(colors[i],.27),trail:line(colors[i])};
 }
 const ships=roles.map(makeShip);
 const axes=['R','T','N'].map((name,i)=>{
   const color=['#ffad92','#83e5cf','#94baff'][i];
   return {axis:line(color,.72),tag:label(name,color),dir:vector([+(i===0),+(i===1),+(i===2)])};
 });
 const grid=new T.GridHelper(2,12,0x385a7d,0x263c57);
 grid.material.transparent=true;grid.material.opacity=.6;scene.add(grid);
 const map=new T.TextureLoader().load('./vendor/globe/textures/earth-blue-marble.jpg',()=>{
   map.colorSpace=T.SRGBColorSpace;globe.material.map=map;
   globe.material.color.set(0xb4cde3);globe.material.needsUpdate=true;draw();
 });
 new GLTFLoader().load('./spacecraft-display.glb',({scene:model})=>{
   const bounds=new T.Box3().setFromObject(model);
   model.position.sub(bounds.getCenter(new T.Vector3()));
   const normalized=new T.Group();
   normalized.add(model);
   normalized.scale.setScalar(1/bounds.getSize(new T.Vector3()).length());
   modelTemplate=normalized;
   ships.forEach(s=>s.group.add(normalized.clone()));
   draw();
 },undefined,()=>fail('整星模型加载失败，已用标记显示卫星位置。'));

 function place(el,p,dy=0,dx=0){
   const v=p.clone().project(camera);
   const x=(1+v.x)*host.clientWidth/2+dx,y=(1-v.y)*host.clientHeight/2+dy;
   el.hidden=v.z>1||v.z< -1||x<0||y<0||x>host.clientWidth||y>host.clientHeight;
   el.style.left=clamp(x,26,host.clientWidth-26)+'px';
   const top=y<42&&x<host.clientWidth*.75?46:16;
   el.style.top=clamp(y,top,host.clientHeight-(x>host.clientWidth-176?60:16))+'px';
 }
 function prepare(){
   if(!frames)return;
   const local=view==='chief';
   const active=ships.filter(s=>frames[0][s.role]);
   for(const s of ships){
     if(!frames[0][s.role]){
       s.group.visible=s.dot.visible=s.path.visible=s.trail.visible=false;
       s.tag.hidden=true;
     }
   }
   points=active.map((s,i)=>frames.map(f=>local?(i?vector(f.relative.edges?.["chief-"+s.role]?.r_rtn_m??f.relative.r_rtn_m):new T.Vector3()):vector(f[s.role].r_n_m)));
   active.forEach((s,i)=>{
     s.path.name=s.role+'-path';s.trail.name=s.role+'-trail';
     replace(s.path,points[i]);
     s.trail.geometry.dispose();
     s.trail.geometry=new T.BufferGeometry().setFromPoints(points[i]);
   });
   reset();
 }
 function draw(){
   if(!frames||!host.clientWidth||!host.clientHeight)return;
   const f=frames[index],global=view==='earth',local=view==='chief';
   const locations=points.map(p=>p[index]),[a,b]=locations,triple=locations.length===3;
   const center=global||local?new T.Vector3():locations.reduce((v,x)=>v.add(x),new T.Vector3()).divideScalar(locations.length);
   const r=vector(f.chief.r_n_m).normalize();
   const n=r.clone().cross(vector(f.chief.v_n_m_s)).normalize(),t=n.clone().cross(r);
   const aspect=host.clientWidth/host.clientHeight;
   // Fix the local scale over the run so drift remains visible while scrubbing.
   const extent=global?Math.max(...locations.map(x=>x.length())):formationRadius;
   const span=global?extent*1.17:labels?extent*(local?1.25:1.6):local?extent*1.26:triple?extent*.86:extent*(aspect>1.45?.56:.75);
   const distance=span/Math.sin(T.MathUtils.degToRad(19))*zoom/Math.min(1,aspect);
   const forward=local?vector(['triangle','diamond','ring'].includes(layout)?[.87,.06,-.5]:layout?[.9,-.42,.22]:[.84,.26,.46]):global&&labels?orbitNormal.clone().addScaledVector(orbitRadial,.55):global?orbitNormal.clone().addScaledVector(orbitRadial,.05):
     triple?r.clone().addScaledVector(n,.26):n.clone().addScaledVector(r,.43).addScaledVector(t,.18);
   forward.normalize();
   const up=local?vector([0,0,1]):global?orbitNormal.clone().cross(orbitRadial):triple?n.clone():r.clone().addScaledVector(t,.19);
   const side=up.clone().cross(forward).normalize();
   up.copy(forward).cross(side).normalize();
   forward.applyAxisAngle(up,yaw);
   const right=up.clone().cross(forward).normalize();
   forward.applyAxisAngle(right,pitch);
   camera.position.copy(forward).multiplyScalar(distance);
   camera.up.copy(up);camera.lookAt(0,0,0);
   camera.aspect=aspect;camera.near=distance*.003;
   camera.far=Math.max(distance*12,local?0:center.length()+earthRadius+distance);
   camera.updateProjectionMatrix();camera.updateMatrixWorld();
   sky.position.copy(camera.position);sky.scale.setScalar(camera.far*.95);
   sun.position.copy(forward).addScaledVector(up,1.1);
   globe.visible=!local;globe.scale.setScalar(earthRadius);
   globe.position.copy(center).negate();
   globe.rotation.y=7.292115e-5*f.time_ns/1e9;
   grid.visible=local;grid.scale.setScalar(extent*1.2);
   axes.forEach(({axis,tag,dir})=>{
     axis.visible=local;tag.hidden=!local;
     if(!local)return;
     const tip=dir.clone().multiplyScalar(extent*1.08);
     if(!axis.geometry.attributes.position)replace(axis,[dir.clone().negate(),dir]);
     axis.scale.setScalar(extent*1.08);
     place(tag,tip);
   });
   const ends=locations.map(p=>p.clone().sub(center));
   outline.visible=!!layout&&layout!=='walker'&&!global;
   if(outline.visible){
     const current=f.relative.switch&&f.time_ns/1e9>=f.relative.switch.start_s?f.relative.switch.kind:(f.relative.switch?.source||layout);
     const shape=['triangle','diamond','ring'].includes(current)?[...ends,ends[0]]:ends;
     if(outline.geometry.attributes.position?.count!==shape.length)replace(outline,shape);
     const attr=outline.geometry.attributes.position;
     shape.forEach((v,i)=>attr.setXYZ(i,v.x,v.y,v.z));
     attr.needsUpdate=true;
   }
   const vertices=selection?selection.map(i=>ends[i]):triple?[...ends,ends[0]]:ends;
   if(chord.geometry.attributes.position?.count!==vertices.length)replace(chord,vertices);
   const attr=chord.geometry.attributes.position;
   vertices.forEach((p,i)=>attr.setXYZ(i,p.x,p.y,p.z));
   attr.needsUpdate=true;
   const pairPixels=ends.map(p=>p.clone().project(camera));
   const close=Math.abs(pairPixels[0].x-pairPixels[1].x)*host.clientWidth<160&&
     Math.abs(pairPixels[0].y-pairPixels[1].y)*host.clientHeight<135;
   const basis=new T.Matrix4().makeBasis(r,n,t.clone().negate());
   const inertialToRTN=new T.Quaternion().setFromRotationMatrix(basis).invert();
   ships.forEach(({role,group,dot,tag,path,trail},i)=>{
     if(!ends[i])return;
     const pos=ends[i];
     path.visible=global||local&&i>0;
     trail.material.opacity=!labels||selection.includes(i)?1:.48;
     trail.visible=!local||i>0;
     path.position.copy(center).negate();trail.position.copy(path.position);
     trail.geometry.setDrawRange(0,index+1);
     const ps=f[role].power;
     tag.textContent=labels?.[i]??(i?triple?'从星 '+i:'从星':'主星')+(ps?(ps.shadow?' · 地影':' · 日照')+(ps.protected?' · 低电保护':''):'');
     const [x,y,z]=f[role].sigma_bn,s=x*x+y*y+z*z;
     group.quaternion.set(2*x,2*z,-2*y,1-s).normalize();
     if(local)group.quaternion.premultiply(inertialToRTN);
     group.position.copy(pos);dot.position.copy(pos);
     group.visible=!global&&group.children.length>0;
     const modelSize=labels?extent*.25/Math.sqrt(ends.length):triple?extent*.19:local?extent*.34:Math.min(extent*.33,f.relative.range_m*.58);
     group.scale.setScalar(modelSize);
     if(f.relative.range_m===0)group.visible=false;
     // Keep a visible point at conjunction, even when the model is sub-pixel.
     if(modelSize<distance*.012)group.visible=false;
     dot.visible=!group.visible;
     dot.scale.setScalar(distance*(i ? .006 : .010));
     dot.material.depthTest=!global;
     dot.renderOrder=i+1;
     const modelPixels=modelSize*host.clientHeight/(2*distance*Math.tan(19*Math.PI/180));
     place(tag,pos,(close&&i===1?1:-1)*(global?24:clamp(modelPixels*.5+12,26,120)),close?(i===2?56:i?18:-18):0);
     if(labels && selection.includes(i))tag.style.fontWeight='bold';
     else tag.style.fontWeight='';
     if(labels && !selection.includes(i) && (ends.length>10 || pairPixels.slice(0,i).some(p=>Math.abs(p.x-pairPixels[i].x)*host.clientWidth<170 && Math.abs(p.y-pairPixels[i].y)*host.clientHeight<65)))tag.hidden=true;
     if(!local){
       const ray=pos.clone().sub(camera.position);
       const nearest=linear(camera.position,pos,clamp(globe.position.clone().sub(camera.position).dot(ray)/ray.lengthSq(),0,1));
       if(nearest.distanceTo(globe.position)<earthRadius){tag.hidden=true;dot.visible=false}
     }
   });
   renderer.render(scene,camera);
   canvas.dataset.seq=String(f.seq);
   canvas.dataset.members=String(locations.length);
   canvas.dataset.view=view;
 }
 function reset(){yaw=pitch=0;zoom=1;draw()}
 function scale(factor){zoom=clamp(zoom*factor,.45,3);draw()}
 bindLiveCameraInput(canvas,{rotate:(dx,dy)=>{
   yaw-=dx*.008;pitch=clamp(pitch+dy*.008,-1.48,1.48);draw();
 },zoom:scale,reset,onUnavailable:()=>fail('三维显示已中断，请刷新页面。')});
 new ResizeObserver(()=>{renderer.setSize(host.clientWidth,host.clientHeight,false);draw()}).observe(host);
 return {reset,scale,selectPair(a,b){selection=[a,b];draw()},load(rows,radius,members=roles,names=null,kind=null){
     layout=kind;
     labels=names;selection=names?[0,1]:null;
     while(ships.length<members.length)ships.push(makeShip(members[ships.length],ships.length));
     ships.forEach((s,i)=>{s.role=members[i];s.group.name=s.role??''});
     frames=rows;earthRadius=radius;index=0;
     formationRadius=rows.reduce((max,f)=>Math.max(max,...(f.relative.edges?Object.values(f.relative.edges).map(e=>e.range_m):[f.relative.range_m])),1);
     orbitRadial=vector(rows[0].chief.r_n_m).normalize();
     orbitNormal=orbitRadial.clone().cross(vector(rows[0].chief.v_n_m_s)).normalize();
     prepare()},
   view(name){view=name;prepare()},seek(i){index=i;draw()}};
}
