# -*- coding: utf-8 -*-
"""
8000 站 local_qc.html 补丁：A(导出后自动跳下一页) + C(右上角协作分配浮层)
原子替换：每处 old 断言 count==1，否则 SystemExit 不写盘。
默认 target = D:/quality_control/frontend/local_qc.html（真机可写）。
沙箱自测：python patch_local_qc_ac.py <测试副本路径>
"""
import sys, os, hashlib, pathlib

DEFAULT = r"D:\quality_control\frontend\local_qc.html"
target = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(DEFAULT)

# ─────────────────────────────────────────────────────────────
# 替换清单（old 必须是文件中唯一的精确子串）
# ─────────────────────────────────────────────────────────────
REPLACEMENTS = []

# ---- A) 导出成功后自动跳下一页（任意筛选态均生效） ----
A_OLD = (
    "    S.exported=true;\n"
    "    sb('✅ 已写入服务器 Keyframes/'+S.docId+'/'+ep.episode_id+'.json（覆盖旧文件）'+extra,'ok');\n"
    "  }catch(e){ sb('导出异常：'+e.message,'err'); }"
)
A_NEW = (
    "    S.exported=true;\n"
    "    sb('✅ 已写入服务器 Keyframes/'+S.docId+'/'+ep.episode_id+'.json（覆盖旧文件）'+extra,'ok');\n"
    "\n"
    "    /* A) 导出成功后自动跳下一页（任意筛选态均生效），质检员可连续质检不点鼠标 */\n"
    "    if(S.page < S.episodes.length){\n"
    "      if(S.kfSet) S.kfSet.add(ep.episode_id);   // 一致性：本回合已导出\n"
    "      goPage(S.page + 1);                         // goPage 内部会 clamp 到末页\n"
    "    }\n"
    "  }catch(e){ sb('导出异常：'+e.message,'err'); }"
)
REPLACEMENTS.append((A_OLD, A_NEW))

# ---- C-1) 固定右上角浮层 DOM（header 关闭后、<div class="main"> 前插入） ----
C_DOM_OLD = "  </div>\n</div>\n\n<div class=\"main\">"
C_DOM_NEW = (
    "  </div>\n"
    "</div>\n"
    "\n"
    "<div id=\"collabPanel\" style=\"position:fixed;top:10px;right:14px;z-index:50;display:none;\n"
    "     background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:10px;\n"
    "     padding:10px 12px;max-width:260px;font-size:12px;line-height:1.6;\n"
    "     box-shadow:0 6px 20px rgba(0,0,0,.35)\">\n"
    "  <div style=\"font-weight:600;margin-bottom:6px\">协作分配 · <span id=\"collabDoc\"></span></div>\n"
    "  <div id=\"collabSlots\"></div>\n"
    "</div>\n"
    "\n"
    "<div class=\"main\">"
)
REPLACEMENTS.append((C_DOM_OLD, C_DOM_NEW))

# ---- C-2) 新增 renderCollabPanel() 函数（插在 applyFilters 之前） ----
C_FN_OLD = "function applyFilters(){"
C_FN_NEW = (
    "/* 协作分配浮层：固定右上角显示各 slot 认领人；未认领显示「未领取」 */\n"
    "async function renderCollabPanel(){\n"
    "  const p=$('collabPanel');\n"
    "  if(!p || !S.docId){ if(p) p.style.display='none'; return; }\n"
    "  try{\n"
    "    const r=await api('/api/documents/'+encodeURIComponent(S.docId)+'/my-assignment');\n"
    "    const d=await r.json();\n"
    "    if(!d.ok || !d.has_assignment){ p.style.display='none'; return; }\n"
    "    $('collabDoc').textContent=S.docId;\n"
    "    $('collabSlots').innerHTML=(d.slots||[]).map(s=>{\n"
    "      const who=s.claimed_name ? s.claimed_name+'（'+(s.is_mine?'我':'他人')+'）' : '未领取';\n"
    "      return '<div>段 '+(s.index+1)+' · '+s.count+' 回合：'+who+'</div>';\n"
    "    }).join('');\n"
    "    p.style.display='block';\n"
    "    if(!window.__collabPoll){ window.__collabPoll=setInterval(renderCollabPanel, 15000); } // 跨用户认领状态轻量轮询\n"
    "  }catch(e){ p.style.display='none'; }\n"
    "}\n"
    "\n"
    "function applyFilters(){"
)
REPLACEMENTS.append((C_FN_OLD, C_FN_NEW))

# ---- C-3) loadEpisodes 末尾调用 ----
C_CALL1_OLD = (
    "  applyFilters();\n"
    "  updateEndAssign();   // 管理员 + 存在协作任务 → 显示「结束协作」按钮\n"
    "}"
)
C_CALL1_NEW = (
    "  applyFilters();\n"
    "  updateEndAssign();   // 管理员 + 存在协作任务 → 显示「结束协作」按钮\n"
    "  renderCollabPanel(); // C) 右上角浮层显示协作分配\n"
    "}"
)
REPLACEMENTS.append((C_CALL1_OLD, C_CALL1_NEW))

# ---- C-4) openDocument 进入文档即刷新浮层 ----
C_CALL2_OLD = (
    "    if(!r.ok){ const e=await r.json().catch(()=>({})); sb('选中文档失败：'+(e.error||r.status),'err'); return; }\n"
    "  }\n"
    "  await loadEpisodes();\n"
    "}"
)
C_CALL2_NEW = (
    "    if(!r.ok){ const e=await r.json().catch(()=>({})); sb('选中文档失败：'+(e.error||r.status),'err'); return; }\n"
    "  }\n"
    "  renderCollabPanel();   // C) 进入文档即刷新右上角协作分配浮层\n"
    "  await loadEpisodes();\n"
    "}"
)
REPLACEMENTS.append((C_CALL2_OLD, C_CALL2_NEW))

# ─────────────────────────────────────────────────────────────
# 执行
# ─────────────────────────────────────────────────────────────
def main():
    if not target.exists():
        print("ERROR: 目标文件不存在:", target); sys.exit(2)
    buf = target.read_text(encoding="utf-8")
    # 1) 先全部断言 count==1（任一不通过立即退出，不写盘）
    for i, (old, new) in enumerate(REPLACEMENTS, 1):
        c = buf.count(old)
        if c != 1:
            print(f"FAIL: 第 {i} 处 old 命中 {c} 次（必须==1），已中止，未写盘")
            sys.exit(3)
    # 2) 备份（仅首次）
    bak = pathlib.Path(str(target) + ".bak")
    if not bak.exists():
        import shutil; shutil.copy2(target, bak)
        print("已备份:", bak)
    # 3) 替换
    for i, (old, new) in enumerate(REPLACEMENTS, 1):
        buf = buf.replace(old, new)
    target.write_text(buf, encoding="utf-8")
    print(f"OK: 全部 {len(REPLACEMENTS)} 处替换成功 -> {target}")
    # 4) md5（按落盘字节）
    md5 = hashlib.md5(target.read_bytes()).hexdigest()
    print("MD5:", md5)

if __name__ == "__main__":
    main()
