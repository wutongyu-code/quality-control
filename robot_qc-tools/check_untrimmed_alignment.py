#!/usr/bin/env python3
"""check_untrimmed_alignment.py — 「未截断」不合格集的视频↔关节对齐专项核验。

背景：cleanup 列表里备注为「未截断」的不合格 HDF5，疑似未经裁剪、可能仍有用。
本脚本从 outcome/<doc>/不合格/*.json 中筛出 note 含「未截断」的条目，
对每集做两层比对（口径与 verify_product_alignment.py 完全一致）：
  ① 对齐判定：mp4 时长(ffprobe) vs 源 HDF5 关节时间戳跨度，ratio 在 tol 内 = ALIGNED
  ② 帧数比对：mp4 nb_read_packets(视频帧) vs 源 HDF5 timestamp_ns 长度(关节帧)
     统计「视频帧 > 关节帧」的集数与占比（camera 时间戳拉伸的量化指标）

用法（服务器，cwd = ~/robot_qc/robot_qc-tools）：
    python3 check_untrimmed_alignment.py <doc_id> [--note 未截断] [--tol 0.1] [--json]
    # --note 改筛选关键字；--json 输出机器可读报告
依赖：ffprobe 在 PATH；源 HDF5 经 DOC_SOURCE_ROOTS 可读；h5py、numpy。
"""
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent


def load_config():
    candidates = [
        HERE / "../multi_user_qc/config.py",
        HERE / "../robot_qc/multi_user_qc/config.py",
        Path.cwd() / "config.py",
        Path.cwd() / "multi_user_qc/config.py",
    ]
    for p in candidates:
        cp = p.resolve()
        if cp.exists():
            spec = importlib.util.spec_from_file_location("config", cp)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise RuntimeError("找不到 config.py")


config = load_config()


def clean_ep(ep_id):
    """去掉导出后缀 _eNNN（与 qc_cleanup._clean_episode_id 一致）。"""
    return re.sub(r"_e\d+$", "", ep_id) if ep_id else ep_id


def list_untrimmed(doc_id, note_kw):
    """筛 note 含 note_kw 的不合格记录，返回 [(ep_stem, note, json_path), ...]。"""
    base = Path(config.SMB_QUALITY_CHECK) / "outcome" / doc_id / "不合格"
    if not base.exists():
        print(f"[err] 不合格目录不存在: {base}", file=sys.stderr)
        return []
    out = []
    for jf in sorted(base.glob("*.json")):
        try:
            rec = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            rec = {}
        note = (rec.get("note") or "")
        ep = clean_ep(rec.get("episode_id") or jf.stem)
        if note_kw in note:
            out.append((ep, note, jf))
    return out


def find_h5_for_episode(doc_id, ep_stem):
    for _, root in getattr(config, "DOC_SOURCE_ROOTS", []):
        d = Path(root) / doc_id / "hdf5"
        cand = d / f"{ep_stem}.hdf5"
        if cand.exists():
            return cand
        try:
            r = subprocess.run(["find", str(d), "-maxdepth", "1", "-name", f"{ep_stem}.hdf5"],
                               capture_output=True, text=True, timeout=180)
            if r.stdout.strip():
                return Path(r.stdout.strip().splitlines()[0])
        except Exception:
            pass
    return None


def find_ep_products(doc_id, stems):
    """一次 find 拿到 EPISODES_ROOT/<doc> 下目标集的 mp4 与 JointStatus.txt。"""
    root = Path(getattr(config, "EPISODES_ROOT", "")) / doc_id
    mp4_map, txt_map = {}, {}
    if not root.exists():
        print(f"[warn] EPISODES_ROOT/doc 不存在: {root}", file=sys.stderr)
        return mp4_map, txt_map
    want = set(stems)
    try:
        r = subprocess.run(["find", str(root), "-name", "CameraVideo*Merged.mp4"],
                           capture_output=True, text=True, timeout=600)
        for line in r.stdout.splitlines():
            p = Path(line.strip())
            if p.parent.name in want:
                mp4_map.setdefault(p.parent.name, p)
    except Exception as e:
        print(f"[warn] find mp4 失败: {e}", file=sys.stderr)
    try:
        r = subprocess.run(["find", str(root), "-name", "JointStatus.txt"],
                           capture_output=True, text=True, timeout=600)
        for line in r.stdout.splitlines():
            p = Path(line.strip())
            if p.parent.name in want:
                txt_map.setdefault(p.parent.name, p)
    except Exception as e:
        print(f"[warn] find txt 失败: {e}", file=sys.stderr)
    return mp4_map, txt_map


def ffprobe_video(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-count_packets",
                            "-select_streams", "v:0",
                            "-show_entries", "stream=nb_read_packets:format=duration",
                            "-of", "json", str(path)],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return None, None, r.stderr.strip() or "ffprobe 非零退出"
        data = json.loads(r.stdout)
        st = data.get("streams", [{}])[0]
        fmt = data.get("format", {})
        dur = st.get("duration") or fmt.get("duration")
        dur = float(dur) if dur else None
        pkts = st.get("nb_read_packets")
        pkts = int(pkts) if pkts and str(pkts).isdigit() else None
        return dur, pkts, None
    except FileNotFoundError:
        return None, None, "ffprobe 未安装（需 ffmpeg）"
    except Exception as e:
        return None, None, str(e)


def joint_span_and_count(doc_id, ep_stem):
    h5 = find_h5_for_episode(doc_id, ep_stem)
    if not h5:
        return None, None, None
    import h5py
    with h5py.File(h5, "r") as f:
        if isinstance(f.get("timestamp_ns"), h5py.Dataset):
            ts = np.asarray(f["timestamp_ns"][:], dtype=np.int64)
            return (int(ts[-1]) - int(ts[0])) / 1e9, len(ts), str(h5)
    return None, None, str(h5)


def txt_lines(path):
    try:
        n = 0
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.strip():
                    n += 1
        return n
    except Exception:
        return None


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    doc_id = sys.argv[1].strip()
    args = sys.argv[2:]
    tol, note_kw, as_json = 0.1, "未截断", False
    if "--tol" in args:
        i = args.index("--tol")
        tol = float(args[i + 1])
        args = args[:i] + args[i + 2:]
    if "--note" in args:
        i = args.index("--note")
        note_kw = args[i + 1]
        args = args[:i] + args[i + 2:]
    if "--json" in args:
        as_json = True
        args = [a for a in args if a != "--json"]
    extra_eps = set(args)

    rows = list_untrimmed(doc_id, note_kw)
    for ep in sorted(extra_eps):  # 允许手动追加单集
        rows.append((ep, "(手动指定)", None))
    if not rows:
        print(f"[ok] {doc_id}: outcome/不合格/ 中无 note 含「{note_kw}」的记录")
        return
    stems = [ep for ep, _, _ in rows]
    mp4_map, txt_map = find_ep_products(doc_id, stems)

    report = []
    n_align = n_mis = n_skip = 0
    n_vgt = 0  # 视频帧 > 关节帧
    for stem, note, jf in rows:
        v_dur = v_frames = None
        v_msg = ""
        mp4 = mp4_map.get(stem)
        if mp4:
            v_dur, v_frames, err = ffprobe_video(mp4)
            if err:
                v_msg = err
        j_span, j_n, h5p = joint_span_and_count(doc_id, stem)
        t_n = txt_lines(txt_map[stem]) if stem in txt_map else None
        v_fps = (v_frames / v_dur) if (v_frames and v_dur) else None
        ratio = (v_dur / j_span) if (v_dur and j_span) else None
        if ratio is not None:
            if abs(ratio - 1) <= tol:
                verdict = "ALIGNED"
                n_align += 1
            else:
                verdict = "MISMATCH"
                n_mis += 1
        else:
            verdict = "SKIP"
            n_skip += 1
        fcmp = "-"
        if v_frames is not None and j_n is not None:
            fcmp = f"{v_frames - j_n:+d}"
            if v_frames > j_n:
                n_vgt += 1
        report.append({
            "episode_id": stem, "note": note,
            "video_frames": v_frames, "joint_frames_src": j_n,
            "joint_frames_txt": t_n, "video_joint_diff": fcmp,
            "v_dur_s": v_dur, "joint_span_s": j_span, "v_fps": v_fps,
            "dur_ratio": ratio, "verdict": verdict,
            "mp4": str(mp4) if mp4 else None, "hdf5": h5p, "msg": v_msg,
        })

    if as_json:
        print(json.dumps({"doc_id": doc_id, "note_kw": note_kw, "tol": tol,
                          "total": len(rows), "aligned": n_align,
                          "mismatch": n_mis, "skip": n_skip,
                          "video_gt_joint": n_vgt, "items": report},
                         ensure_ascii=False, indent=2))
        return

    hdr = (f"{'episode_id':<30}{'v_frames':>9}{'j_frames':>9}{'diff':>8}"
           f"{'v_dur_s':>9}{'j_span_s':>9}{'v_fps':>7}{'ratio':>7}  verdict")
    print(hdr)
    print("-" * len(hdr))
    for it in report:
        vf = str(it["video_frames"]) if it["video_frames"] is not None else "-"
        jf = str(it["joint_frames_src"]) if it["joint_frames_src"] is not None else "-"
        vd = f"{it['v_dur_s']:.2f}" if it["v_dur_s"] else "-"
        js = f"{it['joint_span_s']:.2f}" if it["joint_span_s"] else "-"
        vfps = f"{it['v_fps']:.1f}" if it["v_fps"] else "-"
        rt = f"{it['dur_ratio']:.2f}" if it["dur_ratio"] is not None else "-"
        extra = f"  [{it['msg']}]" if it["msg"] else ""
        print(f"{it['episode_id']:<30}{vf:>9}{jf:>9}{it['video_joint_diff']:>8}"
              f"{vd:>9}{js:>9}{vfps:>7}{rt:>7}  {it['verdict']}{extra}")

    total = len(rows)
    n_le = total - n_vgt - (total - n_align - n_mis - n_skip and 0 or 0)
    print()
    print(f"=== 未截断集核验汇总（note 含「{note_kw}」, tol={tol}） ===")
    print(f"总集数: {total}  |  ALIGNED={n_align}  MISMATCH={n_mis}  SKIP={n_skip}")
    if total:
        print(f"视频帧 > 关节帧: {n_vgt} 集（占比 {n_vgt / total * 100:.1f}%）")
        print(f"视频帧 ≤ 关节帧: {total - n_vgt} 集（占比 {(total - n_vgt) / total * 100:.1f}%）")
    mis = [it["episode_id"] for it in report if it["verdict"] == "MISMATCH"]
    if mis:
        print(f"MISMATCH 清单: {' '.join(mis)}")
    print("说明：ALIGNED=视频时长≈关节跨度(可用性口径)；"
          "v_fps 明显偏离 30 = 相机时间戳拉伸（帧数比对仅供量化参考，对齐以时长 ratio 为准）。")


if __name__ == "__main__":
    main()
