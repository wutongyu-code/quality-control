#!/usr/bin/env python3
r"""fix_doc_fps30.py — 相机时间戳异常文档：统一 fps 重导视频 + 修 meta

背景（大D 2026-09-22 严令）：
  20260909_AF3A-5_store_duty 这批相机 timestamp_ns 跨度异常（1000 帧铺 377.36s
  → 反推 fps=2.65），视频按相机轴编码成 377s 慢放。处置：整文档统一 fps=30
  重新编码视频 + 同步修正 episodes.json 的 camera_duration_s（前端 S.fps =
  camera_num_frames/camera_duration_s，底部栏 meta fps 同源）+
  Keyframes/<doc>/*.json 里已导出的 fps 字段（不修则旧范围 seek 错位）。

流程（顺序即正确性）：
  1) 备份并改 documents/<doc>/episodes.json：camera_duration_s = camera_num_frames/fps
  2) 备份并改 SMB Keyframes/<doc>/*.json：fps 字段 → 30（无该字段的旧文件跳过）
  3) BUILD_FPS=<fps> + build_episodes.build_all(force=True, doc=<doc>) 重编全部视频
  4) ffprobe 复核：merged.mp4 duration ≈ camera_num_frames/fps（±0.5s）

跑法（服务器，cwd ~/robot_qc/robot_qc-tools）：
  python3 fix_doc_fps30.py --doc 20260909_AF3A-5_store_duty           # 全流程
  python3 fix_doc_fps30.py --doc ... --meta-only                      # 只改 json 不重编视频
  python3 fix_doc_fps30.py --doc ... --verify-only                    # 只 ffprobe 复核
  python3 fix_doc_fps30.py --doc ... --fps 30                         # 默认就是 30
"""
import os
import sys
import json
import shutil
import argparse
import subprocess
import time
from pathlib import Path

# ── 让 build_episodes / config（位于 multi_user_qc）可 import ──
for cand in [Path.home() / "robot_qc" / "multi_user_qc",
             Path("/home/lijingjun/robot_qc/multi_user_qc")]:
    if (cand / "build_episodes.py").exists():
        sys.path.insert(0, str(cand))
        break
import config  # noqa: E402
import build_episodes  # noqa: E402

TS = time.strftime("%Y%m%d_%H%M%S")


def backup(p: Path, tag: str) -> Path:
    b = p.with_suffix(p.suffix + f".bak_{tag}_{TS}")
    shutil.copy2(p, b)
    return b


def iter_episodes(eps):
    """yield (ep_id, ep_dict)。兼容 episodes 为 dict(key=ep_id) 或 list(item 含 episode_id)。"""
    if isinstance(eps, dict):
        for k, v in eps.items():
            yield k, v
    elif isinstance(eps, list):
        for v in eps:
            if isinstance(v, dict):
                yield v.get("episode_id"), v


def fix_episodes_meta(doc: str, fps: float):
    """episodes.json: camera_duration_s = camera_num_frames/fps（备份后原地改）。"""
    jp = Path(config.DOCUMENTS_DIR) / doc / "episodes.json"
    if not jp.exists():
        print(f"[meta] 找不到 {jp}，跳过 episodes.json 修复")
        return
    d = json.loads(jp.read_text(encoding="utf-8"))
    eps = d.get("episodes")
    if not isinstance(eps, (dict, list)):
        print(f"[meta] episodes.json 结构异常（episodes 非 dict/list），跳过")
        return
    n_changed = 0
    for _eid, ep in iter_episodes(eps):
        if not isinstance(ep, dict):
            continue
        nf = int(ep.get("camera_num_frames") or 0)
        if nf <= 0:
            continue
        new_dur = round(nf / fps, 4)
        old = ep.get("camera_duration_s")
        if old is None or abs(float(old) - new_dur) > 0.01:
            ep["camera_duration_s"] = new_dur
            n_changed += 1
    b = backup(jp, "fps")
    jp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[meta] episodes.json：{sum(1 for _,_e in iter_episodes(eps))} 个 ep，"
          f"改 {n_changed} 条 camera_duration_s → {fps}fps 基准（备份 {b.name}）")


def fix_keyframes_fps(doc: str, fps: float):
    """Keyframes/<doc>/*.json 的 fps 字段 → fps（无字段跳过；备份整个目录）。"""
    kd = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / doc
    if not kd.exists():
        print(f"[kf] 无 Keyframes 目录 {kd}，跳过")
        return
    files = sorted(kd.glob("*.json"))
    n = 0
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[kf] 解析失败跳过 {f.name}: {e}")
            continue
        if "fps" in d:
            d["fps"] = fps
            f.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            n += 1
    print(f"[kf] Keyframes/{doc}/：{len(files)} 个 json，改 fps 字段 {n} 个"
          f"（备份目录 {kd}.bak_{TS}）")
    # 整目录备份（含无 fps 的旧文件，保可恢复）
    shutil.copytree(kd, str(kd) + f".bak_{TS}", dirs_exist_ok=True)


def rebuild_videos(doc: str, fps: float):
    """BUILD_FPS=<fps> + build_all(force=True, doc=...) 重编该文档全部视频。"""
    os.environ["BUILD_FPS"] = str(fps)
    print(f"[video] BUILD_FPS={fps} 开始重编文档 {doc} 全部视频（force）…")
    t0 = time.time()
    build_episodes.build_all(force=True, doc=doc)
    print(f"[video] 重编完成，用时 {time.time()-t0:.0f}s")


def ffprobe_mp4(p: Path):
    """返回 (packets, duration)；失败 (None, None)。json 按 key 取（列序不可信）。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-count_packets",
             "-show_entries", "stream=nb_read_packets,duration", "-of", "json", str(p)],
            capture_output=True, timeout=120)
        d = json.loads(r.stdout.decode(errors="replace"))
        s = (d.get("streams") or [{}])[0]
        return int(s.get("nb_read_packets") or 0), float(s.get("duration") or 0)
    except Exception:
        return None, None


def verify(doc: str, fps: float):
    """逐 ep 复核 merged.mp4：duration ≈ camera_num_frames/fps（±0.5s）。"""
    jp = Path(config.DOCUMENTS_DIR) / doc / "episodes.json"
    d = json.loads(jp.read_text(encoding="utf-8"))
    eps = d.get("episodes") or []
    ok = bad = 0
    bad_list = []
    for ep_id, ep in iter_episodes(eps):
        if not isinstance(ep, dict):
            continue
        nf = int(ep.get("camera_num_frames") or 0)
        rel = ep.get("_h5_rel") or ""
        stem = Path(rel).stem or ep_id or "?"
        mp4 = Path(config.EPISODES_ROOT) / Path(rel).parent / stem / "CameraVideoMerged.mp4"
        if not nf or not mp4.exists():
            bad += 1
            bad_list.append((ep_id or stem, "无mp4或无帧数"))
            continue
        pk, dur = ffprobe_mp4(mp4)
        exp = nf / fps
        if dur is None or abs(dur - exp) > 0.5:
            bad += 1
            bad_list.append((ep_id or stem, f"dur={dur} ≠ 期望 {exp:.2f}s (frames={nf})"))
        else:
            ok += 1
    print(f"[verify] duration 复核：匹配={ok} | 不匹配={bad}")
    for ep, why in bad_list:
        print(f"    ✗ {ep}: {why}")
    print("[verify] 判据：全部匹配 → 浏览器 Ctrl+F5 即见 30fps 正速回放")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--meta-only", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    a = ap.parse_args()

    if a.verify_only:
        verify(a.doc, a.fps)
        return
    print(f"=== fix_doc_fps30: doc={a.doc} fps={a.fps} ===")
    fix_episodes_meta(a.doc, a.fps)
    fix_keyframes_fps(a.doc, a.fps)
    if not a.meta_only:
        rebuild_videos(a.doc, a.fps)
    verify(a.doc, a.fps)
    print("=== done ===")


if __name__ == "__main__":
    main()
