const archiveChartColors=['#008076','#ad501d','#495cb0'];
const archiveChartGroups={
  attitude:{labels:['滚转','俯仰','偏航'],unit:'°',wrap:true,read:(values,angles)=>angles},
  orbit:{labels:['位置 X','位置 Y','位置 Z'],unit:'km',read:values=>
    archiveOrbitFields.map(key=>Number.isFinite(values[key])?values[key]/1000:null)},
  eclipse:{labels:['太阳可见比例'],unit:'%',read:values=>[
    Number.isFinite(values['orbit.eclipse_factor'])?100*values['orbit.eclipse_factor']:null]},
  ground:{labels:['所选地面站'],unit:'',stepped:true,read:values=>[values['comm.radio.selected_station']]},
};

function mountArchiveSceneChart(panel,signal,pickFrame){
  const canvas=panel.querySelector('canvas'),ctx=canvas.getContext('2d');
  const selector=panel.querySelector('select'),legend=panel.querySelector('.archive-chart-legend');
  let samples=[],points=[],index=0,domain=null;
  const horizontal={left:61,right:14};
  function setPoints(){
    const config=archiveChartGroups[selector.value];
    points=samples.map(({frame,angles})=>frame.quality==='GOOD'?config.read(frame.values,angles):null);
    const values=points.flatMap(point=>point??[]).filter(Number.isFinite);
    if(!values.length){domain=null;return}
    let min=Math.min(...values),max=Math.max(...values);
    if(min===max){const margin=Math.max(1,Math.abs(min)*.03);min-=margin;max+=margin}
    if(config.stepped)min=Math.max(0,min);
    domain={min,max};
  }
  function updateLegend(){
    const {labels,unit}=archiveChartGroups[selector.value];
    legend.replaceChildren(...labels.map((name,i)=>{
      const label=document.createElement('span');label.style.setProperty('--trace',archiveChartColors[i]);
      label.textContent=name+(unit?`（${unit}）`:'（0 表示无可用站）');return label;
    }));
  }
  function draw(){
    const width=canvas.clientWidth,height=canvas.clientHeight;
    if(!width||!height)return;
    const ratio=window.devicePixelRatio||1;
    const pixelWidth=Math.round(width*ratio),pixelHeight=Math.round(height*ratio);
    if(canvas.width!==pixelWidth||canvas.height!==pixelHeight){canvas.width=pixelWidth;canvas.height=pixelHeight}
    ctx.setTransform(ratio,0,0,ratio,0,0);ctx.clearRect(0,0,width,height);ctx.font='12px system-ui';
    if(!samples.length)return;
    const {left,right}=horizontal,span=Math.max(1,width-left-right),top=13,bottom=height-22;
    const start=samples[0].frame.sim_time_s,end=samples.at(-1).frame.sim_time_s;
    const x=time=>left+span*(time-start)/(end-start||1);
    const config=archiveChartGroups[selector.value];
    ctx.fillStyle='#4b6270';ctx.textAlign='left';ctx.fillText(`${start} s`,left,height-4);
    if(end!==start){ctx.textAlign='right';ctx.fillText(`${end} s`,left+span,height-4)}
    const selected=samples[index].frame,markerX=x(selected.sim_time_s);
    ctx.strokeStyle='#466574';ctx.lineWidth=1;ctx.setLineDash([4,3]);
    ctx.beginPath();ctx.moveTo(markerX,top);ctx.lineTo(markerX,bottom);ctx.stroke();ctx.setLineDash([]);
    if(!domain){ctx.textAlign='center';ctx.fillText('当前时间窗内无有效采样',width/2,height/2);return}
    const {min,max}=domain,y=value=>bottom-(bottom-top)*(value-min)/(max-min);
    ctx.textAlign='right';
    const ticks=config.stepped?Array.from(new Set([Math.ceil(min),Math.floor(max)])):[max,(min+max)/2,min];
    for(const value of ticks){
      const py=y(value);
      ctx.strokeStyle='#d7e3e7';ctx.beginPath();ctx.moveTo(left,py);ctx.lineTo(left+span,py);ctx.stroke();
      ctx.fillText(String(Number(value.toPrecision(5)))+config.unit,left-5,py+4,left-7);
    }
    config.labels.forEach((_,series)=>{
      ctx.strokeStyle=ctx.fillStyle=archiveChartColors[series];ctx.lineWidth=1.65;ctx.beginPath();
      let previous=null;
      for(let i=0;i<samples.length;i++){
        const value=points[i]?.[series];
        if(!Number.isFinite(value)){previous=null;continue}
        const frame=samples[i].frame,px=x(frame.sim_time_s),py=y(value);
        if(previous&&frame.sequence===previous.sequence+1&&(!config.wrap||Math.abs(value-previous.value)<=180)){
          if(config.stepped)ctx.lineTo(px,y(previous.value));
          ctx.lineTo(px,py);
        }else ctx.moveTo(px,py);
        previous={sequence:frame.sequence,value};
      }
      ctx.stroke();
      const value=points[index]?.[series];
      if(Number.isFinite(value)){ctx.beginPath();ctx.arc(markerX,y(value),3.5,0,Math.PI*2);ctx.fill()}
    });
  }
  canvas.addEventListener('click',event=>{
    if(!samples.length)return;
    const rect=canvas.getBoundingClientRect(),{left,right}=horizontal;
    const fraction=Math.max(0,Math.min(1,(event.clientX-rect.left-left)/Math.max(1,rect.width-left-right)));
    const start=samples[0].frame.sim_time_s,end=samples.at(-1).frame.sim_time_s,target=start+fraction*(end-start);
    let low=0,high=samples.length-1;
    while(low<high){const middle=Math.floor((low+high)/2);if(samples[middle].frame.sim_time_s<target)low=middle+1;else high=middle}
    if(low>0&&target-samples[low-1].frame.sim_time_s<=samples[low].frame.sim_time_s-target)low--;
    pickFrame(low);
  },{signal});
  canvas.addEventListener('keydown',event=>{
    if(!samples.length)return;
    const target={ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:samples.length-1}[event.key];
    if(target!==undefined){event.preventDefault();pickFrame(Math.max(0,Math.min(samples.length-1,target)))}
  },{signal});
  selector.addEventListener('change',()=>{setPoints();updateLegend();draw()},{signal});
  const resize=new ResizeObserver(draw);resize.observe(canvas);signal.addEventListener('abort',()=>resize.disconnect(),{once:true});
  updateLegend();
  return {
    load(frames,angles){samples=frames.map((frame,i)=>({frame,angles:angles[i]}));index=0;setPoints();draw()},
    select(activeIndex){index=activeIndex;draw()},
  };
}
