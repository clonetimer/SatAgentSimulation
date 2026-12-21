// Read-only observation update over native simulation frames. No hardware writes.
'use strict';
globalThis.TelemetryTwin = (() => {
  const channels = [
    ['thermal.battery_temp_c','蓄电池温度','°C',1,-273.15,Infinity,1.2],
    ['thermal.node.battery_temp_c','蓄电池温度','°C',1,-273.15,Infinity,1.2],
    ['thermal.node.temp_c','热节点温度','°C',1,-273.15,Infinity,1.2],
    ['eps.loads.battery_thermostat_power_w','加热器实际功耗','W',1,0,100,1],
    ['thermal.payload_capacity_j_k','载荷热容','J/K',1,0,Infinity,1],
    ['thermal.solar_structure_conductance_w_k','太阳阵至结构热导','W/K',1,0,20,1],
    ['thermal.payload_net_heat_w','载荷净热流','W',1,-Infinity,Infinity,1],
    ['thermal.solar_to_structure_w','太阳阵至结构导热流','W',1,-Infinity,Infinity,1],
    ['thermal.payload_temp_c','载荷温度','°C',1,-273.15,Infinity,1],
    ['thermal.node_conduction_net_solar_panel_w','太阳阵净导热','W',1,-Infinity,Infinity,1],
    ['adcs.rw.viscous_friction_nms','黏性摩擦系数','μN·m·s/rad',1e6,0,10000,1],
    ['adcs.controller_p','姿控微分增益','',1,0,100,1],
    ['adcs.controller_k','姿控比例增益','',1,0,100,1],
    ...[0,1,2].flatMap(i=>[
      ['adcs.rw.viscous_friction_nms_'+i,(i+1)+' 号轮黏性摩擦系数','μN·m·s/rad',1e6,0,10000,1],
      ['adcs.rw.coulomb_friction_nm_'+i,(i+1)+' 号轮库仑摩擦力矩','μN·m',1e6,0,10000,1],
      ['adcs.rw.actual_speed_rad_s_'+i,(i+1)+' 号反作用轮轮速','rad/s',1,-Infinity,Infinity,.6],
      ['adcs.rw.actual_friction_torque_nm_'+i,(i+1)+' 号轮摩擦力矩','mN·m',1000,-Infinity,Infinity,1],
      ['adcs.rw.actual_applied_torque_nm_'+i,(i+1)+' 号轮电机力矩','mN·m',1000,-Infinity,Infinity,1],
    ]),
    ['adcs.pointing_error_deg','指向误差','°',1,0,180,1],
    ['eps.effective_battery_capacity_wh','蓄电池有效容量','Wh',1,0,Infinity,1],
    ['eps.panel_efficiency','太阳电池阵效率','%',100,0,100,1],
    ['eps.battery_soc','蓄电池荷电状态','%',100,0,100,2],
    ['eps.battery.soc','蓄电池荷电状态','%',100,0,100,2],
    ['eps.solar_array_power_w','太阳电池阵输出功率','W',1,0,Infinity,4],
    ['eps.solar.array_power_w','太阳电池阵输出功率','W',1,0,Infinity,4],
    ['eps.branch.total_power_w','总负载功率','W',1,0,Infinity,3],
    ['eps.net_power_w','母线净功率','W',1,-Infinity,Infinity,3],
    ...[0,1,2,3].flatMap(i=>['adcs.rw','adcs.reaction_wheel'].map(prefix=>
      [prefix+'.speed_rad_s_'+i,(i+1)+' 号反作用轮轮速','rad/s',1,-Infinity,Infinity,0.6])),
  ].map(([key,label,unit,scale,min,max,offset])=>({key,label,unit,scale,min,max,offset}));

  function available(keys){
    const selected=[];
    for(const item of channels){
      if(keys.includes(item.key)&&!selected.some(other=>other.label===item.label))selected.push(item);
    }
    return selected;
  }
  function source(streams){
    // A single native stream keeps time and sequence unambiguous in live and sealed sessions.
    let best=null;
    for(const stream of streams||[]){
      const fields=available(stream.fields||[]).slice(0,6).map(c=>c.key);
      if(fields.length>(best?.fields.length??0))best={stream,fields};
    }
    return best;
  }
  function number(raw){
    if(typeof raw==='number')return raw;
    if(typeof raw!=='string'||!/^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$/.test(raw.trim()))return NaN;
    return Number(raw);
  }
  // Quoted vector/packet columns in workbench CSV can include commas and escaped quotes.
  function csvLine(line,n){
    const fields=[];
    const part=/(?:\"((?:[^\"]|\"\")*)\"|([^,\"]*))(,|$)/gy;
    do{
      const found=part.exec(line);
      if(!found)throw Error('第 '+n+' 行 CSV 引号不匹配。');
      fields.push(found[1]===undefined?found[2]:found[1].replaceAll('""','"'));
      if(!found[3])return fields;
    }while(true);
  }
  function parse(text,c){
    const lines=text.replace(/^\uFEFF/,'').trim().split(/\r?\n/);
    if(!lines[0])throw Error('文件为空。');
    if(lines.length>100001)throw Error('请截取不超过 10 万条观测的时间段。');
    const json=lines[0].trimStart().startsWith('{');
    const header=json?null:csvLine(lines[0],1).map(key=>key.trim());
    if(header&&new Set(header).size!==header.length)throw Error('CSV 中有重复列名。');
    const data=[];
    let skipped=0,previous=-Infinity;
    for(let i=json?0:1;i<lines.length;i++){
      const line=lines[i],n=i+1;
      if(!line.trim())continue;
      let row;
      if(json){
        try{row=JSON.parse(line)}catch{throw Error('第 '+n+' 行 JSON 无法解析。')}
        if(!row||typeof row!=='object'||Array.isArray(row))throw Error('第 '+n+' 行需要一个观测对象。');
      }else{
        const cells=csvLine(line,n);
        if(cells.length!==header.length)throw Error('第 '+n+' 行列数与表头不符。');
        row=Object.fromEntries(header.map((key,j)=>[key,cells[j]]));
      }
      const t=number(row.time_s??row.sim_time_s);
      if(!Number.isFinite(t)||t<0)throw Error('第 '+n+' 行缺少有效的仿真秒数 time_s。');
      if(t<=previous)throw Error('第 '+n+' 行时间重复或倒序，请按时间严格递增排列。');
      previous=t;
      if(row.quality!=null&&row.quality!=='GOOD'){skipped++;continue}
      const values=row.values??row;
      const native=Object.hasOwn(values,c.key);
      if(!native&&!Object.hasOwn(values,'value'))throw Error('缺少 '+c.key+' 或 value 列。');
      const raw=native?values[c.key]:values.value;
      if(raw==null||String(raw).trim()===''){skipped++;continue}
      const y=number(raw)*(native?c.scale:1);
      if(!Number.isFinite(y)||y<c.min||y>c.max)throw Error('第 '+n+' 行的'+c.label+'超出范围或单位有误。');
      data.push({t,y});
    }
    if(!data.length)throw Error('没有可用的观测值，请检查数值和质量标记。');
    return {data,skipped};
  }

  const clamp=(x,c)=>Math.min(c.max,Math.max(c.min,x));
  const eps=1e-8;
  function lowerBound(points,t){
    let lo=0,hi=points.length;
    while(lo<hi){
      const mid=(lo+hi)>>1;
      if(points[mid].t<t-eps)lo=mid+1;else hi=mid;
    }
    return lo;
  }
  // The native trajectory supplies the change in state. Only the scalar
  // offset is estimated. Score the prediction BEFORE assimilating that sample.
  function track(frames,c,observations,gain,until=Infinity,seed=null){
    const rows=[],matches=[];
    let prev=seed,bias=seed?.bias??null,baseSquares=0,predSquares=0,count=0;
    let j=lowerBound(observations,seed?.t??frames[0]?.t??0);
    if(seed)while(j<observations.length&&observations[j].t<=seed.t+eps)j++;
    for(const frame of frames){
      const {t,sequence,values}=frame;
      const x=Number.isFinite(values?.[c.key])?values[c.key]*c.scale:null;
      const valid=x!==null&&x>=c.min&&x<=c.max&&Number.isFinite(x);
      const joined=valid&&prev?.base!=null&&sequence===prev.sequence+1&&t>prev.t;
      if(!joined)bias=null;
      let last=null;
      while(j<observations.length&&observations[j].t<=t+eps){
        const sample=observations[j++];
        if(!valid||(!joined&&sample.t<t-eps))continue;
        const base=sample.t>=t-eps?x:prev.base+(x-prev.base)*(sample.t-prev.t)/(t-prev.t);
        const update=sample.t<=until+eps;
        const prediction=bias===null?null:clamp(base+bias,c);
        if(prediction!==null&&(!Number.isFinite(until)||!update)){
          baseSquares+=(sample.y-base)**2;
          predSquares+=(sample.y-prediction)**2;
          count++;
        }
        if(update)bias=(1-gain)*(bias??0)+gain*(sample.y-base);
        last={...sample,base,prediction,estimate:bias===null?null:clamp(base+bias,c),update,sequence};
        matches.push(last);
      }
      prev={t,sequence,base:valid?x:null,bias,joined:Boolean(joined),last,
        estimate:bias===null?null:clamp(x+bias,c)};
      rows.push(prev);
    }
    return {rows,matches,count,baseRmse:count?Math.sqrt(baseSquares/count):null,
      predictionRmse:count?Math.sqrt(predSquares/count):null};
  }
  return {available,source,parse,track,clamp};
})();
