"""rebuild_joints.py —— 通用版：从【当前已裁 HDF5】重抽 joint 数据写回 JointStatus.txt，
对齐裁后真帧数。任何 doc trim 后 joint 曲线比视频长一截，都能用本脚本修。

问题背景：裁剪后 HDF5 帧数已缩到裁后值，但 JointStatus.txt 停在裁前帧数，
导致仪表盘 joint 曲线比视频长一截。本脚本从【当前已裁 HDF5】重新抽取 joint 数据写回
JointStatus.txt，对齐裁后真帧数。不碰视频、不重裁。

兼容 episodes.json 两种结构：
  - dict（实测）：{"_source","doc_id","episodes":{episode_id: meta}}
  - list（旧格式）：[{"episode_id":..., ...}, ...]

用法（服务器，任意 cwd 均可——脚本内部自动 chdir multi_user_qc）：
    python3 rebuild_joints.py --doc 20260905_26AF3B060004_pazhou_slidedoor
    python3 rebuild_joints.py --doc <doc> --check          # 只诊断不写盘
    python3 rebuild_joints.py --doc <doc> --sample 5       # 先试前 5 篇
依赖：脚本会 import build_episodes / config（自动把 multi_user_qc 加入 sys.path）。
"""
import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE.parent / "multi_user_qc" if (HERE.parent / "multi_user_qc").is_dir() else HERE
if str(MUQC) not in sys.path:
    sys.path.insert(0, str(MUQC))

import numpy as np


def load_episodes(doc, DOCUMENTS_DIR):
    """返回 [(epid, meta), ...]。优先读 documents/<doc>/episodes.json，缺失则扫源根枚举。"""
    ep_json = DOCUMENTS_DIR / doc / "episodes.json"
    if ep_json.exists():
        d = json.loads(ep_json.read_text(encoding="utf-8"))
        eps = d.get("episodes", d) if isinstance(d, dict) else d
        if isinstance(eps, dict):
            return list(eps.items())
        if isinstance(eps, list):
            return [(e["episode_id"], e) for e in eps]
        print("UNKNOWN episodes structure"); sys.exit(1)
    print("[warn] episodes.json 不存在（%s），回退扫源根枚举" % ep_json)
    # 回退：从 DOC_SOURCE_ROOTS 找 <root>/<doc>/hdf5/*.hdf5
    import config as C
    items = []
    for _name, root in C.DOC_SOURCE_ROOTS:
        h5dir = root / doc / "hdf5"
        if h5dir.is_dir():
            for name in sorted(os.listdir(h5dir)):
                if name.endswith(".hdf5"):
                    items.append((name[:-5], {"_h5_rel": "%s/hdf5/%s" % (doc, name),
                                              "_h5_root": _name}))
    if not items:
        print("NO SOURCE HDF5 found for doc %s" % doc); sys.exit(1)
    return items


def discover_root(doc, C):
    """遍历 config.DOC_SOURCE_ROOTS，找出真正含本 doc 源 HDF5 的根（只测一次目录存在）。"""
    for name, root in C.DOC_SOURCE_ROOTS:
        if (root / doc / "hdf5").exists():
            return name, root
    return None, None


def diagnose(EP, doc, epid):
    """读 JointStatus.txt，返回 (maxabs, nrows) 或 (None, None)。"""
    js = EP / doc / "hdf5" / epid / "JointStatus.txt"
    try:
        arr = np.loadtxt(str(js))
        mx = float(np.abs(arr).max()) if arr.size else 0.0
        nrows = arr.shape[0] if arr.ndim == 2 else (arr.size if arr.size else 0)
        return mx, nrows
    except Exception:
        return None, None


def main():
    ap = argparse.ArgumentParser(description="通用版：trim 后从已裁 HDF5 重抽 JointStatus.txt")
    ap.add_argument("--doc", required=True, help="文档 ID，如 20260905_26AF3B060004_pazhou_slidedoor")
    ap.add_argument("--check", action="store_true",
                    help="只诊断（对比现有 JointStatus 与 HDF5 帧数/是否全0），不写盘")
    ap.add_argument("--sample", type=int, default=0, help="仅处理前 N 篇（0=全量）")
    a = ap.parse_args()

    try:
        import build_episodes
        import config
    except Exception as e:
        print("IMPORT FAIL:", type(e).__name__, e); sys.exit(1)

    DOC = a.doc
    EP = Path(str(build_episodes.EPISODES_ROOT))
    print("EPISODES_ROOT =", EP)

    name, doc_root = discover_root(DOC, config)
    if doc_root is None:
        print("NO SOURCE ROOT for doc %s (checked %d roots)"
              % (DOC, len(config.DOC_SOURCE_ROOTS))); sys.exit(1)
    print("doc source root = [%s] %s" % (name, doc_root))

    items = load_episodes(DOC, config.DOCUMENTS_DIR)
    print("episodes count =", len(items))

    ok = bad = 0
    zero_eps = []
    mismatch_eps = []
    for epid, e in items:
        if a.sample and (ok + bad) >= a.sample:
            break
        rel = e.get("_h5_rel") or "%s/hdf5/%s.hdf5" % (DOC, epid)
        full = doc_root / rel
        if not full.exists():
            bad += 1
            print("MISSING SRC", epid)
            continue
        if a.check:
            # 诊断：读 HDF5 真帧数 + 现有 JointStatus
            try:
                import h5py
                with h5py.File(str(full), "r") as h5:
                    frames = h5["joint_data"].shape[0]
            except Exception as ex:
                bad += 1
                print("ERR", epid, type(ex).__name__, ex)
                continue
            mx, nrows = diagnose(EP, DOC, epid)
            if mx is None:
                print("NO-JS  ", epid, "hdf5_frames=%d JointStatus=缺失" % frames)
                mismatch_eps.append(epid)
            elif mx == 0.0:
                print("ZERO   ", epid, "hdf5_frames=%d maxabs=0 rows=%d" % (frames, nrows))
                zero_eps.append(epid)
            elif nrows != frames:
                print("MISMATCH", epid, "hdf5_frames=%d js_rows=%d" % (frames, nrows))
                mismatch_eps.append(epid)
            else:
                print("OK     ", epid, "frames=%d maxabs=%.3f" % (frames, mx))
                ok += 1
            continue
        # 正式 rebuild
        try:
            r = build_episodes.build_one(rel, force=True, joint_only=True, root_path=doc_root)
        except Exception as ex:
            bad += 1
            print("ERR", epid, type(ex).__name__, ex)
            continue
        if r != "ok":
            bad += 1
            print("NOT-OK", epid, r)
            continue
        mx, nrows = diagnose(EP, DOC, epid)
        if mx is None:
            bad += 1
            print("NO-JS  ", epid, "rebuild 后仍无 JointStatus")
            continue
        ok += 1
        if mx == 0.0:
            zero_eps.append(epid)
            print("ZERO   ", epid, "maxabs=0 rows=%d" % nrows)
        else:
            print("NONZERO", epid, "maxabs=%.3f rows=%d" % (mx, nrows))

    print("-" * 50)
    if a.check:
        print("【check 模式·未写盘】OK=%d 异常=%d (zero=%d mismatch=%d)"
              % (ok, bad + len(mismatch_eps), len(zero_eps), len(mismatch_eps)))
        if mismatch_eps:
            print("建议 rebuild 的 ep（帧数不符/缺 JointStatus）：")
            print("  ", mismatch_eps)
        if zero_eps:
            print("仍全0的 ep（需查源 HDF5 是否本身无电流信号）：")
            print("  ", zero_eps)
    else:
        print("done ok=%d bad=%d zero=%d" % (ok, bad, len(zero_eps)))
        if zero_eps:
            print("STILL-ZERO:", zero_eps)


if __name__ == "__main__":
    main()
