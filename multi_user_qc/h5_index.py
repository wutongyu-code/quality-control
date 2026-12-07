#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HDF5 元数据索引加速层（SQLite 缓存 + 三级校验 + 截断预检 + 多进程并行）。

背景（为什么需要这一层）
------------------------
`scan_document_dirs.scan_and_init()` 启动时会遍历各源根下所有文档目录，对每个
HDF5 调 `h5py.File()` 打开并读 `timestamp_ns` / `camera.timestamp_ns` 整个数组，
只为了算「时长 + 首帧时间」。在 SMB（gvfs/FUSE）上，上千个文件的 open + 数组读
是分钟级开销，服务启动被拖死。

原有 `.scan_cache.json` 只用「源根目录 mtime」当缓存键，而目录 mtime 仅在
**增删文件**时变化——裁剪 HDF5（trim_hdf5_by_keyframes.py 用 gio copy 覆盖原文件）
只改内容、不改目录 mtime，于是索引永远不刷新（已知缺陷）。

本层的做法
----------
把「从 HDF5 读出的不可变元数据」缓存进 SQLite，用**文件级** stat 三元组
(size, mtime_ns, inode) 做增量判定：内容变了 → 必然 mtime/size 变 → 命中重扫。
目录 mtime 不参与增量判定——**绝不**依赖目录 mtime 作唯一判据（那正是旧 .scan_cache.json 漏刷的根因）。

不可变 / 可变字段的边界（硬约束）
--------------------------------
DB 只存 HDF5 里读出来的原始标量：帧数、首末帧时间戳、相机帧数与首末时间戳、
device / operator / type。**不存** label、note、status、_imported、_video_*、joints。
这些字段由 `_assemble_episode()` 在每次拼装时按既有逻辑现算（或取默认值），
因此人工在平台改过的值永远不会被 DB 回写覆盖。

对外契约
--------
`H5Index.open()` 任何一步失败（无 sqlite3、DB 损坏、schema 不匹配、建库失败）
都返回 None，调用方据此回退到原有全量扫描逻辑——绝不让服务起不来。
启动日志会明确打印走的是哪条路径。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

import config


# schema 版本：结构变更时 +1。打开时若与库内 meta 表记录不符，
# 说明 DB 是旧结构（可能是上一版代码留下的），走「备份 + 重建」而不是硬读。
SCHEMA_VERSION = "1"

# HDF5 超级块魔数（8 字节），所有版本 HDF5 文件开头固定为此
_HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"

# 预读字节数。理论上 48 字节够 v0（EOF 字段止于 24+3*8=48），但 v1 且
# Size of Offsets=8 时 EOF 字段止于 28+3*8=52，48 会读不全导致误判"解析不出来"。
# 取 64 一次读满所有版本所有 offset 宽度，仍是单次 64 字节读（~3ms 全在 SMB 往返）。
_HEAD_BYTES = 64


def _log(msg: str):
    """统一走 stderr，与 scan_document_dirs 的既有风格一致（stdout 留给业务输出）。"""
    print(f"[h5_index] {msg}", file=sys.stderr)


def _enabled() -> bool:
    """QC_H5_INDEX=0 可一键关掉加速层，回退原全量扫描（线上出问题时的人工逃生门）。"""
    return os.environ.get("QC_H5_INDEX", "1") not in ("0", "false", "False")


def _worker_count() -> int:
    """并行度：默认 min(16, CPU 数)，可用 QC_H5_INDEX_WORKERS 覆盖。

    为什么上限 16：瓶颈是单 SMB 会话而非 CPU，超过挂载能喂的上限只增内存与
    进程争用、不增吞吐（与 run.sh 里 gunicorn -w 8 的降级同理）。
    """
    try:
        n = int(os.environ.get("QC_H5_INDEX_WORKERS", "0"))
    except ValueError:
        n = 0
    if n > 0:
        return n
    return max(1, min(16, os.cpu_count() or 1))


# ───────────────────────────────────────────────────────────────────────────
# 一、纯 Python 超级块截断预检（不开 h5py）
# ───────────────────────────────────────────────────────────────────────────

def _pread(fd: int, size: int, offset: int = 0) -> bytes:
    """定位读。优先 os.pread（不改变文件游标、单次系统调用）；
    Windows 无 os.pread，退化为 seek+read（自测脚本在本机跑，需要这个分支）。"""
    try:
        return os.pread(fd, size, offset)
    except AttributeError:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)


def read_superblock_eof(path, file_size: int):
    """只读文件头，解析超级块里的「End of File Address」，与 st_size 比对判截断。

    返回 (status, eof)：
      ("ok",        eof)  —— 解析成功且 st_size >= eof，文件看起来完整
      ("truncated", eof)  —— 解析成功且 st_size <  eof，判定被截断（拷贝中断/写盘未完成）
      ("unknown",   None) —— 魔数不符 / 版本未知 / offset 宽度非法 / 读失败

    为什么要这层：SMB 上被中途掐断的拷贝会留下「头正常、尾缺失」的文件。
    h5py 打开这种文件要等它跑完一整套 superblock + metadata 缓存加载才报错，
    单个坏文件可能耗掉数百毫秒到数秒（还会刷一屏 traceback）。
    而截断的判据在文件头 64 字节内已经写死了（EOF 地址），一次 pread 就能定案，
    坏文件根本不进 h5py。

    为什么 unknown 一律放过：宁可让 h5py 去报错，也不能误伤好文件。
    任何解析歧义都返回 unknown，交由下游 h5py 处理。
    """
    try:
        # O_BINARY 必须显式加：Windows 上 os.open 默认文本模式，会把二进制里的
        # \r\n 翻译成 \n —— HDF5 魔数恰好含 \r\n（\x89HDF\r\n\x1a\n），
        # 翻译后魔数对不上、读到的字节数也比请求的少，超级块解析必然失败。
        # Linux 上 getattr 取不到该标志，退化为 0，行为不变（Linux 本就是二进制语义）。
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(str(path), flags)
    except OSError:
        return ("unknown", None)
    try:
        head = _pread(fd, min(_HEAD_BYTES, file_size))
    except OSError:
        return ("unknown", None)
    finally:
        os.close(fd)

    # 文件比超级块还小：不可能是完整 HDF5，但也可能压根不是 HDF5（不该由我们判死）
    if len(head) < 12 or head[:8] != _HDF5_MAGIC:
        return ("unknown", None)

    ver = head[8]
    if ver in (0, 1):
        # v0/v1：偏移量宽度在第 13 字节；EOF 字段起点 = 24(v0) / 28(v1)
        if len(head) < 14:
            return ("unknown", None)
        off_size = head[13]
        prefix = 24 if ver == 0 else 28
    elif ver in (2, 3):
        # v2/v3：偏移量宽度在第 9 字节；EOF 字段起点 = 12
        if len(head) < 10:
            return ("unknown", None)
        off_size = head[9]
        prefix = 12
    else:
        return ("unknown", None)

    # 宽度只可能是 2/4/8 字节，其它值说明这文件不是常规 HDF5 超级块
    if off_size not in (2, 4, 8):
        return ("unknown", None)

    # EOF 地址字段 = 基址区之后第 2 个偏移量槽位（基址 / 空闲空间信息 / EOF）
    eof_off = prefix + 2 * off_size
    if eof_off + off_size > len(head):
        return ("unknown", None)
    eof = int.from_bytes(head[eof_off:eof_off + off_size], "little")

    # 合理性下限：EOF 地址至少要能装下超级块本身，否则说明这段字节不是我们想的结构
    if eof < prefix + 4 * off_size:
        return ("unknown", None)

    return ("truncated" if file_size < eof else "ok", eof)


# ───────────────────────────────────────────────────────────────────────────
# 二、stat 三元组
# ───────────────────────────────────────────────────────────────────────────

def stat_key(st) -> tuple:
    """增量检测三要素：文件大小 / 纳秒级 mtime / inode。

    为什么三要素都要：
      size  —— 裁剪后帧数减少，大小必然变（最快、最可靠的一个信号）
      mtime —— 同秒内多次改写靠它区分（裁剪脚本重跑、秒级 mtime 时间戳文件系统）
      inode —— 文件被「删除后重建」（gio copy 覆盖本质上就是删+建）时，
               即使 size 与 mtime 恰好都相同，也能识别出来
    """
    return (int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
            int(getattr(st, "st_ino", 0)))


def _stat_key_equal(new_key: tuple, row_size, row_mtime, row_inode) -> bool:
    """比对 stat 三元组。

    inode 为 0 的退化处理：部分网络文件系统（个别 SMB 挂载配置、虚拟 FS）会恒定
    报 st_ino=0。此时 inode 不可用，若强行比较会造成「每次启动都判定为已变更」，
    反而退化成全量重扫。所以任一侧为 0 时跳过 inode 这一维。
    """
    if int(row_size) != new_key[0] or int(row_mtime) != new_key[1]:
        return False
    old_ino = int(row_inode or 0)
    if old_ino and new_key[2]:
        return old_ino == new_key[2]
    return True


# ───────────────────────────────────────────────────────────────────────────
# 三、并行提取 worker（多进程，非线程）
# ───────────────────────────────────────────────────────────────────────────

def _extract_task(task: tuple):
    """进程池任务：截断预检 → （必要时）h5py 抽元数据。

    为什么用进程而不是线程：h5py 的 HDF5 库不是线程安全的，多线程共用一把全局
    锁，收益接近 0 还会串数据；多进程各自独立的 HDF5 库实例才是真并行。

    为什么预检放在 worker 里而不是主进程：预检是一次 SMB 往返（~3ms），
    几千个文件串行做也要十几秒；放进进程池后与 h5py 打开一起并行掉。

    task = (full_path, doc_id, h5_rel, stat_key)
    返回 (h5_rel, full_path, stat_key, status, raw_dict, err)
      status: "bad"（截断或读取失败）/ "ok"
    本函数必须是模块级函数（进程池要 pickle 它）。
    """
    import scan_document_dirs as sd

    full, doc_id, rel, skey = task
    try:
        status, eof = read_superblock_eof(full, skey[0])
        if status == "truncated":
            return (rel, full, skey, "bad", None,
                    f"truncated: st_size={skey[0]} < superblock EOF={eof}")

        raw = sd._read_hdf5_raw(Path(full), doc_id)
        if raw is None:
            return (rel, full, skey, "bad", None, "read failed or file missing")
        return (rel, full, skey, "ok", raw, None)
    except Exception as e:  # noqa: BLE001 —— 单个坏文件绝不能带崩整个扫描
        return (rel, full, skey, "bad", None, f"{type(e).__name__}: {e}")


# ───────────────────────────────────────────────────────────────────────────
# 四、SQLite 索引
# ───────────────────────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- 每个 (源根, 文档目录, HDF5 相对路径) 一行。
-- 只存 HDF5 读出的不可变原始标量；label/note/status/_imported/_video_* 一律不入库。
CREATE TABLE IF NOT EXISTS episode (
    doc_root  TEXT NOT NULL,
    doc_dir   TEXT NOT NULL,
    h5_rel    TEXT NOT NULL,
    n         INTEGER,          -- timestamp_ns 帧数
    ts_first  INTEGER,          -- 首帧绝对 ns（可为 NULL）
    ts_last   INTEGER,          -- 末帧绝对 ns
    cam_n     INTEGER,          -- camera/timestamp_ns 帧数
    cam_first INTEGER,
    cam_last  INTEGER,
    device    TEXT,
    operator  TEXT,
    tval      INTEGER,          -- type 原始整数，TYPE_MAP 在装配期才映射
    file_size INTEGER NOT NULL, -- 增量检测三要素
    mtime_ns  INTEGER NOT NULL,
    inode     INTEGER NOT NULL,
    indexed_at TEXT NOT NULL,
    PRIMARY KEY (doc_root, doc_dir, h5_rel)
);

-- 损坏文件黑名单：同一 (size, mtime_ns) 不再重试打开。
CREATE TABLE IF NOT EXISTS bad_file (
    h5_abs_path TEXT PRIMARY KEY,
    file_size   INTEGER NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    reason      TEXT,
    detected_at TEXT NOT NULL
);

-- （dir_stat 表已移除：原本只写不读，增量判定完全靠逐文件 stat_key，无需目录级辅助信息）
"""

_EP_COLS = ("n", "ts_first", "ts_last", "cam_n", "cam_first", "cam_last",
            "device", "operator", "tval")


class DocResult:
    """单个文档的扫描结果。

    clean=True 表示「所有文件的 stat 三元组都与库中一致、且目录无增删」，
    调用方可以完全不动 episodes.json（保住人工改过的 label/note 等字段，
    也省掉一次 SMB 上的 JSON 重写）。
    """

    __slots__ = ("episodes", "clean", "stats")

    def __init__(self, episodes, clean, stats):
        self.episodes = episodes
        self.clean = clean
        self.stats = stats


class H5Index:
    """SQLite 元数据索引。所有失败路径都收敛为 open() 返回 None → 回退全量扫描。"""

    def __init__(self, conn, db_path: Path):
        self.conn = conn
        self.db_path = db_path
        self.hits = 0        # 命中 DB、未开 h5py 的文件数
        self.misses = 0      # 实际开过 h5py 的文件数
        self.bad = 0         # 截断 / 读取失败被跳过

    # ── 建库 / 打开 ───────────────────────────────────────────────────────
    @staticmethod
    def db_path() -> Path:
        return config.DOCUMENTS_DIR / "h5_index.db"

    @classmethod
    def open(cls) -> "H5Index | None":
        """打开索引。任何异常都返回 None（调用方回退全量扫描）。"""
        if not _enabled():
            _log("加速层被 QC_H5_INDEX=0 禁用，走原有全量扫描")
            return None
        path = cls.db_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            _log(f"DB 目录不可写（{e}），走原有全量扫描")
            return None

        conn = None
        try:
            conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
            conn.isolation_level = None          # autocommit，避免残留读事务挡住写
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")   # 纯缓存库，不值得每次 fsync
            conn.execute("PRAGMA busy_timeout=30000")
        except sqlite3.Error as e:
            # 关键：connect 成功但后续 PRAGMA 失败（DB 文件损坏时正是如此）时，
            # 必须把连接关掉再返回 None。否则连接泄漏 → fd 泄漏 → 该文件被本进程
            # 独占锁住，重试/手工删除都做不了，反复重启会一路泄漏下去。
            _log(f"打开 {path} 失败（{e}），走原有全量扫描")
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001 —— 关闭失败无需再处理
                pass
            # 自愈：DB 只是纯缓存（最坏代价是多扫一次），文件损坏时隔离旧文件重建，
            # 否则一次意外损坏就会让加速层在后续每次启动里都被永久禁用。
            if cls._quarantine(path):
                return cls.open()
            return None

        idx = cls(conn, path)
        if not idx._ensure_schema():
            try:
                conn.close()
            except sqlite3.Error:
                pass
            return None
        return idx

    @staticmethod
    def _quarantine(path: Path) -> bool:
        """把损坏/打不开的 DB 改名隔离，返回是否成功改名（成功即可安全重建）。

    只在「连接已关闭」之后调用，否则 Windows 上文件仍被独占句柄锁住、改名会失败。
        """
        bak = path.with_suffix(f".db.corrupt-{int(time.time())}")
        try:
            os.replace(str(path), str(bak))
        except OSError as e:
            _log(f"隔离损坏 DB 失败（{e}），走原有全量扫描")
            return False
        for suffix in ("-wal", "-shm"):
            side = Path(str(path) + suffix)
            if side.exists():
                try:
                    side.unlink()
                except OSError:
                    pass
        _log(f"损坏 DB 已隔离为 {bak.name}，重建索引")
        return True

    def _ensure_schema(self) -> bool:
        """建表 + 校验 schema 版本。DB 只是纯缓存，重建永远安全（最坏是多扫一次）。"""
        try:
            self.conn.executescript(_DDL)
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                    (SCHEMA_VERSION,))
                return True
            if str(row[0]) == SCHEMA_VERSION:
                return True
            # 版本不匹配：备份旧库后重建，绝不硬读旧结构
            bak = self.db_path.with_suffix(f".db.bak-{int(time.time())}")
            self.conn.close()
            try:
                os.replace(str(self.db_path), str(bak))
            except OSError as e:
                _log(f"schema 版本不匹配且备份失败（{e}），走原有全量扫描")
                return False
            for suffix in ("-wal", "-shm"):
                side = Path(str(self.db_path) + suffix)
                if side.exists():
                    try:
                        side.unlink()
                    except OSError:
                        pass
            _log(f"schema 版本不匹配（旧库已备份为 {bak.name}），重建索引")
            self.conn = sqlite3.connect(str(self.db_path), timeout=30.0,
                                        check_same_thread=False)
            self.conn.isolation_level = None
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.executescript(_DDL)
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (SCHEMA_VERSION,))
            return True
        except sqlite3.Error as e:
            _log(f"初始化/校验 schema 失败（{e}），走原有全量扫描")
            return False

    def close(self):
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    # ── 读 ─────────────────────────────────────────────────────────────────
    def _load_doc_rows(self, doc_root: str, doc_dir: str) -> dict:
        """一次性载入某文档全部索引行，避免逐文件查库（几千次 SELECT 在 SMB 上是灾难）。"""
        cols = ", ".join(("doc_root", "doc_dir", "h5_rel") + _EP_COLS +
                         ("file_size", "mtime_ns", "inode"))
        cur = self.conn.execute(
            f"SELECT {cols} FROM episode WHERE doc_root=? AND doc_dir=?",
            (doc_root, doc_dir))
        out = {}
        for r in cur:
            rel = r[2]
            out[rel] = {
                "n": r[3], "ts_first": r[4], "ts_last": r[5],
                "cam_n": r[6], "cam_first": r[7], "cam_last": r[8],
                "device": r[9], "operator": r[10], "tval": r[11],
                "file_size": r[12], "mtime_ns": r[13], "inode": r[14],
            }
        return out

    def _load_bad(self, paths) -> dict:
        """批量查黑名单，返回 {abs_path: (size, mtime_ns, reason)}。"""
        paths = list(paths)
        out = {}
        if not paths:
            return out
        # SQLite 变量上限 999，分批查
        for i in range(0, len(paths), 800):
            chunk = paths[i:i + 800]
            q = ",".join("?" * len(chunk))
            cur = self.conn.execute(
                f"SELECT h5_abs_path, file_size, mtime_ns, reason FROM bad_file "
                f"WHERE h5_abs_path IN ({q})", chunk)
            for r in cur:
                out[r[0]] = (r[1], r[2], r[3])
        return out


    # ── 写 ─────────────────────────────────────────────────────────────────
    def _save_episodes(self, doc_root: str, doc_dir: str, items: list):
        """items: [(h5_rel, raw_dict, skey)]"""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        rows = []
        for rel, raw, skey in items:
            rows.append((
                doc_root, doc_dir, rel,
                raw["n"], raw["ts_first"], raw["ts_last"],
                raw["cam_n"], raw["cam_first"], raw["cam_last"],
                raw["device"], raw["operator"], raw["tval"],
                skey[0], skey[1], skey[2], now,
            ))
        self.conn.executemany(
            "INSERT OR REPLACE INTO episode ("
            "doc_root, doc_dir, h5_rel, n, ts_first, ts_last, cam_n, cam_first, "
            "cam_last, device, operator, tval, file_size, mtime_ns, inode, indexed_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def _save_bad(self, records: list):
        """records: [(abs_path, skey, reason)]"""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.conn.executemany(
            "INSERT OR REPLACE INTO bad_file (h5_abs_path, file_size, mtime_ns, reason, "
            "detected_at) VALUES (?,?,?,?,?)",
            [(p, k[0], k[1], r, now) for p, k, r in records])

    def _prune_missing(self, doc_root: str, doc_dir: str, seen_rels: set):
        """删掉本次未出现的行（源端文件被 qc_cleanup 移走/ 删除）。

        必须做：否则已删除的 episode 会在下次命中 DB 时被「复活」，
        索引里留下指向不存在 HDF5 的幽灵记录。
        """
        cur = self.conn.execute(
            "SELECT h5_rel FROM episode WHERE doc_root=? AND doc_dir=?",
            (doc_root, doc_dir))
        stale = [r[0] for r in cur if r[0] not in seen_rels]
        if stale:
            self.conn.executemany(
                "DELETE FROM episode WHERE doc_root=? AND doc_dir=? AND h5_rel=?",
                [(doc_root, doc_dir, s) for s in stale])
        return len(stale)

    # ── 主入口：扫描单个文档 ───────────────────────────────────────────────
    def scan_doc(self, doc_id: str, root_name: str, root_path: Path,
                 doc_dir: Path, files: list) -> DocResult | None:
        """扫描一个文档目录下的全部 HDF5。

        files 由调用方用既有 find_hdf5_files() 产出（布局判定逻辑保持单一来源，
        不在索引层里复制一份 glob 规则，避免两处实现漂移）。

        返回 None 表示索引层处理不了，调用方应回退原全量扫描。
        """
        import scan_document_dirs as sd

        t0 = time.time()
        try:
            db_rows = self._load_doc_rows(root_name, doc_id)
        except sqlite3.Error as e:
            _log(f"读 episode 表失败（{e}），本轮回退全量扫描")
            return None
        if not files:
            # 目录里没有 HDF5：清掉可能残留的行，保持索引与源端一致
            try:
                self._prune_missing(root_name, doc_id, set())
            except sqlite3.Error:
                pass
            return DocResult([], True, {"files": 0})

        # 1) 逐文件 stat（不碰文件内容），分三类：命中库 / 命中黑名单 / 需重扫
        tasks = []
        cached_raw = {}
        all_rels = set()
        skeys = {}
        try:
            for _epid, rel, abs_path in files:
                all_rels.add(rel)
                try:
                    st = os.stat(abs_path)
                except OSError:
                    # 伪路径 stat 会抛 OSError（gvfs 挂载丢失）；跳过该文件，
                    # 语义与既有 exists() 探测降级一致
                    continue
                skey = stat_key(st)
                skeys[rel] = skey
                row = db_rows.get(rel)
                if row and _stat_key_equal(skey, row["file_size"], row["mtime_ns"], row["inode"]):
                    cached_raw[rel] = {k: row[k] for k in _EP_COLS}
                    continue
                tasks.append((str(abs_path), doc_id, rel, skey))
        except Exception as e:  # noqa: BLE001
            _log(f"stat 阶段异常（{type(e).__name__}: {e}），本轮回退全量扫描")
            return None

        # 2) 黑名单：同一 (size, mtime_ns) 的坏文件永久跳过，不再尝试打开
        need_paths = [t[0] for t in tasks]
        try:
            bad_map = self._load_bad(need_paths)
        except sqlite3.Error as e:
            _log(f"读 bad_file 表失败（{e}），本轮回退全量扫描")
            return None
        still_need = []
        for t in tasks:
            hit = bad_map.get(t[0])
            if hit and int(hit[0]) == t[3][0] and int(hit[1]) == t[3][1]:
                self.bad += 1          # 命中黑名单，不开 h5py
                continue
            still_need.append(t)
        tasks = still_need

        # 3) 需要重扫的文件：多进程并行（截断预检 + h5py 抽取都在 worker 内）
        new_raw = {}
        bad_records = []
        if tasks:
            try:
                results = self._run_pool(tasks)
            except Exception as e:  # noqa: BLE001 —— 进程池起不来（/dev/shm 受限等）
                _log(f"进程池不可用（{type(e).__name__}: {e}），本轮回退全量扫描")
                return None
            for rel, full, skey, status, raw, err in results:
                if status == "ok" and raw is not None:
                    new_raw[rel] = raw
                else:
                    bad_records.append((full, skey, err or "unknown"))

        # 4) 落库
        try:
            if new_raw:
                self._save_episodes(root_name, doc_id,
                                    [(rel, new_raw[rel], skeys[rel]) for rel in new_raw])
            if bad_records:
                self._save_bad(bad_records)
            try:
                self._prune_missing(root_name, doc_id, all_rels)
            except sqlite3.Error:
                pass
        except sqlite3.Error as e:
            _log(f"写索引失败（{e}），本轮结果仍可用，仅索引未更新")

        # 5) 拼装 episode dict（DB 命中的与新抽的走完全相同的装配函数 → 字段与全扫一致）
        self.hits += len(cached_raw)
        self.misses += len(new_raw)
        self.bad += len(bad_records)

        episodes = []
        for rel, raw in cached_raw.items():
            ep = sd._assemble_episode(raw, doc_id, rel, root_name)
            if ep:
                episodes.append(ep)
        for rel, raw in new_raw.items():
            ep = sd._assemble_episode(raw, doc_id, rel, root_name)
            if ep:
                episodes.append(ep)

        # clean：既没有新抽也没有坏文件 → 源端与索引完全一致，调用方可跳过重写 JSON
        clean = (not new_raw) and (not bad_records)
        stats = {
            "files": len(files),
            "hit": len(cached_raw),
            "read": len(new_raw),
            "bad": len(bad_records),
            "clean": clean,
            "secs": round(time.time() - t0, 3),
        }
        return DocResult(episodes, clean, stats)

    def _run_pool(self, tasks: list) -> list:
        """跑进程池。池起不来 / 结果异常一律抛给上层回退全量扫描。

        起池有固定成本（Linux fork 约几十毫秒；Windows spawn 要为每个子进程
        重新解释一遍主模块，本机实测可达 2~3.6 秒）。所以只有当待处理文件数
        超过阈值才值得起池：增量场景常见「只改了 1~3 个文件」，为它们拉起一整
        个进程池反而更慢，直接在本进程串行读完更划算。
        """
        import multiprocessing as mp

        try:
            min_tasks = int(os.environ.get("QC_H5_INDEX_MIN_POOL", "4"))
        except ValueError:
            min_tasks = 4

        if len(tasks) < max(1, min_tasks):
            return [_extract_task(t) for t in tasks]

        workers = min(_worker_count(), len(tasks))
        if workers <= 1:
            return [_extract_task(t) for t in tasks]

        # 起池前先在本进程 import 一次 h5py：Linux 默认 fork，子进程直接继承
        # 已加载的 h5py（省掉每个 worker 各自 import 一次的开销，冷启动尤其明显）。
        # 放在这里而不是模块顶层，是为了让「全部命中 DB」的热路径完全不碰 h5py。
        try:
            import h5py  # noqa: F401
        except ImportError:
            pass

        ctx = mp.get_context()          # Linux fork / Windows spawn 均可用
        with ctx.Pool(processes=workers) as pool:
            return list(pool.imap_unordered(_extract_task, tasks, chunksize=1))

    # ── 运维辅助 ───────────────────────────────────────────────────────────
    def stats(self) -> dict:
        return {"db": str(self.db_path), "hits": self.hits,
                "reads": self.misses, "bad": self.bad}

    def rebuild(self) -> bool:
        """清空索引（下次启动变成全量重建）。DB 出现异常数据时的人工修复入口。"""
        try:
            self.conn.executescript("DELETE FROM episode; DELETE FROM bad_file;")
            return True
        except sqlite3.Error as e:
            _log(f"清空索引失败：{e}")
            return False