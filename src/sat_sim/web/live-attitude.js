import * as THREE from './vendor/globe/three.module.js';
import { mountPlumes } from './transfer-scene.js';
import { GLTFLoader } from './vendor/globe/loaders/GLTFLoader.js';
import { bindLiveCameraInput } from './live-camera-input.js';

export async function mountLiveAttitude(host,onUnavailable,ownerSignal,display=false){
  const asset=new URL(display?'./spacecraft-display.glb':'./satellite-inorbit-model.glb',import.meta.url);
  const {scene:model}=await new GLTFLoader().loadAsync(asset.href);
  const geometries=new Set(),materials=new Set();
  model.traverse(object=>{
    if(!object.isMesh)return;
    geometries.add(object.geometry);
    for(const material of [].concat(object.material))materials.add(material);
  });
  function disposeModel(){
    for(const geometry of geometries)geometry.dispose();
    for(const material of materials)material.dispose();
  }
  if(ownerSignal.aborted){disposeModel();return null}
  let renderer;
  try{renderer=new THREE.WebGLRenderer({antialias:true,alpha:true})}
  catch(error){disposeModel();throw error}
  renderer.setPixelRatio(Math.min(window.devicePixelRatio||1,2));
  renderer.toneMapping=THREE.ACESFilmicToneMapping;
  const canvas=renderer.domElement;
  canvas.tabIndex=0;
  canvas.setAttribute('aria-label','整星三维姿态。拖动或用方向键旋转，滚轮、双指或加减键缩放');
  host.prepend(canvas);

  const scene=new THREE.Scene();
  const camera=new THREE.PerspectiveCamera(35,1,.01,50);
  const pose=new THREE.Group();
  const bounds=new THREE.Box3().setFromObject(model);
  const extent=bounds.min.clone();extent.set(Math.max(Math.abs(bounds.min.x),Math.abs(bounds.max.x)),
    Math.max(Math.abs(bounds.min.y),Math.abs(bounds.max.y)),Math.max(Math.abs(bounds.min.z),Math.abs(bounds.max.z)));
  model.scale.setScalar(1.16/extent.length());
  pose.add(model);scene.add(pose);
  const plumes=display?mountPlumes(model):null;
  const directions=[['X',[1,0,0],0xff9d7a],['Y',[0,0,-1],0x93ddba],['Z',[0,1,0],0x8dbdf7]];
  function axisLabel(name,frame,color){
    const label=document.createElement('span');label.className='live-attitude-axis';label.textContent=name;
    const subscript=document.createElement('sub');subscript.textContent=frame;label.append(subscript);
    label.style.color='#'+color.toString(16);label.setAttribute('aria-hidden','true');host.append(label);
    return label;
  }
  const axes=(display?[]:directions).map(([name,vector,color])=>{
    const direction=new THREE.Vector3(...vector);
    const arrow=new THREE.ArrowHelper(direction,new THREE.Vector3(),1.26,color,.10,.052);
    pose.add(arrow);
    const label=axisLabel(name,'B',color);
    return {arrow,label,tip:direction.multiplyScalar(1.32)};
  });
  const inertialAxes=(display?[]:directions).map(([name,vector])=>{
    const tip=new THREE.Vector3(...vector).multiplyScalar(.95);
    const geometry=new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(),tip]);
    const arrow=new THREE.Line(geometry,new THREE.LineDashedMaterial({color:0xc3cbd7,dashSize:.06,gapSize:.035}));
    arrow.computeLineDistances();scene.add(arrow);
    return {arrow,label:axisLabel(name,'N',0xc3cbd7),tip:tip.multiplyScalar(1.07)};
  });
  const fill=new THREE.HemisphereLight(0xe0f0ff,0x9a8063,.8);
  const sun=new THREE.DirectionalLight(0xfff0da,3.0);sun.position.set(3,4,3);
  const rim=new THREE.DirectionalLight(0xaed5ff,1.0);rim.position.set(-3,.5,-2);
  const front=new THREE.DirectionalLight(0xe2edff,.9);front.position.set(-2,-1,4);
  scene.add(fill,sun,rim,front);

  const controller=new AbortController();
  const size=new THREE.Vector2(),projected=new THREE.Vector3();
  let studio;
  if(display){
    // Broad softboxes reflected in the panels, without external environment assets.
    const room=new THREE.Scene();
    room.background=new THREE.Color(0x253951);
    const box=new THREE.BoxGeometry(1,1,1);
    const light=new THREE.MeshBasicMaterial({color:new THREE.Color(3.1,3.4,4)});
    for(const [x,y,z,w,h] of [[-3,2,4,4,2],[2,3,-4,5,4],[-1,-2,-5,7,.4],[3,-1,4,.55,5]]){
      const panel=new THREE.Mesh(box,light);
      panel.position.set(x,y,z);panel.scale.set(w,h,.1);room.add(panel);
    }
    const generator=new THREE.PMREMGenerator(renderer);
    studio=generator.fromScene(room,.03);
    scene.environment=studio.texture;
    generator.dispose();box.dispose();light.dispose();
  }
  const view=display?[-.35,.44,3.62]:[.40,.35,4.75];
  let [azimuth,elevation,distance]=view,disposed=false;
  if(display){
    renderer.toneMappingExposure=1.26;
    for(const m of materials){
      if(!m.isMeshStandardMaterial)continue;
      m.metalness=Math.min(m.metalness,.55);
      m.roughness=Math.max(m.roughness,.26);
      if(m.name==='Panel'){m.color.setHex(0x193463);m.roughness=.32}
      if(m.name==='Lens'){m.color.setHex(0x152349);m.roughness=.16}
      if(m.name==='CellLine')m.color.setHex(0x7693b9);
      if(m.name==='MLI')m.color.setHex(0xd79c38);
    }
  }
  function draw(){
    const width=host.clientWidth,height=host.clientHeight;
    if(disposed||!width||!height)return;
    renderer.getSize(size);
    if(size.x!==width||size.y!==height){
      renderer.setSize(width,height,false);
      camera.aspect=width/height;camera.updateProjectionMatrix();
    }
    const radius=distance/Math.min(display?1.38:1,camera.aspect);
    camera.position.set(radius*Math.cos(elevation)*Math.sin(azimuth),radius*Math.sin(elevation),radius*Math.cos(elevation)*Math.cos(azimuth));
    camera.lookAt(0,0,0);
    renderer.render(scene,camera);
    for(const axis of [...axes,...inertialAxes]){
      const {tip,label}=axis;
      const body=axes.includes(axis);
      projected.copy(tip);
      if(body)projected.applyQuaternion(pose.quaternion);
      projected.project(camera);
      label.hidden=(body&&!pose.visible)||Math.abs(projected.x)>1||Math.abs(projected.y)>1||Math.abs(projected.z)>1;
      label.style.left=THREE.MathUtils.clamp((projected.x+1)*50,2,94)+'%';
      label.style.top=THREE.MathUtils.clamp((1-projected.y)*50,6,96)+'%';
    }
  }
  function zoom(factor){distance=THREE.MathUtils.clamp(distance*factor,2,9);draw()}
  function rotate(dx,dy){azimuth-=dx*.009;elevation=THREE.MathUtils.clamp(elevation+dy*.009,-1.51,1.51);draw()}
  function reset(){[azimuth,elevation,distance]=view;draw()}
  bindLiveCameraInput(canvas,{zoom,rotate,reset,onUnavailable,signal:controller.signal});
  const resize=new ResizeObserver(draw);resize.observe(host);
  return {
    update(quaternion,illumination,thrust){
      plumes?.update(thrust);
      const norm=Math.hypot(...quaternion);
      pose.visible=Number.isFinite(norm)&&Math.abs(norm-1)<=.01;
      if(pose.visible){
        const [w,x,y,z]=quaternion;
        // Blender Z-up exports as glTF Y-up: (X,Y,Z) -> (X,Z,-Y).
        pose.quaternion.set(x/norm,z/norm,-y/norm,w/norm);
      }
      const light=display ? .24+.76*(illumination??1):(illumination??1);
      if(display)scene.environmentIntensity=.4+.45*light;
      sun.intensity=3.0*light;fill.intensity=.32+1.35*light;rim.intensity=.22+1.0*light;front.intensity=.12+.85*light;
      draw();
      return pose.visible;
    },
    zoom,reset,
    cameraView(){return [azimuth,elevation,distance]},
    setCameraView(view){[azimuth,elevation,distance]=view;draw()},
    dispose(){
      if(disposed)return;
      disposed=true;controller.abort();resize.disconnect();plumes?.dispose();disposeModel();
      for(const {arrow,label} of axes){arrow.dispose();label.remove()}
      for(const {arrow,label} of inertialAxes){arrow.geometry.dispose();arrow.material.dispose();label.remove()}
      studio?.dispose();renderer.dispose();canvas.remove();
    },
  };
}
