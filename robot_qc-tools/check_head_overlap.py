#!/usr/bin/env python3
"""检查一个 episode 的录制窗口是否与上一个 episode 重叠（帧串扰取证）。

背景（2026-09-22 大D 报告）：某 ep 视频帧0 无瓶子、帧13 出现瓶子，
怀疑上一回合的帧混进了本回合开头（明月此前疑似遇到过类似现象）。

代码取证结论（build_episodes.py 已核实，非猜）：
- mp4 帧 = HDF5 camera 帧严格 1:1（逐帧解码落 JPEG，头部不裁任何帧；
  唯一例外：解码失败帧会被跳过 → mp4 帧号相对 camera 帧号前移）。
- 所以「视频帧13 有瓶子」= 源 HDF5 的 camera[13] 本身就是瓶子，
  问题（若成立）在采集侧录制窗口，不在构建管线、也与 30fps 重导无关
  （BUILD_FPS 只改播放速度，不改帧内容与顺序）。

本脚本判据（全部绝对时间戳，读源 HDF5）：
  A. 本 ep camera 首帧绝对时间 vs 上一 ep camera 末帧绝对时间
     → 重叠(负 gap) = 上回合残帧混入实锤；gap>0 = 只是录制早启动（预卷）。
  B. 本 ep camera 首帧 vs 本 ep joint 首帧（同为绝对 ns）
     → cam 早于 joint Δ 秒 = 视频头部约 Δ*cam_rate 帧没有关节对应
       → 平台「视频帧号 k = 关节第 k 行」的按序号映射在头部错位。
  C. cam 帧数 vs joint 行数（平台按帧序号 1:1 映射，数目不等即整体错位）。
  D. 尾部对称检查：本 ep camera 末帧 vs joint 末帧。

用法（服务器 SSH，cwd 任意）：
    python3 check_head_overlap.py <episode_id> [--prev <prev_episode_id>]
    --prev 缺省时自动取源目录里按文件名排序的上一个 .hdf5。
"""
import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime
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


def fmt_ns(ns) -> str:
    try:
        return datetime.fromtimestamp(float(ns) / 1e9).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    except Exception:
        return "?"


def find_ep_meta(episode_id: str):
    """扫 documents/*/episodes.json 找 episode 条目（兼容 dict{episodes:[..]} 与 list 两种格式）。"""
    for ej in sorted(config.DOCUMENTS_DIR.glob("*/episodes.json")):
        try:
            data = json.loads(ej.read_text(encoding="utf-8"))
        except Exception:
            continue
        eps = data.get("episodes", []) if isinstance(data, dict) else data
        if not isinstance(eps, list):
            continue
        for ep in eps:
            if isinstance(ep, dict) and ep.get("episode_id") == episode_id:
                return ej.parent.name, ep
    return None, None


def resolve_source_h5(ep: dict) -> Path | None:
    rel = ep.get("_h5_rel")
    if not rel:
        return None
    for _, root in getattr(config, "DOC_SOURCE_ROOTS", []):
        cand = Path(root) / rel
        try:
            if cand.exists():
                return cand
        except Exception:
            continue
    return None


def sibling_prev_h5(this_h5: Path) -> Path | None:
    """源目录里按文件名排序的上一个 .hdf5（gvfs 上 pathlib.glob 不可靠，用 find）。"""
    try:
        r = subprocess.run(
            ["find", str(this_h5.parent), "-maxdepth", "1", "-name", "*.hdf5"],
            capture_output=True, text=True, timeout=60)
        files = sorted(x for x in r.stdout.splitlines() if x.strip())
    except Exception:
        return None
    try:
        i = files.index(str(this_h5))
    except ValueError:
        return None
    return Path(files[i - 1]) if i > 0 else None


def read_streams(h5_path: Path):
    """返回 (cam_ts 绝对ns数组|None, joint_ts 绝对ns数组|None, 错误|None)。"""
    import h5py
    try:
        with h5py.File(h5_path, "r") as h5:
            cam = h5.get("camera")
            cam_ts = None
            if isinstance(cam, h5py.Group) and isinstance(cam.get("timestamp_ns"), h5py.Dataset):
                cam_ts = np.asarray(cam["timestamp_ns"][:], dtype=np.int64)
            joint_ts = None
            if isinstance(h5.get("timestamp_ns"), h5py.Dataset):
                joint_ts = np.asarray(h5["timestamp_ns"][:], dtype=np.int64)
            return cam_ts, joint_ts, None
    except Exception as e:
        return None, None, e


def rate_of(ts: np.ndarray) -> float:
    if ts is None or len(ts) < 2:
        return 0.0
    span = float(ts[-1] - ts[0])
    return (len(ts) / span * 1e9) if span > 0 else 0.0


def report(tag: str, h5_path: Path | None):
    if h5_path is None:
        print(f"\n=== {tag}: 源 HDF5 未定位到 ===")
        return None
    cam, joint, err = read_streams(h5_path)
    if err:
        print(f"\n=== {tag}: 读 {h5_path.name} 失败: {err} ===")
        return None
    print(f"\n=== {tag}: {h5_path} ===")
    out = {}
    if cam is not None and len(cam) >= 1:
        print(f"  camera : 帧数={len(cam)}  首帧={fmt_ns(cam[0])}  末帧={fmt_ns(cam[-1])}"
              f"  等效{rate_of(cam):.2f}Hz")
        out["cam"] = cam
    else:
        print("  camera : 无 timestamp_ns 数据")
    if joint is not None and len(joint) >= 1:
        print(f"  joint  : 行数={len(joint)}  首帧={fmt_ns(joint[0])}  末帧={fmt_ns(joint[-1])}"
              f"  等效{rate_of(joint):.2f}Hz")
        out["joint"] = joint
    else:
        print("  joint  : 无 timestamp_ns 数据")
    return out


def main():
    args = [a for a in sys.argv[1:] if a != "--prev"]
    prev_arg = None
    if "--prev" in sys.argv:
        i = sys.argv.index("--prev")
        if i + 1 < len(sys.argv):
            prev_arg = sys.argv[i + 1]
    if not args:
        print(__doc__)
        sys.exit(2)
    ep_id = args[0].strip()

    doc, ep = find_ep_meta(ep_id)
    if ep is None:
        raise SystemExit(f"FAIL: documents/ 索引里找不到 episode_id={ep_id}")
    h5 = resolve_source_h5(ep)
    if h5 is None:
        raise SystemExit(f"FAIL: doc={doc} 的 _h5_rel={ep.get('_h5_rel')!r} 在 "
                         f"DOC_SOURCE_ROOTS 下都不存在（gvfs 挂了吗？）")
    print(f"doc_id: {doc}")

    cur = report("本回合", h5)

    # 上一回合
    prev_h5 = None
    if prev_arg:
        pdoc, pep = find_ep_meta(prev_arg)
        if pep is None:
            raise SystemExit(f"FAIL: --prev {prev_arg} 在 documents/ 索引里找不到")
        prev_h5 = resolve_source_h5(pep)
    else:
        prev_h5 = sibling_prev_h5(h5)
    prev = report("上一回合", prev_h5)

    # ---------- 判定 ----------
    print("\n=== 判定 ===")
    flags = []
    if cur and prev and "cam" in cur and "cam" in prev:
        gap_ns = int(cur["cam"][0]) - int(prev["cam"][-1])
        cam_rate = rate_of(cur["cam"])
        print(f"  A. 窗口间隔 = 本回合cam首帧 - 上回合cam末帧 = {gap_ns/1e9:+.3f}s"
              f"（≈{abs(gap_ns)/1e9*cam_rate:.1f} 相机帧）")
        if gap_ns < 0:
            flags.append(f"【实锤级嫌疑】本回合相机录制窗口与上一回合重叠 {abs(gap_ns)/1e9:.3f}s "
                         f"→ 本回合视频开头约 {abs(gap_ns)/1e9*cam_rate:.0f} 帧属上一回合残帧")
        elif gap_ns < 0.5e9:
            print("     → gap 很小：无重叠，但录制起点贴着上一回合结束，属「预卷/早启动」。")
    if cur and "cam" in cur and "joint" in cur:
        d_head = int(cur["joint"][0]) - int(cur["cam"][0])
        d_tail = int(cur["cam"][-1]) - int(cur["joint"][-1])
        cam_rate = rate_of(cur["cam"])
        print(f"  B. 头部: joint首帧 - cam首帧 = {d_head/1e9:+.3f}s"
              f"（cam 早 {d_head/1e9*cam_rate:.1f} 帧无关节对应）" if d_head > 0
              else f"  B. 头部: joint首帧 - cam首帧 = {d_head/1e9:+.3f}s")
        print(f"     尾部: cam末帧 - joint末帧 = {d_tail/1e9:+.3f}s")
        if d_head > 0.2e9:
            flags.append(f"【曲线头错位】本回合 joint 比 cam 晚开始 {d_head/1e9:.3f}s "
                         f"→ 视频开头约 {d_head/1e9*cam_rate:.0f} 帧没有关节对应，"
                         f"平台按帧序号 1:1 映射会整体前移错位")
        n_cam = len(cur["cam"]); n_joint = len(cur["joint"])
        print(f"  C. cam帧数={n_cam}  joint行数={n_joint}  差={n_cam-n_joint}")
        if n_cam != n_joint:
            flags.append(f"【数目不等】cam={n_cam} vs joint={n_joint}（差 {n_cam-n_joint}）"
                         f"→ 平台按帧序号 1:1 映射不成立，曲线-视频存在系统性错位")
    if not flags:
        print("  [OK] 未发现窗口重叠/头尾错位证据（残帧嫌疑排除，画面差异另找原因）")
        sys.exit(0)
    print("  [异常] 发现以下问题：")
    for f in flags:
        print(f"    - {f}")
    sys.exit(1)


if __name__ == "__main__":
    main()
