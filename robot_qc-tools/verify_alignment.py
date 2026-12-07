#!/usr/bin/env python3
# verify_alignment.py — 视频帧 ↔ 关节帧 严谨对齐取证
#
# 用途：对指定 doc 的若干 ep，逐一取证
#   1) 裁剪后 HDF5（即当前线上源）相机/关节双时间线真值
#   2) 原始未裁 HDF5（.bak 备份）-> 算出视频第 0 帧 = 原始录制第几帧（前导丢了多少帧）
#   3) 产物：mp4 帧数(ffprobe) / JointStatus.txt 行数 / camera_timestamp_abs.txt 长度
#   4) 对齐核验：视频帧数==相机帧数？关节是否全部落在视频时间窗内？
#      视频每一帧到最近关节帧的时间差（最大/均值）-> 对齐精度
#   5) episodes.json 的 valid_segment 段边界是否与实测 offset 一致
#
# 结论判定（打印在末尾）：
#   - 视频是否从「原始录制帧 0」开始（是/否，差几帧）
#   - 视频与关节是否时间轴对齐（最大时间差多少秒）
#   - 是否存在真实错位的 bug（视频帧数≠相机帧数 / 关节越界 / 巨大时间差）
#
# 运行（服务器，psy 环境）：
#   python3 ~/verify_alignment.py
# 可选参数： python3 ~/verify_alignment.py <doc> <ep1> [ep2 ...]
import sys, os, json, subprocess
import numpy as np
import h5py

# 与 trim_hdf5_by_keyframes.py 同款根定义：GVFS 不含 /origin，
# 各源根 origin/home_sampled/pazhou 是其子目录；HDF5 布局 = <root>/<doc>/hdf5/<ep>.hdf5
GVFS = "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou"]
SMB_ORIGIN = os.path.join(GVFS, "origin")
EPISODES_ROOT = os.path.join(GVFS, "quality_check", "episodes")
KF = os.path.join(GVFS, "quality_check", "Keyframes")
BACKUP_ROOT = os.path.join(SMB_ORIGIN, ".qc_trim_backup")
DOCUMENTS = "/home/lijingjun/robot_qc/documents"   # ~/robot_qc 软链 -> lzh/quality_control

DEFAULT_DOC = "20261014_pazhou_buchong_samples_2"
DEFAULT_EPS = ["robot_data_20261014_191418", "robot_data_20261014_191632"]


def bak_path_for(h5_abs):
    rel = os.path.relpath(h5_abs, GVFS).replace("/", "_")
    return os.path.join(BACKUP_ROOT, rel + ".bak")


def find_source_h5(doc, ep):
    """跨 origin/home_sampled/pazhou 三源根找 <root>/<doc>/hdf5/<ep>.hdf5（同 trim 的 find_hdf5 逻辑）。"""
    hits = []
    for r in SOURCE_ROOTS:
        cand = os.path.join(GVFS, r, doc, "hdf5", ep + ".hdf5")
        if os.path.exists(cand):
            hits.append(cand)
    if not hits:
        return None, []
    return hits[0], hits  # 第一个命中；hits 暴露是否有多根重复


def ffprobe_frames(mp4):
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-count_packets",
             "-select_streams", "v:0",
             "-show_entries", "stream=nb_read_packets",
             "-of", "json", mp4], stderr=subprocess.DEVNULL)
        return int(json.loads(out)["streams"][0]["nb_read_packets"])
    except Exception as e:
        return f"ERR:{e}"


def read_ts(h5path, key):
    with h5py.File(h5path, "r") as f:
        return f[key][()].astype(np.int64)


def load_segs(doc, ep):
    """读取该 ep 的保留段（1-based）。同时查 episodes.json 与 Keyframes/<ep>.json。
    返回 [(source_name, segs_1based, frame_base), ...]"""
    results = []
    # 1) episodes.json
    p = os.path.join(DOCUMENTS, doc, "episodes.json")
    if os.path.exists(p):
        try:
            d = json.load(open(p))
            eps = d.get("episodes", {})
            entry = eps.get(ep) if isinstance(eps, dict) else next(
                (e for e in eps if e.get("episode_id") == ep), None)
            if entry:
                vs = entry.get("valid_segment") or entry.get("label") or entry.get("theme")
                if vs:
                    segs = [(int(s), int(e)) for s, e in vs]
                    results.append(("episodes.json", segs, None))
        except Exception:
            pass
    # 2) Keyframes/<ep>.json（trim 真正读段的地方）
    import glob as _glob
    for f in _glob.glob(os.path.join(KF, "**", f"{ep}.json"), recursive=True):
        try:
            d = json.loads(open(f, encoding="utf-8").read())
        except Exception:
            continue
        if d.get("episode_id") == ep and (d.get("valid_segment") or d.get("label") or d.get("theme")):
            shift = 1 if d.get("frame_base") == 0 else 0
            vs = d.get("valid_segment")
            segs = []
            if isinstance(vs, list) and vs:
                segs = [(int(s["start"]) + shift, int(s["end"]) + shift) for s in vs]
            else:
                for l in d.get("label") or []:
                    segs.append((int(l["start"]) + shift, int(l["end"]) + shift))
            if segs:
                results.append((f"Keyframes:{os.path.relpath(f, KF)}", segs, d.get("frame_base")))
    return results


def main():
    args = sys.argv[1:]
    doc = DEFAULT_DOC
    eps = DEFAULT_EPS
    if len(args) >= 1:
        doc = args[0]
        eps = args[1:] or DEFAULT_EPS

    print("=" * 78)
    print(f"对齐取证  doc={doc}")
    print("=" * 78)

    for ep in eps:
        print("\n" + "-" * 78)
        print(f"EP: {ep}")
        print("-" * 78)

        h5, multi = find_source_h5(doc, ep)
        if h5 is None:
            print(f"  [FAIL] 源 HDF5 不存在（已查 {SOURCE_ROOTS} 三根的 <root>/{doc}/hdf5/{ep}.hdf5）")
            continue
        if len(multi) > 1:
            print(f"  [WARN] 多根命中，仅用首个: {multi}")
        print(f"  [源] {h5}")

        # 1) 裁剪后真值
        cam_ts = read_ts(h5, "camera/timestamp_ns")
        joint_ts = read_ts(h5, "timestamp_ns")
        n_cam = len(cam_ts)
        n_joint = len(joint_ts)
        cam_t0, cam_t1 = int(cam_ts[0]), int(cam_ts[-1])
        j_t0, j_t1 = int(joint_ts[0]), int(joint_ts[-1])
        print(f"  [裁后] 相机帧数 n_cam={n_cam}  关节帧数 n_joint={n_joint}")
        print(f"  [裁后] 相机时间窗 [{cam_t0}, {cam_t1}]  跨度={(cam_t1-cam_t0)/1e9:.3f}s")
        print(f"  [裁后] 关节时间窗 [{j_t0}, {j_t1}]  跨度={(j_t1-j_t0)/1e9:.3f}s")

        # 2) 原始 .bak -> offset
        bak = bak_path_for(h5)
        offset = None
        n_cam_orig = None
        if os.path.exists(bak):
            cam_ts_orig = read_ts(bak, "camera/timestamp_ns")
            n_cam_orig = len(cam_ts_orig)
            # 裁剪后 cam_ts[0] 应精确等于 原始 cam_ts[offset]
            diff = np.abs(cam_ts_orig.astype(np.int64) - int(cam_ts[0]))
            offset = int(np.argmin(diff))
            print(f"  [原始] .bak 存在: n_cam_orig={n_cam_orig}")
            print(f"  [OFFSET] 视频第0帧 = 原始录制第 {offset} 帧 "
                  f"(前导被裁 {offset} 帧; 尾部被裁 {n_cam_orig - offset - n_cam} 帧)")
            print(f"          => 视频并非从「原始录制帧0」开始，而是从段首(原帧{offset})开始")
        else:
            print(f"  [WARN] .bak 不存在: {bak} -> 无法算 offset（可能未裁过）")

        # 3) 产物核验
        out_dir = os.path.join(EPISODES_ROOT, doc, "hdf5", ep)
        mp4 = os.path.join(out_dir, "CameraVideoMerged.mp4")
        jtxt = os.path.join(out_dir, "JointStatus.txt")
        catxt = os.path.join(out_dir, "camera_timestamp_abs.txt")

        if os.path.exists(mp4):
            fr = ffprobe_frames(mp4)
            ok = (fr == n_cam)
            print(f"  [产物] mp4 帧数={fr}  应==n_cam({n_cam}) -> {'OK' if ok else '*** 不一致 ***'}")
        else:
            print(f"  [产物] mp4 不存在: {mp4}")

        if os.path.exists(jtxt):
            nlines = sum(1 for _ in open(jtxt, "r", errors="ignore"))
            ok = (nlines == n_joint)
            print(f"  [产物] JointStatus.txt 行数={nlines}  应==n_joint({n_joint}) -> {'OK' if ok else '*** 不一致 ***'}")
        else:
            print(f"  [产物] JointStatus.txt 不存在: {jtxt}")

        if os.path.exists(catxt):
            nca = sum(1 for _ in open(catxt, "r", errors="ignore"))
            ok = (nca == n_cam)
            print(f"  [产物] camera_timestamp_abs.txt 行数={nca}  应==n_cam({n_cam}) -> {'OK' if ok else '*** 不一致 ***'}")
        else:
            print(f"  [产物] camera_timestamp_abs.txt 不存在: {catxt}")

        # 4) 关节是否越界（应全部落在视频时间窗内）
        outside = int(np.sum((joint_ts < cam_t0) | (joint_ts > cam_t1)))
        print(f"  [对齐] 关节落在视频时间窗外数量={outside} -> {'OK(全在内)' if outside == 0 else '*** 有越界 ***'}")

        # 5) 视频每帧到最近关节帧的时间差（对齐精度）
        idx = np.searchsorted(joint_ts, cam_ts)
        idx = np.clip(idx, 0, n_joint - 1)
        nearest = joint_ts[idx]
        # 修正 searchsorted 边界：取左右最近
        left = np.clip(idx - 1, 0, n_joint - 1)
        gap = np.minimum(np.abs(cam_ts - nearest), np.abs(cam_ts - joint_ts[left])) / 1e9
        print(f"  [对齐] 视频帧->最近关节 时间差: 最大={gap.max()*1000:.1f}ms  均值={gap.mean()*1000:.2f}ms")
        if gap.max() > 0.1:
            print(f"  [WARN] 最大时间差 >100ms，视频与关节可能存在肉眼可见错位")
        else:
            print(f"  [对齐] 最大时间差 <100ms，视频与关节时间轴对齐良好")

        # 6) 保留段坐标空间判定（关键：重建全量视频后段坐标要不要改）
        segs_list = load_segs(doc, ep)
        if segs_list:
            for src, segs, fb in segs_list:
                max_end = max(e for s, e in segs)
                if offset is not None and max_end <= n_cam:
                    # 段坐标 <= 当前(裁后)帧数 -> 落在裁剪空间，需 +offset 平移回原始空间
                    space = "裁剪空间(相对当前裁后源)"
                    corrected = [(s + offset, e + offset) for s, e in segs]
                else:
                    space = "原始空间(相对原始录制)"
                    corrected = segs
                print(f"  [段][{src}] 原始段(1-based)={segs} frame_base={fb} -> {space}")
                print(f"       重建全量视频后正确段(1-based 原始空间)={corrected}")
        else:
            print(f"  [段] episodes.json 与 Keyframes 均未找到 valid_segment/label/theme")

        # 结论
        print(f"  >> 小结: 视频共 {n_cam} 帧, 起自原始帧 {offset if offset is not None else '?'}。"
              f"视频与关节时间轴{'对齐' if gap.max() <= 0.1 and outside == 0 else '存在偏差'}。"
              f"视频{'不' if (offset or 0) > 0 else ''}从原始录制第0帧开始播放。")

    print("\n" + "=" * 78)
    print("取证结束。把以上输出原样贴回即可。")
    print("=" * 78)


if __name__ == "__main__":
    main()
