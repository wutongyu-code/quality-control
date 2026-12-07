#!/usr/bin/env python3
"""一键验证一个 doc 在「一键裁剪流水线」跑完后是否真正全部对齐。

设计目标（大D 要求：多层验证 + 重点 HDF5 真值）：
  L0  episodes.json 结构（dict / _episodes / 条目数）
  L1  四数聚合：源HDF5(存在) / json标注 / Keyframes / 索引episodes 是否全等
  L2  逐 ep 一一对应：源HDF5、JointStatus.txt、mp4、Keyframes、json 是否齐全
  L3  ★HDF5 真值核验（最重要）：
        - joint_data.shape[0] == JointStatus.txt 行数（帧对齐）
        - joint_data 全局 maxabs > 0（不是全 0 残留，正是本次事故根因）
        - camera 帧数 > 0（视频数据在）
        - counter 连续无丢帧
  L4  集合一致性：episode_id 集 == 源stem集 == 产物dir集 == Keyframes集 == json集
  => 结论 PASS / FAIL + 各层计数

性能（gvfs 实测）：joint_data 仅 ~112KB/文件，camera 只取 shape 不读数据，
51 个 ep 全量 HDF5 核验约数十秒，远快于想象。

用法（服务器，任意 cwd 均可——脚本内部自动 chdir multi_user_qc）：
    python3 verify_doc_complete.py --doc 20260916_26AF3B060004_pazhou_1
    python3 verify_doc_complete.py --doc <doc> --sample 5      # 仅深验前5个 HDF5
    python3 verify_doc_complete.py --doc <doc> --skip-hdf5     # 跳过 L3（仅结构层）
输出判读：末尾 [结论] PASS 即四层全过；任意层 FAIL 会列出具体 ep。
"""
import argparse
import json
import os
import sys
import qc_paths
import time
from pathlib import Path

import numpy as np

GVFS_EMBODIMENT = Path(
    "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data"
)


# ---------------------------------------------------------------------------
# 路径解析（沿用 rebuild_joints.py 的已验证逻辑，自动发现，不靠假设）
# ---------------------------------------------------------------------------
def load_eps(doc, qc_dir):
    ep_json = Path.home().joinpath("robot_qc", "documents", doc, "episodes.json")
    if ep_json.exists():
        d = json.loads(ep_json.read_text())
        eps = d["episodes"] if isinstance(d, dict) else d
        return eps, ep_json
    print("[warn] episodes.json 不存在（%s），回退扫源目录枚举" % ep_json)
    eps = []
    for r in sorted(os.listdir(GVFS_EMBODIMENT)):
        h5dir = GVFS_EMBODIMENT / r / doc / "hdf5"
        if h5dir.is_dir():
            for name in sorted(os.listdir(h5dir)):
                if name.endswith(".hdf5"):
                    eps.append({"episode_id": name[:-5], "_h5_root": r,
                                "_h5_rel": "%s/hdf5/%s" % (doc, name)})
    return eps, None


def find_src(rel, root):
    """返回源 HDF5 真实路径（优先 _h5_root，缺失则跨根兜底）。"""
    if root:
        p = GVFS_EMBODIMENT / root / rel
        if p.exists():
            return p
    for r in sorted(os.listdir(GVFS_EMBODIMENT)):
        p = GVFS_EMBODIMENT / r / rel
        if p.exists():
            return p
    return None


def list_names(folder: Path):
    if not folder.is_dir():
        return []
    return [f.name for f in folder.iterdir()]


def prod_dir(EP: Path, doc: str, e: dict) -> Path:
    """产物目录 = EPISODES_ROOT / _h5_rel.parent / _h5_rel.stem。

    与 backend/app.py 的 _episode_assets_dir()（L250-260）同一条公式，不可硬编码层级：
      嵌套布局 _h5_rel=<doc>/hdf5/<ep>.hdf5          -> EP/<doc>/hdf5/<ep>/
      平铺布局 _h5_rel=<doc>/<ep>.hdf5                -> EP/<doc>/<ep>/
    历史上本脚本写死EP/<doc>/hdf5/<ep>/，对平铺源文档会全量假报"缺mp4"。
    """
    rel = e.get("_h5_rel") if isinstance(e, dict) else None
    if not rel:
        epid = e.get("episode_id") if isinstance(e, dict) else None
        if not epid:
            return EP / doc / "__no_episode_id__"
        rel = "%s/hdf5/%s.hdf5" % (doc, epid)
    p = Path(rel)
    return EP / p.parent / p.stem


def prod_dirs_all(EP: Path, doc: str) -> dict:
    """扫描该doc 下所有产物目录（两种布局都吃），返回 {episode_id: Path}。"""
    out = {}
    base = EP / doc
    if not base.is_dir():
        return out
    for p in base.iterdir():
        if not p.is_dir():
            continue
        if p.name == "hdf5":# 嵌套布局：EP/<doc>/hdf5/<ep>/
            for q in p.iterdir():
                if q.is_dir():
                    out[q.name] = q
        else:                     # 平铺布局：EP/<doc>/<ep>/
            out[p.name] = p
    return out


# ---------------------------------------------------------------------------
# 各层验证
# ---------------------------------------------------------------------------
def verify(doc, sample, skip_hdf5):
    qc_dir = qc_paths.ensure_qc_on_path()
    os.chdir(qc_dir)
    try:
        import build_episodes
    except Exception as e:
        print("IMPORT FAIL:", type(e).__name__, e)
        sys.exit(1)

    EP = Path(str(build_episodes.EPISODES_ROOT))
    QC = EP.parent  # .../quality_check
    kf_dir = QC / "Keyframes" / doc
    json_dir = QC / "json" / doc

    print("EPISODES_ROOT =", EP)
    print("Keyframes dir =", kf_dir)
    print("json dir      =", json_dir)
    print("=" * 64)

    # ---- L0 ----
    eps, ep_json = load_eps(doc, qc_dir)
    print("\n[L0] episodes.json")
    if ep_json is None:
        print("  回退枚举，条目=%d" % len(eps))
    else:
        d = json.loads(ep_json.read_text())
        print("  结构=%s, 顶层key=%s, _episodes=%d" % (
            "dict" if isinstance(d, dict) else type(d), list(d.keys()), len(eps)))
    n_index = len(eps)

    # 预取 Keyframes / json 文件名
    kf_names = list_names(kf_dir)
    json_names = list_names(json_dir)
    # Keyframes 一个 episode 对应一份 <ep>.json；regen 产生 <ep>.prettrim.json.bak 备份
    # （结尾 .bak，glob("*.json") 不会误选，对后端无害）。计"四数"只数真 .json，
    # 否则 .bak 计入会虚高导致 L1 误报（pazhou_1 实测 51 json + 40 bak = 91）。
    kf_json = [n for n in kf_names if n.endswith(".json")]
    # json 目录同样会有 .bak 备份（sync_keyframes_to_json.py 写前备份 <ep>.json.bak），
    # 计"四数"须排掉，否则 pazhou_1 实测 51 真 json + 23 bak = 74 虚高 → L1 误报。
    json_json = [n for n in json_names if n.endswith(".json")]
    print("\n[L1] 四数聚合")
    cnt_kf = len(kf_json)
    cnt_json = len(json_json)
    print("  (Keyframes 目录共 %d 文件：.json=%d, .bak备份=%d 不计入对齐)"
          % (len(kf_names), cnt_kf, len(kf_names) - cnt_kf))

    # 源 HDF5 存在计数（顺带收集路径）
    src_map = {}
    missing_src = []
    for e in eps:
        epid = e["episode_id"]
        rel = e.get("_h5_rel") or "%s/hdf5/%s.hdf5" % (doc, epid)
        root = e.get("_h5_root")
        p = find_src(rel, root)
        if p is None:
            missing_src.append(epid)
        else:
            src_map[epid] = p
    cnt_src = len(src_map)
    print("  源HDF5(存在) = %d" % cnt_src)
    print("  json标注     = %d" % cnt_json)
    print("  Keyframes    = %d" % cnt_kf)
    print("  索引episodes = %d" % n_index)
    l1_ok = (cnt_src == cnt_json == cnt_kf == n_index)
    print("  => 四数%s" % ("对齐 ✅" if l1_ok else "不齐 ❌"))

    # ---- L2 逐 ep 一一对应 ----
    print("\n[L2] 逐 ep 一一对应")
    miss_joint = []
    miss_mp4 = []
    miss_kf = []
    miss_json = []
    prod_all = prod_dirs_all(EP, doc)
    for e in eps:
        epid = e["episode_id"]
        prod = prod_dir(EP, doc, e)
        if not prod.is_dir():      # _h5_rel 缺失/陈旧时兜底扫目录
            prod = prod_all.get(epid, prod)
        if not (prod / "JointStatus.txt").exists():
            miss_joint.append(epid)
        if not (prod / "CameraVideoMerged.mp4").exists() and \
           not ((prod / "CameraVideoLeft.mp4").exists() and (prod / "CameraVideoRight.mp4").exists()):
            miss_mp4.append(epid)
        if not any(epid in n for n in kf_json):
            miss_kf.append(epid)
        if not any(epid in n for n in json_json):
            miss_json.append(epid)
    print("  缺JointStatus: %s" % (miss_joint or "无"))
    print("  缺mp4        : %s" % (miss_mp4 or "无"))
    print("  缺Keyframes  : %s" % (miss_kf or "无"))
    print("  缺json       : %s" % (miss_json or "无"))
    l2_ok = not (miss_joint or miss_mp4 or miss_kf or miss_json)

    # ---- L3 ★HDF5 真值核验 ----
    print("\n[L3] ★HDF5 真值核验（最重要）")
    if skip_hdf5:
        print("  (已跳过 --skip-hdf5)")
        l3_ok = True
        hdf5_fail = []
    else:
        eps_to_check = eps if not sample else eps[:sample]
        hdf5_fail = []
        t0 = time.time()
        for i, e in enumerate(eps_to_check):
            epid = e["episode_id"]
            p = src_map.get(epid)
            if p is None:
                hdf5_fail.append((epid, "源HDF5缺失"))
                continue
            try:
                import h5py
                with h5py.File(str(p), "r") as h5:
                    joint = h5.get("joint_data")
                    if not isinstance(joint, h5py.Dataset):
                        hdf5_fail.append((epid, "无joint_data"))
                        continue
                    frames = joint.shape[0]
                    data = joint[()]
                    maxabs = float(np.abs(data).max())
                    # JointStatus 行数（⚠️ 必须用本 ep 自己的产物目录，不能用 L2 循环的 prod 残留变量）
                    _prod = prod_dir(EP, doc, e)
                    if not _prod.is_dir():
                        _prod = prod_all.get(epid, _prod)
                    js = _prod / "JointStatus.txt"
                    js_rows = 0
                    if js.exists():
                        js_rows = len(np.loadtxt(str(js)))
                    # camera 帧数
                    cam = h5.get("camera")
                    cam_frames = -1
                    if isinstance(cam, h5py.Group):
                        lp = cam.get("left_picture")
                        if isinstance(lp, h5py.Dataset):
                            cam_frames = lp.shape[0]
                    # counter 连续
                    counter_ok = True
                    ctr = h5.get("counter")
                    if isinstance(ctr, h5py.Dataset) and ctr.shape[0] >= 2:
                        c = ctr[()]
                        counter_ok = bool(np.all(np.diff(c) == 1))
                reason = None
                if maxabs <= 0:
                    reason = "joint全0(maxabs=0)"
                elif js_rows and js_rows != frames:
                    reason = "帧数不符(js=%d hdf5=%d)" % (js_rows, frames)
                elif cam_frames == 0:
                    reason = "无相机帧"
                elif not counter_ok:
                    reason = "counter不连续"
                if reason:
                    hdf5_fail.append((epid, reason))
                else:
                    print("  ok %s frames=%d cam=%d joint_maxabs=%.2f js_rows=%d"
                          % (epid, frames, cam_frames, maxabs, js_rows))
            except Exception as ex:
                hdf5_fail.append((epid, "EXC:%s" % type(ex).__name__))
        dt = time.time() - t0
        print("  (深验 %d 个, 耗时 %.1fs)" % (len(eps_to_check), dt))
        if hdf5_fail:
            print("  HDF5 异常:")
            for epid, r in hdf5_fail:
                print("    %s -> %s" % (epid, r))
        else:
            print("  全部 HDF5 真值 OK ✅")
        l3_ok = not hdf5_fail

    # ---- L4 集合一致性 ----
    print("\n[L4] 集合一致性")
    id_set = {e["episode_id"] for e in eps}
    src_id_set = set(src_map.keys())
    prod_id_set = set(prod_all.keys())
    kf_id_set = {extract_id(n, id_set) for n in kf_json} - {None}
    json_id_set = {extract_id(n, id_set) for n in json_json} - {None}
    diff = {
        "索引-源": id_set ^ src_id_set,
        "索引-产物": id_set ^ prod_id_set,
        "索引-Keyframes": id_set ^ kf_id_set,
        "索引-json": id_set ^ json_id_set,
    }
    for k, v in diff.items():
        if v:
            print("  %s 不对称: %s" % (k, sorted(v)[:10]))
    l4_ok = all(not v for v in diff.values())

    # ---- 结论 ----
    print("\n" + "=" * 64)
    print("[结论] %s" % ("PASS ✅" if (l1_ok and l2_ok and l3_ok and l4_ok) else "FAIL ❌"))
    print("  L0 结构=%s" % ("OK" if n_index > 0 else "FAIL"))
    print("  L1 四数=%s" % ("OK" if l1_ok else "FAIL"))
    print("  L2 一一对应=%s" % ("OK" if l2_ok else "FAIL"))
    print("  L3 HDF5真值=%s" % ("OK/skip" if l3_ok else "FAIL"))
    print("  L4 集合一致=%s" % ("OK" if l4_ok else "FAIL"))


def extract_id(filename, id_set):
    base = filename[:-5] if filename.endswith(".json") else filename
    for eid in id_set:
        if eid in base:
            return eid
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--sample", type=int, default=0, help="仅深验前 N 个 HDF5（0=全量）")
    ap.add_argument("--skip-hdf5", action="store_true", help="跳过 L3 HDF5 深验")
    a = ap.parse_args()
    verify(a.doc, a.sample, a.skip_hdf5)


if __name__ == "__main__":
    main()
