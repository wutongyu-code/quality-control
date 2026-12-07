#!/usr/bin/env python3
"""扫描 episode 的相机时间戳「空洞」，定位为什么相机没录满标称帧率。

背景：方案A 编码 fps = 帧数 / cam_dur（相机真实有效帧率）。若相机采集期有
空洞/掉帧，有效帧率会明显低于标称（如标称 30Hz、实际 16.88Hz），视频就会
「看起来慢」。本脚本把空洞的位置、时长、各丢了多少帧算出来。

用法（服务器 SSH，cwd 任意）：
    python3 check_camera_gaps.py <episode_id>
    python3 check_camera_gaps.py --doc <doc_id> [--top 10]

依赖：与 check_episode_jumps.py 同目录（复用其 find_product_dir / load_ts / config）。
"""
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_episode_jumps import config, find_product_dir, load_ts  # noqa: E402

GAP_FACTOR = 2.5  # 帧间隔 > 中位 x 2.5 → 视为「空洞」


def analyze(episode_id: str, top: int = 10, quiet: bool = False):
    pd = find_product_dir(episode_id)
    cam = load_ts(pd / "camera_timestamp.txt")
    if cam is None or len(cam) < 2:
        return {"episode": episode_id, "err": f"无 camera_timestamp.txt 或不足 2 点（{pd}）"}

    n = len(cam)
    dur_s = float(cam[-1] - cam[0]) / 1e9
    diffs = np.diff(cam) / 1e9                      # 相邻帧间隔（秒）
    med = float(np.median(diffs)) if diffs.size else 0.0
    nominal_hz = (1.0 / med) if med > 0 else 0.0     # 由中位间隔反推的「标称/健康」帧率
    eff_hz = (n / dur_s) if dur_s > 0 else 0.0       # 相机真实有效帧率 = 视频 fps
    expected = int(round(dur_s / med)) + 1 if med > 0 else n
    missing = max(0, expected - n)

    idx = np.where(diffs > GAP_FACTOR * med)[0] if med > 0 else np.array([], dtype=int)
    holes = []
    for i in idx:
        g = float(diffs[i])
        lost = (int(round(g / med)) - 1) if med > 0 else 0
        holes.append({"after_frame": int(i) + 1, "gap_s": g, "lost": max(0, lost)})
    holes.sort(key=lambda h: -h["gap_s"])

    # 最大空洞在整段里的相对位置（0%=开头，100%=结尾）——判定「启动卡顿」还是「收尾空转」
    big_pos_pct = (holes[0]["after_frame"] / n * 100) if holes else None
    # 剔除空洞后的「真实内容时长」：健康间隔之和 + 帧数x单帧时长
    if med > 0:
        healthy = diffs[diffs <= GAP_FACTOR * med]
        content_s = float(healthy.sum()) + med * (n - len(healthy) - 1)
    else:
        content_s = dur_s

    rec = {
        "episode": episode_id, "dir": str(pd), "n": n, "dur_s": dur_s, "med": med,
        "nominal_hz": nominal_hz, "eff_hz": eff_hz, "expected": expected,
        "missing": missing, "holes": holes[:top], "n_holes": len(holes),
        "lost_total": sum(h["lost"] for h in holes),
        "hole_time": sum(h["gap_s"] for h in holes),
        "big_pos_pct": big_pos_pct, "content_s": max(0.0, content_s),
    }
    if not quiet:
        _print(rec)
    return rec


def _print(r):
    if r.get("err"):
        print(f"{r['episode']}: {r['err']}")
        return
    print(f"episode    : {r['episode']}")
    print(f"产品目录   : {r['dir']}")
    print("--- 相机时间戳 ---")
    print(f"  帧数       : {r['n']}")
    print(f"  时间跨度   : {r['dur_s']:.3f}s")
    print(f"  中位帧间隔 : {r['med'] * 1000:.1f}ms  → 标称帧率 ≈ {r['nominal_hz']:.2f} Hz")
    print(f"  有效帧率   : {r['eff_hz']:.2f} Hz   ({r['n']} / {r['dur_s']:.3f}s)  ← 视频实际 fps")
    print(f"  按标称应有 : {r['expected']} 帧   → 等效丢失 {r['missing']} 帧")
    print(f"  内容时长   : {r['content_s']:.3f}s（剔除空洞后）  ← 若改按标称 {r['nominal_hz']:.2f}Hz 编码，"
          f"视频会是这个长度")
    print(f"--- 空洞（间隔 > {GAP_FACTOR}x 中位）---")
    if r["n_holes"] == 0:
        print("  无显著空洞（相机采得很均匀）")
    else:
        print(f"  {'#':>3}  {'空洞后帧':>9}  {'空洞时长':>10}  {'该处丢帧':>8}")
        for k, h in enumerate(r["holes"], 1):
            print(f"  {k:>3}  {h['after_frame']:>9}  {h['gap_s']:>9.3f}s  {h['lost']:>8}")
        pct = 100 * r["hole_time"] / r["dur_s"] if r["dur_s"] > 0 else 0
        print(f"  空洞 {r['n_holes']} 处；累计 {r['hole_time']:.3f}s（占 {pct:.1f}%）；"
              f"总计丢帧 ≈ {r['lost_total']}")
        if r["big_pos_pct"] is not None:
            where = ("开头" if r["big_pos_pct"] < 10 else
                     "结尾" if r["big_pos_pct"] > 90 else "中段")
            print(f"  最大空洞位置: 第 {r['big_pos_pct']:.1f}% 处（{where}）")


def scan_doc(doc_id: str, top: int = 10):
    ej = config.DOCUMENTS_DIR / doc_id / "episodes.json"
    if not ej.exists():
        print(f"找不到索引: {ej}")
        return
    data = json.loads(ej.read_text(encoding="utf-8"))
    eps = data.get("episodes", []) if isinstance(data, dict) else []
    print(f"扫描 {doc_id}：{len(eps)} 个 episode（逐个读 gvfs 的 camera_timestamp.txt，可能较慢）\n")
    rows = []
    for ep in eps:
        if not isinstance(ep, dict) or not ep.get("episode_id"):
            continue
        try:
            rows.append(analyze(ep["episode_id"], top=3, quiet=True))
        except Exception as e:
            rows.append({"episode": ep["episode_id"], "err": str(e)})

    bad = [r for r in rows if not r.get("err") and r.get("missing", 0) > 0]
    bad.sort(key=lambda r: -r["missing"])
    print(f"{'episode':<38}{'帧':>6}{'跨度s':>9}{'标称Hz':>9}{'有效Hz':>9}{'内容s':>9}"
          f"{'丢帧':>7}{'空洞':>6}{'空洞位%':>8}")
    for r in bad[:top]:
        pos = f"{r['big_pos_pct']:.1f}" if r.get("big_pos_pct") is not None else "-"
        print(f"{r['episode']:<38}{r['n']:>6}{r['dur_s']:>9.2f}{r['nominal_hz']:>9.2f}"
              f"{r['eff_hz']:>9.2f}{r['content_s']:>9.2f}{r['missing']:>7}{r['n_holes']:>6}{pos:>8}")
    print(f"\n有空洞的 episode: {len(bad)} / {len(rows)}（按丢帧降序，显示前 {top}）")

    # 空洞位置分布：开头(<10%) / 中段 / 结尾(>90%) —— 判定是启动卡顿还是收尾空转
    pos_list = [r["big_pos_pct"] for r in bad if r.get("big_pos_pct") is not None]
    if pos_list:
        head = sum(1 for p in pos_list if p < 10)
        tail = sum(1 for p in pos_list if p > 90)
        mid = len(pos_list) - head - tail
        over = sum(1 for r in bad if r["content_s"] and r["dur_s"] / r["content_s"] > 1.5)
        print(f"最大空洞位置分布: 开头 {head} / 中段 {mid} / 结尾 {tail}"
              f"（共 {len(pos_list)} 个有空洞的 ep）")
        print(f"跨度 > 内容时长 1.5 倍（即被慢放 >50%）: {over} 个")

    errs = [r for r in rows if r.get("err")]
    if errs:
        print(f"读取失败 {len(errs)} 个（未 build 或索引问题），例如: {errs[0]['err'][:80]}")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(2)
    top = int(args[args.index("--top") + 1]) if "--top" in args else 10
    if args[0] == "--doc":
        if len(args) < 2:
            print("用法: check_camera_gaps.py --doc <doc_id> [--top 10]")
            sys.exit(2)
        scan_doc(args[1], top)
    else:
        analyze(args[0], top=top)


if __name__ == "__main__":
    main()
