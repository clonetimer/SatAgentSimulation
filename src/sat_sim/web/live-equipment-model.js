import * as THREE from './vendor/globe/three.module.js';

export function mountLiveEquipmentModel(host, objectId, signal) {
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x0d2030);
  const camera = new THREE.PerspectiveCamera(34, 1, 0.1, 30);
  camera.position.set(4.6, 3.4, 5.6);
  camera.lookAt(0, 0, 0);
  const renderer = new THREE.WebGLRenderer({antialias:true, alpha:false});
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.12;
  renderer.domElement.className = 'live-equipment-model-canvas';
  renderer.domElement.setAttribute('aria-label', objectId === 'component.imu'
    ? '三维惯性测量单元设备模型及实时角速度、加速度测量方向'
    : '三维反作用轮组件模型及由原生遥测驱动的飞轮转子');
  host.append(renderer.domElement);

  scene.add(new THREE.HemisphereLight(0xc8e5ff,0x243344,2.1));
  const key = new THREE.DirectionalLight(0xffffff,3.1); key.position.set(4,6,5); scene.add(key);
  const rim = new THREE.DirectionalLight(0x63bce9,1.8); rim.position.set(-5,2,-4); scene.add(rim);
  const fill = new THREE.DirectionalLight(0xffc77a,0.75); fill.position.set(1,-4,3); scene.add(fill);

  const material=(color,metalness=.55,roughness=.32,emissive=0x000000)=>
    new THREE.MeshStandardMaterial({color,metalness,roughness,emissive,emissiveIntensity:.35});
  const aluminum=material(0x9aabb8,.78,.28), dark=material(0x263b4b,.7,.32);
  const gold=material(0xc99a4e,.72,.26), pcb=material(0x176b59,.35,.42);
  const chip=material(0x273a50,.45,.3), ceramic=material(0xd5e0e5,.22,.25);
  const cyan=material(0x55c8df,.28,.22,0x073b4c);
  const root=new THREE.Group(); scene.add(root);
  const mesh=(geometry,mat,parent=root,pos=[0,0,0],rot=[0,0,0])=>{
    const obj=new THREE.Mesh(geometry,mat);obj.position.set(...pos);obj.rotation.set(...rot);parent.add(obj);return obj;
  };
  const line=(a,b,color=0x8dbbd1)=>{
    const g=new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(...a),new THREE.Vector3(...b)]);
    const m=new THREE.Line(g,new THREE.LineBasicMaterial({color}));root.add(m);return m;
  };
  const labels=[];
  const label=(name,pos,color)=>{
    const el=document.createElement('span');el.className='live-equipment-label';
    el.textContent=name;el.style.color=color;el.style.left=pos[0]+'%';el.style.top=pos[1]+'%';
    host.append(el);labels.push(el);return el;
  };
  const readout=document.createElement('div');readout.className='live-equipment-readout';host.append(readout);
  let rotor=null, lastTime=null, lastSpeed=null, lastSequence=null, gyroArrows=[],accelArrows=[];
  if(objectId==='component.reaction_wheel'){
    // A physical reaction-wheel assembly: mounting feet, motor can, stator,
    // bearing stack, shaft, flywheel disk, machined rim and six rotor spokes.
    const base=mesh(new THREE.BoxGeometry(3.0,.18,2.25),dark,root,[0,-.92,0]);
    for(const x of [-1.18,1.18])for(const z of [-.82,.82]){
      mesh(new THREE.CylinderGeometry(.16,.16,.2,20),gold,root,[x,-.78,z]);
      mesh(new THREE.CylinderGeometry(.07,.07,.04,16),dark,root,[x,-.66,z]);
    }
    mesh(new THREE.BoxGeometry(2.5,.22,1.8),aluminum,root,[0,-.69,0]);
    const motor=new THREE.Group();motor.position.set(0,.05,0);root.add(motor);
    mesh(new THREE.CylinderGeometry(.9,.9,.72,48),aluminum,motor,[0,0,0]);
    mesh(new THREE.CylinderGeometry(.76,.76,.76,48),dark,motor,[0,.02,0]);
    mesh(new THREE.TorusGeometry(.83,.055,10,48),gold,motor,[0,.38,0]);
    mesh(new THREE.CylinderGeometry(.68,.68,.12,48),gold,motor,[0,.39,0]);
    rotor=new THREE.Group();rotor.position.y=.48;motor.add(rotor);
    mesh(new THREE.CylinderGeometry(.57,.57,.13,48),dark,rotor);
    mesh(new THREE.TorusGeometry(.52,.055,10,48),aluminum,rotor,[0,.08,0]);
    for(let i=0;i<8;i++){
      const angle=i*Math.PI/4;
      const spoke=mesh(new THREE.BoxGeometry(.12,.055,.92),gold,rotor,[Math.sin(angle)*.03,.09,Math.cos(angle)*.03],[0,angle,0]);
      spoke.position.x=Math.sin(angle)*.0;spoke.position.z=Math.cos(angle)*.0;
    }
    mesh(new THREE.CylinderGeometry(.19,.19,.34,24),ceramic,motor,[0,.52,0]);
    mesh(new THREE.CylinderGeometry(.11,.11,.44,20),gold,motor,[0,.55,0]);
    for(let i=0;i<8;i++){
      const a=i*Math.PI/4;
      mesh(new THREE.CylinderGeometry(.035,.035,.045,10),ceramic,motor,[Math.sin(a)*.72,.44,Math.cos(a)*.72]);
    }
    for(const z of [-.55,.55])mesh(new THREE.BoxGeometry(.34,.46,.22),dark,root,[0,-.38,z]);
    label('飞轮转子',[68,28],'#f4cf83');
    label('电机 / 轴承组件',[8,72],'#a9d9ed');
    readout.innerHTML='<strong>反作用轮原生遥测</strong><span data-speed>等待 GOOD 遥测</span><span data-angle>相对转角 —</span>';
  }else{
    // An IMU package with machined enclosure, PCB, MEMS sensor dies,
    // connector pins, mounting points and body-frame measurement vectors.
    mesh(new THREE.BoxGeometry(2.65,.38,2.0),dark,root,[0,-.28,0]);
    mesh(new THREE.BoxGeometry(2.42,.22,1.78),aluminum,root,[0,-.02,0]);
    mesh(new THREE.BoxGeometry(2.18,.08,1.55),pcb,root,[0,.13,0]);
    for(let x=-1;x<=1;x+=2)for(let z of [-.72,.72]){
      mesh(new THREE.CylinderGeometry(.13,.13,.13,20),gold,root,[x,.12,z]);
      mesh(new THREE.CylinderGeometry(.055,.055,.15,16),dark,root,[x,.18,z]);
    }
    for(const [x,z] of [[-.55,-.35],[.48,-.35],[-.55,.36],[.48,.36]]){
      mesh(new THREE.BoxGeometry(.62,.18,.48),chip,root,[x,.27,z]);
      mesh(new THREE.BoxGeometry(.34,.05,.25),ceramic,root,[x,.38,z]);
      for(let i=0;i<4;i++)mesh(new THREE.BoxGeometry(.055,.035,.08),gold,root,[x-.22+i*.15,.18,z+.27]);
    }
    mesh(new THREE.BoxGeometry(.38,.24,.9),dark,root,[1.18,.22,0]);
    for(let i=0;i<6;i++)mesh(new THREE.BoxGeometry(.06,.16,.08),gold,root,[1.42,.22,-.32+i*.13]);
    const axes=[['X',[1,0,0],0xff9d7a],['Y',[0,1,0],0x93ddba],['Z',[0,0,1],0x8dbdf7]];
    for(const [name,dir,color] of axes){
      const gyroArrow=new THREE.ArrowHelper(new THREE.Vector3(...dir),new THREE.Vector3(0,.58,0),.35,color,.13,.07);
      const accelArrow=new THREE.ArrowHelper(new THREE.Vector3(...dir),new THREE.Vector3(0,.36,0),.35,color,.10,.055);
      root.add(gyroArrow,accelArrow);
      gyroArrows.push({arrow:gyroArrow,dir,color});
      accelArrows.push({arrow:accelArrow,dir,color});
      label(name+' 轴',[68,25+axes.findIndex(a=>a[0]===name)*10],'#'+color.toString(16).padStart(6,'0'));
    }
    readout.innerHTML='<strong>IMU 原生测量</strong><span data-gyro>角速度：等待 GOOD 遥测</span><span data-accel>加速度：等待 GOOD 遥测</span>';
  }
  function resize(){
    const width=Math.max(1,host.clientWidth),height=Math.max(1,host.clientHeight);
    renderer.setSize(width,height,false);camera.aspect=width/height;camera.updateProjectionMatrix();
    renderer.render(scene,camera);
  }
  const observer=new ResizeObserver(resize);observer.observe(host);resize();
  function update(frame){
    if(signal.aborted||!frame)return;
    const values=frame.values??{};
    if(objectId==='component.reaction_wheel'){
      const speed=values['adcs.reaction_wheel.speed_rad_s_0']??frame.v?.[0];
      if(Number.isFinite(speed)){
        const continuous=lastSequence!==null&&Number.isSafeInteger(frame.sequence)
          &&frame.sequence===lastSequence+1&&lastTime!==null&&frame.t>lastTime;
        if(continuous&&Number.isFinite(lastSpeed)){
          rotor.rotation.y+=speed*(frame.t-lastTime);
        }
        lastTime=frame.t;lastSpeed=speed;lastSequence=frame.sequence;
        readout.querySelector('[data-speed]').textContent='实测轮速 '+speed.toFixed(3)+' rad/s';
        readout.querySelector('[data-angle]').textContent='仿真积分转角 '+rotor.rotation.y.toFixed(3)+' rad';
      }
    }else{
      const gyro=['x','y','z'].map(axis=>values['adcs.imu.gyro_'+axis+'_rad_s']);
      const accel=['x','y','z'].map(axis=>values['adcs.imu.accel_'+axis+'_m_s2']);
      const updateAxisArrows=(items,components,gain)=>{
        items.forEach(({arrow,dir},i)=>{
          const value=components[i];
          if(!Number.isFinite(value)){arrow.visible=false;return}
          arrow.visible=true;
          const sign=value<0?-1:1;
          arrow.setDirection(new THREE.Vector3(...dir).multiplyScalar(sign));
          arrow.setLength(.22+Math.min(1.05,Math.abs(value)*gain),.12,.065);
        });
      };
      if(gyro.every(Number.isFinite)){
        readout.querySelector('[data-gyro]').textContent='角速度 XYZ：'+gyro.map(v=>v.toFixed(4)).join(' / ')+' rad/s';
        updateAxisArrows(gyroArrows,gyro,.35);
      }
      if(accel.every(Number.isFinite)){
        readout.querySelector('[data-accel]').textContent='加速度 XYZ：'+accel.map(v=>v.toFixed(4)).join(' / ')+' m/s²';
        updateAxisArrows(accelArrows,accel,.12);
      }
    }
    renderer.render(scene,camera);
  }
  const dispose=()=>{
    observer.disconnect();
    scene.traverse(object=>{
      object.geometry?.dispose?.();
      if(Array.isArray(object.material))object.material.forEach(material=>material.dispose());
      else object.material?.dispose?.();
    });
    renderer.dispose();renderer.domElement.remove();readout.remove();labels.forEach(x=>x.remove());
  };
  signal.addEventListener('abort',dispose,{once:true});
  return {update,dispose};
}
