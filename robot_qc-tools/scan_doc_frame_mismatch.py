#!/usr/bin/env python3
"""整文档批量扫描：列出 cam帧数≠joint行数 的 episode，并算跳帧/串位比例。

用法（服务器 SSH，cwd = ~/robot_qc/robot_qc-tools）：
    python3 scan_doc_frame_mismatch.py <doc_id> [--top N]

取数路径已对照 check_head_overlap.py 验证：
    camera 帧时间戳 = h5["camera"]["timestamp_ns"]  (绝对 ns, 每帧一行)
    joint 行时间戳 = h5["timestamp_ns"]             (顶层, 绝对 ns, 每行一帧)

输出列含义：
    cam/joint  : 相机帧数 / 关节行数
    diff       : cam - joint（视频帧与关节帧的差，正=相机多，负=关节多）
    head_s     : joint首帧 - cam首帧（秒）。>0 = 视频头部这段没有关节对应（串位头偏移）
    tail_s     : cam末帧 - joint末帧（秒）。>0 = 相机先结束、关节尾部多一段（串位尾偏移）
    holes      : 相机时间戳里的空洞数（间隔 > 2.5×中位间隔，即掉帧/停录）
    maxhole_s  : 最大单个空洞的秒数
    jump%      : 相机掉帧估算帧数 / cam帧数（跳帧占总帧比例）
    disp%      : 头+尾串位帧数 / max(cam,joint)（串位占总帧比例）
"""
import importlib.util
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
    raise RuntimeError("找不到 config.py（试过: %s）" % ", ".join(str(c) for c in candidates))


config = load_config()


def find_h5_for_doc(doc_id: str):
    found = []
    for _, root in getattr(config, "DOC_SOURCE_ROOTS", []):
        d = Path(root) / doc_id / "hdf5"
        try:
            r = subprocess.run(["find", str(d), "-maxdepth", "1", "-name", "*.hdf5"],
                               capture_output=True, text=True, timeout=180)
            found += [Path(x) for x in r.stdout.splitlines() if x.strip()]
        except Exception:
            pass
    # 去重（不同 root 不应重复，保险）
    seen = set()
    uniq = []
    for f in found:
        if str(f) not in seen:
            seen.add(str(f))
            uniq.append(f)
    return uniq


def read_streams(h5_path: Path):
    import h5py
    with h5py.File(h5_path, "r") as h5:
        cam_ts = None
        cam = h5.get("camera")
        if isinstance(cam, h5py.Group) and isinstance(cam.get("timestamp_ns"), h5py.Dataset):
            cam_ts = np.asarray(cam["timestamp_ns"][:], dtype=np.int64)
        joint_ts = None
        if isinstance(h5.get("timestamp_ns"), h5py.Dataset):
            joint_ts = np.asarray(h5["timestamp_ns"][:], dtype=np.int64)
    return cam_ts, joint_ts


def analyze(h5_path: Path):
    try:
        cam, joint = read_streams(h5_path)
    except Exception as e:
        return {"id": h5_path.stem, "err": str(e)}
    if cam is None:
        return {"id": h5_path.stem, "err": "no camera/timestamp_ns"}
    n_cam = len(cam)
    n_joint = len(joint) if joint is not None else 0

    # 相机掉帧空洞
    if n_cam >= 3:
        gaps = np.diff(cam.astype(np.int64))
        med = float(np.median(gaps)) if gaps.size else 0.0
        if med > 0:
            holes = gaps[gaps > 2.5 * med]
            missing = int(np.sum(holes / med))
            n_holes = int(holes.size)
            max_hole_s = float(holes.max()) / 1e9 if holes.size else 0.0
        else:
            missing = n_holes = 0
            max_hole_s = 0.0
    else:
        missing = n_holes = 0
        max_hole_s = 0.0
    jump_ratio = (missing / n_cam) if n_cam else 0.0

    # 头/尾串位
    if n_joint > 0:
        head_s = (int(joint[0]) - int(cam[0])) / 1e9
        tail_s = (int(cam[-1]) - int(joint[-1])) / 1e9
    else:
        head_s = tail_s = 0.0

    # 相机有效帧率（帧/秒）
    span_ns = int(cam[-1]) - int(cam[0])
    cam_rate = (n_cam / span_ns * 1e9) if span_ns > 0 else 0.0
    head_f = abs(head_s) * cam_rate
    tail_f = abs(tail_s) * cam_rate
    denom = max(n_cam, n_joint) if max(n_cam, n_joint) else 1
    disp_f = min(head_f + tail_f, denom)
    disp_ratio = disp_f / denom

    return {
        "id": h5_path.stem, "n_cam": n_cam, "n_joint": n_joint,
        "diff": n_cam - n_joint, "head_s": head_s, "tail_s": tail_s,
        "n_holes": n_holes, "max_hole_s": max_hole_s,
        "jump_ratio": jump_ratio, "disp_ratio": disp_ratio,
    }


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    doc_id = sys.argv[1].strip()
    top = 9999
    if "--top" in sys.argv:
        i = sys.argv.index("--top")
        if i + 1 < len(sys.argv):
            top = int(sys.argv[i + 1])

    h5s = find_h5_for_doc(doc_id)
    if not h5s:
        print(f"FAIL: doc={doc_id} 在 DOC_SOURCE_ROOTS 下没找到 hdf5/（gvfs 挂了？或 doc_id 拼错？）")
        sys.exit(2)

    rows = []
    skipped = 0
    for h in sorted(h5s):
        r = analyze(h)
        if "err" in r:
            print(f"  [skip] {r['id']}: {r['err']}", file=sys.stderr)
            skipped += 1
            continue
        rows.append(r)

    mism = [r for r in rows if r["diff"] != 0]
    mism.sort(key=lambda r: abs(r["diff"]), reverse=True)

    print(f"文档 {doc_id}: 共扫 {len(rows)} 个 episode（跳过 {skipped}），cam≠joint 的 {len(mism)} 个")
    print()
    hdr = f"{'episode_id':<32}{'cam':>6}{'joint':>7}{'diff':>7}{'head_s':>9}{'tail_s':>9}{'holes':>7}{'maxhole':>9}{'jump%':>8}{'disp%':>8}"
    print(hdr)
    print("-" * len(hdr))
    for r in mism[:top]:
        print(f"{r['id']:<32}{r['n_cam']:>6}{r['n_joint']:>7}{r['diff']:>7}"
              f"{r['head_s']:>9.2f}{r['tail_s']:>9.2f}{r['n_holes']:>7}"
              f"{r['max_hole_s']:>9.2f}{r['jump_ratio']*100:>7.1f}{r['disp_ratio']*100:>8.1f}")
    if len(mism) > top:
        print(f"... 其余 {len(mism) - top} 个略（加 --top 调大）")

    if mism:
        diffs = sorted(abs(r["diff"]) for r in mism)
        jr = sorted(r["jump_ratio"] for r in mism)
        dr = sorted(r["disp_ratio"] for r in mism)
        print()
        print(f"汇总（仅 mismatch 的 {len(mism)} 个）:")
        print(f"  diff绝对值: 最大={diffs[-1]} 中位={diffs[len(diffs)//2]} 均值={sum(diffs)/len(diffs):.1f}")
        print(f"  jump%     : 最大={jr[-1]*100:.1f} 中位={jr[len(jr)//2]*100:.1f}")
        print(f"  disp%     : 最大={dr[-1]*100:.1f} 中位={dr[len(dr)//2]*100:.1f}")


if __name__ == "__main__":
    main()
