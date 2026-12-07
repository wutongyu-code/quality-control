#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
reindex_kf_zero.py —— 把裁剪后 Keyframes JSON 的 valid_segment/label 从【原始全片帧空间】
重索引到【裁剪后 0-based 视频帧空间】，使显示与存储都纯 0-based。

背景：
  trim_hdf5_by_keyframes.py 裁剪 HDF5 + 重建 mp4 后，HDF5 与 mp4 已是 0-based（只含保留帧），
  但 Keyframes JSON 的 valid_segment/label 仍停在【原始全片帧空间】（local_qc.html 用
  vidToOrigFrame 运行时反推"帧(原始)"，故显示上"原始帧号"不从 0 算起）。
  本脚本把 KF JSON 也改写成 0-based，使"帧(原始)"与"帧(视频)"对齐（都从首帧起算），
  并让存储彻底 0-based（符合 C4 导出约定 frame_base:0）。

安全机制（铁律）：
  - 默认 --dry-run，只打印计划，不写盘；--apply 才执行。
  - 重索引只依赖【HDF5 相机帧数 n_cam（裁剪后 0-based 总数）】，不依赖 mp4，故飞快。
  - 视频裁剪一致性校验改为【可选 --check-video】：默认 OFF（不跑 ffprobe，飞快）。
    开启后校验 mp4 帧数 ≈ HDF5 相机帧数（容差 2%）；不一致 → SKIP 并报 needs-video-rebuild。
    视频重建统一放到流水线【最后一步】单独跑（rebuild_mp4_doc.py），本脚本不卡视频。
  - 改写前备份 KF JSON 到 Keyframes/.reindex_bak/（可逆）。
  - 改写后校验：重索引后最大 end < HDF5 相机帧数；否则 ABORT 该 ep（不写）。
  - 首段已从 0 起（疑似已重索引）→ SKIP 防重复位移；--force 可强过。

用法（服务器 SSH；脚本放 scripts/ 或 robot_qc-tools/，因自动加 multi_user_qc 到 sys.path）：
  python3 reindex_kf_zero.py --doc 20260924_26AF3B060004_close_door            # dry-run（飞快，不查视频）
  python3 reindex_kf_zero.py --doc 20260924_26AF3B060004_close_door --apply     # 真实执行（飞快，不查视频）
  python3 reindex_kf_zero.py --all --apply                                      # 全平台（仅含 valid_segment 的 ep）
  python3 reindex_kf_zero.py --doc <doc> --apply --check-video                  # 顺带校验视频是否裁剪产物
  python3 reindex_kf_zero.py --doc <doc> --apply --right-align                  # 子集段贴右端（buchong_2 的191418/191632）
"""
import os, sys, json, argparse, subprocess, shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))
import config  # noqa: E402

import h5py  # noqa: E402

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"
BACKUP_ROOT = KF / ".reindex_bak"
EPISODES_ROOT = config.EPISODES_ROOT
# 与 trim_hdf5_by_keyframes.py 一致：4 源根浅/递归找 HDF5
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


def _find_hdf5(ep, idx=None):
    # 优先用本地 episodes.json 索引（_h5_root+_h5_rel）直接定位，避免 gvfs 递归扫描（极慢）。
    # 索引命中但文件不在（源被移/清理）→ 退回 glob 兜底。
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


def _load_all_index():
    out = {}
    if not config.DOCUMENTS_DIR.is_dir():
        return out
    for epi in sorted(config.DOCUMENTS_DIR.glob("*/episodes.json")):
        out.update(_load_doc_index(epi.parent.name))
    return out


def _cam_frames(h5):
    try:
        with h5py.File(h5, "r") as f:
            cam = f.get("camera")
            if isinstance(cam, h5py.Group) and isinstance(cam.get("left_picture"), h5py.Dataset):
                return int(cam["left_picture"].shape[0])
    except Exception:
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


def reindex_one(kf_path, apply, force, check_video=False, idx=None, clamp=False, right_align=False):
    ep = kf_path.stem
    try:
        d = json.loads(kf_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return "skip", f"json-read-fail:{e}"
    vs = d.get("valid_segment")
    if not isinstance(vs, list) or not vs:
        return "skip", "no-valid_segment"
    segs = []
    for s in vs:
        try:
            segs.append((int(s["start"]), int(s["end"])))
        except (KeyError, TypeError, ValueError):
            continue
    if not segs:
        return "skip", "empty-segs"
    segs.sort()

    # 防重复位移：首段已从 0 起（疑似已重索引）→ SKIP，--force 可强过；
    # --right-align 时强制重算（把已左对齐的子集段改贴右端，故要越过守卫）
    if (not force) and (not right_align) and segs[0][0] == 0:
        return "skip", "already-0based(首段从0起)"

    # HDF5 相机帧（裁剪后 0-based 总数）
    src_root, h5 = _find_hdf5(ep, idx)
    if not h5:
        return "skip", "no-hdf5(maybe-moved-to-Typical_case)"
    n_cam = _cam_frames(h5)
    if n_cam is None:
        return "skip", "cam-read-fail"

    # 视频裁剪一致性校验（可选 --check-video；默认 OFF）：重索引只依赖 HDF5 n_cam，不依赖 mp4，
    # 故默认跳过 ffprobe 飞快执行；视频重建统一放流水线最后一步。开启时才对每集跑 ffprobe。
    video_note = "video-check-skipped"
    if check_video:
        rel_dir = Path(str(h5.relative_to(src_root))).parent / h5.stem
        mp4_n, mp4_err = _mp4_frames(rel_dir)
        if mp4_err == "missing":
            video_note = "no-mp4"
        elif mp4_err:
            return "skip", f"mp4-probe-fail:{mp4_err}"
        else:
            video_ok = abs(mp4_n - n_cam) <= max(2, n_cam * 0.02)
            video_note = f"mp4={mp4_n} cam={n_cam}"
            if not video_ok:
                return "skip", f"needs-video-rebuild(mp4={mp4_n} != cam={n_cam})"

    # 保留集 = valid_segment 并集（已按序）。
    # 左对齐（默认）：段 i 的视频起始 = 前 i 段长度之和（从 0 起）。
    # 右对齐（--right-align）：整体贴视频右端，offset = n_cam - 总段长，最大 end 落到 cam-1；
    #   用于「同 HDF5 被两 doc 共用、本 doc 是裁剪段的子集」的情况（子集段终点=裁边界 → 右对齐才对）。
    total_len = sum((ce - cs + 1) for cs, ce in segs)
    offset0 = (n_cam - total_len) if right_align else 0
    kept_starts = []
    cum = offset0
    for cs, ce in segs:
        kept_starts.append(cum)
        cum += (ce - cs + 1)
    new_segs = [(ks, ks + (ce - cs)) for (cs, ce), ks in zip(segs, kept_starts)]

    # 校验：最大 end < HDF5 相机帧数
    # --clamp：标注段比实际 HDF5 长（如同一 HDF5 被两文档共用、按另一文档的段裁的）
    # → 不 abort，把超出实有帧数的尾部截到 cam-1（那几帧 HDF5 里本就不存在）。
    max_end = max(e for _, e in new_segs)
    clamped = False
    if max_end >= n_cam:
        if not clamp:
            return "abort", f"reindex-overflow(max_end={max_end} >= cam={n_cam})"
        trimmed = []
        for s, e in new_segs:
            if s >= n_cam:
                continue  # 整段都在实有帧之外 → 丢
            if e >= n_cam:
                e = n_cam - 1
            if s > e:
                continue  # 截空 → 丢
            trimmed.append((s, e))
        if not trimmed:
            return "abort", f"clamp-后无有效段(max_end={max_end} >= cam={n_cam})"
        new_segs = trimmed
        max_end = max(e for _, e in new_segs)
        clamped = True

    # label 子范围（在 valid_segment 内）同法重索引
    new_label = []
    for l in (d.get("label") or []):
        try:
            ls, le = int(l["start"]), int(l["end"])
        except (KeyError, TypeError, ValueError):
            nl = dict(l)  # 无法解析则原样保留（尽量不丢）
            new_label.append(nl)
            continue
        vid_ls = vid_le = None
        for (cs, ce), ks in zip(segs, kept_starts):
            if cs <= ls <= ce:
                vid_ls = ks + (ls - cs)
                vid_le = ks + (le - cs)  # label 必在段内（设计约定），无需 clamp
                break
        if vid_ls is None:
            continue  # 不在任何保留段内 → 丢弃（理论不应发生）
        # 与段同步：超出实有帧数的部分截掉（正常在范围内时是 no-op）
        if vid_ls >= n_cam:
            continue  # label 起点已在视频外 → 丢
        if vid_le >= n_cam:
            vid_le = n_cam - 1
        if vid_ls > vid_le:
            continue  # 截空 → 丢
        nl = dict(l)
        nl["start"], nl["end"] = vid_ls, vid_le
        new_label.append(nl)

    print(f"[{'APPLY' if apply else 'DRY'}] {ep}: segs={segs} -> {new_segs}"
          f"{' [CLAMP 截到cam-1]' if clamped else ''}"
          f"{' [RIGHT-ALIGN]' if right_align else ''} | "
          f"label重索引={len(new_label)} | {video_note} | cam={n_cam}")
    if not apply:
        return "dry", None

    # 备份 + 写
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    bak = BACKUP_ROOT / (str(kf_path.relative_to(KF)).replace("/", "_") + ".bak")
    try:
        shutil.copyfile(str(kf_path), str(bak))
    except Exception as e:  # noqa: BLE001
        return "abort", f"backup-fail:{e}"
    new_d = dict(d)
    new_d["valid_segment"] = [{"start": cs, "end": ce} for cs, ce in new_segs]
    if new_label:
        new_d["label"] = new_label
    # frame_base 保持 0（C4 0-based 约定，不改）
    kf_path.write_text(json.dumps(new_d, ensure_ascii=False, indent=2), encoding="utf-8")
    return "ok", None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", help="限定文档（只处理 Keyframes/<doc>/ 下）")
    ap.add_argument("--all", action="store_true", help="处理全平台含 valid_segment 的 ep")
    ap.add_argument("--apply", action="store_true", help="默认 dry-run")
    ap.add_argument("--force", action="store_true", help="忽略 already-0based 守卫")
    ap.add_argument("--check-video", action="store_true",
                    help="可选：对每集跑 ffprobe 校验 mp4≈HDF5 帧数（默认 OFF，飞快不查视频）")
    ap.add_argument("--clamp", action="store_true",
                    help="标注段比 HDF5 实有帧长时（如同一 HDF5 被两文档共用），"
                         "把超出部分截到 cam-1 而不是 ABORT（默认 ABORT 保数据不动）")
    ap.add_argument("--right-align", action="store_true",
                    help="把段整体贴视频右端（offset=cam-总段长），用于子集段（终点=裁边界）的正确映射；"
                         "会越过 already-0based 守卫重算，对已满段是 no-op（buchong_2 的191418/191632用）")
    a = ap.parse_args()

    targets = []  # (kf_path)
    if a.doc:
        d = KF / a.doc
        if not d.is_dir():
            print(f"[FAIL] Keyframes/{a.doc} 不存在"); return
        for f in sorted(d.glob("*.json")):
            targets.append(f)
    elif a.all:
        for f in sorted(KF.rglob("*.json")):
            try:
                dd = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if dd.get("valid_segment"):
                targets.append(f)
    else:
        print("需 --doc <doc> 或 --all"); return

    # 用本地 episodes.json 索引直接定位 HDF5（避免 gvfs 递归扫描）；读不到则回落 glob。
    idx = _load_doc_index(a.doc) if a.doc else (_load_all_index() if a.all else {})
    print(f"episodes.json 索引条目={len(idx)}", file=sys.stderr)

    print((f"目标 ep 数={len(targets)} (APPLY)" if a.apply else
           f"目标 ep 数={len(targets)} (dry-run，加 --apply 才写)"))
    n_ok = n_skip = n_abort = n_dry = 0
    for kf_path in targets:
        res, why = reindex_one(kf_path, a.apply, a.force, a.check_video, idx, a.clamp, a.right_align)
        if res == "dry":
            n_dry += 1
        elif res == "ok":
            n_ok += 1
        elif res == "skip":
            n_skip += 1
            print(f"  [skip] {kf_path.stem}: {why}")
        elif res == "abort":
            n_abort += 1
            print(f"  [ABORT] {kf_path.stem}: {why}")
    print(f"[汇总] ok={n_ok} dry={n_dry} skip={n_skip} abort={n_abort}")


if __name__ == "__main__":
    main()
