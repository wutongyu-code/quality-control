#!/usr/bin/env python3
"""把某个 episode 的相机/关节时间戳「原始值」摊开看，判定空洞到底是
「相机真停录」还是「相机时间戳本身有脏数据」。

核心对照：
  - camera_timestamp.txt = 【相对】纳秒（首帧归零）
  - joint_timestamp.txt  = 【绝对】Unix 纳秒（可转成本地时间）
如果「相机跨度」远大于「关节跨度」（比如相机说 1845s、关节只有 35s），
那不可能是相机真停录 30 分钟而机器人只动了 35 秒 → 时间戳脏数据，
改编码只是掩盖，得先修数据源。

用法（服务器 SSH，cwd 任意）：
    python3 dump_camera_ts.py <episode_id> [--head 12]

依赖：与 check_episode_jumps.py 同目录（复用 find_product_dir / load_ts / config）。
"""
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_episode_jumps import find_product_dir, load_ts  # noqa: E402

GAP_FACTOR = 2.5


def fmt_ns(ns: int) -> str:
    """绝对 Unix 纳秒 → 本地时间字符串。"""
    try:
        return datetime.fromtimestamp(ns / 1e9).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    except Exception:
        return "?"


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(2)
    ep = args[0]
    head_n = 12
    if "--head" in args:
        head_n = int(args[args.index("--head") + 1])

    pd = find_product_dir(ep)
    print(f"episode  : {ep}")
    print(f"产品目录 : {pd}")

    # ---------- camera（相对 ns）----------
    cam = load_ts(pd / "camera_timestamp.txt")
    if cam is None or len(cam) < 2:
        print("camera_timestamp.txt 缺失或不足 2 点")
        return
    n = len(cam)
    diffs = np.diff(cam)
    med = float(np.median(diffs))
    span_s = float(cam[-1] - cam[0]) / 1e9
    print("\n=== camera_timestamp.txt（相对 ns，首帧应为 0）===")
    print(f"  帧数={n}  跨度={span_s:.3f}s  中位间隔={med / 1e6:.2f}ms"
          f" → 标称 {1e9 / med:.2f} Hz")
    print(f"  首值={cam[0]}  尾值={cam[-1]}")
    print(f"  单调不减: {'是' if bool((diffs >= 0).all()) else '否 ← 有乱序！'}"
          f"  负间隔数={int((diffs < 0).sum())}  零间隔数={int((diffs == 0).sum())}")

    print(f"  前 {min(head_n, n)} 个原始值(ns):")
    for i in range(min(head_n, n)):
        dt = "" if i == 0 else f"   Δ={diffs[i - 1] / 1e6:.2f}ms"
        print(f"    [{i:>5}] {cam[i]:>20}{dt}")
    print("  后 5 个原始值(ns):")
    for i in range(max(0, n - 5), n):
        dt = "" if i == 0 else f"   Δ={diffs[i - 1] / 1e6:.2f}ms"
        print(f"    [{i:>5}] {cam[i]:>20}{dt}")

    idx = np.where(diffs > GAP_FACTOR * med)[0] if med > 0 else np.array([], dtype=int)
    print(f"\n  空洞（间隔 > {GAP_FACTOR}x 中位）共 {len(idx)} 处，最大的 5 处：")
    if len(idx) == 0:
        print("    无")
    for i in sorted(idx, key=lambda k: -diffs[k])[:5]:
        print(f"    帧 {i} → {i + 1}: Δ={diffs[i] / 1e9:.3f}s"
              f"  (t={cam[i] / 1e9:.3f}s → {cam[i + 1] / 1e9:.3f}s)")

    # ---------- joint（绝对 ns）----------
    jt = load_ts(pd / "joint_timestamp.txt")
    print("\n=== joint_timestamp.txt（绝对 Unix ns）===")
    if jt is None or len(jt) < 2:
        print("  缺失或不足 2 点 → 无法与相机对照")
        return
    jspan = float(jt[-1] - jt[0]) / 1e9
    print(f"  帧数={len(jt)}  跨度={jspan:.3f}s  等效 {len(jt) / jspan:.2f} Hz"
          if jspan > 0 else f"  帧数={len(jt)}  跨度=0")
    print(f"  起点={fmt_ns(int(jt[0]))}   终点={fmt_ns(int(jt[-1]))}")

    # ---------- 交叉判定 ----------
    print("\n=== 交叉判定 ===")
    if jspan > 0:
        ratio = span_s / jspan
        print(f"  相机跨度 / 关节跨度 = {span_s:.3f} / {jspan:.3f} = {ratio:.2f}x")
        if ratio > 1.5:
            print(f"  ⚠ 相机时间戳宣称录了 {span_s:.1f}s，但机器人关节只动了 {jspan:.1f}s。"
                  f"\n    若真停录 {span_s - jspan:.1f}s，机器人不可能同步只录 {jspan:.1f}s。"
                  f"\n    → 高度怀疑【相机时间戳有脏数据/多段拼接/跨 episode 串数据】，"
                  f"不是单纯掉帧。")
        elif ratio < 0.67:
            print(f"  ⚠ 相机跨度明显短于关节跨度（{ratio:.2f}x）→ 相机晚启动 / 早停。")
        else:
            print("  两者跨度量级一致（0.67~1.5x）→ 时间戳没串，空洞更可能是真实掉帧/停录。")


if __name__ == "__main__":
    main()
