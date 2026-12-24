const $=id=>document.getElementById(id);
const api='/learning-v5';
let run, url;
const strategies=['baseline','learned'];
function plot(id,series,index){
 const values=series.flat(),low=Math.min(...values),delta=Math.max(1e-6,Math.max(...values)-low);
 const x=i=>5+590*i/Math.max(1,$('moment').max);
 const y=v=>96-84*(v-low)/delta;
 $(id).innerHTML=series.map((data,k)=>{
   const points=data.map((v,i)=>[id==='scores'?5+590*i/(data.length-1):x(i),y(v)].join(',')).join(' ');
   return '<polyline fill="none" stroke="'+(k||id==='scores'?'#83e5cf':'#ffc87b')+'" stroke-width="'+(k?2:4)+'" points="'+points+'"/>';
 }).join('')+(index==null?'':'<path stroke="#fff" d="M'+x(index)+' 0v108"/>');
}
function draw(){
 const i=+$('moment').value;
 $('clock').textContent=(run.baseline.frames[i]??run.learned.frames[i]).seconds+' s';
 for(const key of ['charge','angle'])plot(key,strategies.map(k=>run[k].frames.map(f=>key==='charge'?100*f.soc:f.angle)),i);
 $('readout').replaceChildren();
 strategies.forEach((k,j)=>{
   const f=run[k].frames[i],tr=document.createElement('tr');
   for(const value of [j?'学习':'基准',f?(['充电','对地'][f.action]??'初态'):'已结束',f?(f.soc*100).toFixed(2)+'%':'—',f?f.angle.toFixed(2)+'°':'—',run[k].score.toFixed(2)]){
     const td=document.createElement('td');td.textContent=value;tr.append(td);
   }
   $('readout').append(tr);
 });
}
function show(data){
 const samples=[data,...(data.holdouts??[])];
 const summary=data.evaluation;
 $('outcome').textContent=summary
   ? summary.wins+' 胜 · '+summary.ties+' 平 · '+summary.losses+' 负　平均分差 '+summary.mean_gain.toFixed(3)
   : '单组归档';
 $('sample').replaceChildren(...samples.map((s,i)=>{
   const gain=s.learned.score-s.baseline.score;
   return new Option('种子 '+s.seed+' · 分差 '+(gain>0?'+':'')+gain.toFixed(2),i);
 }));
 $('sample').onchange=()=>{
   run=samples[+$('sample').value];
   $('actions').textContent='全轮充电步数 · '+strategies.map((k,i)=>{
     const steps=run[k].frames.slice(1);
     return (i?'学习 ':'基准 ')+steps.filter(f=>f.action===0).length+'/'+steps.length+(run[k].terminated?'（提前结束）':'');
   }).join('　');
   $('moment').max=Math.max(...strategies.map(k=>run[k].frames.length))-1;
   $('moment').value=$('moment').max;
   draw();
 };
 $('result').hidden=false;
 plot('scores',[data.training]);
 $('summary').textContent='种子 '+data.seed+' · '+data.training.length+' 轮 · 每轮 '+data.steps+' 分钟 · 回报 '+Math.min(...data.training).toFixed(2)+' 至 '+Math.max(...data.training).toFixed(2);
 if(url)URL.revokeObjectURL(url);
 url=URL.createObjectURL(new Blob([JSON.stringify(data)],{type:'application/json'}));
 $('download').href=url;
 $('sample').onchange();
}
$('moment').oninput=draw;
for(const id of ['charge','angle'])$(id).onclick=e=>{
 const r=$(id).getBoundingClientRect();
 $('moment').value=Math.round(((e.clientX-r.left)*600/r.width-5)/590*$('moment').max);
 draw();
};
$('setup').onsubmit=async e=>{
 e.preventDefault();
 const fields=['seed','episodes','steps'];
 const body=Object.fromEntries(fields.map(k=>[k,+$(k).value]));
 $('train').disabled=true;
 $('status').textContent='正在训练并独立评估两种策略…';
 try{
   const res=await fetch(api,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
   const data=await res.json();
   if(!res.ok)throw Error(data.detail||'评估失败');
   show(data);
   $('status').textContent='已归档 · BSK-RL '+data.version;
 }catch(err){$('status').textContent=err.message}
 finally{$('train').disabled=false}
};
try{
 const data=await (await fetch(api)).json();
 if(data.latest)show(data.latest);
 $('train').disabled=!data.enabled;
 $('status').textContent=data.enabled?(data.latest?'最近一次评估':'请选择训练参数'):'尚未启用独立的 BSK-RL 环境';
}catch{$('status').textContent='无法连接训练服务'}
