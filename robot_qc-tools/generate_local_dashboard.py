#!/usr/bin/env python3
r"""从 robot-qc 文档目录生成静态本地质检看板 HTML。

设计来源：直接复用 D:\Clone\robot-qc-main\multi_user_qc\static\dashboard.html 的
样式与布局（header、统计卡、按类型汇总、采集会话明细、双相机回放、关节折线、
关键帧导出 JSON），但做成单文件、无后端、可离线双击打开。

用法（在服务器上执行，路径可访问 gvfs SMB）：
    python3 generate_local_dashboard.py \
        --doc-dir /run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/home_sampled/20260909_AF3A-5_open_door_with_chassis_move \
        --episodes-root /run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/episodes \
        --out /tmp/local_dashboard_20260909.html

本地预览（无 HDF5 依赖，生成 mock 数据）：
    python generate_local_dashboard.py --mock --out local_dashboard_sample.html
"""
import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

TYPE_MAP = {
    0: ("open_door", "开关门"),
    1: ("move_box", "搬箱子"),
    2: ("pick_place_bottle", "捡放瓶子"),
}


def as_str(v):
    if v is None:
        return ""
    if isinstance(v, (bytes, bytearray)):
        return v.decode("utf-8", "ignore")
    try:
        import numpy as np
        if isinstance(v, np.bytes_):
            return bytes(v).decode("utf-8", "ignore")
    except Exception:
        pass
    s = str(v)
    if s.startswith("b'") and s.endswith("'"):
        return s[2:-1]
    return s


def status_from_hz(hz: float) -> str:
    if hz <= 0:
        return "不可用"
    if hz >= 35.0:
        return "顺畅"
    if hz >= 15.0:
        return "勉强"
    return "不可用"


def extract_meta(h5_path: Path):
    """读取单个 HDF5 的 episode 元数据。"""
    try:
        import h5py
    except ImportError:
        print("WARN: 未安装 h5py，跳过 HDF5 读取", file=sys.stderr)
        return None
    try:
        with h5py.File(h5_path, "r") as h5:
            ts = h5["timestamp_ns"][:]
            n = int(ts.shape[0]) if ts.shape[0] > 0 else 0
            dur = (float(ts[-1]) - float(ts[0])) / 1e9 if n > 1 else 0.0
            hz = (n - 1) / dur if dur > 0 else 0.0
            device = as_str(h5["device_name"][0]) if "device_name" in h5 else ""
            operator = as_str(h5["operator_name"][0]) if "operator_name" in h5 else ""
            tval = int(h5["type"][0]) if "type" in h5 else -1
            start = datetime.fromtimestamp(float(ts[0]) / 1e9).isoformat() if n > 0 and ts[0] else ""
            cam = h5.get("camera")
            cam_n = 0
            cam_dur = 0.0
            if cam is not None and "timestamp_ns" in cam:
                cts = cam["timestamp_ns"][:]
                cam_n = int(cts.shape[0]) if cts.shape[0] > 0 else 0
                cam_dur = (float(cts[-1]) - float(cts[0])) / 1e9 if cam_n > 1 else 0.0
    except Exception as e:
        print(f"WARN: 读取 {h5_path} 失败: {e}", file=sys.stderr)
        return None

    ctype, ctype_zh = TYPE_MAP.get(tval, (f"type{tval}", f"类型{tval}"))
    epid = h5_path.stem
    return {
        "episode_id": epid,
        "device_name": device,
        "collector": operator,
        "collection_type": ctype,
        "collection_type_zh": ctype_zh,
        "start_time": start,
        "duration_s": round(dur, 3),
        "num_frames": n,
        "camera_num_frames": cam_n,
        "camera_duration_s": round(cam_dur, 3),
        "hz": round(hz, 2),
        "status": status_from_hz(hz),
        "label": "",
        "note": "",
    }


def extract_joints(h5_path: Path, max_points: int = 200):
    """提取关节位置曲线并降采样，用于前端折线图。"""
    try:
        import h5py
        import numpy as np
    except ImportError:
        return {}
    try:
        with h5py.File(h5_path, "r") as h5:
            if "joint_data" not in h5 or "timestamp_ns" not in h5:
                return {}
            jd = h5["joint_data"][:]
            ts = h5["timestamp_ns"][:]
            t = (ts - ts[0]) / 1e9
            pos = jd[:, 0::3]  # 24 joints position
            n = len(t)
            if n <= max_points:
                idx = list(range(n))
            else:
                step = n / max_points
                idx = sorted(set(min(n - 1, int(round(i * step))) for i in range(max_points)))
            return {
                "t": [round(float(t[i]), 3) for i in idx],
                "data": [[round(float(pos[i, j]), 4) for j in range(pos.shape[1])] for i in idx],
            }
    except Exception as e:
        print(f"WARN: 提取关节曲线 {h5_path} 失败: {e}", file=sys.stderr)
        return {}


def index_videos(episodes_root: Path):
    """一次性索引 episodes_root 下所有 episode/CameraVideoMerged.mp4，避免每个 HDF5 都全量 walk。"""
    index = {}
    if not episodes_root or not episodes_root.exists():
        return index
    for root, dirs, files in os.walk(episodes_root):
        if "CameraVideoMerged.mp4" in files:
            epid = os.path.basename(root)
            index[epid] = str(Path(root) / "CameraVideoMerged.mp4")
    return index


def load_chart_js() -> str:
    """读取与生成器同目录的 chart.umd.js 并内联到 HTML；找不到则报错退出。"""
    chart_path = Path(__file__).with_name("chart.umd.js")
    if not chart_path.exists():
        print(f"ERROR: 未找到 {chart_path}，请把 chart.umd.js 放到生成器同目录", file=sys.stderr)
        sys.exit(1)
    return chart_path.read_text(encoding="utf-8").replace("</script>", "<\\/script>")


def make_mock_episodes(doc_id: str, count: int = 12):
    """生成用于本地预览的 mock episodes。"""
    eps = []
    base_time = datetime(2026, 9, 9, 17, 30, 0)
    types = list(TYPE_MAP.values())
    for i in range(count):
        t = base_time + timedelta(seconds=i * 30)
        ctype, ctype_zh = types[i % len(types)]
        dur = 20 + (i % 5) * 2.5
        cam = int(dur * 22.06)
        joint = int(dur * 30)
        eps.append({
            "episode_id": f"robot_data_{t.strftime('%Y%m%d_%H%M%S')}",
            "device_name": "AF3A-5",
            "collector": "lijingjun",
            "collection_type": ctype,
            "collection_type_zh": ctype_zh,
            "start_time": t.isoformat(),
            "duration_s": round(dur, 3),
            "num_frames": joint,
            "camera_num_frames": cam,
            "camera_duration_s": round(dur, 3),
            "hz": round(22.06, 2),
            "status": "顺畅",
            "label": "",
            "note": "",
            "video_merged": None,
            "joints": {},
        })
    return eps


def compute_stats(episodes):
    total = len(episodes)
    type_counter = Counter(ep["collection_type_zh"] for ep in episodes)
    device_counter = Counter(ep["device_name"] or "未知" for ep in episodes)
    return {
        "total": total,
        "type_counts": dict(type_counter),
        "device_counts": dict(device_counter),
    }


def fmt_iso_cn(d: datetime) -> str:
    ms = str(d.microsecond // 1000).zfill(3) + "000"
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + ms + "+08:00"


def render_html(doc_id: str, episodes: list, stats: dict, args, chart_js: str) -> str:
    import base64
    episodes_json = json.dumps(episodes, ensure_ascii=False)
    stats_json = json.dumps(stats, ensure_ascii=False)
    chart_js_b64 = base64.b64encode(chart_js.encode("utf-8")).decode("ascii")
    type_options = ''.join(f'<option value="{k}">{v}</option>' for k, v in TYPE_MAP.values())

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>本地 QC 质检看板 · {doc_id}</title>
<script src="data:text/javascript;base64,{chart_js_b64}"></script>
<style>
:root{{
  --bg:#f0f2f5; --card:#fff; --text:#1a1a2e; --muted:#6b7280; --border:#e5e7eb;
  --primary:#2563eb; --primary-l:#dbeafe; --green:#16a34a; --green-l:#dcfce7;
  --amber:#d97706; --amber-l:#fef3c7; --red:#dc2626; --red-l:#fee2e2;
  --shadow:0 1px 3px rgba(0,0,0,.08),0 1px 2px rgba(0,0,0,.06);
}}
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,"Microsoft YaHei",sans-serif;
  background:var(--bg);color:var(--text);line-height:1.6}}
.header{{background:linear-gradient(135deg,#1e3a5f,#2563eb);color:#fff;padding:18px 32px;
  display:flex;align-items:center;justify-content:space-between}}
.header h1{{font-size:20px;font-weight:700}}
.header .sub{{font-size:12px;opacity:.85;margin-top:2px}}
.doc-badge{{display:inline-block;margin-left:12px;padding:2px 10px;border-radius:12px;
  background:rgba(255,255,255,.18);font-size:12px;font-weight:500;vertical-align:middle}}
.live{{display:flex;align-items:center;gap:8px;font-size:13px}}
.dot{{width:10px;height:10px;border-radius:50%;background:#4ade80;box-shadow:0 0 0 0 rgba(74,222,128,.7);animation:pulse 1.6s infinite}}
@keyframes pulse{{0%{{box-shadow:0 0 0 0 rgba(74,222,128,.7)}}70%{{box-shadow:0 0 0 8px rgba(74,222,128,0)}}100%{{box-shadow:0 0 0 0 rgba(74,222,128,0)}}}}
.main{{padding:24px 32px;max-width:1500px;margin:0 auto}}
.stat-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-bottom:20px}}
.stat-card{{background:var(--card);border-radius:10px;box-shadow:var(--shadow);padding:20px;border-left:4px solid var(--primary)}}
.stat-card.green{{border-left-color:var(--green)}}
.stat-card.amber{{border-left-color:var(--amber)}}
.stat-label{{font-size:13px;color:var(--muted);margin-bottom:6px}}
.stat-value{{font-size:30px;font-weight:700}}
.stat-sub{{font-size:12px;color:var(--muted);margin-top:4px}}
.stat-header-row{{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin-bottom:6px}}
.stat-header-row .stat-label{{margin-bottom:0}}
.stat-header-row .stat-value{{font-size:26px;line-height:1}}
.card{{background:var(--card);border-radius:10px;box-shadow:var(--shadow);padding:22px;margin-bottom:20px}}
.card-title{{font-size:16px;font-weight:600;margin-bottom:16px;display:flex;align-items:center;gap:8px}}
.card-title::before{{content:'';width:4px;height:18px;background:var(--primary);border-radius:2px}}
.card-title .right{{margin-left:auto;font-size:13px;font-weight:400;color:var(--muted)}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
thead th{{background:#f8fafc;padding:10px;text-align:left;font-weight:600;color:var(--muted);border-bottom:2px solid var(--border);white-space:nowrap}}
tbody td{{padding:10px;border-bottom:1px solid var(--border)}}
tbody tr{{cursor:pointer}}
tbody tr:hover{{background:#f8fafc}}
tbody tr.active{{background:#eef2ff}}
.badge{{display:inline-block;padding:3px 10px;border-radius:20px;font-size:12px;font-weight:600}}
.b-smooth{{background:var(--green-l);color:var(--green)}}
.b-marginal{{background:var(--amber-l);color:var(--amber)}}
.b-bad{{background:var(--red-l);color:var(--red)}}
.search-bar{{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:0 0 16px}}
.search-bar label{{font-size:13px;color:var(--muted)}}
.search-bar input,.search-bar select{{padding:5px 8px;border:1px solid var(--border);border-radius:6px;font-size:13px;background:#fff}}
.btn{{padding:5px 16px;border:0;border-radius:6px;background:var(--primary);color:#fff;font-size:13px;cursor:pointer}}
.btn:hover{{filter:brightness(1.05)}}
.btn.secondary{{background:var(--muted)}}
.btn.green{{background:var(--green)}}
.btn.red{{background:var(--red)}}
.btn:disabled{{opacity:.5;cursor:not-allowed}}
.free-search{{margin:0 0 14px}}
.free-search input{{width:100%;padding:7px 10px;border:1px solid var(--border);border-radius:6px;font-size:13px;box-sizing:border-box}}
.empty{{text-align:center;padding:40px;color:var(--muted);font-size:14px}}
.type-card{{background:#f8fafc;border:1px solid var(--border);border-radius:10px;padding:14px 16px;margin-bottom:12px;cursor:pointer;transition:background .15s}}
.type-card:hover{{background:#eef2ff}}
.type-head{{display:flex;justify-content:space-between;align-items:center}}
.type-name{{font-size:15px;font-weight:700}}
.type-meta{{color:var(--muted);font-size:12px;font-weight:400}}
.type-right{{text-align:right}}
.type-right .big{{font-size:18px;font-weight:700}}
.type-right .sub{{color:var(--muted);font-size:12px}}
.chev{{transition:transform .2s;color:var(--muted);margin-left:8px}}
.type-card.open .chev{{transform:rotate(90deg)}}
.drill{{display:none;margin-top:12px}}
.type-card.open .drill{{display:block}}

/* 回放区 */
.viewer{{display:none;margin-top:16px}}
.viewer.show{{display:block}}
.jc-replay{{
  width:100%;max-width:1100px;margin:0 auto 16px;border:1px solid var(--border);border-radius:10px;padding:14px;background:#0f172a;
  display:grid;grid-template-columns:140px 1fr 160px;grid-template-rows:auto 1fr auto;gap:14px;
}}
.rp-head{{grid-column:1/4;display:flex;align-items:center;gap:10px;margin-bottom:0;font-size:12px;color:#cbd5e1;flex-wrap:wrap}}
.rp-title{{font-weight:600;color:#fff;font-size:13px}}
.rp-videos{{grid-column:2;position:relative;display:flex;width:100%;aspect-ratio:16/9;background:#000;border-radius:8px;overflow:hidden}}
.rp-videos video{{width:100%;height:100%;object-fit:contain;background:#000}}
.rp-novideo{{margin:auto;color:#94a3b8;font-size:12px;text-align:center;line-height:1.6}}
.vid-col-left,.vid-col-right{{display:flex;flex-direction:column;justify-content:space-between;align-items:stretch;gap:10px;padding:4px 0}}
.vid-btn{{padding:10px 6px;border:1px solid transparent;border-radius:10px;font-size:13px;font-weight:700;cursor:pointer;box-shadow:0 1px 4px rgba(0,0,0,.12);width:100%;white-space:nowrap;transition:transform .08s,box-shadow .15s}}
.vid-btn:hover{{transform:translateY(-1px);box-shadow:0 4px 10px rgba(0,0,0,.18)}}
.vid-pass{{background:#dcfce7;color:#166534;border-color:#bbf7d0}}
.vid-fail{{background:#fee2e2;color:#991b1b;border-color:#fecaca}}
.vid-kf{{background:#f3e8ff;color:#6b21a8;border-color:#e9d5ff}}
.rp-progress-wrap{{grid-column:1/4;display:flex;align-items:center;gap:8px}}
.rp-progress{{width:100%;accent-color:#22c55e}}
.rp-time-cur,.rp-time-dur{{font-size:11px;color:#94a3b8;min-width:46px;text-align:right;font-variant-numeric:tabular-nums}}
.jc-curves{{width:100%;background:#fff;border-radius:10px;padding:12px}}
.jv-sec-title{{font-size:12px;font-weight:600;color:var(--muted);margin:4px 0 8px}}

/* modal */
.modal-mask{{position:fixed;inset:0;background:rgba(15,23,42,.5);z-index:2000;display:none;align-items:center;justify-content:center}}
.modal-mask.show{{display:flex}}
.modal{{background:#fff;border-radius:14px;width:460px;max-width:92vw;padding:22px;box-shadow:0 12px 40px rgba(0,0,0,.3)}}
.modal h4{{margin:0 0 10px;font-size:16px}}
.modal textarea{{width:100%;min-height:90px;padding:8px;border:1px solid var(--border);border-radius:8px;font-size:13px;resize:vertical}}
.modal-actions{{display:flex;justify-content:flex-end;gap:10px;margin-top:12px}}
.json-out{{width:100%;min-height:180px;font-family:monospace;font-size:12px;border:1px solid var(--border);border-radius:8px;padding:8px;background:#f8fafc;resize:vertical}}
</style>
</head>
<body>
<div class="header">
  <div>
    <h1>轮式机器人多机数据采集质检监控台<span class="doc-badge" id="docBadge">{doc_id}</span></h1>
    <div class="sub">本地离线版 · HDF5 元数据扫描 / 关键帧标注导出 · 单文件无后端</div>
  </div>
  <div class="live"><span class="dot"></span><span>本地预览</span></div>
</div>

<div class="main">
  <div class="stat-grid">
    <div class="stat-card">
      <div class="stat-header-row"><span class="stat-label">在线机器数</span><span class="stat-value" id="s-mach">—</span></div>
      <div class="stat-sub">Robot Wifi 设备</div>
    </div>
    <div class="stat-card amber">
      <div class="stat-label">不同类型占比</div>
      <canvas id="typePie" style="height:150px;width:100%"></canvas>
    </div>
    <div class="stat-card green">
      <div class="stat-header-row"><span class="stat-label">回合总数 (Episodes)</span><span class="stat-value" id="s-ep">—</span></div>
      <div class="stat-sub">一次采集 = 一个回合</div>
    </div>
  </div>

  <div class="card">
    <div class="card-title">按采集类型汇总 (点击展开每次会话明细)</div>
    <div id="typeBox"><div class="empty">暂无数据</div></div>
  </div>

  <div class="card">
    <div class="card-title" style="justify-content:space-between">
      <span>采集会话明细 - 按时间范围 / 类型检索</span>
      <span class="right" id="epSummary"></span>
    </div>
    <div class="search-bar">
      <label>从</label><input type="datetime-local" id="q-start">
      <label>到</label><input type="datetime-local" id="q-end">
      <select id="q-type"><option value="">全部类型</option>{type_options}</select>
      <select id="q-label"><option value="">全部标注</option><option value="pass">合格</option><option value="fail">不合格</option><option value="unlabeled">未标注</option></select>
      <button class="btn" id="q-btn">搜索</button>
      <button class="btn secondary" id="q-reset">重置</button>
    </div>
    <div class="free-search"><input id="q-free" type="text" autocomplete="off" placeholder="自由搜索：备注 / 时间 / 任务类型 / 机器 / 采集员 / 回合ID"></div>
    <div id="epResults"><div class="empty">请选择时间范围后搜索</div></div>

    <div class="viewer" id="viewer">
      <div class="jc-replay">
        <div class="rp-head">
          <span class="rp-title" id="rpTitle">—</span>
          <span id="rpMeta" style="color:#94a3b8"></span>
        </div>
        <div class="vid-col-left">
          <button class="vid-btn vid-pass" id="btnPass">合格</button>
          <button class="vid-btn vid-fail" id="btnFail">不合格</button>
          <button class="vid-btn vid-kf" id="btnKf">关键帧导出</button>
        </div>
        <div class="rp-videos" id="rpVideos">
          <div class="rp-novideo">未找到预处理视频<br><span>请确认 --episodes-root 指向 quality_check/episodes</span></div>
        </div>
        <div class="vid-col-right">
          <button class="vid-btn" id="btnPrev">上一页</button>
          <button class="vid-btn" id="btnNext">下一页</button>
          <button class="vid-btn secondary" id="btnNote">备注</button>
        </div>
        <div class="rp-progress-wrap">
          <span class="rp-time-cur" id="rpCur">0.00s</span>
          <input type="range" class="rp-progress" id="rpProgress" min="0" max="1000" value="0">
          <span class="rp-time-dur" id="rpDur">0.00s</span>
        </div>
      </div>
      <div class="jc-curves">
        <div class="jv-sec-title">关节位置曲线（24 joints · 点击表格行切换 episode）</div>
        <canvas id="jointChart" style="width:100%;height:320px"></canvas>
      </div>
    </div>
  </div>
</div>

<div class="modal-mask" id="kfModal">
  <div class="modal">
    <h4>⚑ 导出关键帧标注 · <span id="kfEp"></span></h4>
    <p style="font-size:12px;color:var(--muted);margin-bottom:10px">文档 <b id="kfDoc"></b> · 共 <b id="kfTotal"></b> 帧（HDF5 真实录制帧数）</p>
    <label style="font-size:13px">关键帧编号（1~<span id="kfMax"></span>）：</label>
    <input type="number" id="kfInput" min="1" step="1" style="width:100%;padding:8px;border:1px solid var(--border);border-radius:6px;margin:6px 0 10px">
    <p style="font-size:12px;color:var(--muted)">导出 JSON：keyframe 之前为「第一段」，之后为「第二段」</p>
    <textarea class="json-out" id="kfOut" readonly></textarea>
    <div class="modal-actions">
      <button class="btn secondary" id="kfClose">关闭</button>
      <button class="btn green" id="kfDownload">下载 JSON</button>
    </div>
  </div>
</div>

<div class="modal-mask" id="noteModal">
  <div class="modal">
    <h4>备注 · <span id="noteEp"></span></h4>
    <textarea id="noteText" placeholder="输入该回合备注…"></textarea>
    <div class="modal-actions">
      <button class="btn secondary" id="noteCancel">取消</button>
      <button class="btn" id="noteOk">保存</button>
    </div>
  </div>
</div>

<script>
const DOC_ID = "{doc_id}";
const EPISODES = {episodes_json};
const STATS = {stats_json};
let filtered = [...EPISODES];
let currentIdx = -1;

const jointNames = [
  'J00 neck yaw','J01 neck pitch','J02 left hip yaw','J03 left hip roll','J04 left hip pitch','J05 left knee',
  'J06 left ankle','J07 right hip yaw','J08 right hip roll','J09 right hip pitch','J10 right knee',
  'J11 right ankle','J12 left shoulder pitch','J13 left shoulder roll','J14 left shoulder yaw','J15 left elbow',
  'J16 left wrist','J17 right shoulder pitch','J18 right shoulder roll','J19 right shoulder yaw','J20 right elbow',
  'J21 right wrist','J22 left hand','J23 right hand'
];

// 统计
function renderStats(){{
  document.getElementById('s-ep').textContent = STATS.total;
  document.getElementById('s-mach').textContent = Object.keys(STATS.device_counts).length || '—';
  const ctx = document.getElementById('typePie').getContext('2d');
  const labels = Object.keys(STATS.type_counts);
  const data = Object.values(STATS.type_counts);
  const colors = ['#2563eb','#16a34a','#d97706'];
  if(window.typePieChart){{ window.typePieChart.destroy(); window.typePieChart = null; }}
  window.typePieChart = new Chart(ctx, {{
    type: 'pie',
    data: {{ labels, datasets: [{{ data, backgroundColor: colors.slice(0, labels.length), borderWidth: 1 }}] }},
    options: {{ responsive: true, maintainAspectRatio: false, animation: false,
      plugins: {{ legend: {{ position: 'right', labels: {{ boxWidth: 12, font: {{ size: 11 }}, color: '#4b5563' }} }} }}
    }}
  }});
}}

// 类型汇总
function renderTypeBox(){{
  const groups = {{}};
  EPISODES.forEach(ep => {{
    const key = ep.collection_type_zh;
    if(!groups[key]) groups[key] = [];
    groups[key].push(ep);
  }});
  const box = document.getElementById('typeBox');
  if(!Object.keys(groups).length){{ box.innerHTML='<div class="empty">暂无数据</div>'; return; }}
  box.innerHTML = Object.entries(groups).map(([typeZh, eps]) => {{
    const ids = eps.map(e => e.episode_id).join(',');
    return `<div class="type-card" data-type="${{typeZh}}">
      <div class="type-head">
        <div><div class="type-name">${{typeZh}}</div><div class="type-meta">${{eps[0].collection_type}}</div></div>
        <div class="type-right"><div class="big">${{eps.length}}</div><div class="sub">回合</div></div>
      </div>
      <div class="drill"><table><thead><tr><th>回合ID</th><th>开始时间</th><th>时长(s)</th><th>相机帧</th><th>关节帧</th><th>状态</th></tr></thead>
      <tbody>${{eps.map(e => `<tr data-eid="${{e.episode_id}}" class="drill-row"><td>${{e.episode_id}}</td><td>${{e.start_time||'-'}}</td><td>${{e.camera_duration_s.toFixed(2)}}</td><td>${{e.camera_num_frames}}</td><td>${{e.num_frames}}</td><td>${{e.status}}</td></tr>`).join('')}}</tbody></table></div>
    </div>`;
  }}).join('');
  box.querySelectorAll('.type-card').forEach(card => {{
    card.addEventListener('click', e => {{
      if(e.target.closest('table')) return;
      card.classList.toggle('open');
    }});
  }});
  box.querySelectorAll('.drill-row').forEach(row => {{
    row.addEventListener('click', () => openEpisode(row.dataset.eid));
  }});
}}

function statusBadge(status){{
  const cls = status==='顺畅'?'b-smooth':(status==='勉强'?'b-marginal':'b-bad');
  return `<span class="badge ${{cls}}">${{status}}</span>`;
}}
function labelBadge(label){{
  if(label==='pass') return '<span class="badge b-smooth">合格</span>';
  if(label==='fail') return '<span class="badge b-bad">不合格</span>';
  return '<span class="badge" style="background:#e5e7eb;color:var(--muted)">未标注</span>';
}}

// 搜索/表格
function renderTable(){{
  const epSummary = document.getElementById('epSummary');
  const results = document.getElementById('epResults');
  epSummary.textContent = `共 ${{filtered.length}} 条`;
  if(!filtered.length){{ results.innerHTML='<div class="empty">无匹配数据</div>'; return; }}
  results.innerHTML = `<table><thead><tr>
    <th>回合ID</th><th>开始时间</th><th>时长(s)</th><th>相机帧</th><th>关节帧</th><th>类型</th><th>设备</th><th>采集员</th><th>状态</th><th>标注</th><th>备注</th>
  </tr></thead><tbody>${{filtered.map((ep,i) => `<tr data-idx="${{i}}" data-eid="${{ep.episode_id}}" class="${{i===currentIdx?'active':''}}"><td>${{ep.episode_id}}</td><td>${{ep.start_time||'-'}}</td><td>${{ep.camera_duration_s.toFixed(2)}}</td><td>${{ep.camera_num_frames}}</td><td>${{ep.num_frames}}</td><td>${{ep.collection_type_zh}}</td><td>${{ep.device_name||'-'}}</td><td>${{ep.collector||'-'}}</td><td>${{statusBadge(ep.status)}}</td><td>${{labelBadge(ep.label)}}</td><td class="note-cell">${{ep.note||'-'}}</td></tr>`).join('')}}</tbody></table>`;
  results.querySelectorAll('tbody tr').forEach(row => {{
    row.addEventListener('click', () => {{
      currentIdx = +row.dataset.idx;
      renderTable();
      openEpisode(row.dataset.eid);
    }});
  }});
}}

function doSearch(){{
  const s = document.getElementById('q-start').value;
  const e = document.getElementById('q-end').value;
  const type = document.getElementById('q-type').value;
  const label = document.getElementById('q-label').value;
  const free = document.getElementById('q-free').value.trim().toLowerCase();
  const st = s ? new Date(s).getTime() : 0;
  const et = e ? new Date(e).getTime() : Infinity;
  filtered = EPISODES.filter(ep => {{
    const t = ep.start_time ? new Date(ep.start_time).getTime() : 0;
    if(t < st || t > et) return false;
    if(type && ep.collection_type !== type) return false;
    if(label === 'pass' && ep.label !== 'pass') return false;
    if(label === 'fail' && ep.label !== 'fail') return false;
    if(label === 'unlabeled' && ep.label) return false;
    if(free){{
      const hay = (ep.episode_id+' '+ep.collection_type_zh+' '+ep.device_name+' '+ep.collector+' '+(ep.note||'')).toLowerCase();
      if(!hay.includes(free)) return false;
    }}
    return true;
  }});
  renderTable();
}}

// 视频/回放区
let videoEl = null;
function openEpisode(eid){{
  const idx = EPISODES.findIndex(e => e.episode_id === eid);
  if(idx < 0) return;
  currentIdx = idx;
  renderTable();
  const ep = EPISODES[idx];
  document.getElementById('viewer').classList.add('show');
  document.getElementById('rpTitle').textContent = ep.episode_id;
  document.getElementById('rpMeta').textContent = `${{ep.collection_type_zh}} · ${{ep.camera_num_frames}}帧 · ${{ep.camera_duration_s.toFixed(2)}}s · ${{ep.hz}}Hz`;
  const videoBox = document.getElementById('rpVideos');
  videoBox.innerHTML = '';
  videoEl = null;
  if(ep.video_merged){{
    videoEl = document.createElement('video');
    videoEl.src = ep.video_merged;
    videoEl.controls = true;
    videoEl.style.width='100%'; videoEl.style.height='100%';
    videoEl.addEventListener('timeupdate', updateRpProgress);
    videoEl.addEventListener('loadedmetadata', () => {{
      document.getElementById('rpDur').textContent = videoEl.duration.toFixed(2)+'s';
      document.getElementById('rpProgress').max = Math.round(videoEl.duration*1000);
    }});
    videoBox.appendChild(videoEl);
  }} else {{
    videoBox.innerHTML = `<div class="rp-novideo">未找到预处理视频<br><span>路径：${{ep.video_merged||'--'}}</span><br><span>请确认 --episodes-root 指向 quality_check/episodes</span></div>`;
  }}
  document.getElementById('rpDur').textContent = ep.camera_duration_s.toFixed(2)+'s';
  renderJointChart(ep);
  document.getElementById('viewer').scrollIntoView({{behavior:'smooth'}});
}}

function updateRpProgress(){{
  if(!videoEl) return;
  const cur = videoEl.currentTime;
  document.getElementById('rpCur').textContent = cur.toFixed(2)+'s';
  document.getElementById('rpProgress').value = Math.round(cur*1000);
}}
document.getElementById('rpProgress').addEventListener('input', e => {{
  if(videoEl) videoEl.currentTime = e.target.value/1000;
}});

function renderJointChart(ep){{
  const ctx = document.getElementById('jointChart').getContext('2d');
  if(!ep.joints || !ep.joints.t || !ep.joints.t.length){{
    if(window.jointChart){{ window.jointChart.destroy(); window.jointChart = null; }}
    ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
    ctx.font = '14px sans-serif'; ctx.fillStyle = '#6b7280'; ctx.textAlign = 'center';
    ctx.fillText('暂无关节数据', ctx.canvas.width/2, ctx.canvas.height/2);
    return;
  }}
  const colors = ['#5470c6','#91cc75','#fac858','#ee6666','#73c0de','#3ba272','#fc8452','#9a60b4'];
  const datasets = [];
  for(let j=0;j<24;j++){{
    datasets.push({{
      label: jointNames[j],
      data: ep.joints.t.map((t,i) => ({{x: t, y: ep.joints.data[i][j]}})),
      borderColor: colors[j % colors.length],
      borderWidth: 1.2,
      pointRadius: 0,
      pointHoverRadius: 3,
      tension: 0.3,
      fill: false
    }});
  }}
  if(window.jointChart){{ window.jointChart.destroy(); window.jointChart = null; }}
  window.jointChart = new Chart(ctx, {{
    type: 'line',
    data: {{ datasets }},
    options: {{
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: {{ mode: 'nearest', axis: 'x', intersect: false }},
      plugins: {{
        legend: {{ position: 'bottom', labels: {{ boxWidth: 10, font: {{ size: 10 }}, usePointStyle: true }} }},
        tooltip: {{ mode: 'index', intersect: false }}
      }},
      scales: {{
        x: {{ type: 'linear', title: {{ display: true, text: 's' }} }},
        y: {{ title: {{ display: true, text: 'deg' }} }}
      }}
    }}
  }});
}}

// 标注按钮
document.getElementById('btnPass').addEventListener('click', () => setLabel('pass'));
document.getElementById('btnFail').addEventListener('click', () => setLabel('fail'));
function setLabel(v){{
  if(currentIdx < 0) return;
  EPISODES[currentIdx].label = v;
  renderTable();
}}
document.getElementById('btnPrev').addEventListener('click', () => {{
  if(currentIdx > 0) openEpisode(EPISODES[currentIdx-1].episode_id);
}});
document.getElementById('btnNext').addEventListener('click', () => {{
  if(currentIdx < EPISODES.length-1) openEpisode(EPISODES[currentIdx+1].episode_id);
}});

// 备注弹窗
const noteModal = document.getElementById('noteModal');
document.getElementById('btnNote').addEventListener('click', () => {{
  if(currentIdx < 0) return;
  const ep = EPISODES[currentIdx];
  document.getElementById('noteEp').textContent = ep.episode_id;
  document.getElementById('noteText').value = ep.note || '';
  noteModal.classList.add('show');
}});
document.getElementById('noteCancel').addEventListener('click', () => noteModal.classList.remove('show'));
document.getElementById('noteOk').addEventListener('click', () => {{
  if(currentIdx < 0) return;
  EPISODES[currentIdx].note = document.getElementById('noteText').value.trim();
  renderTable();
  noteModal.classList.remove('show');
}});

// 关键帧导出（对齐 production JSON 格式）
const kfModal = document.getElementById('kfModal');
document.getElementById('btnKf').addEventListener('click', () => {{
  if(currentIdx < 0) return;
  const ep = EPISODES[currentIdx];
  document.getElementById('kfDoc').textContent = DOC_ID;
  document.getElementById('kfEp').textContent = ep.episode_id;
  document.getElementById('kfTotal').textContent = ep.camera_num_frames;
  document.getElementById('kfMax').textContent = ep.camera_num_frames;
  document.getElementById('kfInput').value = '';
  document.getElementById('kfOut').value = '';
  kfModal.classList.add('show');
}});
document.getElementById('kfClose').addEventListener('click', () => kfModal.classList.remove('show'));
function buildKfJson(){{
  if(currentIdx < 0) return '';
  const ep = EPISODES[currentIdx];
  const kf = parseInt(document.getElementById('kfInput').value, 10);
  const total = ep.camera_num_frames || 1;
  if(!kf || kf < 1 || kf > total) return '';
  const fps = total / Math.max(0.001, ep.camera_duration_s);
  const out = {{
    doc_id: DOC_ID,
    episode_id: ep.episode_id,
    total_frames: total,
    keyframe: kf,
    created_at: new Date().toISOString().replace('Z','+08:00'),
    ranges: [
      {{start: 1, end: kf, label: "第一段"}},
      {{start: kf+1, end: total, label: "第二段"}}
    ],
    keyframe_time: +(kf/fps).toFixed(3)
  }};
  return JSON.stringify(out, null, 2);
}}
document.getElementById('kfInput').addEventListener('input', () => {{
  document.getElementById('kfOut').value = buildKfJson();
}});
document.getElementById('kfDownload').addEventListener('click', () => {{
  const txt = buildKfJson();
  if(!txt){{ alert('请输入有效关键帧编号'); return; }}
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([txt], {{type:'application/json'}}));
  a.download = `${{EPISODES[currentIdx].episode_id}}_kf.json`;
  a.click();
}});

// 事件绑定
document.getElementById('q-btn').addEventListener('click', doSearch);
document.getElementById('q-reset').addEventListener('click', () => {{
  document.getElementById('q-start').value='';
  document.getElementById('q-end').value='';
  document.getElementById('q-type').value='';
  document.getElementById('q-label').value='';
  document.getElementById('q-free').value='';
  filtered = [...EPISODES];
  renderTable();
}});
document.getElementById('q-free').addEventListener('input', doSearch);

// 初始化
renderStats();
renderTypeBox();
filtered = [...EPISODES];
renderTable();
if(EPISODES.length) openEpisode(EPISODES[0].episode_id);
</script>
</body>
</html>
'''


def main():
    parser = argparse.ArgumentParser(description="生成本地离线 QC 看板 HTML")
    parser.add_argument("--doc-dir", default="/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/home_sampled/20260909_AF3A-5_open_door_with_chassis_move", help="HDF5 文档目录")
    parser.add_argument("--episodes-root", default="/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/episodes", help="预处理视频 episodes 根目录")
    parser.add_argument("--out", default="local_dashboard.html", help="输出 HTML 路径")
    parser.add_argument("--with-joints", action="store_true", help="是否嵌入关节曲线数据（会增大 HTML 体积）")
    parser.add_argument("--joint-points", type=int, default=200, help="每条关节曲线降采样点数")
    parser.add_argument("--mock", action="store_true", help="使用 mock 数据生成本地预览（无需 HDF5）")
    args = parser.parse_args()

    doc_dir = Path(args.doc_dir)
    doc_id = doc_dir.name or "local_doc"
    episodes_root = Path(args.episodes_root) if args.episodes_root else None

    if args.mock:
        episodes = make_mock_episodes(doc_id)
    else:
        if not doc_dir.exists():
            print(f"ERROR: 文档目录不存在: {doc_dir}", file=sys.stderr)
            print("提示：可在服务器上执行，或加 --mock 在本地预览", file=sys.stderr)
            sys.exit(1)
        hdf5_files = sorted(doc_dir.rglob("*.hdf5")) if (doc_dir / "hdf5").is_dir() else sorted(doc_dir.glob("*.hdf5"))
        if not hdf5_files:
            print(f"WARN: 在 {doc_dir} 下未找到 HDF5 文件", file=sys.stderr)
        print(f"扫描 episodes 视频目录: {episodes_root}")
        video_index = index_videos(episodes_root) if episodes_root else {}
        print(f"已索引 {len(video_index)} 个视频文件")
        episodes = []
        for i, h5 in enumerate(hdf5_files):
            print(f"[{i+1}/{len(hdf5_files)}] 解析 {h5.name} ...")
            meta = extract_meta(h5)
            if not meta:
                continue
            meta["joints"] = extract_joints(h5, max_points=args.joint_points) if args.with_joints else {}
            meta["video_merged"] = video_index.get(meta["episode_id"])
            episodes.append(meta)
        if not episodes:
            print("ERROR: 未解析到任何 episode", file=sys.stderr)
            sys.exit(1)

    stats = compute_stats(episodes)
    chart_js = load_chart_js()
    html = render_html(doc_id, episodes, stats, args, chart_js)
    out_path = Path(args.out)
    out_path.write_text(html, encoding="utf-8")
    print(f"OK: 已生成 {out_path.resolve()}（{len(episodes)} 个 episodes）")


if __name__ == "__main__":
    main()
