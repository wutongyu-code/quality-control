#!/usr/bin/env python3
"""qc_cleanup.py — 不合格 HDF5 管理核心（列表 / 删除 / 还原）。

方案 B（先标后清，解耦 + 可审计）的增强版：
  · 供 Web 管理页面（cleanup.html）调用：列表展示、选择性删除、还原
  · 供 CLI（cleanup_bad_hdf5.py）调用：批量 dry-run / 执行

数据流：
  outcome/<doc>/不合格/<ep>.json  →  定位 origin/<doc>/**/<ep>.hdf5
                                   →  可选删除 + 同步删 episodes/<doc>/.../<ep>/

自定义回收站（不依赖 gio trash，还原可控）：
  · HDF5 → SMB_ORIGIN/.qc_trash/hdf5/<ISO>_<doc>_<ep>.hdf5
  · 视频目录 → EPISODES_ROOT/.qc_trash/<ISO>_<doc>_<ep>/
  · manifest.json 记录每条操作（原路径 ↔ 回收站路径 + 时间戳 + 状态）
"""

import json
import re
import shutil
import subprocess
import sys
import time
import fcntl
from datetime import datetime, timezone
from pathlib import Path

import config

# ── 常量 ──────────────────────────────────────────────────────────────────

_HDF5_EXTS = (".hdf5", ".HDF5", ".h5", ".H5")

# 每文档只扫一次 HDF5 建索引，避免 SMB/gvfs 上每个 fail 都全树 rglob
# 值结构：{root: {"index": {...}, "ts": float}}；ts 用 time.monotonic()，过期则重建
_doc_index_cache = {}

# scan_failed() 结果缓存（避免每次列表请求都读 428 个 NAS JSON 文件）
_scan_cache = None          # [(doc_id, episode_id, json_path), ...] | None
_scan_cache_time = 0        # time.monotonic() 上次扫描时间
_SCAN_CACHE_TTL = 300       # 缓存有效期 5 分钟（删除/还原操作会主动清缓存）
_SCAN_CACHE_FILE = None     # lazy: Path("/tmp/qc_failed_cache.json") — 磁盘持久化
_DOC_INDEX_TTL = 300        # 文档索引缓存有效期（删除/还原后由 invalidate_doc_index_cache 主动清）

# 回收站根目录
_TRASH_HDF5_DIR = None       # lazy: Path(config.SMB_ORIGIN) / ".qc_trash" / "hdf5"
_TRASH_EP_DIR = None         # lazy: EPISODES_ROOT / ".qc_trash"
_MANIFEST_PATH = None        # lazy: _TRASH_HDF5_DIR.parent / "manifest.json"


def _trash_hdf5_dir():
    global _TRASH_HDF5_DIR
    if _TRASH_HDF5_DIR is None:
        _TRASH_HDF5_DIR = Path(config.SMB_ORIGIN) / ".qc_trash" / "hdf5"
        _TRASH_HDF5_DIR.mkdir(parents=True, exist_ok=True)
    return _TRASH_HDF5_DIR


def _trash_ep_dir():
    global _TRASH_EP_DIR
    if _TRASH_EP_DIR is None:
        root = config.EPISODES_ROOT
        _TRASH_EP_DIR = root / ".qc_trash"
        _TRASH_EP_DIR.mkdir(parents=True, exist_ok=True)
    return _TRASH_EP_DIR


def _manifest_path():
    global _MANIFEST_PATH
    if _MANIFEST_PATH is None:
        _MANIFEST_PATH = _trash_hdf5_dir().parent / "manifest.json"
    return _MANIFEST_PATH


# ── 基础定位函数（与旧版一致） ────────────────────────────────────────────


def _get_cache_file():
    """返回磁盘缓存文件路径（/tmp/qc_failed_cache.json，本地磁盘非 NAS）。"""
    global _SCAN_CACHE_FILE
    if _SCAN_CACHE_FILE is None:
        _SCAN_CACHE_FILE = Path("/tmp/qc_failed_cache.json")
    return _SCAN_CACHE_FILE


def scan_failed(force=False):
    """扫描所有 不合格 JSON，返回 [(doc_id, episode_id, json_path), ...]。

    三级缓存（从快到慢）：
      1. 进程内存缓存（TTL=_SCAN_CACHE_TTL 秒）
      2. 磁盘文件缓存（/tmp/qc_failed_cache.json，本地磁盘，gunicorn 重启后仍有效）
      3. NAS 扫描（读取 outcome 下 428 个 JSON，~1 分钟，仅首次部署或 force=True）

    force=True 强制重新扫描（删除/还原操作后调用），同时清除内存和磁盘缓存。
    """
    global _scan_cache, _scan_cache_time
    now = time.monotonic()

    # L1: 内存缓存（最快）
    if not force and _scan_cache is not None and (now - _scan_cache_time) < _SCAN_CACHE_TTL:
        return _scan_cache

    # L2: 磁盘文件缓存（本地 /tmp，不受 NAS 延迟影响）
    cache_file = _get_cache_file()
    if not force and cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            ts = data.get("t")
            # L2 也加 TTL 检查：存的 t 是 time.monotonic()，与 now 同基准。
            # 0 <= (now - ts) 防御系统重启后 monotonic 归零导致 now-ts 为负，
            # 此时落入 L3 重新扫描（并在下方覆盖写回新缓存），保证数据安全。
            if ts is not None and 0 <= (now - ts) < _SCAN_CACHE_TTL:
                # 磁盘缓存格式：{"t": float, "items": [[doc, ep, note?, json_path_str], ...]}
                # 兼容旧缓存（3 元组无 note）和新缓存（4 元组有 note）
                cached_items = []
                for it in data.get("items", []):
                    if len(it) >= 4:
                        cached_items.append((it[0], it[1], it[2], Path(it[3])))
                    else:
                        cached_items.append((it[0], it[1], "", Path(it[2])))
                _scan_cache = cached_items
                _scan_cache_time = now
                return cached_items
            # 否则（无 t 或已过期）落入 L3 重新扫描
        except Exception:
            pass  # 文件损坏则降级到 NAS 扫描

    # L3: NAS 扫描（慢，但只执行一次）
    base = Path(config.SMB_QUALITY_CHECK) / "outcome"
    results = []
    if not base.exists():
        _scan_cache = results
        _scan_cache_time = now
        return results

    def _load_rec(jf):
        try:
            return json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            return None

    # 布局A：按文档分目录  outcome/<doc>/不合格/<ep>.json
    for doc_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        fail_dir = doc_dir / "不合格"
        if not fail_dir.is_dir():
            continue
        for jf in sorted(fail_dir.glob("*.json")):
            rec = _load_rec(jf)
            ep_id = (rec.get("episode_id") if rec else None) or jf.stem
            note = (rec.get("note") if rec else "") or ""
            results.append((doc_dir.name, ep_id, note, jf))

    # 布局B（兼容旧导出）：顶层 outcome/不合格/<ep>.json
    #   文件名不含文档信息，需从文件内 record.collection_id 取回真实 doc_id
    #   仅收「不合格」目录——「合格」记录不应出现在清理（待删除）列表中，避免误删
    legacy_dir = base / "不合格"
    if legacy_dir.is_dir():
        for jf in sorted(legacy_dir.glob("*.json")):
            rec = _load_rec(jf)
            if not rec:
                continue
            doc_id = rec.get("collection_id") or rec.get("doc_id") or "未知文档"
            ep_id = rec.get("episode_id") or jf.stem
            note = rec.get("note") or ""
            results.append((doc_id, ep_id, note, jf))

    # 写入内存 + 磁盘双缓存
    _scan_cache = results
    _scan_cache_time = now
    try:
        serializable = [[d, e, n, str(j)] for d, e, n, j in results]
        cache_file.write_text(
            json.dumps({"t": now, "items": serializable}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass  # 写入失败不影响结果

    return results


def invalidate_scan_cache():
    """清除 scan_failed 缓存（删除/还原操作后调用，下次 list 会重新扫 NAS）。"""
    global _scan_cache, _scan_cache_time
    _scan_cache = None
    _scan_cache_time = 0
    # 同时删磁盘缓存
    try:
        cf = _get_cache_file()
        if cf.exists():
            cf.unlink()
    except Exception:
        pass


def invalidate_doc_index_cache():
    """清除文档级 HDF5 索引缓存（删除/还原操作后调用）。

    否则 _doc_index_cache 永不失效，删后同 worker 再定位会返已被移动的旧路径，
    导致重复删除失败或还原定位错误。
    """
    global _doc_index_cache
    _doc_index_cache = {}


def _build_doc_index(root):
    """扫描一次 <root> 子树，建立 stem -> [paths] 索引。"""
    root = Path(root)
    if not root.exists():
        return {}
    idx = {}
    for ext in _HDF5_EXTS:
        for h5 in root.rglob(f"*{ext}"):
            idx.setdefault(h5.stem, []).append(h5)
    return idx


def _clean_episode_id(ep_id):
    """导出系统可能给 episode_id 追加 _eNNN 导出后缀（如 AF2A-11_..._e001），
    而真实 HDF5 文件名是去掉该后缀的 stem。定位前归一化。"""
    return re.sub(r"_e\d+$", "", ep_id) if ep_id else ep_id


def locate_hdf5(doc_id, episode_id):
    """在 config.DOC_SOURCE_ROOTS 登记的各源根下查找 <episode_id>.hdf5。

    文档可能来自 origin / home_sampled / pazhou 等任一源根，按 DOC_SOURCE_ROOTS
    顺序查找（前者优先）。episode_id 自动去除尾部 _eNNN 导出后缀以匹配真实 HDF5 文件名。
    """
    ep = _clean_episode_id(episode_id)
    roots = [Path(p) / doc_id for _, p in config.DOC_SOURCE_ROOTS]
    for root in roots:
        if not root.exists():
            continue
        # 1) 直接平铺路径（最常见，秒返）
        for ext in _HDF5_EXTS:
            cand = root / f"{ep}{ext}"
            if cand.exists():
                return cand
        # 2) 文档级索引（每文档只扫一次，按 root 缓存 + TTL）
        cache_key = str(root)
        now = time.monotonic()
        cached = _doc_index_cache.get(cache_key)
        if cached is None or (now - cached["ts"]) >= _DOC_INDEX_TTL:
            print(f"  [scan] 索引文档 {doc_id} 的 HDF5 ...",
                  file=sys.stderr, flush=True)
            idx = _build_doc_index(root)
            _doc_index_cache[cache_key] = {"index": idx, "ts": now}
        else:
            idx = cached["index"]
        hits = idx.get(ep, [])
        if hits:
            return hits[0]
    return None


def locate_episodes_dir(h5_path):
    """由 HDF5 绝对路径反推预处理视频目录。

    映射规则（与 app.py ep_dir_for 一致）：
      episodes/<doc>/<h5相对源根的父目录>/<h5 stem>/
    源根可能是 DOC_SOURCE_ROOTS 中登记的任意一个（origin / home_sampled / pazhou 等）。
    """
    h5 = Path(h5_path)
    for _, base in config.DOC_SOURCE_ROOTS:
        base = Path(base)
        try:
            rel = h5.relative_to(base)
        except ValueError:
            continue
        return (config.EPISODES_ROOT / rel.parent / h5.stem)
    return None


# ── manifest 管理 ─────────────────────────────────────────────────────────


def _load_manifest():
    """加载回收站清单。文件不存在或损坏时返回空列表。"""
    p = _manifest_path()
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


def _merge_manifest(disk, incoming):
    """以 (doc_id, episode_id) 为键合并两份 manifest，incoming 优先覆盖。

    用于并发安全：_save_manifest 写回前重新读取磁盘最新清单，
    再与内存中的 incoming 合并，避免两个并发删除请求各自基于旧清单
    写回导致后写者覆盖先写者（回收记录丢失、不可还原）。
    """
    merged = {}
    for e in disk:
        merged[(e.get("doc_id"), e.get("episode_id"))] = e
    for e in incoming:
        merged[(e.get("doc_id"), e.get("episode_id"))] = e
    return list(merged.values())


def _save_manifest(entries):
    """原子写清单（加进程锁 → reload 磁盘最新 → 合并 → 写临时文件再 rename）。

    进程间排他锁（fcntl.flock）跨 gunicorn 多 worker 生效，保证
    read-modify-write 串行，避免并发删除/还原互相覆盖 manifest 记录。
    """
    p = _manifest_path()
    lock_path = p.with_suffix(".lock")
    fd = open(lock_path, "w")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
        # 重新读取磁盘最新 manifest（可能已被并发请求写过），与 incoming 合并
        disk = []
        if p.exists():
            try:
                disk = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                disk = []
        merged = _merge_manifest(disk, entries)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(p)
    finally:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        finally:
            fd.close()


def _make_trash_name(prefix, doc_id, episode_id, ext=""):
    """生成回收站内唯一文件名：<ISO8601>_<doc>_<ep><ext>。"""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_doc = doc_id.replace("/", "_").replace("\\", "_")
    safe_ep = episode_id.replace("/", "_").replace("\\", "_")
    return f"{ts}_{safe_doc}_{safe_ep}{ext}"


# ── 核心操作：列表 / 删除 / 还原 ─────────────────────────────────────────


def list_bad(with_video_only=True, fast=False, locate=True):
    """返回不合格记录的结构化列表（供管理页面表格使用）。

    返回 [dict, ...]，每项：
      {
        "doc_id": str,
        "episode_id": str,
        "note": str,                 # 问题描述（来自 outcome JSON 的 note 字段）
        "hdf5": str | None,          # origin 中 HDF5 绝对路径（locate=False 时为 None）
        "episodes_dir": str | None,   # 视频目录绝对路径（locate=False 时为 None）
        "has_video": bool | None,     # True/False/None(fast模式下未检查)
        "status": str,                # "active" | "trashed" | "not_found"
        "trashed_at": str | None,     # ISO 时间戳（仅 trashed）
        "json_path": str,             # outcome JSON 路径（审计用）
      }

    参数：
      with_video_only  过滤掉 has_video=False 的条目（非 fast 模式）
      fast             跳过 has_video 的 SMB exists+iterdir 检查
      locate           False 时跳过 locate_hdf5（不扫 SMB origin），
                       hdf5/episodes_dir 全部为 None，status 统一 "active"。
                       列表端点用此模式实现秒级加载（421 条记录从 ~2000 次 SMB I/O 降到 0 次）。
    """
    fails = scan_failed()
    manifest = _load_manifest()
    # 构建已回收集合：(doc_id, episode_id) -> manifest entry
    trashed_map = {}
    for entry in manifest:
        key = (entry.get("doc_id"), entry.get("episode_id"))
        if not entry.get("restored"):
            trashed_map[key] = entry

    results = []
    for doc_id, ep_id, note, jf in fails:
        # 检查是否已在回收站
        t_entry = trashed_map.get((doc_id, ep_id))
        if t_entry:
            results.append({
                "doc_id": doc_id,
                "episode_id": ep_id,
                "note": note,
                "hdf5": t_entry.get("original_hdf5"),
                "episodes_dir": t_entry.get("original_episodes_dir"),
                "has_video": False,  # 已删的视频目录不存在了
                "status": "trashed",
                "trashed_at": t_entry.get("trashed_at"),
                "json_path": str(jf),
            })
            continue

        # locate=False：纯读 outcome JSON，零次 SMB I/O（列表端点专用）
        if not locate:
            results.append({
                "doc_id": doc_id,
                "episode_id": ep_id,
                "note": note,
                "hdf5": None,
                "episodes_dir": None,
                "has_video": None,
                "status": "active",   # 假定活跃，删除时再精确校验
                "trashed_at": None,
                "json_path": str(jf),
            })
            continue

        # 未回收：定位源文件和视频（SMB I/O 重灾区）
        h5 = locate_hdf5(doc_id, ep_id)
        ep_dir = locate_episodes_dir(h5) if h5 else None

        # fast 模式：跳过昂贵的 SMB exists+iterdir，标记为 None
        if fast:
            has_vid = None
        else:
            has_vid = bool(ep_dir and ep_dir.exists() and any(ep_dir.iterdir()))

        item = {
            "doc_id": doc_id,
            "episode_id": ep_id,
            "note": note,
            "hdf5": str(h5) if h5 else None,
            "episodes_dir": str(ep_dir) if ep_dir else None,
            "has_video": has_vid,
            "status": "active" if h5 else "not_found",
            "trashed_at": None,
            "json_path": str(jf),
        }
        # fast 模式不过滤，由前端决定；非 fast 模式才过滤无视频的
        if not fast and with_video_only and not has_vid:
            continue
        results.append(item)

    return results


def delete_items(episode_ids, also_episodes=True):
    """选择性删除指定 episode 的 HDF5 及视频。

    参数：
      episode_ids: [(doc_id, episode_id), ...] 要删除的条目列表
      also_episodes: 是否同步删除视频目录

    返回报告 dict：
      { "deleted": int, "deleted_dirs": int, "skipped": int,
        "errors": [str], "items": [{doc_id, episode_id, status, error?}, ...] }
    status ∈ {deleted, not_found, error}
    """
    manifest = _load_manifest()
    report = {"deleted": 0, "deleted_dirs": 0, "skipped": 0, "errors": [], "items": []}

    for doc_id, ep_id in episode_ids:
        item = {"doc_id": doc_id, "episode_id": ep_id}
        h5 = locate_hdf5(doc_id, ep_id)

        if not h5:
            item["status"] = "not_found"
            item["error"] = "origin 中找不到对应 HDF5"
            report["skipped"] += 1
            report["items"].append(item)
            continue

        # 移动 HDF5 到回收站
        ts_now = datetime.now(timezone.utc).isoformat()
        trash_name = _make_trash_name("", doc_id, ep_id, h5.suffix)
        trash_path = _trash_hdf5_dir() / trash_name
        try:
            shutil.move(str(h5), str(trash_path))
            item["status"] = "deleted"
            report["deleted"] += 1
        except Exception as e:
            item["status"] = "error"
            item["error"] = str(e)
            report["skipped"] += 1
            report["errors"].append(f"{doc_id}/{ep_id}: {e}")
            report["items"].append(item)
            continue

        # 移动视频目录到回收站
        # 注意：ep_trash_path 只生成一次，供 move 与 manifest 记录共用，
        # 避免两次 datetime.now() 跨秒导致 manifest 记录的路径与落盘名不一致 → 还原时静默跳过
        ep_dir_orig = locate_episodes_dir(h5) if also_episodes else None
        ep_status = None
        ep_trash_path = None
        if ep_dir_orig and ep_dir_orig.exists():
            ep_trash_name = _make_trash_name("", doc_id, ep_id)
            ep_trash_path = _trash_ep_dir() / ep_trash_name
            try:
                shutil.move(str(ep_dir_orig), str(ep_trash_path))
                ep_status = "deleted_dir"
                report["deleted_dirs"] += 1
            except Exception as e2:
                ep_status = "error"
                report["errors"].append(f"{doc_id}/{ep_id} 视频目录: {e2}")

        # 写入 manifest
        manifest.append({
            "doc_id": doc_id,
            "episode_id": ep_id,
            "original_hdf5": str(h5),
            "trashed_hdf5": str(trash_path),
            "original_episodes_dir": str(ep_dir_orig) if ep_dir_orig else None,
            "trashed_episodes_dir": str(ep_trash_path) if ep_trash_path else None,
            "trashed_at": ts_now,
            "restored": False,
            "ep_status": ep_status,
        })
        item["ep_status"] = ep_status
        report["items"].append(item)

    _save_manifest(manifest)
    invalidate_scan_cache()   # 数据变了，下次 list 重新扫描
    invalidate_doc_index_cache()  # 文档索引也失效，避免定位到已移动的旧路径
    return report


def restore_items(episode_ids):
    """从回收站还原指定 episode。

    返回报告 dict：
      { "restored": int, "restored_dirs": int, "skipped": int,
        "errors": [str], "items": [...] }
    """
    manifest = _load_manifest()
    report = {"restored": 0, "restored_dirs": 0, "skipped": 0, "errors": [], "items": []}

    for doc_id, ep_id in episode_ids:
        item = {"doc_id": doc_id, "episode_id": ep_id}

        # 在 manifest 中查找
        entry = None
        for e in manifest:
            if e.get("doc_id") == doc_id and e.get("episode_id") == ep_id:
                if not e.get("restored"):
                    entry = e
                    break

        if not entry:
            item["status"] = "not_found_in_trash"
            item["error"] = "回收站中找不到该记录（可能未删除过或已还原）"
            report["skipped"] += 1
            report["items"].append(item)
            continue

        # 还原 HDF5
        orig_h5 = Path(entry["original_hdf5"])
        trash_h5 = Path(entry["trashed_hdf5"])
        if trash_h5.exists():
            try:
                orig_h5.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(trash_h5), str(orig_h5))
                item["status"] = "restored"
                report["restored"] += 1
            except Exception as e:
                item["status"] = "error"
                item["error"] = str(e)
                report["errors"].append(f"{doc_id}/{ep_id} HDF5还原: {e}")
                report["items"].append(item)
                continue
        else:
            item["status"] = "error"
            item["error"] = f"回收站文件不存在: {trash_h5}"
            report["skipped"] += 1
            report["errors"].append(item["error"])
            report["items"].append(item)
            continue

        # 还原视频目录
        orig_ep = entry.get("original_episodes_dir")
        trash_ep = entry.get("trashed_episodes_dir")
        if orig_ep and trash_ep and Path(trash_ep).exists():
            try:
                Path(orig_ep).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(trash_ep, orig_ep)
                item["ep_status"] = "restored_dir"
                report["restored_dirs"] += 1
            except Exception as e2:
                item["ep_status"] = "error"
                report["errors"].append(f"{doc_id}/{ep_id} 视频还原: {e2}")

        # 标记 manifest 为已还原
        entry["restored"] = True
        entry["restored_at"] = datetime.now(timezone.utc).isoformat()
        report["items"].append(item)

    _save_manifest(manifest)
    invalidate_scan_cache()   # 数据变了，下次 list 重新扫描
    invalidate_doc_index_cache()  # 文档索引也失效，避免定位到已移动的旧路径
    return report


# ── 兼容旧版：批量 cleanup（CLI 用） ───────────────────────────────────────


def cleanup_bad(dry_run=True, trash=True, doc=None, also_episodes=True):
    """兼容 CLI 的批量清理入口（dry-run 预览 / 全量执行）。

    内部调用 list_bad + delete_items，保持与 cleanup_bad_hdf5.py 的兼容。
    返回格式与旧版一致的报告 dict。
    """
    items = list_bad(with_video_only=False)
    if doc:
        items = [it for it in items if it["doc_id"] == doc]

    if dry_run:
        return {
            "dry_run": True,
            "total": len(items),
            "deleted": 0, "deleted_dirs": 0,
            "skipped": len(items),
            "errors": [],
            "items": [{
                "doc_id": it["doc_id"], "episode_id": it["episode_id"],
                "hdf5": it["hdf5"],
                "status": "would_delete" if it["status"] == "active" else it["status"],
                "episodes_dir": it.get("episodes_dir"),
                "ep_status": ("would_delete_dir" if it.get("has_video")
                              else "not_found_dir") if also_episodes else None,
            } for it in items],
        }

    ids = [(it["doc_id"], it["episode_id"]) for it in items
           if it["status"] == "active"]
    r = delete_items(ids, also_episodes=also_episodes)
    return {
        "dry_run": False,
        "total": len(items),
        "deleted": r["deleted"],
        "deleted_dirs": r.get("deleted_dirs", 0),
        "skipped": r["skipped"] + (len(items) - len(ids)),
        "errors": r["errors"],
        "items": r["items"],
    }
