#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探针 2：gvfs FUSE 到底支不支持「写」？支持的话，用 O_WRONLY|O_CREAT|O_TRUNC 原地覆盖。

探针 1 结论（2026-10-10）：
  open(dst,'r+b') → OSError [Errno 95] ENOTSUP —— gvfs FUSE 不支持 O_RDWR。
  注意这是 FUSE 能力缺陷，不是 busy/权限，跟 SMB 锁无关。

本脚本分三步，风险递增：
  step0（零风险）: 在【同目录】用 Python 'wb' 新建一个小文件 → 验证 FUSE 写通道是否可用
  step1（零风险）: 若 step0 通过，仅报告 WO 通道可用；不碰真文件（--write 才继续）
  step2（--write）: open(dst,'wb') 写入裁好的新内容；任何异常立即用 /tmp 兜底原样写回

安全：①先把源 hdf5 完整拉到 /tmp/safe_<ep>.hdf5 并断言大小一致；
      ②写失败自动从 SAFE 恢复；恢复也失败时打印手工恢复命令。

用法：
  python3 probe_overwrite_fuse2.py <ep>            # step0+step1，绝不写真文件
  python3 probe_overwrite_fuse2.py <ep> --write    # 真正原地覆盖

判据：
  WO_CREATE_OK        → FUSE 能新建写（O_TRUNC 覆盖有戏）→ 加 --write
  WO_CREATE_FAIL: ... → FUSE 根本不能写 → 彻底放弃 gvfs 路线，转 smbprotocol
  WB_WRITE_OK size=.. → 原地覆盖成功
"""
import os
import sys
import shutil

GVFS = "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data"
DOC = "20261009_AF3A-5_approach_cart"

if len(sys.argv) < 2:
    sys.exit("用法: python3 probe_overwrite_fuse2.py <ep> [--write]")
EP = sys.argv[1]
DO_WRITE = "--write" in sys.argv

HDIR = f"{GVFS}/home_sampled/{DOC}/hdf5"
DST = f"{HDIR}/{EP}.hdf5"
SRC = f"/tmp/trim_tmp/{EP}.trim.tmp.hdf5"
SAFE = f"/tmp/safe_{EP}.hdf5"

# ---------- step0：零风险，验证 FUSE 写通道 ----------
probe = f"{HDIR}/__qc_probe_py.txt"
try:
    with open(probe, "wb") as f:
        f.write(b"hello")
        f.flush()
        os.fsync(f.fileno())
    n = os.path.getsize(probe)
    os.remove(probe)
    print(f"[v] step0 WO_CREATE_OK（FUSE 新建写可用，写了 {n} 字节并已删除）")
except Exception as e:
    sys.exit(f"[RESULT] WO_CREATE_FAIL: {type(e).__name__}: {e}\n"
             f"        → gvfs FUSE 根本不能写，彻底放弃 gvfs 路线，转 smbprotocol。")

# ---------- step1：兜底 ----------
if not os.path.exists(SAFE):
    print("[i] 拉取源 hdf5 到本地兜底 ...", flush=True)
    shutil.copyfile(DST, SAFE)
sz_dst, sz_safe = os.path.getsize(DST), os.path.getsize(SAFE)
print(f"[i] SAFE={SAFE} size={sz_safe}  DST size={sz_dst}")
if sz_safe != sz_dst:
    sys.exit(f"[ABORT] 兜底大小不一致（{sz_safe} != {sz_dst}），拒绝继续。")
print("[v] 闸① 兜底就绪")

if not DO_WRITE:
    print("[i] 干跑结束，未写入真文件。确认要写请加 --write")
    sys.exit(0)

# ---------- step2：原地覆盖 ----------
if not os.path.exists(SRC):
    sys.exit(f"[ABORT] 本地成品不存在: {SRC}")
data = open(SRC, "rb").read()
safe = open(SAFE, "rb").read()
print(f"[i] 待写入 {len(data)} 字节（原 {sz_dst} 字节）", flush=True)
try:
    with open(DST, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
except Exception as e:
    print(f"[FAIL] 写入中断: {type(e).__name__}: {e} —— 立即从 SAFE 恢复")
    try:
        with open(DST, "wb") as f:
            f.write(safe)
            f.flush()
            os.fsync(f.fileno())
        print(f"[restore] 已写回原稿 size={os.path.getsize(DST)}（期望 {sz_safe}）")
    except Exception as e2:
        print(f"[CRITICAL] 自动恢复失败: {type(e2).__name__}: {e2}")
        print(f"          手工恢复: gio copy {SAFE} "
              f"smb://data.local/data/embodiment_data/home_sampled/{DOC}/hdf5/{EP}.hdf5")
    sys.exit(1)

got = os.path.getsize(DST)
print(f"[RESULT] WB_WRITE_OK size={got}（期望 {len(data)}）")
if got != len(data):
    print(f"[WARN] 大小不符！请用 {SAFE} 写回恢复。")
