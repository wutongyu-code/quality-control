#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""restore_full_rebuild.py —— 把被裁剪的视频恢复为「原始录制全量」，从帧 0 开始播放。
针对已在 .qc_trim_backup 留有 .bak 的 ep（即当初被 trim 过、视频从段首而非帧0起播）。

做法（每条 ep）：
  1) 安全备份当前源 HDF5 -> <源>.prerestore（可回滚）
  2) gio copy .bak -> 源（源恢复全量，保证 源/视频/元数据 三方一致）
  3) 用【本地副本】调 build_episodes.build_one 重建 全量 mp4 + JointStatus.txt + camera_timestamp_abs.txt
     （绕开 gvfs FUSE 陈旧读缓存，trim 同款做法）
  4) 直接 patch documents/<doc>/episodes.json 的 5 个元数据字段
     （camera_num_frames / camera_duration_s / num_frames / duration_s / hz），
     数值取自本地全量副本，避开 gvfs stale
  5) 把 Keyframes/<doc>/*/<ep>.json 里所有 valid_segment 段 +offset 平移回原始空间
     （这 ep 在 samples_1 / samples_2 两 doc 下都有 json，两份都改才一致）

结果：视频 = 全量录制（从帧0播），关节全量对齐，段 [start,end] 作为叠加子区间。

⚠️ 破坏性：会覆盖源 HDF5 与 Keyframes json。务必先停站（关 8000 + watchdog）+ 禁 cron 自愈。
⚠️ 默认 dry-run，仅打印计划；加 --apply 才写盘。

服务器运行：
  python3 ~/restore_full_rebuild.py --doc 20261014_pazhou_buchong_samples_2 --ep robot_data_20261014_191418
  python3 ~/restore_full_rebuild.py --doc 20261014_pazhou_buchong_samples_2 --ep robot_data_20261014_191632 --apply
"""
import sys, os, json, shutil, subprocess
from pathlib import Path

GVFS = "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou"]
SMB_ORIGIN = os.path.join(GVFS, "origin")
BACKUP_ROOT = os.path.join(SMB_ORIGIN, ".qc_trim_backup")
EPISODES_ROOT = os.path.join(GVFS, "quality_check", "episodes")
KF = os.path.join(GVFS, "quality_check", "Keyframes")
DOCS_ROOT = "/home/lijingjun/robot_qc/documents"
BACKEND = "/home/lijingjun/robot_qc/multi_user_qc/backend"
LOCAL_ROOT = "/tmp/restore_full"

import numpy as np
import h5py


def find_source_h5(doc, ep):
    for r in SOURCE_ROOTS:
        cand = os.path.join(GVFS, r, doc, "hdf5", ep + ".hdf5")
        if os.path.exists(cand):
            return cand, r, f"{doc}/hdf5/{ep}.hdf5"
    return None, None, None


def bak_path_for(h5_abs):
    rel = os.path.relpath(h5_abs, GVFS).replace("/", "_")
    return os.path.join(BACKUP_ROOT, rel + ".bak")


def read_ts(h5path, key):
    with h5py.File(h5path, "r") as f:
        return f[key][()].astype(np.int64)


def compute_offset(h5_trim, h5_orig):
    cam_t = read_ts(h5_trim, "camera/timestamp_ns")
    cam_o = read_ts(h5_orig, "camera/timestamp_ns")
    diff = np.abs(cam_o.astype(np.int64) - int(cam_t[0]))
    return int(np.argmin(diff)), len(cam_o), len(cam_t)


def read_meta(h5path):
    with h5py.File(h5path, "r") as f:
        n_joint = int(f["joint_data"].shape[0])
        j_span = 0.0
        if "timestamp_ns" in f:
            jts = f["timestamp_ns"][()]
            if len(jts) > 1:
                j_span = float(jts[-1] - jts[0]) / 1e9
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


def build_video(rel, local_root):
    # root_path 必须是 Path（build_one 内 `root_path / rel_path`），且多候选后端目录兜底导入
    backend_dirs = [
        BACKEND,
        os.path.expanduser("~/robot_qc/multi_user_qc"),
        os.path.expanduser("~/lzh/quality_control/multi_user_qc"),
    ]
    py = (
        "import sys, os; "
        + "".join("sys.path.insert(0, %r); " % d for d in backend_dirs)
        + "from pathlib import Path; import build_episodes; "
        "r=build_episodes.build_one(%r, force=True, root_path=Path(%r)); "
        "print('BUILD_RESULT', r)"
    ) % (rel, str(local_root))
    cmd = [sys.executable, "-c", py]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=2400)
    if r.stdout.strip():
        print("  [build] " + r.stdout.strip().splitlines()[-1])
    if r.returncode != 0:
        print("  [build][STDERR] " + (r.stderr or "").strip()[-500:])
    return r.returncode == 0


def patch_meta(doc, ep, meta):
    p = os.path.join(DOCS_ROOT, doc, "episodes.json")
    bak = p + ".restore.bak"
    if not os.path.exists(bak):
        shutil.copy2(p, bak)
        print(f"  [meta] episodes.json 已备份 -> {bak}")
    d = json.loads(open(p, encoding="utf-8").read())
    eps = d["episodes"] if isinstance(d, dict) else d
    hit = False
    for e in eps:
        if e.get("episode_id") == ep or e.get("collection_id") == ep:
            for k, v in meta.items():
                if v is not None:
                    e[k] = v
            hit = True
            break
    if not hit:
        print(f"  [meta][WARN] episodes.json 未找到 {ep}")
        return
    tmp = p + ".writing"
    json.dump(d, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    print(f"  [meta] 已写回: camera_num_frames={meta['camera_num_frames']} "
          f"camera_duration_s={meta['camera_duration_s']} hz={meta['hz']}")


def shift_keyframes(ep, offset):
    import glob as _glob
    found = False
    for f in _glob.glob(os.path.join(KF, "**", f"{ep}.json"), recursive=True):
        try:
            d = json.loads(open(f, encoding="utf-8").read())
        except Exception:
            continue
        if d.get("episode_id") != ep:
            continue
        pre_kf = f + ".prerestore"
        if os.path.exists(pre_kf):
            print(f"  [KF] {os.path.relpath(f, KF)} 已平移过(.prerestore 存在)，跳过")
            continue
        vs = d.get("valid_segment")
        fb = d.get("frame_base")
        if isinstance(vs, list) and vs:
            for s in vs:
                s["start"] = int(s["start"]) + offset
                s["end"] = int(s["end"]) + offset
            found = True
            bak = f + ".prerestore"
            if not os.path.exists(bak):
                # gvfs/SMB 不支持 chmod/copystat，shutil.copy2 会 Errno 95；
                # 改用纯内容复制（copyfile 不碰权限元数据）
                shutil.copyfile(f, bak)
            tmp = f + ".writing"
            json.dump(d, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            os.replace(tmp, f)
            print(f"  [KF] {os.path.relpath(f, KF)} frame_base={fb} 段已平移 +{offset} -> {vs}")
    if not found:
        print(f"  [KF] 未找到含 valid_segment 的 {ep}.json（仅 label/theme 则无需平移）")


def process(doc, ep, apply):
    print("\n" + "-" * 70)
    print(f"EP: {ep}  doc={doc}")
    print("-" * 70)

    h5, root, rel = find_source_h5(doc, ep)
    if h5 is None:
        print(f"  [FAIL] 源 HDF5 未找到（{SOURCE_ROOTS} 三根源）")
        return "fail"
    bak = bak_path_for(h5)
    if not os.path.exists(bak):
        print(f"  [FAIL] .bak 不存在: {bak}（无法恢复全量）")
        return "fail"

    pre = h5 + ".prerestore"
    # offset 必须从【原始裁剪版】反推：若源已被恢复成全量(.prerestore 存在)，则用 .prerestore 算
    offset_src = pre if os.path.exists(pre) else h5
    offset, n_orig, n_trim = compute_offset(offset_src, bak)
    local_full = os.path.join(LOCAL_ROOT, rel)
    os.makedirs(os.path.dirname(local_full), exist_ok=True)
    meta = read_meta(bak)  # .bak 是稳定文件，无 stale 顾虑

    print(f"  [源] {h5}  (root={root})")
    print(f"  [bak] {bak}")
    print(f"  [offset] 视频当前从原始帧 {offset} 起播；恢复全量后从帧0起播")
    print(f"  [目标] camera_num_frames {n_trim} -> {meta['camera_num_frames']}  "
          f"camera_duration_s -> {meta['camera_duration_s']}s  hz={meta['hz']}")
    print(f"  [KF] 将把该 ep 所有 Keyframes json 的 valid_segment 平移 +{offset}")

    if not apply:
        print("  （dry-run，未写盘。加 --apply 执行）")
        return "dry"

    # 1) 安全备份当前源（.prerestore 已存在=首次备份过，跳过）
    if not os.path.exists(pre):
        subprocess.run(["gio", "copy", h5, pre], check=True)
        print(f"  [1] 源已备份 -> {pre}")
    # 2) 源恢复全量
    subprocess.run(["gio", "copy", bak, h5], check=True)
    print(f"  [2] 源已恢复全量 ({meta['camera_num_frames']} 帧)")
    # 3) 本地副本重建视频（绕 stale）
    subprocess.run(["gio", "copy", bak, local_full], check=True)
    ok = build_video(rel, Path(LOCAL_ROOT))
    if not ok:
        print("  [3][FAIL] build_one 失败，源已恢复全量，自行排查")
        return "fail"
    print(f"  [3] 全量视频+JointStatus+camera_timestamp_abs 已重建")
    # 4) patch 元数据
    patch_meta(doc, ep, meta)
    # 5) 平移 Keyframes 段
    shift_keyframes(ep, offset)
    print(f"  [done] {ep} 已恢复全量，可从帧0播放")
    return "ok"


def main():
    args = sys.argv[1:]
    doc = None
    eps = []
    apply = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--doc":
            doc = args[i + 1]; i += 2
        elif a == "--ep":
            eps.append(args[i + 1]); i += 2
        elif a == "--apply":
            apply = True; i += 1
        else:
            i += 1
    if not doc:
        doc = "20261014_pazhou_buchong_samples_2"
    if not eps:
        eps = ["robot_data_20261014_191418", "robot_data_20261014_191632"]

    print("=" * 70)
    print(f"恢复全量视频  doc={doc}  apply={apply}")
    print("=" * 70)
    if apply:
        print("⚠️ --apply：请确保 8000 站已停（含 watchdog）且 cron 自愈已禁用！")
    for ep in eps:
        process(doc, ep, apply)


if __name__ == "__main__":
    main()
