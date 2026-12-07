#!/usr/bin/env python3
"""检查源 HDF5 的相机/关节帧数，定位「视频只有 19 帧」的根因：
是源数据本就只有 19 帧（与 594 个 camera 时间戳不一致），还是解码失败丢了 575 帧？

用法（服务器 SSH，cwd 任意）：
    python3 /home/lijingjun/robot_qc-tools/check_source_frames.py <episode_id>

输出：
- 源 HDF5 绝对路径（经本地 documents 索引反推 _h5_rel → 在各 DOC_SOURCE_ROOTS 找）
- left_picture / right_picture / camera.timestamp_ns / joint_data / joint.timestamp_ns 的 shape
- 对 left/right 抽样解码（首/中/尾）是否成功
"""
import importlib.util
import json
import re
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
    raise RuntimeError("找不到 config.py")


import numpy as np
config = load_config()


def find_source(episode_id: str) -> Path:
    day_prefix = None
    m = re.search(r"(\d{8})", episode_id)
    if m:
        day_prefix = m.group(1)
    for ej in sorted(config.DOCUMENTS_DIR.glob("*/episodes.json")):
        doc_name = ej.parent.name
        if day_prefix and not doc_name.startswith(day_prefix):
            continue
        try:
            data = json.loads(ej.read_text(encoding="utf-8"))
        except Exception:
            continue
        eps = data.get("episodes", []) if isinstance(data, dict) else []
        for ep in eps:
            if isinstance(ep, dict) and ep.get("episode_id") == episode_id:
                rel = ep.get("_h5_rel")
                if not rel:
                    raise FileNotFoundError(f"索引命中 doc={doc_name}，但缺 _h5_rel")
                for name, root in config.DOC_SOURCE_ROOTS:
                    cand = root / rel
                    if cand.exists():
                        return cand
                cand = config.SMB_ORIGIN / rel
                if cand.exists():
                    return cand
                raise FileNotFoundError(
                    f"索引命中 doc={doc_name}，但源 HDF5 在所有源根都不存在：{rel}\n"
                    f"（已查 {[n for n,_ in config.DOC_SOURCE_ROOTS]} + SMB_ORIGIN）"
                )
    raise FileNotFoundError(f"本地索引未收录 {episode_id}")


def try_decode(ds, idx):
    if ds is None:
        return "无数据集"
    if idx >= ds.shape[0]:
        return "越界"
    el = ds[idx]
    raw = el.tobytes() if isinstance(el, np.ndarray) else bytes(el)
    # 直接当 JPEG/PIL 读
    try:
        from PIL import Image, ImageFile
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        import io
        im = Image.open(io.BytesIO(raw)); im.load()
        return f"PIL OK size={im.size} mode={im.mode}"
    except Exception:
        pass
    # base64
    try:
        import base64
        d = base64.b64decode(raw)
        im = Image.open(io.BytesIO(d)); im.load()
        return f"b64 OK size={im.size}"
    except Exception:
        pass
    return f"FAIL (raw {len(raw)} bytes, 首4字节={raw[:4]!r})"


def main():
    if len(sys.argv) != 2:
        print("Usage: check_source_frames.py <episode_id>", file=sys.stderr)
        sys.exit(2)
    ep = sys.argv[1].strip()
    src = find_source(ep)
    print(f"源 HDF5: {src}")
    import h5py
    with h5py.File(src, "r") as h5:
        cam = h5.get("camera")
        left = cam.get("left_picture") if cam is not None else None
        right = cam.get("right_picture") if cam is not None else None
        cam_ts = cam.get("timestamp_ns") if cam is not None else None
        joint = h5.get("joint_data")
        joint_ts = h5.get("timestamp_ns")

        def shape_of(ds):
            return f"{ds.shape} dtype={ds.dtype}" if ds is not None else "缺失"

        print(f"left_picture        shape = {shape_of(left)}")
        print(f"right_picture       shape = {shape_of(right)}")
        print(f"camera.timestamp_ns shape = {shape_of(cam_ts)}")
        print(f"joint_data          shape = {shape_of(joint)}")
        print(f"joint.timestamp_ns  shape = {shape_of(joint_ts)}")

        nl = left.shape[0] if left is not None else 0
        nr = right.shape[0] if right is not None else 0
        nt = cam_ts.shape[0] if cam_ts is not None else 0
        print(f"\n帧数对比: left={nl} right={nr} camera_timestamp={nt}")
        if nt > 0 and nl > 0:
            print(f"  left/camera_timestamp 比 = {nl/nt:.3f}  "
                  f"（若 <<1 且 left 解码全失败 → 解码 bug；若 left 本就少 → 源数据不一致）")

        if left is not None and nl > 0:
            for i in [0, nl // 2, nl - 1]:
                print(f"  left[{i}]  decode = {try_decode(left, i)}")
        if right is not None and nr > 0:
            for i in [0, nr // 2, nr - 1]:
                print(f"  right[{i}] decode = {try_decode(right, i)}")


if __name__ == "__main__":
    main()
