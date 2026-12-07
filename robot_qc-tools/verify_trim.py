#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_trim.py —— 取证式核验单次 trim 的正确性（只读，绝不写任何文件）。

布局已取证（2026-09-18 服务器真实输出）：
  Keyframes JSON : GVFS/quality_check/Keyframes/<doc_id>/<ep>.json
      字段       : doc_id, episode_id, total_frames, fps, frame_base,
                   theme, valid_segment=[{start,end}], label=[{start,end,desc}]
      frame_base : 0 表示 JSON 内帧号 0-based（trim 内部 +1 转 1-based）
  备份            : GVFS/origin/.qc_trim_backup/<源根>_<doc>_hdf5_<ep>.hdf5.bak
                   文件名编码了源根（origin/home_sampled/pazhou/data_1）

核验四项（相机帧空间 0-based；joint 按相机时间窗对齐）：
  [1] 相机帧数 == 预期保留数（由 valid_segment 在【原文件】帧数上算）
  [2] 相机帧逐字节 == 备份对应帧（段内帧无损、未错位）
  [3] 段外帧已删除（trimmed 相机帧数 < 原相机帧数）
  [4] joint 按时间戳对齐（trimmed joint 帧 == 备份中落在相机时间窗内的帧）

用法：
  python3 verify_trim.py --doc <doc> --ep <ep>            # 单 ep canary（全量比对）
  python3 verify_trim.py --doc <doc>                      # 整 doc 批量（抽样比对提速）
  python3 verify_trim.py --doc <doc> --full               # 整 doc 也全量比对
"""
import os, sys, json, argparse
from pathlib import Path
import numpy as np
import h5py

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"
BACKUP_ROOT = GVFS / "origin" / ".qc_trim_backup"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


def find_hdf5(ep):
    """定位裁剪后的（当前线上）HDF5，返回 (源根路径, 文件)。"""
    for r in SOURCE_ROOTS:
        try:
            hits = list((GVFS / r).glob(f"**/{ep}.hdf5"))
        except OSError:
            continue
        if hits:
            return (GVFS / r), hits[0]
    return None, None


def load_kf(doc, ep):
    """加载该 ep 的 Keyframes JSON。已知布局 Keyframes/<doc_id>/<ep>.json。"""
    p = KF / doc / f"{ep}.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    # 兜底：递归找（极少数历史布局）
    for f in KF.rglob(f"{ep}.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("episode_id") == ep and (d.get("doc_id") == doc or doc is None):
            return d
    return None


def segments(kf):
    """从 Keyframes JSON 抽保留集 (1-based 段)，与 trim 脚本同款逻辑。"""
    shift = 1 if kf.get("frame_base") == 0 else 0
    vs = kf.get("valid_segment")
    out = []
    if isinstance(vs, list) and vs:                      # C4：以有效片段区为保留集
        for s in vs:
            try:
                out.append((int(s["start"]) + shift, int(s["end"]) + shift))
            except (KeyError, TypeError, ValueError):
                continue
        return out
    for l in kf.get("label") or []:                      # C3 回退
        try:
            out.append((int(l["start"]) + shift, int(l["end"]) + shift))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _cam_mask(segs, n_cam):
    mask = np.zeros(n_cam, dtype=bool)
    for (s, e) in segs:
        a = max(0, s - 1)
        b = min(n_cam - 1, e - 1)
        mask[a:b + 1] = True
    return mask


def _joint_mask(segs, cam_ts, joint_ts):
    mask = np.zeros(len(joint_ts), dtype=bool)
    for (s, e) in segs:
        a = max(0, s - 1)
        b = min(len(cam_ts) - 1, e - 1)
        t0, t1 = cam_ts[a], cam_ts[b]
        mask |= (joint_ts >= t0) & (joint_ts <= t1)
    return mask


def verify_ep(doc, ep, full=False):
    kf = load_kf(doc, ep)
    if not kf:
        return f"BAD 异常 — 无 Keyframes JSON ({doc}/{ep})"
    segs = segments(kf)
    if not segs:
        return f"BAD 异常 — Keyframes 无 valid_segment/label ({ep})"
    src_root, h5 = find_hdf5(ep)
    if not h5:
        return f"BAD 异常 — 未找到裁剪后 HDF5 ({ep})"

    # 备份路径构造（与 trim 脚本完全一致）
    bak = BACKUP_ROOT / (h5.relative_to(GVFS).as_posix().replace("/", "_") + ".bak")
    if not bak.exists():
        return f"BAD 异常 — 无备份 {bak.name}"

    try:
        with h5py.File(h5, "r") as f, h5py.File(bak, "r") as g:
            cam_ts = f["camera/timestamp_ns"][()].astype(np.int64)
            bak_cam_ts = g["camera/timestamp_ns"][()].astype(np.int64)
            joint_ts = f["timestamp_ns"][()].astype(np.int64)
            bak_joint_ts = g["timestamp_ns"][()].astype(np.int64)
            n_cam = len(cam_ts)
            n_cam_bak = len(bak_cam_ts)
            n_joint = len(joint_ts)
            n_joint_bak = len(bak_joint_ts)

            # [1] 相机帧数 == 预期（预期在【原文件】帧数上算）
            exp_cam = int(_cam_mask(segs, n_cam_bak).sum())
            ok1 = (n_cam == exp_cam)

            # [3] 段外已删
            ok3 = (n_cam < n_cam_bak)

            # 保留集索引（基于原文件）
            kept_idx = np.where(_cam_mask(segs, n_cam_bak))[0]

            # [2] 相机帧逐字节 == 备份对应帧
            cam_idx = list(kept_idx) if full else (list(kept_idx[:10]) + ([kept_idx[-1]] if len(kept_idx) else []))
            ok2 = True
            for i in cam_idx:
                a = np.asarray(f["camera/left_picture"][i])
                b = np.asarray(g["camera/left_picture"][i])
                if a.shape != b.shape or not np.array_equal(a, b):
                    ok2 = False
                    break

            # [4] joint 按时间窗对齐 + 逐字节 == 备份对应帧
            jmask = _joint_mask(segs, bak_cam_ts, bak_joint_ts)
            exp_joint = int(jmask.sum())
            ok4 = (n_joint == exp_joint)
            kept_j = np.where(jmask)[0]
            ok4b = (len(kept_j) == n_joint)
            if ok4b:
                j_idx = list(kept_j) if full else (list(kept_j[:10]) + ([kept_j[-1]] if len(kept_j) else []))
                for j in j_idx:
                    if not np.array_equal(np.asarray(f["joint_data"][j]), np.asarray(g["joint_data"][j])):
                        ok4b = False
                        break
    except Exception as e:
        return f"BAD 异常 — 读取失败 {type(e).__name__}: {e} ({ep})"

    allok = ok1 and ok2 and ok3 and ok4 and ok4b
    tag = "OK " if allok else "BAD"
    samp = "" if full else " (抽样)"
    return (f"{tag} {ep}: cam {n_cam_bak}→{n_cam}(预期{exp_cam},{'✓' if ok1 else '✗'}[1]) | "
            f"cam字节{'✓' if ok2 else '✗'}[2]{samp} | 段外已删{'✓' if ok3 else '✗'}[3] | "
            f"joint {n_joint_bak}→{n_joint}(预期{exp_joint},{'✓' if ok4 else '✗'}[4]) | "
            f"joint字节{'✓' if ok4b else '✗'}[4b]{samp}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True, help="doc_id")
    ap.add_argument("--ep", help="单个 episode_id（canary，默认全量比对）")
    ap.add_argument("--full", action="store_true", help="整 doc 也做全量逐字节比对")
    args = ap.parse_args()

    if args.ep:
        print(verify_ep(args.doc, args.ep, full=True))
        return

    doc_dir = KF / args.doc
    if not doc_dir.is_dir():
        print(f"BAD 异常 — 无 Keyframes/<doc> 目录: {doc_dir}")
        return
    eps = sorted(p.stem for p in doc_dir.glob("*.json"))
    print(f"整 doc 校验目标数={len(eps)}")
    n_ok = n_bad = 0
    for ep in eps:
        try:
            r = verify_ep(args.doc, ep, full=args.full)
        except Exception as e:
            r = f"BAD 异常 — {type(e).__name__}: {e} ({ep})"
        print(r)
        if r.startswith("OK"):
            n_ok += 1
        else:
            n_bad += 1
    print(f"[汇总] 正确={n_ok} 异常={n_bad}")


if __name__ == "__main__":
    main()
