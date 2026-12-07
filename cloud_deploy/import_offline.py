# -*- coding: utf-8 -*-
"""
=============================================================================
import_offline.py — 离线采集数据包导入器
=============================================================================
把 U 盘/服务器/本机目录中的原始文件包解析为 robot_qc 内部的一条
 collection/episode，使其与 MQTT 实时采集数据在网页上平级展示。

一个标准数据包目录应包含(文件名固定):
    JointStatus.txt        每行 25 列空格分隔关节/传感器数值
    joint_timestamp.txt    每行一个关节时间戳(Unix 纳秒)
    camera_timestamp.txt   每行一个相机时间戳(相对微秒)
    CameraVideoLeft.mp4    左相机视频
    CameraVideoRight.mp4   右相机视频

调用 import_offline_package(...) 后会:
    1. 校验文件存在、行数一致;
    2. 按固定列映射把 JointStatus 解析为 frame 序列;
    3. 调用 mqtt_common.apply_event(start/frame/episode/end) 写入 STATE;
    4. 把视频复制到 cloud_deploy/imports/<cid>/<eid>/ 下, 避免 U 盘拔出失效;
    5. 保存 camera_timestamp 到 outcome 元数据, 供后续视频-关节联动播放对齐。

失败时会清理已写入 STATE 的 collection, 避免脏数据。
=============================================================================
"""

import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Optional, Tuple

import mqtt_common as mc

HERE = Path(__file__).parent
IMPORTS_DIR = HERE / "imports"

# JointStatus.txt 25 列的固定语义(用户已确认):
# 0-1: 底盘速度, 2-6: 左手五指, 7-11: 右手五指, 12-16: 左臂 J1-J5,
# 17-21: 右臂 J1-J5, 22: 头颈, 23: 膝, 24: 臀
JOINT_COLUMN_NAMES = [
    "chassis_linear_velocity", "chassis_angular_velocity",
    "left_thumb", "left_index", "left_middle", "left_ring", "left_pinky",
    "right_thumb", "right_index", "right_middle", "right_ring", "right_pinky",
    "left_j1", "left_j2", "left_j3", "left_j4", "left_j5",
    "right_j1", "right_j2", "right_j3", "right_j4", "right_j5",
    "head_neck", "knee", "hip",
]
EXPECTED_COLUMNS = len(JOINT_COLUMN_NAMES)

# 必需文件: 关节数据 + 关节时间戳(无相机回合也只有这两样)。
# 相机时间戳与左右视频为【可选】: 部分回合采集时相机无数据(hdf5 camera 字段为空),
# 此时仅导入关节时序, 网页回放显示"本回合无摄像头录像"; 有视频则照常合成 H.264。
REQUIRED_FILES = [
    "JointStatus.txt",
    "joint_timestamp.txt",
]
OPTIONAL_FILES = [
    "camera_timestamp.txt",
    "CameraVideoLeft.mp4",
    "CameraVideoRight.mp4",
]


def _safe_path(base: Path, *parts: str) -> Path:
    """拼接并解析路径, 防止 ../ 穿越。"""
    target = (base / Path(*parts)).resolve()
    base_resolved = base.resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError(f"路径穿越风险: {target}") from exc
    return target


def _read_lines(path: Path) -> List[str]:
    """读取文本文件并返回非空行列表。"""
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def _read_numeric_lines(path: Path) -> List[float]:
    """读取每行一个数值的文本, 返回 float 列表。"""
    lines = _read_lines(path)
    values = []
    for i, line in enumerate(lines):
        try:
            values.append(float(line))
        except ValueError as exc:
            raise ValueError(f"{path.name} 第 {i + 1} 行不是有效数字: {line!r}") from exc
    return values


def _parse_joint_rows(path: Path) -> List[List[float]]:
    """解析 JointStatus.txt, 每行 EXPECTED_COLUMNS 个空格分隔数值。"""
    lines = _read_lines(path)
    rows = []
    for i, line in enumerate(lines):
        parts = line.split()
        if len(parts) != EXPECTED_COLUMNS:
            raise ValueError(
                f"{path.name} 第 {i + 1} 行列数错误: 期望 {EXPECTED_COLUMNS}, 实际 {len(parts)}"
            )
        try:
            rows.append([float(p) for p in parts])
        except ValueError as exc:
            raise ValueError(f"{path.name} 第 {i + 1} 行包含非数值: {line[:80]!r}") from exc
    return rows


def _generate_ids(collection_id: Optional[str], episode_id: Optional[str]) -> Tuple[str, str]:
    """若用户未提供 ID, 则按时间生成唯一 ID。"""
    ts = int(time.time() * 1000)
    cid = collection_id or f"col_import_{ts}"
    eid = episode_id or f"{cid}_e001"
    return cid, eid


def _cleanup_state(collection_id: str):
    """导入失败时清理已创建的 collection, 避免脏数据。"""
    with mc.LOCK:
        mc.STATE["collections"].pop(collection_id, None)
        # 机器汇总里不清理, 因为可能已被其他采集使用; 空机器会在展示层自然忽略。


def merge_videos_h264(left_path: Path, right_path: Path, out_path: Path) -> bool:
    """用 imageio-ffmpeg 自带的 ffmpeg 把左右相机视频水平拼接(hstack)并转码为 H.264。

    源视频常为 mp4v(MPEG-4 Part 2)编码, 浏览器 HTML5 video 无法解码(回放黑屏),
    故统一转成 libx264 + yuv420p + faststart, 浏览器可直接播放。
    依赖 imageio-ffmpeg(纯 pip 包, 自带 ffmpeg 二进制, 无需系统安装/sudo)。
    成功返回 True; 失败(缺包/转码失败)仅记日志返回 False, 不阻塞主导入流程。
    """
    try:
        import imageio_ffmpeg
    except ImportError:
        logging.warning("imageio-ffmpeg 未安装, 跳过视频合成 (pip install imageio-ffmpeg)")
        return False
    try:
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [ff, "-y",
               "-i", str(left_path), "-i", str(right_path),
               "-filter_complex", "[0:v][1:v]hstack=inputs=2[v]",
               "-map", "[v]",
               "-c:v", "libx264", "-pix_fmt", "yuv420p",
               "-crf", "20", "-preset", "fast",
               "-movflags", "+faststart",
               str(out_path)]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            logging.warning("视频合成转码失败: %s", (p.stderr or "")[-300:])
            return False
        return out_path.exists()
    except Exception as e:
        logging.warning("视频合成异常: %s", e)
        return False


def import_offline_package(
    base_path: str,
    device_id: str = "robot_import",
    collector: str = "unknown",
    collection_type: str = "unknown",
    device_name: str = "Imported Device",
    collection_id: Optional[str] = None,
    episode_id: Optional[str] = None,
) -> dict:
    """
    导入一个离线数据包目录。

    参数:
        base_path:        数据包目录绝对路径(Windows/Linux 均可)
        device_id:        机器编号
        collector:        采集员
        collection_type:  任务类型英文键, 如 move_box/open_door/pick_place_bottle
        device_name:      机器显示名
        collection_id:    可选, 自定义采集会话 ID
        episode_id:       可选, 自定义回合 ID

    返回:
        {"ok": True, ...} 或 {"ok": False, "error": ...}
    """
    base = Path(base_path)
    if not base.exists():
        return {"ok": False, "error": f"目录不存在: {base}"}
    if not base.is_dir():
        return {"ok": False, "error": f"路径不是目录: {base}"}

    # 1. 校验必需文件
    missing = [name for name in REQUIRED_FILES if not (base / name).exists()]
    if missing:
        return {"ok": False, "error": f"目录缺少文件: {', '.join(missing)}"}

    cid, eid = _generate_ids(collection_id, episode_id)

    # 如果 collection_id 已存在, 拒绝覆盖(避免和 MQTT 实时数据冲突)
    with mc.LOCK:
        if cid in mc.STATE["collections"]:
            return {"ok": False, "error": f"collection_id 已存在: {cid}"}

    try:
        # 2. 读取数据
        joint_rows = _parse_joint_rows(base / "JointStatus.txt")
        joint_ts = _read_numeric_lines(base / "joint_timestamp.txt")
        # camera_timestamp 可选(无相机回合没有)
        camera_ts_path = base / "camera_timestamp.txt"
        camera_ts = _read_numeric_lines(camera_ts_path) if camera_ts_path.exists() else []

        if len(joint_rows) != len(joint_ts):
            return {
                "ok": False,
                "error": (
                    f"JointStatus.txt({len(joint_rows)} 行) 与 "
                    f"joint_timestamp.txt({len(joint_ts)} 行) 行数不一致"
                ),
            }
        if len(joint_rows) == 0:
            return {"ok": False, "error": "数据包为空"}

        # 3. 创建 collection (start)
        start_ev = {
            "collection_id": cid,
            "collector": collector,
            "collection_type": collection_type,
            "device_id": device_id,
            "device_name": device_name,
        }
        res = mc.apply_event(start_ev, device_id=device_id, event=mc.EVENT_START)
        if not res.get("ok"):
            return {"ok": False, "error": f"start 事件失败: {res}"}

        # 4. 生成 frame 事件并写入 STATE
        # 关节时间戳归一化到秒(从第一帧开始)
        t0_ns = joint_ts[0]
        for i, row in enumerate(joint_rows):
            t_s = round((joint_ts[i] - t0_ns) / 1e9, 6)
            frame_ev = {
                "collection_id": cid,
                "episode_id": eid,
                "t": t_s,
                "_source": "offline",  # 标记离线导入, 跳过 STATE 中的降采样保护
            }
            for k, v in zip(JOINT_COLUMN_NAMES, row):
                frame_ev[k] = round(v, 6)
            res = mc.apply_event(frame_ev, device_id=device_id, event=mc.EVENT_FRAME)
            if not res.get("ok"):
                raise RuntimeError(f"frame {i} 写入失败: {res}")

        # 5. 写入 episode 摘要
        duration_s = round((joint_ts[-1] - t0_ns) / 1e9, 3)
        num_frames = len(joint_rows)
        episode_ev = {
            "collection_id": cid,
            "episode_id": eid,
            "num_frames": num_frames,
            "duration_s": duration_s,
        }
        res = mc.apply_event(episode_ev, device_id=device_id, event=mc.EVENT_EPISODE)
        if not res.get("ok"):
            raise RuntimeError(f"episode 摘要失败: {res}")

        # 6. 结束 collection (end)
        end_ev = {"collection_id": cid}
        res = mc.apply_event(end_ev, device_id=device_id, event=mc.EVENT_END)
        if not res.get("ok"):
            raise RuntimeError(f"end 事件失败: {res}")

        # 7. 复制原始数据文件到项目目录(避免 U 盘拔出失效)
        dest_dir = IMPORTS_DIR / _sanitize_filename(cid) / _sanitize_filename(eid)
        dest_dir.mkdir(parents=True, exist_ok=True)

        # 7.1 关节文本是后续 /api/joints 恢复完整数据的依据, 必须保留
        shutil.copy2(str(base / "JointStatus.txt"), str(dest_dir / "JointStatus.txt"))
        shutil.copy2(str(base / "joint_timestamp.txt"), str(dest_dir / "joint_timestamp.txt"))

        # 7.2 视频为可选(无相机回合没有)
        left_src = base / "CameraVideoLeft.mp4"
        right_src = base / "CameraVideoRight.mp4"
        has_video = left_src.exists() and right_src.exists()
        merged_ok = False
        if has_video:
            left_dest = dest_dir / "CameraVideoLeft.mp4"
            right_dest = dest_dir / "CameraVideoRight.mp4"
            shutil.copy2(str(left_src), str(left_dest))
            shutil.copy2(str(right_src), str(right_dest))

            # 7.5 合成 H.264 单视频(左右拼接), 供网页回放(浏览器不支持源视频 mp4v)
            merged_dest = dest_dir / "CameraVideoMerged.mp4"
            merged_ok = merge_videos_h264(left_dest, right_dest, merged_dest)

        # 8. 保存 camera_timestamp 到 outcome 元数据, 供视频联动对齐
        camera_meta_path = dest_dir / "camera_timestamp.json"
        camera_meta = {
            "camera_timestamps_us": camera_ts,
            "video_duration_hint_us": camera_ts[-1] - camera_ts[0] if camera_ts else 0,
        }
        with open(camera_meta_path, "w", encoding="utf-8") as f:
            json.dump(camera_meta, f, ensure_ascii=False, indent=2)

        # 9. 把视频路径/时间戳信息附加到 episode 元数据, 便于前端回放
        with mc.LOCK:
            col = mc.STATE["collections"].get(cid)
            if col:
                ep = next(
                    (e for e in col["episodes"] if e.get("episode_id") == eid), None
                )
                if ep:
                    ep["_imported"] = True
                    if has_video:
                        ep["_video_left"] = f"/api/video/{cid}/{eid}/left"
                        ep["_video_right"] = f"/api/video/{cid}/{eid}/right"
                        if merged_ok:
                            ep["_video_merged"] = f"/api/video/{cid}/{eid}/merged"
                    ep["_camera_timestamps_us"] = camera_ts

        result = {
            "ok": True,
            "collection_id": cid,
            "episode_id": eid,
            "num_frames": num_frames,
            "duration_s": duration_s,
            "hz": round((num_frames - 1) / duration_s, 2) if duration_s > 0 else 0.0,
        }
        if has_video:
            result["videos"] = {
                "left": str((dest_dir / "CameraVideoLeft.mp4").relative_to(HERE)),
                "right": str((dest_dir / "CameraVideoRight.mp4").relative_to(HERE)),
                "merged": str((dest_dir / "CameraVideoMerged.mp4").relative_to(HERE)) if merged_ok else None,
            }
        return result

    except Exception as e:
        logging.exception("离线导入失败: %s", e)
        _cleanup_state(cid)
        return {"ok": False, "error": str(e)}


def _sanitize_filename(name: str) -> str:
    """把 ID 中可能非法的文件名字符替换掉。"""
    return name.replace("/", "_").replace("\\", "_").replace(":", "_")


def get_video_path(collection_id: str, episode_id: str, side: str) -> Optional[Path]:
    """根据 collection/episode/side 返回复制后的视频文件路径。
    side ∈ {left, right, merged}; merged 为 H.264 合成单视频(浏览器可播)。"""
    fname_map = {
        "left": "CameraVideoLeft.mp4",
        "right": "CameraVideoRight.mp4",
        "merged": "CameraVideoMerged.mp4",
    }
    if side not in fname_map:
        return None
    fname = fname_map[side]
    candidate = IMPORTS_DIR / _sanitize_filename(collection_id) / _sanitize_filename(episode_id) / fname
    return candidate if candidate.exists() else None


if __name__ == "__main__":
    # 本地快速测试: python import_offline.py
    import sys

    path = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\继续努力加油\Desktop"
    print(import_offline_package(
        path,
        device_id="robot_desktop",
        collector="tester",
        collection_type="move_box",
        device_name="桌面导入测试",
    ))
