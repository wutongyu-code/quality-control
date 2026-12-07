
/* ─────────────────────────────────────────────────────────────
   状态
   ───────────────────────────────────────────────────────────── */
const S = {
  docId: '', episodes: [], allEpisodes: [], kfSet: new Set(), idx: -1, page: 1,
  phase: 'idle',        // idle | truncating | labeling
  segPhase: 'none',     // none | recording | recorded
  segments: [], selSeg: -1,
  playSeg: -1,          // 正在自动播放的片段下标（到结束时刻自动暂停），-1=无
  theme: '',            // 全局主题（整份 json 仅一个）
  ranges: [], selRange: -1, rangeDraw: null, rangeSeq: 0,  // 划定范围（有效片段内子范围，可重叠）
  hasFrames: true, fps: 30, total: 0,
  exported: false,      // 本回合是否已在服务器存在导出 JSON（删除片段时用于判断是否需要同步）
};
const $ = id => document.getElementById(id);

/* ─────────────────────────────────────────────────────────────
   工具
   ───────────────────────────────────────────────────────────── */
function esc(s){ return String(s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function sb(msg, cls){ const b=$('statusBar'); b.textContent=msg; b.className='status-bar show '+(cls||'info'); }
function hideSb(){ $('statusBar').className='status-bar'; }
function frameAt(t){ return Math.min(S.total, Math.max(1, Math.round(t*S.fps))); }
/* labeling 阶段视频是裁剪后的（帧0=原始帧 a），frameAt 返回的是视频帧；
   划定范围必须把"视频帧时间"换算回"原始帧号"，否则下游 origToVidFrame 会把视频帧当原始帧
   → 整体左移裁剪偏移 a（≈所见"2s 截断"）。vidToOrigFrame 是 origToVidFrame 的严格逆映射（1-based 原始 / 0-based 视频）。 */
function vidToOrigFrame(v){
  v=Math.round(v);
  const segs=S.segments||[];
  if(vidIsFull()) return Math.max(1, v+1);
  if(!segs.length) return Math.max(1, v+1);
  let cum=0;
  for(const s of segs){
    const a=Math.min(s.startFrame,s.endFrame), b=Math.max(s.startFrame,s.endFrame);
    const len=Math.max(0,b-a+1);
    if(v<cum+len) return a+(v-cum);
    cum+=len;
  }
  const last=segs[segs.length-1];
  return Math.max(last.startFrame,last.endFrame);
}
/* 视频内容检测：按 meta fps 折算视频帧数，≈S.total → 视频仍是全长未裁剪（截断尚未重编码）；≈kt → 已是裁剪产物。
   全长→恒等映射，已裁→kt 映射；两种状态下竖线/黄带/回放都落在真实位置。 */
function vidIsFull(){
  const v=$('video');
  if(!v||!v.duration||!(S.fps>0)) return true;
  const vf=Math.round(v.duration*S.fps), tot=S.total||vf;
  return Math.abs(vf-tot)<=Math.max(2,tot*0.02);
}
function effFps(){
  const v=$('video');
  if(!v||!v.duration) return S.fps||0;
  if(vidIsFull()) return S.fps||0;
  const kt=keptTotalFrames();
  return (kt>0)?(kt/v.duration):(S.fps||0);
}
/* 标记与回放必须同一把尺子：origFrameAt(标记) 与 vidTimeOfFrame/vidTimeEnd(回放) 统一用视频真实帧率 kt/duration。
   若标记用 S.fps 而回放用 kt/duration，两者不等时往返映射不闭合 → 点卡片回放比标记点早/晚数帧~1s。 */
function origFrameAt(t){ return vidToOrigFrame(Math.round((t||0)*effFps())); }
/* 视频 HUD：左上角实时显示 视频帧/原始帧/秒数/帧率/保留帧数，方便核验 */
function updateVidHud(){
  const el=$('vidHud'); if(!el) return;
  const v=$('video');
  if(!v||!v.duration){ el.textContent=''; return; }
  const kt=keptTotalFrames(), fps=effFps();
  const tot=vidIsFull()?(S.total||kt):kt;
  const vf=Math.round((v.currentTime||0)*fps);
  const of=origFrameAt(v.currentTime||0);
  el.textContent='帧(视频) '+vf+'/'+tot+' · 帧(原始) '+of+' · t '+v.currentTime.toFixed(2)+'s/'+v.duration.toFixed(2)+'s · fps '+fps.toFixed(2)+'(meta '+Number(S.fps||0).toFixed(2)+') · 段 '+((S.segments&&S.segments.length)||0);
}
setInterval(updateVidHud,100);
function timeOf(f){ return S.fps>0 ? f/S.fps : 0; }
function fmtT(s){ return (Math.round(s*100)/100).toFixed(2)+'s'; }
/* 裁剪后帧空间映射：标注帧号是【原始帧空间】，视频是裁剪后的（只含 valid_segment 并集）。
   keptTotalFrames()=保留集总帧数；origToVidFrame(f)=f 在裁剪视频里的 0-based 帧号（f 之前被保留的帧数）。
   未裁剪 ep（无 valid_segment）→ keptTotal=S.total，映射恒等，行为与旧版一致。 */
function keptTotalFrames(){
  if(!S.segments || !S.segments.length) return S.total || 0;
  let n=0;
  for(const s of S.segments){ const a=Math.min(s.startFrame,s.endFrame), b=Math.max(s.startFrame,s.endFrame); n += Math.max(0, b-a+1); }
  return n;
}
function origToVidFrame(f){
  f=+f||0; const segs=S.segments||[];
  if(vidIsFull()) return Math.min(Math.max(0,f-1), (S.total||0)-1);
  if(!segs.length) return Math.min(Math.max(0,f-1), (S.total||0)-1);
  let n=0;
  for(const s of segs){
    const a=Math.min(s.startFrame,s.endFrame), b=Math.max(s.startFrame,s.endFrame);
    if(f<=a) continue;
    n += Math.max(0, Math.min(f-1, b) - a + 1);
  }
  return n;
}
function vidTimeOfFrame(f){
  const v=$('video');
  const fps=effFps();
  if(v && v.duration>0 && fps>0){ return (origToVidFrame(f)) / fps; }
  return (S.fps>0 ? f/S.fps : 0);
}
/* 帧终点时间：用于"播到 endFrame 自动暂停"的停止边界（含 endFrame 这一帧） */
function vidTimeEnd(f){
  const v=$('video');
  const fps=effFps();
  if(v && v.duration>0 && fps>0){ return (origToVidFrame(f)+1) / fps; }
  return (S.fps>0 ? (f+1)/S.fps : 0);
}
function pctVid(f){ const kt=keptTotalFrames(); return kt>0 ? (origToVidFrame(f)/kt*100) : 0; }
/* 竖线定位：与播放头（prog.value = currentTime/duration）同一时间基准，避免差约 1 帧比例导致错位 */
function timePct(f){
  const v = $('video');
  const kt = keptTotalFrames();
  if(v && v.duration > 0 && kt > 0) return vidTimeOfFrame(f) / v.duration * 100;  // 复用 vidTimeOfFrame，与 seek/播放头严格对齐
  return pctVid(f);  // 无视频回退：纯帧比例
}
function updateEpMetaTrimmed(){
  const ep=S.episodes[S.idx]; if(!ep) return;
  const v=$('video');
  const kt=keptTotalFrames();
  const dur=(v && v.duration) ? v.duration : (ep.camera_duration_s||0);
  const fps=(v && v.duration>0 && kt>0) ? kt/v.duration : S.fps;
  const orig=ep.camera_num_frames||0;
  const trimmed=(kt>0 && kt!==orig);
  $('epMeta').textContent = ep.episode_id+' · '+(ep.collection_type_zh||'-')+
    ' · '+kt+'帧'+(trimmed?'（裁剪后）':'')+' · '+dur.toFixed(2)+'s · fps≈'+fps.toFixed(2)+
    ' · 已标注：'+(ep.label||'无');
}

async function api(url, opts){
  const r = await fetch(url, Object.assign({credentials:'same-origin'}, opts||{}));
  if(r.status===401){ $('loginCard').style.display='block'; throw new Error('not_logged_in'); }
  return r;
}

/* ─────────────────────────────────────────────────────────────
   文档 / 回合
   ───────────────────────────────────────────────────────────── */
async function loadDocs(){
  const r = await api('/api/documents');
  const d = await r.json();
  const list = d.documents || d.docs || [];
  // 支持 ?doc_id= 直达
  const q = new URLSearchParams(location.search).get('doc_id');
  if(q && list.some(x=>(x.doc_id||x.id)===q)){ await selectDoc(q); }
  else if(!q){ sb('未指定文档，请从首页文档列表「进入标注」跳转，或 URL 加 ?doc_id=...','info'); }
}

async function prewarmDoc(){
  // 文档打开即预热：把整文档按 dashboard 顺序入队 worker 后台编译，避免"只点了首尾、中间没编"的乱序观感
  if(!S.docId) return;
  try{
    const r = await fetch('/api/documents/'+encodeURIComponent(S.docId)+'/prewarm_videos', {method:'POST'});
    const d = await r.json().catch(()=>({}));
    if(d.ok && d.enqueued>0){ sb('已加入后台编译队列：'+d.enqueued+' 条（按文档顺序，无需逐条点开）','ok'); }
  }catch(e){ /* 静默：预热失败不应打断标注 */ }
}

async function selectDoc(docId){
  S.docId = docId;
  $('docBadge').textContent = docId;
  $('btnExit').style.display='';          // 选中文档后显示「退出」按钮
  $('filterCard').style.display='block';   // 选中文档后显示回合筛选条
  $('btnPrewarm').style.display='';        // 选中文档后显示「编译本文档全部视频」按钮
  prewarmDoc();  // 打开即预热（fire-and-forget）
  // 进入方式：view=readonly → 纯只读；其余（view=edit / 直接打开 URL / 书签 / 恢复标签页）→ 进文档先问后端。
  // 关键修复：不再依赖 URL 上的 ?assign=1 判断协作模式——
  // 书签/恢复标签页/直输 URL 不带该参数会被独占锁挡死成「被用户编辑中」。
  // 改为进文档先查 /my-assignment：若本人在该文档有协作段 → 走 /claim 认领；
  // 否则 → 走 /lock 抢独占锁。两种模式互斥且各只占其一，逻辑自洽。
  // 之前这里无条件调 /select，它会把 session 强制标成 view_only=True，
  // 导致「保留→否」提交标注时 403 view_only_cannot_annotate，标注进不了库、清理页看不到该文档。
  const q = new URLSearchParams(location.search);
  const view = q.get('view') || 'edit';
  const id = encodeURIComponent(docId);
  let locked = false;
  $('btnTakeover').style.display='none';   // 每次选文档先复位接管按钮
  if(view !== 'readonly'){
    // 进文档先问后端「我有没有被分到协作段」，据此决定走协作认领还是独占锁
    let hasTask = false;
    try{
      const ai = await api('/api/documents/'+id+'/my-assignment');
      const ad = await ai.json().catch(()=>({}));
      hasTask = !!(ai.ok && ad.has_assignment);
    }catch(e){ hasTask = false; }
    if(hasTask){
      // 协作模式：幂等认领自己的段（后端 already_claimed 会把 view_only 置回 False 并恢复 current_doc_id）
      const cr = await api('/api/documents/'+id+'/claim', {method:'POST',
        headers:{'Content-Type':'application/json'}, body:'{}'});
      const cd = await cr.json().catch(()=>({}));
      if(cr.ok && cd.ok){
        locked = true;
        sb('已认领协作段（段 '+((+cd.my_slot||0)+1)+'），可正常标注','ok');
      } else {
        const reason = String(cd.error || cd.status || ('HTTP '+cr.status));
        sb('协作认领失败（'+reason+'），本页为只读模式','err');
        $('btnTakeover').style.display='';
      }
    } else {
      // 独占模式：抢编辑锁
      const lr = await api('/api/documents/'+id+'/lock', {method:'POST'});
      const ld = await lr.json().catch(()=>({}));
      if(lr.ok && ld.ok){ locked = true; }
      else{
        const reason = String(ld.status || ld.error || ('HTTP '+lr.status));
        if(reason.startsWith('locked_by:'))
          sb('文档正被「'+reason.slice(10)+'」编辑锁定，本页为只读模式。可点右上「管理员接管（强制解锁）」抢回编辑权','err');
        else
          sb('未取得编辑锁（'+reason+'），本页为只读模式','err');
        $('btnTakeover').style.display='';   // 只读僵局 → 显示管理员接管按钮
      }
    }
  }
  if(!locked){
    // 只读兜底：仍要 select 以设置 current_doc_id（episodes/视频等接口依赖）
    const r = await api('/api/documents/'+id+'/select', {method:'POST'});
    if(!r.ok){ const e=await r.json().catch(()=>({})); sb('选中文档失败：'+(e.error||r.status),'err'); return; }
  }
  renderCollabPanel();   // C) 进入文档即刷新右上角协作分配浮层
  await loadEpisodes();
}

/* 「退出」：按当前模式依次释放——协作段(/release-slot，未领段时 409 忽略) →
   编辑锁(/release，锁被别人持有时 403 忽略) → 只读本无占用，直接返回。
   两个请求都允许失败（各模式只占其中一种），最后统一回文档列表。 */
$('btnExit').addEventListener('click',async()=>{
  if(!confirm('退出当前模式（编辑/协作/只读）并返回文档列表？')) return;
  const id = S.docId ? encodeURIComponent(S.docId) : '';
  try{ if(id) await api('/api/documents/'+id+'/release-slot',{method:'POST'}); }catch(e){}
  try{ if(id) await api('/api/documents/'+id+'/release',{method:'POST'}); }catch(e){}
  location.href='/';
});

/* 管理员接管：强制解锁被占/僵死的编辑锁 → 立即重新抢锁 → 整页重载进入编辑模式 */
$('btnTakeover').addEventListener('click',async()=>{
  if(!S.docId) return;
  const id=encodeURIComponent(S.docId);
  try{
    const r=await api('/api/documents/'+id+'/admin-unlock',{method:'POST'});
    const d=await r.json().catch(()=>({}));
    if(!r.ok||!d.ok){ sb('接管失败：'+(d.error||('HTTP '+r.status))+'（需管理员账号登录本页）','err'); return; }
    sb('已强制解锁'+(d.prev_holder?('（原持锁：'+d.prev_holder+'）'):'')+'，正在重新抢锁…','ok');
    const lr=await api('/api/documents/'+id+'/lock',{method:'POST'});
    const ld=await lr.json().catch(()=>({}));
    if(lr.ok&&ld.ok){ location.reload(); }
    else sb('重新抢锁失败：'+(ld.status||ld.error||('HTTP '+lr.status)),'err');
  }catch(e){ sb('接管异常：'+e.message,'err'); }
});

async function loadEpisodes(){
  const r = await api('/api/episodes?start=1970-01-01T00:00&end=2099-12-31T23:59');
  const d = await r.json();
  S.allEpisodes = d.episodes || [];   // 全量，筛选在客户端做（每文档回合数少，即时生效）
  S.kfSet = new Set();                // 已导出片段 JSON 的 episode 集合（「已记录片段」筛选依据）
  try{
    const kr = await api('/api/frame/exported-list?doc_id='+encodeURIComponent(S.docId));
    const kd = await kr.json();
    if(kd.ok && Array.isArray(kd.episodes)) S.kfSet = new Set(kd.episodes);
  }catch(e){}
  buildFilterOptions();
  applyFilters();
  updateEndAssign();   // 管理员 + 存在协作任务 → 显示「结束协作」按钮
  renderCollabPanel(); // C) 右上角浮层显示协作分配
}

/* 「结束协作」：仅管理员可见（/my-assignment 的 is_admin 来自后端 ADMIN_ACCOUNTS）。
   点击后清除该文档协作任务（所有人回到独占标注模式），随即抢回编辑锁并整页刷新。 */
async function updateEndAssign(){
  const btn=$('btnEndAssign');
  btn.style.display='none';
  if(!S.docId) return;
  try{
    const r=await api('/api/documents/'+encodeURIComponent(S.docId)+'/my-assignment');
    const d=await r.json();
    if(d.ok && d.has_assignment && d.is_admin) btn.style.display='';
  }catch(e){}
}
$('btnEndAssign').addEventListener('click',async()=>{
  if(!S.docId) return;
  if(!confirm('确定结束「'+S.docId+'」的协作分配？所有段将清除，所有人回到独占标注模式。')) return;
  try{
    const r=await api('/api/documents/'+encodeURIComponent(S.docId)+'/end-assignment',{method:'POST'});
    const d=await r.json().catch(()=>({}));
    if(!r.ok||!d.ok){ sb('结束协作失败：'+(d.error||('HTTP '+r.status)),'err'); return; }
    sb('已结束协作分配，正在抢回编辑锁…','ok');
    const lr=await api('/api/documents/'+encodeURIComponent(S.docId)+'/lock',{method:'POST'});
    if(lr.ok){ location.reload(); }
    else sb('已结束协作，但抢锁失败，请刷新页面重试','err');
  }catch(e){ sb('结束协作异常：'+e.message,'err'); }
});

/* ─────────────────────────────────────────────────────────────
   回合筛选（复刻 8000 站点筛选条）
   ───────────────────────────────────────────────────────────── */
function fillSelect(sel, items){
  const cur = sel.value;
  sel.innerHTML = items.map(o=>'<option value="'+esc(o.v)+'">'+esc(o.t)+'</option>').join('');
  if([...sel.options].some(o=>o.value===cur)) sel.value = cur;   // 保留原选中项
}
function buildFilterOptions(){
  const types=[], seenT={}; const machines={}, collectors={};
  S.allEpisodes.forEach(ep=>{
    const tv=ep.collection_type||'', tt=ep.collection_type_zh||tv;
    if(tv && !seenT[tv]){ seenT[tv]=1; types.push({v:tv, t:tt+(tt!==tv?('（'+tv+'）'):'')}); }
    const m=String(ep.device_id||'').trim(); if(m) machines[m]=1;
    const c=String(ep.collector||'').trim(); if(c) collectors[c]=1;
  });
  fillSelect($('fType'), [{v:'',t:'全部类型'}, ...types]);
  fillSelect($('fLabel'), [{v:'',t:'全部标注'},{v:'seg',t:'已记录片段'},{v:'fail',t:'无可用片段'},{v:'none',t:'未判定'}]);
  fillSelect($('fMachine'), [{v:'',t:'全部机器'}, ...Object.keys(machines).sort().map(v=>({v,t:v}))]);
  fillSelect($('fCollector'), [{v:'',t:'全部采集员'}, ...Object.keys(collectors).sort().map(v=>({v,t:v}))]);
}
/* 协作分配浮层：固定右上角显示各 slot 认领人；未认领显示「未领取」 */
async function renderCollabPanel(){
  const p=$('collabPanel');
  if(!p || !S.docId){ if(p) p.style.display='none'; return; }
  try{
    const r=await api('/api/documents/'+encodeURIComponent(S.docId)+'/my-assignment');
    const d=await r.json();
    if(!d.ok || !d.has_assignment){ p.style.display='none'; return; }
    $('collabDoc').textContent=S.docId;
    $('collabSlots').innerHTML=(d.slots||[]).map(s=>{
      const who=s.claimed_name ? s.claimed_name+'（'+(s.is_mine?'我':'他人')+'）' : '未领取';
      return '<div>段 '+(s.index+1)+' · '+s.count+' 回合：'+who+'</div>';
    }).join('');
    p.style.display='block';
    if(!window.__collabPoll){ window.__collabPoll=setInterval(renderCollabPanel, 15000); } // 跨用户认领状态轻量轮询
  }catch(e){ p.style.display='none'; }
}

function applyFilters(){
  const from=$('fFrom').value, to=$('fTo').value;
  const ty=$('fType').value, lb=$('fLabel').value, ma=$('fMachine').value, co=$('fCollector').value;
  const free=($('fFree').value||'').trim().toLowerCase();
  const t0=from?new Date(from).getTime():-Infinity;
  const t1=to?new Date(to).getTime()+59000:Infinity;   // 到 xx:xx 含该分钟内整分钟
  S.episodes=S.allEpisodes.filter(ep=>{
    const st=ep.start_time?new Date(ep.start_time).getTime():NaN;
    if(isNaN(st) || st<t0 || st>t1) return false;
    if(ty && ep.collection_type!==ty) return false;
    /* 标注三分类（业务语义）：
       已记录片段 = 服务器 Keyframes 下有该 episode 的导出 JSON（且未判不合格）；
       无可用片段 = 判不合格、进清理不合格文档区（label=fail）；
       未判定    = 两者之外、还没质检的 */
    if(lb==='seg'){ if(!S.kfSet.has(ep.episode_id) || ep.label==='fail') return false; }
    else if(lb==='fail'){ if(ep.label!=='fail') return false; }
    else if(lb==='none'){ if(ep.label==='fail' || S.kfSet.has(ep.episode_id)) return false; }
    if(ma && String(ep.device_id||'').trim()!==ma) return false;
    if(co && String(ep.collector||'').trim()!==co) return false;
    if(free){
      const hay=[ep.note,ep.start_time,ep.collection_type_zh,ep.collection_type,
                 ep.device_id,ep.collector,ep.episode_id]
        .map(x=>String(x||'').toLowerCase()).join('\n');
      if(!hay.includes(free)) return false;
    }
    return true;
  });
  S.page=1; S.idx=-1;
  renderPager();
  if(S.episodes.length){
    openEpisode(0);
    sb('筛选出 '+S.episodes.length+' / '+S.allEpisodes.length+' 个回合','ok');
  }else{
    $('viewer').classList.remove('show');
    $('jointCard').style.display='none';
    sb('没有符合筛选条件的回合（共 '+S.allEpisodes.length+' 个）','info');
  }
}
$('fSearch').addEventListener('click',applyFilters);
$('fFree').addEventListener('keydown',e=>{ if(e.key==='Enter') applyFilters(); });
['fType','fLabel','fMachine','fCollector','fFrom','fTo'].forEach(id=>{
  $(id).addEventListener('change',applyFilters);
});

/* ─────────────────────────────────────────────────────────────
   分页
   ───────────────────────────────────────────────────────────── */
function renderPager(){
  const total = Math.max(1, S.episodes.length || 1);
  const cur = Math.min(S.page, total);
  $('pgInfo').textContent = '第 '+cur+' / '+total+' 页（共 '+S.episodes.length+' 条回合，每页 1 回合）';
  $('pgPrev').disabled = cur <= 1;
  $('pgNext').disabled = cur >= total;
  $('pgInput').value = cur;
  $('pgInput').max = total;
  $('pgStrip').innerHTML = buildPageStrip(cur, total);
  document.querySelectorAll('#pgStrip button').forEach(b=>{
    b.addEventListener('click',()=> goPage(+b.dataset.p));
  });
}

function buildPageStrip(cur, total){
  if(total <= 0) return '';
  const pages = [];
  const add = p => { if(p>=1 && p<=total && !pages.includes(p)) pages.push(p); };
  add(1); add(total);
  for(let p=cur-2; p<=cur+2; p++) add(p);
  pages.sort((a,b)=>a-b);
  let html = '';
  let last = 0;
  pages.forEach(p=>{
    if(p - last > 1) html += '<span class="pg-ellipsis">…</span>';
    html += '<button class="'+(p===cur?'pg-cur':'')+'" data-p="'+p+'">'+p+'</button>';
    last = p;
  });
  return html;
}

function goPage(p){
  const total = S.episodes.length;
  if(total <= 0) return;
  if(p < 1) p = 1;
  if(p > total) p = total;
  S.page = p;
  openEpisode(p - 1);
}

$('pgPrev').addEventListener('click',()=> goPage(S.page - 1));
$('pgNext').addEventListener('click',()=> goPage(S.page + 1));
$('pgInput').addEventListener('change',()=>{
  const v = parseInt($('pgInput').value, 10);
  if(!isNaN(v)) goPage(v);
});

/* ─────────────────────────────────────────────────────────────
   打开回合 + 视频
   ───────────────────────────────────────────────────────────── */
let pollTimer=null, pollN=0;
async function openEpisode(i){
  S.idx=i; S.page=i+1; renderPager(); resetSegments();
  const ep=S.episodes[i];
  S.total = ep.camera_num_frames || 0;
  S.fps = (ep.camera_duration_s>0 && ep.camera_num_frames>0)
        ? ep.camera_num_frames/ep.camera_duration_s : 30;
  S.hasFrames = S.total>0;
  S.playSeg=-1; S.playRangeIdx=-1; hideSegOverlay();
  $('viewer').classList.add('show');
  $('epMeta').textContent = ep.episode_id+' · '+(ep.collection_type_zh||'-')+
    ' · '+S.total+'帧 · '+(ep.camera_duration_s||0).toFixed(2)+'s · fps≈'+S.fps.toFixed(2)+
    ' · 已标注：'+(ep.label||'无');
  $('jointCard').style.display='block';
  await loadVideo(ep);
  await loadExported(ep);       // 已导出过的回合 → 还原片段卡片（可点击自动播放 + 显示标签）
  await loadJointCharts(ep);
}

/* 重开已导出回合：从服务器 Keyframes/<doc>/<ep>.json 还原片段。
   ranges 里的 start/end 是帧号，按 fps 换算成播放时刻。
   fps 校正（C-1 重做）：优先用 d.data.fps（前端按真实 video.duration 反推 =
   total_frames/video.duration），修正相机时间戳异常（跨度 66.7h）导致的失真 fps；
   旧文件无 fps、仅带 keyframe+keyframe_time 时回退原反推逻辑（向后兼容）。 */
async function loadExported(ep){
  try{
    const r=await api('/api/frame/exported?doc_id='+encodeURIComponent(S.docId)+
                      '&episode_id='+encodeURIComponent(ep.episode_id));
    const d=await r.json();
    if(!d.ok || !d.exported || !d.data) return false;
    /* C3 格式（2026-09-17）：标注段在 d.data.label[]，主题段在顶层 start/end/theme；
       兼容旧格式 d.data.ranges（平铺或带 sub_ranges 嵌套）。 */
    const flat=[];
    /* 帧基还原：C4 导出为 0-based（frame_base:0）→ 内部统一 1-based（+1）；
       旧文件无 frame_base 字段视为 1-based（+0），新旧都能正确还原 */
    const base=(d.data.frame_base===0)?1:0;
    if(Array.isArray(d.data.valid_segment)){
      /* C4：有效片段区 = valid_segment[]；label[] 是划定范围，下面单独还原成 S.ranges */
      (d.data.valid_segment||[]).forEach(x=>flat.push({start:(+x.start||0)+base, end:(+x.end||0)+base, label:'', theme:''}));
    }else if(Array.isArray(d.data.label)){
      (d.data.label||[]).forEach(x=>flat.push({start:(+x.start||0)+base, end:(+x.end||0)+base, label:x.description||''}));
      if(d.data.theme){
        flat.push({start:(+d.data.start||0)+base, end:(+d.data.end||0)+base, label:'', theme:d.data.theme});
      }
    }else{
      const rs=Array.isArray(d.data.ranges)?d.data.ranges:[];
      if(!rs.length) return false;
      /* 兼容旧嵌套文件：某项带非空 sub_ranges 时只取其子片段（丢弃父段包装），
         避免父段被当成「片段1」多出一张重叠卡片。 */
      rs.forEach(top=>{
        if(Array.isArray(top.sub_ranges) && top.sub_ranges.length)
          top.sub_ranges.forEach(x=>flat.push(x));
        else flat.push(top);
      });
    }
    if(!flat.length) return false;
    // fps calibration (C-1 redo): prefer stored d.data.fps (real video.duration derived);
    // fall back to keyframe/keyframe_time only for legacy files that lack fps.
    let fps=S.fps;
    const stored=+(d.data.fps||0);
    if(stored>0.1 && stored<2000){ fps=stored; }
    else{
      const kf=+d.data.keyframe||0, kt=+(d.data.keyframe_time||0);
      if(kf>0 && kt>0){
        const f2=kf/kt;
        if(f2>0.5) fps=f2;
      }
    }
    const tOf=f=> fps>0 ? f/fps : 0;
    S.segments=flat.map(x=>{
      const sf=+x.start||0, ef=+x.end||0;
      return {startFrame:sf, endFrame:ef, startT:tOf(sf), endT:tOf(ef),
              label:x.label||'', theme:x.theme||''};
    }).sort((a,b)=>a.startFrame-b.startFrame);   // 按起始帧排序，主题段归位到时间轴
    /* C4：还原划定范围 label[] → S.ranges，按起点帧落在哪个有效片段内挂到该片段下一级 */
    if(Array.isArray(d.data.valid_segment)){
      S.ranges=(d.data.label||[]).map((x,i)=>{
        const sf=(+x.start||0)+base, ef=(+x.end||0)+base;
        let segIdx=S.segments.findIndex(s=>sf>=s.startFrame&&sf<=s.endFrame);
        if(segIdx<0) segIdx=0;
        return {segIndex:segIdx, startFrame:sf, endFrame:ef, startT:tOf(sf), endT:tOf(ef),
                desc:x.description||''};   // description 字段=框内标签（旧文件里的自动名会显示为标签）
      });
      S.rangeSeq=S.ranges.length; S.selRange=-1; S.rangeDraw=null;
      if(d.data.theme && S.segments.length) S.segments[0].theme=d.data.theme;   // 主题挂回第一个有效片段显示
    }
    /* fps 校正说明：新文件已无 keyframe/keyframe_time，只能用 S.fps；
       旧文件若仍带 keyframe + keyframe_time，则用其反推真实 fps
       （相机时间戳异常时 fps 会失真，不校正片段会对不上视频） */

    S.selSeg=0; S.phase='labeling'; S.segPhase='recorded'; S.exported=true;
    renderClip();
    $('btnInject').disabled=false;   // 可重新注入标签
    $('btnRange').disabled=false;    // 已导出回合进入 labeling，可直接划定范围
    $('btnExport').disabled=false;   // 可覆盖导出
    $('btnTruncate').disabled=false;
    sb('已从服务器载入本回合已导出的 '+S.segments.length+' 个片段'+
       '：点片段卡片自动播放该区间，播放时视频顶部显示该片段标签','ok');
    return true;
  }catch(e){ return false; }
}

function videoUrl(ep){
  const cid = encodeURIComponent(ep.collection_id || S.docId);
  const eid = encodeURIComponent(ep.episode_id);
  return '/api/video/'+cid+'/'+eid+'/merged?doc='+encodeURIComponent(S.docId);
}

async function loadVideo(ep){
  const v=$('video'), ph=$('vph');
  v.removeAttribute('src'); v.load(); ph.style.display='flex';
  $('prog').style.display='none';
  S.playSeg=-1; hideSegOverlay();
  if(pollTimer){ clearTimeout(pollTimer); pollTimer=null; }
  pollN=0;
  const url = videoUrl(ep);
  await probe(url);
}

async function probe(url){
  const ph=$('vph'), v=$('video');
  let st=0;
  try{
    const r=await fetch(url,{headers:{Range:'bytes=0-1'},credentials:'same-origin'});
    st=r.status;
  }catch(e){ st=0; }
  if(st===200||st===206){
    ph.style.display='none'; v.src=url;
    $('prog').style.display='block';
    S.hasFrames=true;
    $('btnTruncate').disabled=false;
  }else if(st===202){
    S.hasFrames=false;
    ph.innerHTML='该 episode 正在后台编码，请稍候自动刷新…（'+(++pollN)+'/40）';
    if(pollN<40){ pollTimer=setTimeout(()=>probe(url),4000); }
    else { ph.innerHTML='编码超时，请稍后手动重试'; }
  }else if(st===404){
    S.hasFrames=false;
    ph.innerHTML='该 episode 无相机录像';
    $('btnTruncate').disabled=false;
  }else{
    S.hasFrames=false;
    ph.innerHTML='视频载入失败（HTTP '+st+'）';
    $('btnTruncate').disabled=true;
  }
}

/* ─────────────────────────────────────────────────────────────
   播放器 → 时间/帧
   ───────────────────────────────────────────────────────────── */
$('video').addEventListener('timeupdate',()=>{
  const v=$('video');
  if(v.duration) $('prog').value=Math.round(v.currentTime/v.duration*1000);
  /* 片段自动播放：走到片段结束时刻即暂停（拖进度条手动 seek 时会被置 -1） */
  if(S.playSeg>=0){
    const s=S.segments[S.playSeg];
    if(!s){ S.playSeg=-1; }
    else{
      const a=vidTimeOfFrame(s.startFrame), b=vidTimeEnd(s.endFrame);
      if(b>a && v.currentTime>=b-0.02){ v.pause(); try{ v.currentTime=b; }catch(e){} S.playSeg=-1; }
    }
  }
  /* 划定范围(description)自动播放：同片段逻辑，到终点暂停 */
  if(S.playRangeIdx>=0){
    const r=S.ranges[S.playRangeIdx];
    if(!r){ S.playRangeIdx=-1; }
    else{
      const a=vidTimeOfFrame(r.startFrame), b=vidTimeEnd(r.endFrame);
      if(b>a && v.currentTime>=b-0.02){ v.pause(); try{ v.currentTime=b; }catch(e){} S.playRangeIdx=-1; }
    }
  }
  updateSegOverlay();
  updateCursorFromVideo();
});
/* prog.max 固定为 1000（千分比刻度），不再按 duration 覆盖 —— 曾因此导致白条与播放进度错位 */
$('prog').addEventListener('input',e=>{
  const v=$('video');
  S.playSeg=-1; S.playRangeIdx=-1;   // 手动拖动 = 取消片段/范围自动播放
  if(v.duration) v.currentTime = (e.target.value/1000) * v.duration;  // 千分比 → 秒
});
$('video').addEventListener('loadedmetadata', updateEpMetaTrimmed);

/* ─────────────────────────────────────────────────────────────
   片段标签浮层 + 片段自动播放
   ───────────────────────────────────────────────────────────── */
/* 返回播放时刻 t 落在哪个片段内（含端点），不在任何片段内返回 -1 */
function segAt(t){
  for(let i=0;i<S.segments.length;i++){
    const s=S.segments[i];
    const a=vidTimeOfFrame(s.startFrame), b=vidTimeEnd(s.endFrame);
    if(t>=a-1e-6 && t<=b+1e-6) return i;
  }
  return -1;
}
/* 播放位置在某片段区间内且该片段已注入标签 → 视频顶部显示标签 */
function updateSegOverlay(){
  const v=$('video'), ov=$('segOverlay');
  if(!ov) return;
  if(!v || !v.duration || v.paused===undefined){ ov.classList.remove('show'); return; }
  const i=segAt(v.currentTime);
  const s=(i>=0)?S.segments[i]:null;
  if(s && (s.label || s.theme)){ $('segOverlayTag').textContent = s.label || ('★ '+s.theme); ov.classList.add('show'); }
  else ov.classList.remove('show');
}
function hideSegOverlay(){ const ov=$('segOverlay'); if(ov) ov.classList.remove('show'); }
/* 点击片段卡片：从「截断开始」播到「截断结束」后自动暂停 */
function playSegment(i){
  const s=S.segments[i]; if(!s) return;
  S.selSeg=i; S.playRangeIdx=-1; renderClip();
  const v=$('video');
  const a=vidTimeOfFrame(s.startFrame), b=vidTimeEnd(s.endFrame);
  const go=()=>{
    try{ v.currentTime=a; }catch(e){}
    S.playSeg=i;
    const p=v.play(); if(p&&p.catch) p.catch(()=>{});
    updateSegOverlay();
  };
  if(v.readyState>=1) go();
  else v.addEventListener('loadedmetadata',go,{once:true});
  sb('▶ 播放片段 '+(i+1)+'：'+fmtT(a)+' → '+fmtT(b)+((s.label||s.theme)?' ｜ '+(s.label||('★ '+s.theme)):''),'info');
}
/* 点击 description 卡 → 从 startFrame 播放到 endFrame 自动暂停（与片段卡同机制） */
function playRange(ri){
  const r=S.ranges[ri]; if(!r) return;
  S.selRange=ri; S.playSeg=-1; renderClip();
  const v=$('video');
  const a=vidTimeOfFrame(r.startFrame), b=vidTimeEnd(r.endFrame);
  const go=()=>{
    try{ v.currentTime=a; }catch(e){}
    S.playRangeIdx=ri;
    const p=v.play(); if(p&&p.catch) p.catch(()=>{});
  };
  if(v.readyState>=1) go();
  else v.addEventListener('loadedmetadata',go,{once:true});
  sb('▶ 播放 description'+(ri+1)+'：'+fmtT(a)+' → '+fmtT(b)+((r.desc)?' ｜ '+r.desc:''),'info');
}

/* ─────────────────────────────────────────────────────────────
   关节折线图（复刻 8000 dashboard）
   ───────────────────────────────────────────────────────────── */
const GROUP_COLORS = ['#2563eb','#16a34a','#d97706','#7c3aed','#0891b2','#db2777','#0d9488','#ca8a04'];
const JOINT_COUNT = 25;
const JOINT_NAMES = [
  '底盘线速度','底盘角速度',
  '左拇指','左食指','左中指','左无名指','左小指',
  '右无名指','右食指','右中指','右拇指','右小指',
  '左臂J1(肩偏航)','左臂J2(肩俯仰)','左臂J3(肘俯仰)','左臂J4(腕俯仰)','左臂J5(腕偏航)',
  '右臂J1(肩偏航)','右臂J2(肩俯仰)','右臂J3(肘俯仰)','右臂J4(腕俯仰)','右臂J5(腕偏航)',
  '头颈','膝','臀'
];
function jointLabel(key){
  const i = parseInt(key.replace(/[^0-9]/g,''),10);
  if(!isNaN(i) && JOINT_NAMES[i]) return JOINT_NAMES[i];
  return 'J' + (isNaN(i) ? key : i);
}
function listJointColumns(data){
  if(!data || !data.length) return [];
  const keys = Object.keys(data[0]).filter(k => k !== 't');
  // 2026-09-17 大D：右拇指/右无名指 只对换折线图（数据源），名字/卡位/颜色不动。
  // ⚠️ 必须按关节号换源：keys 是字典序（j10 排在 j2 前），数组下标≠关节号，禁用下标换源。
  const JOINT_SWAP = {7:10, 10:7};
  return keys.slice(0, JOINT_COUNT).map((k, idx)=>{
    const n = parseInt(k.replace(/[^0-9]/g,''),10);
    const src = (JOINT_SWAP[n] !== undefined) ? JOINT_SWAP[n] : n;
    const srcKey = keys.find(x => parseInt(x.replace(/[^0-9]/g,''),10) === src) || k;
    return {key:srcKey, name: jointLabel(k), color: GROUP_COLORS[idx % GROUP_COLORS.length]};
  });
}
function cssId(s){ return String(s).replace(/[^a-zA-Z0-9_-]/g,'_'); }

// 光标竖线插件
if(typeof Chart !== 'undefined'){
  Chart.register({
    id:'cursorLine',
    afterDatasetsDraw(chart){
      if(!chart.options.plugins || !chart.options.plugins.cursorLine) return;
      if(!viewerState || viewerState.currentX === undefined) return;
      const xAxis = chart.scales.x;
      if(!xAxis) return;
      const x = xAxis.getPixelForValue(viewerState.currentX);
      if(isNaN(x)) return;
      const {top, bottom} = chart.chartArea || {};
      if(top===undefined || bottom===undefined) return;
      const ctx = chart.ctx;
      ctx.save();
      ctx.beginPath();
      ctx.strokeStyle = 'rgba(239, 68, 68, 0.75)';
      ctx.lineWidth = 1.5;
      ctx.moveTo(x, top);
      ctx.lineTo(x, bottom);
      ctx.stroke();
      ctx.restore();
    }
  });
}

const _jointsCache = {};
let viewerState = {charts:[], data:null, key:null, currentX:0};

async function getEpisodeJoints(collectionId, episodeId){
  const cacheKey = collectionId + '::' + episodeId;
  if(_jointsCache[cacheKey]) return _jointsCache[cacheKey];
  try{
    const r = await fetch('/api/joints/'+encodeURIComponent(collectionId)+'/'+encodeURIComponent(episodeId), {cache:'no-store'});
    if(!r.ok) throw new Error(r.status);
    const d = await r.json();
    if(d.joints && d.joints.length){ _jointsCache[cacheKey]=d.joints; return d.joints; }
  }catch(e){ console.warn('关节数据加载失败', e); }
  return null;
}

async function loadJointCharts(ep){
  const key = (ep.collection_id || S.docId) + '::' + ep.episode_id;
  clearJointCharts();
  viewerState = {charts:[], data:null, key, currentX:0};
  const grid = $('jcGrid');
  grid.innerHTML = '<div class="empty">加载关节数据中…</div>';
  const data = await getEpisodeJoints(ep.collection_id || S.docId, ep.episode_id);
  if(viewerState.key !== key) return;
  if(!data || !data.length){
    grid.innerHTML = '<div class="empty">该回合关节数据缺失</div>';
    return;
  }
  viewerState.data = data;
  renderJointCharts(data, key);
}

function clearJointCharts(){
  try{ if(viewerState.charts) viewerState.charts.forEach(c=>{try{c.chart.destroy();}catch(e){}}); }catch(e){}
}

function renderJointCharts(data, key){
  const grid = $('jcGrid');
  grid.innerHTML = '';
  const cols = listJointColumns(data);
  if(!cols.length){ grid.innerHTML='<div class="empty">该回合无关节列可绘</div>'; return; }
  const charts = [];
  cols.forEach(({key:k, color, name})=>{
    try{
      const cell = document.createElement('div'); cell.className='jc-cell';
      const valSpanId = 'jcv-'+cssId(key)+'-'+cssId(k);
      cell.innerHTML = '<div class="ctop"><span class="jname" title="'+esc(name)+'">'+esc(name)+'</span><span class="vals" id="'+valSpanId+'">—</span></div>'+
        '<div class="cchart"><canvas></canvas></div>';
      grid.appendChild(cell);
      const ctx = cell.querySelector('canvas').getContext('2d');
      const _vals = data.map(p => (p[k]===undefined ? null : +p[k])).filter(v => v !== null && !isNaN(v));
      let _yMin, _yMax;
      if(_vals.length){
        const _lo = Math.min.apply(null, _vals), _hi = Math.max.apply(null, _vals);
        const _pad = Math.max((_hi - _lo) * 0.15, Math.abs(_hi) * 0.05, 1e-6);
        _yMin = _lo - _pad; _yMax = _hi + _pad;
      }
      const yScale = {ticks:{maxTicksLimit:3,font:{size:8},color:'#9aa'},grid:{color:'rgba(0,0,0,0.04)'}};
      if(_yMin !== undefined){ yScale.suggestedMin = _yMin; yScale.suggestedMax = _yMax; }
      const chart = new Chart(ctx,{
        type:'line',
        data:{datasets:[{label:name, data:data.map((p,i)=>({x:i, y:(p[k]===undefined?null:+p[k])})), borderColor:color, borderWidth:1.5, pointRadius:data.map(()=>0), pointHoverRadius:0, tension:0.35, fill:false}]},
        options:{responsive:true,maintainAspectRatio:false,animation:false,
          scales:{x:{type:'linear',ticks:{maxTicksLimit:5,font:{size:8},color:'#9aa',callback:v=>Number(v).toFixed(0)},grid:{color:'rgba(0,0,0,0.04)'}}, y:yScale},
          plugins:{legend:{display:false}, cursorLine:true}}
      });
      charts.push({chart, key:k});
      const last = data[data.length-1];
      const el = document.getElementById(valSpanId);
      if(el){ const v=last[k]; el.textContent = (v===undefined?'—':(+v).toFixed(2)); }
    }catch(e){ console.warn('单关节图表创建失败', k, e); }
  });
  viewerState.charts = charts;
  updateCursorFromVideo();
}

function updateCursorFromVideo(){
  const v = $('video');
  const data = viewerState.data;
  if(!data || !data.length || !v.duration) return;
  const idx = Math.min(data.length-1, Math.max(0, Math.round(v.currentTime / v.duration * (data.length-1))));
  updateCursor(idx);
}

function updateCursor(idx){
  if(!viewerState.charts || !viewerState.data) return;
  const data = viewerState.data;
  const pt = data[idx];
  viewerState.currentX = idx;
  viewerState.charts.forEach(({chart, key})=>{
    chart.data.datasets.forEach(ds=>{
      const radii = ds.data.map(()=>0);
      if(idx >= 0 && idx < radii.length) radii[idx] = 4;
      ds.pointRadius = radii;
    });
    chart.update('none');
    const el = document.getElementById('jcv-'+cssId(viewerState.key)+'-'+cssId(key));
    if(el && pt){ const v=pt[key]; el.textContent = (v===undefined?'—':(+v).toFixed(2)); }
  });
}

/* ─────────────────────────────────────────────────────────────
   截断状态机
   ───────────────────────────────────────────────────────────── */
$('btnTruncate').addEventListener('click',()=>{
  $('truncMask').classList.add('show');
});
$('truncYes').addEventListener('click',()=>{
  $('truncMask').classList.remove('show');
  startSegment();
});
$('truncNo').addEventListener('click',()=>{
  $('truncMask').classList.remove('show');
  finishMode();   // 「否」= 等效「完成截断模式」
});
$('btnSegToggle').addEventListener('click',()=>{
  if(S.segPhase==='recording') endSegment(); else startSegment();
});
function finishMode(){
  if(S.segPhase==='recording'){ sb('请先结束当前片段','err'); return; }
  S.phase='labeling';
  $('clipFooter').style.display='none';
  $('btnInject').disabled=false;
  $('btnRange').disabled=false;   // 「划定范围」仅在完成截断模式后可用
  $('btnExport').disabled=true;   // 需「注入标签」或「保留」完成后才解锁
  $('btnSave').disabled=false;
  $('btnSave').style.display='';   // 「截断→否」/「完成截断模式」后才显示「保留」
  $('btnTruncate').disabled=true;
  $('btnSegToggle').disabled=true;
  $('btnFinish').disabled=true;
  renderBarMarks();   // 有效片段上进度条：红点端点 + 浅黄带
  sb('已完成截断模式：可在有效片段内「划定范围」→ 「注入标签」可选 → 「保留」确认 → 「导出json」','ok');
}
$('btnFinish').addEventListener('click',finishMode);
$('btnReset').addEventListener('click',resetSegments);

function startSegment(){
  const v=$('video');
  const t=v.currentTime||0;
  S.phase='truncating'; S.segPhase='recording';
  S.segments.push({startT:t, endT:t, startFrame:frameAt(t), endFrame:frameAt(t), label:''});
  S.selSeg=S.segments.length-1;
  renderClip();
  $('clipFooter').style.display='flex';
  $('btnSegToggle').disabled=false;
  $('btnSegToggle').textContent='结束截断';
  $('btnFinish').disabled=true;
  $('btnInject').disabled=true;
  $('btnTruncate').disabled=true;
  sb('记录起点 '+fmtT(t)+'（第 '+frameAt(t)+' 帧），拖到结束位置后点左下「结束截断」','info');
}
function endSegment(){
  const v=$('video');
  const t=v.currentTime||0;
  const seg=S.segments[S.segments.length-1];
  if(!seg) return;
  seg.endT=t; seg.endFrame=frameAt(t);
  if(seg.endFrame<seg.startFrame){ const a=seg.startFrame; seg.startFrame=seg.endFrame; seg.endFrame=a;
    const b=seg.startT; seg.startT=seg.endT; seg.endT=b; }
  S.segPhase='recorded';
  $('btnSegToggle').textContent='继续截断';
  $('btnFinish').disabled=false;
  $('btnTruncate').disabled=false;
  renderClip();
  sb('片段封口：'+seg.startFrame+' → '+seg.endFrame+' 帧','ok');
}
function resetSegments(){
  S.phase='idle'; S.segPhase='none'; S.segments=[]; S.selSeg=-1; S.playSeg=-1; S.playRangeIdx=-1;
  S.exported=false;
  S.theme=''; S.ranges=[]; S.selRange=-1; S.rangeDraw=null; S.rangeSeq=0; S.playRangeIdx=-1;
  hideSegOverlay();
  $('btnTruncate').disabled=false; $('btnRange').disabled=true;
  $('clipFooter').style.display='none';
  $('btnSegToggle').disabled=true; $('btnSegToggle').textContent='结束截断';
  $('btnFinish').disabled=true; $('btnInject').disabled=true;
  $('btnExport').disabled=true; $('btnSave').disabled=false;
  $('btnSave').style.display='none';   // 重置后隐藏「保留」，走完截断弹窗再显示
  renderClip(); hideSb();
}
function renderClip(){
  const box=$('clipList');
  if(!S.segments.length){ box.innerHTML='<div class="clip-empty">尚无片段。点「截断」开始记录。</div>'; renderBarMarks(); return; }
  box.innerHTML=S.segments.map((s,i)=>{
    const subs=S.ranges.map((r,ri)=>({r,ri})).filter(x=>x.r.segIndex===i);
    return '<div class="seg '+(i===S.selSeg?'sel':'')+'" data-i="'+i+'">'+
      '<div class="seg-head"><span>有效片段 '+(i+1)+'</span>'+
      '<span class="seg-seek">▶ 播放该片段</span></div>'+
      '<div class="seg-row">片段开始：'+fmtT(s.startT)+' · 第 '+s.startFrame+' 帧</div>'+
      (s.theme?'<div class="seg-theme" style="color:#a855f7;font-weight:600">★ 主题："'+esc(s.theme)+'"</div>':'')+
      (s.label?'<div class="seg-label">注入标签："'+esc(s.label)+'"</div>':'')+
      '<div class="seg-row">片段结束：'+fmtT(s.endT)+' · 第 '+s.endFrame+' 帧</div>'+
      (S.segPhase==='recording'&&i===S.segments.length-1?'<div class="seg-row" style="color:#fbbf24">● 记录中…</div>':'')+
      (subs.length?'<div class="sub-list">'+subs.map(({r,ri})=>
        '<div class="subseg '+(ri===S.selRange?'sel':'')+'" data-ri="'+ri+'" title="点击选中 → 「注入标签」改框内标签（左上角名称固定不可改）">'+
        '<div class="sub-name">description'+(ri+1)+'</div>'+
        '<div class="sub-label'+(r.desc?'':' empty')+'">'+(r.desc?esc(r.desc):'（未设标签）')+'</div>'+
        '<div class="sub-frames">第 '+r.startFrame+' – '+r.endFrame+' 帧（'+fmtT(r.startT)+' – '+fmtT(r.endT)+'）</div>'+
        '</div>').join('')+'</div>':'')+
    '</div>';
  }).join('');
  document.querySelectorAll('#clipList .seg').forEach(el=>{
    el.addEventListener('click',()=>{ S.selRange=-1; playSegment(+el.dataset.i); });  // 点有效片段→取消范围选中，注入时改的是片段标签
  });
  document.querySelectorAll('#clipList .subseg').forEach(el=>{
    el.addEventListener('click',ev=>{
      ev.stopPropagation();
      playRange(+el.dataset.ri);
    });
  });
  renderBarMarks();
}

/* 隐藏片段右键菜单 */
function hideCtxMenu(){ const m=$('ctxMenu'); if(m) m.classList.remove('show'); }

/* 删除单个片段：从 S.segments 中移除，并调整选中/播放下标，不重置其它状态 */
function deleteSegment(i){
  if(i<0 || i>=S.segments.length) return;
  const wasRecording = S.segPhase==='recording' && i===S.segments.length-1;
  const removedLabel = S.segments[i].label || '';
  S.segments.splice(i,1);
  // 同步清理该有效片段下挂的划定范围，并把更大 segIndex 前移
  S.ranges=S.ranges.filter(r=>r.segIndex!==i).map(r=>r.segIndex>i?({startFrame:r.startFrame,endFrame:r.endFrame,startT:r.startT,endT:r.endT,desc:r.desc,segIndex:r.segIndex-1}):r);
  S.selRange=-1; S.rangeDraw=null;   // 名称按位置推导，删除后自动补位，无需重排
  if(S.selSeg===i) S.selSeg=-1;
  else if(S.selSeg>i) S.selSeg--;
  if(S.playSeg===i){
    S.playSeg=-1;
    const v=$('video'); if(v){ try{ v.pause(); }catch(e){} hideSegOverlay(); }
  }else if(S.playSeg>i){ S.playSeg--; }
  if(!S.segments.length){
    S.phase='idle'; S.segPhase='none';
    hideSegOverlay();
    $('clipFooter').style.display='none';
    $('btnSegToggle').disabled=true; $('btnSegToggle').textContent='结束截断';
    $('btnFinish').disabled=true; $('btnInject').disabled=true;
    $('btnExport').disabled=true; $('btnSave').disabled=true; $('btnSave').style.display='none';
    $('btnTruncate').disabled=false;
  }else if(wasRecording){
    S.segPhase='recorded';
    $('btnSegToggle').textContent='继续截断';
    $('btnSegToggle').disabled=false;
    $('btnFinish').disabled=false;
    $('btnTruncate').disabled=false;
  }
  hideCtxMenu();
  renderClip();
  noteOf();
  updateSegOverlay();
  if(S.exported && S.segments.length){
    persistSegments();   // 已导出过的回合：静默覆盖服务器 JSON → 片段永久删除，编号自动前移
  }else if(S.exported && !S.segments.length){
    sb('已删除最后一个片段。服务器 JSON 暂无法写空，如需彻底清除请用「保留→否」判定后重新导出','info');
    return;
  }else{
    sb('已删除片段 '+(i+1)+(removedLabel?'（'+removedLabel+'）':'')+'，剩余 '+S.segments.length+' 段','info');
  }
}

/* 片段卡片右键菜单：显示「删除该片段」 */
$('clipList').addEventListener('contextmenu',e=>{
  const sub=e.target.closest('.subseg');   /* 范围卡嵌在片段卡内，必须先判范围卡 */
  const el=e.target.closest('.seg');
  if(!sub && !el) return;
  e.preventDefault();
  const m=$('ctxMenu');
  if(sub){ m.dataset.ri=sub.dataset.ri; m.dataset.action='range'; }
  else { delete m.dataset.ri; m.dataset.i=el.dataset.i; m.dataset.action='seg'; }
  const it=m.querySelector('.ctx-item');
  if(it) it.textContent = sub ? '删除该范围' : '删除该片段';
  m.style.left=e.clientX+'px';
  m.style.top=e.clientY+'px';
  m.classList.add('show');
});
$('ctxMenu').addEventListener('click',e=>{
  if(!e.target.classList.contains('ctx-item')) return;
  const m=$('ctxMenu');
  const i=+m.dataset.i, ri=+m.dataset.ri;
  hideCtxMenu();
  if(e.target.dataset.action!=='delete') return;
  if(m.dataset.action==='range') deleteRange(ri);
  else deleteSegment(i);
});
/* 删除单个划定范围（descriptionN 卡片右键）：编号按位置自动补位 */
function deleteRange(ri){
  const r=S.ranges[ri]; if(!r) return;
  S.ranges.splice(ri,1);
  if(S.selRange===ri) S.selRange=-1; else if(S.selRange>ri) S.selRange--;
  renderClip();
  sb('已删除 description'+(ri+1)+(r.desc?'「'+r.desc+'」':'')+'（卡片右键）','info');
}
/* 点别处隐藏右键菜单 */
document.addEventListener('click',e=>{
  const m=$('ctxMenu'); if(m && !e.target.closest('#ctxMenu')) hideCtxMenu();
});

/* ─────────────────────────────────────────────────────────────
   注入标签
   ───────────────────────────────────────────────────────────── */
$('btnInject').addEventListener('click',()=>{
  /* 分工：标签 input → 选中的 descriptionN 的「框内标签」（左上角名称固定不可改）；
     主题 input → 选中的有效片段（整份 json 至多一个，后填取代先填） */
  if(S.selRange<0 && !S.segments.length){ sb('没有可注入的对象','err'); return; }
  if(S.selRange>=0 && S.ranges[S.selRange]){
    $('injSeg').textContent='description'+(S.selRange+1)+' 的标签（名称固定不可改）';
    $('injInput').value=S.ranges[S.selRange].desc||'';
    $('injTheme').value=''; $('injTheme').disabled=true;   // 主题只属于有效片段
  }else{
    if(S.selSeg<0) S.selSeg=S.segments.length-1;
    $('injSeg').textContent='有效片段 '+(S.selSeg+1);
    $('injInput').value=(S.segments[S.selSeg]&&S.segments[S.selSeg].label)||'';
    $('injTheme').value=(S.segments[S.selSeg]&&S.segments[S.selSeg].theme)||'';
    $('injTheme').disabled=false;
  }
  $('injectMask').classList.add('show');
});
$('injCancel').addEventListener('click',()=>$('injectMask').classList.remove('show'));
$('injOk').addEventListener('click',()=>{
  let replaced='';
  if(S.selRange>=0 && S.ranges[S.selRange]){
    S.ranges[S.selRange].desc=$('injInput').value.trim();   // 注入标签 = 设框内标签（可清空）
  }else{
    const i=S.selSeg;
    if(i>=0 && S.segments[i]){
      S.segments[i].label=$('injInput').value.trim();
      const newTheme=$('injTheme').value.trim();   // 主题 = 给有效片段
      if(newTheme){
        S.segments.forEach((s,j)=>{
          if(j!==i && s.theme){ replaced='（已取代有效片段 '+(j+1)+' 的主题「'+s.theme+'」）'; s.theme=null; }
        });
        S.segments[i].theme=newTheme;
      }else{
        S.segments[i].theme=null;
      }
    }
  }
  $('injectMask').classList.remove('show');
  renderClip();
  updateSegOverlay();   // 正在该区间播放时立即显示新标签/主题
  $('btnExport').disabled=false;   // 注入完成 → 解锁导出json
  const ri=S.selRange;
  sb('已写入'+(ri>=0&&S.ranges[ri]?'description'+(ri+1)+' 的标签「'+(S.ranges[ri].desc||'空')+'」':'有效片段标签')+
     replaced+'，已解锁「导出json」','ok');
});

/* ─────────────────────────────────────────────────────────────
   导出 / 保存
   ───────────────────────────────────────────────────────────── */
/* C3 格式（2026-09-17 起）：一份 json 至多一个「主题段」+ 若干「标注段」。
   主题段（用户填了主题）→ 外围嵌套 start/end/theme（theme 为字符串）；
   标注段 → 内层 label=[{start,end,description}]；
   主题段与标注段并集用于下游裁剪（trim_hdf5_by_keyframes.py）。 */
/* C4（2026-09-17 起）：有效片段区 valid_segment[]（截断产物）+ 划定范围 label[]（有效片段内子范围，
   可重叠）+ 主题 theme（string，挂在有效片段上，整份 json 至多一个）。旧 C3 的"主题段外围 start/end"已废弃。 */
function buildRanges(){
  const themeSeg=S.segments.find(s=>s.theme&&s.theme.trim());
  /* 帧号统一 0-based 导出（payload 带 frame_base:0）：内部 1-based 帧 -1，
     与视频/关节曲线/裁剪(trim_hdf5_by_keyframes 的 0-based 索引)全链路对齐，都从第 0 帧起算 */
  return {
    valid_segment: S.segments.filter(s=>s.endFrame>=s.startFrame).map(s=>({start:s.startFrame-1, end:s.endFrame-1})),
    label: S.ranges.map(r=>({start:r.startFrame-1, end:r.endFrame-1, description:r.desc})),
    theme: themeSeg ? themeSeg.theme.trim() : null
  };
}
function noteOf(){
  const r=buildRanges();
  const parts=[];
  r.valid_segment.forEach(x=>parts.push(x.start+'-'+x.end));
  r.label.forEach(x=>parts.push(x.start+'-'+x.end+(x.description?'('+x.description+')':'')));
  if(!parts.length) return '未截断';
  return '有效片段'+r.valid_segment.length+'段'+(r.label.length?' / 划定范围'+r.label.length+'个':'')+
         (r.theme?' / 主题:'+r.theme:'')+': '+parts.join('; ');
}

/* 删除片段后的静默同步：复用导出端点覆盖写服务器 Keyframes JSON，实现「永久删除」；
   仅对本回合已导出过（S.exported）的回合调用，避免给未导出的新回合凭空建文件。 */
async function persistSegments(){
  const ep=S.episodes[S.idx]; if(!ep) return;
  const r=buildRanges();
  if(!r.valid_segment.length) return;   // 无有效片段 → 不写
  const v=$('video');
  const trueFps=(v && v.duration>0) ? S.total/v.duration : S.fps;
  const body={doc_id:S.docId, episode_id:ep.episode_id, total_frames:S.total,
              fps:+trueFps.toFixed(4), theme:r.theme,
              valid_segment:r.valid_segment, label:r.label};
  try{
    const rr=await api('/api/frame/export',{method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const d=await rr.json();
    if(!d.ok) sb('服务器同步失败：'+(d.error||'未知')+'（本页已删除，刷新会还原）','err');
    else sb('已同步服务器：片段永久删除，编号已前移','ok');
  }catch(e){ sb('服务器同步异常：'+e.message+'（本页已删除，刷新会还原）','err'); }
}

$('btnExport').addEventListener('click',async()=>{
  const ep=S.episodes[S.idx]; if(!ep) return;
  const r=buildRanges();
  if(!r.valid_segment.length){ sb('没有可导出的有效片段','err'); return; }
  const v=$('video');
  // trueFps = total frames / real playable duration (video.duration); fixes distorted fps
  const trueFps=(v && v.duration>0) ? S.total/v.duration : S.fps;
  const body={doc_id:S.docId, episode_id:ep.episode_id, total_frames:S.total,
              fps:+trueFps.toFixed(4), theme:r.theme,
              valid_segment:r.valid_segment, label:r.label};
  try{
    const r=await api('/api/frame/export',{method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const d=await r.json();
    if(!d.ok){ sb('导出失败：'+(d.error||'未知'),'err'); return; }
    /* 覆盖旧判定：服务器端 json 本就同名覆盖；若该回合之前被误判「无可用片段」(fail)，
       导出成功即代表有可用片段 —— 自动把标注覆盖为 pass，清理不合格区随之释放该回合 */
    let extra='';
    if(ep.label==='fail'){
      const ok2=await saveAnnotation(ep,'pass',noteOf());
      extra = ok2 ? '，已覆盖旧判定：无可用片段 → 已保留'
                  : '（注意：覆盖旧判定失败，请用「保留→是」手动改判）';
    }
    S.exported=true;
    sb('✅ 已写入服务器 Keyframes/'+S.docId+'/'+ep.episode_id+'.json（覆盖旧文件）'+extra,'ok');

    /* A) 导出成功后自动跳下一页（任意筛选态均生效），质检员可连续质检不点鼠标 */
    if(S.page < S.episodes.length){
      if(S.kfSet) S.kfSet.add(ep.episode_id);   // 一致性：本回合已导出
      goPage(S.page + 1);                         // goPage 内部会 clamp 到末页
    }
  }catch(e){ sb('导出异常：'+e.message,'err'); }
});

$('btnSave').addEventListener('click',()=>{
  $('keepMask').classList.add('show');
});
$('keepYes').addEventListener('click',()=>{
  $('keepMask').classList.remove('show');
  doSave();
});
$('keepNo').addEventListener('click',()=>{
  $('keepMask').classList.remove('show');
  rejectCleanup();
});

/* 统一保存标注（version CAS）。返回 true=成功 */
async function saveAnnotation(ep, label, note){
  const items=[{episode_id:ep.episode_id,label,note,version:ep.version||0}];
  try{
    const r=await api('/api/annotations/upsert',{method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify({items})});
    const d=await r.json();
    if(!d.ok){
      const ERR_ZH={view_only_cannot_annotate:'当前会话是只读（未持编辑锁）。请回到文档列表重新点「进入标注」，或刷新本页重试'};
      sb('保存失败：'+(ERR_ZH[d.error]||d.error||'未知'),'err');
      return false;
    }
    if(d.conflicts&&d.conflicts.length){
      sb('版本冲突（服务端已改动），请刷新重试：'+JSON.stringify(d.conflicts),'err');
      return false;
    }
    ep.label=label; ep.note=note; ep.version=(d.synced&&d.synced[0]?.version)||ep.version;
    return true;
  }catch(e){ sb('保存异常：'+e.message,'err'); return false; }
}

/* 保留=是：正常保存并解锁「导出json」 */
async function doSave(){
  const ep=S.episodes[S.idx]; if(!ep) return;
  const label = S.segments.length? 'pass':'fail';
  const ok = await saveAnnotation(ep, label, noteOf());
  if(ok){
    $('btnExport').disabled=false;
    sb('已保留：'+(label==='pass'?'合格':'不合格')+'（version '+ep.version+'）→ 已解锁「导出json」','ok');
  }
}

/* 保留=否：该 hdf5 直接进入清理不合格文档区 */
async function rejectCleanup(){
  const ep=S.episodes[S.idx]; if(!ep) return;
  const ok = await saveAnnotation(ep,'fail','清理不合格文档区（人工选择不保留）');
  if(ok){
    $('btnExport').disabled=true;
    $('btnInject').disabled=true;
    sb('已判定不合格：该 hdf5 将进入「清理不合格文档区」（可由管理员还原）','info');
  }
}

/* ─────────────────────────────────────────────────────────────
   划定范围（有效片段内子范围）+ 进度条标记
   ───────────────────────────────────────────────────────────── */
function renderBarMarks(){
  const box=$('barOverlay'); if(!box) return;
  const total=S.total||0;
  const pct=f=> timePct(f);
  let html='';
  /* 标记只在两种情况显示：①正在划定范围（起点已定、终点未定）②点了片段区某张 description 卡（选中查看）。
     其余时候（范围已划完、正常看视频）一律清空，保持进度条干净 */
  const selRi=(S.selRange>=0 && S.ranges[S.selRange]) ? S.selRange : -1;
  if(!S.rangeDraw && selRi<0){ box.innerHTML=''; return; }
  if(S.rangeDraw){
    if(S.phase==='labeling'){
      S.segments.forEach(s=>{
        if(s.endFrame<=s.startFrame) return;
        const l=pct(s.startFrame), w=pct(s.endFrame)-l;
        html+='<div class="vspan" style="left:'+l+'%;width:'+w+'%"></div>';
        html+='<div class="vdot" style="left:'+l+'%"></div>';
        html+='<div class="vdot" style="left:'+pct(s.endFrame)+'%"></div>';
      });
    }
    html+='<div class="vline green" data-pending="1" style="left:'+pct(S.rangeDraw.startFrame)+'%" title="起点（右键取消）"></div>';
  }
  S.ranges.forEach((r,ri)=>{
    if(!S.rangeDraw && ri!==selRi) return;   // 非划定中：只显示点选的那一个范围
    const nm='description'+(ri+1)+(r.desc?'「'+esc(r.desc)+'」':'');
    html+='<div class="vline green" data-ri="'+ri+'" style="left:'+pct(r.startFrame)+'%" title="'+nm+' 起点（右键删除该范围）"></div>';
    html+='<div class="vline blue" data-ri="'+ri+'" style="left:'+pct(r.endFrame)+'%" title="'+nm+' 终点（右键删除该范围）"></div>';
  });
  box.innerHTML=html;
  box.querySelectorAll('.vline[data-ri]').forEach(el=>{
    el.addEventListener('contextmenu',ev=>{
      ev.preventDefault();
      const ri=+el.dataset.ri; const r=S.ranges[ri];
      if(r){ S.ranges.splice(ri,1); if(S.selRange===ri) S.selRange=-1; else if(S.selRange>ri) S.selRange--; }
      renderClip();
      sb('已删除 description'+(ri+1)+(r&&r.desc?'「'+r.desc+'」':'')+'（右键竖线；后续编号自动补位）','info');
    });
  });
  const pend=box.querySelector('.vline[data-pending]');
  if(pend){ pend.addEventListener('contextmenu',ev=>{
    ev.preventDefault(); S.rangeDraw=null; renderBarMarks(); sb('已取消未完成的起点','info');
  }); }
}
$('btnRange').addEventListener('click',()=>{
  if(S.phase!=='labeling'){ sb('请先「完成截断模式」再划定范围','err'); return; }
  const v=$('video'); const t=v.currentTime||0; const f=origFrameAt(t);
  if(!S.rangeDraw){
    const segIdx=S.segments.findIndex(s=>f>=s.startFrame&&f<=s.endFrame);
    if(segIdx<0){ sb('当前位置（第 '+f+' 帧）不在任何有效片段内，无法划定','err'); return; }
    S.rangeDraw={startFrame:f,startT:t,segIndex:segIdx};
    renderBarMarks();
    sb('起点已定（绿线）第 '+f+' 帧：移动进度条到结束位置，再点「划定范围」定终点（蓝线）','ok');
  } else {
    const seg=S.segments[S.rangeDraw.segIndex];
    if(!seg || f<seg.startFrame || f>seg.endFrame){
      sb('结束位置（第 '+f+' 帧）不在起点所在的有效片段（'+seg.startFrame+'-'+seg.endFrame+'）内，起点保留，请重新移动进度条','err'); return;
    }
    let a=S.rangeDraw.startFrame,b=f,ta=S.rangeDraw.startT,tb=t;
    if(b<a){ const x=a;a=b;b=x; const y=ta;ta=tb;tb=y; }
    S.ranges.push({segIndex:S.rangeDraw.segIndex,startFrame:a,endFrame:b,startT:ta,endT:tb,desc:''});
    const name='description'+S.ranges.length;   // 名称=位置序号，固定不可改
    S.rangeDraw=null; S.selRange=-1;   // 划完不常显标记；点下方卡片才显示对应范围
    renderClip();   // 内部会同步 renderBarMarks
    sb('已划定 '+name+'：第 '+a+' – '+b+' 帧（点卡片选中查看，可「注入标签」设标签；卡片或竖线右键可删除）','ok');
  }
});

/* ─────────────────────────────────────────────────────────────
   启动
   ───────────────────────────────────────────────────────────── */
loadDocs().catch(e=>{ if(e.message!=='not_logged_in') sb('初始化失败：'+e.message,'err'); });
/* 心跳：同时续会话名额和已持有的文档锁（touch_session_and_lock）。
   不发心跳 → 锁 10 分钟无心跳会被当僵尸回收 / 会话被清理掉登录态。 */
setInterval(()=>{ api('/api/heartbeat',{method:'POST'}).catch(()=>{}); }, 30000);
