#!/usr/bin/env python3
"""产物层视频-关节对齐核验：对比 EPISODES_ROOT 下每集的
CameraVideo*Merged.mp4（ffprobe 取时长/帧数）与 JointStatus.txt（行数=关节帧数），
并对照源 HDF5 的关节时间戳跨度（可靠 30Hz），确认 dashboard 实际播放的视频与关节曲线是否对得上。

用法（服务器，cwd = ~/robot_qc/robot_qc-tools）：
    python3 verify_product_alignment.py <doc_id> [ep_stem1 ep_stem2 ...] [--tol 0.1]
    # 不跟 ep 则扫该 doc 全部有产物的 episode
依赖：ffprobe（ffmpeg）必须在 PATH；源 HDF5 经 DOC_SOURCE_ROOTS 可读。
"""
import importlib.util
import json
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
doc_id = None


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


def collect_products(doc_id, ep_filter=None):
    root = Path(getattr(config, "EPISODES_ROOT", "")) / doc_id
    result = {}
    if not root.exists():
        print(f"[warn] EPISODES_ROOT/doc 不存在: {root}", file=sys.stderr)
        return result
    try:
        r1 = subprocess.run(["find", str(root), "-name", "CameraVideo*Merged.mp4"],
                           capture_output=True, text=True, timeout=600)
        for line in r1.stdout.splitlines():
            p = Path(line.strip())
            if not p.exists():
                continue
            stem = p.parent.name
            result.setdefault(stem, ([], []))[0].append(p)
    except Exception as e:
        print(f"[warn] find mp4 失败: {e}", file=sys.stderr)
    try:
        r2 = subprocess.run(["find", str(root), "-name", "JointStatus.txt"],
                           capture_output=True, text=True, timeout=600)
        for line in r2.stdout.splitlines():
            p = Path(line.strip())
            if not p.exists():
                continue
            stem = p.parent.name
            result.setdefault(stem, ([], []))[1].append(p)
    except Exception as e:
        print(f"[warn] find txt 失败: {e}", file=sys.stderr)
    if ep_filter:
        result = {k: v for k, v in result.items() if k in ep_filter}
    return result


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
        return None, None
    import h5py
    with h5py.File(h5, "r") as f:
        if isinstance(f.get("timestamp_ns"), h5py.Dataset):
            ts = np.asarray(f["timestamp_ns"][:], dtype=np.int64)
            return (int(ts[-1]) - int(ts[0])) / 1e9, len(ts)
    return None, None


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
    global doc_id
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    doc_id = sys.argv[1].strip()
    args = sys.argv[2:]
    tol = 0.1
    if "--tol" in args:
        i = args.index("--tol")
        if i + 1 < len(args):
            tol = float(args[i + 1])
        args = args[:i] + args[i + 2:]
    eps = set(args)
    products = collect_products(doc_id, eps if eps else None)

    print(f"文档 {doc_id}：产物层核验 {len(products)} 集（EPISODES_ROOT={getattr(config, 'EPISODES_ROOT', '')}）")
    print()
    hdr = f"{'episode_id':<32}{'v_dur_s':>9}{'v_fps*':>8}{'joint_span_s':>13}{'ratio':>8}  verdict"
    print(hdr)
    print("-" * len(hdr))
    n_align = n_mis = n_skip = 0
    for stem in sorted(products):
        mp4s, txts = products[stem]
        v_dur = v_frames = None
        v_msg = ""
        if mp4s:
            v_dur, v_frames, err = ffprobe_video(mp4s[0])
            if err:
                v_msg = err
        j_span, j_n = joint_span_and_count(doc_id, stem)
        txt_n = txt_lines(txts[0]) if txts else None
        v_fps = (v_frames / v_dur) if (v_frames and v_dur) else None
        if v_dur and j_span:
            ratio = v_dur / j_span
            if abs(ratio - 1) <= tol:
                verdict = "ALIGNED"
                n_align += 1
            else:
                verdict = "MISMATCH"
                n_mis += 1
        else:
            verdict = "SKIP"
            n_skip += 1
        vd = f"{v_dur:.2f}" if v_dur else "-"
        vf = f"{v_fps:.1f}" if v_fps else "-"
        js = f"{j_span:.2f}" if j_span else "-"
        rt = f"{ratio:.2f}" if (v_dur and j_span) else "-"
        extra = ""
        if v_msg:
            extra += f"  [{v_msg}]"
        if txt_n is not None:
            extra += f"  txt_lines={txt_n}"
        if j_n is not None:
            extra += f"  src_joint_n={j_n}"
        print(f"{stem:<32}{vd:>9}{vf:>8}{js:>13}{rt:>8}  {verdict}{extra}")
    print()
    print(f"判定(视频时长 vs 关节跨度, tol={tol}): ALIGNED={n_align}  MISMATCH={n_mis}  SKIP={n_skip}")
    print("说明：ALIGNED=产物视频时长≈源关节跨度→dashboard 视频与关节对应；"
          "MISMATCH=视频比关节短/长→截断或拉伸；SKIP=缺 ffprobe 或产物/源缺失。")


if __name__ == "__main__":
    main()
