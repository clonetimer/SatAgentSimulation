'use strict';
// R1.3 engineering schematic models; the only inputs are the selected scene and
// validated telemetry values. No timers, network access, or synthetic state.
function renderLiveDeviceModel(ctx,scene,values,phase){
  if(!Array.isArray(values)||!values.every(Number.isFinite))return false;
  const isCmgTorque=scene.name==='CMG 组 · 星体力矩'&&scene.kind==='vector';
  const isGimbal=scene.kind==='gimbal'&&/^CMG [1-4] · 框架角$/.test(scene.name);
  const isWheel=scene.kind==='wheel'&&/^反作用轮 [1-4]$/.test(scene.name);
  const isPdu=scene.kind==='trend'&&scene.name==='配电单元 · 载荷支路';
  const isImu=scene.kind==='vector'&&scene.name==='IMU · 本体系角速度';
  const isMagnetometer=scene.kind==='vector'&&scene.name==='磁强计 · 本体系磁场';
  const isSunSensor=scene.kind==='vector'&&scene.name==='太阳敏感器 · 本体系太阳方向';
  const isSensor=isImu||isMagnetometer||isSunSensor;
  const isStarTracker=scene.kind==='attitude'&&scene.name==='星敏感器 · 测量姿态';
  const isPointing=scene.kind==='angle'&&scene.name==='指向误差';
  const isPropulsion=scene.kind==='switch'&&scene.name==='推进 · 模型启用状态';
  const isHeater=scene.kind==='trend'&&scene.name==='加热器 · 功率';
  const isThrustVector=scene.kind==='vector'&&scene.name==='推力器组 · 星体系合力';
  const isTorqueVector=scene.kind==='vector'&&scene.name==='推力器组 · 星体系合力矩';
  const isThruster=scene.kind==='trend'&&scene.name==='推力器 1 · 推力';
  const isFuel=scene.kind==='trend'&&scene.name==='贮箱 · 剩余推进剂';
  if(isStarTracker&&(values.length!==5||values[4]!==1))return false;
  if(isStarTracker&&Math.abs(Math.hypot(...values.slice(0,4))-1)>0.02)return false;
  // The fourth field is a validity flag for IMU and sun sensor scenes.
  // Never show a plausible-looking vector when the source reports invalid.
  if(isSensor&&values.length===4&&values[3]!==1)return false;
  if(!isCmgTorque&&!isGimbal&&!isWheel&&!isPdu&&!isSensor&&!isStarTracker&&!isPointing&&!isPropulsion&&!isHeater&&!isThrustVector&&!isTorqueVector&&!isThruster&&!isFuel)return false;
  const c=ctx,w=c.canvas.width,h=c.canvas.height;
  c.save();
  c.fillStyle='#0d2030';c.fillRect(0,0,w,h);
  const line=(x,y,X,Y,color='#8cbac5',width=2)=>{
    c.beginPath();c.moveTo(x,y);c.lineTo(X,Y);c.strokeStyle=color;c.lineWidth=width;c.stroke();
  };
  const circle=(x,y,r,fill,stroke='#80b2bd')=>{
    c.beginPath();c.arc(x,y,r,0,2*Math.PI);
    if(fill){c.fillStyle=fill;c.fill()}
    c.strokeStyle=stroke;c.lineWidth=2;c.stroke();
  };
  const box=(x,y,b,d,fill,stroke='#658e9d')=>{
    c.fillStyle=fill;c.fillRect(x,y,b,d);c.strokeStyle=stroke;c.lineWidth=2;c.strokeRect(x,y,b,d);
  };
  const text=(label,x,y,size=15,color='#dbeaf0')=>{
    c.fillStyle=color;c.font=size+'px sans-serif';c.fillText(label,x,y);
  };
  const number=v=>Number(v).toPrecision(5);
  text(scene.name,24,30,18);
  if(isWheel||isGimbal){
    // The gimbal angle is directly measured in rad. Wheel phase is integrated
    // from valid adjacent speed samples by the existing telemetry poller.
    const angle=isWheel?phase:values[0],x=215,y=134;
    box(98,70,234,128,'#183647');
    box(110,86,26,96,'#466b79');
    box(294,86,26,96,'#466b79');
    circle(x,y,74,'#1a3442','#c2a575');
    circle(x,y,55,'#856c40','#dfc487');
    circle(x,y,38,'#183442','#91c4cf');
    if(isGimbal){
      c.save();c.translate(x,y);c.rotate(angle);
      c.beginPath();c.ellipse(0,0,67,28,0,0,2*Math.PI);
      c.lineWidth=9;c.strokeStyle='#e3b874';c.stroke();
      line(-74,0,74,0,'#a7d7d8',5);c.restore();
      text('框架角（实测）',395,100,15);
      text(number(values[0])+' rad',395,134,21,'#ffd18b');
    }else{
      for(let i=0;i<6;i++){
        const a=angle+i*Math.PI/3;
        line(x+15*Math.cos(a),y+15*Math.sin(a),x+50*Math.cos(a),y+50*Math.sin(a),'#e0b97b',4);
      }
      circle(x,y,12,'#b6d0d5');
      text('轮速（实测）',395,100,15);
      text(number(values[0])+' rad/s',395,134,20,'#ffd18b');
      text('转子相位：速度积分示意',395,170,12,'#a7c4cf');
    }
    text('设备结构与运动示意 · 非 CAD 模型',100,220,12,'#9cb8c4');
  }else if(isCmgTorque){
    // Torque direction is measured; gimbal angle must NOT be inferred.
    for(let i=0;i<4;i++){
      const x=130+(i%2)*115,y=88+Math.floor(i/2)*85;
      box(x-36,y-22,72,44,'#1a3b4c');circle(x,y,18,'#735d39','#dbb779');
      text('CMG '+(i+1),x-29,y+36,11,'#a8cbd5');
    }
    const magnitude=Math.hypot(...values);
    text('星体系合成力矩',400,84,15);
    text(number(magnitude)+' N·m',400,118,17,'#ffd18b');
    const ox=456,oy=174;
    line(ox-38,oy,ox+50,oy,'#587e90');line(ox,oy+30,ox,oy-35,'#587e90');
    if(magnitude>0){
      const scale=42/magnitude;
      line(ox,oy,ox+values[0]*scale,oy-values[1]*scale,'#f3b879',4);
      circle(ox+values[0]*scale,oy-values[1]*scale,4,'#ffd18b','#ffd18b');
    }
    text('X '+number(values[0])+'  Y '+number(values[1]),390,220,12);
    text('Z '+number(values[2])+' N·m',390,237,12);
  }else if(isStarTracker||isPointing){
    // The tracker publishes a quaternion, not a star catalog. Draw an optical
    // assembly with an orientation cue, not a fabricated detected star field.
    box(86,85,198,115,'#1c4051');box(108,102,90,80,'#3c6578');
    circle(158,142,36,'#102a3d','#c7b27f');circle(158,142,23,'#284f6b','#9bd0e2');
    line(194,142,288,105,'#b4dce5',3);
    if(isStarTracker){
      const [q0,q1,q2,q3]=values;
      // Body-frame +Z axis projection from a normalized scalar-first q.
      const x=2*(q1*q3+q0*q2),y=2*(q2*q3-q0*q1),z=1-2*(q1*q1+q2*q2);
      const ox=452,oy=151;
      line(ox-60,oy,ox+73,oy,'#567b8b');line(ox,oy+48,ox,oy-78,'#567b8b');
      const tx=ox+60*(x-0.45*y),ty=oy-60*(z-0.35*y);
      line(ox,oy,tx,ty,'#ffd18b',4);circle(tx,ty,4,'#ffd18b','#ffd18b');
      text('测姿四元数（原始遥测）',340,64,14);
      text('q '+values.slice(0,4).map(number).join(' / '),320,218,12);
      text('光轴方向：约定示意，需核对姿态坐标变换',312,235,11,'#a8c5cf');
    }else{
      const deg=values[0];
      const rad=Math.max(-Math.PI/2,Math.min(Math.PI/2,deg*Math.PI/180));
      const ox=445,oy=145;
      line(ox,oy,ox,oy-85,'#78cbbd',3);
      line(ox,oy,ox+85*Math.sin(rad),oy-85*Math.cos(rad),'#ffd18b',4);
      circle(ox,oy,6,'#d6e5e8');
      text('目标指向 / 实际指向',356,60,14);
      text(number(deg)+' °',394,212,24,'#ffd18b');
      text('仅误差幅值；方向为示意，不表示真实误差轴',308,234,11,'#a8c5cf');
    }
  }else if(isSensor){
    const vector=values.slice(0,3);
    const length=Math.hypot(...vector);
    const unit=isImu?'rad/s':isMagnetometer?'T':'1';
    // Engineering-style sensor housing and axes. Direction is in BODY frame.
    box(74,72,214,128,'#193847');
    box(95,90,172,90,'#355466');
    for(let i=0;i<4;i++)circle(108+(i%2)*145,101+Math.floor(i/2)*67,4,'#9bb5c3');
    if(isImu){
      circle(181,135,35,'#152c3c','#e1bd7c');
      line(181,135,217,135,'#ff9d7a',3);
      line(181,135,158,111,'#93ddba',3);
      line(181,135,181,99,'#8dbdf7',3);
      text('IMU',158,146,16);
    }else if(isMagnetometer){
      circle(181,135,34,'#142e3e','#d6ba7f');
      c.beginPath();c.arc(181,135,25,0,Math.PI);c.strokeStyle='#91c4cf';c.stroke();
      text('MAG',163,140,13);
    }else{
      circle(181,135,34,'#142e3e','#d6ba7f');
      c.beginPath();c.moveTo(150,105);c.lineTo(181,77);c.lineTo(212,105);c.strokeStyle='#f4c77e';c.stroke();
      text('SUN',164,144,13);
    }
    const ox=435,oy=148;
    line(ox-42,oy,ox+75,oy,'#587e90');
    line(ox,oy+44,ox,oy-72,'#587e90');
    text('X',515,154,12);text('Z',441,72,12);text('Y',395,189,12);
    if(length>0){
      const dx=vector[0]/length,dy=vector[1]/length,dz=vector[2]/length;
      const tipX=ox+65*(dx-0.45*dy),tipY=oy-65*(dz-0.35*dy);
      line(ox,oy,tipX,tipY,'#ffd18b',4);circle(tipX,tipY,4,'#ffd18b','#ffd18b');
    }
    text('本体系 XYZ · '+(isSunSensor?'方向向量':'测量矢量'),365,36,13);
    text('X '+number(vector[0])+' '+unit,365,206,12);
    text('Y '+number(vector[1])+'  Z '+number(vector[2]),365,226,12);
  }else if(isThrustVector||isTorqueVector){
    const mag=Math.hypot(...values);
    const unit=isThrustVector?'N':'N·m';
    box(55,82,180,115,'#1d3b4c');
    box(84,104,122,70,'#39596b');
    text(isThrustVector?'推力器组':'推进系统力矩',92,143,15);
    const ox=395,oy=147;
    line(ox-65,oy,ox+75,oy,'#567d8e');line(ox,oy+50,ox,oy-75,'#567d8e');
    text('X',472,oy+5,12);text('Z',ox+5,65,12);
    if(mag>0){const scale=55/mag,tx=ox+values[0]*scale,ty=oy-values[2]*scale;line(ox,oy,tx,ty,'#ffd18b',4);circle(tx,ty,4,'#ffd18b','#ffd18b')}
    text('合成量 '+number(mag)+' '+unit,300,211,16,'#ffd18b');
    text('分量 X '+number(values[0])+'  Y '+number(values[1])+'  Z '+number(values[2]),45,225,12);
  }else if(isThruster||isFuel){
    const value=values[0];
    box(54,78,175,130,'#1d3b4c');
    if(isThruster){
      box(94,98,86,58,'#496b7c');
      c.beginPath();c.moveTo(94,110);c.lineTo(64,127);c.lineTo(94,144);c.strokeStyle='#d2b37d';c.lineWidth=4;c.stroke();
      line(180,127,256,127,value>0?'#f3b879':'#58798a',4);
      if(value>0){line(256,127,325,127,'#f3b879',2);line(314,118,325,127,'#f3b879',2);line(314,136,325,127,'#f3b879',2)}
      text('推力器实测推力',355,108,15);text(number(value)+' N',355,147,22,'#ffd18b');
      text('推力矢量方向未提供时不推断喷流方向',48,228,12,'#a9c4cf');
    }else{
      box(106,94,70,90,'#466778');
      box(113,102,56,Math.max(2,74*Math.max(0,Math.min(1,value/Math.max(value,1)))), '#d5b579');
      text('推进剂贮箱',355,108,15);text(number(value)+' kg',355,147,22,'#ffd18b');
      text('剩余推进剂质量（遥测）',48,228,12,'#a9c4cf');
    }
  }else if(isPropulsion||isHeater){
    const enabled=isPropulsion?values[0]===1:values[0]>0;
    box(58,92,160,90,'#214151');text(isPropulsion?'推进控制':'热控控制',78,125,16);
    line(218,137,326,137,enabled?'#8bdfba':'#688696',enabled?5:2);
    box(326,84,240,105,'#1c3748');
    if(isPropulsion){
      text('推进系统',353,119,18);
      text(enabled?'模型已启用':'模型未启用',353,155,20,enabled?'#8bdfba':'#b8cbd3');
      text('无阀门/推力遥测，不绘制喷流',67,223,12,'#a9c4cf');
    }else{
      text('加热器',358,117,18);
      text(number(values[0])+' W',357,155,20,'#ffd18b');
      text('仅显示功率遥测，不推断温度变化',67,223,12,'#a9c4cf');
    }
  }else if(isPdu){
    const power=values[0];
    box(40,87,124,80,'#1c4253');text('电源母线',55,119,15);
    line(164,127,285,127,'#7ccac1',5);
    box(285,91,90,72,'#294454');text('PDU',307,131,18);
    line(375,127,485,127,power>0?'#80dfb6':'#678593',power>0?5:2);
    box(485,87,125,80,'#203949');text('载荷支路',500,119,14);
    text(number(power)+' W',496,149,16,'#ffd18b');
    text('支路功率遥测 · 无开关状态字段，不推断开关位置',38,217,12,'#a9c4cf');
  }
  c.restore();
  return true;
}
