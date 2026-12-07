#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频本地缓存共享模块（app.py 与 video_encode_worker.py 共用）。

根治多人并发看大视频卡顿：把 gvfs/SMB 上的 merged.mp4 首次访问时拷贝到服务器
本地盘（config.BASE_DIR/video_cache），之后从本地读，SMB 仅首次复制走一次。
- app.py `_send_range`：用户访问时按需缓存（阻塞 SMB 操作由调用方卸载到 gevent 线程池）。
- video_encode_worker：编码完成后「写即预热」，产品一生成就本地命中，用户零首屏 SMB。
- 带 LRU 淘汰上限（VIDEO_CACHE_MAX_GB，默认 30）：防本地盘（根盘仅 51G 可用）被缓存撑爆。
- T2 并发限流（2026-09-04）：`_acquire_copy_slot` 用 flock 槽文件做跨进程信号量，
  限制同时进行的 SMB 拷贝数（VIDEO_CACHE_COPY_SLOTS，默认 4），防 16 worker 冷缓存
  雷群同时打单挂载导致全慢。

缓存 key = sha1(gvfs merged.mp4 绝对路径)，app.py 与 worker 用同一算法保证 key 一致、
写即预热的文件能被用户请求直接命中。

并发安全性（2026-09-04 修复视频跳帧）：
- A 命中续命：缓存命中且 mtime 不旧于源时，os.utime 刷新 mtime 后直接返回、不跑淘汰；
  “正在看”的文件 mtime 恒最新，LRU 永不淘汰正在流式播放的视频。
- B 原子复制：复制到唯一临时文件后 os.replace 原子替换最终路径；reader 永远看到完整
  文件，同视频并发复制（各自临时名）互不覆盖、无半截损坏。
- C 双保险：流式播放期对缓存文件加 fcntl LOCK_SH；淘汰删前试 LOCK_EX|LOCK_NB，
  拿不到锁（正被读）即跳过，跨进程（多 gunicorn worker）防止淘汰与流式读撞车。
"""
import os
import hashlib
import shutil
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows 本地仿真环境无 fcntl，跳过锁逻辑
    fcntl = None


def _cache_root(base_dir):
    """缓存根目录：优先 VIDEO_CACHE_DIR 环境变量（③ 可迁数据盘），否则 BASE_DIR/video_cache。"""
    env_dir = os.environ.get("VIDEO_CACHE_DIR")
    return Path(env_dir) if env_dir else Path(base_dir) / "video_cache"


def cache_file_for(src_path, base_dir):
    cache_root = _cache_root(base_dir)
    cache_root.mkdir(parents=True, exist_ok=True)
    # nosemgrep
    key = hashlib.sha1(str(src_path).encode("utf-8")).hexdigest()
    return cache_root / (key + ".mp4")


def _max_gb():
    try:
        return float(os.environ.get("VIDEO_CACHE_MAX_GB", "30"))
    except (ValueError, TypeError):
        return 30.0


def _evict_if_needed(base_dir):
    """LRU 淘汰最旧 mtime 的冷文件；正被流式读（LOCK_SH 持有）的文件跳过，防删正在看的视频。"""
    max_gb = _max_gb()
    if not max_gb or max_gb <= 0:
        return
    cache_root = _cache_root(base_dir)
    if not cache_root.exists():
        return
    max_bytes = int(max_gb * 1024 ** 3)
    files = [f for f in cache_root.glob("*.mp4") if f.is_file()]
    if not files:
        return
    total = sum(f.stat().st_size for f in files)
    while total > max_bytes and files:
        oldest = min(files, key=lambda f: f.stat().st_mtime)
        # C：正被读则跳过（跨进程 fcntl 锁），避免删正在流式播放的视频
        if fcntl is not None:
            try:
                fd = os.open(str(oldest), os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            except OSError:
                # 拿不到排他锁 = 有读者持有 LOCK_SH → 跳过该文件，保留
                files.remove(oldest)
                continue
        try:
            total -= oldest.stat().st_size
            oldest.unlink()
        except OSError:
            pass
        files.remove(oldest)


def _acquire_copy_slot(base_dir):
    """跨进程信号量：限制并发 SMB 拷贝数（T2，防冷缓存雷群打爆单挂载）。

    用 N 个 flock 槽文件实现（与项目既有 fcntl 风格一致，无第三方依赖）：
    先非阻塞抢任一空闲槽；全满则阻塞等 slot_0，把超额请求串行化。
    fcntl 不可用（Windows 本地仿真）时返回 None，调用方跳过限流。
    """
    if fcntl is None:
        return None
    cache_root = _cache_root(base_dir)
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    try:
        n_slots = max(1, int(os.environ.get("VIDEO_CACHE_COPY_SLOTS", "4")))
    except (ValueError, TypeError):
        n_slots = 4
    # 1) 非阻塞抢占任一空闲槽
    for i in range(n_slots):
        try:
            fd = os.open(str(cache_root / (".copy_slot_%d" % i)), os.O_CREAT | os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            os.close(fd)
    # 2) 全满：阻塞等 slot_0（超额请求串行化，最多 n_slots 个真正并发）
    try:
        fd = os.open(str(cache_root / ".copy_slot_0"), os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except OSError:
        return None


def _release_copy_slot(fd):
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def ensure_cached(src_path, base_dir):
    """确保 src(gvfs merged.mp4) 已缓存到本地；缺失/源更新则复制（原子）；命中即续命。

    返回本地缓存文件路径(Path)，或 None（源不可达/复制失败）。
    含阻塞 SMB stat/copy：gunicorn worker 调用方应包进 hub.threadpool；后台 worker 可直接调。
    """
    src = Path(src_path)
    try:
        if not src.exists() or src.stat().st_size == 0:
            return None
    except OSError:
        return None
    cache_file = cache_file_for(src, base_dir)
    # A：命中且未过期 → 续命（刷新 mtime）后直接返回，不再跑淘汰
    if cache_file.exists():
        try:
            if cache_file.stat().st_mtime >= src.stat().st_mtime:
                try:
                    os.utime(str(cache_file))  # 正在看 = 最新 → LRU 永不淘汰
                except OSError:
                    pass
                return cache_file
        except OSError:
            pass
    # B：原子复制（唯一临时文件 + os.replace），杜绝半截损坏 / 并发互覆盖
    # T2：跨进程信号量限制并发 SMB 拷贝数，防冷缓存雷群打爆单挂载（16 worker 同时
    #     拷不同视频 → 单 SMB 会话争用反而全慢）。超额请求在 slot_0 上阻塞串行化。
    slot = _acquire_copy_slot(base_dir)
    try:
        tmp = cache_file.with_name(".%s.%s.tmp" % (cache_file.stem, uuid.uuid4().hex))
        try:
            shutil.copyfile(str(src), str(tmp))
            os.replace(str(tmp), str(cache_file))  # 原子：reader 永远见完整文件
            try:
                os.utime(str(cache_file))
            except OSError:
                pass
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return None
    finally:
        _release_copy_slot(slot)
    _evict_if_needed(base_dir)  # 仅冷文件会被删
    return cache_file
