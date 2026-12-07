"""多用户标注平台 API 服务（Flask）。

P0：登录、文档列表、文档抢占锁、心跳、释放锁。
P1：读取原 state.json 的 episodes、兼容原 dashboard 的 /api/episodes/stats/joints/video 接口、
    打标异步写 SMB（按 doc_id 分目录）、episode 级 CAS。
"""
import os
import re
import csv
import json
import time
import threading
import fcntl
import logging
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime

from flask import Flask, request, jsonify, session, send_from_directory, Response, send_file, stream_with_context

import config
import db
import qc_cleanup
from werkzeug.security import generate_password_hash, check_password_hash

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("qc_api")

app = Flask(__name__)
app.secret_key = config.SECRET_KEY

# gunicorn 以 `app:app` 导入本模块，不会执行 __main__ 块，
# 因此数据库/目录初始化必须放在模块加载时执行（每个 worker 启动都会跑一次，幂等）。
db.init_db()
config.DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)

# 服务启动时间（供 /api/health uptime）与版本（run.sh/watchdog.sh 注入 GIT commit）
_START_TIME = time.time()
APP_VERSION = os.environ.get("APP_VERSION", "dev")


# ───────────────────────────────────────────────────────────────────────────
# 后台导出队列：打标提交不阻塞 API（SMB 写慢，放后台）
#
# 2026-08-31 重构：任务从「进程内 queue.Queue」改为「sqlite 持久化」（db.export_tasks）。
# 原实现下 gunicorn -w 4 的 4 个 worker 各有独立队列，pkill 重启时队列中未导出的
# 任务直接丢失 → SMB outcome 缺数据（2026-08-27「质检完了但 outcome 空」的根因）。
# 现在所有 worker 消费同一张表：崩溃残留由 reset_stale_exports 重放，
# 监控也能跨进程看到全局待导出数。
# ───────────────────────────────────────────────────────────────────────────
EXPORT_POLL_INTERVAL = 1.5    # 无任务时的轮询间隔（秒）
EXPORT_BATCH = 20             # 单轮最多抢占的任务数
EXPORT_FAIL_BACKOFF = 5.0     # 本轮有失败时的退避（SMB 多半不可达，别雪崩重试）

# 导出监控统计（供 /api/admin/export-status 与运维面板）
# 注：以下计数是**本 worker 进程**累计；全局任务数看 by_status（查 sqlite，跨进程）
EXPORT_STATS = {
    "total": 0,                 # 本进程处理任务总数
    "success": 0,               # 本进程成功写出 SMB 数
    "fail": 0,                  # 本进程最终失败数（含重试耗尽）
    "last_error": None,         # 最近一次失败原因
    "last_error_time": None,    # 最近一次失败时间戳（ISO）
    "last_retry_time": None,    # 最近一次重试发生时间
}
EXPORT_STATS_LOCK = threading.Lock()


def _export_worker():
    """消费 sqlite 里的导出任务（轮询式，替代原阻塞在 queue.get()）。

    任务由 db.claim_pending_exports() 原子抢占，多 worker 不会重复消费。
    失败的任务会回 pending，下一轮再试，最多 MAX_EXPORT_ATTEMPTS 次。
    """
    while True:
        try:
            tasks = db.claim_pending_exports(limit=EXPORT_BATCH)
        except Exception as e:
            logger.warning("导出任务扫描失败: %s", e)
            time.sleep(EXPORT_FAIL_BACKOFF)
            continue
        if not tasks:
            time.sleep(EXPORT_POLL_INTERVAL)
            continue

        failed_in_batch = 0
        for t in tasks:
            ok = False
            last_err = None
            try:
                ok = _do_export(t["doc_id"], t["episode_id"], t["label"],
                                t["note"], t["version"], t["meta"])
                if not ok:
                    last_err = "export returned False (SMB不可达/写入失败)"
            except Exception as e:
                last_err = str(e)
                logger.warning("后台导出任务失败: doc=%s ep=%s err=%s",
                               t["doc_id"], t["episode_id"], e)
            try:
                db.finish_export(t["id"], ok, last_err)
            except Exception as e:
                logger.warning("导出结果回写失败: %s", e)
            with EXPORT_STATS_LOCK:
                EXPORT_STATS["total"] += 1
                if ok:
                    EXPORT_STATS["success"] += 1
                else:
                    failed_in_batch += 1
                    EXPORT_STATS["fail"] += 1
                    EXPORT_STATS["last_error"] = last_err
                    EXPORT_STATS["last_error_time"] = now_iso()
                    EXPORT_STATS["last_retry_time"] = now_iso()
        if failed_in_batch:
            time.sleep(EXPORT_FAIL_BACKOFF)


# 启动重放：把上次进程被 pkill 时卡在 running 的任务放回 pending。
# reset_stale_exports 只捞「超过 5 分钟没更新」的，避免滚动重启时误抢
# 其他健康 worker 正在跑的任务（真被误抢也无害 —— 导出是幂等的）。
try:
    _replayed = db.reset_stale_exports()
    if _replayed:
        logger.info("导出任务启动重放：%d 条 running → pending", _replayed)
except Exception as e:
    logger.warning("导出任务启动重放失败: %s", e)

# ⚠️ 线程必须等【整个模块定义完】再启动（2026-09-02 事故）。
#    原先这行在文件靠前处，线程开跑时 _export_worker 依赖的 _do_export（约 415 行）
#    和 now_iso（约 293 行）都还没被定义，一旦有任务立刻抛
#    `NameError: name '_do_export' is not defined`，任务永远失败。
#    启动动作已移到文件末尾（见「导出 worker 线程启动」处）。


# ───────────────────────────────────────────────────────────────────────────
# 视频 / 关节：预处理架构（2026-08-06 重构）
# 视频与关节时间线由离线脚本 build_episodes.py 一次性从 HDF5 解码为现成文件，
# 落盘于 SMB_QUALITY_CHECK 下的 episodes/<doc>/hdf5/<episode>/ 目录：
#   CameraVideoLeft/Right/Merged.mp4 + JointStatus.txt(25列) + *_timestamp.txt
# Web 端点(/api/video, /api/joints)直接读这些文件，不再运行时实时 ffmpeg 编码。
# ───────────────────────────────────────────────────────────────────────────
# ───────────────────────────────────────────────────────────────────────────
# 标注状态本地存储（CAS 版本号，防多标签自我覆盖）
# ───────────────────────────────────────────────────────────────────────────
# 跨进程文件锁：替换原 threading.Lock()（仅进程内有效，多 worker 下会并发覆盖
# annotations.json）。锁按 doc_id 粒度，不同文档可并行写；同一 doc 跨进程串行。
# 采用 LOCK_NB + 超时重试，避免长阻塞冻结 worker。
_anno_lock_dir = config.DOCUMENTS_DIR / ".locks"
_anno_lock_dir.mkdir(parents=True, exist_ok=True)


@contextmanager
def anno_file_lock(doc_id: str, timeout: float = 5.0):
    lock_path = _anno_lock_dir / f"{doc_id}.lock"
    fd = open(lock_path, "a")
    try:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, OSError):
                if time.time() >= deadline:
                    raise TimeoutError(f"annotations 写锁等待超时: {doc_id}")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fd.close()


def _anno_path(doc_id: str) -> Path:
    return config.DOCUMENTS_DIR / _sanitize(doc_id) / "annotations.json"


def load_annotations(doc_id: str) -> dict:
    p = _anno_path(doc_id)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


class _AnnotationConflict(Exception):
    """mutate_annotations 的 mutator 抛出以中止本次写入并返回 409。"""
    pass


def _write_annotations(doc_id: str, data: dict):
    p = _anno_path(doc_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 原子落盘：先写临时文件再 os.replace，避免写一半崩溃导致 annotations.json 损坏
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def save_annotations(doc_id: str, data: dict):
    """原子写（保留给单调用场景；并发修改请用 mutate_annotations）。"""
    p = _anno_path(doc_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    with anno_file_lock(doc_id):
        _write_annotations(doc_id, data)


def mutate_annotations(doc_id: str, mutator) -> dict:
    """在 anno_file_lock 临界区内 加载→修改→落盘，消除并发覆盖其它 key 的竞态。

    原 load_annotations 在锁外、save_annotations 仅在 write_text 处加锁，
    两并发请求各自持旧快照整体覆盖整个 store → 后写者丢失先写者的 key。
    现把整段临界区收进同一把锁，且用 os.replace 原子落盘。
    """
    with anno_file_lock(doc_id):
        store = load_annotations(doc_id)
        mutator(store)
        _write_annotations(doc_id, store)
    return store


# ───────────────────────────────────────────────────────────────────────────
# episode 数据加载（从 scan_document_dirs.py 生成的 episodes.json）
# ───────────────────────────────────────────────────────────────────────────
# (doc_id -> (mtime, episodes))：避免 /api/video、/api/joints、/api/episodes
# 每次请求都重复解析 episodes.json。缓存键为文件 mtime，scan_document_dirs.py
# 重写 episodes.json 后自动失效，无需额外清缓存。
_doc_episodes_cache: dict[str, tuple[float, list]] = {}


def load_doc_episodes(doc_id: str) -> list:
    """读取指定文档的 episodes 索引（带 mtime 缓存）。"""
    path = config.DOCUMENTS_DIR / _sanitize(doc_id) / "episodes.json"
    if not path.exists():
        return []
    try:
        mtime = path.stat().st_mtime
        cached = _doc_episodes_cache.get(doc_id)
        if cached and cached[0] == mtime:
            return cached[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        eps = data.get("episodes", [])
        _doc_episodes_cache[doc_id] = (mtime, eps)
        return eps
    except Exception:
        return []


def _episode_assets_dir(ep: dict) -> Path:
    """从 episode 的 _h5_rel 反推预处理产物目录。

    _h5_rel 形如 20260729_AF3A-5/hdf5/robot_data_20260729_142938.hdf5
    build_episodes.py 落盘于 SMB_QUALITY_CHECK/episodes/<doc>/hdf5/<stem>/
    """
    rel = ep.get("_h5_rel") if isinstance(ep, dict) else None
    if not rel:
        return None
    p = Path(rel)
    return config.EPISODES_ROOT / p.parent / p.stem


def load_joints_from_txt(ep: dict) -> list:
    """读预处理产物 JointStatus.txt(25列, 空格分隔) + joint_timestamp.txt(绝对 ns)，
    构建前端 drawChart 需要的 [{t, j0..j24}]。无产物则返回 []。
    """
    import numpy as np
    ep_dir = _episode_assets_dir(ep)
    if not ep_dir:
        return []
    jf = ep_dir / "JointStatus.txt"
    tf = ep_dir / "joint_timestamp.txt"
    if not jf.exists():
        return []
    try:
        # gvent 线程池卸载：JointStatus.txt / joint_timestamp.txt 在 gvfs/SMB 上，
        # 同步读是阻塞系统调用；多人并发读关节会占满 worker 事件循环导致整体卡顿。
        # 卸载到线程池后，读 SMB 期间 hub 可切到其他协程（其他用户的请求照常响应）。
        from gevent import get_hub
        hub = get_hub()
        arr = hub.threadpool.spawn(lambda: np.loadtxt(jf, ndmin=2, dtype=float)).get()
    except Exception as e:
        logger.warning("JointStatus.txt 读取失败 %s: %s", jf, e)
        return []
    n = arr.shape[0]
    if n == 0:
        return []
    ts = None
    if tf.exists():
        try:
            ts = hub.threadpool.spawn(lambda: np.loadtxt(tf, ndmin=1, dtype=np.int64)).get()
        except Exception:
            ts = None
    # 关节时间线均匀降采样（每 ~JOINT_DOWNSAMPLE 帧抽 1），防 JSON 过大 / 前端卡顿。
    # 2026-09-03 一度关闭（质检要求逐帧），后回退：3 人并发时全帧 JSON 过重导致卡，
    # 恢复每三抽一（JOINT_DOWNSAMPLE=120 → 465 帧抽成 155 显示点）。
    stride = max(1, n // config.JOINT_DOWNSAMPLE)
    # 关节时间戳是绝对 Unix 纳秒；转为「相对 episode 起点的秒数」，
    # 才能与 <video>.currentTime(0..duration_s) 对齐（否则量级差 1e9，
    # findIdxByTime 恒返 0、进度条/曲线卡帧、点播放键因 currentTime 越界放不出来）。
    # ── (b) 时间戳同源对齐 ──────────────────────────────────────────────
    # 旧逻辑：t = (joint_ts[i]-joint_ts[0])/1e9，关节相对时间；但 <video>.currentTime
    # 的 0 点是相机记录起点，二者在预录(perroll)下差 head_s 秒 → 曲线-视频系统性错位
    # （cam≠joint 的 137/155 集根因）。修复：对每个降采样关节点找「最近相机帧 c*」，
    # 令 t = c*/video_fps，把曲线 x 轴彻底搬到视频时间轴；video_fps =
    # camera_num_frames/camera_duration_s（normal 情况下 = build_episodes 编码 fps）。
    # 需产物 camera_timestamp_abs.txt（绝对 ns，build_episodes 新增；存量用
    # --regen-cam-abs 补写）。无该文件则兜底旧逻辑，保证不回归。
    cam_abs = None
    caf = ep_dir / "camera_timestamp_abs.txt"
    if caf.exists():
        try:
            cam_abs = hub.threadpool.spawn(lambda: np.loadtxt(caf, ndmin=1, dtype=np.int64)).get()
        except Exception:
            cam_abs = None
    _cn = float(ep.get("camera_num_frames", 0) or 0)
    _cd = float(ep.get("camera_duration_s", 0) or 0)
    v_fps = (_cn / _cd) if (_cd > 0 and _cn > 0) else 0.0
    # (b)-harden: 相机有大空洞时视频按「中位帧间隔」稳健时长编码（见 build_one 的 [ts-fix]），
    # 故 v_fps 用 1/median(Δt_cam)，才能与视频自身时间轴精确对齐；干净集差异 ~0.3% 无感。
    if cam_abs is not None and cam_abs.size >= 2:
        _dt = np.diff(np.sort(cam_abs)) / 1e9
        _med = float(np.median(_dt)) if _dt.size else 0.0
        if _med > 0:
            v_fps = 1.0 / _med
    # (b)-harden: 关节窗口与相机窗口完全不重叠（如 172445 整窗错位）→ 最近帧全 clamp 到端点、
    # 曲线塌成竖线；此类是采集异常，回退旧逻辑（至少能摊开），由标注端单独裁决。
    _overlap = (cam_abs is not None and cam_abs.size >= 2 and ts is not None and len(ts) > 0
                and not (ts[-1] < cam_abs[0] or ts[0] > cam_abs[-1]))
    if _overlap and v_fps > 0:
        cam_sorted = np.sort(cam_abs)          # 单调递增
        out = []
        _idx = list(range(0, n, stride))
        if _idx and _idx[-1] != n - 1:
            _idx.append(n - 1)
        for i in _idx:
            jt = float(ts[i])
            pos = int(np.searchsorted(cam_sorted, jt))
            if pos <= 0:
                cstar = 0
            elif pos >= len(cam_sorted):
                cstar = len(cam_sorted) - 1
            else:
                cstar = pos if abs(cam_sorted[pos] - jt) < abs(cam_sorted[pos - 1] - jt) else pos - 1
            t = round(cstar / v_fps, 3)
            row = {"t": t}
            for k in range(arr.shape[1]):
                row[f"j{k}"] = round(float(arr[i, k]), 3)
            out.append(row)
        return out
    # 兜底：无绝对相机时间戳或帧率未知 → 维持旧行为（关节相对时间），保证不回归
    t0 = float(ts[0]) if ts is not None and len(ts) > 0 else 0.0
    out = []
    _idx = list(range(0, n, stride))
    if _idx and _idx[-1] != n - 1:
        _idx.append(n - 1)
    for i in _idx:
        if ts is not None and i < len(ts):
            t = round((float(ts[i]) - t0) / 1e9, 3)
        else:
            t = float(i)
        row = {"t": t}
        for k in range(arr.shape[1]):
            row[f"j{k}"] = round(float(arr[i, k]), 3)
        out.append(row)
    return out


def _merge_annotations(eps: list, annos: dict) -> list:
    """把本地 annotations 合并到 episodes（覆盖 label/note/version）。"""
    for ep in eps:
        ep_id = ep.get("episode_id")
        if ep_id and ep_id in annos:
            a = annos[ep_id]
            ep["label"] = a.get("label", ep.get("label", ""))
            ep["note"] = a.get("note", ep.get("note", ""))
            ep["version"] = a.get("version", ep.get("version", 0))
    return eps


# ───────────────────────────────────────────────────────────────────────────
# 工具：Range 视频流、CSV 写入、SMB 导出
# ───────────────────────────────────────────────────────────────────────────
def _sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _csv_field(v) -> str:
    if v is None:
        return ""
    s = str(v)
    if "," in s or '"' in s or "\n" in s:
        s = '"' + s.replace('"', '""') + '"'
    return s


def _send_range(path: Path, mimetype=None):
    """支持 HTTP Range 的视频流（浏览器拖拽进度依赖）。

    关键修复（health 超时根因）：gvfs/SMB 上的大文件读是阻塞系统调用，
    gevent 不会把普通文件 I/O 异步化；若在 worker 主协程直接 open()+read()，
    并发播放大视频会把 worker 的事件循环占满，导致 /api/health 等端点排队超时。
    改为把阻塞读卸载到 gevent 线程池（hub.threadpool），分块(1MiB)流式返回，
    并在每块之间让出事件循环，使单个大视频播放不再独占 worker。
    """
    from gevent import get_hub, sleep as gsleep
    try:
        import fcntl
    except ImportError:  # Windows 本地仿真无 fcntl
        fcntl = None

    # —— 本地缓存（2026-09-03 快速补救 + 写即预热）：gvfs/SMB 大视频每请求直读会抢
    # SMB 带宽，多人并发看大视频即卡顿。首次/重编码访问把文件拷贝到服务器本地盘
    # （config.BASE_DIR/video_cache），之后从本地读，SMB 仅复制时走一次。同一缓存
    # 逻辑由 video_cache 模块共用：video_encode_worker 编码完「写即预热」即落地本地，
    # 用户首次看即命中，零首屏 SMB。复制/SMB stat/LRU 淘汰均阻塞 IO，卸载到 gevent
    # 线程池避免冻住 worker。
    serve_path = path
    try:
        import video_cache
        hub = get_hub()
        res = hub.threadpool.spawn(
            video_cache.ensure_cached, str(path), config.BASE_DIR
        ).get()
        if res is not None:
            serve_path = Path(res)
    except Exception as e:
        logger.warning("视频本地缓存失败，回退 gvfs 直读: %s", e)
        serve_path = path

    def _blocking_read(fh, start, n):
        fh.seek(start)
        return fh.read(n)

    size = serve_path.stat().st_size
    range_header = request.headers.get("Range")
    start, end, is_range = 0, size - 1, False
    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)", range_header)
        if m:
            # 安全解析：\d* 可匹配空串，int("") 会抛 ValueError；
            # 畸形头（如 "bytes=-100"）直接降级为全量返回而非 500。
            try:
                s = int(m.group(1)) if m.group(1) else 0
            except (ValueError, TypeError):
                s = 0
            try:
                e = int(m.group(2)) if m.group(2) else size - 1
            except (ValueError, TypeError):
                e = size - 1
            # 不可满足的范围（start 越界或 end<start）按 RFC 7233 返 416。
            if s >= size or e < s:
                return Response(
                    "Range Not Satisfiable",
                    416,
                    headers={"Content-Range": f"bytes */{size}"},
                )
            start, end, is_range = s, e, True
    if end >= size:
        end = size - 1
    length = end - start + 1

    hub = get_hub()
    CHUNK = 1 << 20  # 1 MiB

    def gen():
        fh = None
        try:
            fh = open(serve_path, "rb")
            # C：流式播放期加共享锁；淘汰的排他锁(LOCK_EX|LOCK_NB)会跳过正被读的文件，
            # 跨进程（多 gunicorn worker）防“删正在看的视频”导致跳帧。
            if fcntl is not None:
                try:
                    fcntl.flock(fh, fcntl.LOCK_SH)
                except OSError:
                    pass
            pos, remaining = start, length
            while remaining > 0:
                n = CHUNK if remaining > CHUNK else remaining
                # 阻塞 SMB 读在真实 OS 线程里跑，.get() 让出事件循环
                data = hub.threadpool.spawn(_blocking_read, fh, pos, n).get()
                if not data:
                    break
                pos += len(data)
                remaining -= len(data)
                yield data
                gsleep(0)  # 让出事件循环，health 等请求可插入
        finally:
            if fh is not None:
                if fcntl is not None:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass

    resp = Response(
        stream_with_context(gen()),
        206 if is_range else 200,
        mimetype=mimetype or "video/mp4",
    )
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Content-Length"] = length
    if is_range:
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return resp


def _serve_video_accel(src_path):
    """⑤ 视频卸载：经 Caddy X-Accel-Redirect 由 file_server 直接发本地缓存文件。

    仅在请求经过 Caddy 反代（带 X-Forwarded-For）时才返回重定向头；直连 gunicorn
    （无代理，例如本地开发）返回 None，调用方回退到 _send_range 流式吐字节，避免不
    部署 Caddy 时视频损坏。

    后端鉴权已先行完成；文件名 = sha1(src).mp4（纯十六进制），由后端算定，
    客户端无法注入任意路径，无穿越风险。Caddy file_server 原生支持 HTTP Range。
    """
    if not request.headers.get("X-Forwarded-For"):
        return None
    try:
        import video_cache
        from gevent import get_hub
    except ImportError:
        return None
    try:
        local = get_hub().threadpool.spawn(
            video_cache.ensure_cached, str(src_path), config.BASE_DIR
        ).get()
    except Exception as e:  # noqa: BLE001
        logger.warning("视频本地缓存失败，回退流式: %s", e)
        return None
    if not local or not Path(local).exists():
        return None
    resp = Response("", 200)
    resp.headers["X-Accel-Redirect"] = "/" + Path(local).name
    return resp


def _csv_upsert(path: Path, fields: list, row: list, key_field: str = "episode_id"):
    """幂等写一行 CSV：先剔除同 key 的旧行，再写入新行。

    导出任务持久化后，同一 episode 可能因「启动重放 / 多 worker 误抢 / 改标签」
    而被重复导出；而 summary.csv 是给老板用 Excel 看的汇总表，用原来的追加写
    会产生重复行。改为 upsert 后无论导出几次，表里始终只留最新一行。

    SMB 上无法原子替换，故采用「读-过滤-重写」。CSV 每文档最多数百行（几十 KB），
    重写成本可忽略。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    key_idx = fields.index(key_field)
    key_val = str(row[key_idx])

    kept = []
    if path.exists() and path.stat().st_size > 0:
        try:
            with open(path, "r", encoding="utf-8", newline="") as f:
                reader = csv.reader(f)
                next(reader, None)          # 丢弃旧表头（字段名一律以 fields 为准）
                for r in reader:
                    if not r or len(r) <= key_idx:
                        continue
                    if r[key_idx] == key_val:
                        continue            # 剔除同一 episode 的旧行
                    kept.append(r)
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("读取 CSV 失败(%s)，将按新文件重建: %s", path, e)
            kept = []

    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(fields)
        w.writerows(kept)
        w.writerow(["" if v is None else v for v in row])


def _resolve_tagged_by(meta, doc_id, ep_id):
    """确定质检人：优先用入队时捎带的 meta.tagged_by；缺失时回源 annotations.json 的权威 user。

    为什么必须回源：export_tasks 落 sqlite 持久化，meta_json 在【入队那一刻】冻结。
    若代码上线前已有任务入队（老 meta 无 tagged_by），重启后的新 worker 仍会拿冻结的
    老 meta 写出缺字段的 outcome。回源 annotations.json（标注落库时即写入 user）可彻底
    规避这个问题，且对旧任务、新任务都正确。
    """
    tb = (meta or {}).get("tagged_by") or ""
    if tb:
        return tb
    try:
        ann = load_annotations(doc_id) or {}
        return (ann.get(ep_id) or {}).get("user", "") or ""
    except Exception:  # noqa: BLE001
        return ""


def _do_export(doc_id, ep_id, label, note, version, meta):
    """把单回合标注结果异步写到 SMB_QUALITY_CHECK（按 doc_id 分目录）。"""
    base = Path(config.SMB_QUALITY_CHECK)
    if not base.exists():
        logger.warning("SMB_QUALITY_CHECK 不存在: %s，导出失败", base)
        return False
    safe = _sanitize(ep_id)
    safe_doc = _sanitize(doc_id)
    sub = "合格" if label == "pass" else "不合格"

    out_dir = base / "outcome" / safe_doc / sub
    out_dir.mkdir(parents=True, exist_ok=True)

    # 改标签时清理另一子目录旧文件
    for other in ("合格", "不合格"):
        if other == sub:
            continue
        old = base / "outcome" / safe_doc / other / (safe + ".json")
        if old.exists():
            old.unlink()

    record = {
        "collection_id": doc_id,
        "episode_id": ep_id,
        "device_id": meta.get("device_id", ""),
        "collector": meta.get("collector", ""),
        "collection_type_zh": meta.get("collection_type_zh", ""),
        "start_time": meta.get("start_time", ""),
        "duration_s": meta.get("duration_s", ""),
        "num_frames": meta.get("num_frames", ""),
        "hz": meta.get("hz", ""),
        "label": label,
        "note": note,
        "version": version,
        "tagged_by": _resolve_tagged_by(meta, doc_id, ep_id),
        "tagged_at": now_iso(),
    }
    (out_dir / (safe + ".json")).write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 汇总 CSV（老板 Excel 打开）：列名含标注结果/详细任务描述/问题描述
    summary = base / "outcome" / safe_doc / sub / "summary.csv"
    sfields = [
        "exported_at", "episode_id", "collection_id", "device_id", "collector",
        "标注结果", "详细任务描述", "问题描述", "version", "hz", "duration_s", "num_frames",
    ]
    detail = note if label == "pass" else ""
    problem = note if label == "fail" else ""
    row = [
        now_iso(), ep_id, doc_id, meta.get("device_id", ""), meta.get("collector", ""),
        sub, detail, problem, version, meta.get("hz", ""),
        meta.get("duration_s", ""), meta.get("num_frames", ""),
    ]
    _csv_upsert(summary, sfields, row)

    return True


# ───────────────────────────────────────────────────────────────────────────
# 公共
# ───────────────────────────────────────────────────────────────────────────
def _current_user():
    return session.get("user_name"), session.get("sid")


def _is_admin_name(name):
    """name 是否为已注册管理员账号（无论是否已设密码）。"""
    return bool(name) and name in config.ADMIN_ACCOUNTS


def _admin_password_set(name):
    return _is_admin_name(name) and bool(config.ADMIN_ACCOUNTS.get(name))


def check_admin_password(name, password):
    return _admin_password_set(name) and check_password_hash(config.ADMIN_ACCOUNTS[name], password or "")


def _persist_admin_accounts():
    """把当前 ADMIN_ACCOUNTS 的哈希落盘（gitignore 的 admins.secret.json），重启后生效。"""
    import json as _json
    try:
        _json.dump(
            {u: h for u, h in config.ADMIN_ACCOUNTS.items() if h},
            open(config.ADMINS_SECRET_FILE, "w", encoding="utf-8"),
            ensure_ascii=False, indent=2,
        )
    except Exception as e:
        logger.warning("持久化管理员密码失败: %s", e)


def _require_doc_lock():
    """检查当前 session 是否锁定了某个文档，返回 doc_id 或 (None, error_response)。"""
    sid = session.get("sid")
    if not sid:
        return None, (jsonify({"ok": False, "error": "not_logged_in"}), 401)

    doc_id = session.get("current_doc_id")
    if not doc_id:
        return None, (jsonify({"ok": False, "error": "no_document_selected"}), 400)

    lock = db.get_lock_status(doc_id)
    if not lock or lock.get("session_id") != sid:
        return None, (jsonify({"ok": False, "error": "not_locked_by_you"}), 403)
    return doc_id, None


def _require_doc_selected():
    """仅要求「选中了文档」（current_doc_id 或 ?doc=/?doc_id= 参数），不要求登录、不要求编辑锁。

    用于只读查询接口（episodes/joints/video 等）：让未登录 / view_only / 监控台也能量化查看，
    与已 ungated 的 /api/stats、/api/video 行为对齐（只读接口不强制登录）。
    文档来源优先级：session.current_doc_id > ?doc= > ?doc_id=。
    """
    doc_id = session.get("current_doc_id") \
             or request.args.get("doc") or request.args.get("doc_id")
    if not doc_id:
        return None, (jsonify({"ok": False, "error": "no_document_selected"}), 400)
    return doc_id, None


# 心跳写入失败的日志节流（锁竞争窗口内每个请求都会走到 except，不打满日志）
_TOUCH_ERR_LOG_INTERVAL = 30.0  # 秒
_TOUCH_ERR_LOGGED = [0.0]  # 用列表避免 global 声明


@app.before_request
def _touch_session():
    # 跳过静态资源和 favicon，避免无意义的 session 检查开销
    if request.path.startswith("/static/") or request.path == "/favicon.ico":
        return
    sid = session.get("sid")
    if not sid:
        return
    # 以下全部是「尽力而为」的簿记操作（在线名额续期 / 文档锁心跳）。
    # 2026-09-02 事故：sqlite 写锁竞争时 busy_timeout(10s) 用尽会抛
    # OperationalError，未捕获 → 连首页 / 都返 500，整站不可用。
    # 心跳失败只影响"会话何时被判定超时"，绝不该让业务请求失败，故整体吞掉异常。
    # 已踢出的会话若因 db 抖动漏判，下一个请求会补上，不会永久漏踢。
    try:
        if db.is_kicked(sid):
            # 该会话已被「单 session 约束」强制踢出（如另一设备用同名登录）：
            # 返回明确错误码而非静默清空，让前端能弹提示引导用户重新登录。
            logger.warning("[session-forensics] sid=%s user=%s 命中踢出标记 -> 清空会话cookie（请求 %s）",
                           sid, session.get("user_name"), request.path)
            session.clear()
            return jsonify({"ok": False, "error": "session_kicked", "msg": "您的账号已在其他设备登录，请重新登录"}), 401
        db.touch_session(sid)
        db.touch_lock(sid)  # 任何来自已锁定会话的请求都顺带续锁，避免标注时锁超时
    except Exception as e:  # noqa: BLE001
        # 节流打日志：锁竞争窗口内每个请求都会走到这里，不打满日志
        now = time.time()
        if now - _TOUCH_ERR_LOGGED[0] > _TOUCH_ERR_LOG_INTERVAL:
            _TOUCH_ERR_LOGGED[0] = now
            app.logger.warning("session 心跳写入失败（已忽略，不影响本次请求）: %s", e)


# ───────────────────────────────────────────────────────────────────────────
# P0 路由
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    user_name = (data.get("user_name") or "").strip()
    password = data.get("password") or ""
    if not user_name:
        return jsonify({"ok": False, "error": "user_name required"}), 400

    is_admin = _is_admin_name(user_name)
    cur_sid = session.get("sid")

    if is_admin:
        # 管理员账户：必须密码认证
        stored = config.ADMIN_ACCOUNTS.get(user_name)
        if not stored:
            # 预注册但未设密码：引导本人去设密码（不建会话）
            return jsonify({"ok": True, "need_set_password": True, "user_name": user_name})
        if not check_password_hash(stored, password):
            return jsonify({"ok": False, "error": "invalid_password"}), 401
        # 密码已验证：标记管理员已认证（_require_admin / /api/me 据此放行），并豁免单 session 约束复用已有会话
        session["authed_admin"] = True
        existing = db.get_active_session_for_user(user_name)
        if existing:
            session["sid"] = existing
            session["user_name"] = user_name
            db.touch_session(existing)
            return jsonify({"ok": True, "session_id": existing, "user_name": user_name, "is_admin": True})
    else:
        # 非管理员：单 session 约束（e5b5a8e 已修复 None==None 误判）。
        # 若该用户名已有「其他」活跃会话，踢掉前一个（释放其文档锁），
        # 避免一人用同名在多处同时操作/抢占文档。
        old_sid = db.get_active_session_for_user(user_name)
        if old_sid and old_sid != cur_sid:
            db.force_logout(old_sid)
        elif old_sid is not None and old_sid == cur_sid:
            # 同一浏览器刷新页面：复用当前会话，不新建、不踢
            db.touch_session(cur_sid)
            return jsonify({"ok": True, "session_id": cur_sid, "user_name": user_name, "is_admin": False})

    # 在线浏览人数上限（MAX_VIEWERS 可配，默认 500）
    if db.count_active_sessions() >= config.MAX_VIEWERS:
        return jsonify({"ok": False, "error": "max_viewers_reached"}), 429

    sid = db.create_session(user_name)
    session["sid"] = sid
    session["user_name"] = user_name
    return jsonify({"ok": True, "session_id": sid, "user_name": user_name, "is_admin": is_admin})


@app.route("/api/logout", methods=["POST"])
def logout():
    sid = session.get("sid")
    logger.warning("[session-forensics] /api/logout 主动登出 sid=%r user=%r", sid, session.get("user_name"))
    if sid:
        locks = db.get_lock_status()
        for doc_id, info in locks.items():
            if info.get("session_id") == sid:
                db.release_lock(doc_id, sid)
        db.unkick(sid)
        session.clear()
    return jsonify({"ok": True})


@app.route("/api/documents")
def list_documents():
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    index_path = config.DOCUMENTS_DIR / "index.json"
    docs = []
    if index_path.exists():
        docs = json.loads(index_path.read_text(encoding="utf-8")).get("documents", [])
    _hidden = getattr(config, "HIDDEN_DOC_PREFIXES", ())
    if _hidden:  # 已处理完毕的批次（如 202607xx 七月批）不在网页文档列表显示，数据保留
        docs = [d for d in docs if not str(d.get("doc_id", "")).startswith(_hidden)]

    locks = db.get_lock_status()
    sid = session.get("sid")
    for d in docs:
        lock = locks.get(d["doc_id"])
        d["locked_by"] = lock["locked_by"] if lock else None
        d["locked_by_me"] = bool(lock and lock.get("session_id") == sid)
    return jsonify({"ok": True, "documents": docs})


@app.route("/api/documents/<doc_id>/lock", methods=["POST"])
def lock_document(doc_id):
    user_name, sid = _current_user()
    if not sid or not user_name:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    ok, msg = db.acquire_lock(doc_id, sid, user_name)
    if ok:
        session["current_doc_id"] = doc_id
        session["view_only"] = False
        return jsonify({"ok": True, "status": msg}), 200
    # 会话空闲超时：sessions 表记录已被 cleanup_stale 删除，acquire_lock 返回
    # session_not_found。前端据此弹"登录超时被强制清退，请重新登录"并跳登录页。
    if msg == "session_not_found":
        logger.warning("[session-forensics] /lock session_not_found -> 清空会话cookie（doc=%s sid=%r）", doc_id, sid)
        session.clear()
        return jsonify({"ok": False, "error": "session_expired",
                        "msg": "登录超时被强制清退，请重新登录"}), 401
    code = 409
    return jsonify({"ok": False, "status": msg}), code


@app.route("/api/documents/<doc_id>/select", methods=["POST"])
def select_document(doc_id):
    """只读查看：选中文档但不抢编辑锁（设置 current_doc_id + view_only）。

    与 lock_document 解耦——未抢锁者也能量化查看 episodes / 关节 / 视频。
    """
    user_name, sid = _current_user()
    if not sid or not user_name:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    session["current_doc_id"] = doc_id
    session["view_only"] = True
    return jsonify({"ok": True, "doc_id": doc_id, "view_only": True})


@app.route("/api/documents/<doc_id>/release", methods=["POST"])
def release_document(doc_id):
    _, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    ok, msg = db.release_lock(doc_id, sid)
    if ok and session.get("current_doc_id") == doc_id:
        session.pop("current_doc_id", None)
        session.pop("view_only", None)
    code = 200 if ok else 403
    return jsonify({"ok": ok, "status": msg}), code


@app.route("/api/documents/<doc_id>/admin-unlock", methods=["POST"])
def admin_unlock_document(doc_id):
    """管理员强制解除某文档的编辑锁（清僵局用）。

    场景：持锁会话已死但未到心跳超时、或锁被他人占用导致本页只读，
    管理员在标注页点「管理员接管」按钮 → 先强制解锁 → 再立即 /lock 接管。
    仅 authed_admin 会话可调用；无论持锁者是谁直接删 document_locks 行。
    被解锁者下次提交标注会因失去锁被拒，属预期行为（锁本来就是独占语义）。
    """
    ok, err = _require_admin()
    if not ok:
        return err
    _, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    had_lock, prev_holder = db.force_release_lock(doc_id)
    return jsonify({"ok": True, "status": "released" if had_lock else "not_locked",
                    "prev_holder": prev_holder})


# ───────────────────────────────────────────────────────────────────────────
# 协作分配：多人并发质检同一文档的不同子集（K≤6）
# ───────────────────────────────────────────────────────────────────────────
MAX_ASSIGN_PEOPLE = 6


def _doc_keyframe_ids(doc_id):
    """该文档已导出 Keyframes JSON 的 episode_id 集合（口径同 /api/frame/exported-list：
    扫 Keyframes/<doc>/*.json 按内容 episode_id 匹配，兼容旧命名）。协作「按选择回合」的
    seg/none 过滤依赖它，与标注页「已记录片段/未判定」筛选口径一致。"""
    safe_doc = re.sub(r"[^A-Za-z0-9_\-]", "_", str(doc_id))
    out_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / safe_doc
    ids = set()
    if out_dir.is_dir():
        for fpath in out_dir.glob("*.json"):
            try:
                data = json.loads(fpath.read_text(encoding="utf-8"))
                eid = data.get("episode_id")
                if eid:
                    ids.add(eid)
            except Exception:
                continue
    return ids


@app.route("/api/documents/<doc_id>/assign", methods=["POST"])
def assign_document(doc_id):
    """发起协作分配：从可分配池中按 N 条均分为 K 段，发起者自动认领 slot 0。

    scope（协作分类，2026-10-12 起）：
      pending=仅未质检回合（默认，向后兼容）；all=全部回合（含已质检可重标）；
      custom=按选择回合：label_filter（all=全部标注 / seg=已记录片段 / fail=无可用片段 /
      none=未判定，口径同标注页筛选条）+ start~end（1-based 闭区间条号，按
      (start_time, episode_id) 正序 = 页面页号；end 超界自动收敛到池尾），
      切片按正序直接均分 K 段（不再倒序）。
    """
    user_name, sid = _current_user()
    if not sid or not user_name:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401

    data = request.get_json(silent=True) or {}
    try:
        n = int(data.get("n") or 0)
        k = int(data.get("k") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_params"}), 400
    # 协作分类：pending=仅未质检回合（默认，向后兼容）；all=全部回合（含已质检，可重标）；
    # custom=按选择回合（label_filter + start~end，见 docstring）
    scope = data.get("scope") or "pending"
    if scope not in ("pending", "all", "custom"):
        return jsonify({"ok": False, "error": "invalid_params",
                        "message": "scope 需为 pending（按未完成回合）/ all（按全部回合）/ custom（按选择回合）"}), 400
    lf = r_start = r_end = None
    if scope == "custom":
        lf = data.get("label_filter") or "all"
        if lf not in ("all", "seg", "fail", "none"):
            return jsonify({"ok": False, "error": "invalid_params",
                            "message": "label_filter 需为 all（全部标注）/ seg（已记录片段）/ fail（无可用片段）/ none（未判定）"}), 400
        try:
            r_start = int(data.get("start"))
            r_end = int(data.get("end"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "invalid_params",
                            "message": "start/end 需为整数条号，如 80~300"}), 400
        if r_start < 1 or r_end < r_start:
            return jsonify({"ok": False, "error": "invalid_params",
                            "message": "范围需 start>=1 且 start<=end，如 80~300"}), 400
    if k < 1 or k > MAX_ASSIGN_PEOPLE:
        return jsonify({"ok": False, "error": "k_out_of_range",
                        "message": f"接口数 K 需在 1-{MAX_ASSIGN_PEOPLE} 之间"}), 400

    eps = load_doc_episodes(doc_id)
    annos = load_annotations(doc_id)
    total = len(eps)
    # 分配池：scope=pending 取未质检（无 label）回合；scope=all 取全部回合（含已质检，可重标）；
    # scope=custom 按 label_filter 过滤后取条号区间切片（正序=页面页号，切片不再倒序）
    if scope == "all":
        assignable = list(eps)
    elif scope == "custom":
        kf_ids = _doc_keyframe_ids(doc_id)
        def _match_lf(e):
            eid = e.get("episode_id")
            lab = (annos.get(eid) or {}).get("label")
            if lf == "fail":
                return lab == "fail"
            if lf == "seg":
                return (eid in kf_ids) and lab != "fail"
            if lf == "none":
                return (lab != "fail") and (eid not in kf_ids)
            return True   # all
        flt = [e for e in sorted(eps, key=lambda e: (e.get("start_time") or "", e.get("episode_id") or ""))
               if _match_lf(e)]
        assignable = flt[r_start - 1:min(r_end, len(flt))]
    else:
        assignable = [
            e for e in eps
            if not ((annos.get(e.get("episode_id")) or {}).get("label"))
        ]
        assignable.sort(key=lambda e: (e.get("start_time") or "", e.get("episode_id") or ""), reverse=True)
    assignable_count = len(assignable)

    if n < 1:
        n = assignable_count
    n = min(n, assignable_count)  # 超过可分配数则按可分配数切分
    if n == 0:
        msg = ("该文档没有任何回合，无法发起分配" if scope == "all"
               else "该范围没有命中任何回合，请调整标注状态或条号范围" if scope == "custom"
               else "该文档已无未质检回合，可改选「按全部回合」重新发起")
        return jsonify({"ok": False, "error": "no_assignable", "message": msg}), 409
    # K 不能超过段数（空段无意义）
    k = min(k, n)

    ids = [e.get("episode_id") for e in assignable[:n]]
    base, rem = divmod(n, k)
    slots, pos = [], 0
    for i in range(k):
        sz = base + (1 if i < rem else 0)  # 余数给前段
        slots.append({"episode_ids": ids[pos:pos + sz],
                      "claimed_by": None, "claimed_name": None,
                      "claimed_at": None, "last_qc_at": None, "expires_at": None})
        pos += sz

    db.upsert_assignment(doc_id, user_name, n, k, slots)
    my_slot, err = db.claim_slot(doc_id, sid, user_name, slot_index=0)
    if err:
        # 发起者占 slot 0 理论上不会失败
        return jsonify({"ok": False, "error": err}), 500
    session["current_doc_id"] = doc_id
    session["view_only"] = False
    session["assignment_slot"] = my_slot
    qc_done = total - assignable_count
    return jsonify({"ok": True, "doc_id": doc_id, "n": n, "k": k, "scope": scope,
                    "my_slot": my_slot, "total": total,
                    "qc_done": qc_done, "assignable": assignable_count,
                    # 剥掉 slots 内的私有标记(_ever_claimed/_auto_clear_since)，只回前端已知键
                    "slots": [{k: v for k, v in s.items() if not k.startswith("_")} for s in slots]})


@app.route("/api/documents/<doc_id>/claim", methods=["POST"])
def claim_document(doc_id):
    """加入已有协作任务：选择并认领指定 slot；同一人只能持有一段。"""
    user_name, sid = _current_user()
    if not sid or not user_name:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    asg = db.get_assignment(doc_id)
    if not asg:
        return jsonify({"ok": False, "error": "no_assignment",
                        "message": "该文档暂无协作分配任务，请走独占标注或先发起分配"}), 409

    # 惰性释放过期 slot（空闲段释放给他人认领；协作任务本身常驻，不自动清除）
    db.release_expired_slots(doc_id)

    data = request.get_json(silent=True) or {}
    slot_index = data.get("slot_index")
    if slot_index is not None:
        try:
            slot_index = int(slot_index)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "invalid_slot_index"}), 400

    my_slot, err = db.claim_slot(doc_id, sid, user_name, slot_index=slot_index)
    if err == "already_claimed":
        # claim_slot 已按 sid 或 user_name 命中并返回当前持有段索引，前端可直接进入。
        # 会话可能被 /select（只读查看）置成 view_only=True，重进协作页时必须恢复编辑权，
        # 否则持段者提交标注会 403 view_only_cannot_annotate。
        session["current_doc_id"] = doc_id
        session["view_only"] = False
        session["assignment_slot"] = my_slot
        return jsonify({"ok": True, "doc_id": doc_id, "my_slot": my_slot,
                        "already": True, "n": asg["n_allocated"], "k": asg["k_slots"]}), 200
    if err == "full":
        return jsonify({"ok": False, "error": "full",
                        "message": "该任务段已领满，当前仅可只读查看"}), 409
    if err:
        return jsonify({"ok": False, "error": err,
                        "message": f"认领失败：{err}"}), 409

    session["current_doc_id"] = doc_id
    session["view_only"] = False
    session["assignment_slot"] = my_slot
    return jsonify({"ok": True, "doc_id": doc_id, "my_slot": my_slot,
                    "full": False, "n": asg["n_allocated"], "k": asg["k_slots"]})


@app.route("/api/documents/<doc_id>/release-slot", methods=["POST"])
def release_assignment_slot(doc_id):
    """当前用户手动释放自己持有的 slot（退出协作段）。"""
    user_name, sid = _current_user()
    if not sid or not user_name:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    asg = db.get_assignment(doc_id)
    if not asg:
        return jsonify({"ok": False, "error": "no_assignment"}), 409
    released_idx = db.release_user_slot(doc_id, sid, user_name)
    if released_idx is None:
        return jsonify({"ok": False, "error": "not_claimed",
                        "message": "你当前没有认领该文档的段"}), 409
    # 协作任务常驻：手动释放段不触发整任务清除，仅该段空闲供他人认领
    if session.get("current_doc_id") == doc_id:
        session.pop("assignment_slot", None)
        session["view_only"] = True
    return jsonify({"ok": True, "released_slot": released_idx,
                    "auto_cleared": False})


@app.route("/api/documents/<doc_id>/end-assignment", methods=["POST"])
def end_assignment(doc_id):
    """发起者或管理员显式结束协作分配：清除任务，所有人回到独占标注模式。"""
    user_name, sid = _current_user()
    if not sid or not user_name:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    asg = db.get_assignment(doc_id)
    if not asg:
        return jsonify({"ok": False, "error": "no_assignment",
                        "message": "该文档当前没有进行中的协作任务"}), 409
    if user_name != asg["creator"] and not _is_admin_name(user_name):
        return jsonify({"ok": False, "error": "forbidden",
                        "message": "仅协作发起者或管理员可结束协作"}), 403
    db.clear_assignment(doc_id)
    if session.get("current_doc_id") == doc_id:
        session.pop("assignment_slot", None)
        session["view_only"] = True
    return jsonify({"ok": True})


@app.route("/api/documents/<doc_id>/admin-release-slot", methods=["POST"])
def admin_release_slot(doc_id):
    """管理员强制释放指定协作段：被占用（未点释放就关页/后退）的接口立即回到可领取池。

    仅管理员可调用；被释放者已提交的标注不受影响，仅清除段占用。
    """
    user_name, sid = _current_user()
    if not sid or not user_name:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    if not _is_admin_name(user_name):
        return jsonify({"ok": False, "error": "forbidden",
                        "message": "仅管理员可强制释放接口"}), 403
    data = request.get_json(silent=True) or {}
    try:
        slot_index = int(data.get("slot_index"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "slot_index required"}), 400
    if not db.get_assignment(doc_id):
        return jsonify({"ok": False, "error": "no_assignment",
                        "message": "该文档当前没有进行中的协作任务"}), 409
    ok = db.release_slot(doc_id, slot_index)
    return jsonify({"ok": bool(ok)}), (200 if ok else 400)


@app.route("/api/documents/<doc_id>/my-assignment")
def my_assignment(doc_id):
    """前端拉取自己在当前文档的协作状态（槽位/进度/谁认领了哪段）。"""
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    asg = db.get_assignment(doc_id)
    if not asg:
        eps = load_doc_episodes(doc_id)
        annos = load_annotations(doc_id)
        total = len(eps)
        qc_done = sum(1 for e in eps if (annos.get(e.get("episode_id")) or {}).get("label"))
        return jsonify({"ok": True, "has_assignment": False,
                        "total": total, "qc_done": qc_done,
                        "assignable": total - qc_done})

    db.release_expired_slots(doc_id)  # 仅释放超时空闲段，协作任务本身常驻（不自动清）
    asg = db.get_assignment(doc_id)  # 重新读取释放后的状态

    eps = load_doc_episodes(doc_id)
    annos = load_annotations(doc_id)
    total = len(eps)
    qc_done = sum(1 for e in eps if (annos.get(e.get("episode_id")) or {}).get("label"))
    assignable = total - qc_done

    my_slot = session.get("assignment_slot")
    slot_ids = []
    if my_slot is not None and 0 <= my_slot < len(asg["slots"]):
        slot_ids = asg["slots"][my_slot]["episode_ids"]
    done = sum(1 for eid in slot_ids if (annos.get(eid) or {}).get("label"))

    slots_public = []
    for i, s in enumerate(asg["slots"]):
        slots_public.append({
            "index": i,
            "episode_ids": s.get("episode_ids", []),
            "count": len(s.get("episode_ids", [])),
            "claimed_by": s.get("claimed_by"),
            "claimed_name": s.get("claimed_name"),
            "is_mine": s.get("claimed_by") == sid,
        })

    return jsonify({
        "ok": True, "has_assignment": True, "my_slot": my_slot,
        "total": total, "qc_done": qc_done, "assignable": assignable,
        "n": asg["n_allocated"], "k": asg["k_slots"],
        "slot_total": len(slot_ids), "slot_done": done,
        "slots": slots_public,
        # 供前端判断「结束协作」按钮可见性（仅发起者/管理员可结束）
        "initiator": asg["creator"],
        "is_admin": bool(_is_admin_name(user_name)),
        "is_initiator": user_name == asg["creator"],
    })


@app.route("/api/heartbeat", methods=["POST"])
def heartbeat():
    user_name, sid = _current_user()
    if sid:
        # 一个事务同时续「在线名额」和「自己持有的文档锁」。
        # 原实现拉全表锁再逐个 acquire_lock 续期，500 并发下是最重的写放大点。
        db.touch_session_and_lock(sid)
        # 协作：周期性释放该文档超时空闲段 + 续命当前用户持有的段
        # （看视频/思考中由心跳续命，避免正常 QC 被 ASSIGNMENT_TIMEOUT 误释放）
        data = request.get_json(silent=True) or {}
        doc_id = data.get("doc_id") or session.get("current_doc_id")
        if doc_id:
            db.release_expired_slots(doc_id)
            db.touch_my_slot(doc_id, sid)
    return jsonify({"ok": True})


# ───────────────────────────────────────────────────────────────────────────
# P1 路由：兼容原 dashboard 的数据接口
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/episodes")
def api_episodes():
    """兼容原 dashboard：查询当前文档的 episodes（只读，免编辑锁）。"""
    doc_id, err = _require_doc_selected()
    if err:
        return err

    start_str = request.args.get("start", "1970-01-01T00:00")
    end_str = request.args.get("end", "2099-12-31T23:59")
    collection_type = request.args.get("type") or None

    try:
        start = datetime.fromisoformat(start_str)
        end = datetime.fromisoformat(end_str)
    except Exception:
        return jsonify({"error": "invalid time format"}), 400
    if end < start:
        return jsonify({"error": "end before start"}), 400

    eps = load_doc_episodes(doc_id)
    annos = load_annotations(doc_id)
    eps = _merge_annotations(eps, annos)

    rows = []
    for ep in eps:
        if collection_type and ep.get("collection_type") != collection_type:
            continue
        try:
            ep_start = datetime.fromisoformat(ep.get("start_time") or "")
        except Exception:
            continue
        if not (start <= ep_start <= end):
            continue
        rows.append(ep)

    rows.sort(key=lambda r: (r.get("start_time") or "", r.get("episode_id") or ""))

    # 协作分配过滤：有分配任务时仅返回分配池内的 episode（纯读，绝不改写协作状态）
    _, sid = _current_user()
    asg = db.get_assignment(doc_id) if sid else None
    if asg:
        allocated = set()
        for s in asg["slots"]:
            allocated.update(s.get("episode_ids", []))
        my_slot = None
        for i, s in enumerate(asg["slots"]):
            if s.get("claimed_by") == sid:
                my_slot = i
                break
        if my_slot is not None:
            allowed = set(asg["slots"][my_slot].get("episode_ids", []))
        else:
            # 未领取者可见全部分配池（只读），前端据此禁用编辑
            allowed = allocated
        rows = [e for e in rows if e["episode_id"] in allowed]

    return jsonify({
        "start": start_str, "end": end_str, "type": collection_type,
        "count": len(rows), "episodes": rows,
    })


@app.route("/api/stats")
def api_stats():
    """文档统计快照（监控台用，无需编辑锁）。

    对齐 8090 监控台前端(cloud_deploy/dashboard.html)消费的 schema：
    - totals.{machines,collections,episodes,frames}
    - by_type[type] = {n_collections,total_episodes,total_frames,avg_hz,sessions[]}
    - machines[] = {device_id,device_name,collectors,n_collections,n_episodes,
                    total_frames,last_active,active}
    8000 的 HDF5 扫描是 1 文件=1 episode(collection_id==episode_id 1:1)，
    故 session 即 episode，每 session n_episodes=1；quality_status 按
    标注 label 非空映射为"已判定"，否则"待判定"。
    """
    # 去锁：监控台只读，靠 ?doc= 参数定位文档；fallback 到当前会话选中的文档
    doc_id = request.args.get("doc") or request.args.get("doc_id") \
             or session.get("current_doc_id")
    if not doc_id:
        return jsonify({"error": "doc required"}), 400

    eps = load_doc_episodes(doc_id)
    annos = load_annotations(doc_id)
    eps = _merge_annotations(eps, annos)

    total = len(eps)
    total_frames = 0
    sessions = []
    by_type = {}
    machines = {}

    for ep in eps:
        st = ep.get("start_time") or ""
        dur = ep.get("duration_s") or 0
        nframes = ep.get("num_frames", 0) or 0
        hz = ep.get("hz", 0) or 0
        label = (ep.get("label") or "").strip()
        quality_status = "已判定" if label else "待判定"
        dev = ep.get("device_id") or "未知"
        dev_name = ep.get("device_name", "") or dev
        collector = (ep.get("collector") or "").strip()
        t = ep.get("collection_type_zh") or ep.get("collection_type") or "未知"

        sess = {
            "collection_id": ep.get("collection_id"),
            "collector": collector,
            "device_id": dev,
            "device_name": dev_name,
            "start_time": st,
            "end_time": "",          # 8000 无 end_time 字段，前端表格未使用
            "wall_seconds": dur,
            "quality_status": quality_status,
            "n_episodes": 1,
            "total_frames": nframes,
            "avg_hz": hz,
        }
        sessions.append(sess)
        total_frames += nframes

        # by_type 聚合（按采集类型）
        b = by_type.setdefault(t, {
            "n_collections": 0, "total_episodes": 0,
            "total_frames": 0, "hz_sum": 0.0, "sessions": [],
        })
        b["n_collections"] += 1
        b["total_episodes"] += 1
        b["total_frames"] += nframes
        b["hz_sum"] += hz
        b["sessions"].append(sess)

        # machines 聚合（按设备）
        m = machines.setdefault(dev, {
            "device_id": dev, "device_name": dev_name,
            "collectors": set(), "n_collections": 0,
            "n_episodes": 0, "total_frames": 0, "last_active": "",
        })
        if collector:
            m["collectors"].add(collector)
        m["n_collections"] += 1
        m["n_episodes"] += 1
        m["total_frames"] += nframes
        if st and (not m["last_active"] or st > m["last_active"]):
            m["last_active"] = st

    # by_type: 算平均 Hz，清理内部累加字段
    for b in by_type.values():
        b["avg_hz"] = round(b["hz_sum"] / b["n_collections"], 2) if b["n_collections"] else 0
        del b["hz_sum"]
    # machines: 后处理（collectors 排序、离线模式 active 恒 False）
    machine_list = []
    for m in machines.values():
        m["collectors"] = sorted(m["collectors"])
        m["active"] = False  # 8000 离线批量模式无"采集中"概念
        machine_list.append(m)
    machine_list.sort(key=lambda x: x["device_id"])

    return jsonify({
        "server_started": datetime.now().isoformat(timespec="seconds"),
        "doc_id": doc_id,
        "totals": {
            "machines": len(machine_list),
            "collections": total,   # 8000 1:1，collection 数=episode 数
            "episodes": total,
            "frames": total_frames,
        },
        "machines": machine_list,
        "by_type": by_type,
    })


@app.route("/api/joints/<collection_id>/<episode_id>")
def api_joints(collection_id, episode_id):
    """兼容原 dashboard：返回单回合关节时间线。

    注意：collection_id 是 state.json 里真实的 episode 级 ID（如 AF2A-11_data_1_episode120），
    与 doc_id（20260724_AF2A-11）不同，因此只按 episode_id 在本文档内查找，不做 doc==collection 强校验。
    """
    doc_id, err = _require_doc_selected()
    if err:
        return err

    eps = load_doc_episodes(doc_id)
    ep = next((e for e in eps if e.get("episode_id") == episode_id), None)
    if not ep:
        return jsonify({"error": "episode not found"}), 404

    # 优先用内联 joints；新文档（HDF5 来源）读预处理产物 JointStatus.txt
    joints = ep.get("joints") or []
    if not joints and ep.get("_h5_rel"):
        joints = load_joints_from_txt(ep)

    return jsonify({
        "collection_id": collection_id,
        "episode_id": episode_id,
        "joints": joints,
    })


# （视频实时编码已移除：见上方"预处理架构"说明；/api/video 改读 episodes/ 下的 mp4）



@app.route("/api/video/<collection_id>/<episode_id>/<side>")
def api_video(collection_id, episode_id, side):
    """视频流，支持 HTTP Range。直读预处理产物 episodes/<doc>/hdf5/<ep>/*.mp4。

    优先级：
      1) 预处理产物 CameraVideo*.mp4（build_episodes.py 落盘，新文档主路径）
      2) 原 imports 目录的 mp4（legacy，如 20260724 旧数据）
    merged 映射 left 相机。未预处理/无录像返回 404 no_recording。
    """
    if side not in ("left", "right", "merged"):
        return jsonify({"ok": False, "error": "invalid side"}), 400

    fname_map = {
        "left": "CameraVideoLeft.mp4",
        "right": "CameraVideoRight.mp4",
        "merged": "CameraVideoMerged.mp4",
    }
    fname = fname_map[side]
    c = _sanitize(collection_id)
    e = _sanitize(episode_id)

    # 1) 预处理产物（build_episodes.py 落盘）
    # 优先 session（进入编辑/只读时设置），其次 ?doc= 参数，最后回退到 URL 路径的 collection_id，
    # 这样视频播放完全不依赖 session 是否存活，与 /api/joints 解耦。
    doc_id = (session.get("current_doc_id")
              or request.args.get("doc")
              or request.args.get("doc_id")
              or collection_id)
    eps = load_doc_episodes(doc_id)
    ep = next((x for x in eps if x.get("episode_id") == episode_id), None)
    ep_dir = _episode_assets_dir(ep) if ep else None
    if ep is None:
        # 2026-10-22 典型案例：源已由 move_typical_case.py 归档到 Typical_case/，
        # episodes.json 条目随之删除 → 旧路径查无条目。回退读归档产物目录。
        cand = (Path(config.EPISODES_ROOT).parent / "Typical_case" / "mp4"
                / c / e / fname)
        if cand.exists() and cand.stat().st_size > 0:
            accel = _serve_video_accel(cand)
            if accel is not None:
                return accel
            return _send_range(cand, mimetype="video/mp4")
    if ep_dir:
        cand = ep_dir / fname
        # 仅当文件存在且非空才喂给浏览器；0 字节/截断的坏文件跳过，避免 demuxer 错误
        if cand.exists() and cand.stat().st_size > 0:
            accel = _serve_video_accel(cand)
            if accel is not None:
                return accel
            return _send_range(cand, mimetype="video/mp4")
        # build_episodes.py 解码到 0 帧时写 no_recording.txt；干净返 404 让前端显示"无录像"占位，
        # 而不是把 JSON 当视频喂给 <video> 报 DAMUXER_ERROR_COULD_NOT_OPEN
        if (ep_dir / "no_recording.txt").exists():
            return jsonify({"ok": False, "status": "no_recording",
                            "error": "该 episode 无相机录像（0 帧）"}), 404
        # 未预处理（mp4 与 no_recording.txt 都不在）：按需触发后台编码，返回 202 让前端轮询
        # （前端 loadMergedVideo 已支持 202：显示"后台生成中"，4s 重试，上限 40 次）
        try:
            db.enqueue_video_encode(doc_id, episode_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("视频编码入队失败 %s/%s: %s", doc_id, episode_id, e)
        return jsonify({"ok": False, "status": "encoding",
                        "error": "该 episode 正在后台编码，请稍候自动刷新"}), 202

    # 2) legacy imports mp4
    candidates = [
        Path(config.IMPORTS_DIR) / c / e / fname,
        Path(config.IMPORTS_DIR) / c / fname,
        Path(config.IMPORTS_DIR) / e / fname,
    ]
    for cand in candidates:
        if cand.exists() and cand.stat().st_size > 0:
            accel = _serve_video_accel(cand)
            if accel is not None:
                return accel
            return _send_range(cand, mimetype="video/mp4")

    return jsonify({"ok": False, "status": "no_recording",
                    "error": "该 episode 未预处理或无相机录像（请先运行 build_episodes.py --all）"}), 404


@app.route("/api/typical_cases")
def api_typical_cases():
    """典型案例名单：动态扫描 Typical_case/hdf5/ 实际内容（不再用静态 js 快照）。

    返回 {ok, total_docs, total_eps, cases:[{doc, episodes:[ep, ...]}]}，
    doc 与 episodes 均按名称升序。口径＝以 Typical_case/ 目录实际内容为准。
    """
    root = Path(config.EPISODES_ROOT).parent / "Typical_case" / "hdf5"
    cases = []
    if root.is_dir():
        for d in sorted((p for p in root.iterdir() if p.is_dir()),
                       key=lambda x: x.name):
            eps = sorted(p.stem for p in d.glob("*.hdf5"))
            if eps:
                cases.append({"doc": d.name, "episodes": eps})
    return jsonify({"ok": True,
                    "total_docs": len(cases),
                    "total_eps": sum(len(c["episodes"]) for c in cases),
                    "cases": cases})


@app.route("/api/typical_cases/<doc>/<ep>/label")
def api_typical_case_label(doc, ep):
    """典型案例的标注 json（含 valid_segment / label），供回放页画时间轴。"""
    c, e = _sanitize(doc), _sanitize(ep)
    p = Path(config.EPISODES_ROOT).parent / "Typical_case" / "label" / c / (e + ".json")
    if not p.exists():
        return jsonify({"ok": False, "error": "no_label"}), 404
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return jsonify({"ok": False, "error": "bad_json"}), 500
    return jsonify({"ok": True,
                    "valid_segment": d.get("valid_segment") or [],
                    "label": d.get("label") or [],
                    "total_frames": d.get("total_frames"),
                    "fps": d.get("fps")})


@app.route("/api/typical_cases/<doc>/<ep>/thumb")
def api_typical_case_thumb(doc, ep):
    """典型案例封面缩略图：从 Typical_case/mp4/<doc>/<ep>/CameraVideoMerged.mp4 抽一帧，
    缓存到 Typical_case/thumb/<doc>/<ep>.jpg（首次生成，之后直读）。

    无视频 / 抽帧失败返回 404，前端显示占位块（不显示破图）。
    """
    import subprocess as _sp
    c, e = _sanitize(doc), _sanitize(ep)
    base = Path(config.EPISODES_ROOT).parent / "Typical_case"
    thumb = base / "thumb" / c / (e + ".jpg")
    if thumb.exists() and thumb.stat().st_size > 0:
        return send_file(str(thumb), mimetype="image/jpeg")
    src = base / "mp4" / c / e / "CameraVideoMerged.mp4"
    if not src.exists() or src.stat().st_size == 0:
        return jsonify({"ok": False, "error": "no_video"}), 404
    try:
        thumb.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["ffmpeg", "-y", "-ss", "0.5", "-i", str(src),
               "-frames:v", "1", "-q:v", "6", "-vf", "scale=320:-1", str(thumb)]
        r = _sp.run(cmd, capture_output=True, timeout=90)
        if r.returncode != 0 or not thumb.exists() or thumb.stat().st_size == 0:
            return jsonify({"ok": False, "error": "ffmpeg_failed"}), 500
    except Exception as e:  # noqa: BLE001
        logger.warning("缩略图生成失败 %s/%s: %s", c, e, e)
        return jsonify({"ok": False, "error": str(e)}), 500
    return send_file(str(thumb), mimetype="image/jpeg")


# ── 典型案例标签（存 Typical_case/tags.json，跨进程 fcntl 锁）──────────────
_TC_TAGS_FILE = Path(config.EPISODES_ROOT).parent / "Typical_case" / "tags.json"


def _tc_tags_read():
    """读全量标签映射 {"doc/ep": [tag, ...]}。

    ⚠️ 2026-10-28 加固（数据销毁级陷阱修复）：原实现是
       「文件不存在/读失败/JSON 损坏 → 一律 return {}」。那个静默降级很致命：
       读失败返回 {} → 上层 read-modify-write 把它当"完整库"写回 →
       **全部历史标签被覆盖成只剩新加的那一条，且全程零报错**。
       现在改为：
         · 文件真的不存在 → {}（首次使用，合法）
         · 读取失败 / 空文件 / JSON 损坏 / 顶层非 dict → 抛异常
       由调用方【拒绝写入】，保证坏数据永远不会被空集合覆盖。
    """
    try:
        txt = _TC_TAGS_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}                                   # 首次使用：合法空库
    except OSError as e:
        raise RuntimeError("读取 tags.json 失败（gvfs/SMB 暂态错误）: %s" % e)
    if not txt.strip():
        raise RuntimeError("tags.json 是空文件（疑似上次写入损坏）")
    d = json.loads(txt)                             # 损坏 → JSONDecodeError（向上抛）
    if not isinstance(d, dict):
        raise ValueError("tags.json 顶层不是 dict（疑似损坏）")
    return d


def _tc_tags_write(data):
    """写 tags.json。**调用方必须已持有 .lock 的排它锁**（见 api_typical_case_set_tags）。

    ⚠️ 2026-10-28 加固：
       ① 原实现在本函数内部再开一次 .lock 并 flock(LOCK_EX) → 同进程两个不同 fd
          对同一文件加排它锁：本地 fs 上会 EDEADLK，gvfs 上取决于 FUSE 是否实现
          setlk → 行为不确定。改为【锁只由调用方持有】，本函数不再重复加锁。
       ② 写前备份成 tags.json.bak（可人工还原）；不用 shutil.copy2——
          它末尾 copystat 会 chmod，gvfs 不支持 chmod → ENOTSUP。
       ③ 写后重读校验：防 gvfs 上 os.replace 产生空/坏文件而无人察觉。
    """
    _TC_TAGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    # ① 写前备份（字节级复制，不碰权限位）
    try:
        if _TC_TAGS_FILE.exists():
            with open(str(_TC_TAGS_FILE) + ".bak", "wb") as bf:
                bf.write(_TC_TAGS_FILE.read_bytes())
    except OSError as e:
        logger.warning("备份 tags.json 失败（不阻断写入）: %s", e)
    # ② 原子写：临时文件 + replace
    tmp = str(_TC_TAGS_FILE) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, str(_TC_TAGS_FILE))
    # ③ 写后校验
    chk = json.loads(_TC_TAGS_FILE.read_text(encoding="utf-8"))
    if not isinstance(chk, dict):
        raise RuntimeError("tags.json 写后校验失败（顶层不是 dict），已保留 .bak 备份")


@app.route("/api/typical_cases/tags")
def api_typical_case_tags():
    """全量标签映射 + 去重标签列表（供前端筛选下拉与标签云）。只读，不强制登录。"""
    try:
        tags = _tc_tags_read()
    except Exception as e:
        # ⚠️ 2026-10-28：读取失败必须【如实报错】，不能返回空 tags——
        #    否则前端会把"服务端坏了"显示成"你一个标签都没有"。
        logger.warning("读取 typical_case tags 失败: %s", e)
        return jsonify({"ok": False, "error": "read_failed: %s" % e,
                        "tags": {}, "all": []}), 500
    all_tags = sorted({t for v in tags.values() for t in v})
    return jsonify({"ok": True, "tags": tags, "all": all_tags})


@app.route("/api/typical_cases/<doc>/<ep>/tags", methods=["POST"])
def api_typical_case_set_tags(doc, ep):
    """设置（全量替换）某 ep 的标签。需登录且非 view_only（与打标注同权限）。"""
    user = session.get("user_name")
    if not user:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    if session.get("view_only"):
        return jsonify({"ok": False, "error": "view_only_cannot_tag"}), 403
    body = request.get_json(silent=True) or {}
    raw = body.get("tags")
    if not isinstance(raw, list):
        return jsonify({"ok": False, "error": "tags_must_be_list"}), 400
    tags = []
    for t in raw:
        t = str(t or "").strip()
        if t and t not in tags:
            tags.append(t[:30])
        if len(tags) >= 10:
            break
    k = f"{_sanitize(doc)}/{_sanitize(ep)}"
    lk = open(str(_TC_TAGS_FILE) + ".lock", "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX)
        # ⚠️ 2026-10-28：读取失败必须【拒绝写入】。
        #    旧实现里 _tc_tags_read() 把异常吞成 {}，这里就会把 {} 当完整库写回
        #    → 全部历史标签被清空，且 HTTP 仍返回 200。
        try:
            data = _tc_tags_read()
        except Exception as e:
            logger.error("读取 tags.json 失败，拒绝写入（保护历史标签）: %s", e)
            return jsonify({"ok": False,
                            "error": "read_failed_refuse_write: %s" % e}), 500
        if tags:
            data[k] = tags
        else:
            data.pop(k, None)
        _tc_tags_write(data)
    finally:
        lk.close()
    return jsonify({"ok": True, "key": k, "tags": tags, "by": user})


@app.route("/api/documents/<doc_id>/prewarm_videos", methods=["POST"])
def api_prewarm_videos(doc_id):
    """文档打开即预热：把该文档所有「尚未编译」的 episode 按 dashboard 顺序入队后台编码。

    直接修复「只点了首尾、中间没编 → 看着乱序」：worker 串行消费，从前往后依次填满中间。
    已 done 的 episode 入队为幂等 no-op（enqueue_video_encode 仅对 failed 重新激活）。"""
    d = _sanitize(doc_id)
    eps = load_doc_episodes(d)
    if not eps:
        return jsonify({"ok": False, "error": "文档不存在或无 episode"}), 404
    n = 0
    for ep in eps:  # 保持 dashboard 顺序
        ep_dir = _episode_assets_dir(ep)
        if ep_dir and (ep_dir / "CameraVideoMerged.mp4").exists():
            continue  # 已编，跳过
        try:
            db.enqueue_video_encode(d, ep.get("episode_id"))
            n += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("预热入队失败 %s/%s: %s", d, ep.get("episode_id"), e)
    return jsonify({"ok": True, "enqueued": n})


@app.route("/api/episode/meta", methods=["POST"])
def api_episode_meta():
    """兼容原 dashboard：提交单回合标注（CAS + 后台异步导出）。"""
    # 协作模式：多人并发标同一文档不同子集，不再要求独占锁；只要求登录 + 选中 + 非只读
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    doc_id = session.get("current_doc_id") \
             or request.args.get("doc") or request.args.get("doc_id")
    if not doc_id:
        return jsonify({"ok": False, "error": "no_document_selected"}), 400
    # 只读查看会话禁止提交标注（P④：未抢锁者只能看，不能改）
    if session.get("view_only"):
        return jsonify({"ok": False, "error": "view_only_cannot_annotate"}), 403

    # 协作分配模式下，只有持有 slot 的用户才能编辑
    asg = db.get_assignment(doc_id)
    if asg:
        db.release_expired_slots(doc_id)
        asg = db.get_assignment(doc_id)
        has_slot = any(s.get("claimed_by") == sid for s in asg["slots"])
        if not has_slot:
            return jsonify({"ok": False, "error": "assignment_full",
                            "message": "协作段已满或你未认领，仅可只读查看"}), 403

    data = request.get_json(silent=True) or {}
    collection_id = data.get("collection_id")
    episode_id = data.get("episode_id")
    label = data.get("label")
    note = (data.get("note") or "").strip()
    version = int(data.get("version", 0) or 0)

    if not episode_id:
        return jsonify({"ok": False, "error": "episode_id required"}), 400
    if label not in ("pass", "fail"):
        return jsonify({"ok": False, "error": "invalid label"}), 400
    if not note:
        return jsonify({"ok": False, "error": "note required"}), 400
    # collection_id 是真实 episode 级 ID，与 doc_id 不同，仅校验该 episode 属于本文档
    eps = load_doc_episodes(doc_id)
    ep = next((e for e in eps if e.get("episode_id") == episode_id), None)
    if not ep:
        return jsonify({"ok": False, "error": "episode not found in this doc"}), 404

    # 整段临界区（load→modify→save）收进 anno_file_lock，避免并发覆盖其它 key
    holder = {}
    def _mut(store):
        cur = store.get(episode_id, {})
        if config.ENABLE_EPISODE_CAS and cur.get("version", 0) != version:
            raise _AnnotationConflict(cur.get("version", 0))
        nv = cur.get("version", 0) + 1
        store[episode_id] = {
            "label": label,
            "note": note,
            "version": nv,
            "user": session.get("user_name", ""),
            "tagged_at": datetime.now().isoformat(),
        }
        holder["nv"] = nv

    try:
        mutate_annotations(doc_id, _mut)
    except _AnnotationConflict as e:
        return jsonify({"ok": False, "error": "conflict",
                        "server_version": e.args[0]}), 409
    new_version = holder["nv"]

    # 刷新协作段活跃时间（5 分钟超时释放）
    db.touch_slot_for_episode(doc_id, sid, episode_id)

    # 把 meta 交给后台导出（写 SMB）。任务落 sqlite 持久化，重启/崩溃不丢
    eps = load_doc_episodes(doc_id)
    ep = next((e for e in eps if e.get("episode_id") == episode_id), {})
    ep = dict(ep, tagged_by=session.get("user_name", ""))
    export_queued = True
    try:
        db.enqueue_export(doc_id, episode_id, label, note, new_version, ep)
    except Exception as e:
        # 入队失败不能让标注本身失败：annotations.json 已经写成功了，
        # 导出可以在服务恢复后由「启动重放」或 reexport_outcome.py 补上。
        logger.warning("导出任务入队失败(标注已保存): %s", e)
        export_queued = False
    return jsonify({"ok": True, "version": new_version, "export_queued": export_queued})


@app.route("/api/annotations/upsert", methods=["POST"])
def api_annotations_upsert():
    """离线优先：批量幂等标注写入（CAS + 版本感知 + 冲突返回子集）。

    前端 QCQueue 断网时把标注缓存在 IndexedDB，联网后一次性回放本端点。
    逐条校验：成功则入 synced（带新 version），版本冲突则入 conflicts
    （带 server 当前值供前端强制人工核对），二者互不阻断。
    """
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    doc_id = session.get("current_doc_id") \
             or request.args.get("doc") or request.args.get("doc_id")
    if not doc_id:
        return jsonify({"ok": False, "error": "no_document_selected"}), 400
    # 只读查看会话禁止提交标注
    if session.get("view_only"):
        return jsonify({"ok": False, "error": "view_only_cannot_annotate"}), 403

    # 协作分配：仅持 slot 者可写（整批共享同一 doc）
    asg = db.get_assignment(doc_id)
    if asg:
        db.release_expired_slots(doc_id)
        asg = db.get_assignment(doc_id)
        has_slot = any(s.get("claimed_by") == sid for s in asg["slots"])
        if not has_slot:
            return jsonify({"ok": False, "error": "assignment_full",
                            "message": "协作段已满或你未认领，仅可只读查看"}), 403

    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    if not isinstance(items, list) or not items:
        return jsonify({"ok": False, "error": "items required"}), 400

    eps = load_doc_episodes(doc_id)
    synced, conflicts, to_export = [], [], []
    # 整批在临界区内一次性 load→modify→save，避免逐条写被并发覆盖
    def _mut(store):
        for it in items:
            episode_id = it.get("episode_id")
            label = it.get("label")
            note = (it.get("note") or "").strip()
            version = int(it.get("version", 0) or 0)
            if not episode_id:
                conflicts.append({"episode_id": None, "error": "episode_id required"}); continue
            if label not in ("pass", "fail"):
                conflicts.append({"episode_id": episode_id, "error": "invalid label"}); continue
            if not note:
                conflicts.append({"episode_id": episode_id, "error": "note required"}); continue
            ep = next((e for e in eps if e.get("episode_id") == episode_id), None)
            if not ep:
                conflicts.append({"episode_id": episode_id, "error": "episode not found in this doc"}); continue
            cur = store.get(episode_id, {})
            # CAS：客户端携带的 version 必须与服务端一致，否则视为并发冲突
            if config.ENABLE_EPISODE_CAS and cur.get("version", 0) != version:
                conflicts.append({"episode_id": episode_id, "server_version": cur.get("version", 0),
                                  "server_label": cur.get("label"), "server_note": cur.get("note")})
                continue
            new_version = cur.get("version", 0) + 1
            store[episode_id] = {
                "label": label, "note": note, "version": new_version,
                "user": session.get("user_name", ""), "tagged_at": datetime.now().isoformat(),
            }
            synced.append({"episode_id": episode_id, "version": new_version})
            to_export.append({"episode_id": episode_id, "label": label,
                             "note": note, "version": new_version,
                             "ep": dict(ep, tagged_by=session.get("user_name", ""))})

    mutate_annotations(doc_id, _mut)

    # 导出入队失败不阻断标注本身（annotations.json 已写，可后续重放补导出）
    # 锁外执行，避免持文件锁期间做 DB I/O
    for x in to_export:
        try:
            db.enqueue_export(doc_id, x["episode_id"], x["label"], x["note"], x["version"], x["ep"])
        except Exception as e:
            logger.warning("导出任务入队失败(标注已保存): %s", e)
    return jsonify({"ok": True, "synced": synced, "conflicts": conflicts})


@app.route("/api/frame/export", methods=["POST"])
def api_frame_export():
    """片段导出（C3 格式，2026-09-17 起）：服务端写入 SMB Keyframes 目录。

    服务端在 Path(config.SMB_QUALITY_CHECK)/Keyframes/<doc_id>/ 下生成
    <episode_id>.json（即 HDF5 文件名去 .hdf5 的 stem + .json，与回合名一一对应）
    （覆盖模式：同名 episode 第二次导出直接覆盖第一次，每份 episode 只保留一份）。

    C4 结构（2026-09-17 起）：doc_id / episode_id / total_frames / created_at / fps
             / theme(可选,string) / valid_segment[{start,end}] / label[{start,end,description}]
      - valid_segment：有效片段区（「截断」产物），只存起止帧；下游裁剪以它为保留集；
      - label：划定范围（有效片段内子范围，可重叠），带 description 描述；
      - theme：整份 json 至多一个，纯字符串（不再外围嵌套 start/end）。
    浏览器无法直接写 gvfs 路径，必须经此服务端落盘。
    兼容：旧调用方只发 label/ranges 而无 valid_segment 时，用标注段起止帧（∪ 主题段）当有效片段。

    入参：fps（total_frames / 真实 video.duration，fps 校正）、theme（可选字符串）、
          valid_segment=[{start,end}]、label=[{start,end,description}]。
          帧号统一 0-based（payload 带 frame_base:0）：0<=start<=end<total_frames，
          与视频/关节曲线/裁剪（trim_hdf5_by_keyframes）的 0-based 索引全链路对齐。
          description 截断 50 字，label 最多 50 段。
    """
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    data = request.get_json(silent=True) or {}
    doc_id = data.get("doc_id") or session.get("current_doc_id")
    episode_id = data.get("episode_id")
    total_frames = data.get("total_frames")
    if not doc_id or not episode_id:
        return jsonify({"ok": False, "error": "missing_doc_or_episode"}), 400
    try:
        total_frames = int(total_frames)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad_number"}), 400
    if total_frames <= 0:
        return jsonify({"ok": False, "error": "bad_number"}), 400
    # fps calibration field (C-1 redo): frontend sends fps = total_frames / real video.duration.
    # Fixes distorted fps when camera timestamps span an anomaly (e.g. 66.7h).
    # Legacy callers that omit fps are stored as null; frontend falls back.
    fps = data.get("fps")
    if fps is not None:
        try:
            fps = float(fps)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad_number"}), 400
        if not (0.1 <= fps <= 1000):
            return jsonify({"ok": False, "error": "fps_out_of_range"}), 400
        fps = round(fps, 4)

    # doc_id 安全化（防路径穿越），与 outcome 导出同约定
    safe_doc = re.sub(r"[^A-Za-z0-9_\-]", "_", str(doc_id))
    out_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / safe_doc
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.error("Keyframes 目录创建失败: %s", e)
        return jsonify({"ok": False, "error": "mkdir_failed", "detail": str(e)}), 500
    # 覆盖模式：文件名直接用 episode_id（HDF5 文件名去 .hdf5 的 stem，已安全化），
    # 即 <episode_id>.json，与 HDF5 文件、质检网站回合名一一对应（去掉多余的 robot_data_ 前缀，
    # 因为 episode_id 本身已含 robot_data_）。同一 episode 第二次导出直接覆盖第一次，只保留一份。
    safe_ep = re.sub(r"[^A-Za-z0-9_\-]", "_", str(episode_id))
    fname = f"{safe_ep}.json"
    # ── C3 格式（2026-09-17 起）：至多一个「主题段」+ 若干「标注段」──────────────
    # 主题段（用户填了主题）：外围嵌套 start/end/theme（theme 为字符串）；
    # 标注段：内层 label=[{start,end,description}]。
    # 兼容旧调用方仍发 ranges（每项 {start,end,label}）→ 视为无主题的标注段。
    # 主题段与标注段并集用于下游裁剪（trim_hdf5_by_keyframes.py）。
    raw_theme = data.get("theme")
    theme_start = data.get("start")
    theme_end = data.get("end")
    label_raw = data.get("label")
    if label_raw is None and data.get("ranges") is not None:
        label_raw = data.get("ranges")   # 向后兼容旧 ranges 格式
    if label_raw is None:
        label_raw = []

    def _norm_label(raw):
        """规范化并校验标注段 list → [{start,end,description}]。非法抛 ValueError(code)。"""
        if not isinstance(raw, list):
            raise ValueError("bad_label")
        if len(raw) > 50:
            raise ValueError("too_many_label")
        out = []
        for seg in raw:
            if not isinstance(seg, dict):
                raise ValueError("bad_label")
            try:
                s = int(seg.get("start"))
                e = int(seg.get("end"))
            except (TypeError, ValueError):
                raise ValueError("bad_label")
            if not (0 <= s <= e < total_frames):   # C4：0-based，末帧=total_frames-1
                raise ValueError("range_out_of_bounds")
            desc = seg.get("description")
            if desc is None:
                desc = seg.get("label")   # 兼容旧 ranges 格式（描述放在 label 字段）
            out.append({"start": s, "end": e,
                        "description": str(desc or "").strip()[:50]})
        return out

    def _norm_pairs(raw):
        """规范化并校验有效片段区 list → [{start,end}]。非法抛 ValueError(code)。"""
        if not isinstance(raw, list):
            raise ValueError("bad_valid_segment")
        if len(raw) > 200:
            raise ValueError("too_many_valid_segment")
        out = []
        for seg in raw:
            if not isinstance(seg, dict):
                raise ValueError("bad_valid_segment")
            try:
                s = int(seg.get("start"))
                e = int(seg.get("end"))
            except (TypeError, ValueError):
                raise ValueError("bad_valid_segment")
            if not (0 <= s <= e < total_frames):   # C4：0-based，末帧=total_frames-1
                raise ValueError("range_out_of_bounds")
            out.append({"start": s, "end": e})
        return out

    # 主题校验（C4：theme 仅为字符串、至多一个，不再携带 start/end 区间）
    theme = None
    if raw_theme not in (None, ""):
        theme = str(raw_theme).strip() or None
    t_start = t_end = None
    # 仅旧调用方（C3）会同时给 start/end；C4 前端不发，必须放行，否则 int(None) → bad_number
    if theme and theme_start is not None and theme_end is not None:
        try:
            t_start = int(theme_start)
            t_end = int(theme_end)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad_number"}), 400
        if not (1 <= t_start <= t_end <= total_frames):
            return jsonify({"ok": False, "error": "theme_range_out_of_bounds"}), 400
    # 标注段校验
    try:
        label_norm = _norm_label(label_raw)
    except ValueError as ve:
        code = str(ve)
        if code == "too_many_label":
            return jsonify({"ok": False, "error": "too_many_label", "max": 50}), 400
        return jsonify({"ok": False, "error": code}), 400

    # ── C4：有效片段区 valid_segment[]（缺省时向后兼容，由标注段 ∪ 主题段推导）──
    valid_raw = data.get("valid_segment")
    if isinstance(valid_raw, list) and valid_raw:
        try:
            valid_norm = _norm_pairs(valid_raw)
        except ValueError as ve:
            return jsonify({"ok": False, "error": str(ve)}), 400
    else:
        valid_norm = [{"start": x["start"], "end": x["end"]} for x in label_norm]
        if theme and t_start and t_end:
            valid_norm.append({"start": t_start, "end": t_end})
        valid_norm.sort(key=lambda p: (p["start"], p["end"]))

    payload = {
        "doc_id": doc_id,
        "episode_id": episode_id,
        "total_frames": total_frames,
        "created_at": datetime.now().astimezone().isoformat(),
        "fps": fps,
        "frame_base": 0,   # C4 起帧号统一 0-based（与视频/关节曲线/裁剪索引对齐）
    }
    if theme:
        payload["theme"] = theme
    if t_start and t_end:      # 遗留字段：仅旧调用方带 start/end 时保留
        payload["start"] = t_start
        payload["end"] = t_end
    payload["valid_segment"] = valid_norm
    payload["label"] = label_norm
    fpath = out_dir / fname
    try:
        fpath.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        logger.error("Keyframes 写入失败: %s", e)
        return jsonify({"ok": False, "error": "write_failed", "detail": str(e)}), 500
    # 覆盖模式收尾：清理同 episode 的历史副本（含旧 robot_data_<ts>.json / robot_data_<ep>.json 命名），
    # 保证每个 episode 在 Keyframes/<doc>/ 下恒为一份。glob 用 *.json 兼容新旧命名。
    try:
        for old in out_dir.glob("*.json"):
            if old == fpath:
                continue
            try:
                old_data = json.loads(old.read_text(encoding="utf-8"))
            except Exception:
                continue
            if old_data.get("episode_id") == episode_id:
                try:
                    old.unlink()
                    logger.info("清理同 episode 旧关键帧文件: %s", old)
                except OSError as e:
                    logger.warning("清理旧关键帧文件失败: %s (%s)", old, e)
    except Exception as e:
        logger.warning("遍历清理旧关键帧文件异常: %s", e)
    logger.info("片段导出成功(C4): %s (doc=%s ep=%s 有效片段=%d 划定范围=%d 主题=%r)", fpath, doc_id, episode_id, len(valid_norm), len(label_norm), theme)
    return jsonify({"ok": True, "filename": fname, "path": str(fpath)})


@app.route("/api/frame/batch_label", methods=["POST"])
def api_frame_batch_label():
    """一键标签（2026-10-12 大D）：给一批回合的同一 descriptionN 框内标签（或整份主题）注入同一文本。

    入参：doc_id / episode_ids=[...]（前端按当前列表序显式给，条号=页面序，避免前后端排序口径差）/
          target='label'|'theme' / desc_index=1-based（target=label 时生效）/ text=注入文本（50 字截断）。
    只改已存在 Keyframes/<doc>/<ep>.json 的回合：无 JSON / 无第 N 标注段 → 记入 skipped 带原因，
    绝不凭空建文件（与 frame/export 覆盖写不同，本端点是原地改写）。
    逐份串行写，返回 {ok, updated:[...], skipped:[{episode_id,reason}]}，由前端汇总汇报。
    """
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    data = request.get_json(silent=True) or {}
    doc_id = data.get("doc_id") or session.get("current_doc_id")
    if not doc_id:
        return jsonify({"ok": False, "error": "missing_doc_or_episode"}), 400
    ids = data.get("episode_ids")
    if not isinstance(ids, list) or not ids or len(ids) > 5000:
        return jsonify({"ok": False, "error": "bad_episode_ids"}), 400
    target = data.get("target")
    if target not in ("label", "theme"):
        return jsonify({"ok": False, "error": "bad_target"}), 400
    text = str(data.get("text") or "").strip()[:50]
    if not text:
        return jsonify({"ok": False, "error": "empty_text"}), 400
    desc_index = 1
    if target == "label":
        try:
            desc_index = int(data.get("desc_index"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad_number"}), 400
        if desc_index < 1:
            return jsonify({"ok": False, "error": "bad_number"}), 400
    safe_doc = re.sub(r"[^A-Za-z0-9_\-]", "_", str(doc_id))
    out_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / safe_doc
    if not out_dir.is_dir():
        return jsonify({"ok": False, "error": "no_keyframes_dir"}), 404
    updated, skipped = [], []
    for raw_id in ids:
        ep_id = str(raw_id or "").strip()
        safe_ep = re.sub(r"[^A-Za-z0-9_\-]", "_", ep_id)
        fpath = out_dir / (safe_ep + ".json")
        if not ep_id or not fpath.is_file():
            skipped.append({"episode_id": ep_id, "reason": "no_json"})
            continue
        try:
            j = json.loads(fpath.read_text(encoding="utf-8"))
        except Exception:
            skipped.append({"episode_id": ep_id, "reason": "bad_json"})
            continue
        if target == "label":
            labels = j.get("label")
            if not isinstance(labels, list) or len(labels) < desc_index:
                skipped.append({"episode_id": ep_id, "reason": "no_desc%d" % desc_index})
                continue
            labels[desc_index - 1]["description"] = text
        else:
            if not j.get("valid_segment"):
                skipped.append({"episode_id": ep_id, "reason": "no_valid_segment"})
                continue
            j["theme"] = text
        try:
            fpath.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            skipped.append({"episode_id": ep_id, "reason": "write_failed"})
            continue
        updated.append(ep_id)
    logger.info("一键标签(doc=%s target=%s idx=%d text=%r): 成功 %d 跳过 %d",
                doc_id, target, desc_index, text, len(updated), len(skipped))
    return jsonify({"ok": True, "updated": updated, "skipped": skipped})


@app.route("/api/frame/exported", methods=["GET"])
def api_frame_exported():
    """查询某 episode 是否已导出过关键帧 JSON。

    遍历 Keyframes/<doc_id>/ 下所有 *.json（含旧 robot_data_<ts>.json / robot_data_<ep>.json 命名），按内容 episode_id 匹配。

    返回：{ok, exported, data?}
      - exported: 是否已导出（旧字段，语义不变，dashboard 的「已打关键帧」徽标依赖它）
      - data:     命中时回传该 episode 的完整 JSON 内容
                  （C3：total_frames / fps / start / end / theme / label[{start,end,description}]；
                   旧文件兼容 ranges[{start,end,label,sub_ranges?}]）。
                  供 local_qc.html 重开已导出回合时还原片段卡片与标签；
                  start/end 为帧号，前端按 fps 换算成播放时刻。
                  注：新文件已无 keyframe / keyframes / keyframe_time；旧文件若仍带
                  keyframe + keyframe_time，前端仍可用其反推真实 fps 做校正。
    """
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    doc_id = request.args.get("doc_id") or session.get("current_doc_id")
    episode_id = request.args.get("episode_id")
    if not doc_id or not episode_id:
        return jsonify({"ok": False, "error": "missing_doc_or_episode"}), 400
    safe_doc = re.sub(r"[^A-Za-z0-9_\-]", "_", str(doc_id))
    out_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / safe_doc
    exported = False
    payload = None
    # 快路径（2026-10-12）：规范文件名 <episode_id>.json 直读（与 /api/frame/export
    # 的 safe_ep 命名口径一致），一次 SMB 往返即命中，替代原先每回合翻页全目录
    # 逐文件 json.loads 的慢扫描（698 回合文档实测 6~7 秒）。
    # 内容不匹配或读取失败 → 回退到下方旧全目录扫描，兼容旧命名 robot_data_<ts>.json。
    safe_ep = re.sub(r"[^A-Za-z0-9_\-]", "_", str(episode_id))
    try:
        _fast = json.loads((out_dir / (safe_ep + ".json")).read_text(encoding="utf-8"))
        if _fast.get("episode_id") == episode_id:
            exported = True
            payload = _fast
    except Exception:
        pass
    if payload is None and out_dir.is_dir():
        for fpath in out_dir.glob("*.json"):
            try:
                data = json.loads(fpath.read_text(encoding="utf-8"))
                if data.get("episode_id") == episode_id:
                    exported = True
                    payload = data
                    break
            except Exception:
                continue
    resp = {"ok": True, "exported": exported}
    if payload is not None:
        resp["data"] = payload
    return jsonify(resp)


@app.route("/api/frame/exported-list", methods=["GET"])
def api_frame_exported_list():
    """列出某文档下已导出关键帧 JSON 的全部 episode_id（一次 SMB glob）。

    供 local_qc 筛选条「已记录片段」用：前端载入文档时取一次集合，
    之后纯内存判断 ep.episode_id 是否在集合内，避免逐回合调 /api/frame/exported
    （那个接口每回合都要扫一遍 Keyframes 目录）。
    """
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    doc_id = request.args.get("doc_id") or session.get("current_doc_id")
    if not doc_id:
        return jsonify({"ok": False, "error": "missing_doc_or_episode"}), 400
    safe_doc = re.sub(r"[^A-Za-z0-9_\-]", "_", str(doc_id))
    out_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / safe_doc
    eps = set()
    if out_dir.is_dir():
        for fpath in out_dir.glob("*.json"):
            try:
                data = json.loads(fpath.read_text(encoding="utf-8"))
                eid = data.get("episode_id")
                if eid:
                    eps.add(eid)
            except Exception:
                continue
    return jsonify({"ok": True, "doc_id": doc_id,
                    "episodes": sorted(eps), "count": len(eps)})


@app.route("/api/frame/delete", methods=["POST"])
def api_frame_delete():
    """删除某 episode 的关键帧 JSON（撤销「截断」/清空有效片段）。

    与导出端点对称：除按规范文件名 <episode_id>.json 删除外，
    还扫描目录下所有 *.json 按内容 episode_id 匹配删除（兼容旧命名残留，
    与 /api/frame/exported 的按内容匹配加载逻辑一致）。
    保证「前端删最后一个片段」能真正落盘，而非只删本页内存。

    - 幂等：episode 未导出（无 JSON）也返回 ok:True，仅 removed=0。
    - 安全：doc_id / episode_id 经与导出端点相同的白名单字符化，防路径穿越。
    """
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    data = request.get_json(silent=True) or {}
    doc_id = data.get("doc_id") or session.get("current_doc_id")
    episode_id = data.get("episode_id")
    if not doc_id or not episode_id:
        return jsonify({"ok": False, "error": "missing_doc_or_episode"}), 400
    safe_doc = re.sub(r"[^A-Za-z0-9_\-]", "_", str(doc_id))
    safe_ep = re.sub(r"[^A-Za-z0-9_\-]", "_", str(episode_id))
    out_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / safe_doc
    removed = []
    # 1) 规范文件名（导出端点写出的就是它）
    canonical = out_dir / f"{safe_ep}.json"
    if canonical.is_file():
        try:
            canonical.unlink()
            removed.append(str(canonical))
        except OSError as e:
            logger.warning("删除关键帧文件失败: %s (%s)", canonical, e)
    # 2) 兼容旧命名：按内容 episode_id 匹配清理其余副本
    if out_dir.is_dir():
        try:
            for fpath in out_dir.glob("*.json"):
                if str(fpath) in removed:
                    continue
                try:
                    fdata = json.loads(fpath.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if fdata.get("episode_id") == episode_id:
                    try:
                        fpath.unlink()
                        removed.append(str(fpath))
                    except OSError as e:
                        logger.warning("删除关键帧文件失败: %s (%s)", fpath, e)
        except Exception as e:
            logger.warning("遍历清理关键帧文件异常: %s", e)
    logger.info("片段删除: doc=%s ep=%s removed=%d", doc_id, episode_id, len(removed))
    return jsonify({"ok": True, "removed": len(removed), "files": removed})


# ───────────────────────────────────────────────────────────────────────────
# 运维监控端点（健康检查 + 导出队列状态）
# ───────────────────────────────────────────────────────────────────────────


def _raw_smb_exists(path) -> bool:
    """直接在调用线程里跑 exists()。gvfs 异常时该 stat 会进入**不可中断睡眠(D 态)**，
    可能被挂起数秒直到内核/FUSE 放弃（~5s）。只供后台线程调用，绝不进请求关键路径。"""
    try:
        return os.path.exists(path)
    except Exception:
        return False


# ── SMB 可达性缓存：把 gvfs 探测完全移出请求路径 ──────────────────────────────
# 根因（2026-09-28 实证，见 scripts/diag_health_timeout.py）：gvfs 挂载掉线/冻结时
# os.path.exists 的 stat 进入 D 态（不可中断睡眠），既不响应 SIGKILL（子进程超时方案
# 杀不掉），也不响应子进程内 SIGALRM（信号挂起到内核放弃 ~5s 才投递）。任何"超时杀阻塞调用"
# 方案都无效，耗时由内核/FUSE 决定（约 5s/次）。2 个 SMB 调用串行 = health ~10s 的真因。
# 正解：结果存带 TTL 内存缓存，由一个真实 OS 线程（非 gevent greenlet，阻塞只停该线程、
# 不卡 hub）在后台刷新；端点永远只读缓存，瞬时返回。SMB 标记 ~30s 延迟对监控语义无损。
_SMB_EXISTS_TTL = float(getattr(config, "SMB_EXISTS_TTL_SEC", 30))
_SMB_EXISTS_CACHE = {}            # path(str) -> (ts:float, value:bool)
_SMB_REFRESHING = set()          # 正在后台刷新的 path，防重复派发
_SMB_REFRESH_LOCK = threading.Lock()


def _bg_refresh_smb(path):
    """后台刷新单个 path 的 SMB 可达性；完成后写入缓存并解除 in-flight 标记。"""
    val = _raw_smb_exists(path)
    _SMB_EXISTS_CACHE[path] = (time.time(), val)
    with _SMB_REFRESH_LOCK:
        _SMB_REFRESHING.discard(path)


def _safe_smb_exists(path, timeout: float = 1.5) -> bool:
    """非阻塞 SMB 可达性探测（供 /api/health、video-diag、export-status 等端点）。

    永远不阻塞在 gvfs stat 上：缓存命中(未过期)直接返回；缺失/过期则**非阻塞**触发后台
    真实 OS 线程刷新，并立即返回上次值（首次无值返回 False）。健康判定只看 DB 可用性，
    SMB 仅作监控标记，~30s 的刷新延迟无语义影响。timeout 参数保留仅为兼容旧调用签名。
    """
    key = str(path)
    now = time.time()
    cached = _SMB_EXISTS_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _SMB_EXISTS_TTL:
        return cached[1]
    # 缓存缺失或过期：非阻塞派发后台刷新，立即返回可用值
    with _SMB_REFRESH_LOCK:
        if key not in _SMB_REFRESHING:
            _SMB_REFRESHING.add(key)
            try:
                threading.Thread(target=_bg_refresh_smb, args=(key,), daemon=True).start()
            except Exception:
                _SMB_REFRESHING.discard(key)
    return cached[1] if cached is not None else False


# worker 启动时预热已知 SMB 根，使首次 health 尽快拿到真值（后台线程，不阻塞启动）
for _warm_path in (getattr(config, "SMB_ORIGIN", None), getattr(config, "SMB_QUALITY_CHECK", None)):
    if _warm_path is not None:
        _warm_key = str(_warm_path)
        with _SMB_REFRESH_LOCK:
            if _warm_key not in _SMB_REFRESHING:
                _SMB_REFRESHING.add(_warm_key)
                try:
                    threading.Thread(target=_bg_refresh_smb, args=(_warm_key,), daemon=True).start()
                except Exception:
                    _SMB_REFRESHING.discard(_warm_key)


# 导出任务统计节流缓存：/api/health 是最高频的端点，而 export_tasks 的 GROUP BY
# 查询若每请求跑一次，在 gunicorn -w 4 下会白白加重 sqlite 负担（db.py 顶部
# 「500 并发性能约束」里踩过同样的坑）。5 秒内复用上次结果 —— 队列深度本来
# 就是个趋势指标，差几秒没有语义影响。
_EXPORT_STATS_CACHE = {"ts": 0.0, "stats": None}
_EXPORT_STATS_TTL = 5.0


def _cached_export_stats():
    """带节流的全局导出任务统计（跨 worker 可见）。"""
    now = time.time()
    cached = _EXPORT_STATS_CACHE
    if cached["stats"] and now - cached["ts"] < _EXPORT_STATS_TTL:
        return cached["stats"]
    try:
        st = db.export_task_stats() or {"pending": 0, "running": 0,
                                        "done": 0, "failed": 0, "total": 0}
    except Exception:  # noqa: BLE001
        st = {"pending": 0, "running": 0, "done": 0, "failed": 0, "total": 0}
    cached["ts"] = now
    cached["stats"] = st
    return st


@app.route("/api/health")
def api_health():
    """轻量健康检查（无需登录），供监控面板与探活使用。"""
    try:
        db.get_lock_status("__health_probe__")   # 触发一次 DB 读，验证 DB 可用
        db_ok = True
    except Exception:
        db_ok = False
    smb_origin_ok = _safe_smb_exists(config.SMB_ORIGIN)
    smb_qc_ok = _safe_smb_exists(config.SMB_QUALITY_CHECK)
    # 注：status 仍按「服务进程是否存活(DB 可读)」判定，保持原语义；
    # SMB 缺失仅通过 smb_origin_exists/smb_qc_exists=false 标记，不把服务判为死亡。
    _est = _cached_export_stats()
    return jsonify({
        "status": "ok" if db_ok else "degraded",
        "uptime_sec": round(time.time() - _START_TIME, 1),
        "version": APP_VERSION,
        "active_sessions": db.count_active_sessions(),
        "db_ok": db_ok,
        "smb_origin_exists": smb_origin_ok,
        "smb_qc_exists": smb_qc_ok,
        # 全局待导出数（pending + running），跨全部 worker
        "export_queue_depth": _est["pending"] + _est["running"],
    })


@app.route("/api/admin/export-status")
def api_export_status():
    """导出队列监控（供运维面板）。

    total/success/fail 是**本 worker 进程**的累计；by_status 是查 sqlite 得到的
    **全局**（跨 4 个 worker）任务分布 —— 判断「有没有导出积压」要以它为准。
    """
    ok, err = _require_admin()
    if not ok:
        return err
    with EXPORT_STATS_LOCK:
        stats = dict(EXPORT_STATS)
    st = db.export_task_stats()
    stats["queue_depth"] = st["pending"] + st["running"]
    stats["max_queue"] = None          # sqlite 队列无上界；前端按 ?? '∞' 显示
    stats["by_status"] = st            # pending/running/done/failed/total（全局）
    stats["note"] = "total/success/fail 为本进程累计；by_status 为全局（跨 worker）"
    stats["smb_qc_exists"] = _safe_smb_exists(config.SMB_QUALITY_CHECK)
    return jsonify(stats)


@app.route("/api/admin/video-diag")
def api_video_diag():
    """视频/关节预处理产物诊断（需管理员登录，运维排查用）。

    返回 episodes 产物目录可达性 / SMB_ORIGIN 可达性 / 当前 doc 各 episode
    的预处理产物(mp4 + JointStatus.txt)存在情况，一键定位预处理是否遗漏。
    """
    ok, err = _require_admin()
    if not ok:
        return err
    doc_id, err = _require_doc_selected()
    if err:
        return err
    episodes_summary = []
    if doc_id:
        for ep in load_doc_episodes(doc_id):
            d = _episode_assets_dir(ep)
            if not d:
                continue
            episodes_summary.append({
                "episode_id": ep.get("episode_id"),
                "dir": str(d),
                "exists": d.exists(),
                "merged_mp4": (d / "CameraVideoMerged.mp4").exists(),
                "joints_txt": (d / "JointStatus.txt").exists(),
            })

    smb_ok = _safe_smb_exists(config.SMB_ORIGIN)
    smb_sample = None
    if smb_ok:
        try:
            top_dirs = [x.name for x in list(config.SMB_ORIGIN.iterdir())[:10]] if config.SMB_ORIGIN.is_dir() else []
            smb_sample = {"path": str(config.SMB_ORIGIN), "exists": True, "top_dirs": top_dirs}
        except Exception as e:
            smb_sample = {"path": str(config.SMB_ORIGIN), "exists": True, "error": str(e)}

    return jsonify({
        "episodes_root": str(config.EPISODES_ROOT),
        "episodes_root_exists": _safe_smb_exists(config.EPISODES_ROOT),
        "current_doc": doc_id,
        "episodes": episodes_summary,
        "smb_origin": smb_sample,
    })


# ───────────────────────────────────────────────────────────────────────────
# 运维可观测性总览（⑧）：worker 数 / 视频缓存占用 / 磁盘水位 / SQLite(WAL) 锁等待测量（④）
# ───────────────────────────────────────────────────────────────────────────

@app.route("/api/admin/stats")
def api_admin_stats():
    """运维面板轮询总览（需管理员登录）。

    含 ④ SQLite 测量前置：用全新连接（autocommit）跑 N 次 BEGIN IMMEDIATE→COMMIT
    空事务微基准，记录抢写锁往返延迟。并发标注写入时此处 avg/max 升高 = 锁竞争信号，
    是后续要不要做 SQLite 优化的「测量基线」。
    """
    ok, err = _require_admin()
    if not ok:
        return err

    # ── gunicorn worker 数（进程级，含 master+workers）──
    try:
        import subprocess as _sp
        _out = _sp.check_output(["pgrep", "-f", "app:app"]).decode().split()
        gunicorn_workers = len([p for p in _out if p.strip()])
    except Exception:
        gunicorn_workers = None

    # ── 视频缓存占用（复用 video_cache 模块，根目录读 VIDEO_CACHE_DIR env）──
    cache_root = None
    try:
        import video_cache as _vc
        cache_root = _vc._cache_root(str(config.BASE_DIR))
        _cf = [f for f in cache_root.glob("*.mp4")] if cache_root.exists() else []
        _size_mb = round(sum(f.stat().st_size for f in _cf) / 1024 / 1024, 1)
        _max_gb = float(os.environ.get("VIDEO_CACHE_MAX_GB", "30"))
        video_cache = {
            "dir": str(cache_root),
            "env_override": bool(os.environ.get("VIDEO_CACHE_DIR")),
            "file_count": len(_cf),
            "size_mb": _size_mb,
            "max_gb": _max_gb,
            "usage_pct": round(_size_mb / (_max_gb * 1024) * 100, 1) if _max_gb else None,
        }
    except Exception as e:
        video_cache = {"error": str(e)}

    # ── 磁盘水位（根盘 / 缓存所在盘，若不同）──
    import shutil as _sh
    def _disk(path):
        try:
            u = _sh.disk_usage(path)
            return {"path": str(path), "total_gb": round(u.total / 1024 ** 3, 1),
                    "free_gb": round(u.free / 1024 ** 3, 1),
                    "used_pct": round((u.used / u.total) * 100, 1)}
        except Exception as e:
            return {"path": str(path), "error": str(e)}
    _cache_disk = _disk(str(cache_root)) if cache_root and cache_root.exists() else None
    disk = {"root": _disk("/"), "cache_disk": _cache_disk}

    # ── SQLite(WAL) 锁等待测量（④ 测量前置）──
    sqlite = {}
    try:
        import sqlite3 as _sql
        # 用全新连接，绝不污染 db.get_conn() 的进程级共享连接；autocommit 模式
        # 让显式 BEGIN IMMEDIATE/COMMIT 干净生效（不会被 Python 适配器的事务状态干扰）。
        _conn = _sql.connect(str(config.DB_PATH), timeout=30.0)
        _conn.isolation_level = None
        try:
            _conn.execute("PRAGMA busy_timeout=30000")
            sqlite["journal_mode"] = _conn.execute("PRAGMA journal_mode").fetchone()[0]
            sqlite["synchronous"] = _conn.execute("PRAGMA synchronous").fetchone()[0]
            sqlite["busy_timeout_ms"] = _conn.execute("PRAGMA busy_timeout").fetchone()[0]
            # 抢写锁微基准：空事务 BEGIN IMMEDIATE→COMMIT 往返延迟（ms）。
            _N = 20
            _samples = []
            for _ in range(_N):
                _t0 = time.time()
                _conn.execute("BEGIN IMMEDIATE")
                _conn.execute("COMMIT")
                _samples.append((time.time() - _t0) * 1000)
            sqlite["lock_benchmark"] = {
                "iterations": _N,
                "min_ms": round(min(_samples), 3),
                "avg_ms": round(sum(_samples) / len(_samples), 3),
                "max_ms": round(max(_samples), 3),
                "note": "空事务抢写锁往返延迟；并发写上升时 avg/max 升高即锁竞争信号",
            }
        finally:
            _conn.close()
    except Exception as e:
        sqlite["error"] = str(e)

    # ── 复用既有运行指标 ──
    _est = _cached_export_stats()
    return jsonify({
        "uptime_sec": round(time.time() - _START_TIME, 1),
        "version": APP_VERSION,
        "gunicorn_workers": gunicorn_workers,
        "active_sessions": db.count_active_sessions(),
        "export_queue_depth": _est["pending"] + _est["running"],
        "video_cache": video_cache,
        "disk": disk,
        "sqlite": sqlite,
    })


# ───────────────────────────────────────────────────────────────────────────
# 管理员清理页面 API（仅 ADMIN_ACCOUNTS 内的管理员账号可调用，由 _require_admin 校验）
# ───────────────────────────────────────────────────────────────────────────

def _require_admin():
    """检查当前会话是否已通过管理员密码认证。返回 (ok, error_response_or_None)。"""
    if not session.get("authed_admin"):
        return False, (jsonify({"ok": False, "error": "forbidden: 需要管理员权限"}), 403)
    return True, None


@app.route("/api/me")
def api_me():
    """返回当前登录用户身份（含是否管理员）。会话有效即返回，无效 401。"""
    name = session.get("user_name")
    sid = session.get("sid")
    if not name or not sid or not db.session_exists(sid):
        # 会话取证（2026-10-12）：精确记录 401 的具体原因（无名字 / 无sid / sid行不存在）
        _exists = db.session_exists(sid) if sid else False
        logger.warning("[session-forensics] /api/me 401：user=%r sid=%r 行存在=%s cookie无名字=%s cookie无sid=%s",
                       name, sid, _exists, not bool(name), not bool(sid))
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    return jsonify({
        "ok": True,
        "user_name": name,
        "is_admin": bool(session.get("authed_admin")),
        "session_id": sid,
    })


@app.route("/api/admin/set-password", methods=["POST"])
def api_admin_set_password():
    """管理员首次/后续设密码。仅当 user_name 在 ADMIN_ACCOUNTS 才能设（防冒名注册）。"""
    data = request.get_json(silent=True) or {}
    user_name = (data.get("user_name") or "").strip()
    new_password = data.get("new_password") or ""
    old_password = data.get("old_password") or ""
    if not user_name:
        return jsonify({"ok": False, "error": "user_name required"}), 400
    if not _is_admin_name(user_name):
        return jsonify({"ok": False, "error": "forbidden: 不是管理员账号"}), 403
    if len(new_password) < 6:
        return jsonify({"ok": False, "error": "密码至少 6 位"}), 400
    stored = config.ADMIN_ACCOUNTS.get(user_name)
    if stored:
        # 已设过：必须本人会话（防冒名改他人密码）+ 验证旧密码
        if session.get("user_name") != user_name:
            return jsonify({"ok": False, "error": "forbidden: 需本人登录会话"}), 403
        if not check_password_hash(stored, old_password):
            return jsonify({"ok": False, "error": "invalid_old_password"}), 401
    config.ADMIN_ACCOUNTS[user_name] = generate_password_hash(new_password)
    _persist_admin_accounts()
    return jsonify({"ok": True})


@app.route("/api/admin/cleanup/list", methods=["GET"])
def api_admin_cleanup_list():
    """获取不合格记录列表（供管理页面表格渲染）。

    查询参数：
      locate=false   （默认）不定位 HDF5 文件路径，零次 SMB I/O，秒级返回
      with_video=true  （默认）仅 locate=true 时生效
      fast=true        （默认）跳过 has_video 检查

    locate=False 时 hdf5/episodes_dir 全为 None，status 统一 "active"。
    删除/还原端点会自行做精确的 HDF5 定位，不影响操作正确性。
    """
    ok, err = _require_admin()
    if not ok:
        return err
    locate = request.args.get("locate", "false").lower() == "true"
    with_video = request.args.get("with_video", "true").lower() != "false"
    fast = request.args.get("fast", "true").lower() != "false"
    items = qc_cleanup.list_bad(with_video_only=with_video, fast=fast, locate=locate)
    # 统计
    n_active = sum(1 for it in items if it["status"] == "active")
    n_trashed = sum(1 for it in items if it["status"] == "trashed")
    return jsonify({
        "ok": True,
        "total": len(items),
        "active": n_active,
        "trashed": n_trashed,
        "items": items,
    })


@app.route("/api/admin/cleanup/delete", methods=["POST"])
def api_admin_cleanup_delete():
    """删除选中的不合格记录（HDF5 + 视频目录移入自定义回收站）。

    请求体：{ "episode_ids": [["doc_id", "ep_id"], ...], "also_episodes": true }
    """
    ok, err = _require_admin()
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    ids = data.get("episode_ids", [])
    also_episodes = bool(data.get("also_episodes", True))
    # 格式校验
    ids = [tuple(pair) for pair in ids if isinstance(pair, (list, tuple)) and len(pair) == 2]
    if not ids:
        return jsonify({"ok": False, "error": "episode_ids 不能为空"}), 400
    report = qc_cleanup.delete_items(ids, also_episodes=also_episodes)
    return jsonify({"ok": True, **report})


@app.route("/api/admin/cleanup/restore", methods=["POST"])
def api_admin_cleanup_restore():
    """从回收站还原已删除的记录。

    请求体：{ "episode_ids": [["doc_id", "ep_id"], ...] }
    """
    ok, err = _require_admin()
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    ids = data.get("episode_ids", [])
    ids = [tuple(pair) for pair in ids if isinstance(pair, (list, tuple)) and len(pair) == 2]
    if not ids:
        return jsonify({"ok": False, "error": "episode_ids 不能为空"}), 400
    report = qc_cleanup.restore_items(ids)
    return jsonify({"ok": True, **report})


@app.route("/api/admin/cleanup", methods=["POST"])
def api_admin_cleanup():
    """批量清理端点（仅管理员可用）。

    请求体：{ "dry_run": false, "trash": true, "doc": "...", "also_episodes": true }
    """
    ok, err = _require_admin()
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    dry_run = bool(data.get("dry_run", True))
    trash = bool(data.get("trash", True))
    doc = data.get("doc")
    also_episodes = bool(data.get("also_episodes", True))
    report = qc_cleanup.cleanup_bad(
        dry_run=dry_run, trash=trash, doc=doc, also_episodes=also_episodes
    )
    return jsonify({"ok": True, **report})


@app.route("/api/admin/auto-judge", methods=["POST"])
def api_admin_auto_judge():
    """自动判定规则：对明显不合格的 episode 自动标 fail（auto_judge.py）。

    请求体：{ "doc": "可选文档ID", "dry_run": false }
    不传 doc 则全量处理所有文档。
    """
    ok, err = _require_admin()
    if not ok:
        return err
    import auto_judge
    data = request.get_json(silent=True) or {}
    doc = data.get("doc") or request.args.get("doc")
    dry_run = bool(data.get("dry_run", False))
    if doc:
        result = auto_judge.judge_doc(doc, dry_run=dry_run)
    else:
        result = auto_judge.judge_all(dry_run=dry_run)
    return jsonify({"ok": True, "result": result})


# ───────────────────────────────────────────────────────────────────────────
# P⑤ 实时协同：SSE 事件流
# ───────────────────────────────────────────────────────────────────────────
@app.route("/api/events")
def api_events():
    """SSE 实时推送：锁状态变化 / 标注变更 / 新 episode 到达（监控台场景）。

    轮询式 SSE：生成器每 ~1.5s 比对 DB 快照，有变化才 yield 事件。
    状态全在 SQLite，多 worker（-w 4）各自轮询即一致，无需跨进程消息总线。
    ?doc= 限定文档时额外推送该文档的标注版本变化与 episode 数变化；
    不带 doc 时（文档列表页）只推全文档锁状态，开销极低。

    鉴权：要求登录会话（同源自带 cookie，前端 EventSource 自动携带），
    匿名连接一律 401，避免标注流被未登录者订阅。
    """
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    doc_id = request.args.get("doc") or request.args.get("doc_id") \
             or session.get("current_doc_id")

    def gen():
        try:
            from gevent import sleep as _sleep
        except Exception:
            from time import sleep as _sleep
        import time as _time
        last = {"locks": None, "annos": None, "ep": None}
        last_ping = 0.0
        while True:
            try:
                # 锁状态（全文档，廉价）
                locks = db.get_lock_status() or {}
                locks_min = {k: {"session_id": v.get("session_id"),
                                 "locked_by": v.get("locked_by")}
                             for k, v in locks.items()}
                if locks_min != last["locks"]:
                    last["locks"] = locks_min
                    yield "event: lock_changed\ndata: " + json.dumps(
                        {"locks": locks_min}, ensure_ascii=False) + "\n\n"

                if doc_id:
                    annos = load_annotations(doc_id)
                    annos_min = {k: (v or {}).get("version", 0) for k, v in annos.items()}
                    if annos_min != last["annos"]:
                        changed = [annos[k] for k in annos
                                   if annos_min.get(k) != (last["annos"] or {}).get(k)]
                        last["annos"] = annos_min
                        yield "event: annotation_changed\ndata: " + json.dumps(
                            {"changed": changed}, ensure_ascii=False) + "\n\n"
                    eps = load_doc_episodes(doc_id)
                    ep_count = len(eps)
                    if ep_count != last["ep"]:
                        last["ep"] = ep_count
                        yield "event: episodes_changed\ndata: " + json.dumps(
                            {"ep_count": ep_count}, ensure_ascii=False) + "\n\n"

                now = _time.time()
                if now - last_ping > 15:
                    last_ping = now
                    yield ": ping\n\n"
                _sleep(1.5)
            except GeneratorExit:
                break
            except Exception:
                break

    return Response(stream_with_context(gen()),
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


# ───────────────────────────────────────────────────────────────────────────
# 页面
# ───────────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/dashboard.html")
def dashboard():
    return send_from_directory("static", "dashboard.html")


@app.route("/cleanup.html")
def cleanup_page():
    """管理员清理页面（权限由前端+后端 API 双重校验）。"""
    return send_from_directory("static", "cleanup.html")


@app.route("/local_qc.html")
def local_qc_page():
    """本地 QC 标注页（截断/注入标签/清理）。

    页面本身不做登录校验（与 dashboard.html 一致，静态直出）；实际权限由
    /api/* 侧 session 校验兜底，未登录时前端收到 401 自行跳回登录页。
    """
    return send_from_directory("static", "local_qc.html")


@app.route("/typical_cases.html")
def typical_cases_page():
    """典型案例回放页（静态直出，所有人可见；视频走不强制登录的 /api/video）。"""
    return send_from_directory("static", "typical_cases.html")


# ───────────────────────────────────────────────────────────────────────────
# 视频预编码：已于 2026-08-06 移除运行时实时编码（见上方"预处理架构"说明）。
# 视频/关节时间线改由离线脚本 build_episodes.py 一次性预处理落盘，本服务仅直读，
# 不再启动 video-worker / video-sweep 后台线程。
# ───────────────────────────────────────────────────────────────────────────


# ───────────────────────────────────────────────────────────────────────────
# 导出 worker 线程启动
#
# 必须放在文件最末尾：_export_worker 依赖 _do_export（约 415 行）与 now_iso
# （约 293 行）。若在这两个名字定义前就 start()，线程一旦领到任务就会抛
# NameError，任务永远失败（2026-09-02 事故：卡在 running 的导出任务被重放后
# 立刻 NameError，反复失败）。
# ───────────────────────────────────────────────────────────────────────────
# ───────────────────────────────────────────────────────────────────────────
# annotator 标注工具 API（人工标注；任务二视觉模型推理后续接入）
# 标注数据落 documents/<doc>/annotator/<ep>.json（与现有标注体系同目录，互相独立）
# ───────────────────────────────────────────────────────────────────────────
@app.route("/annotator.html")
def annotator_page():
    return send_from_directory("static", "annotator.html")


@app.route("/api/annotator/episodes")
def api_annotator_episodes():
    """列出某文档的 episode，供标注工具选择输入源（复用 episodes.json）。"""
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    doc_id = request.args.get("doc", "")
    if not doc_id:
        return jsonify({"ok": False, "error": "doc required"}), 400
    eps = load_doc_episodes(doc_id)
    ann_dir = config.DOCUMENTS_DIR / _sanitize(doc_id) / "annotator"
    rows = [{
        "episode_id": ep.get("episode_id"),
        # 视频流 URL 用 collection_id（episodes.json 字段名，非 cid）；缺失时回退 doc_id
        "cid": ep.get("collection_id") or doc_id,
        "eid": ep.get("episode_id"),
        "collection_type": ep.get("collection_type"),
        "start_time": ep.get("start_time"),
        # saved=True 表示该 ep 已在服务器落过标注（annotator/<ep>.json 存在）；
        # 前端「未保存(服务器)」清单按钮据此判定（2026-10-19 加）。
        "saved": (ann_dir / _sanitize(str(ep.get("episode_id") or "") + ".json")).exists(),
    } for ep in eps]
    return jsonify({"ok": True, "episodes": rows})


@app.route("/api/annotator/load")
def api_annotator_load():
    """加载某 episode 已有标注（documents/<doc>/annotator/<ep>.json）。"""
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    doc_id = request.args.get("doc", "")
    ep_id = request.args.get("ep", "")
    if not doc_id or not ep_id:
        return jsonify({"ok": False, "error": "doc & ep required"}), 400
    p = config.DOCUMENTS_DIR / _sanitize(doc_id) / "annotator" / _sanitize(ep_id + ".json")
    if not p.exists():
        return jsonify({"ok": True, "annotations": None})
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return jsonify({"ok": True, "annotations": data.get("annotations")})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/annotator/save", methods=["POST"])
def api_annotator_save():
    """保存某 episode 标注（覆盖写 documents/<doc>/annotator/<ep>.json）。"""
    user_name, sid = _current_user()
    if not sid:
        return jsonify({"ok": False, "error": "not_logged_in"}), 401
    data = request.get_json(silent=True) or {}
    doc_id = data.get("doc", "")
    ep_id = data.get("ep", "")
    annotations = data.get("annotations")
    if not doc_id or not ep_id or annotations is None:
        return jsonify({"ok": False, "error": "doc & ep & annotations required"}), 400
    d = config.DOCUMENTS_DIR / _sanitize(doc_id) / "annotator"
    d.mkdir(parents=True, exist_ok=True)
    p = d / _sanitize(ep_id + ".json")
    payload = {
        "doc": doc_id,
        "ep": ep_id,
        "saved_by": user_name,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "origin": "top-left",
        "units": "pixel",
        "annotations": annotations,
    }
    try:
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

    # 同步镜像到 NAS：/…/embodiment_data/label_inject/<doc>/yolo/<ep>.json
    # box 标注的 x1/y1/x2/y2 替换为中心点 x/y（其余字段原样），point 标注不动。
    # best-effort：gvfs/NAS 抖动只记日志、不阻断本地保存。
    synced, sync_err = False, None
    try:
        mirror_dir = config.SMB_ORIGIN.parent / "label_inject" / _sanitize(doc_id) / "yolo"
        mirror_dir.mkdir(parents=True, exist_ok=True)
        mirror_payload = dict(payload)
        mirror_anns = []
        for a in annotations:
            if isinstance(a, dict) and a.get("type") == "box" \
                    and all(k in a for k in ("x1", "y1", "x2", "y2")):
                b = dict(a)
                b["x"] = round((float(b.pop("x1")) + float(b.pop("x2"))) / 2, 2)
                b["y"] = round((float(b.pop("y1")) + float(b.pop("y2"))) / 2, 2)
                mirror_anns.append(b)
            else:
                mirror_anns.append(a)
        mirror_payload["annotations"] = mirror_anns
        (mirror_dir / _sanitize(ep_id + ".json")).write_text(
            json.dumps(mirror_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        synced = True
    except Exception as e:  # noqa: BLE001
        sync_err = str(e)
        logger.warning("[annotator] label_inject/yolo 镜像写入失败 %s/%s: %s", doc_id, ep_id, e)
    return jsonify({"ok": True, "path": str(p), "synced": synced, "sync_error": sync_err})


threading.Thread(target=_export_worker, name="export-worker", daemon=True).start()


if __name__ == "__main__":
    db.init_db()
    config.DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
    app.run(host="127.0.0.1", port=config.API_PORT, threaded=True)  # 开发入口仅绑本地；生产由 gunicorn -b 0.0.0.0 提供 LAN 访问
