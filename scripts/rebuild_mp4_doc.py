#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rebuild_mp4_doc.py —— 对指定 doc 内【裁剪后 HDF5】重新生成 mp4 + JointStatus.txt。

用途：
  trim 时用了 --no-mp4 导致 mp4 仍是全片、与裁后 HDF5 不一致（local_qc 关节/视频对不齐）；
  本脚本按裁后 HDF5 重建产物，使 mp4 帧数 == HDF5 相机帧数。也可通用地"强制重编码某 doc"。

铁律：
  - 默认 --dry-run 仅列出"需重建"的 ep；--apply 才写盘。
  - build_one 内部 _gvfs_copy 先删旧 mp4 再写新，幂等安全（源 HDF5 为唯一真相，产物可重建）。
  - 写 SMB 前必须停 8000 + watchdog（gvfs busy 铁律）。
  - 只重建含 valid_segment（裁剪过）的 ep；未裁剪 ep 的 mp4 本就一致，不碰。

用法（服务器 SSH）：
  python3 rebuild_mp4_doc.py --doc 20260924_26AF3B060004_close_door            # dry-run 看范围
  python3 rebuild_mp4_doc.py --doc 20260924_26AF3B060004_close_door --apply     # 真实重建
  python3 rebuild_mp4_doc.py --doc 20260924_26AF3B060004_close_door --apply --workers 4
"""
import os, sys, json, argparse, subprocess, multiprocessing as mp
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))
import config  # noqa: E402
import build_episodes  # noqa: E402

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"
EPISODES_ROOT = config.EPISODES_ROOT
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


def _find_hdf5(ep, idx=None):
    # 优先用本地 episodes.json 索引（_h5_root+_h5_rel）直接定位，避免 gvfs 递归扫描（极慢）。
    if idx:
        t = idx.get(ep)
        if t:
            root_name, rel = t
            h5 = GVFS / root_name / rel
            if h5.exists():
                return (GVFS / root_name), h5
    for r in SOURCE_ROOTS:
        hits = list((GVFS / r).glob(f"**/{ep}.hdf5"))
        if hits:
            return (GVFS / r), hits[0]
    return None, None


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
    """从本地 documents/<doc>/episodes.json 读 {episode_id:(_h5_root,_h5_rel)}；读不到返回 {}。"""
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


def _cam_frames(h5):
    try:
        import h5py
        with h5py.File(h5, "r") as f:
            cam = f.get("camera")
            if isinstance(cam, h5py.Group) and isinstance(cam.get("left_picture"), h5py.Dataset):
                return int(cam["left_picture"].shape[0])
    except Exception:  # noqa: BLE001
        return None
    return None


def _mp4_frames(rel_dir):
    mp4 = EPISODES_ROOT / rel_dir / "CameraVideoMerged.mp4"
    if not mp4.exists():
        return None, "missing"
    cmd = (f'gio cat "{mp4}" | ffprobe -v error -count_packets '
           f'-show_entries stream=nb_read_packets -of json -')
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if r.returncode != 0:
        return None, (r.stderr or "ffprobe-fail")
    try:
        st = json.loads(r.stdout)["streams"][0]
        return int(st.get("nb_read_packets") or 0), None
    except Exception as e:  # noqa: BLE001
        return None, f"parse:{e}"


def _collect(doc):
    d = KF / doc
    if not d.is_dir():
        return None, []
    idx = _load_doc_index(doc)
    targets = []
    for f in sorted(d.glob("*.json")):
        try:
            dd = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(dd.get("valid_segment"), list) or not dd["valid_segment"]:
            continue  # 未裁剪 ep 不碰
        ep = f.stem
        src_root, h5 = _find_hdf5(ep, idx)
        if not h5:
            print(f"  [skip] {ep}: no-hdf5(maybe-moved)"); continue
        n_cam = _cam_frames(h5)
        if n_cam is None:
            print(f"  [skip] {ep}: cam-read-fail"); continue
        rel_dir = Path(str(h5.relative_to(src_root))).parent / h5.stem
        mp4_n, mp4_err = _mp4_frames(rel_dir)
        if mp4_err == "missing":
            need, note = True, "mp4-missing"
        elif mp4_err:
            print(f"  [skip] {ep}: mp4-probe-fail:{mp4_err}"); continue
        else:
            need = abs(mp4_n - n_cam) > max(2, n_cam * 0.02)
            note = f"mp4={mp4_n} cam={n_cam}"
        targets.append((ep, h5, src_root, n_cam, need, note))
    return d, targets


def _worker_rebuild(task):
    ep, rel, root_path = task
    try:
        rc = build_episodes.build_one(rel, force=True, root_path=root_path)
        return ep, rc
    except Exception as e:  # noqa: BLE001
        return ep, f"EXC:{type(e).__name__}:{e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--apply", action="store_true", help="默认 dry-run")
    ap.add_argument("--workers", type=int, default=1, help="并行重建进程数(<=4)")
    ap.add_argument("--force-all", action="store_true",
                    help="跳过 mp4 一致性预检，直接重建全部含 valid_segment 的 ep"
                         "（已知该 doc 视频从未重建时用，省去每集 ffprobe 的 gvfs 读；build_one 幂等）")
    a = ap.parse_args()

    d, targets = _collect(a.doc)
    if d is None:
        print(f"[FAIL] Keyframes/{a.doc} 不存在"); return

    # --force-all：跳过每集 ffprobe 预检，直接重建全部含 valid_segment 的 ep（省 600 次 gvfs 读）
    need_list = targets if a.force_all else [t for t in targets if t[4]]
    print(f"含 valid_segment 的 ep={len(targets)} | 将重建={len(need_list)}"
          f"{'(--force-all 跳过预检)' if a.force_all else ''} | "
          f"{'APPLY' if a.apply else 'dry-run(加 --apply 才写)'}")
    for ep, _h5, _root, _cam, need, note in targets:
        disp = 'REBUILD' if (a.force_all or need) else 'ok(skip)'
        print(f"  [{disp}] {ep}: {note}")

    if not a.apply:
        return

    print("=== 开始重建（写 SMB，确保 8000 已停）===")
    tasks = [(ep, str(h5.relative_to(src_root)), src_root)
             for (ep, h5, src_root, _cam, _need, _note) in need_list]
    workers = max(1, min(int(a.workers), 4))
    n_ok = n_fail = 0
    if workers == 1:
        for ep, rel, root in tasks:
            rc = _worker_rebuild((ep, rel, root))[1]
            print(f"  [{'OK' if rc == 'ok' else 'FAIL'}] {ep}: build_one={rc}")
            n_ok += 1 if rc == "ok" else 0
            n_fail += 0 if rc == "ok" else 1
    else:
        with mp.Pool(processes=workers, maxtasksperchild=8) as pool:
            for ep, rc in pool.imap_unordered(_worker_rebuild, tasks):
                print(f"  [{'OK' if rc == 'ok' else 'FAIL'}] {ep}: build_one={rc}")
                n_ok += 1 if rc == "ok" else 0
                n_fail += 0 if rc == "ok" else 1
    print(f"[汇总] rebuild ok={n_ok} fail={n_fail}")


if __name__ == "__main__":
    main()
