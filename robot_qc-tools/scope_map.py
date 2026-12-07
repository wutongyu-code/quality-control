#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
scope_map.py —— 只读摸底：整 doc 每个 ep 的【裁剪状态 × 当前标注】一致性（不写任何文件）。

目的：verify_trim.py 逐字节比对太慢（per-ep 4 次递归 glob + 逐帧读像素）。
本脚本只回答"范围有多大"：
  - 每个 ep 当前标注(valid_segment)预期保留多少相机帧（用 JSON 自带 total_frames 算，不读备份）；
  - 裁剪后 HDF5 实际相机帧数是多少；
  - 是否有备份（有备份=裁过，无备份=从没裁）。
只读：打开 HDF5 仅取 camera/timestamp_ns.shape[0]（元数据，不读像素）；不写盘。

输出每行: <状态> <ep> 裁后=<n> 预期=<exp> 备份=<Y/N>
状态:
  OK        裁后==预期（数据匹配当前标注）
  MISMATCH  裁后≠预期（数据过期/标注改过，需决策）
  UNTRIM    有标注但无备份（从没裁过，或 frac>=1 跳过）
  NOHDF5    标注存在但找不到源 HDF5
  NOSEG     标注无 valid_segment/label（无法算预期）
末行列汇总计数。

用法: python3 scope_map.py --doc <doc>
"""
import os, sys, json, argparse
from pathlib import Path
import h5py

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"
BACKUP_ROOT = GVFS / "origin" / ".qc_trim_backup"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


def expected_kept(kf, total):
    """当前标注预期保留的相机帧数（在 total_frames 上算并集掩码）。"""
    if total is None or total <= 0:
        return None
    shift = 1 if kf.get("frame_base") == 0 else 0
    mask = [False] * total
    segs = []
    vs = kf.get("valid_segment")
    if isinstance(vs, list) and vs:
        for s in vs:
            try:
                segs.append((int(s["start"]) + shift, int(s["end"]) + shift))
            except (KeyError, TypeError, ValueError):
                continue
    else:
        for l in kf.get("label") or []:
            try:
                segs.append((int(l["start"]) + shift, int(l["end"]) + shift))
            except (KeyError, TypeError, ValueError):
                continue
    for s, e in segs:
        a = max(0, s - 1)
        b = min(total - 1, e - 1)
        for i in range(a, b + 1):
            mask[i] = True
    return sum(mask)


def build_ep_map(doc):
    """一次性建 ep->h5 映射：只走 <root>/<doc> 子树（4 次小遍历，远快于 per-ep 4 次全量 glob）。"""
    m = {}
    for r in SOURCE_ROOTS:
        d = GVFS / r / doc
        if not d.is_dir():
            continue
        try:
            for h5 in d.glob("**/*.hdf5"):
                m.setdefault(h5.stem, h5)
        except OSError:
            continue
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    args = ap.parse_args()
    doc = args.doc

    doc_dir = KF / doc
    if not doc_dir.is_dir():
        print(f"无 Keyframes/<doc> 目录: {doc_dir}")
        return

    epmap = build_ep_map(doc)

    cnt = {"OK": 0, "MISMATCH": 0, "UNTRIM": 0, "NOHDF5": 0, "NOSEG": 0}
    jsons = sorted(p.stem for p in doc_dir.glob("*.json"))
    print(f"整 doc JSON 数={len(jsons)} | 源 HDF5 命中数={len(epmap)}")
    for ep in jsons:
        try:
            kf = json.loads((doc_dir / f"{ep}.json").read_text(encoding="utf-8"))
        except Exception as e:
            print(f"NOSEG {ep}  (JSON 读失败 {type(e).__name__})")
            cnt["NOSEG"] += 1
            continue
        total = kf.get("total_frames")
        exp = expected_kept(kf, total)
        h5 = epmap.get(ep)
        if h5 is None:
            print(f"NOHDF5 {ep}  预期={exp}  (标注在但找不到源 HDF5)")
            cnt["NOHDF5"] += 1
            continue
        bak = BACKUP_ROOT / (h5.relative_to(GVFS).as_posix().replace("/", "_") + ".bak")
        has_bak = bak.exists()
        try:
            with h5py.File(h5, "r") as f:
                n_cam = f["camera/timestamp_ns"].shape[0]
        except Exception as e:
            print(f"NOHDF5 {ep}  (HDF5 打开失败 {type(e).__name__})")
            cnt["NOHDF5"] += 1
            continue
        if exp is None:
            print(f"NOSEG {ep}  裁后={n_cam} 备份={'Y' if has_bak else 'N'}  (无 valid_segment/label)")
            cnt["NOSEG"] += 1
        elif not has_bak:
            print(f"UNTRIM {ep}  裁后={n_cam} 预期={exp} 备份=N  (有标注但从没裁)")
            cnt["UNTRIM"] += 1
        elif n_cam == exp:
            print(f"OK {ep}  裁后={n_cam} 预期={exp} 备份=Y")
            cnt["OK"] += 1
        else:
            print(f"MISMATCH {ep}  裁后={n_cam} 预期={exp} 备份={'Y' if has_bak else 'N'}")
            cnt["MISMATCH"] += 1

    print(f"[汇总] OK={cnt['OK']} MISMATCH={cnt['MISMATCH']} UNTRIM(无备份)={cnt['UNTRIM']} "
          f"NOHDF5={cnt['NOHDF5']} NOSEG={cnt['NOSEG']}")


if __name__ == "__main__":
    main()
