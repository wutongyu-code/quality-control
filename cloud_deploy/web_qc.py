# -*- coding: utf-8 -*-
"""
web_qc.py — robot_qc 多用户标注平台（Flask 版，跑在 8090）

设计：
  - 数据引擎完全复用 mqtt_common（STATE / state.json / SMB 导出）与 import_offline（视频路径）。
  - 仅把 mqtt_listener.py 里那套 ThreadingHTTPServer HTTP 逻辑换成 Flask，
    用 gunicorn + gevent（1 worker）部署，扛 500 并发空闲轮询。
  - 读接口（episodes/stats/joints/video）：所有登录用户可看任意文档（登录=筛选/身份，不挡数据）。
  - 写接口（提交标注）：需持有该文档【编辑锁】（悲观锁，满足老板"同文档仅1人编辑"）。
  - 视频：复用 import_offline.get_video_path 真实路径（修之前 404），并加候选回退。

gunicorn 启动：gunicorn -w 1 -k gevent -b 0.0.0.0:8090 web_qc:app
"""
import os
import re
import json
import time
import threading
import logging
from pathlib import Path
from datetime import datetime

from flask import (
    Flask, request, jsonify, session, send_from_directory, Response,
)

import mqtt_common as mc
import import_offline
import doc_lock

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("web_qc")

HERE = Path(__file__).parent
DOCUMENTS_DIR = HERE / "documents"
STATIC_DIR = HERE  # dashboard.html / index.html 在同目录
IMPORTS_DIR = import_offline.IMPORTS_DIR

app = Flask(__name__, static_folder=None)
app.secret_key = os.environ.get("QC_SECRET_KEY", "robot_qc_dev_secret_change_me")

EDIT_IDLE_TIMEOUT_SEC = doc_lock.EDIT_IDLE_TIMEOUT_SEC

# gunicorn 以 web_qc:app 导入时不会执行 __main__，初始化必须放在模块加载时（幂等）。
doc_lock.init_db()

# stats 内存缓存（1 秒），避免每秒轮询重复计算 216 条 collection
_stats_cache = {}
_stats_cache_ttl_sec = 1.0


# ───────────────────────────────────────────────────────────────────────────
# 引擎启动（复用 mqtt_listener 的 MQTT + 状态落盘逻辑；无 HTTP）
# ───────────────────────────────────────────────────────────────────────────
def _start_engine():
    status = mc.load_state()
    logger.info("[engine] state load: %s", status)

    # 读 broker 配置（可选）
    broker = None
    user = None
    pw = None
    envf = HERE / ".broker.env"
    if envf.exists():
        try:
            txt = envf.read_text(encoding="utf-8")
            ns = {}
            for line in txt.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                ns[k.strip()] = v.strip()
            broker = ns.get("BROKER")
            user = ns.get("BROKER_USER")
            pw = ns.get("BROKER_PW")
        except Exception as e:
            logger.warning("[engine] 读 .broker.env 失败: %s", e)

    if broker:
        try:
            import mqtt_listener
            mqtt_listener.connect_listener(broker, user, pw)
            logger.info("[engine] MQTT 监听已启动: %s", broker)
        except Exception as e:
            logger.warning("[engine] MQTT 启动失败(看板仍可用): %s", e)
    else:
        logger.info("[engine] 未配置 broker，跳过 MQTT 监听（仅标注模式）")

    # 周期落盘 + 退出落盘（不依赖 mqtt_listener / paho，看板模式无需 MQTT）
    def _saver():
        while True:
            time.sleep(15)
            try:
                mc.save_state()
            except Exception as e:
                logger.warning("[engine] 周期落盘失败: %s", e)
    threading.Thread(target=_saver, daemon=True).start()
    import atexit
    atexit.register(mc.save_state)
    logger.info("[engine] 状态落盘线程已启动")


_start_engine()


# ───────────────────────────────────────────────────────────────────────────
# 工具：读文档 episodes 索引 + 合并 STATE 实时标签
# ───────────────────────────────────────────────────────────────────────────
def _load_doc_episodes(doc_id: str):
    p = DOCUMENTS_DIR / doc_id / "episodes.json"
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get("episodes", [])
    except Exception:
        return []


def _merge_live(episodes: list) -> list:
    """用 STATE 里的实时 label/note/_manual_label 覆盖 episodes.json 的快照值。"""
    # 建索引： (collection_id, episode_id) -> ep in STATE
    live = {}
    with mc.LOCK:
        for c in mc.STATE["collections"].values():
            cid = c.get("collection_id")
            for e in c.get("episodes", []):
                eid = e.get("episode_id")
                if cid and eid:
                    live[(cid, eid)] = e
    for ep in episodes:
        key = (ep.get("collection_id"), ep.get("episode_id"))
        lv = live.get(key)
        if lv:
            if lv.get("label") is not None:
                ep["label"] = lv.get("label", "")
            if lv.get("note") is not None:
                ep["note"] = lv.get("note", "")
            ep["_manual_label"] = lv.get("_manual_label", ep.get("_manual_label", False))
    return episodes


def _doc_collection_ids(doc_id: str):
    return {ep.get("collection_id") for ep in _load_doc_episodes(doc_id)}


def _export_doc_csv(doc_id: str):
    """把该文档所有回合的标注汇总成 documents/<doc_id>/annotations.csv (best-effort)。
    列: 时间, 标注结果, 任务类型, 机器, 采集员, 回合ID, 时长, 帧数, Hz, 状态,
        详细任务描述, 问题描述（按 label 分流到对应列）。utf-8-sig 便于 Excel 直接打开。"""
    try:
        import csv
        cid_set = _doc_collection_ids(doc_id)
        rows = []
        with mc.LOCK:
            for c in mc.STATE["collections"].values():
                if c.get("collection_id") not in cid_set:
                    continue
                for e in c.get("episodes", []):
                    lbl = e.get("label", "")
                    result = "合格" if lbl == "pass" else ("不合格" if lbl == "fail" else "")
                    desc_pass = e.get("note", "") if lbl == "pass" else ""
                    desc_fail = e.get("note", "") if lbl == "fail" else ""
                    rows.append({
                        "时间": e.get("start_time", ""),
                        "标注结果": result,
                        "任务类型": c.get("collection_type_zh", ""),
                        "机器": c.get("device_id", ""),
                        "采集员": c.get("collector", ""),
                        "回合ID": e.get("episode_id", ""),
                        "时长": e.get("duration_s", ""),
                        "帧数": e.get("num_frames", ""),
                        "Hz": e.get("hz", ""),
                        "状态": mc.episode_status(e),
                        "详细任务描述": desc_pass,
                        "问题描述": desc_fail,
                    })
        if not rows:
            return
        out = DOCUMENTS_DIR / doc_id / "annotations.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["时间", "标注结果", "任务类型", "机器",
                                              "采集员", "回合ID", "时长", "帧数", "Hz",
                                              "状态", "详细任务描述", "问题描述"])
            w.writeheader()
            for r in rows:
                w.writerow(r)
        logger.info("[csv] 文档 %s 标注汇总已写出 %d 行 -> %s", doc_id, len(rows), out)
    except Exception as e:
        logger.warning("文档CSV导出失败 %s: %s", doc_id, e)


# ───────────────────────────────────────────────────────────────────────────
# 鉴权辅助
# ───────────────────────────────────────────────────────────────────────────
def _current_user():
    return session.get("user_name")


def _require_login():
    u = _current_user()
    if not u:
        return None, jsonify({"ok": False, "error": "not_logged_in"}), 401
    return u, None, None


def _require_edit_lock(doc_id: str):
    u, err, code = _require_login()
    if err:
        return None, err, code
    st = doc_lock.status(doc_id)
    if st["held"] and st["holder"] != u:
        return None, jsonify({"ok": False, "error": "doc_locked_by_other", "holder": st["holder"]}), 409
    if not st["held"]:
        # 未持锁也可进入查看，但提交会被拦截；这里仅校验身份
        pass
    return u, None, None


# ───────────────────────────────────────────────────────────────────────────
# 页面
# ───────────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory(str(STATIC_DIR), "index.html")


@app.route("/dashboard.html")
def dashboard():
    return send_from_directory(str(STATIC_DIR), "dashboard.html")


# ───────────────────────────────────────────────────────────────────────────
# 登录
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    name = (data.get("user_name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "名字不能为空"}), 400
    session["user_name"] = name
    return jsonify({"ok": True, "user_name": name})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def api_me():
    u = _current_user()
    return jsonify({"ok": True, "user_name": u})


# ───────────────────────────────────────────────────────────────────────────
# 文档列表 + 锁
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/documents")
def api_documents():
    u, err, code = _require_login()
    if err:
        return err, code
    index_file = DOCUMENTS_DIR / "index.json"
    if not index_file.exists():
        return jsonify({"ok": True, "documents": [], "hint": "请先运行 scan_document_dirs.py"})
    try:
        idx = json.loads(index_file.read_text(encoding="utf-8"))
    except Exception:
        return jsonify({"ok": True, "documents": []})
    docs = []
    for d in idx.get("documents", []):
        did = d["doc_id"]
        st = doc_lock.status(did)
        mine = st["held"] and st["holder"] == u
        docs.append({
            "doc_id": did,
            "n_episodes": d.get("n_episodes", 0),
            "by_type": d.get("by_type", {}),
            "origin_path": d.get("origin_path", ""),
            "lock": {
                "held": st["held"],
                "holder": st["holder"],
                "mine": mine,
                "idle_sec": st.get("idle_sec", 0),
            },
        })
    return jsonify({"ok": True, "documents": docs})


@app.route("/api/documents/<doc_id>/lock", methods=["POST"])
def api_lock(doc_id):
    u, err, code = _require_login()
    if err:
        return err, code
    res = doc_lock.acquire(doc_id, u)
    if res["ok"]:
        return jsonify({"ok": True})
    return jsonify({"ok": False, "holder": res.get("holder")}), 409


@app.route("/api/documents/<doc_id>/release", methods=["POST"])
def api_release(doc_id):
    u, err, code = _require_login()
    if err:
        return err, code
    doc_lock.release(doc_id, u)
    return jsonify({"ok": True})


@app.route("/api/documents/<doc_id>/status")
def api_doc_status(doc_id):
    u, err, code = _require_login()
    if err:
        return err, code
    st = doc_lock.status(doc_id)
    return jsonify({
        "ok": True,
        "held": st["held"],
        "holder": st["holder"],
        "mine": st["held"] and st["holder"] == u,
        "idle_sec": st.get("idle_sec", 0),
    })


@app.route("/api/heartbeat", methods=["POST"])
def api_heartbeat():
    u, err, code = _require_login()
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    doc_id = data.get("doc_id")
    if not doc_id:
        return jsonify({"ok": False, "error": "doc_id required"}), 400
    res = doc_lock.heartbeat(doc_id, u)
    return jsonify(res)


# ───────────────────────────────────────────────────────────────────────────
# 读接口（所有登录用户可看任意文档）
# ───────────────────────────────────────────────────────────────────────────
def _sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-\.]", "_", name or "")


@app.route("/api/episodes")
def api_episodes():
    u, err, code = _require_login()
    if err:
        return err, code
    doc_id = request.args.get("doc") or request.args.get("doc_id")
    if not doc_id:
        return jsonify({"error": "doc required"}), 400
    if not (DOCUMENTS_DIR / doc_id).exists():
        return jsonify({"error": "unknown doc"}), 404

    episodes = _load_doc_episodes(doc_id)
    episodes = _merge_live(episodes)

    # 兼容原 dashboard 的 start/end/type 过滤（缺省给全量）
    start_str = request.args.get("start")
    end_str = request.args.get("end")
    ctype = request.args.get("type")
    if ctype:
        episodes = [e for e in episodes if (e.get("collection_type") or e.get("collection_type_zh")) == ctype]
    if start_str and end_str:
        try:
            start = datetime.fromisoformat(start_str)
            end = datetime.fromisoformat(end_str)
            episodes = [e for e in episodes if _in_range(e.get("start_time"), start, end)]
        except Exception:
            pass

    rows = []
    for e in episodes:
        rows.append({
            "collection_id": e.get("collection_id"),
            "episode_id": e.get("episode_id"),
            "collector": e.get("collector"),
            "collection_type": e.get("collection_type"),
            "collection_type_zh": e.get("collection_type_zh"),
            "device_id": e.get("device_id"),
            "device_name": e.get("device_name"),
            "start_time": e.get("start_time"),
            "duration_s": e.get("duration_s"),
            "num_frames": e.get("num_frames"),
            "hz": e.get("hz"),
            "status": _ep_status(e),
            "label": e.get("label", ""),
            "note": e.get("note", ""),
            "_imported": e.get("_imported", False),
            "_video_left": e.get("_video_left"),
            "_video_right": e.get("_video_right"),
            "_video_merged": e.get("_video_merged"),
            "_camera_timestamps_us": e.get("_camera_timestamps_us"),
        })
    rows.sort(key=lambda r: (r["start_time"] or "", r["episode_id"] or ""))
    return jsonify({"start": start_str, "end": end_str, "type": ctype,
                    "count": len(rows), "episodes": rows})


def _in_range(start_time, start, end):
    if not start_time:
        return False
    try:
        st = datetime.fromisoformat(start_time)
        return start <= st <= end
    except Exception:
        return False


def _ep_status(ep: dict) -> str:
    hz = ep.get("hz", 0) or 0
    if hz <= 0:
        return "不可用"
    if hz >= 35.0:
        return "顺畅"
    if hz >= 15.0:
        return "勉强"
    return "不可用"


@app.route("/api/stats")
def api_stats():
    u, err, code = _require_login()
    if err:
        return err, code
    doc_id = request.args.get("doc") or request.args.get("doc_id")
    if not doc_id:
        return jsonify({"error": "doc required"}), 400
    if not (DOCUMENTS_DIR / doc_id).exists():
        return jsonify({"error": "unknown doc"}), 404
    return jsonify(_build_stats_for_doc(doc_id))


def _build_stats_for_doc(doc_id: str):
    """复用 mqtt_common.build_stats 的结构，但只统计该文档的 collection。"""
    now = time.time()
    cached = _stats_cache.get(doc_id)
    if cached and (now - cached["ts"]) < _stats_cache_ttl_sec:
        return cached["data"]

    cid_set = _doc_collection_ids(doc_id)
    # STATE 读取在 GIL 下是线程安全的；不加 mc.LOCK 可防止 gevent 协程被长计算阻塞
    cols_all = list(mc.STATE["collections"].values())
    cols = [c for c in cols_all if c.get("collection_id") in cid_set]
    machines_all = mc.STATE.get("machines", {})

    total_frames = sum(c["total_frames"] for c in cols)
    total_eps = sum(c["n_episodes"] for c in cols)

    col_view = []
    for c in cols:
        eps = c["episodes"]
        avg_hz = round(sum(e["hz"] for e in eps) / len(eps), 2) if eps else 0
        try:
            start = datetime.fromisoformat(c["start_time"])
        except Exception:
            start = datetime.now()
        try:
            end = datetime.fromisoformat(c["end_time"]) if c["end_time"] else datetime.now()
        except Exception:
            end = datetime.now()
        wall = round((end - start).total_seconds(), 1)
        eps_view = [{
            "episode_id": e["episode_id"],
            "num_frames": e["num_frames"],
            "duration_s": e["duration_s"],
            "hz": e["hz"],
            "status": mc.episode_status(e),
            "label": e.get("label", ""),
            "note": e.get("note", ""),
        } for e in eps]
        col_view.append({
            "collection_id": c["collection_id"],
            "collector": c["collector"],
            "collection_type": c["collection_type"],
            "collection_type_zh": c["collection_type_zh"],
            "device_id": c["device_id"],
            "device_name": c["device_name"],
            "start_time": c["start_time"],
            "end_time": c["end_time"],
            "wall_seconds": wall,
            "status": c["status"],
            "quality_status": c.get("quality_status"),
            "n_episodes": c["n_episodes"],
            "total_frames": c["total_frames"],
            "avg_hz": avg_hz,
            "episodes": eps_view,
        })

    by_type = {}
    for c in cols:
        k = c["collection_type_zh"]
        b = by_type.setdefault(k, {
            "n_collections": 0, "total_episodes": 0,
            "total_frames": 0, "hz_sum": 0.0, "sessions": [],
        })
        b["n_collections"] += 1
        b["total_episodes"] += c["n_episodes"]
        b["total_frames"] += c["total_frames"]
        eps = c["episodes"]
        avg_hz = round(sum(e["hz"] for e in eps) / len(eps), 2) if eps else 0
        try:
            start = datetime.fromisoformat(c["start_time"])
        except Exception:
            start = datetime.now()
        try:
            end = datetime.fromisoformat(c["end_time"]) if c["end_time"] else datetime.now()
        except Exception:
            end = datetime.now()
        wall = round((end - start).total_seconds(), 1)
        b["sessions"].append({
            "collection_id": c["collection_id"],
            "collector": c["collector"],
            "device_id": c["device_id"],
            "device_name": c["device_name"],
            "start_time": c["start_time"],
            "end_time": c["end_time"],
            "wall_seconds": wall,
            "quality_status": c.get("quality_status"),
            "n_episodes": c["n_episodes"],
            "total_frames": c["total_frames"],
            "avg_hz": avg_hz,
        })
        if avg_hz:
            b["hz_sum"] += avg_hz
    for k, b in by_type.items():
        b["avg_hz"] = round(b["hz_sum"] / b["n_collections"], 2) if b["n_collections"] else 0
        del b["hz_sum"]
        b["sessions"].sort(key=lambda s: s["start_time"])

    machines = []
    for dev, m in machines_all.items():
        mc_cols = [c for c in cols if c["device_id"] == dev]
        if not mc_cols:
            continue
        m_view = {
            "device_id": dev,
            "device_name": m["device_name"],
            "n_collections": len(mc_cols),
            "n_episodes": sum(c["n_episodes"] for c in mc_cols),
            "total_frames": sum(c["total_frames"] for c in mc_cols),
            "collectors": sorted(m["collectors"]),
            "joints": m.get("joints"),
            "last_active": m["last_active"],
            "active": any(c["status"] == "collecting" for c in mc_cols),
        }
        machines.append(m_view)
    machines.sort(key=lambda x: x["device_id"])

    result = {
        "server_started": mc.STATE.get("server_started"),
        "snapshot_at": mc.now_iso(),
        "doc_id": doc_id,
        "totals": {
            "machines": len(machines),
            "collections": len(cols),
            "episodes": total_eps,
            "frames": total_frames,
        },
        "machines": machines,
        "collections": col_view,
        "by_type": by_type,
    }
    _stats_cache[doc_id] = {"ts": time.time(), "data": result}
    return result


@app.route("/api/joints/<collection_id>/<episode_id>")
def api_joints(collection_id, episode_id):
    u, err, code = _require_login()
    if err:
        return err, code
    data = mc.get_episode_joints(collection_id, episode_id)
    if data is None:
        return jsonify({"error": "not found"}), 404
    return jsonify(data)


# ───────────────────────────────────────────────────────────────────────────
# 视频（复用 import_offline.get_video_path + 候选回退）
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/video/<collection_id>/<episode_id>/<side>")
def api_video(collection_id, episode_id, side):
    u, err, code = _require_login()
    if err:
        return err, code
    if side not in ("left", "right", "merged"):
        return jsonify({"ok": False, "error": "invalid side"}), 400

    fname_map = {"left": "CameraVideoLeft.mp4", "right": "CameraVideoRight.mp4", "merged": "CameraVideoMerged.mp4"}
    fname = fname_map[side]
    c = _sanitize(collection_id)
    e = _sanitize(episode_id)

    candidates = [
        import_offline.get_video_path(collection_id, episode_id, side),  # imports/<c>/<e>/f.mp4
        IMPORTS_DIR / c / fname,            # imports/<c>/f.mp4
        IMPORTS_DIR / e / fname,            # imports/<e>/f.mp4
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return _send_range(Path(cand), mimetype="video/mp4")
    return jsonify({
        "ok": False, "error": "video not found",
        "tried": [str(x) for x in candidates if x],
    }), 404


def _send_range(path: Path, mimetype="application/octet-stream"):
    """支持 Range 的视频/文件发送（浏览器拖拽进度条必需）。"""
    size = path.stat().st_size
    if request.method == "HEAD":
        # 供前端探测视频是否存在（不读取整个文件，避免大视频占内存）
        resp = Response("", 200, mimetype=mimetype)
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Content-Length"] = str(size)
        return resp
    range_hdr = request.headers.get("Range")
    if range_hdr:
        m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
        if m:
            start_s, end_s = m.group(1), m.group(2)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
            length = end - start + 1
            with open(path, "rb") as f:
                f.seek(start)
                chunk = f.read(length)
            resp = Response(chunk, 206, mimetype=mimetype, direct_passthrough=True)
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            resp.headers["Accept-Ranges"] = "bytes"
            resp.headers["Content-Length"] = str(length)
            return resp
    with open(path, "rb") as f:
        data = f.read()
    resp = Response(data, 200, mimetype=mimetype, direct_passthrough=True)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Content-Length"] = str(size)
    return resp


# ───────────────────────────────────────────────────────────────────────────
# 写接口（提交标注，需持编辑锁）
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/episode/meta", methods=["POST"])
def api_episode_meta():
    u, err, code = _require_login()
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    doc_id = data.get("doc")
    collection_id = data.get("collection_id")
    episode_id = data.get("episode_id")
    label = data.get("label")
    note = data.get("note")
    if not doc_id:
        return jsonify({"ok": False, "error": "doc required"}), 400
    if not collection_id or not episode_id:
        return jsonify({"ok": False, "error": "collection_id/episode_id required"}), 400
    # 校验编辑锁归属
    st = doc_lock.status(doc_id)
    if st["held"] and st["holder"] != u:
        return jsonify({"ok": False, "error": "doc_locked_by_other", "holder": st["holder"]}), 409
    if not st["held"]:
        # 未持锁不允许写入（先看后抢）
        return jsonify({"ok": False, "error": "no_edit_lock", "hint": "请先获取该文档的编辑锁"}), 409

    if label is not None and label not in ("", "pass", "fail"):
        return jsonify({"ok": False, "error": "invalid label"}), 400

    res = mc.set_episode_meta(collection_id, episode_id, label=label, note=note)
    if not res.get("ok"):
        return jsonify(res), 404
    # 后台持久化(不阻塞响应, 解决提交卡顿): 落盘 + h5 归档 + 文档 CSV 汇总
    threading.Thread(target=lambda: mc.persist_episode_meta(collection_id, episode_id),
                     daemon=True).start()
    threading.Thread(target=lambda: _export_doc_csv(doc_id), daemon=True).start()
    return jsonify({"ok": True})


# ───────────────────────────────────────────────────────────────────────────
# 兼容原系统的其它接口（离线导入 / 重置）
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/import/offline", methods=["POST"])
def api_import_offline():
    u, err, code = _require_login()
    if err:
        return err, code
    body = request.get_json(silent=True) or {}
    base_path = body.get("base_path")
    if not base_path:
        return jsonify({"ok": False, "error": "missing base_path"}), 400
    res = import_offline.import_offline_package(
        base_path=base_path,
        device_id=body.get("device_id", "robot_import"),
        collector=body.get("collector", "unknown"),
        collection_type=body.get("collection_type", "unknown"),
        device_name=body.get("device_name", "Imported Device"),
        collection_id=body.get("collection_id"),
        episode_id=body.get("episode_id"),
    )
    code = 200 if res.get("ok") else 400
    return jsonify(res), code


@app.route("/api/reset", methods=["POST"])
def api_reset():
    u, err, code = _require_login()
    if err:
        return err, code
    mc.reset_state()
    return jsonify({"ok": True})


if __name__ == "__main__":
    doc_lock.init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8090")), threaded=True)
