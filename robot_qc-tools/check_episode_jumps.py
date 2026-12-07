#!/usr/bin/env python3
"""检查单个 episode 的产品树时间戳连续性，定位「跳帧/跳pin」根因。

用法（服务器 SSH，cwd 任意；脚本自动定位 config.py）：
    python3 /home/lijingjun/robot_qc-tools/check_episode_jumps.py <episode_id>

设计要点（v3，针对 gvfs/SMB 实测坑）：
- 用 subprocess `find` 定位产品目录（pathlib.glob 在 gvfs 上不可靠，会漏目录）。
- 直接读 build_episodes 已写好的 `camera_timestamp.txt` / `joint_timestamp.txt`，
  不依赖源 HDF5、不需要 doc_id。
- camera_timestamp.txt 是【相对】纳秒（首帧归零）；joint_timestamp.txt 是【绝对】Unix 纳秒。
- 如服务器有 ffprobe，额外读出 merged.mp4 真实帧数与时长，与反推公式比对。

输出关键指标：
- 产品目录绝对路径
- camera 帧数、时间跨度 cam_dur、最大跳变、等效帧率 cam_hz
- joint  帧数、时间跨度 joint_dur、最大跳变、等效帧率 joint_hz
- build_episodes 反推 fps（用 ffprobe 实测帧数或 txt 行数作 n_max）
- 异常标记：
    * camera 相邻时间戳跳变 > 1.5×中位数  → 采集掉帧 → 视频里表现为「跳帧」
    * cam_dur 与 joint_dur 严重偏离（ratio 不在 0.9~1.1）→ 视频时长被关节时间轴绑架，
      相机实际采集时长 ≠ 视频时长 → 进度条 pin 与曲线错位（「跳pin」）
    * cam_hz 明显偏离 25~35（正常约 30Hz）
    * merged.mp4 真实时长与 joint_dur 不一致
"""
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_config():
    candidates = [
        HERE / "../robot-qc-main/multi_user_qc/config.py",
        HERE / "../robot_qc/multi_user_qc/config.py",
        Path.cwd() / "config.py",
        Path.cwd() / "multi_user_qc/config.py",
    ]
    for p in candidates:
        cp = p.resolve()
        if cp.exists():
            spec = importlib.util.spec_from_file_location("config", cp)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise RuntimeError("找不到 config.py，请确认脚本位于 robot_qc-tools/ 且 config.py 可达")


import numpy as np
config = load_config()


def find_product_dir(episode_id: str) -> Path:
    """通过本地 documents/<doc>/episodes.json 索引反推产品目录（快，不碰 gvfs），
    最后做一次 exists() stat 校验（单个 gvfs 元数据请求，可接受，不会超时）。

    产品目录 = EPISODES_ROOT / Path(ep['_h5_rel']).parent / Path(ep['_h5_rel']).stem
    （与 app.py:_episode_assets_dir 完全一致）
    """
    # 优先缩小范围：robot_data_20260908_xxx → doc 通常 20260908_ 前缀
    day_prefix = None
    m = re.search(r"(\d{8})", episode_id)
    if m:
        day_prefix = m.group(1)

    ej_files = sorted(config.DOCUMENTS_DIR.glob("*/episodes.json"))
    scanned_docs = 0
    for ej in ej_files:
        doc_name = ej.parent.name
        if day_prefix and not doc_name.startswith(day_prefix):
            continue
        try:
            data = json.loads(ej.read_text(encoding="utf-8"))
        except Exception:
            continue
        eps = data.get("episodes", []) if isinstance(data, dict) else []
        for ep in eps:
            if not isinstance(ep, dict):
                continue
            if ep.get("episode_id") == episode_id:
                rel = ep.get("_h5_rel")
                if not rel:
                    raise FileNotFoundError(
                        f"索引命中 doc={doc_name}，但该 episode 缺 _h5_rel 字段，无法反推产品目录"
                    )
                p = Path(rel)
                cand = config.EPISODES_ROOT / p.parent / p.stem
                scanned_docs += 1
                if cand.exists():
                    return cand
                raise FileNotFoundError(
                    f"索引命中 doc={doc_name}，但该 episode 的产品目录尚未生成：\n"
                    f"  {cand}\n"
                    f"（EPISODES_ROOT 在 gvfs/SMB，需先 build_episodes 跑过该 episode）"
                )

    # 兜底：索引未收录 → 对每个同日 doc 试 EPISODES_ROOT/<doc>/hdf5/<ep> 是否存在
    # （单次 gvfs stat，不等递归 find，不会超时）
    doc_dirs = sorted(config.DOCUMENTS_DIR.glob(f"{day_prefix}*/")) if day_prefix \
        else sorted(config.DOCUMENTS_DIR.glob("*/"))
    for d in doc_dirs:
        cand = config.EPISODES_ROOT / d.name / "hdf5" / episode_id
        if cand.exists():
            return cand

    raise FileNotFoundError(
        f"本地 documents 索引未收录 {episode_id}（已扫 {scanned_docs} 个 doc）。可能：\n"
        f"① episode_id 拼写不同；② 该 doc 的 episodes.json 未 RESCAN/未生成；\n"
        f"③ 该 episode 尚未 build（无产品目录）。\n"
        f"可手动定位（仍可能慢）：find {config.EPISODES_ROOT} -maxdepth 6 -type d -name {episode_id}"
    )


def load_ts(path: Path) -> np.ndarray | None:
    if not path.exists():
        return None
    try:
        arr = np.loadtxt(path, dtype=np.int64).reshape(-1)
    except Exception as e:
        print(f"[warn] 读 {path.name} 失败: {e}", file=sys.stderr)
        return None
    return arr if arr.size > 0 else None


def _gio_uri(path: Path):
    """gvfs/smb-share 路径 → smb:// URI；非 gvfs 返回 None。"""
    m = re.match(r".*/gvfs/smb-share:server=([^,]+),share=([^/]+)/(.*)$", str(path))
    if not m:
        return None
    return "smb://%s/%s/%s" % (m.group(1), m.group(2), m.group(3))


def _gio_cat_bytes(path: Path):
    """用 gio cat 直读 SMB 后端字节（绕开 gvfs-fuse 缓存）。非 gvfs 或失败返回 None。"""
    uri = _gio_uri(path)
    if not uri:
        return None
    try:
        r = subprocess.run(["gio", "cat", uri], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=120)
        if r.returncode == 0:
            return r.stdout
    except Exception:
        return None
    return None


def _merged_size(mp4: Path):
    """merged.mp4 真实字节数：gvfs 走 gio cat（后端），否则 os.stat。"""
    data = _gio_cat_bytes(mp4)
    if data is not None:
        return len(data)
    try:
        return mp4.stat().st_size if mp4.exists() else None
    except Exception:
        return None


def ffprobe_mp4(mp4: Path):
    """返回 (n_frames:int|None, duration_s:float|None)。

    关键修复：gvfs/SMB 上的 merged.mp4 必须经由 `gio cat` 读【后端】内容再喂给 ffprobe，
    不能对 gvfs-fuse 挂载路径直接 ffprobe —— 大文件刚重建后 FUSE 缓存会短时返回旧视图
    （实测出现过「19 帧 / 594s」的假读数，误导判为重建失败）。非 gvfs 路径回退 ffprobe 直读。
    """
    exe = shutil.which("ffprobe")
    if exe is None:
        return None, None

    def _probe(data):
        # data: bytes（gio cat 后端）或 None（改直读文件路径）。
        # 关键坑（2026-09-08 实测）：本机 ffmpeg 的 csv 输出（default=nokey 与 csv=p=0 均）
        # 始终按 duration 在前、nb_read_packets 在后的顺序输出，与 show_entries 请求顺序无关
        # → 按列下标解析必错（parts[0] 拿到时长 26.9、parts[1] 是帧数 594，对调成「26帧/594s」）。
        # 改用 -of json，按字段名取 nb_read_packets / duration，彻底避开列顺序问题。
        cmd = [exe, "-v", "error", "-select_streams", "v:0",
               "-count_packets", "-show_entries", "stream=nb_read_packets,duration",
               "-of", "json"]
        if data is not None:
            cmd.append("-")
            kw = {"input": data}
        else:
            cmd.append(str(mp4))
            kw = {}
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=60, **kw)
            if r.returncode != 0 or not r.stdout:
                return None, None
            obj = json.loads(r.stdout.decode(errors="replace"))
            st = (obj.get("streams") or [{}])[0]
            n = st.get("nb_read_packets")
            d = st.get("duration")
            n = int(float(n)) if n is not None else None
            d = float(d) if d is not None else None
            return n, d
        except Exception:
            return None, None

    data = _gio_cat_bytes(mp4)  # gvfs 后端直读，绕开 FUSE 缓存
    n, d = _probe(data)
    if (n is None and d is None) and mp4.exists():
        n, d = _probe(None)  # 回退：本地/非 gvfs 直读
    return n, d


def fmt_dur(ns: float) -> str:
    return f"{ns / 1e9:.3f}s"


def main():
    if len(sys.argv) != 2:
        print("Usage: check_episode_jumps.py <episode_id>", file=sys.stderr)
        sys.exit(2)
    ep = sys.argv[1].strip()
    pd = find_product_dir(ep)
    print(f"产品目录: {pd}")
    print(f"doc_id   : {pd.parent.parent.name}")  # <root>/<doc>/hdf5/<ep>
    print(f"episode  : {pd.name}")

    cam = load_ts(pd / "camera_timestamp.txt")
    joint = load_ts(pd / "joint_timestamp.txt")
    merged = pd / "CameraVideoMerged.mp4"
    no_rec = (pd / "no_recording.txt").exists()

    # ---- camera ----
    cam_dur = 0.0
    cam_gap_max = 0.0
    cam_hz = 0.0
    cam_median = 0.0
    if cam is not None and len(cam) >= 2:
        cam_dur = float(cam[-1] - cam[0])
        cam_gaps = np.diff(cam)
        cam_gap_max = float(cam_gaps.max())
        cam_median = float(np.median(cam_gaps))
        cam_hz = len(cam) / (cam_dur / 1e9) if cam_dur > 0 else 0
        print(f"\ncamera  帧数={len(cam)} 时长={fmt_dur(cam_dur)} "
              f"max_gap={fmt_dur(cam_gap_max)} median_gap={fmt_dur(cam_median)} "
              f"等效帧率={cam_hz:.2f}Hz")
    elif no_rec:
        print("\ncamera  : no_recording.txt 存在 → 该 episode 无相机录像")
    else:
        print("\ncamera  : camera_timestamp.txt 缺失（可能未 build 或节点名不同）")

    # ---- joint ----
    joint_dur = 0.0
    joint_gap_max = 0.0
    joint_hz = 0.0
    joint_median = 0.0
    if joint is not None and len(joint) >= 2:
        joint_dur = float(joint[-1] - joint[0])
        joint_gaps = np.diff(joint)
        joint_gap_max = float(joint_gaps.max())
        joint_median = float(np.median(joint_gaps))
        joint_hz = len(joint) / (joint_dur / 1e9) if joint_dur > 0 else 0
        print(f"joint   帧数={len(joint)} 时长={fmt_dur(joint_dur)} "
              f"max_gap={fmt_dur(joint_gap_max)} median_gap={fmt_dur(joint_median)} "
              f"等效帧率={joint_hz:.2f}Hz")
    else:
        print("joint   : joint_timestamp.txt 缺失或不足 2 点")

    # ---- 视频真实帧数/时长（ffprobe）----
    n_video, dur_video = ffprobe_mp4(merged)
    if merged.exists() or _gio_uri(merged):
        size = _merged_size(merged)
        print(f"merged.mp4: 存在 size={size} byte"
              + (f"  实测帧数={n_video} 实测时长={dur_video:.3f}s" if n_video else "  (ffprobe 不可用)"))
    else:
        print("merged.mp4: 不存在")

    # ---- 复现 build_episodes 的 fps 反推（方案 A：用相机真实跨度）----
    # build: target_dur = cam_dur; fps = max(1,min(60, n_max/cam_dur)), n_max = 解码帧数
    n_max = n_video if n_video else (len(cam) if cam is not None else 0)
    target_dur = cam_dur if cam_dur > 0 else joint_dur
    if target_dur > 0 and n_max > 0:
        fps = max(1.0, min(60.0, n_max / (target_dur / 1e9)))
        video_dur_implied = n_max / fps  # 秒，应≈ target_dur/1e9
    else:
        fps = 20.0
        video_dur_implied = 0.0
    print(f"\nbuild_episodes 反推 fps={fps:.3f}  (n_max={n_max}, target_dur={fmt_dur(target_dur)})")
    print(f"视频隐含时长={video_dur_implied:.3f}s  (应≈ camera_dur={fmt_dur(cam_dur)})")

    # ---- 异常标记 ----
    flags = []
    if cam is not None and len(cam) >= 2:
        if cam_median > 0 and cam_gap_max > cam_median * 1.5:
            flags.append(
                f"【跳帧嫌疑】camera 时间戳跳变: max_gap={fmt_dur(cam_gap_max)} "
                f"远大于 median_gap={fmt_dur(cam_median)} → 采集期间掉帧，视频里表现为时间跳变")
        if not (25 <= cam_hz <= 35):
            flags.append(f"camera 等效帧率异常: {cam_hz:.2f}Hz（正常约 30Hz）")
    if cam_dur > 0 and joint_dur > 0:
        ratio = joint_dur / cam_dur
        if not (0.9 <= ratio <= 1.1):
            flags.append(
                f"【时轴提示】joint/camera 时长偏离: ratio={ratio:.3f} "
                f"(joint={fmt_dur(joint_dur)} cam={fmt_dur(cam_dur)}) → "
                f"视频已按相机真实时间轴编码（方案A：恒定 fps=相机真实有效帧率），关节曲线须按各自时间戳对齐视频，"
                f"而非按帧序号/归一化进度，否则仍会错位")
    if merged.exists() and dur_video and cam_dur > 0:
        ratio_v = (dur_video * 1e9) / cam_dur
        if not (0.9 <= ratio_v <= 1.1):
            flags.append(
                f"merged.mp4 真实时长与 camera_dur 偏离: ratio={ratio_v:.3f} "
                f"(video={dur_video:.3f}s camera={fmt_dur(cam_dur)})")

    print()
    if flags:
        print("[异常] 发现以下问题：")
        for f in flags:
            print(f"  - {f}")
        sys.exit(1)
    else:
        print("[OK] 未发现明显时间戳跳变或时长偏离（该集数据干净）")
        sys.exit(0)


if __name__ == "__main__":
    main()
