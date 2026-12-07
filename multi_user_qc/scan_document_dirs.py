#!/usr/bin/env python3
"""扫描 SMB origin 下的多文档目录，从各文档的 HDF5 文件提取 episodes 元数据。

设计前提（2026-08-04 修正）：
  数据源已从「集中式 state.json（MQTT 实时接收生成）」变更为
  「采集端直接上传的 HDF5 文件」。state.json 已不存在，故不再依赖它。

文档目录命名：YYYYMMDD_DEVICE（如 20260729_AF3A-5），位于各「源根」下
（默认 origin，可含 home_sampled 等兄弟目录，见 config.DOC_SOURCE_ROOTS）。
每个 .hdf5 文件 = 一个 episode（采集会话），内部结构：
  joint_data(N,72) / timestamp_ns(N,) / device_name(N,) / operator_name(N,) /
  type(N,int) / camera{left_picture,right_picture,timestamp_ns}

三种目录布局均兼容：
  布局1  hdf5/ 子目录：  <doc>/hdf5/*.hdf5
  布局2  根目录平铺：    <doc>/*.hdf5        （如 20260728_AF2A-11）
  布局3  仅有子目录无 hdf5 → 跳过

保护策略：
  - 已存在的 episodes.json 若不带 "_source":"hdf5_scan" 标签（即旧版 legacy 数据），
    一律保留不动，避免已标注文档的 episode_id 体系被替换导致标注失联。
  - 本扫描器生成的 episodes.json 打上标签；SMB origin mtime 未变时整体复用缓存，
    变化时才重扫（增量缓存）。RESCAN=1 可强制全量重扫。
"""
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import config


# type 整数 → (collection_type, 中文)。用户确认：0=开关门 1=搬箱 2=检放瓶子
TYPE_MAP = {
    0: ("open_door", "开关门"),
    1: ("move_box", "搬箱子"),
    2: ("place_bottle", "检放瓶子"),
}

DOC_RE = re.compile(r"^(\d{8})_([A-Za-z0-9_\-]+)$")


def doc_device(doc_id: str):
    """从文档目录名提取设备型号：20260729_AF3A-5 -> AF3A-5。"""
    m = DOC_RE.match(doc_id)
    return m.group(2) if m else None


def _as_str(v):
    """将 HDF5 标量/数组元素转为干净 python str。

    HDF5 中 device_name / operator_name 多为 object 数组内嵌 bytes
    （如 b'AF3A-5'）。直接 str() 会得到带 b'' 前缀的脏字符串
    "b'AF3A-5'"。本函数统一解码为 'AF3A-5'，并对已为 str / int
    的类型安全降级（不影响 type 等数值字段）。
    """
    if v is None:
        return ""
    if isinstance(v, (bytes, bytearray)):
        try:
            return v.decode("utf-8", "ignore")
        except Exception:
            return str(v)
    # numpy.bytes_（h5py S 定长类型标量）不继承 bytes 基类，单独判断
    try:
        import numpy as np
        if isinstance(v, np.bytes_):
            return bytes(v).decode("utf-8", "ignore")
    except Exception:
        pass
    s = str(v)
    # 防御：万一上游已存了带 b'' 前缀的字符串
    if s.startswith("b'") and s.endswith("'"):
        return s[2:-1]
    return s


def ensure_doc_workspace(doc_id: str) -> Path:
    """为单个文档创建本地工作目录。"""
    base = config.DOCUMENTS_DIR / doc_id
    dirs = [
        base,
        base / "outcome" / "合格",
        base / "outcome" / "不合格",
        base / "raw",
    ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
    return base


def find_hdf5_files(root_dir: Path, doc_dir: Path):
    """兼容三种布局，返回 [(episode_id, relative_path, absolute_path)]。

    relative_path 相对于传入的 root_dir（origin 或 home_sampled），
    并随 episode 记录写入 _h5_rel / _h5_root，供离线工具（build_episodes）按源根还原 HDF5。
    运行时 /api/joints、/api/video 只读预处理产物（按 doc_id 定位），不依赖此路径。
    """
    files = []
    h5dir = doc_dir / "hdf5"
    if h5dir.is_dir():
        # 递归：兼容 hdf5/ 直接一层 + hdf5/<子目录>/*.hdf5 嵌套布局
        # （如 pazhou 文档 644 个 hdf5 嵌在 hdf5/ 深层子目录，一层 glob 会漏扫）
        candidates = sorted(h5dir.rglob("*.hdf5"))
    else:
        candidates = sorted(doc_dir.glob("*.hdf5"))
    for p in candidates:
        files.append((p.stem, str(p.relative_to(root_dir)).replace(os.sep, "/"), p))
    return files


def _episode_status(hz: float) -> str:
    """与原 mqtt_common.episode_status 保持一致。"""
    if hz <= 0:
        return "不可用"
    if hz >= 35.0:
        return "顺畅"
    if hz >= 15.0:
        return "勉强"
    return "不可用"


def _read_hdf5_raw(full: Path, doc_id: str):
    """打开单个 HDF5，抽出【不可变的原始标量】并返回；失败返回 None。

    这是「读 HDF5」与「拼 episode dict」的第一步拆分，拆出来的原因：
    h5_index 加速层需要把这批原始值存进 SQLite（可缓存的只有这些），
    而 dict 的组装（含 TYPE_MAP / FORCED_FPS_DOCS / status 派生）必须每次现算，
    否则人工在平台改过的字段会被缓存覆盖回去。

    两个读盘优化（对全量扫描同样生效，不只是加速层）：
      1) timestamp_ns / camera.timestamp_ns 只取 dset[0] 与 dset[-1] 两个元素，
         不再 [:] 拉整个数组。SMB 上这是「传几百 MB」与「传 16 字节」的差别，
         而算 duration / hz 只需要首末两个值。
      2) locking=False：只读扫描时 HDF5 文件锁要走 FUSE→SMB 往返，是纯开销。
         不用 swmr=True——它要求写端 libver='latest'，对已关闭的普通文件会直接抛
         OSError（h5py 官方明确 swmr 只对「写端已打开且用 latest 格式」的文件有意义）。
    """
    try:
        import h5py
    except ImportError:
        print("WARN: 未安装 h5py，无法扫描 HDF5 episode", file=sys.stderr)
        return None

    try:
        with h5py.File(str(full), "r", locking=False) as h5:
            dset = h5.get("timestamp_ns")
            if dset is None:
                return None
            n = int(dset.shape[0]) if dset.shape[0] > 0 else 0
            ts_first = int(dset[0]) if n > 0 else None
            ts_last = int(dset[-1]) if n > 1 else None
            device = _as_str(h5["device_name"][0])
            operator = _as_str(h5["operator_name"][0]) if "operator_name" in h5 else ""
            tval = int(h5["type"][0]) if "type" in h5 else -1
            # 相机空间（与 joint 分离）：camera/timestamp_ns 为相对 ns（首帧归零），
            # 长度=相机帧数、跨度=相机真实采集时长。视频按 cam_dur 反推 fps 生成
            # （build_episodes 跳pin 根治方案A），故前端显示应以 camera_* 为准。
            # 注意：joint 的 num_frames/duration_s 保持原语义不动（auto_judge R2/R4 依赖）。
            cam = h5.get("camera")
            cam_n = 0
            cam_first = None
            cam_last = None
            if cam is not None and "timestamp_ns" in cam:
                cdset = cam["timestamp_ns"]
                cam_n = int(cdset.shape[0]) if cdset.shape[0] > 0 else 0
                cam_first = int(cdset[0]) if cam_n > 0 else None
                cam_last = int(cdset[-1]) if cam_n > 1 else None
    except Exception as e:
        print(f"WARN: 读取 {full} 失败: {e}", file=sys.stderr)
        return None

    return {
        "n": n, "ts_first": ts_first, "ts_last": ts_last,
        "cam_n": cam_n, "cam_first": cam_first, "cam_last": cam_last,
        "device": device, "operator": operator, "tval": tval,
    }


def _assemble_episode(raw: dict, doc_id: str, rel_path: str, root_name: str) -> dict:
    """把 raw 原始标量装配成 episode 记录（不含 joints 大数组）。

    抽成独立函数是为了让「DB 命中」与「全量重扫」两条路径走【同一份】装配逻辑：
    字段集合、字段顺序、派生规则（TYPE_MAP / _episode_status / FORCED_FPS_DOCS）
    因此完全一致，app.py 依赖的 dict 形状不会因走加速层而变。

    人工可改字段（label/note/status/_imported/_video_*）一律在此现算默认值，
    DB 里根本没有这些列，从根上杜绝「缓存把人工标注覆盖回去」。
    """
    n = raw["n"]
    dur = ((raw["ts_last"] - raw["ts_first"]) / 1e9) if n > 1 else 0.0
    hz = (n - 1) / dur if dur > 0 else 0.0
    start = (datetime.fromtimestamp(raw["ts_first"] / 1e9).isoformat()
             if n > 0 and raw["ts_first"] else "")
    cam_n = raw["cam_n"]
    cam_dur = ((raw["cam_last"] - raw["cam_first"]) / 1e9) if cam_n > 1 else 0.0
    # 强制帧率清单（config.FORCED_FPS_DOCS）：命中后 camera_duration_s = 帧数/fps，
    # 绕过异常相机时间戳（AF3A-5 跨度 377s 反推 2.65fps → 慢放）；
    # 重扫也不会被相机时间戳覆盖回原值。
    # 注意放在装配期（而非入库期）：改 config 立即生效，无需重建索引。
    _ff = config.FORCED_FPS_DOCS.get(doc_id)
    if _ff and _ff > 0 and cam_n > 0:
        cam_dur = cam_n / float(_ff)

    tval = raw["tval"]
    device = raw["device"]
    ctype, ctype_zh = TYPE_MAP.get(tval, (f"type{tval}", f"类型{tval}"))
    epid = Path(rel_path).stem
    return {
        "collection_id": epid,
        "episode_id": epid,
        "device_id": doc_device(doc_id) or device,
        "device_name": device,
        "collector": raw["operator"],
        "collection_type": ctype,
        "collection_type_zh": ctype_zh,
        "start_time": start,
        "duration_s": round(dur, 3),
        "num_frames": n,
        "camera_num_frames": cam_n,
        "camera_duration_s": round(cam_dur, 3),
        "hz": round(hz, 2),
        "status": _episode_status(hz),
        "label": "",
        "note": "",
        "_imported": False,
        "_video_left": None,
        "_video_right": None,
        "_video_merged": None,
        "_h5_rel": rel_path,   # 相对于其源根的相对路径（运行时预处理产物按 doc_id 定位，不依赖此值）
        "_h5_root": root_name,  # 源根名称：origin / home_sampled，供 build_episodes 离线还原 HDF5
        "joints": [],
    }


def extract_episode_from_hdf5(doc_id: str, rel_path: str, root_name: str) -> dict:
    """读单个 HDF5 的元数据生成 episode 记录（不含 joints 大数组）。

    对外签名与返回值保持不变 —— import_new_data.py / scripts/import_one_doc.py /
    scripts/_archive/sync_episodes_json.py 都在复用本函数，不能改。
    内部改为 _read_hdf5_raw + _assemble_episode 两步，便于索引层复用。
    """
    root_map = {name: path for name, path in config.DOC_SOURCE_ROOTS}
    full = root_map.get(root_name, config.SMB_ORIGIN) / rel_path
    try:
        if not full.exists():
            return None
    except OSError:
        # 扫描中途挂载丢失：伪路径 exists() 会抛 OSError，降级为「跳过该 episode」
        return None
    raw = _read_hdf5_raw(full, doc_id)
    if raw is None:
        return None
    return _assemble_episode(raw, doc_id, rel_path, root_name)


def _is_our_scan(ep_path: Path) -> bool:
    """判断 episodes.json 是否由本扫描器生成（带标签）。"""
    try:
        data = json.loads(ep_path.read_text(encoding="utf-8"))
        return data.get("_source") == "hdf5_scan"
    except Exception:
        return False


def _iter_doc_dirs(root_path: Path, max_depth: int = 3):
    """递归收集某源根下所有符合 DOC_RE 的文档目录。

    home_sampled 下存在「分类文件夹套真实文档」的布局
    （如 open_door_without_going_inside/ 内含 2 个 YYYYMMDD_XXX 文档），
    故需跨层级寻找。已命中的文档目录本身不再下钻，其余非匹配子目录继续下钻。
    """
    stack = [(root_path, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            entries = sorted(d.iterdir())
        except (OSError, PermissionError):
            continue
        for e in entries:
            if not e.is_dir() or e.name.startswith("."):
                continue
            if DOC_RE.match(e.name):
                yield e  # 命中文档目录：yield 但不下钻其内部
            elif depth < max_depth:
                stack.append((e, depth + 1))  # 非匹配子目录：继续下钻


def _root_available(path: Path) -> bool:
    """对 gvfs/smb 伪路径做存在性探测。

    挂载丢失时，gvfs 不会返回 False，而是对 exists()/stat() 抛
    OSError [Errno 22] Invalid argument（伪路径无法 stat）。
    若此处不捕获，run.sh 的 `set -e` 会因异常终止整个脚本，
    导致 gunicorn 永远起不来、服务彻底瘫痪。
    故捕获后返回 False，标记该源根「暂不可用」并跳过，但服务照常启动。
    """
    try:
        return path.exists()
    except OSError as e:
        print(f"WARN: 源根探测异常（可能挂载已丢失）: {path} -> {e}", file=sys.stderr)
        return False


def _index_or_none():
    """尝试打开 HDF5 元数据索引加速层；任何失败都返回 None（调用方走原全量扫描）。

    单独包一层，是为了让 scan_and_init 主流程保持「拿不到索引就当没这回事」，
    不必在业务逻辑里到处 try/except。
    """
    try:
        import h5_index
        return h5_index.H5Index.open()
    except Exception as e:  # noqa: BLE001 —— 索引层是纯加速器，绝不能拖垮扫描
        print(f"WARN: HDF5 索引加速层不可用（{type(e).__name__}: {e}），回退到原有全量扫描",
              file=sys.stderr)
        return None


def _carry_over_manual_fields(new_eps: list, doc_id: str):
    """把旧 episodes.json 里【人工改过】的字段搬到新结果上。

    为什么必须做：label / note / status / _imported / _video_* 是人在标注平台里改的
    （Keyframes 导出、导入标记等），不是从 HDF5 读出来的。DB 里压根没有这些列，
    但「重扫后重写 episodes.json」这一步本身就会把它们重置成默认值 —— 等于机器
    把人的标注擦了。加速层命中 DB 时同样要保住它们，否则「走缓存」和「走全扫」
    两条路径产出的 JSON 就不一致了。

    口径：以 episode_id 为键，只搬人工可改字段；HDF5 派生的字段（帧数/时长/hz…）
    一律用新值——那些本来就该随裁剪结果更新。
    """
    ep_path = config.DOCUMENTS_DIR / doc_id / "episodes.json"
    if not ep_path.exists():
        return new_eps
    try:
        old = json.loads(ep_path.read_text(encoding="utf-8")).get("episodes", [])
    except Exception:
        return new_eps
    old_map = {e.get("episode_id"): e for e in old if isinstance(e, dict)}
    if not old_map:
        return new_eps
    for ep in new_eps:
        prev = old_map.get(ep.get("episode_id"))
        if not prev:
            continue
        for k in ("label", "note", "status", "_imported",
                  "_video_left", "_video_right", "_video_merged"):
            if k in prev:
                ep[k] = prev[k]
    return new_eps


def scan_and_init():
    config.DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
    raw_roots = [(name, Path(p)) for name, p in config.DOC_SOURCE_ROOTS]
    # 可选跳过源根（env 门控，默认空=行为不变）：import_new_data.py --full 会传
    # QC_SKIP_SOURCE_ROOTS=origin（origin 这批数据已完成，见该脚本 SKIP_SOURCE_ROOTS）
    _skip_roots = {s.strip() for s in os.environ.get("QC_SKIP_SOURCE_ROOTS", "").split(",") if s.strip()}
    if _skip_roots:
        print(f"SKIP 源根（env QC_SKIP_SOURCE_ROOTS）: {', '.join(sorted(_skip_roots))}", file=sys.stderr)
    # 逐个探测可用性；不可用的（挂载丢失 / 权限异常）标记并跳过，但【不崩溃】
    roots = []
    missing = []
    for name, p in raw_roots:
        if name in _skip_roots:
            continue
        if _root_available(p):
            roots.append((name, p))
        else:
            missing.append(name)
            print(f"WARN: 源根 [{name}] 不可用（未挂载或探测失败），跳过: {p}", file=sys.stderr)
    if missing:
        print(f"WARN: 共 {len(missing)} 个源根不可用: {', '.join(missing)} —— 服务仍正常启动，"
              f"仅对应数据源暂缺；重挂 SMB 后重启即恢复", file=sys.stderr)

    # 熔断保护（2026-09-02 事故）：所有源根都不可用时，绝不覆盖已有【非空】索引。
    # 否则一次"挂载丢失期间"的扫描就会用空列表擦掉全部文档（roots=[] → out_docs=[]
    # → index.json 被写成 {"documents":[]}），前端直接显示"暂无文档"，而本地
    # <doc_id>/episodes.json 其实都还在。此时保留原索引、直接返回。
    # 恢复文档列表：离线按 doc 重建用 scripts/import_one_doc.py（读本地 episodes.json 合并进 index.json，无需 SMB）；
    #   全量重扫用 backend/tools/import_all_docs.sh（需 SMB，会删 index.json 后 RESCAN=1）。rebuild_index_json.py 已退役。
    if not roots:
        idx_path = config.DOCUMENTS_DIR / "index.json"
        if idx_path.exists():
            try:
                idx = json.loads(idx_path.read_text(encoding="utf-8"))
                if idx.get("documents"):
                    print(f"ABORT: 所有源根均不可用（SMB 未挂载或挂载已死），而已存在含 "
                          f"{len(idx['documents'])} 个文档的 index.json —— 保留原索引，不覆盖。"
                          f"请重挂 SMB 后再扫描。", file=sys.stderr)
                    return idx.get("documents", [])
            except Exception:
                pass

    force = os.environ.get("RESCAN") == "1"
    # 各【可用】源根 mtime 联合作为缓存键（挂载丢失的源根不计入，避免每次都误判重扫）
    roots_mtime = {name: p.stat().st_mtime for name, p in roots}
    cache_path = config.DOCUMENTS_DIR / ".scan_cache.json"
    cached = {}
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cached = {}

    # 索引加速层：必须在「跳过扫描」判定【之前】打开。
    # 顺序很关键 —— 见下面关于 roots_mtime 早退的说明。
    idx_obj = _index_or_none()
    if idx_obj is not None:
        print(f"索引加速层: 已启用（DB={idx_obj.db_path}，命中则完全不碰 h5py）")
    else:
        print("索引加速层: 未启用，使用原有全量扫描路径")

    # 全量跳过：所有【可用】源根 mtime 均未变 且 非强制 且 已有 index.json → 直接复用
    #
    # 索引层启用时【故意不走这条早退】。原因：源根目录 mtime 只在「增删文件」时变，
    # 而裁剪 HDF5（trim_hdf5_by_keyframes.py 用 gio copy 覆盖原文件）只改内容、
    # 不改任何目录的 mtime —— 于是源根 mtime 未变 → 这里直接返回 → 裁剪结果永远
    # 不被重新采集，这正是本加速层要修掉的「索引过期」缺陷。
    # 索引层能用「逐文件 stat + 与库内三元组比对」以极低成本（不碰文件内容、
    # 不开 h5py）发现这类内容变化，所以必须让它真正跑起来。
    # 代价：每次启动仍需遍历目录并 stat 一次（远小于打开上千个 HDF5）。
    if (not force) and (idx_obj is None) \
            and cached.get("roots_mtime") == roots_mtime \
            and (config.DOCUMENTS_DIR / "index.json").exists():
        idx = json.loads((config.DOCUMENTS_DIR / "index.json").read_text(encoding="utf-8"))
        print(f"跳过扫描：源根 mtime 均未变，复用 {len(idx.get('documents', []))} 个文档缓存")
        return idx.get("documents", [])

    out_docs = []
    total_eps = 0
    seen = set()  # 跨源根文档名去重，后者撞名跳过（避免 episodes.json 互相覆盖）
    for root_name, root_path in roots:
        # root_path 已在上面确认可用，此处直接扫描，不再 exists() 探测（避免再抛 OSError）
        print(f"扫描源根 [{root_name}]: {root_path}")
        for p in _iter_doc_dirs(root_path):
            if p.name in seen:
                print(f"  SKIP {p.name}: 文档名在源根 [{root_name}] 重复（已先于其他源根注册），跳过避免冲突",
                      file=sys.stderr)
                continue
            # 规则：AF2A-1 为测电流/电量型号，非质检数据，默认跳过不导入 8000 平台
            # 例外：用户明确说"这个要导入"时，才手动处理
            # 精确匹配【型号段】而非子串：文档名格式 <日期>_<型号>[_后缀]。
            # 用子串 "AF2A-1" in name 会误伤 AF2A-11（"AF2A-11" 含 "AF2A-1"），
            # 而 AF2A-11 是正常质检型号（≠ 测电流用的 AF2A-1），必须正常导入。
            # 例：20260828_AF2A-1 → 型号段 "AF2A-1" 跳过；20260721_AF2A-11 → "AF2A-11" 保留。
            _parts = p.name.split("_")
            _model = _parts[1] if len(_parts) > 1 else ""
            if _model == "AF2A-1":
                print(f"  SKIP {p.name}: AF2A-1 为测电流/电量型号，非质检数据，按规则跳过",
                      file=sys.stderr)
                seen.add(p.name)
                continue
            seen.add(p.name)

            ep_path = config.DOCUMENTS_DIR / p.name / "episodes.json"
            # 保护：旧版（无标签）episodes.json 一律保留，不动其 episode_id 体系
            if ep_path.exists() and not force and not _is_our_scan(ep_path):
                try:
                    ex = json.loads(ep_path.read_text(encoding="utf-8")).get("episodes", [])
                    if ex:
                        ensure_doc_workspace(p.name)
                        out_docs.append({
                            "doc_id": p.name, "n_episodes": len(ex),
                            "origin_path": str(p), "updated_at": datetime.now().isoformat(),
                            "source": "legacy",
                        })
                        total_eps += len(ex)
                        print(f"  文档 {p.name}: 保留已有 {len(ex)} 条 episode（legacy，跳过）")
                        continue
                except Exception:
                    pass

            # 否则从 HDF5 扫描（新文档 / 本扫描器生成的旧文档随 mtime 刷新）
            files = find_hdf5_files(root_path, p)
            eps = []
            doc_clean = False
            used_index = False
            if idx_obj is not None:
                # 加速路径：未变更的文件直接读 DB 拼 dict，只有变更/新增的才多进程开 h5py。
                # scan_doc 返回 None = 本轮索引不可用 → 落回下面的原始全量扫描。
                try:
                    res = idx_obj.scan_doc(p.name, root_name, root_path, p, files)
                except Exception as e:  # noqa: BLE001
                    print(f"  WARN: 文档 {p.name} 索引扫描异常（{type(e).__name__}: {e}），"
                          f"本轮回退全量扫描", file=sys.stderr)
                    res = None
                if res is not None:
                    used_index = True
                    eps = res.episodes
                    doc_clean = res.clean
                    # 索引说「源端没变」，但 episodes.json 若不存在（被误删/清理过），
                    # 仍必须重写 —— 否则 app.py 读到空列表，整个文档在界面上消失。
                    if doc_clean and not ep_path.exists():
                        doc_clean = False

            if not used_index:
                # 原有逐文件全量扫描（索引层不可用时的回退路径，行为与改动前一致）
                for epid, rel, _abs in files:
                    rec = extract_episode_from_hdf5(p.name, rel, root_name)
                    if rec:
                        eps.append(rec)

            if not eps:
                continue
            eps.sort(key=lambda r: (r["start_time"] or "", r["episode_id"] or ""))
            ensure_doc_workspace(p.name)
            ep_path.parent.mkdir(parents=True, exist_ok=True)
            if not doc_clean:
                # 重写前先把旧 episodes.json 里人工改过的字段搬过来，
                # 否则全量回退（QC_H5_INDEX=0 或单 doc 索引异常）会把标注清空。
                eps = _carry_over_manual_fields(eps, p.name)
                ep_path.write_text(
                    json.dumps(
                        {"_source": "hdf5_scan", "doc_id": p.name, "episodes": eps},
                        ensure_ascii=False, indent=2,
                    ),
                    encoding="utf-8",
                )
            out_docs.append({
                "doc_id": p.name, "n_episodes": len(eps),
                "origin_path": str(p), "updated_at": datetime.now().isoformat(),
                "source": "hdf5",
            })
            total_eps += len(eps)
            if doc_clean:
                print(f"  文档 {p.name}: {len(eps)} 条 episode 全部命中索引"
                      f"（0 次 h5py 打开，未改动 episodes.json）")
            else:
                print(f"  文档 {p.name}: 扫描 {len(eps)} 条 episode（来自 HDF5，源根 {root_name}）")

    if idx_obj is not None:
        s = idx_obj.stats()
        print(f"索引加速层统计: 命中 {s['hits']} / 实读 {s['reads']} / 跳过坏文件 {s['bad']}"
              f"（省下的 {s['hits']} 次 h5py 打开即为提速来源）")
        idx_obj.close()

    index = {"scanned_at": datetime.now().isoformat(), "roots_mtime": roots_mtime, "documents": out_docs}
    (config.DOCUMENTS_DIR / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    cache_path.write_text(json.dumps({"roots_mtime": roots_mtime}), encoding="utf-8")
    print(f"扫描完成：共 {len(out_docs)} 个文档（源根：{', '.join(n for n, _ in roots)}），{total_eps} 条 episodes")
    return out_docs


if __name__ == "__main__":
    scan_and_init()
