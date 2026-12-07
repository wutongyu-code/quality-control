#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断补丁：给 trim_hdf5_by_keyframes.py 的 gvfs_copy() 加【纯打印】诊断。

不改任何行为，只把两处一直被丢弃的黑盒信息打出来：
  ① gio remove 的 returncode + stderr（首轮 attempt==0 打一次）
  ② 8 次 busy 放弃前，再单独跑一次 gio remove + gio info，把 rc/stderr 塞进异常消息

定性判据：
  remove rc=0            → 目标删得掉，busy 出在"新建"阶段 → gvfsd-smb 会话整体 wedge
  remove rc=1 + "忙"     → 目标被 lease/oplock 锁住删不掉 → 得换 smbclient 或找 NAS 管理员
  remove rc=1 + 非 busy  → 目标不存在/权限问题，是另一类错

用法（原子替换，每处断言 count==1，失败即中止不静默）：
    python3 patch_trim_gvfs_diag.py <目标 trim_hdf5_by_keyframes.py 路径>
"""
import sys
from pathlib import Path

TARGET = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if TARGET is None or not TARGET.exists():
    sys.exit(f"[ERR] 目标文件不存在: {TARGET}")

src = TARGET.read_text(encoding="utf-8")
orig = src

# ---------- 改动 1：gio remove 结果打印（首轮） ----------
OLD1 = '''        try:
            subprocess.run(["gio", "remove", str(dst)], capture_output=True, text=True)
        except Exception:
            pass
'''
NEW1 = '''        try:
            _rr = subprocess.run(["gio", "remove", str(dst)], capture_output=True, text=True)
            if attempt == 0 or _rr.returncode == 0:
                print(f"[diag] gio remove rc={_rr.returncode} "
                      f"err={(_rr.stderr or '').strip()[:200]!r}", flush=True)
        except Exception as _e:
            print(f"[diag] gio remove 异常 {_e!r}", flush=True)
'''
# ---------- 改动 2：放弃前再探一次 remove + info ----------
OLD2 = '''            raise RuntimeError(
                f"gio copy 8 次仍 busy（已先删后建绕过 replace 死锁），会话可能 wedge："
                f"{(r.stderr or '').strip()}")'''
NEW2 = '''            _rr2 = subprocess.run(["gio", "remove", str(dst)], capture_output=True, text=True)
            _ii = subprocess.run(["gio", "info", str(dst)], capture_output=True, text=True)
            raise RuntimeError(
                f"gio copy 8 次仍 busy（已先删后建绕过 replace 死锁），会话可能 wedge："
                f"{(r.stderr or '').strip()}"
                f" || [diag] 末次 remove rc={_rr2.returncode} "
                f"err={(_rr2.stderr or '').strip()[:200]!r}"
                f" || [diag] gio info rc={_ii.returncode} "
                f"out={(_ii.stdout or '').strip()[:200]!r}")'''

for name, old, new in (("改动1/gio remove 打印", OLD1, NEW1),
                       ("改动2/放弃前复探", OLD2, NEW2)):
    n = src.count(old)
    if n != 1:
        sys.exit(f"[ABORT] {name}: 旧串命中 {n} 次（期望 1），未做任何写入。请人工核对文件版本。")
    src = src.replace(old, new)
    print(f"[ok] {name}: 已替换")

if src == orig:
    sys.exit("[ABORT] 内容未变化，未写入。")

bak = TARGET.with_suffix(TARGET.suffix + ".diag.bak")
if not bak.exists():
    bak.write_text(orig, encoding="utf-8")
TARGET.write_text(src, encoding="utf-8")
print(f"[done] 已写入 {TARGET}（原文件备份 {bak}）")
print("[verify] 校验：")
for mark in ("[diag] gio remove rc=", "末次 remove rc=", "gio info rc="):
    print(f"  {mark!r}: {src.count(mark)}")
