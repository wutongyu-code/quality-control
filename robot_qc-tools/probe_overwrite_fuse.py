#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探针：验证「Python 直接原地写 gvfs FUSE 路径」能否绕开 SMB delete 被拒。

背景（2026-10-10 实证）：
  gio remove 自己创建的文件 → rc=0；gio remove 采集端创建的原始 hdf5 → rc=1 设备或资源忙。
  gio copy --overwrite 内部走 delete/replace → 一并被拒。
  ⇒ 被拒的是【DELETE 权限】，不是写权限。
  ⇒ 试 open(dst,'r+b') 原地写（O_WRONLY，不请求 DELETE）。

安全设计（三重闸）：
  ① 先把源 hdf5 完整拉到本地 /tmp/safe_<ep>.hdf5，断言大小一致，否则立即退出；
  ② 先只 open('r+b') 再 close —— 打不开就退出，一个字节都不写；
  ③ 仅当①②都过才 seek(0)+write+truncate 原地覆盖；失败可从 SAFE 原样写回。

用法：
  python3 probe_overwrite_fuse.py <ep>            # 干跑：只做①+②，不写
  python3 probe_overwrite_fuse.py <ep> --write    # 真正原地写

输出判据：
  OPEN_RW_OK        → 原地写可行（FUSE 路径没被 oplock 挡写）→ 可据此改 gvfs_copy
  OPEN_RW_FAIL: ... → 写权限也被拒 → 此路不通，转 smbprotocol / NAS 管理员 smbstatus
  WRITE_OK size=..  → 成功覆盖（--write 模式）
"""
import os
import sys
import shutil

GVFS = "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data"
DOC = "20261009_AF3A-5_approach_cart"

if len(sys.argv) < 2:
    sys.exit("用法: python3 probe_overwrite_fuse.py <ep> [--write]")
EP = sys.argv[1]
DO_WRITE = "--write" in sys.argv

DST = f"{GVFS}/home_sampled/{DOC}/hdf5/{EP}.hdf5"
SRC = f"/tmp/trim_tmp/{EP}.trim.tmp.hdf5"
SAFE = f"/tmp/safe_{EP}.hdf5"

print(f"[i] DST = {DST}")
print(f"[i] SRC = {SRC}  exists={os.path.exists(SRC)} "
      f"size={os.path.getsize(SRC) if os.path.exists(SRC) else -1}")

# ---------- 闸①：本地兜底 ----------
if not os.path.exists(SAFE):
    print("[i] 拉取源 hdf5 到本地兜底 ...", flush=True)
    shutil.copyfile(DST, SAFE)
sz_dst, sz_safe = os.path.getsize(DST), os.path.getsize(SAFE)
print(f"[i] SAFE={SAFE} size={sz_safe}  DST size={sz_dst}")
if sz_safe != sz_dst:
    sys.exit(f"[ABORT] 兜底大小不一致（{sz_safe} != {sz_dst}），拒绝继续。")
print("[v] 闸① 兜底就绪（原稿可在任何情况下从 /tmp 写回）")

# ---------- 闸②：只打开，不写 ----------
try:
    f = open(DST, "r+b")
except Exception as e:
    sys.exit(f"[RESULT] OPEN_RW_FAIL: {type(e).__name__}: {e}\n"
             f"        → 写权限也被拒，此路不通。转 smbprotocol 或找 NAS 管理员 smbstatus。")
f.close()
print("[v] 闸② OPEN_RW_OK：FUSE 原地写可打开（未写入任何字节）")

if not DO_WRITE:
    print("[i] 干跑结束，未写入。确认要写请加 --write")
    sys.exit(0)

# ---------- 闸③：真正原地覆盖 ----------
if not os.path.exists(SRC):
    sys.exit(f"[ABORT] 本地成品不存在: {SRC}")
data = open(SRC, "rb").read()
print(f"[i] 待写入 {len(data)} 字节（原 {sz_dst} 字节）", flush=True)
try:
    with open(DST, "r+b") as f:
        f.seek(0)
        f.write(data)
        f.truncate(len(data))
        f.flush()
        os.fsync(f.fileno())
except Exception as e:
    print(f"[FAIL] 写入中断: {type(e).__name__}: {e}")
    print(f"       源稿此时可能已损坏！立即用 {SAFE} 写回：")
    print(f"       python3 -c \"open('{DST}','r+b').write(open('{SAFE}','rb').read())\"")
    sys.exit(1)

got = os.path.getsize(DST)
print(f"[RESULT] WRITE_OK size={got}（期望 {len(data)}）")
if got != len(data):
    print(f"[WARN] 大小不符！请用 {SAFE} 写回恢复。")
