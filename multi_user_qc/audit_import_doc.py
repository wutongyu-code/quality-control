#!/usr/bin/env python3
"""批次审计某文档导入后的数据健康度（空包 / 缺视频 / 截断 / 关节空）。

用法（服务器 SSH，cwd=backend 或任意能 import config 的位置）：
    python3 audit_import_doc.py --doc 20261012_AF3A-5_approach_shelf_comparison

输出：
  - 汇总：总集数 / 空包(相机0帧) / 缺视频(有相机帧但无mp4) / 源不可读(截断) / 关节空 / 正常
  - 逐条清单（只列问题项 + 少量样本），便于贴回定位

判据（与 build_episodes.py / scan_document_dirs.py 同源）：
  - 空包 EMPTY_PKG      : 源 HDF5 左/右相机 picture 数据集帧数均为 0
  - 缺视频 MISSING_VIDEO: 左或右相机帧数>0，但 EPISODES_ROOT 下 CameraVideoMerged.mp4
                         不存在或大小为 0
  - 源不可读 UNREADABLE : h5py 打开/读取源 HDF5 抛异常（截断 / gvfs 挂载丢失）
  - 关节空 JOINT_EMPTY  : joint_data 帧数为 0（元数据层面 num_frames==0）
  - 正常 OK             : 上述皆否

说明：本脚本只读 shape（不解码 JPEG），对 SMB/gvfs 开销小；解码失败导致的
"0 帧解码成功(FAILED)"已在 build 日志中体现，可用 grep FAILED 日志交叉核对。
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_config():
    # audit 脚本在 quality_control/scripts/，config 在 quality_control/backend/
    candidates = [
        HERE.parent / "multi_user_qc" / "config.py",
        HERE.parent / "backend" / "config.py",
        HERE / "config.py",
        Path.cwd() / "config.py",
        Path.cwd() / "multi_user_qc" / "config.py",
    ]
    for p in candidates:
        cp = p.resolve()
        if cp.exists():
            spec = importlib.util.spec_from_file_location("config", cp)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise RuntimeError("找不到 config.py（请在 backend 目录或 scripts 目录运行）")


config = load_config()


def safe_stat_size(p: Path):
    try:
        return p.stat().st_size
    except OSError:
        return -1  # 挂载丢失 / 不可达


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True, help="文档 ID，如 20261012_AF3A-5_approach_shelf_comparison")
    ap.add_argument("--verbose", action="store_true", help="打印每集判定（默认只列问题项）")
    args = ap.parse_args()

    doc_id = args.doc
    ep_json = config.DOCUMENTS_DIR / doc_id / "episodes.json"
    if not ep_json.exists():
        print(f"ERROR: 找不到 {ep_json}", file=sys.stderr)
        sys.exit(2)

    data = json.loads(ep_json.read_text(encoding="utf-8"))
    eps = data.get("episodes", [])
    if not isinstance(eps, list):
        print(f"ERROR: episodes.json 结构异常（episodes 非数组）", file=sys.stderr)
        sys.exit(2)

    root_map = {name: Path(p) for name, p in config.DOC_SOURCE_ROOTS}

    counts = {
        "total": 0, "empty_pkg": 0, "missing_video": 0,
        "unreadable": 0, "joint_empty": 0, "ok": 0,
    }
    empty_list, missing_list, unreadable_list, joint_empty_list = [], [], [], []

    for ep in eps:
        counts["total"] += 1
        epid = ep.get("episode_id", "?")
        rel = ep.get("_h5_rel")
        root_name = ep.get("_h5_root", "origin")
        n_joint_meta = ep.get("num_frames", 0)
        n_cam_meta = ep.get("camera_num_frames", 0)

        # 1) 定位源 HDF5
        src = None
        if rel:
            src = root_map.get(root_name, config.SMB_ORIGIN) / rel
            if not src.exists():
                src = config.SMB_ORIGIN / rel
        if src is None or not src.exists():
            unreadable_list.append((epid, "源HDF5不存在(_h5_rel=%s)" % rel))
            counts["unreadable"] += 1
            if args.verbose:
                print(f"  UNREADABLE {epid}: 源HDF5不存在")
            continue

        # 2) 打开源 HDF5，读相机/关节 shape（不解码）
        n_left = n_right = n_joint = 0
        try:
            import h5py
            with h5py.File(src, "r") as h5:
                cam = h5.get("camera")
                left_ds = cam.get("left_picture") if isinstance(cam, h5py.Group) else None
                right_ds = cam.get("right_picture") if isinstance(cam, h5py.Group) else None
                if isinstance(left_ds, h5py.Dataset):
                    n_left = int(left_ds.shape[0])
                if isinstance(right_ds, h5py.Dataset):
                    n_right = int(right_ds.shape[0])
                jd = h5.get("joint_data")
                if isinstance(jd, h5py.Dataset):
                    n_joint = int(jd.shape[0])
        except Exception as e:
            unreadable_list.append((epid, "h5py打开失败: %s" % e))
            counts["unreadable"] += 1
            if args.verbose:
                print(f"  UNREADABLE {epid}: {e}")
            continue

        # 3) 产物 mp4 存在性
        out_dir = config.EPISODES_ROOT / Path(rel).parent / Path(rel).stem
        merged = out_dir / "CameraVideoMerged.mp4"
        merged_sz = safe_stat_size(merged)

        # 4) 判定
        if n_left == 0 and n_right == 0:
            empty_list.append((epid, "相机左0右0 (meta cam_n=%s)" % n_cam_meta))
            counts["empty_pkg"] += 1
            if args.verbose:
                print(f"  EMPTY_PKG {epid}: 相机0帧")
            continue
        if n_joint == 0:
            joint_empty_list.append((epid, "joint_data帧数0 (meta num_frames=%s)" % n_joint_meta))
            counts["joint_empty"] += 1
        if merged_sz <= 0:
            missing_list.append((epid, "merged.mp4 sz=%s 相机左%d右%d" % (merged_sz, n_left, n_right)))
            counts["missing_video"] += 1
            if args.verbose:
                print(f"  MISSING_VIDEO {epid}: 相机左{n_left}右{n_right} 但mp4缺失/空")
            continue
        counts["ok"] += 1
        if args.verbose:
            print(f"  OK {epid}: 左{n_left}右{n_right} mp4={merged_sz}B")

    # ── 汇总 ──
    print("=" * 60)
    print(f"文档 {doc_id} 审计汇总")
    print(f"  总集数          : {counts['total']}")
    print(f"  正常            : {counts['ok']}")
    print(f"  空包(相机0帧)   : {counts['empty_pkg']}")
    print(f"  缺视频(有帧无mp4): {counts['missing_video']}")
    print(f"  源不可读(截断等) : {counts['unreadable']}")
    print(f"  关节空(num=0)   : {counts['joint_empty']}")
    print("=" * 60)

    def dump(title, lst):
        if not lst:
            return
        print(f"\n【{title}】共 {len(lst)} 条：")
        for epid, why in lst:
            print(f"  - {epid}  ({why})")

    dump("空包 EMPTY_PKG", empty_list)
    dump("缺视频 MISSING_VIDEO", missing_list)
    dump("源不可读 UNREADABLE", unreadable_list)
    dump("关节空 JOINT_EMPTY", joint_empty_list)

    # 退出码：有问题返回 1，全正常返回 0（便于脚本化判断）
    problems = counts["empty_pkg"] + counts["missing_video"] + counts["unreadable"]
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
