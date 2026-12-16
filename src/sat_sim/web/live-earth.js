import * as THREE from './vendor/globe/three.module.js';
import { bindLiveCameraInput } from './live-camera-input.js';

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

  function draw(){
    if(disposed||host.clientWidth===0||host.clientHeight===0)return;
    const width=host.clientWidth,height=host.clientHeight;
    const size=renderer.getSize(new THREE.Vector2());
    if(size.x!==width||size.y!==height){
      renderer.setSize(width,height,false);
      camera.aspect=width/height;
      camera.updateProjectionMatrix();
    }
    camera.position.set(distance*Math.cos(elevation)*Math.sin(azimuth),
      distance*Math.sin(elevation),distance*Math.cos(elevation)*Math.cos(azimuth));
    camera.lookAt(0,0,0);
    renderer.render(scene,camera);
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

  function reset(){
    if(!current)return;
    const [x,y,z]=toScene(current);
    // An oblique view separates the station and satellite when their radii align.
    azimuth=Math.atan2(x,z)+.72;
    elevation=clamp(Math.atan2(y,Math.hypot(x,z))+.22,-1.48,1.48);
    distance=3.65;
    draw();
  }
  function zoom(factor){distance=clamp(distance*factor,1.45,12);draw()}
  function rotate(dx,dy){azimuth-=dx*.009;elevation=clamp(elevation+dy*.009,-1.52,1.52);draw()}

  bindLiveCameraInput(canvas,{rotate,zoom,reset,onUnavailable,signal});

  const resize=new ResizeObserver(draw);resize.observe(host);
  const paths=[];
  function clearPaths(){
    for(const path of paths.splice(0)){
      scene.remove(path);
      path.geometry.dispose();
      path.material.dispose();
    }
  }
  return {
    setPaths(series){
      clearPaths();
      for(const {points,color,dashed} of series){
        const geometry=new THREE.BufferGeometry().setFromPoints(points.map(p=>new THREE.Vector3(...toScene(p))));
        const material=dashed?new THREE.LineDashedMaterial({color,dashSize:.035,gapSize:.023}):new THREE.LineBasicMaterial({color});
        const path=new THREE.Line(geometry,material);
        if(dashed)path.computeLineDistances();
        paths.push(path);
        scene.add(path);
      }
      elevation=1.24;azimuth=0;hasInitialView=true;
      const radius=series.reduce((r,s)=>s.points.reduce((m,p)=>Math.max(m,Math.hypot(...p)/earthRadius),r),1);
      distance=radius*3.75/Math.min(1,host.clientWidth/host.clientHeight||1);
      camera.far=Math.max(100,3*distance);camera.updateProjectionMatrix();
      draw();
    },
    showPath(index,visible){paths[index].visible=visible;draw()},
    update(position,track,ground){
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
    dispose(){
      if(disposed)return;
      disposed=true;controller.abort();resize.disconnect();
      clearPaths();
      for(const object of [earth,satellite,station,trailPoints,link]){object.geometry.dispose();object.material.dispose()}
      trail.material.dispose();texture.dispose();renderer.dispose();canvas.remove();
    },
  };
}
