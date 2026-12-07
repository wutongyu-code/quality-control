#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补丁：gvfs_copy() 在 gio 报 busy 时，改走【FUSE 原地写】兜底。

根因（2026-10-10 实证，逐条取证）：
  ① gio remove 我们自己创建的文件 → rc=0；gio remove 采集端创建的原始 hdf5 → rc=1 设备或资源忙。
     ⇒ 被拒的是【DELETE 权限】（外部客户端持 oplock/lease，未开 FILE_SHARE_DELETE）。
  ② 同目录 Python 新建写 → 成功；open(dst,'r+b') → OSError [Errno 95] ENOTSUP
     （gvfs FUSE 不支持 O_RDWR，与锁无关，是 FUSE 能力缺陷）。
  ③ open(dst,'wb') = O_WRONLY|O_CREAT|O_TRUNC → 只需 FILE_WRITE_DATA，**不需要 DELETE**
     ⇒ 实测可原地覆盖（probe_overwrite_fuse2.py 验证）。

策略：gio 仍是主路径（第 1 次 busy 先退避重试，保留原有自愈机会）；
      第 2 次 busy 起，每次都先尝试 FUSE 原地写，成功即返回，失败才继续退避/抛错。
      这样每条最坏 ~6s，不会像原来那样 8 次退避耗 56s。

⚠️ 与 2026-09-29「拒绝回退 shutil 直写 gvfs」血案的关系：
    那条的前提是 build_one 回读 gvfs 命中陈旧缓存。现 step7 已改为【从本地 tmp 读】
    （脚本 577-581 行明写），前提已消失。为稳妥，写完仍做 os.path.getsize 大小校验。

用法（原子替换，每处断言 count==1，失败即中止不静默）：
    python3 patch_trim_fuse_write.py <目标 trim_hdf5_by_keyframes.py 路径>
"""
import sys
from pathlib import Path

TARGET = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if TARGET is None or not TARGET.exists():
    sys.exit(f"[ERR] 目标文件不存在: {TARGET}")

src = TARGET.read_text(encoding="utf-8")
orig = src

OLD = '''        s = (r.stderr or "").lower()
        if ("busy" in s or "忙" in s) and attempt < 7:
            wait = 2.0 * (attempt + 1)
            print(f"[warn] gio copy busy(尝试{attempt + 1}/8)，{wait:.0f}s 后重试", flush=True)
            time.sleep(wait)
            continue'''

NEW = '''        s = (r.stderr or "").lower()
        if "busy" in s or "忙" in s:
            # 2026-10-10 根因修复：gio 的 delete/replace 拿不到 DELETE 权限（外部 oplock），
            # 但 open(dst,"wb") 走 O_WRONLY|O_CREAT|O_TRUNC 只需 FILE_WRITE_DATA。
            # 第 2 次 busy 起改走 FUSE 原地写，成功即返回，避免 8 次退避白等 56s。
            if attempt >= 1:
                try:
                    import os as _os
                    with open(str(dst), "wb") as _fo, open(str(src), "rb") as _fi:
                        shutil.copyfileobj(_fi, _fo, length=8 * 1024 * 1024)
                        _fo.flush()
                        _os.fsync(_fo.fileno())
                    _gs, _es = _os.path.getsize(str(dst)), _os.path.getsize(str(src))
                    if _gs == _es:
                        print(f"[v] FUSE 原地写成功（绕开 gio delete 死锁），size={_gs}", flush=True)
                        return
                    print(f"[warn] FUSE 原地写大小不符 {_gs} != {_es}", flush=True)
                except Exception as _e:
                    print(f"[warn] FUSE 原地写失败 {type(_e).__name__}: {_e}", flush=True)
            if attempt < 7:
                wait = 2.0 * (attempt + 1)
                print(f"[warn] gio copy busy(尝试{attempt + 1}/8)，{wait:.0f}s 后重试", flush=True)
                time.sleep(wait)
                continue'''

n = src.count(OLD)
if n != 1:
    sys.exit(f"[ABORT] busy 分支旧串命中 {n} 次（期望 1），未做任何写入。请确认是否已打过其它补丁。")
src = src.replace(OLD, NEW)
print("[ok] gvfs_copy busy 分支：已插入 FUSE 原地写兜底")

if src == orig:
    sys.exit("[ABORT] 内容未变化，未写入。")

bak = TARGET.with_suffix(TARGET.suffix + ".fusewrite.bak")
if not bak.exists():
    bak.write_text(orig, encoding="utf-8")
TARGET.write_text(src, encoding="utf-8")
print(f"[done] 已写入 {TARGET}（备份 {bak}）")
print("[verify] 校验：")
for mark in ("FUSE 原地写成功（绕开 gio delete 死锁）", "FUSE 原地写失败", "import os as _os"):
    print(f"  {mark!r}: {src.count(mark)}")
