#!/usr/bin/env python3
"""rebuild_stale_mp4.py — 批量诊断 + 补建「trim 后陈旧 mp4」

问题（已两次实证同根因：pushdoor 145532 单个 + slidedoor 60 个）：
  trim 写盘原 HDF5 后立即调 build_one 重建 mp4，gvfs FUSE 缓存未落定，
  build_one 读到写前的旧 superblock / 旧全长 mp4 没被覆盖 → 产物 mp4 仍是【全长】，
  帧数 > 裁后 HDF5 camera 帧数。平台回放视频比实际片段长。

诊断：mp4 ffprobe nb_read_packets vs HDF5 camera/left_picture.shape[0]
      不等 → 陈旧，需补建。

修法：build_episodes.build_one(rel, force=True, root_path=源根)
      force=True 触发 _gvfs_copy「先删旧 mp4 再写新」→ 修陈旧。

通用性：--doc 指定任意文档；自动从 .qc_trim_backup 取已裁 ep，
        还原各自源根；默认只补建「诊断不匹配」的 ep（幂等、省时），
        --all 才强制重建全部已裁 ep。

跑法（服务器）：
  cd ~/robot_qc/robot_qc-tools
  python3 rebuild_stale_mp4.py --doc 20260905_26AF3B060004_pazhou_slidedoor
  python3 rebuild_stale_mp4.py --doc <DOC> --all        # 强制重建全部已裁 ep
  python3 rebuild_stale_mp4.py --doc <DOC> --verify-only # 只诊断不写盘
"""
import sys
import json
import subprocess
import argparse
from pathlib import Path

# ── 让 build_episodes（位于 multi_user_qc）可 import，自动定位服务器落点 ──
import qc_paths
sys.path.insert(0, str(qc_paths.resolve_multi_user_qc()))
import build_episodes  # noqa: E402

GVFS = Path("/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data")
ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


def collect_trimmed(doc):
    """返回 [(root_name, ep), ...] 已裁 ep（glob .qc_trim_backup）。"""
    out = []
    for r in ROOTS:
        for b in (GVFS / "origin" / ".qc_trim_backup").glob(
                f"{r}_{doc}_hdf5_robot_data_*.hdf5.bak"):
            ep = b.name.split("_hdf5_")[1].replace(".hdf5.bak", "")
            out.append((r, ep))
    return out


def mp4_pk(doc, ep):
    """返回 mp4 包数（ffprobe），失败返回 None。"""
    import h5py  # noqa: E402
    for r in ROOTS:
        hits = list((GVFS / r / doc / "hdf5").glob(f"{ep}.hdf5"))
        if hits:
            with h5py.File(hits[0], "r") as f:
                cam = f["camera/left_picture"].shape[0]
            mp4 = str(GVFS / "quality_check" / "episodes" / doc / "hdf5" / ep / "CameraVideoMerged.mp4")
            o = subprocess.run(
                f"gio cat '{mp4}' | ffprobe -v error -count_packets "
                f"-show_entries stream=nb_read_packets -of json -",
                shell=True, capture_output=True, text=True)
            try:
                pk = int(json.loads(o.stdout)["streams"][0]["nb_read_packets"])
            except Exception:  # noqa: BLE001
                return cam, None
            return cam, pk
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True, help="文档 doc_id")
    ap.add_argument("--all", action="store_true", help="强制重建全部已裁 ep（不止不匹配的）")
    ap.add_argument("--rebuild-only", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()
    DOC = args.doc

    trimmed = collect_trimmed(DOC)
    print(f"已裁ep总数 = {len(trimmed)}")

    # ── 诊断 ──
    mismatch = []  # (r, ep, cam, pk)
    for r, ep in trimmed:
        cam, pk = mp4_pk(DOC, ep)
        if cam is None:
            print(f"  [warn] {ep}: 源HDF5未找到，跳过")
            continue
        if pk is None:
            print(f"  [warn] {ep}: ffprobe失败，视为需重建")
            mismatch.append((r, ep, cam, -1))
            continue
        if pk != cam:
            mismatch.append((r, ep, cam, pk))
    print(f"[诊断] 已裁={len(trimmed)} | 不匹配(需重建)={len(mismatch)} | "
          f"已对齐={len(trimmed) - len(mismatch)}")

    if args.verify_only:
        if mismatch:
            print("不匹配清单:")
            for r, ep, cam, pk in mismatch:
                print(f"   {ep}: mp4={pk}≠cam={cam}")
        else:
            print("✅ 全部已裁ep的mp4帧数==HDF5 camera帧数，无陈旧mp4")
        return

    # ── 重建 ──
    targets = trimmed if args.all else [(r, ep) for (r, ep, cam, pk) in mismatch]
    print(f"[重建] 目标={len(targets)} (--all={args.all})")
    ok = fail = 0
    for r, ep in targets:
        hits = list((GVFS / r / DOC / "hdf5").glob(f"{ep}.hdf5"))
        if not hits:
            print(f"  FAIL {ep}: 源HDF5未找到(root={r})")
            fail += 1
            continue
        root_path = hits[0].parent.parent.parent      # .../<root>/<DOC>/hdf5
        rel = f"{DOC}/hdf5/{ep}.hdf5"
        try:
            st = build_episodes.build_one(rel, force=True, root_path=root_path)
        except Exception as e:  # noqa: BLE001
            print(f"  EXC {ep}: {e}")
            st = "failed"
        if st == "ok":
            ok += 1
        else:
            print(f"  {st.upper()} {ep}")
            fail += 1
    print(f"[重建汇总] ok={ok} fail={fail}")

    if fail == 0 and not args.rebuild_only:
        # ── 复核 ──
        bad = 0
        for r, ep in trimmed:
            cam, pk = mp4_pk(DOC, ep)
            if cam is None or pk is None:
                bad += 1
                print(f"  [warn] {ep}: 复核源/ffprobe缺失")
                continue
            if pk != cam:
                bad += 1
                print(f"  不匹配 {ep}: mp4={pk}≠cam={cam}")
        print(f"[复核汇总] 匹配={len(trimmed) - bad} | 不匹配={bad}")
        if bad == 0:
            print("✅ 无陈旧mp4")
        else:
            print("⚠️ 仍有不匹配，单独重跑 python3 rebuild_stale_mp4.py --doc <DOC> --verify-only")


if __name__ == "__main__":
    main()
