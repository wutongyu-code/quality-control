#!/usr/bin/env python3
"""build_episodes.py — HDF5 → episodeN 预处理（一次性 / 导入时运行）

把每个 HDF5 episode 解码成「现成文件」，Web 端直接读取，
彻底避免每次观看视频都在 Web 请求链路里实时 ffmpeg 编码（gevent 超时、
.tmp 扩展名、worker 卡死等一系列坑的根源）。

输出目录（镜像 HDF5 结构，Web 用 rel_path 直接推导）：
  <SMB_QUALITY_CHECK>/episodes/<doc_id>/hdf5/<episode_basename>/
    ├─ CameraVideoLeft.mp4
    ├─ CameraVideoRight.mp4
    ├─ CameraVideoMerged.mp4        # 缺则左右 hstack 合成；只有一侧则等于该侧
    ├─ JointStatus.txt              # 25 列语义（底盘/手指/臂/头/膝/臀），空格分隔
    ├─ joint_timestamp.txt          # h5["timestamp_ns"] 绝对 Unix 纳秒
    └─ camera_timestamp.txt         # camera/timestamp_ns 相对纳秒（减首帧）

用法：
  python build_episodes.py --all [--force]          # 全量（增量跳过已生成的）
  python build_episodes.py --all --doc 20260721_AF2A-11   # 只处理单个文档（演示/重点文档场景）
  python build_episodes.py --all --joint-only       # 快速模式：只产关节+时间戳 txt，跳过视频编解码
  python build_episodes.py --rel 20260729_AF3A-5/hdf5/robot_data_20260729_142938.hdf5
"""
import os
import re
import sys
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import config
# DOC_RE / _iter_doc_dirs 复用 scan_document_dirs，避免两份正则不一致
# （home_sampled 文档名带下划线、且可能存在嵌套分类目录，扫描器已支持）
from scan_document_dirs import _iter_doc_dirs, DOC_RE

EPISODES_ROOT = config.EPISODES_ROOT

# ── base64 容错解码（复制自 app.py 的 encoder_script，避免 import app 触发 gunicorn 副作用）──
_B64_RE = re.compile(rb'[^A-Za-z0-9+/]')


def _b64_decode(b):
    s = _B64_RE.sub(b'', b)
    if len(s) % 4 != 0:
        s += b'=' * (4 - len(s) % 4)
    try:
        import base64
        return base64.b64decode(s)
    except Exception:
        return None


def _arr_to_img(a):
    a = np.asarray(a)
    if np.issubdtype(a.dtype, np.floating):
        a = np.clip(a * 255.0, 0, 255).astype(np.uint8)
    else:
        a = a.astype(np.uint8)
    if a.ndim == 2:
        a = np.stack([a] * 3, axis=-1)
    if a.ndim == 3 and a.shape[2] == 1:
        a = np.repeat(a, 3, axis=-1)
    from PIL import Image
    return Image.fromarray(a)


def _decode_frame(el):
    """bytes(base64-JPEG/raw JPEG)/ndarray/str -> RGB PIL Image; None on failure."""
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    import io
    if isinstance(el, np.ndarray):
        if el.ndim == 0:
            # h5py 下标/迭代得到的 0 维 object 标量（如 np.bytes_ / 0-d ndarray），取出内部 python 对象
            el = el.item()
        elif el.ndim >= 2:
            try:
                return _arr_to_img(el).convert("RGB")
            except Exception:
                pass
            el = el.tobytes()
        else:  # 1-d
            el = el.tobytes()
    if isinstance(el, (bytes, bytearray)):
        raw = bytes(el)
    elif isinstance(el, str):
        raw = el.encode("utf-8", "ignore")
    else:
        raw = None
    if raw is None:
        return None
    try:
        return Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        pass
    dec = _b64_decode(raw)
    if dec is not None:
        try:
            return Image.open(io.BytesIO(dec)).convert("RGB")
        except Exception:
            pass
    if raw[:30].lower().startswith(b"data:"):
        try:
            sub = raw.split(b",", 1)[1]
            try:
                return Image.open(io.BytesIO(sub)).convert("RGB")
            except Exception:
                pass
            d2 = _b64_decode(sub)
            if d2 is not None:
                try:
                    return Image.open(io.BytesIO(d2)).convert("RGB")
                except Exception:
                    pass
        except Exception:
            pass
    try:
        arr = np.frombuffer(raw, dtype=np.uint8)
        return Image.open(io.BytesIO(arr.tobytes())).convert("RGB")
    except Exception:
        pass
    return None


def _parse_finger(s):
    """把 hand_status/finger_position 的一行字符串（如 '999,999,980,981,998,999'）
    解析为 5 个 float（取前 5 个手指：拇指…小指；第 6 个多为腕/掌心额外自由度，丢弃）。
    解析失败/空值返回 5 个 0.0。"""
    if s is None:
        return [0.0] * 5
    if isinstance(s, (bytes, bytearray)):
        s = s.decode("utf-8", "ignore")
    s = str(s).strip()
    if not s:
        return [0.0] * 5
    out = []
    for x in s.split(","):
        x = x.strip()
        try:
            out.append(float(x))
        except Exception:
            out.append(0.0)
    while len(out) < 5:
        out.append(0.0)
    return out[:5]


def _assemble_joint25(joint, vact, wact, finger):
    """从 HDF5 多源拼出 25 列语义关节矩阵 (N,25)。

    25 列固定语义（与 import_offline.JOINT_COLUMN_NAMES 一致）：
      0   底盘线速度  <- vact
      1   底盘角速度  <- wact
      2-6 左五指      <- hand_status/finger_position (index0 行, 取前5)
      7-11 右五指     <- hand_status/finger_position (index1 行, 取前5)
      12-16 左臂J1-5  <- joint_data 角度通道 30/33/36/39/42
      17-21 右臂J1-5  <- joint_data 角度通道 51/54/57/60/63
      22 头颈         <- joint_data 角度通道 27 (关节9, 与 analyzer.py 对齐)
      23 膝           <- joint_data 角度通道 6
      24 臀           <- joint_data 角度通道 9
    关节 j 的【角度】在 joint_data 第 3j 列（3j+1 速度、3j+2 力矩，已忽略）。
    """
    if joint is None or joint.shape[0] == 0:
        return None
    N = joint.shape[0]
    rows = np.zeros((N, 25), dtype=float)
    if vact is not None and len(vact) >= N:
        rows[:, 0] = np.asarray(vact[:N], dtype=float)
    if wact is not None and len(wact) >= N:
        rows[:, 1] = np.asarray(wact[:N], dtype=float)
    # 手臂 / 头颈 / 膝 / 臀（joint_data 角度通道 = 第 3j 列）
    rows[:, 12] = joint[:, 30]
    rows[:, 13] = joint[:, 33]
    rows[:, 14] = joint[:, 36]
    rows[:, 15] = joint[:, 39]
    rows[:, 16] = joint[:, 42]
    rows[:, 17] = joint[:, 51]
    rows[:, 18] = joint[:, 54]
    rows[:, 19] = joint[:, 57]
    rows[:, 20] = joint[:, 60]
    rows[:, 21] = joint[:, 63]
    rows[:, 22] = joint[:, 27]
    rows[:, 23] = joint[:, 6]
    rows[:, 24] = joint[:, 9]
    # 手指：每个时间步两行（index 0=左, 1=右），每行 6 值取前 5
    if finger is not None and len(finger) >= 1:
        for i in range(N):
            li, ri = 2 * i, 2 * i + 1
            rows[i, 2:7] = _parse_finger(finger[li] if li < len(finger) else None)
            rows[i, 7:12] = _parse_finger(finger[ri] if ri < len(finger) else None)
    return rows


def _find_hdf5_files(root_dir: Path, doc_dir: Path):
    """兼容平铺 / hdf5 子目录两种布局，返回 [(episode_id, relative_path)]。

    relative_path 相对于传入的 root_dir（origin 或 home_sampled），
    与 scan_document_dirs.py 写入 episode 记录的 _h5_rel 保持一致。
    """
    files = []
    h5dir = doc_dir / "hdf5"
    # 递归：与 scan_document_dirs.find_hdf5_files 保持一致，兼容 hdf5/ 嵌套子目录布局。
    # _h5_rel 写入 episodes.json 后，app._episode_assets_dir 用 parent/stem 反推产物目录，
    # 扫描/落盘/运行时三处共用同一公式，故产物落在 <doc>/hdf5/<sub>/<stem>/ 也能被正确命中。
    candidates = sorted(h5dir.rglob("*.hdf5")) if h5dir.is_dir() else sorted(doc_dir.glob("*.hdf5"))
    for p in candidates:
        files.append((p.stem, str(p.relative_to(root_dir)).replace(os.sep, "/")))
    return files


def _encode_frames(frame_dir: str, fps: float, out_mp4):
    """frame_dir 下 frame_%06d.jpg → ffmpeg 合成 mp4。成功返回 True。

    恒定帧率编码（稳定可靠）。ffmpeg 先写【本地临时文件】，完整退出后再 copyfile 到 SMB，
    规避 gvfs/SMB 直写大文件导致 moov 原子丢失（文件不可播）。
    帧率 fps 由 build_one 用相机真实时长反推（见下），保证视频时长=相机真实跨度。
    """
    try:
        names = os.listdir(frame_dir)
    except OSError:
        return False
    frames = [f for f in names if f.startswith("frame_") and f.endswith(".jpg")]
    if not frames:
        return False
    tmp = tempfile.mkdtemp(prefix="epivid_")
    local_mp4 = os.path.join(tmp, "out.mp4")
    try:
        r = subprocess.run([
            "ffmpeg", "-y", "-framerate", "%.2f" % fps,
            "-i", os.path.join(frame_dir, "frame_%06d.jpg"),
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-preset", "ultrafast", "-crf", "23",
            "-movflags", "+faststart", local_mp4,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
        if r.returncode != 0 or not os.path.exists(local_mp4) or os.path.getsize(local_mp4) == 0:
            return False
        # 本地完整后整文件拷贝到 SMB（见 _gvfs_copy 说明：必须用 gio copy，
        # 不能 Python open/copyfile，否则 gvfs-fuse 新建文件报 Errno 95）。
        return _gvfs_copy(local_mp4, out_mp4)
    except Exception as e:
        print(f"    [warn] 视频合成失败: {e}", file=sys.stderr)
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _gvfs_copy(src, dst):
    """gvfs/SMB 安全拷贝。

    本环境实测坑（robot_data_20260908_115506）：`gio copy` 对【已存在】的 SMB 文件
    会「returncode=0 但不真正覆盖」——旧文件内容永不被替换，表现为
    「重生成功（merged=yes）但视频仍是旧内容 / 19 帧」。原 _gvfs_copy 的成功判定
    `getsize(dst)>0` 读到的是那个旧文件，故误报成功。

    修复策略：覆盖写 = 先删旧文件，再走「新建」路径（gio copy 对新建文件可靠，
    见原注释：fuse O_CREAT 新建会 Errno 95，必须用 gio，不能用 Python open）。
    删旧优先用 fuse unlink，失败再试 gio remove。最后兜底 fuse 直接写。
    返回是否成功。
    """
    dst = str(dst)
    dst_p = Path(dst)
    m = re.match(r".*/gvfs/smb-share:server=([^,]+),share=([^/]+)/(.*)$", dst)
    uri = "smb://%s/%s/%s" % (m.group(1), m.group(2), m.group(3)) if m else None
    # —— 覆盖写：先删旧文件，再走新建路径（绕开 gio 对已存在文件静默不覆盖）——
    if dst_p.exists():
        _deleted = False
        try:
            dst_p.unlink()
            _deleted = True
        except Exception as e:
            print(f"    [warn] fuse 删旧文件失败，改 gio remove: {e}", file=sys.stderr)
        if not _deleted and uri:
            try:
                subprocess.run(["gio", "remove", uri],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                _deleted = True
            except Exception as e:
                print(f"    [warn] gio remove 也失败: {e}", file=sys.stderr)
    # —— 新建文件：gio copy（fuse O_CREAT 会 Errno 95，必须走 GIO 后端）——
    if uri:
        try:
            r = subprocess.run(["gio", "copy", src, uri],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            if r.returncode == 0 and dst_p.exists() and dst_p.stat().st_size > 0:
                return True
        except Exception as e:
            print(f"    [warn] gio copy 失败: {e}", file=sys.stderr)
    # 兜底：fuse 直接写（覆盖/新建均可）
    try:
        with open(src, "rb") as f_src, open(dst, "wb") as f_dst:
            shutil.copyfileobj(f_src, f_dst, length=1024 * 1024)
        return dst_p.exists() and dst_p.stat().st_size > 0
    except Exception as e:
        print(f"    [warn] 视频合成失败: {e}", file=sys.stderr)
        return False


def build_one(rel_path: str, force: bool = False, joint_only: bool = False,
              root_path: Path = None):
    """处理单个 episode，生成 episodeN 目录。返回 'ok' / 'skipped' / 'failed'。

    joint_only=True 时只产 JointStatus.txt + 时间戳 txt（秒级/文件），
    跳过所有视频编解码（逐帧 HDF5→JPEG→ffmpeg 是主要瓶颈）。
    root_path 为源根（origin / home_sampled），用于还原源 HDF5；
    默认 config.SMB_ORIGIN（兼容 --rel 手动单条调用）。
    """
    import h5py
    if root_path is None:
        root_path = config.SMB_ORIGIN
    full = root_path / rel_path
    if not full.exists():
        print(f"  SKIP {rel_path}: 源 HDF5 不存在（源根 {root_path}）", file=sys.stderr)
        return "failed"
    out_dir = EPISODES_ROOT / Path(rel_path).parent / Path(rel_path).stem
    # joint_only 模式用 JointStatus.txt 判断是否已生成；全量模式用 merged.mp4
    sentinel = out_dir / ("JointStatus.txt" if joint_only else "CameraVideoMerged.mp4")
    if (not force) and sentinel.exists() and sentinel.stat().st_size > 0:
        return "skipped"
    out_dir.mkdir(parents=True, exist_ok=True)

    n_left = n_right = 0
    try:
        with h5py.File(full, "r") as h5:
            cam = h5.get("camera")
            # 健壮性：部分 ep 的 vact/wact/finger_position/timestamp_ns 等字段在
            # HDF5 里是 group 而非 dataset（如 bytes 帧的 20260805_*），直接 [:]
            # 切片会抛 "Accessing a group is done with bytes or str, not <class 'slice'>"。
            # 先 isinstance(Dataset) 再读，group 跳过不崩。
            cam_ts = cam["timestamp_ns"][:] if (isinstance(cam, h5py.Group) and isinstance(cam.get("timestamp_ns"), h5py.Dataset)) else None
            joint = h5["joint_data"][:] if isinstance(h5.get("joint_data"), h5py.Dataset) else None
            joint_ts = h5["timestamp_ns"][:] if isinstance(h5.get("timestamp_ns"), h5py.Dataset) else None
            vact = h5["vact"][:] if isinstance(h5.get("vact"), h5py.Dataset) else None
            wact = h5["wact"][:] if isinstance(h5.get("wact"), h5py.Dataset) else None
            finger = None
            hs = h5.get("hand_status")
            if isinstance(hs, h5py.Group) and isinstance(hs.get("finger_position"), h5py.Dataset):
                finger = hs["finger_position"][:]

            # 视频：流式解码——每帧解码后立即落 JPEG 临时文件并释放，绝不把整集帧堆在内存
            # （旧实现用 left_frames/right_frames 列表持有全部解码帧，单集可吃上百 GB 内存，已废弃）
            left_mp4 = right_mp4 = None
            ok_left = ok_right = False
            if not joint_only:
                tmpd = tempfile.mkdtemp(prefix="epivid_")
                try:
                    left_dir = os.path.join(tmpd, "L")
                    right_dir = os.path.join(tmpd, "R")
                    os.makedirs(left_dir, exist_ok=True)
                    os.makedirs(right_dir, exist_ok=True)
                    left_ds = cam.get("left_picture") if (isinstance(cam, h5py.Group) and isinstance(cam.get("left_picture"), h5py.Dataset)) else None
                    right_ds = cam.get("right_picture") if (isinstance(cam, h5py.Group) and isinstance(cam.get("right_picture"), h5py.Dataset)) else None
                    if left_ds is not None:
                        for i in range(int(left_ds.shape[0])):
                            img = _decode_frame(left_ds[i])
                            if img is not None:
                                img.save(os.path.join(left_dir, "frame_%06d.jpg" % n_left), "JPEG", quality=90)
                                n_left += 1
                    if right_ds is not None:
                        for i in range(int(right_ds.shape[0])):
                            img = _decode_frame(right_ds[i])
                            if img is not None:
                                img.save(os.path.join(right_dir, "frame_%06d.jpg" % n_right), "JPEG", quality=90)
                                n_right += 1
                    if n_left > 0 or n_right > 0:
                        cam_dur = 0.0
                        robust_dur = 0.0
                        if cam_ts is not None and len(cam_ts) >= 2:
                            cam_dur = float(cam_ts[-1] - cam_ts[0]) / 1e9
                            # 时间戳卫生检查（2026-09-14）：相机跨度会被【断流重连/时钟跳变】污染，
                            # 曾出现 546 帧跨度 240333s（≈66.7 小时）→ fps 被下方 max(1.0,…) 兜到 1fps，
                            # 视频慢放成 9 分钟。用【帧间隔中位数】估算稳健时长 robust_dur：
                            # 跨度 > 稳健时长 1.5 倍即判定异常，改用稳健时长（原速播放，压缩空洞）。
                            # 正常条（含几秒级小空洞）不受影响，仍走方案 A 的相机真实跨度。
                            try:
                                _dt = np.diff(np.asarray(cam_ts, dtype="int64")) / 1e9
                                _med = float(np.median(_dt)) if _dt.size else 0.0
                                if _med > 0:
                                    robust_dur = _med * (len(cam_ts) - 1)
                            except Exception:
                                robust_dur = 0.0
                        # 强制帧率清单（config.FORCED_FPS_DOCS）：命中后视频直接按配置 fps 编码，
                        # 绕过相机时间戳反推 / ts-fix（AF3A-5 相机时间戳异常 → 2.65fps 慢放）。
                        _forced_fps = 0.0
                        try:
                            _forced_fps = float(config.FORCED_FPS_DOCS.get(Path(rel_path).parent.name, 0) or 0)
                        except (ValueError, AttributeError):
                            _forced_fps = 0.0
                        if _forced_fps > 0:
                            fps = _forced_fps
                        else:
                            # 根治 跳pin（方案 A）：视频时长用【相机真实跨度】反推 fps，
                            # 不再用 joint_dur 绑架视频时长。fps = 帧数/相机跨度 ≈ 22Hz（=相机真实有效帧率）。
                            # 相机 26.9s 采集如实铺成 26.9s 视频，关节曲线按各自时间戳对齐即可，二者不互相挤压。
                            target_dur = cam_dur if cam_dur > 0 else 20.0
                            if robust_dur > 0 and cam_dur > robust_dur * 1.5:
                                target_dur = robust_dur
                                print(f"  [ts-fix] {rel_path}: 相机跨度异常 {cam_dur:.1f}s"
                                      f" → 按中位帧间隔修正为 {robust_dur:.2f}s", file=sys.stderr)
                            fps = max(1.0, min(60.0, max(n_left, n_right) / target_dur)) if target_dur > 0 else 20.0
                        left_mp4 = out_dir / "CameraVideoLeft.mp4"
                        right_mp4 = out_dir / "CameraVideoRight.mp4"
                        ok_left = _encode_frames(left_dir, fps, left_mp4) if n_left else False
                        ok_right = _encode_frames(right_dir, fps, right_mp4) if n_right else False
                finally:
                    shutil.rmtree(tmpd, ignore_errors=True)
    except Exception as e:
        print(f"  FAILED {rel_path}: 读取 HDF5 失败 {e}", file=sys.stderr)
        return "failed"

    if not joint_only:
        merged = out_dir / "CameraVideoMerged.mp4"
        if ok_left and ok_right:
            # 双目水平拼接（hstack）。先写【本地临时文件】，完整后 copyfile 到 SMB，
            # 避免 gvfs/SMB 写入大文件时 moov 原子丢失导致文件不可播（与 _encode_frames 同因同修）。
            local_merged = os.path.join(tempfile.gettempdir(),
                                       "epivid_merge_%d.mp4" % os.getpid())
            r = subprocess.run([
                "ffmpeg", "-y", "-i", str(left_mp4), "-i", str(right_mp4),
                "-filter_complex",
                "[0:v]scale=-2:480[lv];[1:v]scale=-2:480[rv];[lv][rv]hstack=inputs=2[v]",
                "-map", "[v]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-preset", "ultrafast", "-crf", "23",
                "-movflags", "+faststart", local_merged,
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            if r.returncode == 0 and os.path.exists(local_merged) and os.path.getsize(local_merged) > 0:
                try:
                    _gvfs_copy(local_merged, str(merged))
                except Exception as e:
                    print(f"    [warn] merged 复制到 SMB 失败: {e}", file=sys.stderr)
            else:
                # hstack 失败：回退为左相机（本地已完整，直接拷）
                try:
                    _gvfs_copy(str(left_mp4), str(merged))
                except Exception as e:
                    print(f"    [warn] merged 回退拷贝失败: {e}", file=sys.stderr)
            try:
                os.remove(local_merged)
            except OSError:
                pass
        elif ok_left:
            try:
                _gvfs_copy(str(left_mp4), str(merged))
            except Exception as e:
                print(f"    [warn] merged 拷贝失败: {e}", file=sys.stderr)
        elif ok_right:
            try:
                _gvfs_copy(str(right_mp4), str(merged))
            except Exception as e:
                print(f"    [warn] merged 拷贝失败: {e}", file=sys.stderr)
        else:
            (out_dir / "no_recording.txt").write_text("no camera frames decoded\n")

    # ── 关节(25 列语义) + 时间戳 txt ──
    joint25 = _assemble_joint25(joint, vact, wact, finger)
    if joint25 is not None:
        np.savetxt(out_dir / "JointStatus.txt", joint25, fmt="%.6f", delimiter=" ")
    if joint_ts is not None and len(joint_ts) > 0:
        np.savetxt(out_dir / "joint_timestamp.txt", np.asarray(joint_ts, dtype=np.int64), fmt="%d")
    if cam_ts is not None and len(cam_ts) > 0:
        cam_rel = np.asarray(cam_ts, dtype=np.int64) - int(cam_ts[0])
        np.savetxt(out_dir / "camera_timestamp.txt", cam_rel, fmt="%d")
        # (b) 同源对齐：额外落绝对 ns 相机时间戳，供 load_joints_from_txt 做最近帧映射
        np.savetxt(out_dir / "camera_timestamp_abs.txt", np.asarray(cam_ts, dtype=np.int64), fmt="%d")

    if joint_only:
        print(f"  OK {rel_path}: joint-only (no video)", file=sys.stderr)
    else:
        print(f"  OK {rel_path}: left={n_left} right={n_right} frames, "
              f"merged={'yes' if (out_dir / 'CameraVideoMerged.mp4').exists() else 'no'}", file=sys.stderr)
    return "ok"


def regen_cam_abs_one(rel_path: str, root_path: Path = None):
    """仅给已存在的产物目录补写 camera_timestamp_abs.txt（绝对 ns），不重新编码视频/关节。"""
    import h5py
    if root_path is None:
        root_path = config.SMB_ORIGIN
    full = root_path / rel_path
    if not full.exists():
        print(f"  SKIP {rel_path}: 源 HDF5 不存在", file=sys.stderr)
        return "failed"
    out_dir = EPISODES_ROOT / Path(rel_path).parent / Path(rel_path).stem
    if not out_dir.exists():
        print(f"  SKIP {rel_path}: 产物目录不存在（尚未 build）", file=sys.stderr)
        return "skipped"
    try:
        with h5py.File(full, "r") as h5:
            cam = h5.get("camera")
            cam_ts = cam["timestamp_ns"][:] if (isinstance(cam, h5py.Group) and isinstance(cam.get("timestamp_ns"), h5py.Dataset)) else None
        if cam_ts is None or len(cam_ts) == 0:
            print(f"  SKIP {rel_path}: 无 camera/timestamp_ns", file=sys.stderr)
            return "skipped"
        np.savetxt(out_dir / "camera_timestamp_abs.txt", np.asarray(cam_ts, dtype=np.int64), fmt="%d")
        print(f"  OK {rel_path}: camera_timestamp_abs.txt ({len(cam_ts)} 帧)", file=sys.stderr)
        return "ok"
    except Exception as e:
        print(f"  FAILED {rel_path}: {e}", file=sys.stderr)
        return "failed"


def build_all(force: bool = False, joint_only: bool = False, doc: str = None, regen_cam_abs: bool = False):
    roots = [(name, Path(p)) for name, p in config.DOC_SOURCE_ROOTS]
    if doc:
        print(f"限定文档: {doc}", file=sys.stderr)
    stats = {"ok": 0, "skipped": 0, "failed": 0}
    seen = set()
    for root_name, root_path in roots:
        if not root_path.exists():
            print(f"WARN: 源根 [{root_name}] 未挂载或不存在，跳过: {root_path}", file=sys.stderr)
            continue
        print(f"处理源根 [{root_name}]: {root_path}", file=sys.stderr)
        for p in sorted(_iter_doc_dirs(root_path)):
            if p.name in seen:
                print(f"  SKIP {p.name}: 文档名重复（已先于其他源根处理），跳过", file=sys.stderr)
                continue
            if doc and p.name != doc:
                continue
            seen.add(p.name)
            for _epid, rel in _find_hdf5_files(root_path, p):
                try:
                    if regen_cam_abs:
                        st = regen_cam_abs_one(rel, root_path=root_path)
                    else:
                        st = build_one(rel, force=force, joint_only=joint_only, root_path=root_path)
                except Exception as e:
                    st = "failed"
                    print(f"  EXCEPTION {rel}: {e}", file=sys.stderr)
                stats[st] = stats.get(st, 0) + 1
    print(f"完成：ok={stats['ok']} skipped={stats['skipped']} failed={stats['failed']} "
          f"→ 输出根目录 {EPISODES_ROOT}", file=sys.stderr)


def _selftest():
    """本地逻辑自测：用合成数据验证 25 列映射（不依赖 SMB / h5py 文件）。"""
    N = 10
    joint = np.zeros((N, 72), dtype=float)
    joint[:, 30] = 1.0
    joint[:, 33] = 2.0
    joint[:, 36] = 3.0
    joint[:, 39] = 4.0
    joint[:, 42] = 5.0
    joint[:, 51] = 6.0
    joint[:, 54] = 7.0
    joint[:, 57] = 8.0
    joint[:, 60] = 9.0
    joint[:, 63] = 10.0
    joint[:, 27] = 11.0
    joint[:, 6] = 12.0
    joint[:, 9] = 13.0
    vact = np.arange(N, dtype=float)
    wact = np.arange(N, dtype=float) * 0.1
    finger = np.array([f"{i},{i+1},{i+2},{i+3},{i+4},{i+5}" for i in range(2 * N)], dtype=object)
    out = _assemble_joint25(joint, vact, wact, finger)
    assert out.shape == (N, 25), out.shape
    assert out[0, 0] == 0.0 and abs(out[0, 1] - 0.0) < 1e-9
    assert list(out[0, 12:17]) == [1.0, 2.0, 3.0, 4.0, 5.0], out[0, 12:17]
    assert list(out[0, 17:22]) == [6.0, 7.0, 8.0, 9.0, 10.0], out[0, 17:22]
    assert out[0, 22] == 11.0 and out[0, 23] == 12.0 and out[0, 24] == 13.0
    # 手指: index0='0,1,2,3,4,5' -> 左五指 [0,1,2,3,4]; index1='1,2,3,4,5,6' -> 右五指 [1,2,3,4,5]
    assert list(out[0, 2:7]) == [0.0, 1.0, 2.0, 3.0, 4.0], out[0, 2:7]
    assert list(out[0, 7:12]) == [1.0, 2.0, 3.0, 4.0, 5.0], out[0, 7:12]
    # 空手指容错
    out2 = _assemble_joint25(joint, vact, wact, None)
    assert out2 is not None and out2.shape == (N, 25)
    print("SELFTEST OK: 25 列映射逻辑正确 (shape=%s)" % (out.shape,))


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--selftest" in args:
        _selftest()
    elif "--all" in args:
        # 可选 --doc <doc_id> 限定只处理单个文档（用于"只弄好一个文档"的场景）
        doc = None
        if "--doc" in args:
            i = args.index("--doc")
            doc = args[i + 1] if i + 1 < len(args) else None
        build_all(force="--force" in args, joint_only="--joint-only" in args, doc=doc)
    elif "--regen-cam-abs" in args:
        # (b) 同源对齐：给存量产物补写 camera_timestamp_abs.txt（不重编码视频/关节）
        doc = None
        if "--doc" in args:
            i = args.index("--doc")
            doc = args[i + 1] if i + 1 < len(args) else None
        build_all(force=False, regen_cam_abs=True, doc=doc)
    elif "--rel" in args:
        i = args.index("--rel")
        rel = args[i + 1]
        force = "--force" in args
        # 解析源根（与 build_all 一致）：在 DOC_SOURCE_ROOTS 中找含该 rel 的根，
        # 否则兜底 SMB_ORIGIN。修复旧逻辑硬编码 SMB_ORIGIN 导致 home_sampled/pazhou 源 --rel 重建失败。
        root_path = None
        for _name, rp in config.DOC_SOURCE_ROOTS:
            if (Path(rp) / rel).exists():
                root_path = Path(rp)
                break
        if root_path is None:
            root_path = config.SMB_ORIGIN
        build_one(rel, force=force, root_path=root_path)
    else:
        print(__doc__)
        sys.exit(1)
