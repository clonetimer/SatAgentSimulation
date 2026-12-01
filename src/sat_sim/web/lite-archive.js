'use strict';
(() => {
  const picker=document.getElementById('liteArchiveSession');
  const status=document.getElementById('liteArchiveStatus');
  const player=document.getElementById('liteArchiveReplay');
  const requested=new URLSearchParams(location.search).get('session');
  let revision=0;
  async function api(path){
    const response=await fetch(path,{cache:'no-store'});
    if(!response.ok)throw new Error('服务返回 '+response.status);
    return response.json();
  }
  async function select(){
    const ticket=++revision;
    player.setSession(null,api);
    status.textContent='正在读取归档…';
    try{
      const session=await api('/interactive/sessions/'+encodeURIComponent(picker.value));
      if(ticket!==revision)return;
      player.setSession(session,api);
      status.textContent=player.hidden?'该会话没有已封存遥测。':'';
    }catch(error){
      if(ticket===revision)status.textContent='无法打开归档。'+error.message;
    }
  }
  picker.onchange=select;
  (async()=>{
    try{
      const result=await api('/interactive/sessions');
      const archive=result.sessions.filter(row=>row.archive_status==='SEALED').reverse();
      if(!archive.length){picker.disabled=true;status.textContent='还没有已封存的实时会话。';return}
      for(const row of archive){
        const level=row.capability_id?.startsWith('component.')?'单机':row.capability_id?.startsWith('subsystem.')?'分系统':'整星';
        const time=row.updated_at?new Date(row.updated_at).toLocaleString('zh-CN'):'';
        picker.add(new Option([level,row.continuous?'持续实时':'限时实时',time,row.session_id].filter(Boolean).join(' · '),row.session_id));
      }
      if(requested&&archive.some(row=>row.session_id===requested))picker.value=requested;
      await select();
      if(requested&&picker.value!==requested)status.textContent='目标会话尚未封存，当前显示最近的归档。';
    }catch(error){status.textContent='无法读取归档列表。'+error.message}
  })();
})();
