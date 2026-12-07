#!/usr/bin/env python3
"""逐集时间戳取证：dump 指定 episode 的 camera/timestamp_ns 与 timestamp_ns 首尾、跨度、
隐含 fps、joint 是否落在 camera 窗口内，定位 NO_OVERLAP/DRIFT 真因
（采集损坏 vs 时间戳单位/偏移异常）。

用法（服务器，cwd = ~/robot_qc/robot_qc-tools）：
    python3 inspect_episode_timestamps.py <doc_id> <ep_stem1> [<ep_stem2> ...]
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
    raise RuntimeError("找不到 config.py")


config = load_config()


def find_h5_for_episode(doc_id: str, ep_stem: str):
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


def read_streams(h5_path: Path):
    import h5py
    with h5py.File(h5_path, "r") as h5:
        cam = h5.get("camera")
        cam_ts = (np.asarray(cam["timestamp_ns"][:], dtype=np.int64)
                  if isinstance(cam, h5py.Group) and isinstance(cam.get("timestamp_ns"), h5py.Dataset)
                  else None)
        joint_ts = (np.asarray(h5["timestamp_ns"][:], dtype=np.int64)
                    if isinstance(h5.get("timestamp_ns"), h5py.Dataset) else None)
    return cam_ts, joint_ts


def inspect(doc_id: str, ep_stem: str):
    p = find_h5_for_episode(doc_id, ep_stem)
    if p is None:
        print(f"[skip] {ep_stem}: 未找到 hdf5")
        return
    cam, joint = read_streams(p)
    if cam is None or joint is None:
        print(f"[skip] {ep_stem}: 缺 camera/timestamp_ns 或 timestamp_ns")
        return
    cam0, cam1 = int(cam[0]), int(cam[-1])
    j0, j1 = int(joint[0]), int(joint[-1])
    cam_span = (cam1 - cam0) / 1e9
    j_span = (j1 - j0) / 1e9
    cam_fps = len(cam) / cam_span if cam_span > 0 else 0.0
    j0_in = cam0 <= j0 <= cam1
    j1_in = cam0 <= j1 <= cam1
    idx = np.clip(np.searchsorted(cam, joint), 1, len(cam) - 1)
    left = idx - 1
    err = np.abs(np.minimum(np.abs(cam[left] - joint), np.abs(cam[idx] - joint))) / 1e6
    print(f"\n=== {ep_stem} ===  ({p})")
    print(f"  cam  : n={len(cam)}  [{cam0} .. {cam1}]  跨度={cam_span:.2f}s  隐含fps={cam_fps:.2f}")
    print(f"  joint: n={len(joint)}  [{j0} .. {j1}]  跨度={j_span:.2f}s")
    print(f"  joint[0] 落在 camera 窗口内? {j0_in}  (偏移 {(j0-cam0)/1e9:+.2f}s)")
    print(f"  joint[-1] 落在 camera 窗口内? {j1_in}  (偏移 {(j1-cam1)/1e9:+.2f}s)")
    print(f"  最近邻误差(ms): max={err.max():.1f}  mean={err.mean():.1f}  median={np.median(err):.1f}")
    if cam_fps and cam_fps < 10:
        print(f"  ⚠️ 相机隐含 fps={cam_fps:.2f} < 10 → 疑似相机时间戳异常（AF3A-5 典型 2.65fps 慢放）")


def main():
    if len(sys.argv) < 3:
        print("用法: python3 inspect_episode_timestamps.py <doc_id> <ep1> [<ep2> ...]")
        sys.exit(2)
    doc_id = sys.argv[1].strip()
    for ep in sys.argv[2:]:
        inspect(doc_id, ep.strip())


if __name__ == "__main__":
    main()
