import * as THREE from 'three';

// Pure, independently testable simulation-clock contract. Wall-clock frames
// must never advance physical motion or bridge a telemetry discontinuity.
function simulationFrameDelta(previous, incoming) {
  if (!incoming || incoming.quality !== 'GOOD'
      || !Number.isFinite(incoming.sim_time_s)
      || !Number.isSafeInteger(incoming.sequence) || incoming.sequence < 0
      || typeof incoming.session_id !== 'string' || !incoming.session_id
      || typeof incoming.stream !== 'string' || !incoming.stream) {
    return {delta:0, next:null};
  }
  const next={sourceKey:incoming.session_id+'|'+incoming.stream,
    sequence:incoming.sequence,time:incoming.sim_time_s};
  // Late/duplicate polls must not rewind the accepted clock baseline.
  // A new session or stream starts from its own first frame.
  if (previous && previous.sourceKey===next.sourceKey
      && (incoming.sequence<=previous.sequence || incoming.sim_time_s<=previous.time)) {
    return {delta:0,next:previous};
  }
  const continuous=previous && previous.sourceKey===next.sourceKey
    && incoming.sequence===previous.sequence+1
    && !incoming.sequence_gap_before;
  return {delta:continuous ? incoming.sim_time_s-previous.time : 0, next};
}

const canvas = document.getElementById('realtimeSpacecraftCanvas');
const status = document.getElementById('realtimeSpacecraft3dStatus');
if (canvas && status) {
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x071321);
  scene.fog = new THREE.Fog(0x071321, 12, 26);
  const camera = new THREE.PerspectiveCamera(38, 1, 0.1, 80);
  camera.position.set(8.4, 6.1, 10.5);
  const renderer = new THREE.WebGLRenderer({canvas, antialias:true, alpha:false});
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.15;

  scene.add(new THREE.HemisphereLight(0xa9d8ff, 0x142235, 2.0));
  const key = new THREE.DirectionalLight(0xffffff, 3.0); key.position.set(5,8,6); scene.add(key);
  const rim = new THREE.DirectionalLight(0x4b9fff, 2.0); rim.position.set(-7,2,-5); scene.add(rim);
  const warm = new THREE.PointLight(0xffbd70, 18, 10); warm.position.set(0,1,2); scene.add(warm);

  const root = new THREE.Group(); root.name = 'Stylized spacecraft (illustrative, not CAD)'; scene.add(root);
  const mat = (color, metalness=0.35, roughness=0.42, emissive=0x000000) =>
    new THREE.MeshStandardMaterial({color,metalness,roughness,emissive,emissiveIntensity:0.55});
  const hullMat = mat(0x8da8c2,0.72,0.3);
  const goldMat = mat(0xd6a64f,0.65,0.3,0x3a2005);
  const darkMat = mat(0x1b3654,0.55,0.32);
  const blueMat = mat(0x15518b,0.45,0.3,0x071c38);
  const lensMat = new THREE.MeshPhysicalMaterial({color:0x57bce8,metalness:0.25,roughness:0.12,clearcoat:1,emissive:0x07344c});
  const whiteMat = mat(0xdce8f2,0.65,0.24);

  const addMesh = (geometry, material, parent=root, position=[0,0,0], rotation=[0,0,0]) => {
    const mesh = new THREE.Mesh(geometry,material);
    mesh.position.set(...position); mesh.rotation.set(...rotation); parent.add(mesh); return mesh;
  };
  const body = new THREE.Group(); root.add(body);
  addMesh(new THREE.BoxGeometry(2.25,1.8,2.05),hullMat,body);
  addMesh(new THREE.BoxGeometry(2.34,0.12,2.14),goldMat,body,[0,0.92,0]);
  addMesh(new THREE.BoxGeometry(2.34,0.1,2.14),darkMat,body,[0,-0.92,0]);
  // Beveled-looking corner rails and equipment bay panels.
  for (const x of [-1.04,1.04]) for (const z of [-0.94,0.94])
    addMesh(new THREE.CylinderGeometry(0.055,0.055,1.72,8),goldMat,body,[x,0,z]);
  for (let i=0;i<4;i++) addMesh(new THREE.BoxGeometry(0.36,0.035,0.46),darkMat,body,[-0.62+i*0.42,0.12,1.04]);
  const busGlow = addMesh(new THREE.BoxGeometry(0.56,0.28,0.08),mat(0x43d7bd,0.25,0.2,0x087b66),body,[0,0.02,1.08]);
  const pduModule = new THREE.Group(); pduModule.position.set(0,-0.42,1.12); body.add(pduModule);
  addMesh(new THREE.BoxGeometry(0.78,0.48,0.22),darkMat,pduModule);
  addMesh(new THREE.BoxGeometry(0.58,0.29,0.06),mat(0x246a83,0.4,0.24,0x063a4c),pduModule,[0,0,0.14]);
  for(let i=0;i<4;i++) addMesh(new THREE.SphereGeometry(0.045,8,6),mat([0x4ad9b4,0x55bff0,0xffc46b,0x72d58a][i],0.2,0.18,[0x064c39,0x073e58,0x50320a,0x16452b][i]),pduModule,[-0.2+i*0.13,0,0.19]);

  // Solar wings with individual photovoltaic cells and articulated hinges.
  const solarWings=[];
  for (const side of [-1,1]) {
    const wing = new THREE.Group(); wing.position.set(side*1.22,0.05,0); root.add(wing); solarWings.push(wing);
    addMesh(new THREE.CylinderGeometry(0.12,0.12,0.38,10),goldMat,wing,[side*0.1,0,0],[0,0,Math.PI/2]);
    const panel = new THREE.Group(); panel.position.x=side*1.95; wing.add(panel);
    addMesh(new THREE.BoxGeometry(3.55,0.10,1.75),darkMat,panel);
    addMesh(new THREE.BoxGeometry(3.42,0.035,1.62),blueMat,panel,[0,0.07,0]);
    for(let ix=0;ix<6;ix++) for(let iz=0;iz<3;iz++)
      addMesh(new THREE.BoxGeometry(0.53,0.018,0.49),mat(0x246ca9,0.42,0.28,0x061b38),panel,[-1.34+ix*0.535,0.1,-0.52+iz*0.52]);
    addMesh(new THREE.BoxGeometry(3.62,0.07,0.045),goldMat,panel,[0,0.12,-0.86]);
    addMesh(new THREE.BoxGeometry(3.62,0.07,0.045),goldMat,panel,[0,0.12,0.86]);
  }

  // Battery module, reaction wheels, payload optics, communications dish, radiator.
  const battery = new THREE.Group(); battery.position.set(0,-0.05,-0.78); body.add(battery);
  addMesh(new THREE.BoxGeometry(0.82,0.62,0.48),goldMat,battery);
  addMesh(new THREE.BoxGeometry(0.64,0.12,0.5),mat(0xffd77e,0.3,0.25,0x8a4b0b),battery,[0,0.37,0]);
  for(let n=0;n<3;n++) addMesh(new THREE.BoxGeometry(0.12,0.34,0.5),darkMat,battery,[-0.26+n*0.26,-0.02,0.02]);

  const wheelRotors=[];
  for(let i=0;i<3;i++) {
    const wheel = new THREE.Group(); wheel.position.set(-0.58+i*0.58,-0.38,0.3); body.add(wheel);
    addMesh(new THREE.CylinderGeometry(0.34,0.34,0.16,24),darkMat,wheel,[0,0,0],[Math.PI/2,0,0]);
    addMesh(new THREE.CylinderGeometry(0.19,0.19,0.19,20),goldMat,wheel,[0,0,0],[Math.PI/2,0,0]);
    addMesh(new THREE.TorusGeometry(0.29,0.025,6,24),mat(0x6dc8f5,0.5,0.2,0x0a4269),wheel,[0,0.095,0],[Math.PI/2,0,0]);
    wheelRotors.push(wheel);
  }

  const payload = new THREE.Group(); payload.position.set(0,0.05,1.12); body.add(payload);
  addMesh(new THREE.CylinderGeometry(0.48,0.56,0.72,12),whiteMat,payload,[0,0,0],[Math.PI/2,0,0]);
  addMesh(new THREE.CylinderGeometry(0.36,0.36,0.14,24),darkMat,payload,[0,0,0.39],[Math.PI/2,0,0]);
  addMesh(new THREE.CircleGeometry(0.31,32),lensMat,payload,[0,0,0.47]);
  addMesh(new THREE.TorusGeometry(0.37,0.045,8,32),goldMat,payload,[0,0,0.49]);

  const antenna = new THREE.Group(); antenna.position.set(0.78,0.72,-0.7); body.add(antenna);
  addMesh(new THREE.CylinderGeometry(0.035,0.035,0.65,8),goldMat,antenna,[0,0.28,0]);
  const dish = addMesh(new THREE.SphereGeometry(0.62,28,16,0,Math.PI*2,0,Math.PI*0.48),whiteMat,antenna,[0,0.65,0],[Math.PI,0,0]);
  dish.scale.set(1,1,0.34);
  addMesh(new THREE.CylinderGeometry(0.035,0.035,0.45,8),goldMat,antenna,[0,0.66,0.05],[Math.PI/2,0,0]);
  const radioWaveMat = new THREE.MeshBasicMaterial({color:0x48c8ef,transparent:true,opacity:0.55,side:THREE.DoubleSide});
  const waves=[];
  for(let i=0;i<3;i++){const w=addMesh(new THREE.TorusGeometry(0.48+i*0.22,0.012,4,48,Math.PI),radioWaveMat,antenna,[0,0.68+i*0.04,0.32],[Math.PI/2,0,0]);waves.push(w);}

  const radiator = new THREE.Group(); radiator.position.set(1.18,-0.42,0); body.add(radiator);
  addMesh(new THREE.BoxGeometry(0.12,1.15,1.55),darkMat,radiator);
  for(let i=0;i<7;i++) addMesh(new THREE.BoxGeometry(0.16,0.09,1.62),goldMat,radiator,[0.08,-0.52+i*0.17,0]);

  // Mechanism links are geometry, not decorative independent loops. A flow
  // particle is animated only when its matching GOOD telemetry field exists.
  const curveFor = (points) => new THREE.CatmullRomCurve3(points.map(p=>new THREE.Vector3(...p)));
  const linkSpecs = [
    ['solar','太阳翼→母线','eps','eps.solar_array_power_w',curveFor([[-3.1,0.3,0],[ -2.2,0.2,0],[0,0.2,0]]) ,0x45d9ae],
    ['adcs','母线→姿控','eps','eps.branch.adcs_power_w',curveFor([[0,-0.25,0],[0,-1.4,0.5],[-0.9,-1.8,0.7]]),0x45d9ae],
    ['payload','母线→载荷','eps','eps.branch.payload_power_w',curveFor([[0,0.15,0.8],[0,0.1,1.4],[0,0,1.9]]),0x45d9ae],
    ['comm','母线→通信','eps','eps.branch.comm_power_w',curveFor([[0.6,0.3,-0.4],[1.4,0.8,-0.6],[2.0,1.3,-0.7]]),0x45d9ae],
    ['thermal','母线→热控','eps','eps.branch.heater_power_w',curveFor([[0,-0.4,-0.5],[1.0,-0.7,-0.6],[1.2,-1.0,0]]),0xffa65a],
    ['downlink','载荷→下传','comm','comm.downlink_bps',curveFor([[0,0,1.7],[1.4,0.4,1.4],[2.2,0.9,0.4]]),0x45bfe8],
  ];
  const links = new Map();
  for(const [id,label,stream,field,curve,color] of linkSpecs) {
    const line = new THREE.Mesh(new THREE.TubeGeometry(curve,36,0.018,6,false),
      new THREE.MeshBasicMaterial({color,transparent:true,opacity:0.13}));
    root.add(line); line.userData.linkId=id;
    const particle = addMesh(new THREE.SphereGeometry(0.075,10,8),
      new THREE.MeshBasicMaterial({color,transparent:true,opacity:0.95}),root);
    particle.visible=false;
    links.set(id,{label,stream,field,curve,line,particle,color,observed:false,value:null});
  }

  // Subtle star field.
  const starPositions=[];
  for(let i=0;i<260;i++){const v=new THREE.Vector3((Math.random()-.5)*28,(Math.random()-.5)*18,(Math.random()-.5)*28);if(v.length()<8)v.setLength(8+Math.random()*8);starPositions.push(v.x,v.y,v.z);}
  const starGeometry=new THREE.BufferGeometry();starGeometry.setAttribute('position',new THREE.Float32BufferAttribute(starPositions,3));
  const stars=new THREE.Points(starGeometry,new THREE.PointsMaterial({color:0x8eb9dc,size:0.025,transparent:true,opacity:0.65}));scene.add(stars);

  let selectedDevice='battery',selectedLink=null,drag=null,dirty=true,raf=0;
  const streamClock={eps:null,adcs:null,comm:null,thermal:null};
  const flowPhase=Object.create(null);
  const snapshot={eps:null,adcs:null,comm:null,thermal:null};
  const deviceNodes={battery,solar:solarWings[0],pdu:pduModule,adcs:wheelRotors[0],payload,comm:antenna,thermal:radiator};
  Object.entries(deviceNodes).forEach(([id,node])=>{node.userData.deviceId=id;});
  const raycaster=new THREE.Raycaster(),pointer=new THREE.Vector2();
  const resize=()=>{const rect=canvas.getBoundingClientRect();if(!rect.width||!rect.height)return;renderer.setSize(rect.width,rect.height,false);camera.aspect=rect.width/rect.height;camera.updateProjectionMatrix();dirty=true;draw();};
  const observer=new ResizeObserver(resize);observer.observe(canvas);
  let theta=0.72,phi=1.02,radius=9.2;
  const look=()=>{camera.position.set(radius*Math.sin(phi)*Math.sin(theta),radius*Math.cos(phi),radius*Math.sin(phi)*Math.cos(theta));camera.lookAt(0,0,0);};
  canvas.addEventListener('pointerdown',event=>{drag={x:event.clientX,y:event.clientY,startX:event.clientX,startY:event.clientY};canvas.setPointerCapture(event.pointerId);});
  canvas.addEventListener('pointermove',event=>{if(!drag)return;theta-=(event.clientX-drag.x)*0.008;phi=THREE.MathUtils.clamp(phi+(event.clientY-drag.y)*0.008,0.12,Math.PI-0.12);drag={x:event.clientX,y:event.clientY};dirty=true;draw();});
  canvas.addEventListener('pointerup',event=>{
    if(!drag)return;
    const moved=Math.hypot(event.clientX-drag.startX,event.clientY-drag.startY);
    drag=null;
    if(moved>5)return;
    const rect=canvas.getBoundingClientRect();
    pointer.set(((event.clientX-rect.left)/rect.width)*2-1,-((event.clientY-rect.top)/rect.height)*2+1);
    raycaster.setFromCamera(pointer,camera);
    const hits=raycaster.intersectObjects(root.children,true);
    for(const hit of hits){
      let node=hit.object;
      while(node && node!==root && !node.userData.deviceId && !node.userData.linkId)node=node.parent;
      if(node?.userData.deviceId){window.dispatchEvent(new CustomEvent('satellite-device-select',{detail:{deviceId:node.userData.deviceId}}));break;}
      if(node?.userData.linkId){window.dispatchEvent(new CustomEvent('satellite-mechanism-link-select',{detail:{linkId:node.userData.linkId}}));break;}
    }
  });
  canvas.addEventListener('wheel',event=>{event.preventDefault();radius=THREE.MathUtils.clamp(radius*Math.exp(event.deltaY*0.001),5.0,17);dirty=true;draw();},{passive:false});

  function applyVisualState() {
    const selected=selectedDevice && deviceNodes[selectedDevice];
    for(const [id,node] of Object.entries(deviceNodes)) {
      const active=id===selectedDevice;
      node.traverse?.(obj=>{if(obj.isMesh && obj.material && 'emissive' in obj.material){obj.material.emissiveIntensity=active?0.95:0.45;}});
      if(node.isMesh && node.material?.emissiveIntensity!==undefined)node.material.emissiveIntensity=active?0.95:0.45;
    }
    for(const [id,link] of links) {
      link.line.material.opacity=link.observed?0.48:0.08;
      link.line.material.color.set(id===selectedLink?0xffd16a:link.color);
      link.particle.visible=link.flowActive;
      link.particle.material.color.set(id===selectedLink?0xffd16a:link.color);
      link.line.material.needsUpdate=true;
    }
  }
  function draw() { if(raf)return; raf=requestAnimationFrame(()=>{raf=0;if(!dirty&&!links.size)return;look();renderer.render(scene,camera);dirty=false;});}
  // Motion is integrated only over accepted simulation timestamps, never
  // requestAnimationFrame wall time. Paused sessions cannot keep spinning.
  function advanceFromFrame(stream, incoming) {
    const {delta:dt,next}=simulationFrameDelta(streamClock[stream],incoming);
    streamClock[stream]=next;
    if(!next)return;
    if (stream==='adcs' && dt>0) {
      wheelRotors.forEach((wheel,index)=>{
        const speed=incoming.values?.['adcs.rw.measured_speed_rad_s_'+index];
        if(Number.isFinite(speed))wheel.rotation.z+=speed*dt;
      });
    }
    if(dt>0) for(const [id,link] of links) if(link.stream===stream) {
      const value=incoming.values?.[link.field];
      if(!Number.isFinite(value) || Math.abs(value)<=1e-9)continue;
      const speed=stream==='comm'
        ? Math.min(1.8,Math.abs(value)/2e6)
        : Math.min(1.4,Math.abs(value)/80);
      flowPhase[id]=((flowPhase[id]||0)+speed*dt)%1;
      link.particle.position.copy(link.curve.getPointAt(flowPhase[id]));
    }
  }
  function update(next={}) {
    for(const key of ['eps','adcs','comm','thermal']) if(key in next) {
      const incoming=next[key];
      const previous=streamClock[key];
      const sameSource=incoming && previous
        && incoming.session_id+'|'+incoming.stream===previous.sourceKey;
      // Ignore stale/duplicate GOOD packets entirely: a rejected frame must
      // not replace the latest displayed value or reactivate a stopped link.
      if(sameSource && incoming.quality==='GOOD'
          && Number.isSafeInteger(incoming.sequence)
          && Number.isFinite(incoming.sim_time_s)
          && (incoming.sequence<=previous.sequence || incoming.sim_time_s<=previous.time)) continue;
      if(incoming!==snapshot[key])advanceFromFrame(key,incoming);
      snapshot[key]=incoming;
    }
    if('selectedDevice' in next)selectedDevice=next.selectedDevice;
    if('selectedLink' in next)selectedLink=next.selectedLink;
    for(const [id,link] of links) {
      const frameData=snapshot[link.stream],value=frameData?.values?.[link.field];
      link.value=value;link.observed=Boolean(frameData?.quality==='GOOD' && value!==null && value!==undefined
        && (typeof value!=='number'||Number.isFinite(value)) && frameData.session_id);
      link.flowActive=link.observed && typeof value==='number' && Math.abs(value)>1e-9;
    }
    applyVisualState();status.textContent=Object.values(snapshot).some(x=>x?.quality==='GOOD')?'原生遥测已驱动':'等待 GOOD 原生遥测';
    dirty=true;draw();
  }
  function selectDevice(id){if(!deviceNodes[id])return;window.dispatchEvent(new CustomEvent('satellite-device-select',{detail:{deviceId:id}}));}
  function selectLink(id){if(!links.has(id))return;window.dispatchEvent(new CustomEvent('satellite-mechanism-link-select',{detail:{linkId:id}}));}
  function stop(){for(const key of Object.keys(streamClock))streamClock[key]=null;}
  function diagnostics() {
    return {
      wheelAngles:wheelRotors.map(wheel=>wheel.rotation.z),
      flowPhases:Object.fromEntries(links.keys().map(id=>[id,flowPhase[id]||0])),
      observed:Object.fromEntries(links.entries().map(([id,link])=>[id,link.observed])),
      active:Object.fromEntries(links.entries().map(([id,link])=>[id,Boolean(link.flowActive)])),
      values:Object.fromEntries(links.entries().map(([id,link])=>[id,link.value??null])),
      streamTimes:Object.fromEntries(Object.entries(streamClock).map(([id,clock])=>[id,clock?.time??null])),
    };
  }
  window.SatRealtimeSpacecraftModel={update,selectDevice,selectLink,stop,diagnostics};
  resize();
}
