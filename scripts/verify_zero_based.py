#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_zero_based.py —— 验收：Keyframes JSON 是否已【纯 0-based 且完整覆盖裁剪后视频】。

背景：
  reindex_kf_zero.py（B 步骤）把 valid_segment/label 重索引到裁剪后 0-based 帧空间；
  rebuild_mp4_doc.py 把 mp4 重建成与裁后 HDF5 等帧数。本脚本做最后的交叉验收，
  无需开浏览器目视即可判死「KF 与视频完全对齐」。

判据（三条全过 = 对齐）：
  ① 首段 start == 0                     （0-based，不再带原始帧偏移）
  ② 各段长度之和 == HDF5 相机帧数 n_cam （保留集 == 裁剪后视频的全部内容）
  ③ 最大 end == n_cam - 1               （不越界）
  注：mp4 == n_cam 由 rebuild_mp4_doc.py 预检「将重建=0」单独保证，本脚本不重复查视频。

用法（服务器 SSH；脚本放 scripts/）：
  python3 verify_zero_based.py --doc <doc>
  python3 verify_zero_based.py --all
"""
import os
import sys
import json
import argparse
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))
import config  # noqa: E402

import h5py  # noqa: E402

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


def _iter_episodes(dd):
    """兼容 episodes.json 的 episodes 为 dict{epid:meta} 或 list[meta] 两种结构。"""
    eps = dd.get("episodes", dd) if isinstance(dd, dict) else dd
    if isinstance(eps, dict):
        for epid, meta in eps.items():
            if isinstance(meta, dict):
                yield epid, meta
    elif isinstance(eps, list):
        for e in eps:
            if isinstance(e, dict) and e.get("episode_id"):
                yield e["episode_id"], e


def _load_doc_index(doc):
    """本地 documents/<doc>/episodes.json → {episode_id:(_h5_root,_h5_rel)}。"""
    epi = config.DOCUMENTS_DIR / doc / "episodes.json"
    if not epi.exists():
        return {}
    try:
        dd = json.loads(epi.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for epid, meta in _iter_episodes(dd):
        root = meta.get("_h5_root")
        rel = meta.get("_h5_rel")
        if root and rel:
            out[epid] = (root, rel)
    return out


def _find_hdf5(ep, idx=None):
    """优先走本地索引（快），否则回落 gvfs 递归 glob。只返回 h5 路径。"""
    if idx:
        t = idx.get(ep)
        if t:
            h5 = GVFS / t[0] / t[1]
            if h5.exists():
                return h5
    for r in SOURCE_ROOTS:
        hits = list((GVFS / r).glob(f"**/{ep}.hdf5"))
        if hits:
            return hits[0]
    return None


def _cam_frames(h5):
    try:
        with h5py.File(h5, "r") as f:
            cam = f.get("camera")
            if isinstance(cam, h5py.Group) and isinstance(cam.get("left_picture"), h5py.Dataset):
                return int(cam["left_picture"].shape[0])
    except Exception:
        return None
    return None


def check_one(kf_path, idx=None):
    ep = kf_path.stem
    try:
        d = json.loads(kf_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return "fail", f"json-read-fail:{e}"
    vs = d.get("valid_segment")
    if not isinstance(vs, list) or not vs:
        return "skip", None
    try:
        segs = sorted((int(s["start"]), int(s["end"])) for s in vs)
    except (KeyError, TypeError, ValueError) as e:
        return "fail", f"seg-parse-fail:{e}"
    if not segs:
        return "skip", None

    h5 = _find_hdf5(ep, idx)
    if not h5:
        return "fail", "no-hdf5"
    n_cam = _cam_frames(h5)
    if n_cam is None:
        return "fail", "cam-read-fail"

    total = sum(e - s + 1 for s, e in segs)
    max_end = max(e for _, e in segs)
    why = []
    if segs[0][0] != 0:
        why.append(f"首段start={segs[0][0]}≠0(仍是原始帧空间?)")
    if total != n_cam:
        why.append(f"段长和={total}≠cam={n_cam}")
    if max_end != n_cam - 1:
        why.append(f"max_end={max_end}≠cam-1={n_cam-1}")
    return ("ok" if not why else "fail"), (";".join(why) if why else None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", help="限定文档")
    ap.add_argument("--all", action="store_true", help="扫全部文档")
    a = ap.parse_args()

    if a.doc:
        docs = [a.doc]
    elif a.all:
        docs = sorted(p.name for p in KF.iterdir()
                      if p.is_dir() and not p.name.startswith("."))
    else:
        print("需 --doc <doc> 或 --all")
        return

    tot_ok = tot_fail = tot_skip = 0
    for doc in docs:
        dd = KF / doc
        if not dd.is_dir():
            print(f"[FAIL] {doc}: Keyframes 目录不存在")
            continue
        idx = _load_doc_index(doc)
        ok = fail = skip = 0
        bad = []
        for f in sorted(dd.glob("*.json")):
            r, w = check_one(f, idx)
            if r == "ok":
                ok += 1
            elif r == "skip":
                skip += 1
            else:
                fail += 1
                bad.append((f.stem, w))
        print(f"{doc}: ok={ok} fail={fail} skip(无valid_segment)={skip}")
        for name, w in bad:
            print(f"   [FAIL] {name}: {w}")
        tot_ok += ok
        tot_fail += fail
        tot_skip += skip
    print(f"[总汇总] ok={tot_ok} fail={tot_fail} skip={tot_skip}")


if __name__ == "__main__":
    main()
