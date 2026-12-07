# -*- coding: utf-8 -*-
"""
doc_lock.py — 文档编辑锁（SQLite 悲观锁 + 心跳超时自动释放）

设计要点（对应老板"同文档仅 1 人编辑" + 大D"登录/选择只是筛选、关页面要释放"）：
  - 任意登录用户都可【看】任意文档数据（读接口不查锁）。
  - 只有抢到该文档【编辑锁】的人能【提交标注】（写接口查锁）。
  - 锁用 SQLite 表 document_locks 做原子抢占（INSERT OR FAIL），跨 gunicorn worker 也一致
    （因为 SQLite 文件在磁盘，单 worker 也共用同一文件）。
  - 超时自动释放：心跳超过 EDIT_IDLE_TIMEOUT_SEC（默认 120 秒）未刷新 → 视为掉线，任何人可抢。
  - 页面 beforeunload 主动释放，避免"关了还被锁"。
"""
import os
import time
import sqlite3
from pathlib import Path

HERE = Path(__file__).parent
DB_PATH = HERE / "doc_locks.db"

# 编辑锁空闲超时（秒）：超过这么久没心跳 → 自动释放。2 分钟足够覆盖网络抖动。
EDIT_IDLE_TIMEOUT_SEC = int(os.environ.get("EDIT_IDLE_TIMEOUT", "120"))


def _conn():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = _conn()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS document_locks (
                doc_id         TEXT PRIMARY KEY,
                user_name      TEXT NOT NULL,
                acquired_at    REAL NOT NULL,
                last_heartbeat REAL NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def _now():
    return time.time()


def _force_release_expired(conn, doc_id=None):
    """释放超时的锁（可选指定 doc_id）。返回被释放的 (doc_id, user) 列表。"""
    cutoff = _now() - EDIT_IDLE_TIMEOUT_SEC
    if doc_id:
        rows = conn.execute(
            "SELECT doc_id, user_name FROM document_locks "
            "WHERE doc_id=? AND last_heartbeat < ?",
            (doc_id, cutoff),
        ).fetchall()
        if rows:
            conn.execute(
                "DELETE FROM document_locks WHERE doc_id=? AND last_heartbeat < ?",
                (doc_id, cutoff),
            )
    else:
        rows = conn.execute(
            "SELECT doc_id, user_name FROM document_locks WHERE last_heartbeat < ?",
            (cutoff,),
        ).fetchall()
        if rows:
            conn.execute("DELETE FROM document_locks WHERE last_heartbeat < ?", (cutoff,))
    return rows


def acquire(doc_id: str, user_name: str):
    """抢编辑锁。成功返回 {"ok": True}；被占返回 {"ok": False, "holder": ...}。"""
    conn = _conn()
    try:
        _force_release_expired(conn, doc_id)
        try:
            conn.execute(
                "INSERT INTO document_locks (doc_id, user_name, acquired_at, last_heartbeat) "
                "VALUES (?, ?, ?, ?)",
                (doc_id, user_name, _now(), _now()),
            )
            conn.commit()
            return {"ok": True}
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT user_name FROM document_locks WHERE doc_id=?", (doc_id,)
            ).fetchone()
            holder = row[0] if row else "未知"
            return {"ok": False, "holder": holder}
    finally:
        conn.close()


def release(doc_id: str, user_name: str):
    """释放锁（仅本人可释放；管理员无需）。返回 {"ok": True}。"""
    conn = _conn()
    try:
        conn.execute(
            "DELETE FROM document_locks WHERE doc_id=? AND user_name=?",
            (doc_id, user_name),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def heartbeat(doc_id: str, user_name: str):
    """刷新心跳。若锁不存在或属于他人，返回 {"ok": False}；否则刷新并返回 {"ok": True}。"""
    conn = _conn()
    try:
        _force_release_expired(conn, doc_id)
        row = conn.execute(
            "SELECT user_name FROM document_locks WHERE doc_id=?", (doc_id,)
        ).fetchone()
        if not row:
            return {"ok": False, "reason": "not_held"}
        if row[0] != user_name:
            return {"ok": False, "reason": "held_by_other", "holder": row[0]}
        conn.execute(
            "UPDATE document_locks SET last_heartbeat=? WHERE doc_id=? AND user_name=?",
            (_now(), doc_id, user_name),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def status(doc_id: str):
    """查询锁状态。自动释放超时锁。返回 {"held": bool, "holder": str|None, "idle_sec": int}。"""
    conn = _conn()
    try:
        _force_release_expired(conn, doc_id)
        row = conn.execute(
            "SELECT user_name, last_heartbeat FROM document_locks WHERE doc_id=?",
            (doc_id,),
        ).fetchone()
        if not row:
            return {"held": False, "holder": None, "idle_sec": 0}
        idle = int(_now() - row[1])
        return {"held": True, "holder": row[0], "idle_sec": idle}
    finally:
        conn.close()


def force_release_all():
    """管理员/排障用：清空所有锁。"""
    conn = _conn()
    try:
        conn.execute("DELETE FROM document_locks")
        conn.commit()
    finally:
        conn.close()
