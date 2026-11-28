export function bindLiveCameraInput(canvas,{rotate,zoom,reset,onUnavailable,signal}){
  const pointers=new Map();
  canvas.addEventListener('webglcontextlost',event=>{event.preventDefault();onUnavailable()},{signal});
  canvas.addEventListener('wheel',event=>{event.preventDefault();zoom(Math.exp(event.deltaY*.0016))},{passive:false,signal});
  canvas.addEventListener('keydown',event=>{
    const action={ArrowLeft:()=>rotate(-14,0),ArrowRight:()=>rotate(14,0),ArrowUp:()=>rotate(0,-14),
      ArrowDown:()=>rotate(0,14),'+':()=>zoom(.82),'=':()=>zoom(.82),'-':()=>zoom(1.22),Home:reset}[event.key];
    if(action){event.preventDefault();action()}
  },{signal});
  canvas.addEventListener('pointerdown',event=>{
    if(event.pointerType==='mouse'&&event.button!==0)return;
    canvas.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId,[event.clientX,event.clientY]);
  },{signal});
  canvas.addEventListener('pointermove',event=>{
    if(!pointers.has(event.pointerId))return;
    const [x,y]=pointers.get(event.pointerId);
    pointers.set(event.pointerId,[event.clientX,event.clientY]);
    if(pointers.size===2){
      const [ox,oy]=[...pointers.entries()].find(([id])=>id!==event.pointerId)[1];
      const before=Math.hypot(x-ox,y-oy),after=Math.hypot(event.clientX-ox,event.clientY-oy);
      if(before>0&&after>0)zoom(before/after);
    }else if(pointers.size===1)rotate(event.clientX-x,event.clientY-y);
  },{signal});
  for(const name of ['pointerup','pointercancel','lostpointercapture']){
    canvas.addEventListener(name,event=>pointers.delete(event.pointerId),{signal});
  }
}
