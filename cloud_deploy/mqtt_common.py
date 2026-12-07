# -*- coding: utf-8 -*-
"""
=============================================================================
mqtt_common.py  —  MQTT 数据契约 + 共享处理逻辑 (listener 与 simulator 共用)
=============================================================================

本文件定义"采集端(手机App/4080)  ↔  监听端(你的服务器)"之间的通信契约,
以及监听端收到消息后的核心处理: 打时间戳、算频率、判定状态、汇总统计。

【Topic 结构】(支持 MQTT 通配符 + 和 #)
    factory/robots/{device_id}/collection/{event}
    event ∈ {start, episode, end}

    device_id : 机器人编号, 如 robot_01 (一台物理机器人一个)
    collection: 固定层级词
    event     : start=采集开工, episode=一个回合摘要, end=采集收工

【消息体 JSON 字段】

  ▸ start (采集开工)
      {
        "collection_id": "col_0001",     # 本次采集会话唯一ID
        "collector":     "Alice",         # 采集员(来自App)
        "collection_type": "move_box",    # 采集类型(英文键)
        "device_id":     "robot_01",      # 机器人编号
        "device_name":   "Robot Wifi",    # App上报的设备显示名
        "app_version":   "1.0.0",         # 可选
        "client_ts":     1719000000.123   # 可选, App端时间(服务器以自己收到时刻为准)
      }

  ▸ episode (一个回合结束时的【低带宽摘要】, 与 frame 解耦)
      {
        "collection_id": "col_0001",
        "episode_id":    "col_0001_e012", # 回合唯一ID
        "num_frames":    480,             # 本回合帧数
        "duration_s":    9.8,             # 本回合持续秒数
        "first_ts":      1719000010.0,    # 可选, 首帧时间
        "last_ts":       1719000019.8     # 可选, 末帧时间
      }
      (hz 由服务器按收到数据计算: (num_frames-1)/duration_s)
      episode 与 frame 的到达顺序不限: 帧可先于或后于摘要到达, 服务器按
      episode_id 归并到同一条回合记录。

  ▸ frame (单帧关节数据, 用于实时可视化 + 逐回合曲线)
      {
        "collection_id": "col_0001",
        "episode_id":    "col_0001_e012", # 所属回合
        "t":             3.45,            # 该回合内相对秒(0..duration_s)
        "chassis_linear_velocity":  0.35,  # 底盘线速度 (m/s)
        "chassis_angular_velocity": 0.12,  # 底盘转向速度 (rad/s)
        "left_j1":  10.0,  "right_j1": -5.0,   # 肩偏航
        "left_j2":  45.0,  "right_j2": 50.0,   # 肩俯仰
        "left_j3":  90.0,  "right_j3": 85.0,   # 肘俯仰
        "left_j4":  20.0,  "right_j4": 25.0,   # 腕俯仰
        "left_j5":  0.0,   "right_j5": 5.0,    # 腕偏航
        "left_thumb": 30.0,  "right_thumb": 32.0,
        "left_index": 25.0,  "right_index": 26.0,
        "left_middle": 22.0, "right_middle": 21.0,
        "left_ring": 18.0,   "right_ring": 17.0,
        "left_pinky": 15.0,  "right_pinky": 14.0,
        "head_neck": 0.0,
        "knee": 110.0,
        "hip": 0.0
      }
      - 监听端自动保存 frame 中所有数值字段(除 collection_id/episode_id/t 等元数据);
      - 服务器会把"最新一帧"写入 machines[dev].joints, 供实时可视化;
      - 该回合全部帧按 t 升序存为 episodes[i].joints 时间线, 供逐回合九宫格。


  ▸ end (采集收工)
      {
        "collection_id": "col_0001",
        "client_ts":     1719000020.0     # 可选
      }

【关键约定】
    * 开始/结束时间 = 服务器【接收到 start / end 消息的时刻】, 不由采集端决定。
    * 帧率(Hz)      = 服务器按【收到的 num_frames 与 duration_s】反算。
    * 监听端只存摘要: 不收图像/原始高带宽关节流, 仅按 episode 存一条
      【降采样后的关节角度时间线】(单回合 ≤ MAX_JOINT_POINTS 点) →
      带宽极低、可实时刷新, 且足以还原逐回合曲线与三机实时姿态。
=============================================================================
"""

import json
import logging
import os
import threading
from datetime import datetime, timedelta

# 业务日: 当天 00:00 ~ 次日 DAY_ROLLOVER_HOUR 视为同一天。
# 例: 7/24 03:00 仍属 7/23; 7/24 04:00 起算 7/24(新的一天)。
DAY_ROLLOVER_HOUR = 4

def business_day_key(dt=None):
    dt = dt or datetime.now()
    d = dt.date()
    if dt.hour < DAY_ROLLOVER_HOUR:
        d = d - timedelta(days=1)
    return d.isoformat()

# ─────────────────────────────────────────────────────────────────────────
# Topic 契约
# ─────────────────────────────────────────────────────────────────────────
TOPIC_BASE = "factory/robots"
TOPIC_WILDCARD = "factory/robots/+/collection/#"   # 监听端订阅此通配符
EVENT_START = "start"
EVENT_EPISODE = "episode"
EVENT_END = "end"
EVENT_FRAME = "frame"


def topic_for(device_id: str, event: str) -> str:
    """构造某机器人某事件的发布主题。"""
    return f"{TOPIC_BASE}/{device_id}/collection/{event}"


def parse_topic(topic: str):
    """
    解析 topic → (device_id, event) 或 None(格式不符)。
    期望形如: factory/robots/{device_id}/collection/{event}
    """
    parts = topic.split("/")
    if len(parts) != 5:
        return None
    if parts[0] != "factory" or parts[1] != "robots" or parts[3] != "collection":
        return None
    return parts[2], parts[4]


# 采集类型: 英文键 → 中文展示
TYPE_ZH = {
    "move_box": "搬箱子",
    "open_door": "开关门",
    "pick_place_bottle": "捡放瓶子",
}


def type_zh(key):
    return TYPE_ZH.get(key, key or "未知")


# ─────────────────────────────────────────────────────────────────────────
# 关节数据契约 (可视化 / 逐回合曲线共用)
# 监听端不再使用固定字段白名单: frame 消息中除元数据字段外, 所有数值字段
# 均视为关节数据并持久化, 以便兼容后续新增的关节(手指、手臂 J1-J5、头颈、
# 膝、臀、底盘速度等)。前端按 CHARTS 配置挑选关心的键渲染。
# 元数据字段: collection_id / episode_id / t / event / client_ts
# ─────────────────────────────────────────────────────────────────────────
_FRAME_META_KEYS = {"collection_id", "episode_id", "t", "event", "client_ts", "_source"}

# 保留一份旧版参考关节列表(兼容旧模拟器/测试脚本), 但生产逻辑已改为动态读取
JOINT_KEYS = [
    "shoulder", "elbow", "forearm", "wrist",
    "thumb", "index", "middle", "ring", "pinky",
    "left_thumb", "right_thumb", "left_index", "right_index",
    "left_middle", "right_middle", "left_ring", "right_ring",
    "left_pinky", "right_pinky",
    "left_j1", "right_j1", "left_j2", "right_j2", "left_j3", "right_j3",
    "left_j4", "right_j4", "left_j5", "right_j5",
    "chassis_linear_velocity", "chassis_angular_velocity",
    "head_neck", "knee", "hip",
]
JOINT_RANGES = {
    "shoulder": (40, 150), "elbow": (25, 115), "forearm": (-22, 210), "wrist": (12, 82),
    "thumb": (8, 68), "index": (0, 62), "middle": (0, 60), "ring": (2, 56), "pinky": (-2, 48),
    "left_thumb": (0, 90), "right_thumb": (0, 90),
    "left_index": (0, 90), "right_index": (0, 90),
    "left_middle": (0, 90), "right_middle": (0, 90),
    "left_ring": (0, 90), "right_ring": (0, 90),
    "left_pinky": (0, 90), "right_pinky": (0, 90),
    "left_j1": (-180, 180), "right_j1": (-180, 180),
    "left_j2": (-180, 180), "right_j2": (-180, 180),
    "left_j3": (-180, 180), "right_j3": (-180, 180),
    "left_j4": (-180, 180), "right_j4": (-180, 180),
    "left_j5": (-180, 180), "right_j5": (-180, 180),
    "chassis_linear_velocity": (-2.0, 2.0),
    "chassis_angular_velocity": (-3.0, 3.0),
    "head_neck": (-60, 60), "knee": (0, 140), "hip": (-45, 45),
}
# 单回合关节时间线最大点数: 超过则自动减半降采样(防内存无限增长)
MAX_JOINT_POINTS = 120


# ─────────────────────────────────────────────────────────────────────────
# 实时接收状态阈值 (与离线清洗 step2 的判定无关, 这是"收到数据好不好"的实时判定)
# ─────────────────────────────────────────────────────────────────────────
TARGET_HZ = 50.0          # 目标采样率
HZ_SMOOTH = 45.0          # 平均Hz ≥ 此值 → 顺畅
HZ_MARGINAL = 35.0        # 平均Hz ≥ 此值 → 勉强; 低于 → 不可用
HZ_MIN_BAD = 15.0         # 任一回合Hz < 此值 → 直接判定不可用(严重丢帧)


# ─────────────────────────────────────────────────────────────────────────
# 共享状态
# ─────────────────────────────────────────────────────────────────────────
LOCK = threading.Lock()
STATE = {
    "server_started": datetime.now().isoformat(timespec="seconds"),
    "day": business_day_key(),
    "collections": {},   # collection_id -> 详情
    "machines": {},      # device_id     -> 机器汇总
}

# ─────────────────────────────────────────────────────────────────────────
# 状态持久化: 落盘到 state.json + 按业务日自动清零
# ─────────────────────────────────────────────────────────────────────────
STATE_FILE = os.path.join(os.path.dirname(__file__), "state.json")
SAVE_INTERVAL = 60  # 落盘周期(秒)
IMPORTS_DIR = os.path.join(os.path.dirname(__file__), "imports")

# 离线导入时 JointStatus.txt 的 25 列语义, 与 import_offline.py 保持一致
_JOINT_FILE_KEYS = [
    "chassis_linear_velocity", "chassis_angular_velocity",
    "left_thumb", "left_index", "left_middle", "left_ring", "left_pinky",
    "right_thumb", "right_index", "right_middle", "right_ring", "right_pinky",
    "left_j1", "left_j2", "left_j3", "left_j4", "left_j5",
    "right_j1", "right_j2", "right_j3", "right_j4", "right_j5",
    "head_neck", "knee", "hip",
]


def _sanitize_filename(name: str) -> str:
    """把 ID 中可能非法的文件名字符替换掉(与 import_offline.py 保持一致)。"""
    return name.replace("/", "_").replace("\\", "_").replace(":", "_")

# ─────────────────────────────────────────────────────────────────────────
# 标签归档文档(HDF5, 两个文件: pass.h5 / fail.h5)
# 前端/接口一旦把某回合标为 pass / fail(点「上传」或选标签下拉), 立即把该回合
# 的完整采集数据(含逐帧关节时间线 joints)写入对应 h5 文件: 每个回合 = 一个
# HDF5 group(按 "collection_id::episode_id" 命名, 关节时间线存为 dataset
# 'joints'[n,keys] + 't'[n], 标量字段存 group attrs)。同一回合再次归档时
# 【覆盖】同名 group(备注等改动即时生效); 改标签则自动从另一个文件移除旧记录;
# 空标签则从两个文件都移除该回合。依赖 h5py(numpy)。
# 注意: h5py 为懒加载, 若服务器运行环境未安装 h5py, 归档会静默跳过(主服务不受影响)。
# ─────────────────────────────────────────────────────────────────────────
LABEL_PASS_FILE = os.path.join(os.path.dirname(__file__), "pass.h5")
LABEL_FAIL_FILE = os.path.join(os.path.dirname(__file__), "fail.h5")
_LABEL_LOCK = threading.Lock()


def _json_safe(obj):
    """STATE 中 set 不可 JSON 序列化, 这里转成 sorted list(递归)。"""
    if isinstance(obj, set):
        return sorted(obj)
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def save_state():
    """带锁把 STATE 落盘(原子写)。
    若业务日已翻过(跨过凌晨 DAY_ROLLOVER_HOUR), 先就地清空再落盘。"""
    global STATE
    with LOCK:
        cur = business_day_key()
        if STATE.get("day") != cur:
            STATE["collections"].clear()
            STATE["machines"].clear()
            STATE["day"] = cur
        payload = _json_safe(STATE)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def load_state():
    """启动时调用: 磁盘有"同业务日"快照则恢复; 否则丢弃(视为新的一天)。
    返回 "loaded" | "rolled" | "fresh" 便于日志提示。"""
    global STATE
    if not os.path.exists(STATE_FILE):
        STATE["day"] = business_day_key()
        return "fresh"
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        STATE["day"] = business_day_key()
        return "fresh"
    if data.get("day") != business_day_key():
        # 磁盘是昨天的 → 丢弃, 今天重新开始
        STATE["collections"].clear()
        STATE["machines"].clear()
        STATE["day"] = business_day_key()
        return "rolled"
    for m in data.get("machines", {}).values():
        m["collectors"] = set(m.get("collectors", []))
    STATE = data
    STATE["day"] = business_day_key()
    return "loaded"


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def _quality_status(col):
    """根据收到数据反算本次采集的质量状态(实时判定)。"""
    eps = col["episodes"]
    if col["n_episodes"] == 0:
        return "异常(空)"
    hz_list = [e["hz"] for e in eps if e["hz"]]
    if not hz_list:
        return "异常(无Hz)"
    avg_hz = sum(hz_list) / len(hz_list)
    min_hz = min(hz_list)
    if avg_hz < HZ_MARGINAL or min_hz < HZ_MIN_BAD:
        return "不可用"
    if avg_hz < HZ_SMOOTH:
        return "勉强"
    return "顺畅"


def episode_status(ep: dict) -> str:
    """单个回合(一条采集数据)的实时质量状态, 由服务器按收到 Hz 反算。"""
    hz = ep.get("hz") or 0
    if hz < HZ_MIN_BAD:
        return "不可用"
    if hz < HZ_MARGINAL:
        return "勉强"
    return "顺畅"


def auto_label(hz: float) -> str:
    """按回合实时质量自动打 OK/Not-OK 标签:
       顺畅 → 'pass'(可用), 不可用 → 'fail', 勉强 → '' (不打标签, 留待人工)。
       用户可在前端手动改成 pass / fail / 空。
       任一标签(pass/fail)一旦设置, 该回合完整采集数据即归档进 cloud_deploy 下
       对应的 pass.h5 / fail.h5(见 _archive_label)。"""
    st = episode_status({"hz": hz})
    if st == "顺畅":
        return "pass"
    if st == "不可用":
        return "fail"
    return ""


def get_episodes(start_str: str, end_str: str, collection_type: str = None):
    """
    按时间范围(采集开始时间)和任务类型筛选, 返回平铺的回合列表(不再按采集会话分组)。
    时间字符串为 ISO 格式(如 2026-07-24T10:00), 两端均包含。
    """
    try:
        start = datetime.fromisoformat(start_str)
        end = datetime.fromisoformat(end_str)
    except Exception:
        return {"error": "invalid time format"}
    if end < start:
        return {"error": "end before start"}

    with LOCK:
        rows = []
        for c in STATE["collections"].values():
            if collection_type and c.get("collection_type") != collection_type:
                continue
            try:
                col_start = datetime.fromisoformat(c["start_time"])
            except Exception:
                continue
            if not (start <= col_start <= end):
                continue
            for e in c.get("episodes", []):
                rows.append({
                    "collection_id": c["collection_id"],
                    "episode_id": e.get("episode_id"),
                    "collector": c.get("collector"),
                    "collection_type": c.get("collection_type"),
                    "collection_type_zh": c.get("collection_type_zh"),
                    "device_id": c.get("device_id"),
                    "device_name": c.get("device_name"),
                    "start_time": c.get("start_time"),
                    "duration_s": e.get("duration_s"),
                    "num_frames": e.get("num_frames"),
                    "hz": e.get("hz"),
                    "status": episode_status(e),
                    "label": e.get("label", ""),
                    "note": e.get("note", ""),
                    "_imported": e.get("_imported", False),
                    "_video_left": e.get("_video_left"),
                    "_video_right": e.get("_video_right"),
                    "_video_merged": e.get("_video_merged"),
                    "_camera_timestamps_us": e.get("_camera_timestamps_us"),
                })
        rows.sort(key=lambda r: (r["start_time"] or "", r["episode_id"] or ""))
        return {"start": start_str, "end": end_str, "type": collection_type, "count": len(rows), "episodes": rows}


def apply_event(ev: dict, device_id: str = None, event: str = None):
    """
    处理一条已解析的事件(由 listener 在收到 MQTT 消息后调用)。
    ev 为消息体 dict; device_id / event 可由 topic 解析得到(优先用 topic,
    因为采集端可能漏填 device_id)。
    返回确认 dict。
    """
    cid = ev.get("collection_id")
    if not cid:
        return {"ok": False, "error": "missing collection_id"}
    pending_export = []   # 锁外待导出回合(EVENT_END 时填充)

    with LOCK:
        # ── start: 服务器收到时刻 = 开始时间 ──
        if event == EVENT_START:
            dev = device_id or ev.get("device_id", "unknown")
            name = ev.get("device_name", "Robot Wifi")
            STATE["collections"][cid] = {
                "collection_id": cid,
                "collector": ev.get("collector", "unknown"),
                "collection_type": ev.get("collection_type", "unknown"),
                "collection_type_zh": type_zh(ev.get("collection_type")),
                "device_id": dev,
                "device_name": name,
                "start_time": now_iso(),
                "end_time": None,
                "status": "collecting",
                "quality_status": None,
                "episodes": [],
                "n_episodes": 0,
                "total_frames": 0,
            }
            _touch_machine(dev, name, ev.get("collector"), now_iso())
            return {"ok": True, "server_time": now_iso()}

        # ── episode: 累积回合摘要(低带宽) ──
        #  与 frame 事件解耦: 帧可在摘要之前或之后到达, 按 episode_id 归并,
        #  不会出现重复回合记录。
        if event == EVENT_EPISODE:
            col = STATE["collections"].get(cid)
            if not col:
                return {"ok": False, "error": "unknown collection_id (no start?)"}
            ep_id = ev.get("episode_id")
            n = int(ev.get("num_frames", 0))
            dur = float(ev.get("duration_s", 0))
            # 帧率以【服务器按收到数据反算】为准
            hz = round((n - 1) / dur, 2) if dur > 0 else 0.0
            existing = next((e for e in col["episodes"]
                             if e.get("episode_id") == ep_id), None)
            if existing:
                # 帧先到、摘要后达: 仅补统计字段; 占位回合的真实帧数在此计入
                if existing["num_frames"] == 0:
                    col["total_frames"] += n
                existing["num_frames"] = n
                existing["duration_s"] = round(dur, 3)
                existing["hz"] = hz
                existing["received_at"] = now_iso()
                # 摘要到达时才确定最终 Hz → 补打自动标签(仅当未被人工覆盖)
                if not existing.get("_manual_label"):
                    new_label = auto_label(hz)
                    existing["label"] = new_label
                    _archive_label(col, existing, new_label)  # 自动打标也归档
            else:
                new_label = auto_label(hz)
                ep = {
                    "episode_id": ep_id,
                    "num_frames": n,
                    "duration_s": round(dur, 3),
                    "hz": hz,
                    "label": new_label,
                    "note": "",
                    "_manual_label": False,
                    "received_at": now_iso(),
                    "joints": [],
                }
                col["episodes"].append(ep)
                col["n_episodes"] += 1
                col["total_frames"] += n
                _archive_label(col, ep, new_label)  # 自动打标也归档
            _touch_machine(col["device_id"], col["device_name"],
                          col["collector"], now_iso())
            return {"ok": True}

        # ── frame: 单帧关节角度(实时), 用于三机姿态 + 逐回合曲线 ──
        if event == EVENT_FRAME:
            col = STATE["collections"].get(cid)
            if not col:
                return {"ok": False, "error": "unknown collection_id (no start?)"}
            dev = device_id or col["device_id"]
            ep_id = ev.get("episode_id")
            if not ep_id:
                return {"ok": False, "error": "missing episode_id"}
            ep = next((e for e in col["episodes"]
                       if e.get("episode_id") == ep_id), None)
            if ep is None:
                # 帧先于摘要到达: 先建占位回合, 待 episode 摘要补齐统计
                ep = {
                    "episode_id": ep_id,
                    "num_frames": 0,
                    "duration_s": 0.0,
                    "hz": 0.0,
                    "label": "",
                    "note": "",
                    "_manual_label": False,
                    "received_at": now_iso(),
                    "joints": [],
                }
                col["episodes"].append(ep)
                col["n_episodes"] += 1   # 占位; 真实帧数在 episode 摘要到达时计入
            pt = {"t": round(float(ev.get("t", len(ep["joints"]) * 0.1)), 3)}
            # 动态保存所有数值字段(元数据字段除外), 兼容新增关节
            for k, v in ev.items():
                if k in _FRAME_META_KEYS:
                    continue
                try:
                    pt[k] = round(float(v), 2)
                except (TypeError, ValueError):
                    pass
            ep.setdefault("joints", []).append(pt)
            # 单回合关节时间线上限保护: 实时采集超限则减半降采样, 避免内存无限增长;
            # 离线导入(_source=offline)保留完整时间线, 供后续回放/折线图使用。
            if ev.get("_source") != "offline":
                js = ep["joints"]
                if len(js) > MAX_JOINT_POINTS:
                    ep["joints"] = js[::2]
            # 更新机器当前姿态(最新一帧): 保留除时间 t 以外的所有关节键
            m = STATE["machines"].get(dev)
            if m is not None:
                m["joints"] = {k: pt[k] for k in pt if k != "t"}
            return {"ok": True}

        # ── end: 服务器收到时刻 = 结束时间, 并判定质量状态 ──
        if event == EVENT_END:
            col = STATE["collections"].get(cid)
            if not col:
                return {"ok": False, "error": "unknown collection_id (no start?)"}
            col["end_time"] = now_iso()
            col["status"] = "finished"
            col["quality_status"] = _quality_status(col)
            # 采集收工: 补归档所有已打标签回合, 确保最终记录含【完整】逐帧关节
            # 时间线(兼容 episode 摘要早于 frame 到达的乱序场景); 改标签时
            # _archive_label 内部会先移除旧记录再写入, 不会重复。
            for e in col["episodes"]:
                if e.get("label") in ("pass", "fail"):
                    _archive_label(col, e, e["label"])
            # 收集已打标签回合, 在【锁外】导出到 EXPORT_BASE(raw/outcome),
            # 避免磁盘 I/O 阻塞主服务; 不直接 return, 落到 with 块外处理。
            pending_export = [(col, e) for e in col["episodes"]
                              if e.get("label") in ("pass", "fail")]

        else:
            return {"ok": False, "error": f"unknown event: {event}"}

    # ── 锁已释放: 把已打标签回合导出到 EXPORT_BASE(raw/outcome) ──
    for c, e in pending_export:
        _export_episode(c, e)
    return {"ok": True}


def _touch_machine(dev, name, collector, ts):
    m = STATE["machines"].setdefault(dev, {
        "device_id": dev,
        "device_name": name,
        "n_collections": 0,
        "n_episodes": 0,
        "total_frames": 0,
        "collectors": set(),
        "joints": None,        # 最新一帧关节姿态(由 frame 事件更新)
        "last_active": None,
    })
    m["device_name"] = name or m["device_name"]
    if collector:
        m["collectors"].add(collector)
    m["last_active"] = ts


def build_stats():
    """把当前状态汇总成网页需要的统计快照(JSON)。"""
    with LOCK:
        cols = list(STATE["collections"].values())

        total_frames = sum(c["total_frames"] for c in cols)
        total_eps = sum(c["n_episodes"] for c in cols)

        # ── 逐采集会话(会话明细) ──
        col_view = []
        for c in cols:
            eps = c["episodes"]
            avg_hz = round(sum(e["hz"] for e in eps) / len(eps), 2) if eps else 0
            start = datetime.fromisoformat(c["start_time"])
            end = datetime.fromisoformat(c["end_time"]) if c["end_time"] else datetime.now()
            wall = round((end - start).total_seconds(), 1)
            # 逐回合明细(下钻用): 每条采集数据 = 一个回合, 带各自的状态
            eps_view = [{
                "episode_id": e["episode_id"],
                "num_frames": e["num_frames"],
                "duration_s": e["duration_s"],
                "hz": e["hz"],
                "status": episode_status(e),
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
                "quality_status": c["quality_status"],
                "n_episodes": c["n_episodes"],
                "total_frames": c["total_frames"],
                "avg_hz": avg_hz,
                "episodes": eps_view,
            })

        # ── 按采集类型聚合(含可下钻的每次会话明细) ──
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
            # 会话明细(下钻用)
            eps = c["episodes"]
            avg_hz = round(sum(e["hz"] for e in eps) / len(eps), 2) if eps else 0
            start = datetime.fromisoformat(c["start_time"])
            end = datetime.fromisoformat(c["end_time"]) if c["end_time"] else datetime.now()
            wall = round((end - start).total_seconds(), 1)
            b["sessions"].append({
                "collection_id": c["collection_id"],
                "collector": c["collector"],
                "device_id": c["device_id"],
                "device_name": c["device_name"],
                "start_time": c["start_time"],
                "end_time": c["end_time"],
                "wall_seconds": wall,
                "quality_status": c["quality_status"],
                "n_episodes": c["n_episodes"],
                "total_frames": c["total_frames"],
                "avg_hz": avg_hz,
            })
            if avg_hz:
                b["hz_sum"] += avg_hz
        # 算平均Hz
        for k, b in by_type.items():
            b["avg_hz"] = round(b["hz_sum"] / b["n_collections"], 2) if b["n_collections"] else 0
            del b["hz_sum"]
            # 会话按开始时间排序
            b["sessions"].sort(key=lambda s: s["start_time"])

        # ── 机器汇总(多机器监管) ──
        machines = []
        for dev, m in STATE["machines"].items():
            # 统计该机器下的会话数/回合/帧
            mc = [c for c in cols if c["device_id"] == dev]
            m_view = {
                "device_id": dev,
                "device_name": m["device_name"],
                "n_collections": len(mc),
                "n_episodes": sum(c["n_episodes"] for c in mc),
                "total_frames": sum(c["total_frames"] for c in mc),
                "collectors": sorted(m["collectors"]),
                "joints": m.get("joints"),
                "last_active": m["last_active"],
                "active": any(c["status"] == "collecting" for c in mc),
            }
            machines.append(m_view)
        machines.sort(key=lambda x: x["device_id"])

        return {
            "server_started": STATE["server_started"],
            "snapshot_at": now_iso(),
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


def _h5_key(collection_id, episode_id):
    """HDF5 group 名: 原样保留, 仅把路径分隔符替换为下划线(避免被当成子组路径)。"""
    return f"{collection_id}::{episode_id}".replace("/", "_").replace("\\", "_")


def _h5_build_joints(np, joints):
    """把逐帧关节 dict 列表 -> (t 一维数组, joints 二维数组[n,keys], keys 列表)。
    缺失值填 NaN, 保证二维数组规整可存。"""
    joints = list(joints or [])
    keys = []
    for pt in joints:
        for k in pt:
            if k != "t" and k not in keys:
                keys.append(k)
    n = len(joints)
    if n == 0:
        return np.empty((0,), dtype="float64"), np.empty((0, 0), dtype="float64"), []
    t = np.array([float(pt.get("t", i * 0.1)) for i, pt in enumerate(joints)], dtype="float64")
    arr = np.full((n, len(keys)), np.nan, dtype="float64")
    for i, pt in enumerate(joints):
        for j, k in enumerate(keys):
            v = pt.get(k)
            if v is not None:
                try:
                    arr[i, j] = float(v)
                except (TypeError, ValueError):
                    pass
    return t, arr, keys


def _h5_write_record(h5, np, key, col, ep, label):
    """在 h5 文件中写入/覆盖某回合 group(先清空同名 group 再建, 实现覆盖语义)。"""
    grp = h5.require_group(key)
    for an in list(grp.attrs.keys()):
        del grp.attrs[an]
    for dn in list(grp.keys()):
        del grp[dn]
    grp.attrs["collection_id"] = str(col.get("collection_id") or "")
    grp.attrs["episode_id"] = str(ep.get("episode_id") or "")
    grp.attrs["device_id"] = str(col.get("device_id") or "")
    grp.attrs["device_name"] = str(col.get("device_name") or "")
    grp.attrs["collector"] = str(col.get("collector") or "")
    grp.attrs["collection_type"] = str(col.get("collection_type") or "")
    grp.attrs["collection_type_zh"] = str(col.get("collection_type_zh") or "")
    grp.attrs["label"] = str(label)
    grp.attrs["note"] = str(ep.get("note") or "")
    grp.attrs["num_frames"] = int(ep.get("num_frames") or 0)
    grp.attrs["duration_s"] = float(ep.get("duration_s") or 0.0)
    grp.attrs["hz"] = float(ep.get("hz") or 0.0)
    grp.attrs["status"] = str(episode_status(ep))
    grp.attrs["tagged_at"] = now_iso()
    t, arr, keys = _h5_build_joints(np, ep.get("joints", []))
    grp.create_dataset("t", data=t)
    if arr.size:
        grp.create_dataset("joints", data=arr)
    grp.attrs["joint_keys"] = ",".join(keys)


def _h5_remove_key(path, key):
    """从 h5 文件移除某回合 group(不存在则忽略)。"""
    if not os.path.exists(path):
        return
    try:
        import h5py
        with h5py.File(path, "a") as h5:
            if key in h5:
                del h5[key]
    except Exception as e:
        logging.warning("标签文档移除记录失败 %s: %s", path, e)


def _archive_label(col: dict, ep: dict, label: str):
    """把回合的完整采集数据写入对应标签 h5 文档(pass.h5 / fail.h5)。
    覆盖语义: 同回合重传 -> 覆盖旧 group; 改标签 -> 从另一文件移除旧记录;
    空标签 -> 从两个文件都移除该回合。懒加载 h5py, 缺失则静默跳过(主服务不受影响)。"""
    key = _h5_key(col.get("collection_id"), ep.get("episode_id"))
    try:
        import h5py
        import numpy as np
    except ImportError:
        logging.warning("h5py/numpy 未安装, 标签归档跳过 (请在运行环境 pip install h5py)")
        return
    pass_f, fail_f = LABEL_PASS_FILE, LABEL_FAIL_FILE
    with _LABEL_LOCK:
        if label not in ("pass", "fail"):
            _h5_remove_key(pass_f, key)
            _h5_remove_key(fail_f, key)
            return
        target = pass_f if label == "pass" else fail_f
        other = fail_f if label == "pass" else pass_f
        _h5_remove_key(other, key)   # 改标签时从旧文件移除
        try:
            with h5py.File(target, "a") as h5:
                _h5_write_record(h5, np, key, col, ep, label)
        except Exception as e:
            logging.warning("写入标签文档失败 %s: %s", target, e)


# ─────────────────────────────────────────────────────────────────────────
# 导出模块: 把质检数据同步写到共享/本地目录
#   raw/     ← 原始关节时序(每回合一份 CSV, 含 t + 各关节键)
#   outcome/ ← 质检判定结果(每回合一份 JSON + 追加式 summary.csv 汇总)
# 由环境变量 EXPORT_BASE 控制: 空 → 不导出(向后兼容); 否则写到
# <EXPORT_BASE>/raw 与 <EXPORT_BASE>/outcome。best-effort, 失败仅记日志,
# 绝不抛出, 不影响主服务 / 归档。
# ─────────────────────────────────────────────────────────────────────────
def get_export_base():
    """返回导出根目录; 空字符串表示不导出。"""
    return (os.environ.get("EXPORT_BASE", "") or "").strip()


def _sanitize(name: str) -> str:
    """文件名安全化: 替换路径分隔符与冒号, 避免被当成层级或时间戳。"""
    return (name or "").replace("/", "_").replace("\\", "_").replace(":", "_")


def _csv_field(s):
    """CSV 单元格转义: 含逗号/引号/换行时加双引号并转义内部引号。"""
    s = "" if s is None else str(s)
    if any(ch in s for ch in (",", '"', "\n", "\r")):
        return '"' + s.replace('"', '""') + '"'
    return s


def _export_episode(col: dict, ep: dict):
    """把单回合导出到 EXPORT_BASE/raw 与 /outcome (best-effort)。

    调用方需保证 ep['joints'] 为最终完整时间线; 建议在 EVENT_END(数据定型)
    或人工 set_episode_meta 时调用, 且放在锁外。
    """
    base = get_export_base()
    if not base:
        return
    try:
        raw_dir = os.path.join(base, "raw")
        out_dir = os.path.join(base, "outcome")
        os.makedirs(raw_dir, exist_ok=True)
        os.makedirs(out_dir, exist_ok=True)

        ep_id = ep.get("episode_id") or "unknown_ep"
        safe = _sanitize(ep_id)
        joints = list(ep.get("joints", []) or [])

        # ── raw: 原始关节时序 CSV ──
        keys = []
        for pt in joints:
            for k in pt:
                if k != "t" and k not in keys:
                    keys.append(k)
        rows = [[str(pt.get("t", ""))] + [_csv_field(pt.get(k)) for k in keys]
                for pt in joints]
        with open(os.path.join(raw_dir, f"{safe}.csv"), "w",
                  encoding="utf-8", newline="") as f:
            f.write(",".join(["t"] + keys) + "\n")
            for r in rows:
                f.write(",".join(r) + "\n")

        # ── outcome: 单回合判定 JSON ──
        record = {
            "collection_id": col.get("collection_id"),
            "episode_id": ep_id,
            "device_id": col.get("device_id"),
            "device_name": col.get("device_name"),
            "collector": col.get("collector"),
            "collection_type": col.get("collection_type"),
            "collection_type_zh": col.get("collection_type_zh"),
            "label": ep.get("label", ""),
            "status": episode_status(ep),
            "hz": ep.get("hz"),
            "duration_s": ep.get("duration_s"),
            "num_frames": ep.get("num_frames"),
            "note": ep.get("note", ""),
            "tagged_at": now_iso(),
        }
        with open(os.path.join(out_dir, f"{safe}.json"), "w",
                  encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)

        # ── outcome: 汇总 CSV(追加, 便于老板 Excel 打开) ──
        summary = os.path.join(out_dir, "summary.csv")
        sfields = ["exported_at", "episode_id", "collection_id", "device_id",
                   "device_name", "collector", "collection_type_zh", "label",
                   "status", "hz", "duration_s", "num_frames", "note"]
        row = [_csv_field(x) for x in [
            now_iso(), ep_id, col.get("collection_id"), col.get("device_id"),
            col.get("device_name"), col.get("collector"),
            col.get("collection_type_zh"), ep.get("label", ""),
            episode_status(ep), ep.get("hz"), ep.get("duration_s"),
            ep.get("num_frames"), ep.get("note", ""),
        ]]
        with open(summary, "a", encoding="utf-8", newline="") as f:
            if not os.path.exists(summary) or os.path.getsize(summary) == 0:
                f.write(",".join(sfields) + "\n")
            f.write(",".join(row) + "\n")
    except Exception as e:
        logging.warning("导出回合 %s 失败(不影响主服务): %s", ep_id, e)


def set_episode_meta(collection_id: str, episode_id: str, label=None, note=None):
    """仅做内存更新(快速, 供 /api/episode/meta 即时返回);
    真正的落盘 / 归档 / 导出由 persist_episode_meta 在后台线程完成, 避免 48MB
    state.json 写入阻塞 gunicorn 单 worker 导致提交卡顿。"""
    with LOCK:
        col = STATE["collections"].get(collection_id)
        if not col:
            return {"ok": False, "error": "unknown collection_id"}
        ep = next((e for e in col["episodes"]
                   if e.get("episode_id") == episode_id), None)
        if not ep:
            return {"ok": False, "error": "unknown episode_id"}
        if label is not None:
            ep["label"] = label
            ep["_manual_label"] = bool(label)   # 用户一旦设置即视为人工标签
            # 人工标签同步到 quality_status: pass=可用, fail=不可用, 空=待判定
            if label == "pass":
                col["quality_status"] = "可用"
            elif label == "fail":
                col["quality_status"] = "不可用"
            else:
                col["quality_status"] = "待判定"
        if note is not None:
            ep["note"] = note
    return {"ok": True}


def persist_episode_meta(collection_id: str, episode_id: str):
    """后台持久化: 落盘 state.json + 归档 h5 + 导出 EXPORT_BASE。best-effort, 失败仅记日志。"""
    with LOCK:
        col = STATE["collections"].get(collection_id)
        ep = next((e for e in col["episodes"]
                   if e.get("episode_id") == episode_id), None) if col else None
        arch_label = ep["label"] if ep else None
    if not col or not ep:
        return
    try:
        save_state()
    except Exception as e:
        logging.warning("持久化落盘失败: %s", e)
    try:
        _archive_label(col, ep, arch_label)
    except Exception as e:
        logging.warning("标签归档失败: %s", e)
    try:
        _export_episode(col, ep)
    except Exception as e:
        logging.warning("导出失败: %s", e)


def _load_joints_from_imports(collection_id: str, episode_id: str):
    """从 imports/<cid>/<eid>/JointStatus.txt + joint_timestamp.txt 读取完整关节时间线。"""
    base = os.path.join(IMPORTS_DIR, _sanitize_filename(collection_id), _sanitize_filename(episode_id))
    joint_path = os.path.join(base, "JointStatus.txt")
    ts_path = os.path.join(base, "joint_timestamp.txt")
    if not os.path.isfile(joint_path) or not os.path.isfile(ts_path):
        return None
    try:
        with open(joint_path, "r", encoding="utf-8") as f:
            joint_lines = [ln.strip() for ln in f if ln.strip()]
        with open(ts_path, "r", encoding="utf-8") as f:
            ts_lines = [ln.strip() for ln in f if ln.strip()]
        if len(joint_lines) != len(ts_lines) or not joint_lines:
            return None
        ts_vals = []
        for ln in ts_lines:
            try:
                ts_vals.append(float(ln))
            except ValueError:
                return None
        t0 = ts_vals[0]
        joints = []
        for i, line in enumerate(joint_lines):
            parts = line.split()
            if len(parts) != len(_JOINT_FILE_KEYS):
                return None
            pt = {"t": round((ts_vals[i] - t0) / 1e9, 6)}
            for k, v in zip(_JOINT_FILE_KEYS, parts):
                try:
                    pt[k] = round(float(v), 6)
                except ValueError:
                    return None
            joints.append(pt)
        return joints
    except Exception:
        return None


def get_episode_joints(collection_id: str, episode_id: str):
    """按需返回单个回合的关节时间线(供 /api/joints 接口使用)。

    优先从 imports 目录的原始文本恢复完整数据(避免 STATE 中实时采集的降采样),
    文件缺失或损坏时才回退到内存 STATE。
    """
    # 1) 优先读取 imports 中的完整关节文件(离线导入会复制到这里)
    file_joints = _load_joints_from_imports(collection_id, episode_id)
    if file_joints is not None:
        return {
            "collection_id": collection_id,
            "episode_id": episode_id,
            "joints": file_joints,
            "source": "imports_file",
        }
    # 2) 回退到 STATE(实时采集/旧数据)
    with LOCK:
        col = STATE["collections"].get(collection_id)
        if not col:
            return None
        ep = next((e for e in col["episodes"]
                   if e.get("episode_id") == episode_id), None)
        if not ep:
            return None
        return {
            "collection_id": collection_id,
            "episode_id": episode_id,
            "joints": list(ep.get("joints", [])),
            "source": "state_memory",
        }


def reset_state():
    with LOCK:
        STATE["collections"].clear()
        STATE["machines"].clear()
        STATE["day"] = business_day_key()
    save_state()  # 立即落盘(空), 保证磁盘与内存一致
