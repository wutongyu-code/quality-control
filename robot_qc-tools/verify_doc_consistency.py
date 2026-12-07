#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_doc_consistency.py —— doc 级产物一致性核验（合并版）。

一次扫描 documents/<doc>/episodes.json 的全部 ep，对每条做三类核对：
  ① JSON 元数据 vs 裁后 HDF5 真实值：
       num_frames        vs joint_data.shape[0]          （关节空间）
       camera_num_frames vs camera/left_picture.shape[0]  （相机空间）
       duration_s        vs 顶层 timestamp_ns 跨度
       camera_duration_s vs camera/timestamp_ns 跨度
       hz                vs camera_num_frames/camera_duration_s
  ② 合并视频帧数 vs HDF5 相机帧数（ffprobe -count_packets，走 gio cat 管道避开 FUSE 陈旧视图）
       —— 等价于 verify_trim_video.py 的黄金校验，但批量化、且与 ① 同一次扫描
  ③ （可选 --repair）视频不一致时自动重建 mp4

为什么需要它：verify_trim_video.py 只比"视频 vs HDF5"，不比 episodes.json 元数据；
而 episodes.json 同时存 num_frames(关节) 与 camera_num_frames(相机)，前端若混用会错位。
本脚本把两者一起扫出来。

用法（服务器 SSH，cwd=~/robot_qc/robot_qc-tools）：
  python3 verify_doc_consistency.py --doc 20261023_pazhou_anti_1stdoor_interrupt
  python3 verify_doc_consistency.py --doc <doc> --repair          # 视频不一致才重建
  python3 verify_doc_consistency.py --doc <doc> --only-video       # 只做视频帧数核验
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
for _p in (MUQC, HERE.parent / "backend"):
    if _p.is_dir():
        sys.path.insert(0, str(_p))
import config  # NOQA

TOL_DUR = 0.05   # 时长浮点容差（秒）
TOL_HZ = 0.5     # hz 容差


def _ffprobe_video(mp4_path):
    """gio cat 管道 ffprobe，返回 (frames, duration, err)。"""
    cmd = (f'gio cat "{mp4_path}" | ffprobe -v error -count_packets '
           f'-show_entries stream=nb_read_packets,duration -of json -')
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if r.returncode != 0:
        return None, None, (r.stderr or r.stdout or "rc=%d" % r.returncode)
    try:
        st = json.loads(r.stdout)["streams"][0]
        return int(st.get("nb_read_packets") or 0), float(st.get("duration") or 0.0), None
    except Exception as e:  # noqa: BLE001
        return None, None, "parse: %s\n%s" % (e, r.stdout)


def _read_h5_meta(h5):
    import h5py
    out = {}
    try:
        with h5py.File(str(h5), "r") as f:
            if isinstance(f.get("joint_data"), h5py.Dataset):
                out["n_joint"] = int(f["joint_data"].shape[0])
            if "timestamp_ns" in f and isinstance(f["timestamp_ns"], h5py.Dataset):
                ts = f["timestamp_ns"][()]
                if len(ts) > 1:
                    out["j_dur"] = float(ts[-1] - ts[0]) / 1e9
            cam = f.get("camera")
            if isinstance(cam, h5py.Group):
                ds = cam.get("left_picture")
                if isinstance(ds, h5py.Dataset):
                    out["n_cam"] = int(ds.shape[0])
                cts = cam.get("timestamp_ns")
                if isinstance(cts, h5py.Dataset):
                    t = cts[()]
                    if len(t) > 1:
                        out["cam_dur"] = float(t[-1] - t[0]) / 1e9
    except Exception as e:  # noqa: BLE001
        out["err"] = str(e)
    return out


def _rebuild(rel, root_path, ep):
    import build_episodes  # 懒导入，避免无 cv2 时也加载
    print("   [repair] build_one(force=True) rel=%s" % rel)
    rc = build_episodes.build_one(rel, force=True, root_path=root_path)
    print("   [repair] 结果: %s" % rc)


def main():
    ap = argparse.ArgumentParser(description="doc 级 产物一致性核验（JSON 元数据 + 视频帧数）")
    ap.add_argument("--doc", required=True, help="doc_id")
    ap.add_argument("--repair", action="store_true", help="视频帧数不一致则自动重建")
    ap.add_argument("--only-video", action="store_true", help="只核验视频帧数（跳过 JSON 元数据比对）")
    a = ap.parse_args()

    DOC = a.doc
    epi = config.DOCUMENTS_DIR / DOC / "episodes.json"
    if not epi.exists():
        print("[FAIL] 找不到 %s" % epi)
        sys.exit(1)
    d = json.loads(epi.read_text(encoding="utf-8"))
    eps = d["episodes"] if isinstance(d, dict) else d
    print("episodes.json 条目数=%d" % len(eps))

    root_map = {name: p for name, p in config.DOC_SOURCE_ROOTS}
    EPI = config.EPISODES_ROOT

    n_json_mismatch = n_video_mismatch = n_hdf5_missing = n_ok = 0
    rows = []

    for e in eps:
        ep = e.get("episode_id") or e.get("collection_id") or "?"
        root_name = e.get("_h5_root")
        rel = e.get("_h5_rel")
        # ── ① JSON vs HDF5 元数据 ──
        json_issues = []
        h5 = None
        if not a.only_video:
            if not root_name or not rel:
                json_issues.append("缺_h5_root/_h5_rel")
            else:
                root_path = root_map.get(root_name)
                if root_path is None:
                    json_issues.append("未知源根 %s" % root_name)
                else:
                    h5 = root_path / rel
                    if not h5.exists():
                        json_issues.append("HDF5 缺失(%s)" % h5)
                        n_hdf5_missing += 1
                    else:
                        m = _read_h5_meta(h5)
                        if "err" in m:
                            json_issues.append("读HDF5失败:%s" % m["err"])
                        else:
                            def _chk(jk, jv, av, tol=0.0, scale=""):
                                if jv is None or av is None:
                                    return
                                if abs(float(jv) - float(av)) > tol:
                                    json_issues.append(
                                        "%s %s!=%s%s" % (jk, jv, round(av, 3), scale))
                            _chk("num_frames", e.get("num_frames"), m.get("n_joint"))
                            _chk("camera_num_frames", e.get("camera_num_frames"), m.get("n_cam"))
                            _chk("duration_s", e.get("duration_s"), m.get("j_dur"), TOL_DUR, "s")
                            _chk("camera_duration_s", e.get("camera_duration_s"), m.get("cam_dur"), TOL_DUR, "s")
                            if e.get("hz") is not None and m.get("n_cam") and m.get("cam_dur"):
                                hz_a = m["n_cam"] / m["cam_dur"]
                                if abs(float(e["hz"]) - hz_a) > TOL_HZ:
                                    json_issues.append("hz %s!=%s" % (e.get("hz"), round(hz_a, 3)))
            # ── ② 视频帧数 vs HDF5 相机帧 ──
        # MP4 路径按 build_one 同款规则（rel 的父/stem），兼容嵌套/平铺两种布局
        mp4 = EPI / Path(rel).parent / Path(rel).stem / "CameraVideoMerged.mp4" if rel else None
        v_issue = None
        if mp4 is None or not mp4.exists():
            v_issue = "视频缺失"
        else:
            vf, vd, err = _ffprobe_video(str(mp4))
            if err:
                v_issue = "ffprobe失败:%s" % err
            else:
                n_cam = (h5 and _read_h5_meta(h5).get("n_cam")) if h5 else e.get("camera_num_frames")
                # 若 JSON/元数据已读，优先用 HDF5 真实相机帧；否则用 JSON camera_num_frames
                if h5 is None and rel:
                    rp = root_map.get(root_name)
                    if rp and (rp / rel).exists():
                        n_cam = _read_h5_meta(rp / rel).get("n_cam")
                if n_cam is None:
                    v_issue = "无相机帧数可比对"
                elif vf != n_cam:
                    v_issue = "视频帧数 %d != 相机帧 %d" % (vf, n_cam)
                    if a.repair and rel and root_name:
                        _rebuild(rel, root_map.get(root_name), ep)
        if json_issues:
            n_json_mismatch += 1
            rows.append("[JSON不一致] %s: %s" % (ep, "; ".join(json_issues)))
        if v_issue:
            n_video_mismatch += 1
            rows.append("[视频不一致] %s: %s" % (ep, v_issue))
        if not json_issues and not v_issue:
            n_ok += 1

    print("-" * 60)
    for r in rows:
        print(r)
    print("-" * 60)
    print("汇总: 条目=%d 全一致=%d JSON不一致=%d 视频不一致=%d HDF5缺失=%d"
          % (len(eps), n_ok, n_json_mismatch, n_video_mismatch, n_hdf5_missing))
    if n_json_mismatch == 0 and n_video_mismatch == 0:
        print("✅ 该 doc 产物一致（JSON 元数据 + 视频帧数均对齐）")
    else:
        print("❌ 存在不一致（见上）。视频类可加 --repair 重建；JSON 类需 refresh_episodes_meta.py --apply")


if __name__ == "__main__":
    main()
