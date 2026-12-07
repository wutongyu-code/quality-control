#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""refresh_episodes_meta.py —— 裁剪后刷新 documents/<doc>/episodes.json 的帧数/时长元数据。

背景（2026-09-18 实证）：
  trim 只裁 HDF5+mp4+（regen 平移 Keyframes json），但 documents/<doc>/episodes.json 里
  导入时生成的元数据从不更新 → 前端底栏仍显示裁剪前数字。
  实锤：165350 底栏「959帧 · 31.94s」== episodes.json 的
  `camera_num_frames:959` / `camera_duration_s:31.938`（裁后实际 394 帧 / ~13.12s）。

做法：
  按 episodes.json 条目里现成的 `_h5_root` + `_h5_rel` 直接定位 HDF5（不猜路径），
  h5py 读真实值后只回写 5 个字段：
    num_frames           <- joint_data.shape[0]            （joint 空间帧数）
    duration_s           <- 顶层 timestamp_ns 首尾跨度(秒)  （joint 空间时长）
    camera_num_frames    <- camera/left_picture.shape[0]
    camera_duration_s    <- camera/timestamp_ns 首尾跨度(秒)
    hz                   <- camera_num_frames / camera_duration_s
  ⚠️ 不动 status/label/note/joints/collection_id 等任何其它字段。
  ⚠️ 安全闸：.qc_trim_backup 无该 ep 的 .bak → 视为未裁剪，跳过（未裁的元数据本就正确）。
  ⚠️ 首次 --apply 写盘前把 episodes.json 备份为 episodes.json.refresh.bak。

用法（【服务器 SSH】，cwd 任意；⚠️ 先 conda deactivate，FUSE 需挂着）：
  python3 refresh_episodes_meta.py --doc <doc_id> --ep <episode_id>            # dry-run 只打印
  python3 refresh_episodes_meta.py --doc <doc_id> --ep <episode_id> --apply    # 写回
  python3 refresh_episodes_meta.py --doc <doc_id> --apply                      # 整 doc 批量（仅已裁 ep）
⚠️ 没有 --dry-run 参数：不加 --apply 即 dry-run。
"""

import argparse
import json
import shutil
import subprocess
import time
from pathlib import Path

GVFS = Path("/run/user/1017/gvfs/smb-share:server=data.local,"
            "share=data/embodiment_data")
DOCS_ROOT = Path("/home/lijingjun/robot_qc/documents")
SMB_BASE = "smb://data.local/data/embodiment_data"
SMB_BAK = SMB_BASE + "/origin/.qc_trim_backup"


def gio_list(uri):
    try:
        r = subprocess.run(["gio", "list", uri], capture_output=True,
                           text=True, timeout=120)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    return [x.strip() for x in r.stdout.splitlines() if x.strip()]


def locate_h5(h5_root, h5_rel):
    """优先 FUSE 路径直读；FUSE 不可用则 gio copy 到 /tmp 再读。返回 (Path|None, tmp|None)。"""
    p = GVFS / h5_root / h5_rel
    try:
        if p.exists():
            return p, None
    except OSError:
        pass
    uri = "%s/%s/%s" % (SMB_BASE, h5_root, h5_rel)
    tmp = Path("/tmp") / Path(h5_rel).name
    try:
        r = subprocess.run(["gio", "copy", uri, str(tmp)],
                           capture_output=True, text=True, timeout=600)
    except Exception as e:
        print("       [warn] gio copy 失败: %s" % e)
        return None, None
    if r.returncode == 0:
        return tmp, tmp
    print("       [warn] gio copy 失败(rc=%d): %s" % (r.returncode,
                                                      (r.stderr or "").strip()))
    return None, None


def read_meta(h5_path):
    """读真实帧数/时长。返回 dict 或抛异常。"""
    import h5py
    with h5py.File(str(h5_path), "r") as f:
        n_joint = int(f["joint_data"].shape[0])
        j_span = 0.0
        if "timestamp_ns" in f:
            jts = f["timestamp_ns"][()]
            if len(jts) > 1:
                j_span = float(jts[-1] - jts[0]) / 1e9
        if "camera/left_picture" not in f:
            raise KeyError("camera/left_picture 缺失")
        n_cam = int(f["camera/left_picture"].shape[0])
        c_span = 0.0
        if "camera/timestamp_ns" in f:
            cts = f["camera/timestamp_ns"][()]
            if len(cts) > 1:
                c_span = float(cts[-1] - cts[0]) / 1e9
    return {"num_frames": n_joint,
            "duration_s": round(j_span, 3),
            "camera_num_frames": n_cam,
            "camera_duration_s": round(c_span, 3),
            "hz": round(n_cam / c_span, 3) if c_span > 0 else None}


def process(e, apply, bak_names, allow_untrimmed):
    ep = e.get("episode_id") or e.get("collection_id") or "?"

    if not allow_untrimmed and not any(ep in n for n in bak_names):
        print("[skip] %s: .qc_trim_backup 无 .bak → 未裁剪，元数据本就正确，跳过" % ep)
        return "skip"

    root, rel = e.get("_h5_root"), e.get("_h5_rel")
    if not root or not rel:
        print("[fail] %s: 条目缺 _h5_root/_h5_rel，无法定位 HDF5" % ep)
        return "fail"

    h5, tmp = locate_h5(root, rel)
    if h5 is None:
        print("[fail] %s: 找不到 HDF5（%s/%s）" % (ep, root, rel))
        return "fail"

    try:
        meta = read_meta(h5)
    except Exception as ex:
        print("[fail] %s: 读 HDF5 失败 %s: %s" % (ep, type(ex).__name__, ex))
        if tmp:
            try:
                tmp.unlink()
            except OSError:
                pass
        return "fail"
    finally:
        if tmp:
            try:
                tmp.unlink()
            except OSError:
                pass

    old = {k: e.get(k) for k in
           ("num_frames", "duration_s", "camera_num_frames",
            "camera_duration_s", "hz")}
    if meta.get("hz") is None:
        meta.pop("hz")                       # 算不出 hz 就不动它
    changed = {k: v for k, v in meta.items() if e.get(k) != v}

    if not changed:
        print("[same] %s: 元数据已一致（cam=%s joint=%s），无需改" % (ep, meta.get("camera_num_frames"), meta.get("num_frames")))
        return "same"

    print("[ep] %s" % ep)
    for k, v in changed.items():
        print("     %-18s %s -> %s" % (k, old[k], v))

    if not apply:
        print("     （dry-run，未写盘。加 --apply 执行）")
        return "dry"

    e.update(meta)
    print("[done] %s: 已更新 %d 个字段" % (ep, len(changed)))
    return "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True, help="doc_id")
    ap.add_argument("--ep", help="单个 episode_id（默认处理该 doc 全部已裁 ep）")
    ap.add_argument("--apply", action="store_true",
                    help="默认 dry-run，加此参数才写盘")
    ap.add_argument("--allow-untrimmed", action="store_true",
                    help="绕过『已裁剪闸』（一般不用）")
    args = ap.parse_args()

    epi_path = DOCS_ROOT / args.doc / "episodes.json"
    if not epi_path.exists():
        print("[fail] 找不到 %s" % epi_path)
        return
    d = json.loads(epi_path.read_text(encoding="utf-8"))
    eps = d["episodes"] if isinstance(d, dict) else d
    print("episodes.json 条目数=%d" % len(eps))

    bak_names = gio_list(SMB_BAK)
    print(".qc_trim_backup 备份数=%d" % len(bak_names))

    targets = eps
    if args.ep:
        targets = [e for e in eps
                   if e.get("episode_id") == args.ep
                   or e.get("collection_id") == args.ep]
        if not targets:
            print("[fail] episodes.json 里没有 %s" % args.ep)
            return

    backed_up = False
    n = {"ok": 0, "same": 0, "skip": 0, "fail": 0, "dry": 0}
    for e in targets:
        res = process(e, args.apply, bak_names, args.allow_untrimmed)
        n[res if res != "dry" else "dry"] += 1
        if args.apply and res == "ok" and not backed_up:
            bak = str(epi_path) + ".refresh.bak"
            shutil.copy2(str(epi_path), bak)      # 写盘前备份原始文件（本地 FS）
            print("[bak] 原始 episodes.json 已备份 → %s" % bak)
            backed_up = True

    if args.apply and backed_up:
        tmp = str(epi_path) + ".writing"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os_replace(tmp, epi_path)
        print("[done] episodes.json 已写回")
    print("[汇总] 目标=%d 更新=%d 一致=%d 跳过=%d 失败=%d dry=%d"
          % (len(targets), n["ok"], n["same"], n["skip"], n["fail"], n["dry"]))


def os_replace(src, dst):
    """同盘原子替换。"""
    import os
    os.replace(src, dst)


if __name__ == "__main__":
    main()
