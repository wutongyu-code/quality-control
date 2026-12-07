# -*- coding: utf-8 -*-
"""A+B：修复「管理员点返回列表被大退到登录页」（2026-10-12 大D）

A（后端 config）：EDIT_IDLE_TIMEOUT 默认 10 分钟 → 120 分钟。
   根因：标注页若被浏览器冻结（后台标签）/长时间无请求，心跳停 → last_seen 停更；
   点返回列表落到首页 → /api/documents → get_lock_status → cleanup_stale 按 10 分钟阈值
   把会话行删掉 → /api/me 401 → 登录页。
   ⚠️ 按铁律 config.py 绝不整份 scp：在服务器端用本脚本做精确替换（带备份+校验）。

B（前端 local_qc.html）：
   ① 页面回到前台（visibilitychange / focus）立即补一次心跳；
   ② 点「返回列表」跳转前先 await 一次心跳再跳，避免带着超时会话去触发 cleanup。

用法：
  python3 patch_session_keepalive.py --config     # 只改 config.py（前端文件同理 --fe）
  python3 patch_session_keepalive.py              # 两个都改
  可选 --target 指定文件（配合 --fe）
"""
import sys, os, shutil, hashlib

# 路径自动定位（2026-10-12 修：写死 Windows 路径在服务器上会 FileNotFoundError）：
# ① 本地正统源（Windows 路径存在时优先）② 脚本同目录 ③ 同目录/static/ ④ 当前工作目录
from pathlib import Path as _Path

def _resolve(win_path, name):
    wp = _Path(win_path)
    if wp.is_file():
        return str(wp)
    here = _Path(__file__).resolve().parent
    for cand in (here / name, here / "static" / name, _Path.cwd() / name, here.parent / "frontend" / name):
        if cand.is_file():
            return str(cand)
    return str(here / name)   # 兜底：同目录（不存在时 apply 会明确报错）

CFG = _resolve(r"D:\quality_control\backend\config.py", "config.py")
FE  = _resolve(r"D:\quality_control\frontend\local_qc.html", "local_qc.html")

CFG_REPL = [
("""EDIT_IDLE_TIMEOUT_MIN = int(os.environ.get("EDIT_IDLE_TIMEOUT", "10"))""",
 """EDIT_IDLE_TIMEOUT_MIN = int(os.environ.get("EDIT_IDLE_TIMEOUT", "120"))   # 2026-10-12：10→120 分钟。
# 原 10 分钟会在「标注页被浏览器冻结/长时间无请求 → 心跳停 → 点返回列表落到首页触发 cleanup_stale」
# 时把会话行删掉，导致 /api/me 401 被大退到登录页。120 分钟对正常人机操作有充足余量。"""),
]

FE_REPL = [
# B① 心跳补发：回到前台先续命
("""setInterval(()=>{ api('/api/heartbeat',{method:'POST'}).catch(()=>{}); }, 30000);""",
 """setInterval(()=>{ api('/api/heartbeat',{method:'POST'}).catch(()=>{}); }, 30000);
/* 2026-10-12：浏览器会把后台标签的 setInterval 节流甚至冻结，心跳停 → last_seen 停更 →
   被 cleanup_stale 按空闲超时删行 → 回到列表时 /api/me 401 掉登录页。
   补救：页面回到前台（可见 / 获焦）立刻补一次心跳，先把会话续上再干活。 */
function pingHeartbeat(){ api('/api/heartbeat',{method:'POST'}).catch(()=>{}); }
document.addEventListener('visibilitychange',()=>{ if(!document.hidden) pingHeartbeat(); });
window.addEventListener('focus', pingHeartbeat);"""),

# B② 点「返回列表」跳转前先心跳续命
("""  if(!confirm('退出当前模式（编辑/协作/只读）并返回文档列表？')) return;
  const id = S.docId ? encodeURIComponent(S.docId) : '';""",
 """  if(!confirm('退出当前模式（编辑/协作/只读）并返回文档列表？')) return;
  // 2026-10-12：跳转前先补一次心跳——回到首页的 /api/documents 会触发 cleanup_stale，
  // 若此时 last_seen 已超 EDIT_IDLE_TIMEOUT 会把本会话删掉，/api/me 随即 401 掉登录页。
  try{ await api('/api/heartbeat',{method:'POST'}); }catch(e){}
  const id = S.docId ? encodeURIComponent(S.docId) : '';"""),
]

def apply(path, repls, label):
    p = os.path.realpath(path)
    buf = open(p, "r", encoding="utf-8", newline="").read()
    crlf = buf.count("\r\n") > (buf.count("\n") - buf.count("\r\n"))
    def conv(s):
        return s.replace("\r\n", "\n").replace("\n", "\r\n") if crlf else s
    for i, (old, new) in enumerate(repls, 1):
        n = buf.count(conv(old))
        if n != 1:
            print("FAIL[%s]: 替换 #%d 命中 %d 次（期望 1），不写盘（crlf=%s）" % (label, i, n, crlf))
            print("---- old 片段 ----"); print(old[:150])
            sys.exit(1)
    for old, new in repls:
        buf = buf.replace(conv(old), conv(new))
    bak = p + ".pre_keepalive.bak"
    if not os.path.exists(bak):
        shutil.copy2(p, bak)
        print("[%s] 备份 -> %s" % (label, bak))
    open(p, "w", encoding="utf-8", newline="").write(buf)
    print("[%s] OK: %d 处替换成功  md5=%s" % (label, len(repls), hashlib.md5(open(p, "rb").read()).hexdigest()))

if __name__ == "__main__":
    args = sys.argv[1:]
    tgt_cfg = CFG
    tgt_fe  = FE
    # --target 可显式指定任一模式的目标文件（自动定位失灵时的逃生口）
    if "--target" in args:
        t = args[args.index("--target") + 1]
        tgt_cfg = t; tgt_fe = t
    if "--config" in args:
        apply(tgt_cfg, CFG_REPL, "config")
    elif "--fe" in args:
        apply(tgt_fe, FE_REPL, "前端")
    else:
        apply(tgt_cfg, CFG_REPL, "config")
        apply(tgt_fe, FE_REPL, "前端")
