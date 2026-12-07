#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
from pathlib import Path

import cv2
import h5py
import numpy as np


def _is_valid_episode(h5f: h5py.File) -> bool:
    """ 检查 episode 是否有效：
    规则：flag 列表中除了最后一个值是 2，其他的值必须全是 1。
    """
    if "flag" not in h5f:
        return False
    flags = h5f["flag"][:]
    if len(flags) == 0 or flags[-1] != 2:
        return False
    if len(flags) > 1 and not all(f == 1 for f in flags[:-1]):
        return False
    return True


def _decode_frame_to_mat(blob) -> np.ndarray | None:
    """ 将 HDF5 中的 blob 解码为 OpenCV 图像矩阵（BGR格式）。
    兼容 Base64 字符串和原始二进制数据。
    """
    raw_bytes = blob.encode("utf-8") if isinstance(blob, str) else bytes(blob)
    try:
        decoded_bytes = base64.b64decode(raw_bytes, validate=True)
    except Exception:
        decoded_bytes = raw_bytes
    img_array = np.frombuffer(decoded_bytes, dtype=np.uint8)
    return cv2.imdecode(img_array, cv2.IMREAD_COLOR)


def _resize_if_needed(frame: np.ndarray, target_size: tuple[int, int]) -> np.ndarray:
    """ 判断图像分辨率是否与目标一致，如果不一致则进行 Resize。
    target_size: (width, height)
    """
    target_w, target_h = target_size
    h, w = frame.shape[:2]
    if w != target_w or h != target_h:
        return cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_LINEAR)
    return frame


def export_images(h5f: h5py.File, episode_dir: Path, align_len: int, image_size: tuple[int, int]) -> None:
    """ 根据相机字段类型，拆分并将图像以纯 Raw BGR 格式写入文件。
    确保输出的字节大小严格等于 宽 * 高 * 3，以便 FFmpeg 解析。
    """
    # 已禁用 Raw 图像保存
    pass


def export_videos(h5f: h5py.File, episode_dir: Path, align_len: int, image_size: tuple[int, int], fps: int = 30) -> None:
    """根据相机字段类型，拆分并生成对齐后的左右视频。"""
    left_video_path = episode_dir / "CameraVideoLeft.mp4"
    right_video_path = episode_dir / "CameraVideoRight.mp4"
    left_writer, right_writer = None, None
    target_w, target_h = image_size

    try:
        if "camera/left_picture" in h5f and "camera/right_picture" in h5f:
            left_ds, right_ds = h5f["camera/left_picture"], h5f["camera/right_picture"]
            if left_ds.shape[0] == 0:
                return  # 相机无数据, 跳过视频生成(仅保留关节/手部时序)
            for l_blob, r_blob in zip(left_ds[:align_len], right_ds[:align_len]):
                l_frame = _decode_frame_to_mat(l_blob)
                r_frame = _decode_frame_to_mat(r_blob)
                if l_frame is not None:
                    l_frame = _resize_if_needed(l_frame, image_size)
                    if left_writer is None:
                        left_writer = cv2.VideoWriter(str(left_video_path), cv2.VideoWriter_fourcc(*'mp4v'), fps, (target_w, target_h))
                    left_writer.write(l_frame)
                if r_frame is not None:
                    r_frame = _resize_if_needed(r_frame, image_size)
                    if right_writer is None:
                        right_writer = cv2.VideoWriter(str(right_video_path), cv2.VideoWriter_fourcc(*'mp4v'), fps, (target_w, target_h))
                    right_writer.write(r_frame)
        elif "camera/picture" in h5f:
            for blob in h5f["camera/picture"][:align_len]:
                frame = _decode_frame_to_mat(blob)
                if frame is None:
                    continue
                mid = frame.shape[1] // 2
                left_frame, right_frame = frame[:, :mid], frame[:, mid:]
                left_frame = _resize_if_needed(left_frame, image_size)
                right_frame = _resize_if_needed(right_frame, image_size)
                if left_writer is None:
                    left_writer = cv2.VideoWriter(str(left_video_path), cv2.VideoWriter_fourcc(*'mp4v'), fps, (target_w, target_h))
                if right_writer is None:
                    right_writer = cv2.VideoWriter(str(right_video_path), cv2.VideoWriter_fourcc(*'mp4v'), fps, (target_w, target_h))
                left_writer.write(left_frame)
                right_writer.write(right_frame)
    finally:
        if left_writer:
            left_writer.release()
        if right_writer:
            right_writer.release()


def export_episode(h5f: h5py.File, episode_dir: Path, image_size: tuple[int, int]) -> None:
    """将单个有效的 episode 导出为指定格式。"""
    episode_dir.mkdir(parents=True, exist_ok=True)

    # 1. 计算各模态数据的长度，取最小值进行对齐
    joint_len = h5f["joint_data"].shape[0]
    finger_pos_ds = h5f["hand_status/finger_position"][:]
    hand_index_ds = h5f["hand_status/index"][:]
    left_hand_mask = (hand_index_ds == 0)
    right_hand_mask = (hand_index_ds == 1)
    left_fingers_all = finger_pos_ds[left_hand_mask]
    right_fingers_all = finger_pos_ds[right_hand_mask]
    left_hand_len = len(left_fingers_all)
    right_hand_len = len(right_fingers_all)

    # 相机可能无数据(shape[0]==0): 此时相机不参与对齐, 仅导出关节/手部时序
    if "camera/left_picture" in h5f:
        cam_len = h5f["camera/left_picture"].shape[0]
    elif "camera/picture" in h5f:
        cam_len = h5f["camera/picture"].shape[0]
    else:
        cam_len = 0

    if cam_len > 0:
        align_len = min(joint_len, left_hand_len, right_hand_len, cam_len)
    else:
        align_len = min(joint_len, left_hand_len, right_hand_len)

    # 2. 导出时间戳文件
    cam_ts_path = episode_dir / "camera_timestamp.txt"
    joint_ts_path = episode_dir / "joint_timestamp.txt"
    cam_ts = h5f["camera/timestamp_ns"][:align_len]
    joint_ts = h5f["timestamp_ns"][:align_len]
    with cam_ts_path.open("w", encoding="utf-8") as f:
        for ts in cam_ts:
            f.write(f"{ts}\n")
    with joint_ts_path.open("w", encoding="utf-8") as f:
        for ts in joint_ts:
            f.write(f"{ts}\n")

    # 2.5 导出任务类型
    # 读取 h5f["type"]，若不存在则默认为 0
    if "type" in h5f:
        # 假设 type 是一个数据集，取第一个值
        task_type_val = h5f["type"][0]
        # 如果是 bytes 类型（如字符串存储），尝试解码，否则直接转字符串
        if isinstance(task_type_val, bytes):
            task_type_str = task_type_val.decode('utf-8', errors='ignore')
        else:
            task_type_str = str(task_type_val)
    else:
        task_type_str = "0"
    
    task_type_path = episode_dir / "task_type.txt"
    with task_type_path.open("w", encoding="utf-8") as f:
        f.write(f"{task_type_str}\n")

    # 3. 导出 JointStatus.txt
    joint_ds = h5f["joint_data"][:align_len]
    joint_txt_path = episode_dir / "JointStatus.txt"

    # 【新增】动态读取底盘数据，若不存在则默认补零
    if "vact" in h5f:
        vact_data = h5f["vact"][:align_len]
    else:
        vact_data = np.zeros(align_len, dtype=np.float32)
    if "wact" in h5f:
        wact_data = h5f["wact"][:align_len]
    else:
        wact_data = np.zeros(align_len, dtype=np.float32)

    # 定义需要提取的关节索引（提取 pos 需将原始关节索引乘以 3）
    left_arm_indices = [i * 3 for i in [10, 11, 12, 13, 14]]
    right_arm_indices = [i * 3 for i in [17, 18, 19, 20, 21]]
    neck_idx = [9 * 3]
    knee_hip_indices = [i * 3 for i in [2, 3]]

    with joint_txt_path.open("w", encoding="utf-8") as f:
        for idx in range(align_len):
            row = []
            # 1. 底盘线速度 vact
            row.append(str(vact_data[idx]))
            # 2. 底盘角速度 wact
            row.append(str(wact_data[idx]))
            # 3. 左手五指
            left_raw = left_fingers_all[idx]
            left_str = left_raw.decode("utf-8") if isinstance(left_raw, bytes) else str(left_raw)
            left_vals = [float(x) for x in left_str.split(",") if x.strip()]
            row.extend(map(str, left_vals[:5]))
            # 4. 右手五指
            right_raw = right_fingers_all[idx]
            right_str = right_raw.decode("utf-8") if isinstance(right_raw, bytes) else str(right_raw)
            right_vals = [float(x) for x in right_str.split(",") if x.strip()]
            row.extend(map(str, right_vals[:5]))
            # 5. 左臂
            row.extend(str(joint_ds[idx][i]) for i in left_arm_indices)
            # 6. 右臂
            row.extend(str(joint_ds[idx][i]) for i in right_arm_indices)
            # 7. 颈部
            row.extend(str(joint_ds[idx][i]) for i in neck_idx)
            # 8. 膝盖, 臀部
            row.extend(str(joint_ds[idx][i]) for i in knee_hip_indices)
            f.write(" ".join(row) + "\n")

    # 4. 导出左右相机的二进制图像数据和视频
    export_images(h5f, episode_dir, align_len, image_size)
    export_videos(h5f, episode_dir, align_len, image_size)


def data_analyzer(input_dir: str | Path, output_dir: str | Path, image_size: str) -> int:
    """
    数据提取主函数。
    
    Args:
        input_dir: 输入根目录路径
        output_dir: 输出根目录路径
        image_size: 目标图像分辨率，格式 'widthxheight'
        
    Returns:
        int: 0 表示正常，-1 表示异常
    """
    try:
        # 解析 image_size 参数
        try:
            w, h = map(int, image_size.lower().split("x"))
            parsed_image_size = (w, h)
        except ValueError:
            print(f"Invalid --image_size format: '{image_size}'. Expected format: 'widthxheight' (e.g., '640x480')")
            return -1

        input_root = Path(input_dir)
        out_root = Path(output_dir)

        if not input_root.exists():
            print(f"Input root directory not found: {input_root}")
            return -1

        batch_dirs = sorted([d for d in input_root.iterdir() if d.is_dir()])
        if not batch_dirs:
            print(f"No batch directories found in {input_root}")
            return -1

        total_valid, total_skipped = 0, 0
        for batch_idx, batch_dir in enumerate(batch_dirs, start=1):
            hdf5_dir = batch_dir / "hdf5"
            if not hdf5_dir.exists():
                print(f"[WARN] No 'hdf5' subfolder found in {batch_dir.name}, skipping...")
                continue
            hdf5_files = sorted(hdf5_dir.glob("*.hdf5"))
            if not hdf5_files:
                print(f"[WARN] No .hdf5 files found in {hdf5_dir}, skipping...")
                continue

            print(f"\nProcessing batch [{batch_idx}]: {batch_dir.name} -> data_{batch_idx}")
            for ep_idx, h5_path in enumerate(hdf5_files, start=1):
                try:
                    with h5py.File(h5_path, "r") as h5f:
                        if not _is_valid_episode(h5f):
                            print(f" [SKIP] Invalid episode: {h5_path.name}")
                            total_skipped += 1
                            continue
                        episode_dir = out_root / f"data_{batch_idx}" / f"episode{ep_idx}"
                        export_episode(h5f, episode_dir, parsed_image_size)
                        total_valid += 1
                        print(f" [OK] Exported: {h5_path.name} -> {episode_dir}")
                except Exception as e:
                    print(f" [ERR] Failed to process {h5_path.name}: {e}")
                    # 单个文件处理失败不中断整体流程，但可根据需求决定是否返回 -1
                    # 这里选择继续处理下一个文件

        print("\nExtraction finished.")
        print(f"Total valid episodes: {total_valid}, Skipped: {total_skipped}")
        print(f"Output saved to: {out_root.resolve()}")
        return 0

    except Exception as e:
        print(f"[FATAL ERROR] An unexpected error occurred: {e}")
        return -1


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch extract valid robot episodes to structured raw data.")
    parser.add_argument("--input-dir", type=Path, default=Path("./Data"), help="Root data directory containing batch folders.")
    # 修改了默认输出路径
    parser.add_argument("-o", "--output", type=Path, default=Path("/run/user/1001/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/raw"), help="Root output directory.")
    parser.add_argument("--image_size", type=str, default="640x480", help="Target image resolution in format 'widthxheight', e.g., '640x480'.")
    args = parser.parse_args()

    # 调用封装好的函数
    status = data_analyzer(args.input_dir, args.output, args.image_size)
    exit(status)


if __name__ == "__main__":
    main()
