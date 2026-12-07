#!/usr/bin/env python3
"""整文档时间戳同源验证：证明 cam 与 joint 是「同一物理过程、仅时间窗口偏移（预卷）」，
而非帧损坏 / 时钟不同源。这是 (b) 时间戳对齐修复前的"铁证"一步。

用法（服务器 SSH，cwd = ~/robot_qc/robot_qc-tools）：
    python3 verify_timestamps_coaligned.py <doc_id> [--top N] [--strict-ms 50]

判据（读源 HDF5 绝对时间戳，与 check_head_overlap.py 同路径）：
    cam_ts   = h5["camera"]["timestamp_ns"]   绝对 ns（每相机帧一行）
    joint_ts = h5["timestamp_ns"]             绝对 ns（每关节行一行）
    对每关节行 j：c = argmin_c |cam_ts[c]-joint_ts[j]|（最近邻相机帧，向量化 searchsorted）
    误差 e_j = |cam_ts[c]-joint_ts[j]| (ms)
    窗口：joint 是否落在 [cam_ts[0], cam_ts[-1]] 跨度内

逐集输出：max_e / mean_e / median_e(ms) + 判定
    ★ 判别"是否同源"以 median_e 为准（max_e 会被相机空洞顶高，见下）：
    OK_SAMECLOCK  med_e < 50          → 同源、记录同一物理过程，仅空洞造成大 max_e
    DRIFT_CLOCK   50 <= med_e < 500    → 轻漂移，对齐仍可用
    SUSPECT_CLOCK med_e >= 500         → 时钟不同源 / 严重错位嫌疑
    NO_OVERLAP    joint 窗口完全落在相机跨度外 → 损坏嫌疑（需单独取证）

说明：相机录制有空洞（gap）时，落在空洞里的关节行附近无相机帧，
其 nearest-frame 误差会被顶到秒级（max_e 大），但 median_e 仍很小 → 这
是空洞副产物、非数据损坏。故以 median_e 定同源、以 max_e 仅示空洞分布。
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


def analyze(h5_path: Path, strict_ms: float):
    try:
        cam, joint = read_streams(h5_path)
    except Exception as e:
        return {"id": h5_path.stem, "err": str(e)}
    if cam is None or joint is None:
        return {"id": h5_path.stem, "err": "no camera/joint timestamp_ns"}
    cam = np.asarray(cam, dtype=np.int64)
    joint = np.asarray(joint, dtype=np.int64)
    if len(cam) < 2 or len(joint) < 1:
        return {"id": h5_path.stem, "err": "too few frames"}
    # 最近邻相机帧（cam 单调不减，searchsorted 向量化）
    idx = np.searchsorted(cam, joint)
    idx = np.clip(idx, 1, len(cam) - 1)
    left = idx - 1
    dl = np.abs(cam[left] - joint)
    dr = np.abs(cam[idx] - joint)
    pick = np.where(dl <= dr, left, idx)
    err_ms = np.abs(cam[pick] - joint) / 1e6
    max_e = float(err_ms.max())
    mean_e = float(err_ms.mean())
    med_e = float(np.median(err_ms))
    j0_in = (joint[0] >= cam[0]) and (joint[0] <= cam[-1])
    j1_in = (joint[-1] >= cam[0]) and (joint[-1] <= cam[-1])
    # 同源判据以 median_e 为准（max_e 受相机空洞干扰，见模块 docstring）
    if not (j0_in or j1_in):
        verdict = "NO_OVERLAP"
    elif med_e >= 500:
        verdict = "SUSPECT_CLOCK"
    elif med_e >= 50:
        verdict = "DRIFT_CLOCK"
    else:
        verdict = "OK_SAMECLOCK"
    return {
        "id": h5_path.stem, "n_cam": len(cam), "n_joint": len(joint),
        "max_e": max_e, "mean_e": mean_e, "med_e": med_e,
        "j0_in": j0_in, "j1_in": j1_in, "verdict": verdict,
    }


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    doc_id = sys.argv[1].strip()
    top = 9999
    strict_ms = 50.0
    if "--top" in sys.argv:
        i = sys.argv.index("--top")
        if i + 1 < len(sys.argv):
            top = int(sys.argv[i + 1])
    if "--strict-ms" in sys.argv:
        i = sys.argv.index("--strict-ms")
        if i + 1 < len(sys.argv):
            strict_ms = float(sys.argv[i + 1])

    h5s = find_h5_for_doc(doc_id)
    if not h5s:
        print(f"FAIL: doc={doc_id} 在 DOC_SOURCE_ROOTS 下没找到 hdf5/")
        sys.exit(2)

    rows = []
    for h in sorted(h5s):
        r = analyze(h, strict_ms)
        if "err" in r:
            print(f"  [skip] {r['id']}: {r['err']}", file=sys.stderr)
            continue
        rows.append(r)

    counts = {"OK_SAMECLOCK": 0, "DRIFT_CLOCK": 0, "SUSPECT_CLOCK": 0, "NO_OVERLAP": 0}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    n_gap = sum(1 for r in rows if r["verdict"] == "OK_SAMECLOCK" and r["max_e"] >= 500)

    print(f"文档 {doc_id}: 共验 {len(rows)} 集")
    print()
    hdr = f"{'episode_id':<32}{'cam':>6}{'joint':>7}{'max_e_ms':>10}{'mean_e_ms':>11}{'med_e_ms':>10}  verdict"
    print(hdr)
    print("-" * len(hdr))
    # 先排有问题的（非 OK），再 OK
    order = {"NO_OVERLAP": 0, "SUSPECT_CLOCK": 1, "DRIFT_CLOCK": 2, "OK_SAMECLOCK": 3}
    rows.sort(key=lambda r: (order.get(r["verdict"], 9), -r["max_e"]))
    for r in rows[:top]:
        print(f"{r['id']:<32}{r['n_cam']:>6}{r['n_joint']:>7}{r['max_e']:>10.2f}{r['mean_e']:>11.2f}{r['med_e']:>10.2f}  {r['verdict']}")
    if len(rows) > top:
        print(f"... 其余 {len(rows) - top} 集略（加 --top 调大）")

    print()
    print(f"判定分布(以 median_e 为准): {counts}")
    print(f"其中同源但 max_e>=500ms(空洞副产物)的集数: {n_gap}")
    n_bad = counts["SUSPECT_CLOCK"] + counts["NO_OVERLAP"]
    if n_bad == 0:
        print(f"结论: 全部同源(OK_SAMECLOCK) → cam/joint 同一时钟、同一物理过程，"
              f"大 max_e 均为相机空洞副产物（{n_gap} 集），非数据损坏。(b) 时间戳对齐后可用。")
    else:
        print(f"注意: {n_bad} 集出现 SUSPECT_CLOCK/NO_OVERLAP，需单独取证（可能时钟不同源或采集损坏）。")


if __name__ == "__main__":
    main()
