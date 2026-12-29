// A read-only learning space. Real simulations only run on explicit workbench pages.
(() => {
'use strict';
const {tracks, labs, lessons, trace, shortcuts} = window.SatLessons;
const $ = id => document.getElementById(id);
const root = $('course');
const panel = $('panel');
const offline = location.protocol === 'file:';
const digits = n => String(n).padStart(2,'0');
const number = lesson => digits(lessons.indexOf(lesson) + 1);
const byId = id => lessons.find(lesson => lesson.id === id);
const group = lesson => tracks.find(t => t.version === labs[lesson.lab].version);
const courseFor = track => lessons.filter(lesson => group(lesson) === track);
const paths = {
  search:'<circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>',
  help:'<circle cx="12" cy="12" r="9"/><path d="M9.5 9.5a2.5 2.5 0 1 1 4 2c-1 .8-1.5 1-1.5 2M12 17v.1"/>',
  record:'<path d="M3 5v5h5M3 10a9 9 0 1 1 2 8M12 7v5l3 2"/>',
  next:'<path d="M4 12h16m-6-6 6 6-6 6"/>',
  back:'<path d="M20 12H4m6 6-6-6 6-6"/>',
  close:'<path d="m6 6 12 12M6 18 18 6"/>',
  external:'<path d="M14 4h6v6m0-6L9 15M9 5H4v15h15v-5"/>',
  check:'<path d="m4 12 5 5L20 6"/>',
  pin:'<path d="m5 13 3-1 4-5-1-3 2-1 8 8-1 2-3-1-5 4-1 3-6-6Zm3 3-5 5"/>',
  bulb:'<path d="M9 16c0-3-4-3-4-8a7 7 0 0 1 14 0c0 5-4 5-4 8ZM10 20h4"/>',
  eye:'<path d="M2 12c5-10 15-10 20 0-5 10-15 10-20 0Z"/><circle cx="12" cy="12" r="3"/>',
  satellite:'<g transform="rotate(-30 12 12)"><rect x="9" y="7.5" width="6" height="9" rx="1"/><path d="M9 12H7m8 0h2M12 7V4m-2 0h4M1 9h6v6H1zm16 0h6v6h-6z"/></g>',
  twin:'<circle cx="8" cy="12" r="6.5"/><circle cx="16" cy="12" r="6.5"/><path d="M12 3v18" stroke-dasharray="2 3"/>',
  orbit:'<ellipse cx="12" cy="12" rx="11" ry="5" transform="rotate(-36 12 12)"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="5" r="2" fill="currentColor"/>',
  learning:'<path d="M5 17 10 7l5 7 5-9M3 21h18"/><circle cx="10" cy="7" r="2"/><circle cx="15" cy="14" r="2"/>',
  list:'<path d="M4 6h1m3 0h12M4 12h1m3 0h12M4 18h1m3 0h12"/>',
  prevFrame:'<path d="M6 5v14M18 6 9 12l9 6Z"/>',
  nextFrame:'<path d="M18 5v14M6 6l9 6-9 6Z"/>'
};
function icon(id) {
  return `<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75">${paths[id]}</svg>`;
}
document.querySelectorAll('[data-icon]').forEach(el=>el.innerHTML=icon(el.dataset.icon));
const key = 'sat.tutorial.progress.v1';
let persistent = true;
function readProgress() {
  try {
    const saved = JSON.parse(localStorage.getItem(key) || '{}');
    return sanitize(saved);
  } catch {
    persistent = false;
    return sanitize({});
  }
}
function sanitize(data) {
  const next = {completed:[], drafts:{}, last:byId(data?.last)?.id || null, practiced:[]};
  for (const lesson of lessons) {
    const id = lesson.id, saved = data?.drafts?.[id];
    if (Array.isArray(data?.completed) && data.completed.includes(id)) next.completed.push(id);
    if (!saved) continue;
    const size = trace(lesson.view).rows.length;
    const valid = n => Number.isInteger(n) && n >= 0 && n < size;
    next.drafts[id] = {
      index:valid(saved.index)?saved.index:undefined,
      pinned:valid(saved.pinned)?saved.pinned:null,
      choice:Number.isInteger(saved.choice) && lesson.options[saved.choice] ? saved.choice : null,
      note:typeof saved.note === 'string' ? saved.note.slice(0,1500) : ''
    };
  }
  // Live exercises have their own key to avoid clobbering open drafts in other tabs.
  next.practiced = Object.keys(labs).filter(name=>Array.isArray(data?.practiced) && data.practiced.includes(name));
  return next;
}
const state = readProgress();
const done = lesson => state.completed.includes(lesson.id);
function isPracticed(name) {
  try {
    return state.practiced.includes(name) || localStorage.getItem('sat.tutorial.lab.' + name) === 'done';
  } catch { return state.practiced.includes(name); }
}
function save(dirtyId) {
  if (!persistent) return;
  try {
    const latest = sanitize(JSON.parse(localStorage.getItem(key) || '{}'));
    state.completed = [...new Set([...latest.completed,...state.completed])];
    for (const [id,draft] of Object.entries(latest.drafts)) {
      if (dirtyId && dirtyId !== id) state.drafts[id] = draft;
    }
    localStorage.setItem(key,JSON.stringify(state));
  } catch {
    persistent = false;
    notify('浏览器未能保存进度。关闭前可从「学习记录」导出备份。');
  }
}
let timer;
function notify(message) {
  clearTimeout(timer);
  $('alert').textContent=message;
  timer=setTimeout(()=>$('alert').textContent='',5000);
}
function showDialog(title, html) {
  $('panelTitle').textContent=title;
  $('panelBody').innerHTML=html;
  if (!panel.open) panel.showModal();
  panel.scrollTop=0;
}
$('close').onclick=()=>panel.close();
panel.onclick=event=>{
  if (event.target.closest('a')) panel.close();
  if (event.target!==panel) return;
  const r=panel.getBoundingClientRect();
  if(event.clientX<r.left || event.clientX>r.right || event.clientY<r.top || event.clientY>r.bottom)panel.close();
};
function rowLink(l) {
  return `<a class="rowLink ${done(l)?'finished':''}" href="#lesson/${l.id}">
    <span class="num">${done(l)?icon('check'):number(l)}</span>
    <span><strong>${l.title}</strong><small>${l.goal}</small></span>
    <span class="duration">${done(l)?'已通过':l.minutes+' 分钟'}</span>${icon('next')}</a>`;
}
function catalog(version) {
  showDialog('查找课程与操作',`<input id="search" type="search" aria-label="查找课程或操作" placeholder="输入课号或操作，如故障注入、变轨、复评" autocomplete="off">
    <p id="matches" role="status"></p><div id="found"></div>`);
  const input=$('search');
  if(version)input.value='V'+version;
  const filter=()=>{
    const words=input.value.trim().toLowerCase().split(/\s+/);
    const contains=text=>words.every(word=>text.toLowerCase().includes(word));
    const hits=lessons.filter(l=>{
      const haystack=[number(l),group(l).name,'v'+group(l).version,l.title,l.goal,l.question,l.why,l.locate,labs[l.lab].steps.join(' ')].join(' ');
      return contains(haystack);
    });
    const workspace=v=>tracks.find(t=>t.version===v).name;
    const paths=shortcuts.filter(([v,...parts])=>contains(['v'+v,workspace(v),...parts].join(' ')));
    $('matches').textContent=hits.length+paths.length?`${hits.length} 课　·　${paths.length} 条操作速查`:'没有找到。换一个操作名或课号试试。';
    const recipes=paths.map(([v,title,path,explanation])=>`<details class="recipe">
      <summary>${title}<small>${workspace(v)}</small></summary>
      <p>${path}</p><p class="muted">${explanation}</p>
      ${offline?'':`<a href="workbench-v${v}.html" target="_blank" rel="noopener">打开${workspace(v)} ${icon('external')}</a>`}
    </details>`).join('');
    const links=hits.map(rowLink).join('');
    $('found').innerHTML=(version || !hits.length) ? recipes+links : links+recipes;
  };
  input.oninput=filter;
  input.onkeydown=e=>{
    if(e.key!=='Enter'||e.isComposing)return;
    const first=$('found').querySelector('summary,a.rowLink');
    first?.click();
    if(first?.isConnected)first.focus();
  };
  filter();
  if(!version)input.focus();
}
$('catalog').onclick=()=>catalog();
document.addEventListener('keydown',e=>{
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase()==='k' && !e.isComposing) {
    e.preventDefault(); catalog();
  }
});
const guidePages = [
  ['satellite','选一个真实任务','第一次使用可以从整星的 60 秒离线仿真开始。课程不锁顺序，按 Ctrl K 搜索课号或操作名。'],
  ['pin','用原始帧找答案','先猜结果，再点曲线或拖游标。用「固定对照」保留一个时刻，移到另一帧看变化。选好答案后点「核对结果」。'],
  ['bulb','卡住时看提示','灯泡给出观察方法，眼睛展开参考解法。每课还有一道「举一反三」。查看解法和做延伸题不会改写成绩。'],
  ['external','去工作台跟着做',offline
    ? '这个文件自带归档样例。要自己跑一次，请启动简版工作台，点顶栏的书本图标，从相应课程进入「跟着做」。换电脑前可以导出进度。'
    : '点「跟着做」会打开工作台并标出按钮，由你决定是否提交运行。多课可以共用一次实操，完成后会显示「再次跟练」。换电脑前可以导出进度。']
];
function tour(index=0) {
  const [symbol,title,description]=guidePages[index];
  const last=index===guidePages.length-1;
  showDialog('快速上手',`<div class="tourTrack">${guidePages.map((_,i)=>`<i class="${i<=index?'lit':''}"></i>`).join('')}</div>
    <div class="tourStep" aria-live="polite"><h3>${icon(symbol)}${title}</h3><p>${description}</p></div>
    <div class="buttons"><button id="back">${index?'上一步':'跳过'}</button><span>${index+1} / ${guidePages.length}</span>
    <button id="forward" class="primary">${last?'完成':'下一步'}${icon(last?'check':'next')}</button></div>`);
  $('back').onclick=()=>index?tour(index-1):panel.close();
  $('forward').onclick=()=>last?panel.close():tour(index+1);
  $('forward').focus();
}
$('tour').onclick=()=>tour();

function records() {
  const allLabs=Object.keys(labs).filter(isPracticed);
  const hasNotes=lessons.filter(l=>state.drafts[l.id]?.note?.trim());
  showDialog('学习记录',`<div class="recordSummary"><strong>${state.completed.length} / ${lessons.length} 课通过</strong>
      <span>工作台实操 ${allLabs.length} / ${Object.keys(labs).length}</span></div>
    <progress aria-label="练习通过数" value="${state.completed.length}" max="${lessons.length}"></progress>
    <p>${persistent?'进度和笔记保存在当前浏览器。换端口、浏览器或文件位置前，可先导出。':'当前仅在本页保留进度，关闭前请导出。'}</p>
    <div class="buttons"><button id="export">导出记录</button><button id="import">合并记录</button>
    <input type="file" id="backup" hidden accept=".json,application/json"></div><p role="status" id="backupState"></p>
    <h3>已完成的实操</h3><p>${allLabs.map(k=>labs[k].name).join('、')||(offline?'离线版用于样例练习。启动简版工作台后，从书本图标进入「跟着做」。':'还没有完成实操。点课程中的「跟着做」开始。')}</p>
    <h3>我的笔记</h3><div id="notes"></div>
    <h3>已通过的练习</h3>${lessons.filter(done).map(rowLink).join('')||'<a href="#lesson/first">从第一课开始</a>'}`);
  if(!hasNotes.length)$('notes').textContent='在每一课的「记笔记」里写下观察。';
  hasNotes.forEach(l=>{
    const link=document.createElement('a'), note=document.createElement('p');
    link.href='#lesson/'+l.id;
    link.textContent=number(l)+' '+l.title;
    note.textContent=state.drafts[l.id].note;
    $('notes').append(link,note);
  });
  $('export').onclick=()=>{
    const snapshot={...state,format:'sat-course-1',practiced:allLabs};
    const a=document.createElement('a');
    a.download='卫星仿真学习记录.json';
    a.href=URL.createObjectURL(new Blob([JSON.stringify(snapshot,null,2)],{type:'application/json'}));
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),5000);
  };
  $('import').onclick=()=>$('backup').click();
  $('backup').onchange=async e=>{
    const file=e.target.files[0];
    if(!file)return;
    try {
      if(file.size>1024*1024)throw Error();
      const raw=JSON.parse(await file.text());
      if(raw?.format!=='sat-course-1' || !Array.isArray(raw.completed) || !raw.drafts || typeof raw.drafts!=='object')throw Error();
      const other=sanitize(raw);
      for(const field of ['completed','practiced'])state[field]=[...new Set([...state[field],...other[field]])];
      state.last ||= other.last;
      for(const [id,d] of Object.entries(other.drafts)){
        if(!state.drafts[id])state.drafts[id]=d;
        else if(!state.drafts[id].note?.trim())state.drafts[id].note=d.note;
      }
      save();
      panel.close();
      render();
      records();
      $('backupState').textContent='已合并通过记录并保留本机已有笔记。';
    }catch{
      e.target.value='';
      if($('backupState'))$('backupState').textContent='无法读取，请选择本教程导出的学习记录 JSON。';
    }
  };
}
$('records').onclick=records;
function labCaption(name,text) {
  return isPracticed(name)?icon('check')+'再次跟练':text+icon('external');
}
// The workbench runs in another tab. Only change the matching link, preserving
// the current chart cursor, selected answer and any unfinished notes.
window.addEventListener('storage',event=>{
  if(event.newValue!=='done')return;
  for(const link of document.querySelectorAll('a[data-lab]')) {
    const name=link.dataset.lab;
    if(event.key==='sat.tutorial.lab.'+name)link.innerHTML=labCaption(name,'跟着做');
  }
});
function liveLink(lesson,text,style='primary') {
  if(offline)return `<button class="${style}" data-show-steps>查看操作步骤 ${icon('list')}</button>`;
  const lab=labs[lesson.lab];
  return `<a class="button ${style}" data-lab="${lesson.lab}" target="_blank" rel="noopener"
    href="workbench-v${lab.version}.html?practice=${lesson.lab}${lab.entry||''}">${labCaption(lesson.lab,text)}</a>`;
}
function steps(lesson) {
  const lab=labs[lesson.lab];
  const related=lessons.filter(l=>l.lab===lesson.lab);
  const reuse=related.length>1
    ? `<p>第 ${number(related[0])}～${number(related.at(-1))} 课共用一组实操，无需逐课重跑。</p>`:'';
  return `${reuse}<ol class="how">${lab.steps.map(v=>`<li>${v}</li>`).join('')}<li>${lesson.locate}</li></ol>
    <p class="muted">${offline?'这是离线教程。要在真实页面跟练，请启动简版工作台，在「'+group(lesson).name+'」页点书本图标。':'实操在新标签页打开。只有你点击运行才会提交任务，生成的记录会保存在当前服务。'}</p>`;
}
function lessonGroup(track) {
  const list=courseFor(track);
  return `<section class="group" aria-label="${track.name}课程">
    <div class="titleLine"><h2>${track.name}</h2><span>${list.filter(done).length} / ${list.length} 课通过</span></div>
    <div class="groupIntro"><p>${track.intro}</p><button id="paths">${icon('list')}操作速查</button></div>
    ${list.map(rowLink).join('')}</section>`;
}
function home(selected) {
  const all=!selected;
  const recent=byId(state.last);
  const list=courseFor(selected || (recent?group(recent):tracks[0]));
  const pick=list.includes(recent) && !done(recent) ? recent :
    list.find(l=>!done(l)) || (all && lessons.find(l=>!done(l))) || list[0];
  const track=group(pick);
  const first=(!state.last || (selected && group(recent)!==track)) && !done(pick);
  const lead=all && first?'第一次仿真，从这里开始':pick.title;
  const detail=all && first?'用一段 60 秒的整星记录，学会创建任务、检查配置和回放遥测。':pick.goal;
  document.title='卫星仿真教程 · '+track.name;
  root.innerHTML=`<section class="hero">
      <div class="lead">
        <div class="eyeline">${group(pick).name}<i></i>第 ${number(pick)} 课<i></i>${pick.minutes} 分钟</div>
        <h1 tabindex="-1">${lead}</h1>
        <p>${detail}</p>
        <div class="buttons">
          <a href="#lesson/${pick.id}" class="button primary">${done(pick)?'复习本课':first?'开始练习':'继续学习'}${icon('next')}</a>
          ${liveLink(pick,'跟着做','secondary')}
        </div>
      </div>
      <div class="heroArt" aria-hidden="true"></div>
    </section>
    <div class="contents">
      <aside class="topics">
        <div class="titleLine"><h2>课程目录</h2><span>${state.completed.length} / ${lessons.length}</span></div>
        <progress aria-label="全部课程进度" value="${state.completed.length}" max="${lessons.length}"></progress>
        <nav aria-label="按工作区选课">${tracks.map(t=>{
          const items=courseFor(t);
          return `<a href="#v${t.version}"${t===track?' aria-current="page"':''}>${icon(t.icon)}${t.name}<span>${items.filter(done).length}/${items.length}</span></a>`;
        }).join('')}</nav>
        <button id="quick">${icon('help')}快速上手</button>
      </aside>
      ${lessonGroup(track)}
    </div>`;
  $('quick').onclick=()=>tour();
  $('paths').onclick=()=>catalog(track.version);
  const button=root.querySelector('[data-show-steps]');
  if(button)button.onclick=()=>showDialog(labs[pick.lab].name,steps(pick));
}
const format=(n,d=2)=>n==null?'—':(Math.abs(n)<0.5*10**-d?0:n).toFixed(d);
const sign=(n,d=2)=>(n>=0.5*10**-d?'+':'')+format(n,d);
function metric(value,unit) {
  return value==='—' ? value : value+(['°','%'].includes(unit)?'':' ')+unit;
}
function point(view,row) {
  return view.samples?'样本 '+row.x:row.x.toLocaleString('zh-CN',{maximumFractionDigits:2})+' s';
}
function facts(view,row){
  const results=[];
  if(view.key==='edge'||view.key==='capture'){
    results.push(({lost:'分步恢复',confirming:'合格计时中',locked:'已重新捕获'})[row.status]);
    results.push('区间最近 '+format(row.nearest,2)+' m');
  }
  if(view.key==='twin')results.push('有效样本 '+row.samples);
  if(view.key==='bus' && view.series[0][0]==='store')results.push('下传 '+format(row.down,0)+' Mbit/s');
  if(view.key==='attitude'&&view.log)results.push('角速度 · 传统 '+format(row.refRate,5)+'°/s','PPO '+format(row.ppoRate,5)+'°/s');
  if(view.key==='same'||view.key==='drift')results.push('距离变化率 '+format(row.speed,4)+' m/s');
  return results;
}

// Only connect samples with a time axis. Each seed is its own category.
function buildPlot(view, setIndex) {
  const svg=$('plot'), {rows,series,samples,limit}=view, height=222;
  const values=rows.flatMap(row=>series.map(([k])=>row[k])).filter(Number.isFinite);
  if(limit!==undefined)values.push(limit);
  const scale=value=>view.log?Math.log10(Math.max(value,1e-6)):value;
  let lo=scale(Math.min(...values)), hi=scale(Math.max(...values));
  const pad=hi-lo < 1e-7?0.001:(hi-lo)*0.10;
  lo-=pad;
  hi+=pad;
  if(samples){lo=Math.min(lo,0);hi=Math.max(hi,0);}
  let width,left,span;
  const px=index=>left+span*(samples?(index+0.5)/rows.length:index/(rows.length-1));
  const py=value=>height-28-(height-48)*(scale(value)-lo)/(hi-lo);
  const base=10**Math.floor(Math.log10((hi-lo)/5));
  const interval=view.log?1:base*[1,2,2.5,5,10].find(n=>n*base>=(hi-lo)/5);
  const ticks=[];
  for(let k=Math.ceil(lo/interval);k<=Math.floor(hi/interval);k++){
    ticks.push(+((view.log?10**k:k*interval).toPrecision(9)));
  }
  function draw(){
    width=Math.max(210,Math.round(svg.getBoundingClientRect().width));
    left=Math.max(width<350?35:48,...ticks.map(v=>String(v).length*7+10));
    span=width-left-14;
    svg.setAttribute('viewBox',`0 0 ${width} ${height}`);
    const items=[];
    for(const n of ticks){
      const y=py(n);
      items.push(`<path class="grid" d="M${left} ${y}h${span}"/><text x="${left-7}" y="${y+4}" text-anchor="end">${n}</text>`);
    }
    if(samples) {
      items.push(`<path class="axis" d="M${left} ${py(0)}h${span}"/>`);
      const w=span/rows.length;
      rows.forEach((row,i)=>{
        series.forEach(([key],j)=>{
          const y=py(row[key]);
          items.push(`<rect x="${px(i)+(j-1)*w*.36+1}" y="${Math.min(y,py(0))}" width="${w*.36-1}" height="${Math.abs(py(0)-y)}" class="c${j} bar"/>`);
        });
        if(w>33 || i===0 || i===rows.length-1 || (i%2===0&&i<rows.length-2))items.push(`<text x="${px(i)}" y="${height-6}" text-anchor="middle">${row.x}</text>`);
      });
    }else{
      items.push(`<text x="${left}" y="${height-6}">${point(view,rows[0])}</text><text x="${width-14}" y="${height-6}" text-anchor="end">${point(view,rows.at(-1))}</text>`);
      if(limit!==undefined){
        const y=py(limit);
        items.push(`<path d="M${left} ${y}h${span}" class="limit"/><text class="warn" x="${left+4}" y="${y-6}">门限 ${metric(String(limit),view.unit)}</text>`);
      }
      series.forEach(([key],j)=>{
        let d='',markers='';
        rows.forEach((row,i)=>{
          if(row[key]===null)return;
          const x=px(i).toFixed(2), y=py(row[key]).toFixed(2);
          d+=d===''?'M'+x+' '+y:view.stairs?'H'+x+'V'+y:'L'+x+' '+y;
          if(rows.length<=26)markers+=`<circle class="c${j} dot" cx="${x}" cy="${y}" r="2.6"/>`;
        });
        items.push(`<path class="c${j} curve" d="${d}"/>${markers}`);
      });
    }
    items.push('<g id="marks"></g>');
    svg.innerHTML=items.join('');
  }
  function mark(index,pinned) {
    const tick=i=>`M${px(i)} 12V${height-27}`;
    let marks=pinned===null?'':`<path class="pinned" d="${tick(pinned)}"/>`;
    if(samples)marks+=`<rect x="${px(index)-span/rows.length*.46}" y="12" width="${span/rows.length*.92}" height="${height-39}" rx="3" class="selectedBar"/>`;
    else {
      marks+=`<path class="cursor" d="${tick(index)}"/>`;
      series.forEach(([key],j)=>{
        const v=rows[index][key];
        if(v!==null)marks+=`<circle cx="${px(index)}" cy="${py(v)}" r="4.5" class="c${j} point"/>`;
      });
    }
    $('marks').innerHTML=marks;
  }
  function seek(e){
    const r=svg.getBoundingClientRect();
    const f=((e.clientX-r.left)*width/r.width-left)/span;
    setIndex(samples?Math.floor(f*rows.length):Math.round(f*(rows.length-1)));
  }
  svg.onpointerdown=e=>{
    if(e.button!==0)return;
    svg.setPointerCapture(e.pointerId);
    seek(e);
  };
  svg.onpointermove=e=>{if(svg.hasPointerCapture(e.pointerId))seek(e);};
  draw();
  return {mark, draw};
}


// Optional one-variable comparisons. Derive values from the same rows shown in the lesson.
function experimentFor(id) {
  if(id==='first')return {
    name:'采样间隔', options:['10 秒','5 秒','20 秒','30 秒'],
    source:'只演算 60 秒内的等间隔采样。包含首尾，不生成新的遥测。',
    compute(i){
      const interval=[10,5,20,30][i];
      const times=Array.from({length:60/interval+1},(_,n)=>n*interval);
      return [`共 ${times.length} 帧`,times.join('、')+' 秒'];
    }
  };
  if(id==='residual')return {
    name:'校准策略', options:['不校准','在线校准'],
    source:'同一孪生任务的两条结果。固定在 10 秒，物理域使用 65 W。',
    compute(i) {
      const r=trace('heatError').rows.at(-1);
      return [`绝对温差 ${format(i?r.fitError:r.baseError,5)} °C`,
        `物理域 ${format(r.physical,5)} °C，仿真域 ${format(i?r.simulation:r.base,5)} °C`];
    }
  };
  if(id==='drift')return {
    name:'从星轨道高度', options:['500 km','501 km'],
    source:'切换两次自由飞行的归档。主星均为 500 km，时长均为 600 秒。',
    compute(i){
      const rows=trace(i?'drift':'same').rows;
      const end=rows.at(-1), start=rows[0];
      return [`星距变化 ${sign(end.range-start.range,2)} m`,
        `起点 ${format(start.distance,6)} km，终点 ${format(end.distance,6)} km`];
    }
  };
  if(id==='energy')return {
    name:'姿控策略', options:['传统姿控','PPO 调参'],
    source:'两种策略使用相同的样本 42。比较进入精稳的时刻和整段 180 秒的飞轮耗电。',
    compute(i){
      const r=trace('batch').rows.find(row=>row.x===42);
      return [`飞轮耗电 ${format(i?r.ppoEnergy:r.refEnergy,5)} Wh`,
        `精稳起点 ${format(i?r.ppoTime:r.refTime,1)} 秒`];
    }
  };
  return null;
}

function mountExperiment(id) {
  const trial=experimentFor(id);
  if(!trial)return;
  const host=$('extension');
  host.querySelector('summary').textContent='举一反三 · 改变'+trial.name;
  const box=document.createElement('div');
  box.className='trial';
  box.innerHTML=`<label>${trial.name} <select id="changeOne">${trial.options.map(item=>`<option>${item}</option>`).join('')}</select></label>
    <output for="changeOne"><strong></strong><span></span></output><small>${trial.source}</small>`;
  host.querySelector('summary').after(box);
  const input=box.querySelector('select');
  function compare() {
    const [metric,detail]=trial.compute(input.selectedIndex);
    box.querySelector('strong').textContent=metric;
    box.querySelector('output span').textContent=detail;
  }
  input.onchange=compare;
  compare();
}

let resize;
function lessonPage(l) {
  const track=group(l), lab=labs[l.lab], view=trace(l.view), {rows,samples}=view;
  document.title=l.title+' · 卫星仿真教程';
  const n=lessons.indexOf(l), next=lessons[n+1], prior=lessons[n-1];
  const initial=rows.findIndex(r=>r.x===(l.start??rows[0].x));
  const draft=state.drafts[l.id] ||= {note:''};
  draft.index ??= initial;
  draft.pinned ??= null;
  draft.choice ??= null;
  state.last=l.id;
  save(l.id);
  root.innerHTML=`<div class="breadcrumbs">
    <a href="#v${track.version}">${icon('back')}${track.name}</a>
    <span>第 ${number(l)} 课 / ${lessons.length} 课</span>
    <div class="pageNav">${prior?`<a href="#lesson/${prior.id}">上一课</a>`:''}${next?`<a href="#lesson/${next.id}">下一课</a>`:''}</div>
  </div>
  <section class="lessonIntro"><div><h1 tabindex="-1">${l.title}</h1><p>${l.goal}</p></div>
    <div class="buttons"><button id="instructions">${icon('list')}操作步骤</button>${offline?'':liveLink(l,'跟着做')}</div></section>
  <div class="lab">
    <section class="exerciseIntro" aria-label="练习目标">
      <div class="headerLine"><h2>动手练习</h2><span id="badge"></span></div>
      <p id="task"><span>1</span>${l.task}</p>
    </section>
    <section class="data" aria-label="归档样例练习">
      <div class="dataHead"><h2>${view.title}<small>（${view.unit}）</small></h2>
        <button id="origin" aria-haspopup="dialog" title="样例来源与读图方法">归档样例 ${icon('help')}</button></div>
      <div id="metrics">${view.series.map(([key,label],i)=>`<div class="c${i}"><span><i></i>${label}</span><strong id="v-${key}"></strong><small id="delta-${key}" hidden></small></div>`).join('')}</div>
      <svg id="plot" height="222" role="img" aria-label="${view.title}${view.log?'，对数刻度':''}，用下方游标查看数据"></svg>
      <div class="readingLine"><strong id="readAt"></strong><span id="detail"></span></div>
      <div class="scrubber">
        <button id="previous" aria-label="上一${samples?'组':'帧'}" title="上一${samples?'组':'帧'}">${icon('prevFrame')}</button>
        <input type="range" min="0" max="${rows.length-1}" step="1" id="scrub" aria-label="${samples?'样本选择':'时间游标'}">
        <button id="following" aria-label="下一${samples?'组':'帧'}" title="下一${samples?'组':'帧'}">${icon('nextFrame')}</button>
      </div>
      <div class="editLine">
        <label for="seek">${samples?'种子':'时间（s）'}</label>
        ${samples?`<select id="seek">${rows.map(r=>`<option>${r.x}</option>`).join('')}</select>`:`<input id="seek" type="number" inputmode="decimal" min="${rows[0].x}" max="${rows.at(-1).x}" step="${rows[1].x-rows[0].x}">`}
        <button id="pin" aria-pressed="false">${icon('pin')}<span>固定对照</span></button>
      </div>
      <div id="pinned" hidden></div>
    </section>
    <section class="challenge" aria-label="练习与验收">
      <fieldset><legend><span>2</span>${l.question}</legend>
      ${l.options.map((o,i)=>`<label><input type="radio" name="answer" value="${i}"><span>${o}</span></label>`).join('')}</fieldset>
      <div class="actions"><button id="verify" class="primary">核对结果 ${icon('check')}</button>
        <button id="hint" title="提示" aria-label="提示" aria-expanded="false">${icon('bulb')}</button>
        <button id="answer" title="参考解法" aria-label="参考解法" aria-expanded="false">${icon('eye')}</button>
      </div>
      <div id="feedback" role="status"></div>
      <div id="helpText" hidden></div>
    </section>
  </div>
  <div class="extras">
    <details id="extension"><summary>举一反三</summary><p>${l.extra[0]}</p><details><summary>看解析</summary><p>${l.extra[1]}</p></details></details>
    <details><summary>记笔记</summary><label>本课观察<textarea maxlength="1500" rows="3" id="note" placeholder="记下你改变的条件和观察到的差异"></textarea></label>
    <small id="noteStatus">笔记保存在本浏览器，可在学习记录中导出。</small></details>
  </div>`;
  function showSteps() {
    showDialog(lab.name,steps(l)+(!offline?`<div class="buttons">${liveLink(l,'打开工作台跟着做')}</div>`:''));
  }
  $('instructions').onclick=showSteps;
  $('origin').onclick=()=>showDialog('样例来源与读图方法',`
    <h3>${lab.name}</h3><p>这里读取内置的仿真归档片段。移动游标会选中记录，不会启动实时会话或改动归档。</p>
    <p>${samples?'同一组柱使用同一个评估种子。横轴是分组顺序，种子编号没有时间含义。':
      '每隔 '+(rows[1].x-rows[0].x)+' 秒一帧，曲线连接相邻记录。点击曲线或输入时间会选中最近的原始帧。'+(view.log?'纵轴采用对数刻度，等距离表示相同比值。':'')}</p>
    <p>点「固定对照」保留当前读数。移动后显示当前值减去对照值，点「取消对照」清除。</p>
    <p class="muted">样例编号 ${view.source}${view.key==='drift'&&l.view==='drift'?'，同轨对照 '+window.SatCourseSamples.same.source:''}</p>`);
  $('note').value=draft.note;
  $('note').oninput=e=>{
    draft.note=e.target.value;
    save(l.id);
    $('noteStatus').textContent=persistent?'已保存到本浏览器':'当前仅保留在本页，请导出备份。';
  };
  mountExperiment(l.id);
  connectLesson(l,view,draft,next);
}

function connectLesson(l,view,draft,next){
  const {rows,samples}=view;
  const fixed=() => rows[draft.pinned];
  const target=rows.find(r=>r.x===l.target);
  const plot=buildPlot(view,move);
  const result=$('feedback');
  function update(){
    const row=rows[draft.index], reference=fixed();
    for(const [k] of view.series){
      $('v-'+k).textContent=metric(format(row[k],view.digits),view.unit);
      const delta=$('delta-'+k);
      delta.hidden=!reference;
      if(reference)delta.textContent=reference[k]===null||row[k]===null?'缺少对照值':
        metric(sign(row[k]-reference[k],view.digits),view.unit==='%'?'个百分点':view.unit);
    }
    $('readAt').textContent=point(view,row)+(samples?'':' · 原始帧 #'+row.seq);
    $('detail').textContent=facts(view,row).join('　');
    $('pinned').hidden=!reference;
    $('pin').setAttribute('aria-pressed',String(!!reference));
    $('pin').querySelector('span').textContent=reference?'取消对照':'固定对照';
    $('pinned').textContent=reference?'对照点　'+point(view,reference)+'　·　差值为当前值减对照值':'';
    $('scrub').value=draft.index;
    $('scrub').setAttribute('aria-valuetext',$('readAt').textContent);
    $('seek').value=row.x;
    $('previous').disabled=draft.index===0;
    $('following').disabled=draft.index===rows.length-1;
    $('badge').textContent=done(l)?'已通过':'';
    plot.mark(draft.index,draft.pinned);
  }
  function move(index){
    const pos=Math.max(0,Math.min(rows.length-1,index));
    if(pos!==draft.index){
      draft.index=pos;
      result.textContent='';
      save(l.id);
    }
    update();
  }
  $('previous').onclick=()=>move(draft.index-1);
  $('following').onclick=()=>move(draft.index+1);
  $('scrub').oninput=e=>move(+e.target.value);
  $('seek').onchange=e=>{
    if(e.target.value===''){update();return;}
    const input=Number(e.target.value);
    move(rows.reduce((best,r,i)=>Math.abs(r.x-input)<Math.abs(rows[best].x-input)?i:best,0));
  };
  $('seek').onkeydown=e=>{if(e.key==='Enter')e.target.blur();};
  $('pin').onclick=()=>{
    draft.pinned=fixed()?null:draft.index;
    update(); save(l.id);
  };
  for(const input of root.querySelectorAll('input[name=answer]')){
    input.checked=draft.choice===+input.value;
    input.onchange=()=>{
      draft.choice=+input.value;
      result.textContent='';
      save(l.id);
    };
  }
  function help(id){
    const other=id==='hint'?'answer':'hint';
    const button=$(id), text=$('helpText');
    const on=button.getAttribute('aria-expanded')==='false';
    button.setAttribute('aria-expanded',String(on));
    $(other).setAttribute('aria-expanded','false');
    text.hidden=!on;
    text.textContent=id==='hint'?l.hint:`选中${point(view,target)}，选择「${l.options[l.answer]}」。${l.why}`;
  }
  $('hint').onclick=()=>help('hint');
  $('answer').onclick=()=>help('answer');
  $('verify').onclick=()=>{
    const at=rows[draft.index];
    result.className='retry';
    if(at.x!==target.x){
      const direction=at.x<target.x?'往右':'往左';
      result.textContent=`当前是${point(view,at)}，请把游标${direction}移，先完成第 1 步。`;
    }else if(draft.choice===null)result.textContent='位置正确。请选择一个答案，再核对结果。';
    else if(draft.choice!==l.answer)result.textContent='位置正确，再检查一下判断。'+l.hint;
    else{
      if(!done(l))state.completed.push(l.id);
      save(l.id);
      update();
      $('helpText').hidden=true;
      $('hint').setAttribute('aria-expanded','false');
      $('answer').setAttribute('aria-expanded','false');
      result.className='pass';
      result.innerHTML=`<strong>${icon('check')}核对通过</strong><p>${l.why}</p>
        <a href="${next?'#lesson/'+next.id:'#home'}">${next?'下一课　'+next.title:'回到课程目录'}${icon('next')}</a>`;
    }
  };
  update();
  resize=new ResizeObserver(()=>{
    if(!$('plot'))return;
    plot.draw();
    plot.mark(draft.index,draft.pinned);
  });
  resize.observe($('plot'));
}
function render(){
  resize?.disconnect();
  if(panel.open)panel.close();
  const hash=location.hash.slice(1);
  const lesson=lessons.find(l=>hash==='lesson/'+l.id);
  if(lesson)lessonPage(lesson);
  else home(tracks.find(t=>hash==='v'+t.version));
  window.scrollTo(0,0);
}
window.addEventListener('hashchange',()=>{
  render();
  root.querySelector('h1').focus({preventScroll:true});
});
render();
if(!persistent)notify('当前浏览器未开放本地存储，学习记录可以手动导出。');

})();
