"""本地 SQLite 锁表与会话管理。

所有高频写（锁、会话心跳）都落在本地磁盘，避免 GVfs/SMB 的竞态与延迟。

── 500 并发性能约束（2026-08-05 压测定位，勿回退）─────────────────────────
本模块跑在 gunicorn + gevent 下。sqlite3 是 C 扩展、**不会让出 gevent 事件循环**，
因此每一次 connect / PRAGMA / commit 都是在阻塞整个 worker 进程的所有协程。
500 并发压测暴露过两个致命写放大：

  1. 每次 get_conn() 都新建连接并执行 `PRAGMA journal_mode=WAL` —— 高频端点上
     等于每请求一次开文件 + 模式检查。
  2. cleanup_stale() 被 get_lock_status() 调用，而 get_lock_status() 又被
     /api/documents、/api/heartbeat 这些最高频端点调用 —— 于是「只读」的文档
     列表请求，实际每次都在执行两条 DELETE 写事务去抢 WAL 写锁。

实测后果：500 并发含编辑流时，轻量端点 p50 被拖到 2.7s、登录 50s、旁观探针
30s 全超时；而同样 500 并发但全部未登录（无 DB 写）时是 6ms、418 req/s。

对策（本文件已实现）：
  · 连接按进程复用，PRAGMA 只在建连时设一次，并开 synchronous=NORMAL
    （WAL + NORMAL：崩溃不损坏库，最多丢最后几个事务。session/lock 属可重建
     状态，丢了大不了重登一次，拿这个换写延迟数量级下降是划算的）。
  · cleanup_stale() 全局节流，最多每 CLEANUP_MIN_INTERVAL 秒真跑一次。
    回收阈值本身是 10 分钟，晚几十秒回收没有任何语义影响。
"""
import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

import config

# 会话取证日志（2026-10-12）：与 app.py 的 logger 同名，共享 handler 落 qc.log
_log = logging.getLogger("qc_api")


DDL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    user_name  TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS document_locks (
    doc_id         TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL,
    user_name      TEXT NOT NULL,
    locked_at      REAL NOT NULL,
    last_heartbeat REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_last_seen   ON sessions(last_seen);
CREATE INDEX IF NOT EXISTS idx_locks_heartbeat      ON document_locks(last_heartbeat);

CREATE TABLE IF NOT EXISTS kicked_sessions (
    session_id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS task_assignments (
    doc_id      TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    creator     TEXT NOT NULL,
    n_allocated INTEGER NOT NULL,
    k_slots     INTEGER NOT NULL,
    slots       TEXT NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1
);

-- 导出任务队列（持久化）：替代原进程内 queue.Queue。
-- 原实现下 gunicorn -w 4 的 4 个进程各有独立队列，pkill 重启时未导出任务
-- 直接丢失 → SMB outcome 缺数据（2026-08-27 事故根因）。落库后所有 worker 共享。
CREATE TABLE IF NOT EXISTS export_tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id     TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    label      TEXT,
    note       TEXT,
    version    INTEGER NOT NULL DEFAULT 0,
    meta_json  TEXT,
    status     TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | failed
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- 同一 episode 只保留一条任务：改标签时覆盖旧的，避免重复导出
CREATE UNIQUE INDEX IF NOT EXISTS idx_export_tasks_ep ON export_tasks(doc_id, episode_id);
CREATE INDEX IF NOT EXISTS idx_export_tasks_status    ON export_tasks(status);

-- 视频后台编码任务队列（根治「导入后必跑 build_episodes --all」的治标做法）：
-- /api/video 命中未预处理 episode 时入队，video_encode_worker 异步编码，前端 202 轮询。
CREATE TABLE IF NOT EXISTS video_encode_tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id     TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | failed
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- 同一 (doc_id, episode_id) 只保留一条任务：重复请求（前端 202 轮询期间）不重复入队
CREATE UNIQUE INDEX IF NOT EXISTS idx_video_encode_tasks_ep ON video_encode_tasks(doc_id, episode_id);
CREATE INDEX IF NOT EXISTS idx_video_encode_tasks_status ON video_encode_tasks(status);
"""


def init_db():
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        conn.executescript(DDL)
        conn.commit()


# 每调用独立连接（不再进程内单连接复用）。gevent 下共享单连接会让多个协程在同一条
# 连接上交错开启事务，WAL 写锁被拖过 busy_timeout → 独立进程的 video_encode_worker 拿不到
# 锁、报 database is locked、未缓存视频永远编不出（前端卡第 0 帧）。每调用开新连接 + 用完即关，
# 事务天然隔离；WAL + busy_timeout 保证跨进程/跨协程写串行化靠“等待”而非“报错”。
# check_same_thread=False 供 gevent/线程池使用。
def _connect():
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30.0, check_same_thread=False)
    # 自动提交：每次 SELECT/写即时结束事务，杜绝「进程内单连接复用」残留读/写事务。
    # 残留事务会（1）阻止 WAL checkpoint → -wal 撑大；（2）持写锁 >busy_timeout(30s) →
    # 其它写者（含本 worker）database is locked 死循环。busy_timeout 已加到 30s 仍无效，
    # 说明是「长持锁事务」而非瞬时竞争，自动提交从根上消除。现有显式 conn.commit() 在
    # autocommit 下为无害空操作，行为不变。
    conn.isolation_level = None
    # WAL：读写不互斥，读端不再被写事务挡住
    conn.execute("PRAGMA journal_mode=WAL")
    # NORMAL：commit 不再每次 fsync（WAL 下仍保证不损坏），写延迟从毫秒级降到微秒级
    conn.execute("PRAGMA synchronous=NORMAL")
    # 写锁等待 30s：video_encode_worker 单独进程写 video_encode_tasks 时，
    # 即便 gunicorn 写竞争也能等到锁，不再瞬时抛 database is locked
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def get_conn():
    """每次调用开新连接、用完即关。调用方不要复用返回值，也不要长时间持有做慢操作。"""
    conn = _connect()
    try:
        yield conn
    except sqlite3.ProgrammingError:
        # 连接异常（如 fork 后残留）→ 关闭后抛给上层
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# cleanup_stale 节流：记录上次真正执行的时间戳
CLEANUP_MIN_INTERVAL = float(getattr(config, "CLEANUP_MIN_INTERVAL_SEC", 30))
_last_cleanup = 0.0


def cleanup_stale(threshold_sec=None, force=False):
    """清理超时会话与锁（默认节流，最多每 CLEANUP_MIN_INTERVAL 秒真跑一次）。

    这个函数原先被 get_lock_status() 无条件调用，而后者又被 /api/documents、
    /api/heartbeat 这些最高频端点调用 —— 等于每个只读请求都在跑两条 DELETE
    写事务抢 WAL 写锁，是 500 并发下的头号瓶颈。回收阈值是 10 分钟量级，
    节流到 30 秒对语义没有任何影响。

    force=True 用于确实需要精确计数的场景（如登录名额判定）。
    """
    global _last_cleanup
    now = time.time()
    if not force and (now - _last_cleanup) < CLEANUP_MIN_INTERVAL:
        return
    _last_cleanup = now

    if threshold_sec is None:
        threshold_sec = config.EDIT_IDLE_TIMEOUT_SEC
    cutoff = now - threshold_sec
    with get_conn() as conn:
        _gone = [r[0] for r in conn.execute(
            "SELECT session_id FROM sessions WHERE last_seen < ?", (cutoff,)).fetchall()]
        conn.execute("DELETE FROM document_locks WHERE last_heartbeat < ?", (cutoff,))
        conn.execute("DELETE FROM sessions WHERE last_seen < ?", (cutoff,))
        conn.commit()
    if _gone:
        # 会话取证（2026-10-12）：哪些会话因空闲超时被 cleanup_stale 删除
        _log.warning("[session-forensics] cleanup_stale 空闲超时删除会话 %d 个: %s",
                     len(_gone), ",".join(_gone))

    # 顺带回收心跳节流缓存，避免长期运行后无界增长
    stale_keys = [k for k, ts in _touch_cache.items() if ts < cutoff]
    for k in stale_keys:
        _touch_cache.pop(k, None)


def create_session(user_name: str) -> str:
    sid = uuid.uuid4().hex
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, user_name, created_at, last_seen) VALUES (?, ?, ?, ?)",
            (sid, user_name, now, now),
        )
        conn.commit()
    # 刚写入的 last_seen 就是最新的，登记进节流缓存，免得下一个请求立刻再写一次
    _touch_cache[sid] = now
    return sid


# 心跳写节流：sid -> 上次真正落库的时间戳。
# 背景：app.py 的 @before_request 对**每一个**请求都调 touch_session，500 并发下
# 就是 ~200 次写事务/秒全部串行抢 WAL 写锁 —— 这是压测里把轻量端点从 6ms 拖到
# 2.7s、旁观探针 30s 全超时的头号元凶。
# last_seen 只用于「超时回收」（阈值 10 分钟），把落库频率降到每 60 秒一次，
# 安全余量仍有 10 倍，而写入量下降一个数量级。
TOUCH_MIN_INTERVAL = float(getattr(config, "TOUCH_MIN_INTERVAL_SEC", 60))
_touch_cache: dict[str, float] = {}


def _should_write_touch(sid: str, force: bool = False) -> bool:
    now = time.time()
    if not force and (now - _touch_cache.get(sid, 0.0)) < TOUCH_MIN_INTERVAL:
        return False
    _touch_cache[sid] = now
    return True


def touch_session(sid: str, force: bool = False):
    """续「在线名额」。默认节流落库（见 TOUCH_MIN_INTERVAL）。"""
    if not _should_write_touch(sid, force):
        return
    now = time.time()
    with get_conn() as conn:
        conn.execute("UPDATE sessions SET last_seen = ? WHERE session_id = ?", (now, sid))
        conn.commit()


def _rows_to_lock_map(rows) -> dict:
    return {
        row[0]: {
            "session_id": row[1],
            "locked_by": row[2],
            "locked_at": row[3],
            "last_heartbeat": row[4],
        }
        for row in rows
    }


def get_lock_status(doc_id: str = None) -> dict | None:
    cleanup_stale()
    with get_conn() as conn:
        if doc_id:
            row = conn.execute(
                "SELECT doc_id, session_id, user_name, locked_at, last_heartbeat "
                "FROM document_locks WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            return _rows_to_lock_map([row]).get(doc_id) if row else None
        rows = conn.execute(
            "SELECT doc_id, session_id, user_name, locked_at, last_heartbeat FROM document_locks"
        ).fetchall()
        return _rows_to_lock_map(rows)


def acquire_lock(doc_id: str, sid: str, user_name: str) -> tuple[bool, str]:
    cleanup_stale()
    now = time.time()
    with get_conn() as conn:
        session = conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ?", (sid,)
        ).fetchone()
        if not session:
            return False, "session_not_found"

        cur = conn.execute(
            "SELECT session_id, user_name FROM document_locks WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        if cur:
            if cur[0] == sid:
                conn.execute(
                    "UPDATE document_locks SET last_heartbeat = ? WHERE doc_id = ?",
                    (now, doc_id),
                )
                conn.commit()
                return True, "already_locked_by_you"
            return False, f"locked_by:{cur[1]}"

        # 检查全局编辑文档数上限
        active_count = conn.execute(
            "SELECT COUNT(*) FROM document_locks"
        ).fetchone()[0]
        if active_count >= config.MAX_EDIT_DOCS:
            return False, "max_edit_docs_reached"

        try:
            conn.execute(
                "INSERT INTO document_locks (doc_id, session_id, user_name, locked_at, last_heartbeat) "
                "VALUES (?, ?, ?, ?, ?)",
                (doc_id, sid, user_name, now, now),
            )
            conn.commit()
            return True, "locked"
        except sqlite3.IntegrityError:
            return False, "locked_by_other"


def release_lock(doc_id: str, sid: str) -> tuple[bool, str]:
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT session_id FROM document_locks WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        if not cur:
            return True, "not_locked"
        if cur[0] != sid:
            return False, "locked_by_other"
        conn.execute("DELETE FROM document_locks WHERE doc_id = ?", (doc_id,))
        conn.commit()
        return True, "released"


def force_release_lock(doc_id: str) -> tuple[bool, str | None]:
    """管理员强制解锁：无论持锁者是谁，直接删除该文档的编辑锁行。

    用于清僵局：持锁会话已死但还没到心跳超时、或锁被他人占用导致本页只读。
    返回 (原本是否有锁, 原持锁者用户名)。被解锁者下次写标注会因失去锁被拒，属预期。
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT user_name FROM document_locks WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        if not cur:
            return False, None
        conn.execute("DELETE FROM document_locks WHERE doc_id = ?", (doc_id,))
        conn.commit()
        return True, cur[0]


def count_active_sessions() -> int:
    """当前活跃登录会话数（已先清理超时会话，避免僵尸占用名额）。

    用于登录接口的 MAX_VIEWERS 上限拦截；阈值由 config.MAX_VIEWERS 配置。
    """
    cleanup_stale()
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def get_active_session_for_user(user_name: str) -> str | None:
    """返回该用户名仍在活跃期内的会话 ID（已超时则视为不存在）。

    用于登录接口复用同一用户的会话：刷新页面 / 从文档列表重进时不再生成新 sid，
    从而避免旧锁（document_locks.session_id 记的是旧 sid）变成孤儿锁导致
    not_locked_by_you / locked_by_other 死锁。
    """
    cutoff = time.time() - config.EDIT_IDLE_TIMEOUT_SEC
    with get_conn() as conn:
        row = conn.execute(
            "SELECT session_id FROM sessions WHERE user_name = ? AND last_seen >= ? "
            "ORDER BY last_seen DESC LIMIT 1",
            (user_name, cutoff),
        ).fetchone()
        return row[0] if row else None


def force_logout(sid: str):
    """强制登出某会话：释放其持有的全部文档锁、删除会话记录、并标记为已踢出。

    用于「同一用户名单 session」约束——第二个设备/浏览器用同名登录时，把前一个
    会话踢掉，使其后续请求在 _touch_session 检测到 is_kicked 后自动清空 cookie、
    退回登录页。管理员用户不受此约束。
    """
    _log.warning("[session-forensics] force_logout(sid=%s)：删除会话+打踢出标记（同名单session约束触发）", sid)
    with get_conn() as conn:
        conn.execute("DELETE FROM document_locks WHERE session_id = ?", (sid,))
        conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
        conn.execute(
            "INSERT OR IGNORE INTO kicked_sessions (session_id) VALUES (?)", (sid,)
        )
        conn.commit()
    _touch_cache.pop(sid, None)


def is_kicked(sid: str) -> bool:
    """该会话是否已被强制踢出（单 session 约束触发）。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM kicked_sessions WHERE session_id = ?", (sid,)
        ).fetchone()
    return row is not None


def unkick(sid: str):
    """取消踢出标记（正常登出时调用，避免标记残留）。"""
    with get_conn() as conn:
        conn.execute("DELETE FROM kicked_sessions WHERE session_id = ?", (sid,))
        conn.commit()


def session_exists(sid: str) -> bool:
    """该会话是否仍存在于 sessions 表（未被 cleanup_stale 因空闲超时删除）。

    用于 /api/me 校验：cookie 里的 sid 可能仍存在，但 DB 记录已过期删除，
    此时应视为未登录，让前端跳登录页，而不是维持"假登录态"。
    """
    if not sid:
        return False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ?", (sid,)
        ).fetchone()
    return row is not None


def touch_lock(sid: str):
    """刷新该会话持有的文档锁心跳时间，避免标注空闲时被超时清理。

    与 touch_session 互补：touch_session 保活「在线浏览名额」，
    touch_lock 保活「文档编辑锁」。任何来自已锁定会话的请求都会顺带续锁。
    """
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            "UPDATE document_locks SET last_heartbeat = ? WHERE session_id = ?",
            (now, sid),
        )
        conn.commit()


def touch_session_and_lock(sid: str):
    """心跳专用：一个事务里同时续会话名额和自己持有的文档锁。

    原实现是 touch_session() + get_lock_status()（全表拉锁）+ 逐个 acquire_lock()，
    一次心跳最多开 3 个连接、跑 5 个写事务，其中还夹着被高频调用的 cleanup_stale。
    500 并发下心跳是最高频写入，这里合并成 1 连接 / 1 事务 / 2 条索引 UPDATE，
    并同样走 TOUCH_MIN_INTERVAL 节流（锁超时同为 10 分钟量级，60 秒续一次足够）。
    """
    if not _should_write_touch(sid):
        return
    now = time.time()
    with get_conn() as conn:
        conn.execute("UPDATE sessions SET last_seen = ? WHERE session_id = ?", (now, sid))
        conn.execute(
            "UPDATE document_locks SET last_heartbeat = ? WHERE session_id = ?",
            (now, sid),
        )
        conn.commit()


# ───────────────────────────────────────────────────────────────────────────
# 协作分配（多人并发质检同一文档的不同子集）
# 一个 doc 同一时刻只允许一个活跃分配任务（slots 列表），K≤6 人各认领一段。
# ───────────────────────────────────────────────────────────────────────────
def upsert_assignment(doc_id, creator, n_allocated, k_slots, slots):
    """覆盖写入该文档的协作分配任务（同一 doc 只保留一个活跃任务）。"""
    now = time.time()
    with get_conn() as conn:
        conn.execute("DELETE FROM task_assignments WHERE doc_id = ?", (doc_id,))
        conn.execute(
            "INSERT INTO task_assignments (doc_id, created_at, creator, n_allocated, k_slots, slots, active) "
            "VALUES (?, ?, ?, ?, ?, ?, 1)",
            (doc_id, now, creator, n_allocated, k_slots, json.dumps(slots, ensure_ascii=False)),
        )
        conn.commit()


def get_assignment(doc_id):
    """返回活跃分配任务 dict，无则返回 None。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT doc_id, created_at, creator, n_allocated, k_slots, slots, active "
            "FROM task_assignments WHERE doc_id = ? AND active = 1",
            (doc_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "doc_id": row[0], "created_at": row[1], "creator": row[2],
        "n_allocated": row[3], "k_slots": row[4],
        "slots": json.loads(row[5]), "active": row[6],
    }


ASSIGNMENT_TIMEOUT = 10 * 60  # 10 分钟无心跳则自动释放该段（看视频/思考中因心跳续命不会触发；仅关页/离线才计时）


def release_expired_slots(doc_id, now=None):
    """释放该文档所有超时的 slot；旧数据无 expires_at 时给予 5 分钟宽限期。"""
    now = now or time.time()
    asg = get_assignment(doc_id)
    if not asg:
        return []
    slots = asg["slots"]
    released = []
    changed = False
    for s in slots:
        if not s.get("claimed_by"):
            continue
        expires_at = s.get("expires_at")
        if expires_at is None:
            # 旧数据迁移：首次接触时给 5 分钟宽限期
            s["expires_at"] = now + ASSIGNMENT_TIMEOUT
            s.setdefault("last_qc_at", now)
            changed = True
            continue
        if expires_at < now:
            s["claimed_by"] = None
            s["claimed_name"] = None
            s["claimed_at"] = None
            s["last_qc_at"] = None
            s["expires_at"] = None
            slots[0]["_ever_claimed"] = True  # 曾有人认领 → 后续全释放即触发规则A
            released.append(slots.index(s))
            changed = True
    if changed:
        with get_conn() as conn:
            conn.execute(
                "UPDATE task_assignments SET slots = ? WHERE doc_id = ?",
                (json.dumps(slots, ensure_ascii=False), doc_id),
            )
            conn.commit()
    return released


def _has_user_slot(slots, sid, user_name=None):
    """检查用户是否已持有某段。

    sid 或 user_name 命中其一即视为已持有——修复「同一人用多个浏览器标签/无痕窗口
    （各自独立 session、sid 不同）可重复认领多段」的漏洞。返回持有的 slot 索引，
    未持有则返回 None。
    """
    for i, s in enumerate(slots):
        if s.get("claimed_by") == sid:
            return i
        if user_name and s.get("claimed_name") == user_name:
            return i
    return None


def claim_slot(doc_id, sid, user_name, slot_index=None):
    """
    认领 slot。调用前建议先执行 release_expired_slots。
    返回 (idx, error)：(int, None) 成功；(None, str) 失败原因。
    """
    now = time.time()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT slots FROM task_assignments WHERE doc_id = ? AND active = 1",
            (doc_id,),
        ).fetchone()
        if not row:
            return None, "no_assignment"
        slots = json.loads(row[0])
        held = _has_user_slot(slots, sid, user_name)
        if held is not None:
            return held, "already_claimed"
        if slot_index is not None:
            if not (0 <= slot_index < len(slots)):
                return None, "invalid_slot"
            s = slots[slot_index]
            if s.get("claimed_by"):
                return None, "slot_taken"
            s["claimed_by"] = sid
            s["claimed_name"] = user_name
            s["claimed_at"] = now
            s["last_qc_at"] = now
            s["expires_at"] = now + ASSIGNMENT_TIMEOUT
            idx = slot_index
        else:
            idx = None
            for i, s in enumerate(slots):
                if not s.get("claimed_by"):
                    idx = i
                    s["claimed_by"] = sid
                    s["claimed_name"] = user_name
                    s["claimed_at"] = now
                    s["last_qc_at"] = now
                    s["expires_at"] = now + ASSIGNMENT_TIMEOUT
                    break
            if idx is None:
                return None, "full"
        slots[0]["_ever_claimed"] = True  # 标记该分配任务曾有人认领（供自动退出协作判断）
        conn.execute(
            "UPDATE task_assignments SET slots = ? WHERE doc_id = ?",
            (json.dumps(slots, ensure_ascii=False), doc_id),
        )
        conn.commit()
        return idx, None


def release_slot(doc_id, slot_index):
    """释放指定 slot（手动释放或超时释放）。"""
    asg = get_assignment(doc_id)
    if not asg:
        return False
    slots = asg["slots"]
    if not (0 <= slot_index < len(slots)):
        return False
    s = slots[slot_index]
    s["claimed_by"] = None
    s["claimed_name"] = None
    s["claimed_at"] = None
    s["last_qc_at"] = None
    s["expires_at"] = None
    slots[0]["_ever_claimed"] = True  # 曾有人认领 → 后续全释放即触发规则A
    with get_conn() as conn:
        conn.execute(
            "UPDATE task_assignments SET slots = ? WHERE doc_id = ?",
            (json.dumps(slots, ensure_ascii=False), doc_id),
        )
        conn.commit()
    return True


def release_user_slot(doc_id, sid, user_name=None):
    """释放该用户持有的 slot，返回 slot 索引或 None。

    按 sid 或 user_name 命中其一即释放——修复「同人跨标签页各持一段时，当前标签
    只能释放自己那段、旧标签段要等超时才能归位」的问题。同一文档下每人至多持一段，
    故按 user_name 命中至多一段，安全。
    """
    asg = get_assignment(doc_id)
    if not asg:
        return None
    slots = asg["slots"]
    for i, s in enumerate(slots):
        if s.get("claimed_by") == sid or (user_name and s.get("claimed_name") == user_name):
            release_slot(doc_id, i)
            return i
    return None


def touch_slot_for_episode(doc_id, sid, episode_id):
    """用户标注了某 episode 时刷新其所在 slot 的活跃时间。返回 slot 索引或 None。"""
    now = time.time()
    asg = get_assignment(doc_id)
    if not asg:
        return None
    slots = asg["slots"]
    for i, s in enumerate(slots):
        if s.get("claimed_by") == sid and episode_id in (s.get("episode_ids") or []):
            s["last_qc_at"] = now
            s["expires_at"] = now + ASSIGNMENT_TIMEOUT
            with get_conn() as conn:
                conn.execute(
                    "UPDATE task_assignments SET slots = ? WHERE doc_id = ?",
                    (json.dumps(slots, ensure_ascii=False), doc_id),
                )
                conn.commit()
            return i
    return None


def touch_my_slot(doc_id, sid):
    """刷新当前用户持有的 slot 活跃时间（心跳调用，不要求具体 episode）。

    用于在看视频/思考等「未提交标注」的活跃 QC 过程中续命，避免正常操作被
    ASSIGNMENT_TIMEOUT 误释放。仅刷新 claimed_by == sid 的段；未持段则无操作。
    """
    now = time.time()
    asg = get_assignment(doc_id)
    if not asg:
        return None
    slots = asg["slots"]
    for i, s in enumerate(slots):
        if s.get("claimed_by") == sid:
            s["last_qc_at"] = now
            s["expires_at"] = now + ASSIGNMENT_TIMEOUT
            with get_conn() as conn:
                conn.execute(
                    "UPDATE task_assignments SET slots = ? WHERE doc_id = ?",
                    (json.dumps(slots, ensure_ascii=False), doc_id),
                )
                conn.commit()
            return i
    return None


def clear_assignment(doc_id):
    """清除该文档的协作分配任务（全部释放，回到独占标注模式）。"""
    with get_conn() as conn:
        conn.execute("DELETE FROM task_assignments WHERE doc_id = ?", (doc_id,))
        conn.commit()


def _save_slots(doc_id, slots):
    """仅持久化 slots 列表（供自动退出协作的计时标记写回）。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE task_assignments SET slots = ? WHERE doc_id = ?",
            (json.dumps(slots, ensure_ascii=False), doc_id),
        )
        conn.commit()


# ───────────────────────────────────────────────────────────────────────────
# 导出任务队列（持久化，跨 worker 共享、重启不丢）
#
# 原实现是 app.py 里的进程内 queue.Queue + daemon 线程：gunicorn -w 4 下 4 个
# 进程各有独立队列，pkill 重启时队列中未导出的任务直接丢失 → SMB outcome 缺数据
# （2026-08-27「质检完了但 outcome 空」事故的最可能根因）。
# 改为落本表：所有 worker 消费同一张表，崩溃残留由 reset_stale_exports 重放。
# ───────────────────────────────────────────────────────────────────────────
MAX_EXPORT_ATTEMPTS = 3


def enqueue_export(doc_id, episode_id, label, note, version, meta):
    """登记/更新一条导出任务。同一 (doc_id, episode_id) 只保留最新一条。

    改标签时用 UPSERT 覆盖旧任务（重置 status/attempts），避免同一 episode
    排队多条任务导致重复写 SMB。
    """
    now = time.time()
    try:
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        meta_json = "{}"
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO export_tasks "
            "(doc_id, episode_id, label, note, version, meta_json,"
            " status, attempts, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,'pending',0,?,?) "
            "ON CONFLICT(doc_id, episode_id) DO UPDATE SET "
            " label=excluded.label, note=excluded.note, version=excluded.version,"
            " meta_json=excluded.meta_json, status='pending', attempts=0,"
            " last_error=NULL, updated_at=excluded.updated_at",
            (doc_id, episode_id, label, note or "", int(version or 0), meta_json, now, now),
        )
        conn.commit()


def claim_pending_exports(limit=20):
    """原子抢占待导出任务（多 worker 安全），返回抢到的任务详情列表。

    做法：先 SELECT 候选 id，再逐条 `UPDATE ... WHERE id=? AND status='pending'`，
    只有 rowcount==1 才算抢到。单行 UPDATE 在 WAL 下是原子的，4 个 worker 同时
    争抢同一条时只会有一个成功 —— 不会重复消费。
    """
    now = time.time()
    claimed = []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM export_tasks WHERE status='pending' AND attempts < ? "
            "ORDER BY id LIMIT ?", (MAX_EXPORT_ATTEMPTS, limit),
        ).fetchall()
        for (tid,) in rows:
            cur = conn.execute(
                "UPDATE export_tasks SET status='running', attempts=attempts+1, updated_at=? "
                "WHERE id=? AND status='pending'", (now, tid),
            )
            if cur.rowcount == 1:
                claimed.append(tid)
        if claimed:
            conn.commit()
    if not claimed:
        return []
    with get_conn() as conn:
        # nosemgrep
        ph = ",".join("?" * len(claimed))
        rows = conn.execute(
            "SELECT id, doc_id, episode_id, label, note, version, meta_json "
            f"FROM export_tasks WHERE id IN ({ph})", claimed,
        ).fetchall()
    out = []
    for tid, doc_id, ep_id, label, note, version, meta_json in rows:
        try:
            meta = json.loads(meta_json or "{}")
        except Exception:  # noqa: BLE001
            meta = {}
        out.append({"id": tid, "doc_id": doc_id, "episode_id": ep_id,
                    "label": label, "note": note or "", "version": version or 0,
                    "meta": meta})
    return out


def finish_export(task_id, ok, error=None):
    """回写导出结果：成功→done；失败→未到重试上限则回 pending 等下轮，否则 failed。"""
    now = time.time()
    with get_conn() as conn:
        if ok:
            conn.execute(
                "UPDATE export_tasks SET status='done', last_error=NULL, updated_at=? "
                "WHERE id=?", (now, task_id),
            )
        else:
            conn.execute(
                "UPDATE export_tasks SET updated_at=?, last_error=?, "
                " status = CASE WHEN attempts >= ? THEN 'failed' ELSE 'pending' END "
                "WHERE id=?",
                (now, (error or "")[:500], MAX_EXPORT_ATTEMPTS, task_id),
            )
        conn.commit()


def reset_stale_exports(stale_after=300.0):
    """启动重放：把卡死的 running 任务放回 pending（进程被 pkill 时残留）。

    只重置「超过 stale_after 秒没更新」的 running：正常导出几秒内完成，
    不会被滚动重启中的其他健康 worker 误抢（误抢也无害，导出是幂等的）。
    """
    now = time.time()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE export_tasks SET status='pending', updated_at=? "
            "WHERE status='running' AND ? - updated_at > ?", (now, now, stale_after),
        )
        conn.commit()
        return cur.rowcount


def export_task_stats():
    """各状态任务数 —— 跨进程可见，替代原 EXPORT_QUEUE.qsize() 的单进程视角。"""
    stats = {"pending": 0, "running": 0, "done": 0, "failed": 0, "total": 0}
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) FROM export_tasks GROUP BY status",
            ).fetchall()
        for status, n in rows:
            if status in stats:
                stats[status] = n
        stats["total"] = sum(v for k, v in stats.items() if k != "total")
    except Exception:  # noqa: BLE001
        pass
    return stats


# ───────────────────────────────────────────────────────────────────────────
# 视频后台编码任务队列（根治「导入后必跑 build_episodes --all」的治标做法）
# /api/video 命中未预处理 episode 时入队，独立 worker 进程异步编码，前端 202 轮询。
# 与 export_tasks 同构：sqlite 持久化 + 原子 claim + 崩溃残留 reset_stale 重放。
# ───────────────────────────────────────────────────────────────────────────
MAX_VIDEO_ENCODE_ATTEMPTS = 3


def enqueue_video_encode(doc_id, episode_id):
    """登记一条视频编码任务。同一 (doc_id, episode_id) 用 UPSERT 去重：
    - 首次：INSERT pending（前端 202 轮询期间反复触发 /api/video 不会排多条）；
    - 已存在且为 failed：重新激活为 pending（源补齐/瞬时故障恢复后可重试，
      根治「failed 终态死局」——旧 INSERT OR IGNORE 被唯一索引直接忽略，
      导致该 ep 永远卡在 202 轮询）；
    - 已存在且为 running/pending：保持原状，避免重复抢占/双跑。"""
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO video_encode_tasks "
            "(doc_id, episode_id, status, attempts, created_at, updated_at) "
            "VALUES (?, ?, 'pending', 0, ?, ?) "
            "ON CONFLICT(doc_id, episode_id) DO UPDATE SET "
            "  status='pending', attempts=0, updated_at=excluded.updated_at "
            "WHERE video_encode_tasks.status='failed'",
            (doc_id, episode_id, now, now),
        )
        conn.commit()


def claim_pending_video_encodes(limit=1):
    """原子抢占待编码任务（单 worker 进程，天然单并发），返回任务详情列表。

    同 claim_pending_exports：先 SELECT 候选，再逐条 UPDATE...WHERE status='pending'，
    rowcount==1 才算抢到，避免重复消费。"""
    now = time.time()
    claimed = []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM video_encode_tasks WHERE status='pending' AND attempts < ? "
            "ORDER BY id LIMIT ?", (MAX_VIDEO_ENCODE_ATTEMPTS, limit),
        ).fetchall()
        for (tid,) in rows:
            cur = conn.execute(
                "UPDATE video_encode_tasks SET status='running', attempts=attempts+1, updated_at=? "
                "WHERE id=? AND status='pending'", (now, tid),
            )
            if cur.rowcount == 1:
                claimed.append(tid)
        if claimed:
            conn.commit()
    if not claimed:
        return []
    with get_conn() as conn:
        ph = ",".join("?" * len(claimed))
        sql = f"SELECT id, doc_id, episode_id FROM video_encode_tasks WHERE id IN ({ph})"
        # nosemgrep
        rows = conn.execute(sql, claimed).fetchall()
    return [{"id": tid, "doc_id": d, "episode_id": e} for tid, d, e in rows]


def finish_video_encode(task_id, ok, error=None):
    """回写编码结果：成功→done；失败→未到重试上限则回 pending，否则 failed。"""
    now = time.time()
    with get_conn() as conn:
        if ok:
            conn.execute(
                "UPDATE video_encode_tasks SET status='done', last_error=NULL, updated_at=? "
                "WHERE id=?", (now, task_id),
            )
        else:
            conn.execute(
                "UPDATE video_encode_tasks SET updated_at=?, last_error=?, "
                " status = CASE WHEN attempts >= ? THEN 'failed' ELSE 'pending' END "
                "WHERE id=?", (now, (error or "")[:500], MAX_VIDEO_ENCODE_ATTEMPTS, task_id),
            )
        conn.commit()


def reset_stale_video_encodes(stale_after=900.0):
    """启动重放：把卡死的 running 任务放回 pending（worker 被 pkill 残留）。

    阈值 900s（15min）> 单 episode 编码耗时（通常 1~2min），避免误抢正常进行中的任务。"""
    now = time.time()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE video_encode_tasks SET status='pending', updated_at=? "
            "WHERE status='running' AND ? - updated_at > ?", (now, now, stale_after),
        )
        conn.commit()
        return cur.rowcount
    return stats
