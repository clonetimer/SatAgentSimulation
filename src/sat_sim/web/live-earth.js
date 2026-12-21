import {craftFrame,transferProgress} from './transfer-view.js';
import * as THREE from './vendor/globe/three.module.js';
import { bindLiveCameraInput } from './live-camera-input.js';
import { orbitRibbon,transferCraft } from './transfer-scene.js';

const earthRadius = 6378137;
const earthPolarScale = 6356752.3142 / earthRadius;
const toScene = ([x,y,z]) => [x/earthRadius,z/earthRadius,-y/earthRadius];

export function mountLiveEarth(host, onUnavailable){
  const renderer=new THREE.WebGLRenderer({antialias:true,alpha:true});
  renderer.setPixelRatio(Math.min(window.devicePixelRatio||1,2));
  const canvas=renderer.domElement;
  canvas.tabIndex=0;
  canvas.setAttribute('aria-label','三维地球。拖动或用方向键旋转，滚轮、双指或加减键缩放');
  host.prepend(canvas);

  const scene=new THREE.Scene();
  const camera=new THREE.PerspectiveCamera(34,1,.01,100);
  const earthMaterial=new THREE.MeshBasicMaterial({color:0x40759b});
  const earth=new THREE.Mesh(new THREE.SphereGeometry(1,72,48),earthMaterial);
  earth.scale.y=earthPolarScale;
  const satellite=new THREE.Mesh(new THREE.SphereGeometry(.018,12,8),new THREE.MeshBasicMaterial({color:0xffcf80}));
  const station=new THREE.Mesh(new THREE.SphereGeometry(.014,12,8),new THREE.MeshBasicMaterial({color:0x7ce4d0}));
  const trail=new THREE.Line(new THREE.BufferGeometry(),new THREE.LineBasicMaterial({color:0x7de4dc}));
  const trailPoints=new THREE.Points(trail.geometry,new THREE.PointsMaterial({color:0x7de4dc,size:2.5,sizeAttenuation:false}));
  const link=new THREE.Line(new THREE.BufferGeometry(),new THREE.LineBasicMaterial({color:0x7ce4d0}));
  for(const line of [trail,trailPoints,link])line.frustumCulled=false;
  trail.geometry.setAttribute('position',new THREE.BufferAttribute(new Float32Array(90*3),3));
  link.geometry.setAttribute('position',new THREE.BufferAttribute(new Float32Array(6),3));
  scene.add(earth,trail,trailPoints,station,link,satellite);

  const controller=new AbortController();
  const {signal}=controller;
  let azimuth=0,elevation=.18,distance=3.65,current=null,hasInitialView=false,disposed=false;
  const clamp=(value,min,max)=>Math.max(min,Math.min(max,value));

  let craft=null,observation=null,following=false,fitRadius=0,overviewDirection;
  const paths=[];
  // Draw the enlarged model separately so its wings cannot intersect the globe.
  // Occlusion is determined from the measured centre, never its display size.
  const overlay=new THREE.Scene(),sight=new THREE.Line3();
  const nearest=new THREE.Vector3(),centre=new THREE.Vector3();
  const look=new THREE.Vector3(),eye=new THREE.Vector3();
  function orbitalAxes(){
    const radial=satellite.position.clone().normalize();
    const normal=observation?.velocity?.every(Number.isFinite)
      ? new THREE.Vector3().crossVectors(radial,new THREE.Vector3(...toScene(observation.velocity))).normalize()
      : overviewDirection.clone();
    const tangent=new THREE.Vector3().crossVectors(normal,radial).normalize();
    return {radial,tangent};
  }
  function draw(){
    if(disposed||host.clientWidth===0||host.clientHeight===0)return;
    const width=host.clientWidth,height=host.clientHeight;
    const size=renderer.getSize(new THREE.Vector2());
    if(size.x!==width||size.y!==height){
      renderer.setSize(width,height,false);
      camera.aspect=width/height;
      camera.updateProjectionMatrix();
    }
    for(const path of paths)path.material.uniforms.viewport.value.set(width,height);
    const close=following&&current;
    look.set(0,0,0);
    if(close)look.copy(satellite.position);
    const radius=distance/(fitRadius?Math.min(1,camera.aspect):1);
    eye.set(Math.cos(elevation)*Math.sin(azimuth),Math.sin(elevation),Math.cos(elevation)*Math.cos(azimuth));
    camera.up.set(0,1,0);
    if(close){
      // Rebuild the local orbital frame at each sample, even on backward seeks.
      const {radial,tangent}=orbitalAxes();
      camera.up.crossVectors(radial,tangent).normalize();
      const {x,y,z}=eye;
      eye.copy(radial).multiplyScalar(z).addScaledVector(tangent,x).addScaledVector(camera.up,y);
    }
    camera.position.copy(look).addScaledVector(eye,radius);
    camera.lookAt(look);
    if(craft&&current){
      const state=craft.update(satellite.position,observation);
      satellite.visible=state==='position'||state==='no-attitude';
      sight.set(camera.position,satellite.position);
      const behind=sight.closestPointToPoint(centre,true,nearest).length()<earthPolarScale;
      overlay.visible=!behind;
      const label=behind?'behind':state;
      if(host.dataset.craft!==label)host.dataset.craft=label;
      const depth=radius-eye.dot(satellite.position)+eye.dot(look);
      const pixels=Math.min(width,height)*(close ? .69 : .245);
      craft.scale(Math.max(.01,depth)*2*Math.tan(camera.fov*Math.PI/360)/height,pixels);
      satellite.scale.setScalar(Math.max(.6,depth*.29));
    }
    renderer.render(scene,camera);
    if(craft&&current&&overlay.visible&&!satellite.visible){
      renderer.autoClear=false;
      renderer.clearDepth();
      renderer.render(overlay,camera);
      renderer.autoClear=true;
    }
  }

  const textureUrl=new URL('./vendor/globe/textures/earth-blue-marble.jpg',import.meta.url);
  const texture=new THREE.TextureLoader().load(textureUrl.href,map=>{
    if(disposed){map.dispose();return}
    map.colorSpace=THREE.SRGBColorSpace;
    map.anisotropy=Math.min(8,renderer.capabilities.getMaxAnisotropy());
    earthMaterial.color.set(0xd6e6f5);
    earthMaterial.map=map;earthMaterial.needsUpdate=true;
    draw();
  });

  function pointCamera(v){
    azimuth=Math.atan2(v.x,v.z);
    elevation=clamp(Math.atan2(v.y,Math.hypot(v.x,v.z)),-1.55,1.55);
  }
  function follow(enabled){
    following=enabled;
    if(enabled&&current){
      azimuth=-.32;elevation=.55;
      const q=observation?.quaternion;
      if(q?.length===4&&Math.abs(Math.hypot(...q)-1)<.01){
        // Choose a broadside view once. Keep subsequent motion in the orbital
        // frame, so an attitude slew remains visible and user rotation is retained.
        const [w,x,y,z]=q;
        const wing=new THREE.Vector3(1,0,0).applyQuaternion(new THREE.Quaternion(x,z,-y,w).normalize());
        const {radial,tangent}=orbitalAxes();
        const az=Math.atan2(wing.dot(tangent),wing.dot(radial));
        azimuth=az-Math.sign(az||1)*1.32;
        azimuth=clamp(azimuth,-1.32,1.32);
      }
      distance=.47;
    }else{
      pointCamera(overviewDirection);
      distance=fitRadius*4.14;
    }
    host.dataset.following=String(enabled);
    host.dispatchEvent(new Event('viewchange'));
    draw();
  }
  function reset(){
    if(fitRadius)return follow(false);
    if(!current)return;
    const [x,y,z]=toScene(current);
    // An oblique view separates the station and satellite when their radii align.
    azimuth=Math.atan2(x,z)+.72;
    elevation=clamp(Math.atan2(y,Math.hypot(x,z))+.22,-1.48,1.48);
    distance=3.65;
    draw();
  }
  function zoom(factor){
    distance=clamp(distance*factor,following ? .12 : 1.45,following?2:Math.max(12,fitRadius*7));draw()
  }
  function rotate(dx,dy){
    azimuth-=dx*.009;
    if(following)azimuth=clamp(azimuth,-1.57,1.57);
    elevation=clamp(elevation+dy*.009,-1.52,1.52);draw()
  }

  bindLiveCameraInput(canvas,{rotate,zoom,reset,onUnavailable,signal});

  const resize=new ResizeObserver(draw);resize.observe(host);
  let transferId='';
  function clearPaths(){
    for(const path of paths.splice(0)){
      scene.remove(path);
      path.geometry.dispose();
      path.material.dispose();
    }
  }
  return {
    updateOverview(position,track,ground,values,time){
      const reference=values?.['transfer.reference_m'];
      const active=values?.['transfer.phase']>0&&values['transfer.phase']!==7&&reference?.length>1;
      if(active){
        const id=[values['transfer.first_start_s'],values['transfer.navigation_status'],
          ...reference[0],...reference.at(-1)].join('/');
        if(id!==transferId){
          this.setPaths([{points:reference,color:'#ffc368',width:3,dashed:true}],!transferId);
          transferId=id;
        }
      }else if(transferId){
        clearPaths();craft.dispose();craft=null;transferId='';
        following=false;fitRadius=0;hasInitialView=false;distance=3.65;
        satellite.scale.setScalar(1);overlay.visible=true;
        delete host.dataset.craft;delete host.dataset.following;
      }
      this.update(position,track,ground,active?craftFrame(values):null);
      return values?.['transfer.phase']?transferProgress(values,time).status:'';
    },
    setPaths(series,fit=true){
      if(!craft)craft=transferCraft(overlay,draw);
      clearPaths();
      for(const entry of series){
        const path=orbitRibbon(entry,toScene);
        path.setPoints(entry.points);
        path.visible=entry.visible!==false;
        path.renderOrder=paths.length+1;
        paths.push(path);scene.add(path);
      }
      if(!fit){draw();return}
      hasInitialView=true;
      fitRadius=series.reduce((r,s)=>s.points.reduce((m,p)=>Math.max(m,Math.hypot(...p)/earthRadius),r),1);
      camera.far=Math.max(100,20*fitRadius);camera.updateProjectionMatrix();
      const orbit=series.find(s=>s.points.length>=8)?.points;
      overviewDirection=new THREE.Vector3(0,1,.1);
      if(orbit){
        const a=new THREE.Vector3(...toScene(orbit[0]));
        const b=new THREE.Vector3(...toScene(orbit[Math.floor(orbit.length/4)]));
        const normal=new THREE.Vector3().crossVectors(a,b).normalize();
        if(normal.y<0)normal.negate();
        overviewDirection.copy(normal).addScaledVector(a.normalize(),.18).normalize();
      }
      follow(false);
    },
    follow,
    showPath(index,visible){if(paths[index])paths[index].visible=visible;draw()},
    updatePath(index,points){paths[index]?.setPoints(points)},
    update(position,track,ground,frame=null){
      observation=frame;
      current=position;
      satellite.visible=Boolean(position);
      if(position)satellite.position.set(...toScene(position));
      const recent=track.filter(point=>point.length===4&&point.slice(1).every(Number.isFinite)).slice(-90);
      const coordinates=trail.geometry.getAttribute('position');
      recent.forEach((point,index)=>coordinates.setXYZ(index,...toScene(point.slice(1))));
      coordinates.needsUpdate=true;trail.geometry.setDrawRange(0,recent.length);
      trail.visible=recent.length>1;trailPoints.visible=recent.length>1;
      const hasStation=Boolean(position&&ground?.station&&ground.position.length===3);
      station.visible=hasStation;link.visible=hasStation;
      if(hasStation){
        station.position.set(...toScene(ground.position));
        const endpoints=link.geometry.getAttribute('position');
        endpoints.setXYZ(0,...satellite.position.toArray());endpoints.setXYZ(1,...station.position.toArray());
        endpoints.needsUpdate=true;
        const color=ground.active?0x7ce4d0:0xa8b5cc;
        link.material.color.set(color);station.material.color.set(color);
      }
      if(!hasInitialView&&position){hasInitialView=true;reset()}else draw();
    },
    zoom,reset,
    cameraView(){return [azimuth,elevation,distance]},
    setCameraView(view){[azimuth,elevation,distance]=view;draw()},
    dispose(){
      if(disposed)return;
      disposed=true;controller.abort();resize.disconnect();
      clearPaths();craft?.dispose();delete host.dataset.craft;delete host.dataset.following;
      for(const object of [earth,satellite,station,trailPoints,link]){object.geometry.dispose();object.material.dispose()}
      trail.material.dispose();texture.dispose();renderer.dispose();canvas.remove();
    },
  };
}
