#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频后台编码 worker（根治「导入后必跑 build_episodes --all」的治标做法）。

独立于 gunicorn 的常驻进程：/api/video 命中未预处理 episode 时只入队，
本进程原子 claim 单任务 → 调 build_episodes.build_one 编码 → 回写状态到
video_encode_tasks。单进程串行 claim 即天然单并发（ffmpeg 打满实验室 CPU
的历史不再重演）。崩溃残留的 running 任务由 reset_stale_video_encodes 重放。

启动：由 watchdog.sh 或 run.sh 拉起（崩溃 5s 自愈）。也可手动：
    python3 video_encode_worker.py
自身带 flock 单例守卫：两个启动器同时拉起也只跑一个实例（避免双并发打满 CPU）。
"""
import os
import sys
import time
import traceback
import fcntl
import sqlite3
from pathlib import Path

# 允许脚本在 multi_user_qc 目录直接 import 同目录模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db
import config
import build_episodes as be


def _resolve_rel(doc_id, episode_id):
    """从 episodes.json 反查 episode 的 _h5_rel（源 HDF5 相对路径）。"""
    try:
        from app import load_doc_episodes
        eps = load_doc_episodes(doc_id)
    except Exception as e:  # noqa: BLE001
        print(f"[worker] load_doc_episodes 失败 doc={doc_id}: {e}", file=sys.stderr)
        return None
    ep = next((x for x in eps if x.get("episode_id") == episode_id), None)
    if not ep:
        return None
    return ep.get("_h5_rel")


def _source_roots():
    roots = getattr(config, "DOC_SOURCE_ROOTS", None)
    if roots:
        return roots
    return [("origin", config.SMB_ORIGIN)]


def process_one(job):
    tid = job["id"]
    doc_id = job["doc_id"]
    episode_id = job["episode_id"]
    rel = _resolve_rel(doc_id, episode_id)
    if not rel:
        db.finish_video_encode(
            tid, False,
            f"episode 未在 episodes.json 找到: {doc_id}/{episode_id}")
        return
    ok = False
    last_err = ""
    for _name, root in _source_roots():
        try:
            r = be.build_one(rel_path=rel, force=False, joint_only=False, root_path=root)
        except Exception as e:  # noqa: BLE001
            last_err = f"{_name}: {e}"
            print(f"[worker] build_one 异常 {rel} ({_name}): {e}", file=sys.stderr)
            continue
        if r in ("ok", "skipped"):
            ok = True
            last_err = ""
            break
        last_err = f"{_name}: {r}"
    if ok:
        # 写即预热：编码完立即把 merged.mp4 拷到本地 video_cache，
        # 用户首次看即命中本地、零首屏 SMB。LRU 上限(VIDEO_CACHE_MAX_GB)防撑爆 51G 根盘。
        try:
            import video_cache
            ep_dir = config.EPISODES_ROOT / Path(rel).parent / Path(rel).stem
            src = ep_dir / "CameraVideoMerged.mp4"
            video_cache.ensure_cached(src, config.BASE_DIR)
            print(f"[worker] 写即预热缓存 {episode_id}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"[worker] 写即预热失败(忽略) {episode_id}: {e}", file=sys.stderr)
    db.finish_video_encode(tid, ok, "" if ok else f"所有源根编码失败: {last_err}")


def main():
    # 单例守卫：防止 run.sh 与 watchdog.sh 同时拉起导致双 worker（双并发打满 CPU）
    lock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             ".video_worker.lock")
    lock_fd = open(lock_path, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[worker] 已有实例运行，本进程退出（单例守卫）",
              file=sys.stderr)
        sys.exit(0)
    # 并发度：默认 1（保持原 CPU 安全行为）；设 VIDEO_ENCODE_WORKERS=2~3 可加速而不打满
    from concurrent.futures import ThreadPoolExecutor
    N = max(1, int(os.environ.get("VIDEO_ENCODE_WORKERS", "1")))
    executor = ThreadPoolExecutor(max_workers=N)
    print(f"[worker] 视频编码 worker 启动（并发={N}）", file=sys.stderr)
    while True:
        try:
            db.reset_stale_video_encodes()
            jobs = db.claim_pending_video_encodes(limit=N)
            if not jobs:
                time.sleep(5)
                continue
            for job in jobs:
                print(f"[worker] 编码中 {job['doc_id']}/{job['episode_id']} (task {job['id']})",
                      file=sys.stderr)
            # 并发处理本批（build_one 内部 ffmpeg 子进程释放 GIL，线程可重叠 I/O 与编码）
            futures = [executor.submit(process_one, job) for job in jobs]
            for f in futures:
                try:
                    f.result()  # 等本批完成再 claim 下一批，避免任务无限堆积
                except Exception:  # noqa: BLE001
                    pass  # process_one 内部已记日志，这里不阻断主循环
            time.sleep(0.2)
        except sqlite3.OperationalError as e:
            # 写锁竞争（其它连接持锁 > busy_timeout）：短退避后重试；
            # 当前为每轮 get_conn() 新建连接，无需手动重置。
            print(f"[worker] 写锁竞争，退避后重试: {e}", file=sys.stderr)
            time.sleep(2)
        except Exception as e:  # noqa: BLE001
            print(f"[worker] 主循环异常: {e}\n{traceback.format_exc()}", file=sys.stderr)
            time.sleep(5)


if __name__ == "__main__":
    main()
