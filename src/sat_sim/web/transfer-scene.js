import * as THREE from './vendor/globe/three.module.js';

// A pair of triangles per segment keeps widths in CSS pixels on WebGL implementations
// where gl.lineWidth is clamped to one. Depth testing still hides the far side.
export function orbitRibbon({color,dashed,width=2},toScene){
  const geometry=new THREE.BufferGeometry();
  const material=new THREE.ShaderMaterial({
    uniforms:{viewport:{value:new THREE.Vector2()},ink:{value:new THREE.Color(color)},
      thickness:{value:width},period:{value:dashed ? .105 : 0}},
    vertexShader:`
      uniform vec2 viewport;
      uniform float thickness;
      attribute vec3 other;
      attribute vec2 edge;
      varying float along;
      void main(){
        vec4 a=projectionMatrix*modelViewMatrix*vec4(position,1.);
        vec4 b=projectionMatrix*modelViewMatrix*vec4(other,1.);
        vec2 direction=(b.xy*a.w-a.xy*b.w)*viewport;
        vec2 normal=vec2(-direction.y,direction.x)/max(length(direction),1.e-8);
        a.xy+=normal*edge.x*thickness*a.w/viewport;
        along=edge.y;
        gl_Position=a;
      }`,
    fragmentShader:`
      uniform vec3 ink;
      uniform float period;
      varying float along;
      void main(){
        if(period>0. && mod(along,period)>period*.62) discard;
        gl_FragColor=vec4(ink,1.);
        #include <colorspace_fragment>
      }`,
    side:THREE.DoubleSide,depthWrite:false,
  });
  const mesh=new THREE.Mesh(geometry,material);
  mesh.frustumCulled=false;
  mesh.setPoints=points=>{
    const count=Math.max(0,points.length-1)*6;
    if(!geometry.attributes.position||count>geometry.attributes.position.count){
      geometry.dispose();
      const capacity=Math.max(256,2**Math.ceil(Math.log2(count)));
      for(const [key,size] of [['position',3],['other',3],['edge',2]])
        geometry.setAttribute(key,new THREE.BufferAttribute(new Float32Array(capacity*size),size));
    }
    geometry.setDrawRange(0,count);
    if(!count)return;
    const {position,other,edge}=geometry.attributes;
    let a=toScene(points[0]),offset=0,j=0;
    for(let i=1;i<points.length;i++){
      const b=toScene(points[i]),end=offset+Math.hypot(b[0]-a[0],b[1]-a[1],b[2]-a[2]);
      for(const vertex of [-1,1,2,2,1,-2]){
        const first=Math.abs(vertex)===1;
        position.setXYZ(j,...(first?a:b));
        other.setXYZ(j,...(first?b:a));
        edge.setXY(j++,Math.sign(vertex),first?offset:end);
      }
      a=b;offset=end;
    }
    for(const a of [position,other,edge])a.needsUpdate=true;
  };
  return mesh;
}

// The visual asset is magnified. These two plumes illustrate net thrust along
// body +X, not nozzle geometry. They are driven only by sampled thrust.
export function mountPlumes(body){
  const group=new THREE.Group();
  const geometry=new THREE.CylinderGeometry(.18,1.1,1,24,1,true);
  geometry.translate(0,-.5,0);
  geometry.rotateZ(-Math.PI/2);
  const material=new THREE.ShaderMaterial({
    transparent:true,depthWrite:false,blending:THREE.AdditiveBlending,side:THREE.DoubleSide,
    vertexShader:`
      varying float intensity;
      void main(){
        intensity=uv.y;
        gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
      }`,
    fragmentShader:`
      varying float intensity;
      void main(){
        vec3 flame=mix(vec3(.1,.49,1.),vec3(.85,.97,1.),pow(intensity,4.));
        gl_FragColor=vec4(flame,.88*pow(intensity,1.15));
      }`,
  });
  for(const side of [-1,1]){
    const jet=new THREE.Mesh(geometry,material);
    jet.position.set(-2,-1.32,side*.94);group.add(jet);
  }
  group.visible=false;body.add(group);
  return {
    update(thrust){
      group.visible=Number.isFinite(thrust)&&thrust>0;
      if(group.visible)for(const jet of group.children)jet.scale.x=1+6.8*Math.min(1,Math.sqrt(thrust/100));
    },
    dispose(){group.removeFromParent();geometry.dispose();material.dispose()},
  };
}

export function transferCraft(scene,draw){
  const root=new THREE.Group(),pose=new THREE.Group();
  const light=new THREE.HemisphereLight(0xf0f8ff,0xb7c8df,2.2);
  const sun=new THREE.DirectionalLight(0xfff2dc,3.4);
  sun.position.set(3,5,2);
  root.add(pose);scene.add(root,light,sun);
  root.visible=false;
  const plumes=mountPlumes(pose);
  let loading=false,disposed=false,model;
  const release=object=>{
    const assets=new Set();
    object.traverse(o=>{
      if(o.isMesh){
        assets.add(o.geometry);
        for(const m of [].concat(o.material)){
          assets.add(m);
          for(const v of Object.values(m))if(v?.isTexture)assets.add(v);
        }
      }
    });
    for(const item of assets)item.dispose();
  };
  async function load(){
    loading=true;
    try{
      const {GLTFLoader}=await import('./vendor/globe/loaders/GLTFLoader.js');
      if(disposed)return;
      const gltf=await new GLTFLoader().loadAsync(new URL('./spacecraft-display.glb',import.meta.url).href);
      if(disposed){release(gltf.scene);return}
      model=gltf.scene;
      model.traverse(o=>{
        if(!o.isMesh)return;
        for(const m of [].concat(o.material))if(m.isMeshStandardMaterial){
          m.metalness=Math.min(.36,m.metalness);
          if(m.name==='Panel')m.color.setHex(0x335ab0);
          if(m.name==='CellLine')m.color.setHex(0xb4ceff);
        }
      });
      pose.add(model);draw();
    }catch{if(!disposed)draw()}
  }
  return {
    update(position,frame){
      const q=frame?.quaternion??[];
      const valid=q.length===4&&q.every(Number.isFinite)&&Math.abs(Math.hypot(...q)-1)<.01;
      if(valid&&!loading)load();
      root.visible=Boolean(model&&valid);
      if(!root.visible)return valid?'position':'no-attitude';
      root.position.copy(position);
      const [w,x,y,z]=q;
      pose.quaternion.set(x,z,-y,w).normalize();
      sun.intensity=.6+2.8*(frame.illumination??1);
      plumes.update(frame.thrust);
      return frame.thrust>0?'firing':'coasting';
    },
    scale(metresPerPixel,pixels){root.scale.setScalar(metresPerPixel*pixels/21)},
    dispose(){disposed=true;scene.remove(root,light,sun);plumes.dispose();if(model)release(model)},
  };
}
