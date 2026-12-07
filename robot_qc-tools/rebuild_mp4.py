#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rebuild_mp4.py —— 仅重建 mp4，不重裁剪（幂等、安全）。

v2（2026-09-20 pazhou_1 实证修复）：
  ① 整 doc 枚举不再用 pathlib.glob —— gvfs 上不可靠，实测源 HDF5 明明 51 个
     却只看到 0 个 → 假报 OK=0 ERR=0。改用 gio list（SMB 后端，稳定）。
  ② 源根不再瞎猜/硬编码：优先从 documents/<doc>/episodes.json 的 _h5_root 取
     权威值，取不到才回退 SOURCE_ROOTS。canary 同样按 episodes.json 定位该 ep
     的真实源根（旧版硬编码 home_sampled，pazhou 根文档必失败）。
  ③ build_one 返回 "failed" 计为 ERR（旧版把 failed 字符串也打 [OK] 并计入 OK，
     假成功）。收尾打印失败清单。
  ④ canary 的 --ep 必须是 episode_id（robot_data_*）；传错会 [warn] 提醒。

用途：trim_hdf5_by_keyframes.py --apply 后，若 build_one 因 FUSE 写后读缓存陈旧
而 FAILED，用本脚本对 DOC 下所有 hdf5 重新生成 mp4。绝不会二次裁剪 HDF5
（build_one 只读 HDF5、写 mp4，不修改源）。

⚠️ 部署位置铁律：必须放 ~/robot_qc/robot_qc-tools/ 下（靠 HERE.parent/"multi_user_qc"
   解析 build_episodes，放 c4_out 之类子层 import 会失败）。

用法（服务器 SSH，cwd=~/robot_qc/robot_qc-tools）：
  conda deactivate 2>/dev/null
  # 单 ep canary（--ep 用 episode_id，形如 robot_data_20260916_172202）
  python3 rebuild_mp4.py --doc 20260916_26AF3B060004_pazhou_1 --ep robot_data_20260916_172202
  # 整 doc 批量
  python3 rebuild_mp4.py --doc 20260916_26AF3B060004_pazhou_1

安全机制：
  - 逐文件 try/except，单 ep 异常只跳过、不连坐整批；
  - 每次 build_one 前先 `gio cat` 暖一下 FUSE 读缓存，防再中陈旧视图；
  - 对「past end of allocation / 设备忙」类读缓存陈旧假失败做有限次重试。
"""
import os
import sys
import json
import argparse
import io
import contextlib
import multiprocessing as mp
import subprocess
import time
from pathlib import Path

import numpy as np  # noqa: F401  (确保与 build_episodes 同依赖环境，缺则早失败而非半路崩)

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))
import build_episodes  # noqa: E402

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data")
# 2026-10-12 fix: _h5_root 相对 embodiment_data，拼路径须补这一层
GVFS_DATA = GVFS / "embodiment_data"   # _h5_root（如 home_sampled）相对本层

SMB_BASE = "smb://data.local/data/embodiment_data"
DOCS = HERE / "documents" if (HERE / "documents").is_dir() else (HERE.parent / "documents")
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]

_GIO_TIMEOUT = 120


def gio_list(uri):
    """gio list 枚举目录（gvfs 上 pathlib 不可靠，统一走 gio）；失败返回 None。"""
    try:
        r = subprocess.run(["gio", "list", uri], capture_output=True,
                           text=True, timeout=_GIO_TIMEOUT)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return [x.strip() for x in r.stdout.splitlines() if x.strip()]


def ep_meta_map(DOC):
    """从 episodes.json 读 {episode_id: (_h5_root, _h5_rel)}；读不到返回 {}。

    ⚠️ _h5_rel 是【权威相对路径】：同时覆盖两种源布局
       嵌套 <doc>/hdf5/<ep>.hdf5 与 平铺 <doc>/<ep>.hdf5
       （2026-10-20 实证：20261019_pazhou_closedoor_darklight 是平铺，
        旧版硬拼 <doc>/hdf5/<ep>.hdf5 会全批 [ERR]）。"""
    epi = DOCS / DOC / "episodes.json"
    if not epi.exists():
        return {}
    try:
        d = json.loads(epi.read_text(encoding="utf-8"))
    except Exception:
        return {}
    eps = d["episodes"] if isinstance(d, dict) else d
    return {e.get("episode_id"): (e.get("_h5_root"), e.get("_h5_rel"))
            for e in eps if e.get("episode_id") and e.get("_h5_root")}


def ep_root_map(DOC):
    """从 episodes.json 读 {episode_id: _h5_root}；读不到返回 {}。"""
    return {k: v[0] for k, v in ep_meta_map(DOC).items()}


def warm_cache(h5: Path):
    """build_one 前先 gio cat 暖 FUSE 读缓存，避免命中陈旧分配表。"""
    try:
        subprocess.run(["gio", "cat", str(h5)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except Exception:
        pass


def rebuild_one(rel: str, root: Path, retries: int = 3):
    """返回 build_one 的结果字符串；异常上抛由调用方处理。

    对 build_one 的【读缓存陈旧假失败】(h5py "address of object past end of
    allocation" / gvfs FUSE 写后读缓存陈旧) 做有限次重试：每次重试前再 warm_cache
    一次清掉陈旧视图。build_one 只读 HDF5 写 mp4，重试安全、不修改源文件。"""
    # 2026-10-13 修复：原实现只在【except】里重试，但 build_one 自己吞掉异常并
    # return "failed"（build_episodes.py:450-453），**不抛异常** → 拿到字符串就 return，
    # 文档承诺的「3 次重试 + 每次 warm_cache」一次都没执行过。gvfs 抖动时整批一次性全灭，
    # 而日志看着像「重试过了还是失败」→ 误导排查方向。
    # 改为：判断【返回值】。_bad(res) 才是失败信号；可重试类再 sleep 重来。
    last = None
    last_res = None
    for attempt in range(retries):
        try:
            warm_cache(Path(f"{root}/{rel}"))
            last_res = build_episodes.build_one(rel, force=True, root_path=root)
            if not _bad(last_res):
                return last_res
            # 失败返回字符串 —— 也按可重试处理（gvfs 读缓存陈旧的典型表现）
            last = RuntimeError("build_one -> %s" % last_res)
        except Exception as e:
            last = e
            last_res = None
        msg = str(last).lower()
        retryable = ("past end of allocation" in msg or "忙" in msg
                     or "busy" in msg or "failed" in msg)
        if retryable and attempt < retries - 1:
            time.sleep(1.5 * (attempt + 1))
            continue
        if last_res is not None:
            return last_res        # 硬错：如实返回失败结果，交给调用方统计
        raise last


def _bad(res) -> bool:
    """build_one 返回 failed / SKIP 均视为失败（旧版把 failed 也算 [OK]，假成功）。"""
    s = str(res)
    return ("failed" in s.lower()) or s.startswith("SKIP")


# ── 2026-10-12 并行 mp4 重建（--workers） ──────────────────────────
# ffmpeg 是 subprocess → 多线程对子进程无意义，真正的提速必须多进程并发多个 ffmpeg。
# h5py 非线程安全，多线程同开 HDF5 会崩。故 multiprocessing。


def _worker_trim_mp4(task):
    """worker 端：重建一个 ep 的 mp4；stdout 全部收进缓冲区带回主进程。

    返回 (wid, rel, res, text)。异常转 res="failed"，绝不连坐整批。
    """
    wid, rel, root = task
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            res = rebuild_one(rel, root)
    except Exception as e:
        res = "failed"
        buf.write("[FAILED] %s: %s: %s（worker w%s 捕获，继续下个 ep）\n"
                  % (rel, type(e).__name__, e, wid))
    return wid, rel, res, buf.getvalue()


def _run_parallel(items, workers):
    """主进程调度：进程池并行重建 mp4，实时汇总进度。

    ⚠️ maxtasksperchild=6：每 worker 会拉起 ffmpeg 子进程，长跑句柄/内存累积
       明显（比裁剪更重），故回收更频繁。
    """
    workers = max(2, min(int(workers), 8))       # 硬上限 8
    tasks = [(i % workers, rel, root) for i, (rel, root) in enumerate(items)]
    total = len(tasks)
    print(f"[并行] 启动 {workers} 个 worker 进程，共 {total} 个 ep", flush=True)
    print("[并行] 提示：每 worker 会拉起 ffmpeg，workers 过高会 CPU 争抢；"
          "建议 <=4", flush=True)

    t0 = time.time()
    n_ok = n_err = 0
    errs = []
    done = 0
    with mp.Pool(processes=workers, maxtasksperchild=6) as pool:
        for wid, rel, res, text in pool.imap_unordered(_worker_trim_mp4, tasks,
                                                       chunksize=1):
            done += 1
            for ln in text.rstrip("\n").split("\n"):
                if ln.strip():
                    print("[w%s] %s" % (wid, ln), flush=True)
            name = Path(rel).name
            if _bad(res):
                errs.append(name)
                n_err += 1
            else:
                n_ok += 1
            if done % 10 == 0 or done == total:
                el = time.time() - t0
                rate = done / el if el > 0 else 0
                eta = (total - done) / rate if rate > 0 else 0
                print("[并行进度] %d/%d | OK=%d ERR=%d | %.2f ep/s | 已用 %.1f 分 | "
                      "ETA %.1f 分" % (done, total, n_ok, n_err, rate,
                                       el / 60, eta / 60), flush=True)

    print(f"[汇总] mp4 重建 OK={n_ok} ERR={n_err}"
          f"（{workers} 进程并行，用时 {(time.time() - t0) / 60:.1f} 分）")
    if errs:
        print("[失败清单] 稳定后重跑本脚本即幂等补建：")
        for x in errs:
            print("    - %s" % x)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True, help="doc_id")
    ap.add_argument("--ep", help="单 ep canary（episode_id，形如 robot_data_20260916_172202）")
    ap.add_argument("--workers", type=int, default=1,
                    help="并行进程数（默认1=串行；>1 用进程池，建议<=4）")
    args = ap.parse_args()
    DOC = args.doc
    rmap = ep_root_map(DOC)

    # ── canary：单 ep ─────────────────────────────────────────
    if args.ep:
        ep = args.ep
        if not ep.startswith("robot_data_"):
            print(f"[warn] --ep 应为 episode_id（形如 robot_data_20260916_172202），"
                  f"你传的是「{ep}」；仍按原样尝试，失败请换 episode_id。")
        root_name, rel = ep_meta_map(DOC).get(ep, (None, None))
        if root_name:
            root = GVFS_DATA / root_name
            print(f"[canary] 源根（取自 episodes.json _h5_root）= {root_name}")
        else:
            root = GVFS_DATA / "home_sampled"
            print(f"[canary] episodes.json 无 {ep} 的 _h5_root，回退 home_sampled")
        if not rel:
            # 无 _h5_rel（episodes.json 缺条目）→ 按两种布局择优：嵌套优先，平铺兜底
            rel = f"{DOC}/hdf5/{ep}.hdf5"
            if not (root / rel).exists() and (root / DOC / f"{ep}.hdf5").exists():
                rel = f"{DOC}/{ep}.hdf5"
                print(f"[canary] 平铺布局命中 → rel={rel}")
        print(f"[canary] {rel}  root={root}")
        try:
            res = rebuild_one(rel, root)
            print(f"[canary] build_one -> {res}")
            if _bad(res):
                print("[canary][FAIL] build_one 返回 failed —— 源不存在或读取失败，别批量。")
                sys.exit(1)
        except Exception as e:
            print(f"[canary][ERR] {type(e).__name__}: {e}")
            sys.exit(1)
        print("[canary] 通过。可去掉 --ep 跑整 doc 批量。")
        return

    # ── 整 doc：gio list 枚举（pathlib.glob 在 gvfs 上不可靠，实测漏光 51 个源）──
    roots = sorted({v for v in rmap.values() if v}) or list(SOURCE_ROOTS)
    print(f"[枚举] 源根（取自 episodes.json _h5_root）: {roots}")
    items, seen = [], set()   # (rel, root_Path)
    # ① 权威：episodes.json 的 _h5_rel（嵌套/平铺两种布局都自动正确）
    meta = ep_meta_map(DOC)
    for ep, (rn, rel) in meta.items():
        if rn in roots and rel and ep not in seen:
            items.append((rel, GVFS_DATA / rn))
            seen.add(ep)
    if items:
        print(f"  [权威] 由 episodes.json _h5_rel 定位 {len(items)} 个源")
    # ② 兜底枚举（episodes.json 缺条目时）：两种布局都扫，去重
    for r in roots:
        for sub in ("hdf5", None):
            uri = "%s/%s/%s%s" % (SMB_BASE, r, DOC, ("/" + sub) if sub else "")
            names = gio_list(uri)
            if names is None:
                continue
            hit = [n for n in names if n.endswith(".hdf5")]
            if hit:
                print(f"  {r}{'/' + sub if sub else '(平铺)'}: {len(hit)} 个 .hdf5")
            for n in hit:
                ep = n[:-5]
                if ep in seen:
                    continue
                items.append((f"{DOC}/hdf5/{n}" if sub else f"{DOC}/{n}",
                              GVFS_DATA / r))
                seen.add(ep)
    print(f"[枚举] 待处理源 HDF5 合计 = {len(items)}")
    if not items:
        print("[fail] 一个源 HDF5 都没枚举到 —— 检查 gvfs 挂载 / episodes.json 的 _h5_root")
        sys.exit(1)

    # 2026-10-12 并行：--workers > 1 走进程池；=1（默认）走下方原串行循环
    if args.workers > 1:
        _run_parallel(items, args.workers)
        return

    n_ok = n_err = 0
    errs = []
    for rel, root in items:
        name = Path(rel).name
        try:
            res = rebuild_one(rel, root)
            if _bad(res):
                print(f"[ERR] {name}: {res}")
                errs.append(name)
                n_err += 1
            else:
                print(f"[OK] {name}: {res}")
                n_ok += 1
        except Exception as e:
            print(f"[ERR] {name}: {type(e).__name__}: {e}")
            errs.append(name)
            n_err += 1
    print(f"[汇总] mp4 重建 OK={n_ok} ERR={n_err}")
    if errs:
        print("[失败清单] 稳定后重跑本脚本即幂等补建：")
        for x in errs:
            print("    - %s" % x)


if __name__ == "__main__":
    main()
