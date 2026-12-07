#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_doc_integrity.py —— 单文档全维度数据体检（服务器侧，经 gvfs 直读）。

背景
    20261010_AF3A-5_approach_shelf 裁剪交付后，大D 要求「再检查一下这批数据有没有
    问题」。今天已实证过两类隐患：①采集端相机丢帧（ts=0）；②裁剪/推进可能造成的
    帧数不自洽。本脚本把二者 + 更多维度一次性扫完，给出可执行的结论。

检查维度（逐 ep，逐条打印异常，最后汇总）
  ① 可打开性        —— HDF5 能否打开（打不开=文件损坏/下载不完整）
  ② 结构完整性      —— 关键数据集是否齐全（相机双路/关节/flag/hand_status/imu）
  ③ 帧数自洽        —— 【仅记录，不报错】cam 与 joint 帧数可差 1~2（采样率 30Hz
                       两路独立 + 边界效应，非错误）；flag 必须 == joint；
                       hand_status 必须 == joint 的整数倍
  ④ 相机空帧        —— camera/timestamp_ns == 0 的帧（大D 规则：有即判脏）
  ⑤ 相机帧非空      —— 抽样首/中/末帧字节数是否 > 0（与 ④ 互补：能抓到解码失败）
  ⑥ flag 末帧       —— 必须为 2（裁剪铁律：归一化，保留「回合结束」信号）
  ⑦ 时间戳单调      —— cam/joint 严格递增；【非递增降为警告】实测裁剪前后都存在
                       同值重复（采集端丢帧留下的），非裁剪引入
  ⑧ 🔴 对齐质量     —— 【核心指标】每个关节帧到最近相机帧的时间偏差 dt，
                       dt ≤ 16.7ms（相机半帧周期）即良好；超出者单独列出
  ⑨ cam 帧数分布    —— min/中位/max，看是否裁过头
  ⑩ 骨架一致性      —— episodes.json 索引 与 源目录 一一对应（双向差集）

⚠️ 判据演进记录（两次实测纠正，别再退回旧判据）
  2026-10-13 首次写「cam == joint 严格相等」→ 19/20 全报假问题。
  第二次放宽到 |cam-joint| <= 1 → 又冒出「差=2」20+ 条。
  第三次实测（probe_alignment_quality.py，4 个 ep × 裁剪前后）证明：
    · 两路有效速率都精确 30.0Hz（cam 30.00~30.12，joint 29.99~30.01）
    · 帧数差 1~2 是【采样率独立 + 边界效应】，不是数据损坏
    · 裁剪反而把对齐质量提升了 6~14 倍：
        最大偏差 37~76ms（裁剪前）→ 4.6~11ms（裁剪后）
        超出 16.7ms 的关节帧：裁剪前每 ep 1~2 个 → 裁剪后 0 个
      因为闭区间时间窗 [cam_ts[a], cam_ts[b]] 恰好切掉了原始数据首尾的悬空帧。
    ⇒ 故改为【测 dt 而非比帧数】，这才是对齐质量的直接度量。
    ⇒ 【不要改裁剪算法】：改成开区间会真的删掉边界帧，把 5ms 偏差变成 33~67ms。

安全：全程只读，绝不写盘。可随时中断，已查过的会打印进度。

用法（服务器，cwd=~/robot_qc/robot_qc-tools）
    python3 -u verify_doc_integrity.py --doc 20261010_AF3A-5_approach_shelf
    python3 -u verify_doc_integrity.py --doc <doc> --sample 20   # 抽查前20个（快速）
    python3 -u verify_doc_integrity.py --doc <doc> --ep robot_data_20261010_112951
"""
import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

RUN_USER = "/run/user/1017"
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
DOCS_ROOT = Path("/home/lijingjun/robot_qc/documents")

ap = argparse.ArgumentParser()
ap.add_argument("--doc", required=True, help="doc_id")
ap.add_argument("--ep", help="只查这一个 episode_id")
ap.add_argument("--sample", type=int, default=0,
                help=">0 则只随机抽查 N 个（快速体检；0=全查）")
args = ap.parse_args()

DOC = args.doc

REQ = ["camera/left_picture", "camera/right_picture", "camera/timestamp_ns",
       "timestamp_ns", "joint_data", "flag", "hand_status/index",
       "hand_status/finger_angle", "imu_data", "type", "device_name",
       "operator_name"]

problems = []          # [(ep, 维度, 说明)]
warnings = []          # [(ep, 说明)] —— 已知非致命，只提示
stats = {"checked": 0, "bad_open": 0, "zero_ts": 0, "bad_flag": 0,
         "cam_empty": 0, "ts_bad": 0, "struct": 0, "frame_mismatch": 0,
         "frame_gap_big": 0, "align_bad": 0}
cam_counts = []
align_max = []          # 每个 ep 的最大对齐偏差(ms)
align_records = []      # [(ep, 超出容差帧数, 最大偏差ns)] —— 汇总用，避免跨函数累加 int
TOL_NS = 16_700_000     # 16.7ms = 相机半帧周期(33.338/2)，业内通用容差


def add(ep, dim, msg):
    problems.append((ep, dim, msg))


def warn(ep, msg):
    warnings.append((ep, msg))


def check_one(h5, ep):
    """检查单个 HDF5，异常写入 problems/warnings。

    ⚠️ 注意：聚合用的累加量一律【用 += 改 list】或走 stats 字典，绝不在本函数里
    对模块级 int 做 `x = x + 1` 赋值 —— Python 会把它当成本地变量，
    读模块级同名变量时报 UnboundLocalError（2026-10-13 实测踩过）。
    """
    local_align_bad = 0        # 本 ep 超出容差的关节帧数（局部变量，安全）
    local_align_worst = 0      # 本 ep 最大偏差(ns)
    import h5py
    import numpy as np
    try:
        f = h5py.File(str(h5), "r")
    except Exception as e:
        stats["bad_open"] += 1
        add(ep, "①可打开性", "%s: %s" % (type(e).__name__, e))
        return
    try:
        # ② 结构完整性
        miss = [k for k in REQ if k not in f]
        if miss:
            stats["struct"] += 1
            add(ep, "②结构", "缺 %s" % ", ".join(miss))

        n_cam = n_joint = n_flag = None
        cts_all = jts_all = None
        if "camera/timestamp_ns" in f:
            cts = f["camera/timestamp_ns"][()].astype("int64")
            cts_all = cts
            n_cam = len(cts)
            # ④ 相机空帧（大D 规则：>0 即脏）
            z = int((cts == 0).sum())
            if z:
                stats["zero_ts"] += 1
                add(ep, "④相机空帧", "ts=0 的帧 %d/%d (%.1f%%)"
                    % (z, n_cam, 100.0 * z / max(n_cam, 1)))
            # ⑦ 时间戳单调（排除 0 值后判）—— 非递增降为警告
            good = cts[cts > 0]
            if len(good) >= 2:
                nb = int((np.diff(good) <= 0).sum())
                if nb:
                    stats["ts_bad"] += 1
                    warn(ep, "相机 ts 非递增 %d 处（同值重复，采集端丢帧所致）" % nb)
            cam_counts.append(n_cam)

        if "timestamp_ns" in f:
            jts = f["timestamp_ns"][()].astype("int64")
            jts_all = jts
            n_joint = len(jts)
            if len(jts) >= 2:
                nb = int((np.diff(jts) <= 0).sum())
                if nb:
                    stats["ts_bad"] += 1
                    warn(ep, "关节 ts 非递增 %d 处" % nb)

        if "flag" in f:
            n_flag = len(f["flag"][()])

        # ③ 帧数自洽 —— cam 与 joint 帧数差 1~2 属【正常】（采样率独立+边界效应，
        #    见文件头判据演进记录），故只记录不报错；flag 必须严格 == joint。
        ns = [x for x in (n_cam, n_joint) if x is not None]
        if len(ns) == 2 and abs(n_cam - n_joint) > 2:
            stats["frame_gap_big"] += 1
            add(ep, "③帧数差", "cam=%d joint=%d 差=%d（>2 需人工看）"
                % (n_cam, n_joint, abs(n_cam - n_joint)))
        if n_joint is not None and n_flag is not None and n_joint != n_flag:
            stats["frame_mismatch"] += 1
            add(ep, "③帧数自洽", "joint=%d flag=%d 不一致" % (n_joint, n_flag))
        # hand_status 整数倍
        if "hand_status/index" in f and n_joint:
            hs = f["hand_status/index"].shape[0]
            if hs % n_joint != 0:
                stats["frame_mismatch"] += 1
                add(ep, "③帧数自洽", "hand_status=%d 不是 joint=%d 整数倍" % (hs, n_joint))

        # ⑧ 对齐质量（核心指标）：每个关节帧到最近相机帧的时间偏差
        #    dt ≤ 16.7ms（相机半帧周期）= 良好。超过说明该关节帧"找不到对应图像"。
        if cts_all is not None and jts_all is not None and len(cts_all) and len(jts_all):
            _d = np.abs(jts_all[:, None] - cts_all[None, :]).min(axis=1)
            local_align_bad = int((_d > TOL_NS).sum())
            local_align_worst = int(_d.max())
            if local_align_bad:
                stats["align_bad"] += 1
                add(ep, "⑧对齐质量", "超出 %.1fms 的关节帧=%d/%d（最大偏差 %.1fms）"
                    % (TOL_NS / 1e6, local_align_bad, len(_d), local_align_worst / 1e6))
            # 聚合结果一律 list.append（模块级 int 在函数内赋值会被当局部变量 → UnboundLocalError）
            align_max.append(local_align_worst / 1e6)
        align_records.append((ep, local_align_bad, local_align_worst))

        # ⑤ 相机帧非空（抽样首/中/末）
        for cam in ("camera/left_picture", "camera/right_picture"):
            if cam in f:
                ds = f[cam]
                n = ds.shape[0]
                bad = []
                for i in sorted(set([0, n // 2, n - 1])):
                    el = ds[i]
                    b = (el.tobytes() if isinstance(el, np.ndarray)
                         else (bytes(el) if isinstance(el, (bytes, bytearray)) else b""))
                    if len(b) == 0:
                        bad.append(i)
                if bad:
                    stats["cam_empty"] += 1
                    add(ep, "⑤相机帧", "%s 空帧 %s" % (cam.split("/")[-1], bad))

        # ⑥ flag 末帧（裁剪铁律）
        if "flag" in f:
            last = int(f["flag"][()][-1])
            if last != 2:
                stats["bad_flag"] += 1
                add(ep, "⑥flag末帧", "= %d（应为 2）" % last)
    except Exception as e:
        add(ep, "读取", "%s: %s" % (type(e).__name__, e))
    finally:
        try:
            f.close()
        except Exception:
            pass


# ═══════════════ 取待查清单 ═══════════════
epi_path = DOCS_ROOT / DOC / "episodes.json"
if not epi_path.exists():
    sys.exit("[fail] 找不到索引 %s" % epi_path)
d = json.loads(epi_path.read_text(encoding="utf-8"))
eps = d["episodes"] if isinstance(d, dict) else d
print("=" * 68)
print("文档完整性体检: %s" % DOC)
print("索引条目=%d" % len(eps))
print("=" * 68)

targets = []
for e in eps:
    ep = e.get("episode_id")
    root, rel = e.get("_h5_root"), e.get("_h5_rel")
    if not (ep and root and rel):
        continue
    targets.append((ep, GVFS / root / rel))

if args.ep:
    targets = [t for t in targets if t[0] == args.ep]
    if not targets:
        sys.exit("[fail] 索引里没有 ep %s" % args.ep)

# ⑨ 骨架一致性（双向差集）
idx_ids = set(e.get("episode_id") for e in eps)
src_dirs = []
for r in ("origin", "home_sampled", "pazhou", "data_1"):
    p = GVFS / r / DOC / "hdf5"
    if p.is_dir():
        src_dirs.append((r, p))
src_ids = set()
for r, p in src_dirs:
    try:
        for f in p.iterdir():
            if f.suffix == ".hdf5":
                src_ids.add(f.stem)
    except Exception as e:
        print("[warn] 枚举 %s 失败: %s" % (r, e))
print("源目录=%s 源文件=%d" % ([r for r, _ in src_dirs], len(src_ids)))
only_idx = sorted(idx_ids - src_ids)
only_src = sorted(src_ids - idx_ids)
print("索引有源无=%d  源有索引无=%d" % (len(only_idx), len(only_src)))
if only_idx:
    print("   索引有源无(幽灵索引): %s%s" % (only_idx[:8],
                                          " ..." if len(only_idx) > 8 else ""))
if only_src:
    print("   源有索引无(未收录/未标注): %s%s" % (only_src[:8],
                                              " ..." if len(only_src) > 8 else ""))

if args.sample and len(targets) > args.sample:
    random.seed(20261013)
    targets = random.sample(targets, args.sample)
    print("【抽查模式】随机抽 %d 个（全量 %d）" % (args.sample, len(eps)))

# ═══════════════ 逐个检查 ═══════════════
print("\n[逐个检查] 开始 …")
t0 = time.time()
for i, (ep, h5) in enumerate(targets):
    if not h5.exists():
        stats["bad_open"] += 1
        add(ep, "①可打开性", "源文件不存在: %s" % h5)
        continue
    check_one(h5, ep)
    stats["checked"] += 1
    if (i + 1) % 50 == 0:
        print("   进度 %d/%d  问题=%d  用时 %.1f 分"
              % (i + 1, len(targets), len(problems), (time.time() - t0) / 60))

# ═══════════════ 汇总 ═══════════════
el = (time.time() - t0) / 60
print("\n" + "=" * 68)
print("【体检汇总】检查 %d 个 ep，用时 %.1f 分" % (stats["checked"], el))
print("-" * 68)
print("  打不开        : %d" % stats["bad_open"])
print("  结构缺件      : %d" % stats["struct"])
print("  帧数不自洽    : %d" % stats["frame_mismatch"])
print("  相机空帧(ts=0): %d" % stats["zero_ts"])
print("  相机帧真空    : %d" % stats["cam_empty"])
print("  flag末帧≠2    : %d" % stats["bad_flag"])
print("  时间戳非递增  : %d (降为警告：采集端同值重复，裁剪前后都存在)" % stats["ts_bad"])
print("  帧数差>2      : %d" % stats["frame_gap_big"])
print("-" * 68)
# 🔴 对齐质量 = 核心指标
if align_max:
    am = sorted(align_max)
    print("  🔴 对齐质量（每个关节帧到最近相机帧的偏差）")
    print("     容差阈值   : %.1fms（相机半帧周期）" % (TOL_NS / 1e6))
    print("     最大偏差   : min=%.1fms  中位=%.1fms  max=%.1fms"
          % (am[0], am[len(am) // 2], am[-1]))
    print("     达标 ep    : %d/%d（最大偏差 ≤ 容差）"
          % (len(align_max) - stats["align_bad"], len(align_max)))
    print("     超出总帧数 : %d"
          % sum(r[1] for r in align_records))
    if align_max[-1] <= TOL_NS / 1e6:
        print("     → ✅ 全部 ep 对齐达标，最大偏差 %.1fms < %.1fms"
              % (align_max[-1], TOL_NS / 1e6))
    else:
        print("     → ⚠️ 有 ep 超出容差，见下方问题清单")
print("-" * 68)
print("  索引有源无    : %d" % len(only_idx))
print("  源有索引无    : %d" % len(only_src))
if cam_counts:
    cc = sorted(cam_counts)
    print("  cam 帧数分布  : min=%d  中位=%d  max=%d  总计=%d"
          % (cc[0], cc[len(cc) // 2], cc[-1], len(cc)))
print("-" * 68)
if warnings:
    print("⚠️  警告 %d 条（非致命，已知正常现象）：" % len(warnings))
    for ep, msg in warnings[:8]:
        print("   · %s : %s" % (ep[-12:], msg))
    if len(warnings) > 8:
        print("   ... 其余 %d 条同类" % (len(warnings) - 8))
if problems:
    print("❌  发现 %d 个问题，逐条列出：" % len(problems))
    for ep, dim, msg in problems:
        print("   [%s] %s : %s" % (dim, ep, msg))
else:
    print("✅ 全部通过，未发现任何问题")
print("=" * 68)
sys.exit(1 if problems else 0)
