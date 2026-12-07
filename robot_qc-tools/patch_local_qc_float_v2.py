#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
原子补丁：把「浮窗 Round 2 三需求」落进唯一正统来源 D:\quality_control\frontend\local_qc.html
  需求1：换集（下一页/导出json跳页）时，浮窗圆点回到第0帧  -> resetFloatCursorsToStart()
  需求2：description 卡加两个可编辑帧输入框（起/终），回车生效 -> input.sub-fr
  需求3：浮窗头部加实时「帧N · S.SSs」显示 -> span.fw-frame
每个 old 串断言只出现 1 次，全部 replace 一次写回；改前自动备份 .bak。
"""
import io, os, sys, shutil

PATH = r"D:\quality_control\frontend\local_qc.html"
BAK  = PATH + ".bak"

with io.open(PATH, "r", encoding="utf-8") as fh:
    s = fh.read()

edits = []

# ---- 需求3：fw-frame 样式 + sub-fr 样式 ----
edits.append((
    ".float-win .fw-close:hover{color:var(--text)}",
    ".float-win .fw-close:hover{color:var(--text)}\n"
    ".float-win .fw-frame{font-variant-numeric:tabular-nums;font-size:12px;font-weight:600;color:#64748b;margin-left:4px}"
))
edits.append((
    ".sub-frames{color:#94a3b8;font-size:12px;margin-top:2px}",
    ".sub-frames{color:#94a3b8;font-size:12px;margin-top:2px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}\n"
    ".sub-fr{width:56px;font-size:12px;color:#e2e8f0;background:#1e293b;border:1px solid #475569;border-radius:4px;padding:1px 4px;text-align:center}\n"
    ".sub-fr:focus{outline:1px solid #22c55e}"
))

# ---- 需求3：浮窗头部加 fw-frame 占位 ----
edits.append((
    "    '<div class=\"fw-head\"><span class=\"fw-dot\"></span><span class=\"fw-name\"></span>'+\n"
    "    '<span class=\"fw-val\">—</span><span class=\"fw-close\" title=\"关闭浮窗\">×</span></div>'+\n"
    "    '<div class=\"fw-chart\"><canvas></canvas><div class=\"fw-cursor\" title=\"拖动同步视频进度\"></div></div>';",
    "    '<div class=\"fw-head\"><span class=\"fw-dot\"></span><span class=\"fw-name\"></span>'+\n"
    "    '<span class=\"fw-val\">—</span><span class=\"fw-frame\"></span><span class=\"fw-close\" title=\"关闭浮窗\">×</span></div>'+\n"
    "    '<div class=\"fw-chart\"><canvas></canvas><div class=\"fw-cursor\" title=\"拖动同步视频进度\"></div></div>';"
))

# ---- 需求3：makeFloatChart 抓取 frameEl 并初始化显示 ----
edits.append((
    "  const valEl = el.querySelector('.fw-val');\n"
    "  const cur = el.querySelector('.fw-cursor');\n"
    "  cur.style.borderColor = col.color;",
    "  const valEl = el.querySelector('.fw-val');\n"
    "  const cur = el.querySelector('.fw-cursor');\n"
    "  const frameEl = el.querySelector('.fw-frame');\n"
    "  cur.style.borderColor = col.color;\n"
    "  if(frameEl) frameEl.textContent = '帧0 · 0.00s';"
))
edits.append((
    "  const f = {el, chart, key:col.key, valEl, cur, drag:false};",
    "  const f = {el, chart, key:col.key, valEl, cur, frameEl, drag:false};"
))

# ---- 需求3：updateCursor 每帧刷新 fw-frame ----
edits.append((
    "    if(f.valEl && pt){ const fv=pt[f.key]; f.valEl.textContent = (fv===undefined?'—':(+fv).toFixed(2)); }",
    "    if(f.valEl && pt){ const fv=pt[f.key]; f.valEl.textContent = (fv===undefined?'—':(+fv).toFixed(2)); }\n"
    "    if(f.frameEl){ const v2=$('video'); const sec=v2?(v2.currentTime||0):0; f.frameEl.textContent='帧'+idx+' · '+sec.toFixed(2)+'s'; }"
))

# ---- 需求1：probe 设 src 后归零视频时间 ----
edits.append((
    "    ph.style.display='none'; v.src=url;",
    "    ph.style.display='none'; v.src=url; try{ v.currentTime=0; }catch(e){}"
))

# ---- 需求1：renderFloatCharts 末尾调用 resetFloatCursorsToStart ----
edits.append((
    "      if(o.w){ f.el.style.width = o.w; f.el.style.height = o.h; try{ f.chart.resize(); }catch(e){} }\n"
    "    }\n"
    "  });\n"
    "}",
    "      if(o.w){ f.el.style.width = o.w; f.el.style.height = o.h; try{ f.chart.resize(); }catch(e){} }\n"
    "    }\n"
    "  });\n"
    "  resetFloatCursorsToStart();   // 换回合后把圆点显式摆回帧0（双 rAF 等 chartArea 就绪）\n"
    "}"
))

# ---- 需求1：定义 resetFloatCursorsToStart ----
edits.append((
    "/* 浮窗选择弹窗：勾折线（≤3）→ 确定生成 */\n"
    "$('btnFloat').addEventListener('click', ()=>{",
    "/* 换回合（下一页/导出json跳页）后：把每个浮窗圆点显式摆到帧0曲线位置并可见，\n"
    "   同时头部帧显示归零。修复：renderFloatCharts 重建浮窗后 floatPositionCursor 因 chartArea\n"
    "   未就绪提前 return，圆点停在旧像素/左上角；视频暂停则永不重定位。 */\n"
    "function resetFloatCursorsToStart(){\n"
    "  requestAnimationFrame(()=>requestAnimationFrame(()=>{\n"
    "    const data = viewerState.data;\n"
    "    if(!data || !data.length) return;\n"
    "    floatState.list.forEach(f=>{\n"
    "      if(!f || !f.chart || !f.cur || !f.chart.chartArea) return;\n"
    "      const yv = data[0] ? data[0][f.key] : undefined;\n"
    "      if(yv === undefined || isNaN(+yv)) return;\n"
    "      f.cur.style.left = f.chart.scales.x.getPixelForValue(0) + 'px';\n"
    "      f.cur.style.top  = f.chart.scales.y.getPixelForValue(+yv) + 'px';\n"
    "      f.cur.style.visibility = 'visible';\n"
    "      if(f.frameEl){ const v=$('video'); const sec=v?(v.currentTime||0):0; f.frameEl.textContent='帧0 · '+sec.toFixed(2)+'s'; }\n"
    "    });\n"
    "  }));\n"
    "}\n\n"
    "/* 浮窗选择弹窗：勾折线（≤3）→ 确定生成 */\n"
    "$('btnFloat').addEventListener('click', ()=>{"
))

# ---- 需求2：sub-frames 只读 div -> 两个可编辑 input ----
edits.append((
    "        '<div class=\"sub-frames\">第 '+r.startFrame+' – '+r.endFrame+' 帧（'+fmtT(r.startT)+' – '+fmtT(r.endT)+'）</div>'+",
    "        '<div class=\"sub-frames\">起 <input class=\"sub-fr\" data-ri=\"'+ri+'\" data-kind=\"start\" value=\"'+r.startFrame+'\" title=\"起始帧，回车生效\"> – 终 <input class=\"sub-fr\" data-ri=\"'+ri+'\" data-kind=\"end\" value=\"'+r.endFrame+'\" title=\"结束帧，回车生效\"> 帧</div>'+"
))

# ---- 需求2：renderClip 末尾挂 .sub-fr 回车监听 ----
edits.append((
    "  document.querySelectorAll('#clipList .subseg').forEach(el=>{\n"
    "    let _t=null;\n"
    "    el.addEventListener('click',ev=>{\n"
    "      ev.stopPropagation();\n"
    "      if(_t) return;                          // 双击内的第 2 次 click：交给 dblclick 处理\n"
    "      _t=setTimeout(()=>{ _t=null; seekRangeStart(+el.dataset.ri); }, 240);  // 单击：定位到 start 帧并暂停\n"
    "    });\n"
    "    el.addEventListener('dblclick',ev=>{\n"
    "      ev.stopPropagation();\n"
    "      if(_t){ clearTimeout(_t); _t=null; }\n"
    "      playRange(+el.dataset.ri);              // 双击：从 start 播放到 end 自动暂停\n"
    "    });\n"
    "  });",
    "  document.querySelectorAll('#clipList .subseg').forEach(el=>{\n"
    "    let _t=null;\n"
    "    el.addEventListener('click',ev=>{\n"
    "      ev.stopPropagation();\n"
    "      if(_t) return;                          // 双击内的第 2 次 click：交给 dblclick 处理\n"
    "      _t=setTimeout(()=>{ _t=null; seekRangeStart(+el.dataset.ri); }, 240);  // 单击：定位到 start 帧并暂停\n"
    "    });\n"
    "    el.addEventListener('dblclick',ev=>{\n"
    "      ev.stopPropagation();\n"
    "      if(_t){ clearTimeout(_t); _t=null; }\n"
    "      playRange(+el.dataset.ri);              // 双击：从 start 播放到 end 自动暂停\n"
    "    });\n"
    "  });\n"
    "  document.querySelectorAll('#clipList .sub-fr').forEach(inp=>{\n"
    "    inp.addEventListener('click', ev=>ev.stopPropagation());\n"
    "    inp.addEventListener('dblclick', ev=>ev.stopPropagation());\n"
    "    inp.addEventListener('keydown', ev=>{\n"
    "      if(ev.key!=='Enter') return;\n"
    "      ev.preventDefault(); ev.stopPropagation();\n"
    "      const ri=+inp.dataset.ri, kind=inp.dataset.kind;\n"
    "      const r=S.ranges[ri]; if(!r) return;\n"
    "      const tot=S.total||99999;\n"
    "      const parse=v=>Math.min(Math.max(1, parseInt(v,10)||1), tot);\n"
    "      let s=parse(r.startFrame), e=parse(r.endFrame);\n"
    "      if(kind==='start') s=parse(inp.value); else e=parse(inp.value);\n"
    "      if(s>=e) e=Math.min(s+1, tot);          // 保 start<end\n"
    "      r.startFrame=s; r.endFrame=e;\n"
    "      r.startT=vidTimeOfFrame(s); r.endT=vidTimeEnd(e);\n"
    "      renderClip(); renderBarMarks();\n"
    "      if(S.exported) persistSegments();\n"
    "    });\n"
    "  });"
))

# ============ 校验 + 应用 ============
print("[1] 逐条断言 old 串唯一出现")
for i,(old,new) in enumerate(edits,1):
    c = s.count(old)
    if c != 1:
        print("  ✗ 第 %d 条 old 出现 %d 次（必须=1），中止！" % (i, c))
        sys.exit(1)
    print("  ✓ 第 %d 条 old 命中 1 次" % i)

print("[2] 备份原文件 -> %s" % BAK)
shutil.copyfile(PATH, BAK)

print("[3] 应用全部替换")
for old,new in edits:
    s = s.replace(old, new, 1)

with io.open(PATH, "w", encoding="utf-8") as fh:
    fh.write(s)

print("[4] 终检关键标记是否存在")
for marker in ["resetFloatCursorsToStart","fw-frame","sub-fr","currentTime=0","vidTimeOfFrame(s)","vidTimeEnd(e)"]:
    print("  %-28s %s" % (marker, "✓" if marker in s else "✗ 缺失!"))

print("[done] 已写回 %s" % PATH)
