#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
trim_hdf5_by_keyframes.py —— 按 Keyframes 标注裁剪源 HDF5 的段外帧。

背景：
  robot_qc 质检员在 local_qc.html 用「截断」标出片段，写进
  quality_check/Keyframes/<doc>/<ep>.json。C4 格式（2026-09-17 起）：
  保留集 = valid_segment=[{start,end}, ...]（有效片段区，截断产物）；
  label=[{start,end,description}] 是有效片段内的子范围（可重叠），仅作语义描述、不参与裁剪；
  theme 只是字符串，不再携带区间。索引均为【相机帧空间】
  (已取证：total_frames(json)=camera/left_picture 帧数)。本脚本删除
  保留集之外的帧，使机器人拿到的 HDF5 只含有效片段。
  兼容旧 C3 文件（无 valid_segment）：保留集 = label 段 ∪ 顶层 start/end 主题段。

安全机制（铁律）：
  - 默认 --dry-run，只打印计划，不写盘；--apply 才执行。
  - 临时文件写到【本地文件系统】(脚本目录 <ep>.trim.tmp.hdf5)，绝不直接写 gvfs
    SMB 挂载——HDF5 就地 extend 会被 gvfs 以 ENOTSUP 拒绝并级联段错误。
  - 本地写好后轻量校验（能打开 + 帧数一致 + 首末相机帧非空，不调 cv2/PIL）；
    通过后：gio copy 把原文件备份到 .qc_trim_backup/，再 gio copy 本地成品覆盖
    原文件（原文件永不半成品、校验失败绝不替换）。
  - range 端点超出 camera 帧数 → 视为非相机空间，直接报错跳过，不静默转换。
  - 每段窗口时长异常(>预期3倍) → 告警跳过该 ep（防跨集污染误裁），--force 可强过。

裁剪规则：
  - camera(left/right/timestamp_ns)：按 valid_segment（无则 label 段 ∪ 主题段）并集的帧索引保留
    （内部统一 1-based 后由掩码取并集，详见 segments()）。
  - joint(joint_data/timestamp_ns/device_name/operator_name/type/vact/wact/...)：
    按【时间窗】[cam_ts[a], cam_ts[b]] 保留，保证与相机对齐（joint≠camera 帧数）。
  - flag 末帧：裁后新末帧的 flag 统一写为 2（上司决定：原 2/3 一律归一为 2，保留"回合结束"信号），
    保留"回合结束"信号（2026-09-20 大D 要求；原文件无 flag 或末帧非 2/3 则不改）。
  - 其它数据集：原样复制。

用法：
  python3 trim_hdf5_by_keyframes.py --ep robot_data_20260914_114102            # 看计划
  python3 trim_hdf5_by_keyframes.py --ep robot_data_20260914_114102 --apply    # 真实执行
  python3 trim_hdf5_by_keyframes.py --doc 20260914_AF3A-5_door_open_chassis_move --apply
  python3 trim_hdf5_by_keyframes.py --all --apply                             # 全平台 frac<1 的 ep
"""
import os, sys, json, shutil, argparse, subprocess, time, tempfile, io, re, contextlib
import multiprocessing as mp
from pathlib import Path

import numpy as np
import h5py
import faulthandler
faulthandler.enable()  # 段错误时打印 C 级回溯，便于定位崩在写盘还是校验

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))
import config  # noqa: E402

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"
BACKUP_ROOT = GVFS / "origin" / ".qc_trim_backup"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]

_INDEX = None  # ep_id -> (src_root, h5_path)，--doc / --all 时一次性构建

# 2026-10-12 并行：worker 私有编号，决定 LOCAL_TMP 的私有子目录 w<N>/
_WORKER_ID = "0"



def _build_index(doc=None):
    """构建 ep_id -> (src_root, h5_path) 索引，避免每 ep 在 gvfs 上做递归 glob（数小时→秒级）。

    - doc 给定：仅浅遍历 4 源根下的【两种布局】（一次遍历/根）：
        嵌套 <root>/<doc>/hdf5/*.hdf5（老文档主流）
        平铺 <root>/<doc>/*.hdf5（如 20261019_pazhou_closedoor_darklight）
      ⚠️ 只扫嵌套会对平铺文档建出【空索引】→ --doc 批量全报「未找到源 HDF5」
        且 [index] ep 数=0（2026-10-20 实证）。
    - doc=None（--all）：递归遍历 4 源根下所有 *.hdf5（共 4 次遍历，而非 N ep × 4 根）。
    路径布局：嵌套 <root>/<doc>/hdf5/<ep>.hdf5 或 平铺 <root>/<doc>/<ep>.hdf5。"""
    global _INDEX
    _INDEX = {}
    for r in SOURCE_ROOTS:
        if doc:
            # 两种布局都扫（嵌套优先；平铺仅补漏，同名 ep 以先命中者为准）
            bases = [GVFS / r / doc / "hdf5", GVFS / r / doc]
            pat = "*.hdf5"
        else:
            bases = [GVFS / r]
            pat = "**/*.hdf5"
        for base in bases:
            if not base.is_dir():
                continue
            try:
                for p in base.glob(pat):
                    ep = p.stem
                    if ep not in _INDEX:
                        _INDEX[ep] = (GVFS / r, p)
            except OSError:
                continue
    return _INDEX


def find_hdf5(ep):
    if _INDEX is not None:
        return _INDEX.get(ep, (None, None))
    # 兜底（仅 --ep 且无 --doc/--all 时）：递归 glob，带 3 次重试扛 gvfs/SMB 瞬断
    for r in SOURCE_ROOTS:
        hits = []
        ok = False
        for attempt in range(3):   # gvfs/SMB 瞬断可能让 glob 遍历目录时抛 I/O error
            try:                    # 重试几次扛过瞬时抖动，仍失败才跳过该源根
                hits = list((GVFS / r).glob(f"**/{ep}.hdf5"))
                ok = True
                break
            except OSError as e:
                print(f"[warn] find_hdf5: 源根 {r} glob 失败(尝试{attempt + 1}/3, {e})，重试")
        if not ok:
            print(f"[warn] find_hdf5: 源根 {r} 持续 glob 失败，跳过该根")
            continue
        if hits:
            return (GVFS / r), hits[0]
    return None, None


def load_ranges(ep):
    for f in KF.rglob(f"{ep}.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        # C4：valid_segment(有效片段区) 为准；兼容旧文件仍只有 label/theme
        if d.get("episode_id") == ep and (d.get("valid_segment") or d.get("label") or d.get("theme")):
            return d
    return None


def segments(kf):
    """从 Keyframes JSON 抽取保留集 (start,end)，用于裁剪。

    C4（2026-09-17 起）：
      - valid_segment=[{start,end}, ...] 即保留集：有效片段区（截断产物，相机帧空间）；
      - label=[{start,end,description}] 是有效片段内的子范围（可重叠），仅描述语义，
        不参与裁剪（它们本就落在 valid_segment 内，再并一次也不会扩大保留集）；
      - theme 只是字符串，不再携带区间；
      - 帧号 C4 为 0-based（payload 带 frame_base:0），旧文件无 frame_base 视作 1-based；
    内部统一换算为【1-based】（见 segments() 的 shift），再喂给掩码/安全校验。
    兼容旧 C3 文件（无 valid_segment）：保留集 = label 段 ∪ 顶层 start/end 主题段。
    任一段非法则跳过该段（不中断整个 ep）。
    """
    # 帧基：C4=0-based（frame_base:0）→ +1 转 1-based；旧导出无该字段=1-based 已对齐 → shift=0。
    #        统一为 1-based 喂给掩码(L246 s-1/e-1)与安全校验(L238 s<1)。
    shift = 1 if kf.get("frame_base") == 0 else 0
    out = []
    vs = kf.get("valid_segment")
    if isinstance(vs, list) and vs:        # C4：以有效片段区为保留集
        for s in vs:
            try:
                out.append((int(s["start"]) + shift, int(s["end"]) + shift))
            except (KeyError, TypeError, ValueError):
                continue
        return out
    for l in kf.get("label") or []:        # C3 回退
        try:
            out.append((int(l["start"]) + shift, int(l["end"]) + shift))
        except (KeyError, TypeError, ValueError):
            continue
    if kf.get("theme"):                    # C3 主题段：string 名 + 顶层 start/end
        try:
            out.append((int(kf["start"]) + shift, int(kf["end"]) + shift))
        except (KeyError, TypeError, ValueError):
            pass
    return out


def decode_ok(decoder, ds, idx):
    """用 build_episodes 同款解码器校验：能取出且非全零即可。"""
    try:
        img = decoder(ds[idx])
        return img is not None and getattr(img, "size", (1,)) > (0, 0)
    except Exception:
        return False


def _gio_size(p):
    """取文件大小：本地路径用 os.path.getsize；gvfs URI 用 gio info。

    ⚠️ 为什么不用 ls/stat：gvfs 走 FUSE，属性有缓存——2026-09-30 实测 gio move
    明明覆盖成功，`ls -la` 仍显示旧 size/mtime（假阴性）。gio info 直连后端，
    是唯一可信的元数据来源。"""
    sp = str(p)
    if sp.startswith("file://"):
        sp = sp[7:]
    if "://" not in sp:
        try:
            return os.path.getsize(sp)
        except OSError:
            return None
    r = subprocess.run(["gio", "info", str(p)], capture_output=True, text=True)
    for line in (r.stdout or "").splitlines():
        t = line.strip()
        if t.startswith("standard::size:"):
            try:
                return int(t.split(":", 2)[-1].strip())
            except ValueError:
                return None
    return None


def _gio_move_overwrite(src, dst, suffix=".pretrim"):
    """覆盖写被 SMB oplock 挡住时的绕法（2026-09-30 实证唯一可靠路线）。

    ① gio move <dst> → <dst><suffix>   （原名让位；同盘 rename 不触发 oplock）
    ② gio copy <src> → <dst>           （路径已空 → 不触发"覆盖已存在文件"的 busy）
    ③ gio info 校验 dst 大小 == src 大小；任一步失败 → 把让位文件改回原名（回滚）

    ⚠️ 为什么不用「copy 成 .qcnew 再 gio move 覆盖」：实测 gio move 到【已存在】的目标
       会 rc=1 "文件已存在"(G_IO_ERROR_EXISTS)（161114/162756/164717 三集全中）。
    ⚠️ 让位文件 <dst><suffix> 就是原稿；脚本不自动删（.qc_trim_backup 里另有一份 .bak，
       确认无误后可 `gio remove <dst><suffix>` 释放空间）。
    """
    aside = str(dst) + suffix
    subprocess.run(["gio", "remove", aside], capture_output=True, text=True)
    r = subprocess.run(["gio", "move", str(dst), aside], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(
            f"绕法 step1 让位 gio move 失败(rc={r.returncode}): {(r.stderr or '').strip()}")
    r = subprocess.run(["gio", "copy", str(src), str(dst)], capture_output=True, text=True)
    if r.returncode != 0:
        subprocess.run(["gio", "move", aside, str(dst)], capture_output=True, text=True)
        raise RuntimeError(
            f"绕法 step2 gio copy 失败(rc={r.returncode}): {(r.stderr or '').strip()}（已回滚让位文件）")
    exp, got = _gio_size(src), _gio_size(dst)
    if exp and got != exp:
        subprocess.run(["gio", "move", aside, str(dst)], capture_output=True, text=True)
        raise RuntimeError(
            f"绕法后大小校验失败: dst={got} != src={exp}（已回滚）")
    print(f"[v] 绕法覆盖成功(让位{suffix}+copy)，size={got}；原稿留为 <dst>{suffix}", flush=True)


def gvfs_copy(src, dst):
    """把文件放到 gvfs SMB 挂载：一律 gio copy（gvfs-aware，覆盖已有文件）。

    ⚠️ 关键修复（2026-09-18 实证）：gio copy 偶发"设备或资源忙"(rc=1) 是 gvfsd-smb
    瞬时争用（8000 质检站并发读同一批 SMB 文件时常见），属【可重试瞬态】。
    ⚠️🔴 绝不因 busy 回退 shutil.copyfile（2026-09-29 实证二次血案）：直写 FUSE
    挂载点后，紧接着 build_one 从同挂载点回读会命中【陈旧读缓存】——轻则 h5py
    "address of object past end of allocation" 假失败，重则【静默读到错数据】：
    left=0 right=0 全帧解码失败 + JointStatus/camera_timestamp_abs.txt 被错乱数据
    覆盖 → 前端折线图数据错乱、mp4 停留旧版。故 busy 一律指数退避重试；
    持续失败 → 抛 RuntimeError（调用方保留本地成品、跳过该 ep），只有 gio
    命令根本不存在时才退 shutil 兜底。
    ⚠️ 不能用 shutil.copy2：它末尾 copystat 会 chmod，gvfs 不支持 chmod → ENOTSUP。
    ⚠️ 不能让 h5py 直接写 gvfs（HDF5 就地 extend 会被 gvfs 以 ENOTSUP 拒绝）。
    ✅ 2026-09-30 加固：8 次退避仍 busy 时不再放弃，改走 _gio_move_overwrite()
    （已走「让位(.pretrim)+copy」路线：先 move 原文件让位、再 copy 覆盖、最后 gio info
     校验大小；.qcnew 路线已证伪——见 _gio_move_overwrite 与下方 busy 分支）。
    ⚠️ 覆盖后校验一律用 gio info，禁用 ls（FUSE 属性缓存会显示旧值）。"""
    for attempt in range(8):
        # 2026-10-10 根因修复：gvfsd-smb 对【覆盖/改名已存在文件】持续 busy(rc=1 设备忙)，
        # 但对【删除文件】【新建文件】正常（64MB 预检 + 09-39 实证）。故每次先删后建，
        # 把“覆盖”变成“新建”，彻底绕开 replace/rename 死锁。删失败（不存在）忽略即可。
        try:
            subprocess.run(["gio", "remove", str(dst)], capture_output=True, text=True)
        except Exception:
            pass
        try:
            r = subprocess.run(["gio", "copy", str(src), str(dst)],
                               capture_output=True, text=True)
        except FileNotFoundError:
            print("[warn] 无 gio 命令，回退 shutil.copyfile（仅限 gio 缺失场景）")
            shutil.copyfile(src, dst)  # 只拷数据，跳过 chmod(gvfs 上 ENOTSUP)
            return
        if r.returncode == 0:
            return
        # busy(设备忙/资源忙) 视为瞬态，退避重试；其它硬错直接放弃
        # ⚠️ 该服务器 gio 打印【中文】"设备或资源忙"，必须同时匹配 "忙"，
        #    否则永不重试 → 总退 shutil → build_one 命中陈旧读缓存。
        s = (r.stderr or "").lower()
        if ("busy" in s or "忙" in s) and attempt < 7:
            wait = 2.0 * (attempt + 1)
            print(f"[warn] gio copy busy(尝试{attempt + 1}/8)，{wait:.0f}s 后重试", flush=True)
            time.sleep(wait)
            continue
        if "busy" in s or "忙" in s:
            # 8 次退避仍 busy：已先删后建（绕开 replace 死锁），仍失败说明 gvfsd-smb 会话
            # 彻底 wedge，放弃本 ep（调用方保留本地成品、用 .bak 恢复）。不再走 rename 让位
            # （_gio_move_overwrite），那条路在 gvfsd-smb 上对“已存在文件改名”必 rc=1 死锁。
            raise RuntimeError(
                f"gio copy 8 次仍 busy（已先删后建绕过 replace 死锁），会话可能 wedge："
                f"{(r.stderr or '').strip()}")
        raise RuntimeError(
            f"gio copy 失败(rc={r.returncode}): {(r.stderr or '').strip()}；"
            f"为免陈旧缓存毒化产物，拒绝回退 shutil 直写 gvfs")


def _hs_index_extract(n_hs, n_joint, kept_j, hs_index):
    """用 hand_status/index 的【真实手编号】分组，返回被保留关节帧在各手组里的
    样本下标。返回 None 表示无法由 index 推断（调用方回退 ratio 块抽取）。

    ⚠️ 已实证：hand_status/index 取值是 0/1 交替的【手编号】(左/右)，
       不是「样本→关节帧号」。每关节帧含各手各一个采样，故每个手组恰好
       n_joint 个样本、按关节帧顺序。据此对块式[0,1,0,1]与拆分式[0..0,1..1]
       两种组织都正确，不靠猜测配对方式。
    """
    if hs_index is None or hs_index.shape[0] != n_hs:
        return None
    if n_hs % n_joint != 0:
        return None
    # 按手编号分组：{hand_id: [sample_pos, ...]}
    groups = {}
    for s, hid in enumerate(int(x) for x in hs_index):
        groups.setdefault(hid, []).append(s)
    if not groups:
        return None
    # 每个手组必须恰好 n_joint 个样本（每关节帧一个），否则组织结构异常
    if any(len(v) != n_joint for v in groups.values()):
        return None
    if kept_j.size == 0:
        return np.array([], dtype=np.int64)
    parts = []
    for hid in sorted(groups.keys()):
        g = groups[hid]  # g[j] = 手 hid 第 j 关节帧的样本位置
        parts.append([g[j] for j in kept_j])
    # 按样本位置升序排序，保持原始文件内的排列顺序（块式→[L,R,L,R]交替；
    # 拆分→[L_kept, R_kept]），不破坏任何依赖原顺序的下游读取。
    return np.sort(np.concatenate([np.asarray(p, dtype=np.int64) for p in parts]))


def trim_one(ep, apply, force, no_mp4):
    kf = load_ranges(ep)
    if not kf:
        print(f"[skip] {ep}: 无 valid_segment/label/theme"); return "skip"
    print(f"[info] {ep}: 帧基=" + ("0-based(frame_base=0，已 +1 转 1-based)" if kf.get("frame_base") == 0
                                 else "1-based(旧格式，已对齐)"))
    segs = segments(kf)
    if not segs:
        print(f"[skip] {ep}: 无有效片段(valid_segment/label/theme)"); return "skip"
    src_root, h5 = find_hdf5(ep)
    if not h5:
        print(f"[skip] {ep}: 未找到源 HDF5"); return "skip"

    # 安全闸（2026-09-18 固化）：已裁过的 ep（.qc_trim_backup 有备份）一律跳过。
    # 防"在已裁文件上重跑 --apply"：标注是【原始帧空间】，已裁文件帧数更小 →
    # 端点超出被判非相机空间跳过；更糟的是会先把已裁文件 gio copy 覆盖进备份，
    # 冲掉 417 帧原始 pristine。本闸只放行"无备份=从未裁过"的 ep。
    bak = BACKUP_ROOT / (h5.relative_to(GVFS).as_posix().replace("/", "_") + ".bak")
    if bak.exists():
        print(f"[skip] {ep}: 已有备份({bak.name})→视为已裁，跳过（重裁请先单独处理备份）")
        return "skip"

    with h5py.File(h5, "r") as f:
        cam_ts = f["camera/timestamp_ns"][()].astype(np.int64)
        joint_ts = f["timestamp_ns"][()].astype(np.int64)
        n_cam = len(cam_ts)
        n_joint = len(joint_ts)

        # 真实 hand_status→关节帧映射：优先用 hand_status/index 的真值，
        # 绝不猜测组织方式（块式 [0,0,1,1] 还是拆分式 [0..248,0..248]）。
        hs_index = None
        if "hand_status/index" in f:
            try:
                hs_index = f["hand_status/index"][()]
            except Exception:
                hs_index = None
        # 诊断 hand_status/index 真实结构（证据驱动，不猜配对方式）
        if hs_index is not None and n_joint:
            uniq = np.unique(hs_index).tolist()
            if (hs_index.shape[0] == 2 * n_joint
                    and np.all(hs_index[::2] == hs_index[0])
                    and np.all(hs_index[1::2] == hs_index[1])
                    and hs_index[0] != hs_index[1]):
                org = "块式[2j,2j+1]"
            elif (hs_index.shape[0] == 2 * n_joint
                  and np.array_equal(hs_index[:n_joint],
                                     np.full(n_joint, hs_index[0]))
                  and np.array_equal(hs_index[n_joint:],
                                     np.full(n_joint, hs_index[-1]))):
                org = "拆分式[0..n,n..2n]"
            else:
                org = "其它(按手编号分组抽取)"
            print(f"[diag] hand_status/index: 唯一手={uniq} 组织={org} "
                  f"样本轴={hs_index.shape[0]}")

        # 诊断：相机帧元素类型（bytes / ndarray），帮确认写回格式
        try:
            e0 = f["camera/left_picture"][0]
            print(f"[diag] cam elem0 type={type(e0).__name__} "
                  f"shape={getattr(e0, 'shape', None)} dtype={getattr(e0, 'dtype', None)}")
        except Exception:
            pass

        # 1) 校验 ranges 是相机空间
        if any(e > n_cam or s < 1 for (s, e) in segs):
            print(f"[skip] {ep}: range 端点超出 camera 帧数({n_cam})，疑似非相机空间，跳过"); return "skip"

        # 2) 掩码
        cam_mask = np.zeros(n_cam, dtype=bool)
        joint_mask = np.zeros(n_joint, dtype=bool)
        warn = []
        for (s, e) in segs:
            a = max(0, s - 1)
            b = min(n_cam - 1, e - 1)
            cam_mask[a:b + 1] = True
            t0, t1 = cam_ts[a], cam_ts[b]
            dur = (t1 - t0) / 1e9
            expected = (b - a + 1) / 30.0
            if dur > expected * 3 and not force:
                warn.append(f"段[{s},{e}]窗口{dur:.1f}s≫预期{expected:.1f}s(疑似污染)")
            joint_mask |= (joint_ts >= t0) & (joint_ts <= t1)

        cam_kept = int(cam_mask.sum())
        joint_kept = int(joint_mask.sum())
        frac = cam_kept / n_cam if n_cam else 0
        if frac >= 0.999:
            print(f"[skip] {ep}: 保留比例={frac:.3f}≥1，无需 trim"); return "skip"
        if warn and not force:
            print(f"[skip] {ep}: {warn}（--force 可强过）"); return "skip"

        print(f"[plan] {ep}: cam {n_cam}→{cam_kept} ({frac:.2%}) | "
              f"joint {n_joint}→{joint_kept} | 源={h5}")

        if not apply:
            print(f"       （dry-run，未写盘。加 --apply 执行）"); return "dry"

        # 3) 读需保留数据（首维==n_cam 按 cam_mask；==n_joint 按 joint_mask；其余复制）
        kept = {}

        def collect(group, prefix=""):
            for name in group:
                obj = group[name]
                full = f"{prefix}{name}"
                if isinstance(obj, h5py.Dataset):
                    arr = obj[()]
                    if full.startswith("camera/"):
                        # 相机空间数据全部挂在 camera/ 组下，按相机时间戳窗口裁。
                        # ⚠️ 必须按【组路径】判定而非 shape 相等：当 n_cam==n_joint 时
                        # 顶层 joint 数据集(shape[0]==n_cam)会先命中 n_cam 分支被误用
                        # cam_mask，与 joint_mask 差 1 帧 → 校验 ABORT 且原文件未动。
                        kept[full] = (arr[cam_mask], obj.dtype)
                    elif arr.ndim >= 1 and arr.shape[0] == n_joint:
                        kept[full] = (arr[joint_mask], obj.dtype)
                    elif arr.ndim >= 1 and arr.shape[0] == n_cam:
                        # 非 camera/ 但长度恰为 n_cam（罕见，如 n_cam==n_joint 时
                        # 顶层数据集）。与相机窗口对齐裁。
                        kept[full] = (arr[cam_mask], obj.dtype)
                    elif (arr.ndim >= 1 and arr.shape[0] > n_joint
                          and n_joint and arr.shape[0] % n_joint == 0):
                        # 首维是关节数的整数倍（如 hand_status 498=2×249）。
                        # 真实映射来自 hand_status/index：它是【手编号】交替
                        # [0,1,0,1]，不是帧号。按手分组、每组 n_joint 样本，
                        # 保留被裁关节帧在各组里的对应样本——块式/拆分都正确。
                        # 无 index 或分组异常才回退 ratio 块抽取。
                        kept_j = np.where(joint_mask)[0]
                        idx = _hs_index_extract(arr.shape[0], n_joint,
                                                kept_j, hs_index)
                        if idx is None:
                            ratio = arr.shape[0] // n_joint
                            if kept_j.size:
                                idx = np.concatenate(
                                    [np.arange(ratio * j, ratio * (j + 1))
                                     for j in kept_j])
                            else:
                                idx = np.array([], dtype=np.int64)
                        kept[full] = (arr[idx], obj.dtype)
                    else:
                        kept[full] = (arr, obj.dtype)
                elif isinstance(obj, h5py.Group):
                    collect(obj, full + "/")

        collect(f)

        # 8) 裁剪后 flag 末帧归一为 2（上司决定 2026-09-20：原 2/3 一律写成 2，保留"回合结束"信号）：
        #    原文件 flag[-1] 为录制结束标记(2 或 3)，裁剪后新末帧是段中帧(flag=1)，
        #    下游会丢失"回合结束"信号。此处把新末帧 flag 统一设为 2（2/3 归一）。
        try:
            orig_flag_last = int(f["flag"][-1])
        except Exception:
            orig_flag_last = None
        if orig_flag_last in (2, 3):
            for full, (arr, dt) in list(kept.items()):
                if full.split("/")[-1] == "flag" and getattr(arr, "ndim", 0) >= 1 and arr.shape[0] > 0:
                    arr = np.asarray(arr)
                    arr[-1] = 2
                    kept[full] = (arr, dt)

        # 4) 写临时文件（⚠️必须写到【本地文件系统】，不能写 gvfs SMB 挂载！
        #    HDF5 建文件时要就地 extend/sync 写，gvfs FUSE 层返回 ENOTSUP(95)
        #    'Operation not supported' → 写失败并级联段错误。本地写完好、校验好，
        #    再用 gio copy 把成品拷回 gvfs 覆盖原文件。）
        # 2026-10-10 修复：LOCAL_TMP 必须落在【真本地盘】，不能是脚本目录(HERE)。
        # 本机 ~/robot_qc → lzh/quality_control 实际在 gvfs/SMB 挂载上，HERE 也因此落在 gvfs；
        # 若 LOCAL_TMP 落 HERE，h5py 写出的是 gvfs 文件，gio copy 再读它就“设备忙”(EBUSY)。
        # 改落 tempfile.gettempdir()(=/tmp，真本地)，gio copy 从真本地读 → SMB 写，绕开 gvfs 源读死锁。
        # 2026-10-12 并行：每 worker 私有子目录，避免多进程写坏同一路径
        LOCAL_TMP = (Path(tempfile.gettempdir()) / "trim_tmp"
                     / ("w%s" % _WORKER_ID) / (ep + ".trim.tmp.hdf5"))
        LOCAL_TMP.parent.mkdir(parents=True, exist_ok=True)
        if LOCAL_TMP.exists():
            LOCAL_TMP.unlink()
        vlen_bytes = h5py.special_dtype(vlen=np.uint8)
        print(f"[w] 写本地临时文件 {LOCAL_TMP} ({len(kept)} 个数据集) ...", flush=True)
        with h5py.File(LOCAL_TMP, "w") as g:
            for full, (arr, dt) in kept.items():
                if dt == object:
                    # object 数据集有两种，必须先看元素类型再决定写法：
                    # ① 相机帧 = uint8 ndarray 元素 → vlen uint8 逐帧赋值；
                    # ② 字符串字段(device_name/operator_name/type/hand_status 等)
                    #   = bytes/str 元素 → vlen 字符串逐帧赋值。
                    # 绝不能把字符串当 uint8 转(np.asarray(b'AF3A-5',uint8)→ValueError)。
                    # 两类都用逐帧赋值绕开 h5py 批量 object 数组写回的段错误。
                    n = int(arr.shape[0])
                    if n == 0:
                        g.create_dataset(full, (0,))
                        continue
                    sample = arr[0]
                    if isinstance(sample, np.ndarray) and sample.dtype == np.uint8:
                        ds = g.create_dataset(full, (n,), dtype=vlen_bytes)
                        for i in range(n):
                            ds[i] = np.asarray(arr[i], dtype=np.uint8)
                    elif isinstance(sample, (bytes, bytearray)):
                        ds = g.create_dataset(full, (n,), dtype=h5py.special_dtype(vlen=bytes))
                        for i in range(n):
                            ds[i] = bytes(arr[i])
                    elif isinstance(sample, str):
                        ds = g.create_dataset(full, (n,), dtype=h5py.special_dtype(vlen=str))
                        for i in range(n):
                            ds[i] = str(arr[i])
                    else:
                        # 其它 object 类型：兜底 bulk 写
                        g.create_dataset(full, data=arr)
                else:
                    g.create_dataset(full, data=arr)
        print(f"[w] 本地临时文件写好", flush=True)

        # 5) 校验临时文件（轻量：能打开 + 帧数一致 + 首末相机帧非空，
        #    不调 cv2/PIL，避免图像解码器本身段错误；shape 校验已够保安全闸）
        import build_episodes  # 延迟导入仅取 _decode_frame 名称，不强制解码
        with h5py.File(LOCAL_TMP, "r") as g:
            cok = g["camera/left_picture"].shape[0] == cam_kept
            jok = g["joint_data"].shape[0] == joint_kept
            cam = g["camera/left_picture"]

            def frame_ok(ds, idx):
                el = ds[idx]
                if isinstance(el, np.ndarray):
                    b = el.tobytes()
                elif isinstance(el, (bytes, bytearray)):
                    b = bytes(el)
                else:
                    return False
                return len(b) > 0

            dec = frame_ok(cam, 0) and frame_ok(cam, cam_kept - 1)
            # hand_status 是关节数整数倍(本数据 2×)，抽取后条数须与预期一致
            hok = True
            hs_full = "hand_status/finger_angle"
            if hs_full in kept:
                hok = g[hs_full].shape[0] == kept[hs_full][0].shape[0]

        if not (cok and jok and dec and hok):
            print(f"[ABORT] {ep}: 临时文件校验失败 cam_ok={cok} joint_ok={jok} "
                  f"frame_ok={dec} hand_ok={hok}，原文件未动")
            LOCAL_TMP.unlink(missing_ok=True)
            return "abort"
        print(f"[v] 临时文件校验通过 cam_ok={cok} joint_ok={jok} frame_ok={dec} "
              f"hand_ok={hok}", flush=True)

        f.close()   # ← 2026-10-12 修复 EBUSY
        # 6) 备份原文件(gvfs) + 用本地临时文件覆盖(gvfs)
        BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
        bak = BACKUP_ROOT / (h5.relative_to(GVFS).as_posix().replace("/", "_") + ".bak")
        try:
            gvfs_copy(h5, bak)            # 原文件 → 备份(gvfs)
            gvfs_copy(LOCAL_TMP, h5)      # 裁好的本地文件 → 覆盖原(gvfs)
        except RuntimeError as e:
            print(f"[ABORT] {ep}: gvfs 写入持续 busy，未覆盖原文件（{e}）。"
                  f"本地成品保留: {LOCAL_TMP}；请避开 8000 站并发读高峰后重试本 ep。"
                  f"注意：若备份(.bak)已建成，重跑会被安全闸跳过，需先手动处理该备份")
            return "abort"
        print(f"[done] {ep}: 已覆盖原 HDF5(本地→gvfs)，备份→ {bak}")
        # ⚠️ LOCAL_TMP 不在 step 6 删除——step 7 改从本地镜像 build_one 仍需它，
        # 删早了会 FileNotFoundError 致 mp4 重建整个失败（HDF5 已裁但视频没重建）。

        # 6.5) 覆盖后强制 gvfs 后端重新取元数据（保留，无害）
        try:
            subprocess.run(["gio", "cat", str(h5)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=60)
        except Exception:
            pass
        time.sleep(0.5)

        # 7) 重建 mp4 + 关节 txt
        #    ⚠️ 关键修复（2026-09-29）：build_one 改从【本地临时文件】读，彻底绕开 gvfs/FUSE
        #    读缓存——刚 gio copy 覆盖的源其大块相机数据在 FUSE 读缓存里常是陈旧页，
        #    build_one 直读 gvfs 会全帧解码失败(left=0)甚至读到错数据（本次 ep 实锤）。
        #    本地 tmp 是本次裁好且校验过的文件，读它 100% 新鲜；输出的 JointStatus/时间戳
        #    txt/mp4 由本进程直写 gvfs，平台后续读取即新内容。
        if not no_mp4:
            rel = h5.relative_to(src_root)            # doc/hdf5/ep.hdf5（不含源根）
            _local_root = Path(tempfile.gettempdir()) / "trim_ep_local"
            _local_full = _local_root / rel
            _local_full.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(LOCAL_TMP, _local_full)    # 本地裁好文件(已校验) → 本地镜像
            last_err = None
            buf = io.StringIO()
            for _attempt in range(3):
                try:
                    with contextlib.redirect_stderr(buf):
                        r = build_episodes.build_one(str(rel), force=True, root_path=_local_root)
                    print(f"[mp4] {ep}: build_one(本地源) 返回 {r}（上方 left/right 为解码帧数）")
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    print(f"[warn] {ep}: build_one(本地源) 失败(尝试{_attempt + 1}/3): {e}")
                    try:
                        shutil.copyfile(LOCAL_TMP, _local_full)  # 重试前重建镜像
                    except Exception:
                        pass
                    time.sleep(1.5 * (_attempt + 1))
            if last_err is not None:
                print(f"[warn] {ep}: mp4 三次重试均失败（HDF5 已裁，mp4 需手动 rebuild_mp4.py）")
            else:
                # build_one 仅在解码失败时【写】no_recording.txt，从不删陈旧残留；
                # 若本次解码成功(left/right>0)，清掉旧 run 留下的毒标记。
                m = re.search(r"left=(\d+)\s+right=(\d+)", buf.getvalue())
                nl = int(m.group(1)) if m else 0
                nr = int(m.group(2)) if m else 0
                if nl > 0 or nr > 0:
                    ep_dir = build_episodes.EPISODES_ROOT / Path(rel).parent / Path(rel).stem
                    nrf = ep_dir / "no_recording.txt"
                    if nrf.exists():
                        nrf.unlink()
                        print(f"[ok] {ep}: 解码成功(left={nl} right={nr})，已清陈旧 no_recording.txt")
            try:
                shutil.rmtree(_local_root, ignore_errors=True)
            except Exception:
                pass
        # step 7 结束后才删本地临时文件（mp4 重建已用完 LOCAL_TMP）
        LOCAL_TMP.unlink(missing_ok=True)
        return "ok"


def _list_doc_keyframes(doc):
    """列出 KF/<doc>/ 下所有 <ep>.json → [(ep, dict), ...]（gvfs 路径，需 gvfs 健康）。"""
    d = KF / doc
    out = []
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        try:
            dd = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append((f.stem, dd))
    return out


def _unblock_stale(doc, apply):
    """解锁被等大小伪 .bak 挡住的 ep（安全、可逆：仅改名 .bak→.bak.isolated）。

    判据（证据驱动，不猜）：
      - .bak 大小 == 当前源 HDF5 大小 → 只是未裁态副本（伪/残留）→ 改名 .bak.isolated
        让出安全闸，随后正式跑会重建真备份+真裁。可逆（改名可还原）。
      - .bak 大小 != 源大小（通常更大=藏着未裁 pristine 原）→ 保留，ep 仍视为已裁跳过。
    默认 dry-run 打印判据，--apply 才改名。需 gvfs 健康（FUSE stat/rename 可用）。"""
    # 先构建一次源索引（O(1) 查表），避免对每个 KF 条目递归 glob gvfs
    # （85 条目×4根×3 重试 → 看似卡死）。与 main 的 --doc 分支同法。
    _build_index(doc)
    kfs = _list_doc_keyframes(doc)
    print(f"[unblock] doc={doc} 检查 {len(kfs)} 个 Keyframes 条目的 .bak 状态")
    n_iso = n_keep = 0
    for ep, _d in kfs:
        src_root, h5 = find_hdf5(ep)
        if not h5:
            continue
        bak = BACKUP_ROOT / (h5.relative_to(GVFS).as_posix().replace("/", "_") + ".bak")
        if not bak.exists():
            continue
        bak_sz = bak.stat().st_size
        try:
            src_sz = h5.stat().st_size
        except OSError:
            src_sz = None
        if src_sz is not None and bak_sz == src_sz:
            new = BACKUP_ROOT / (bak.name + ".isolated")
            if apply:
                subprocess.run(["gio", "move", str(bak), str(new)],
                               capture_output=True, text=True)
                print(f"[isolated] {ep}: bak_sz==src_sz={bak_sz} → .bak→.bak.isolated")
            else:
                print(f"[would-isolated] {ep}: bak_sz==src_sz={bak_sz} → 将改名 .bak→.bak.isolated")
            n_iso += 1
        else:
            print(f"[keep] {ep}: bak_sz={bak_sz} src_sz={src_sz}（不等，保留，视为已裁跳过）")
            n_keep += 1
    print(f"[unblock 汇总] 待隔离={n_iso} 保留={n_keep} "
          f"（{'已执行改名' if apply else 'dry-run，加 --apply 才改名'}）")


# ── 2026-10-12 并行裁剪（--workers） ────────────────────────────────
# 用 multiprocessing 而非 threading：h5py/HDF5 底层库非线程安全（文件级锁 +
# 库级全局状态），多线程同开 HDF5 会崩；且本脚本重活是 h5py 调用（主动释放
# GIL），线程池未必比进程池快。进程间完全隔离。


# 注：不再用 mp.Pool 的 initializer 设置 _WORKER_ID —— 它对所有 worker 传同一个值，
# 无法按进程递增。改由 _worker_trim 按任务 wid 设置（见下）。

def _worker_trim(task):
    """worker 端：裁一个 ep。

    绝不直接向 stdout 打印（多进程会交错，破坏日志可 grep 性）——全部收进缓冲区，
    原样带回主进程，由其按完成顺序整块输出并加 [wN] 前缀。

    返回 (wid, ep, res, text)。任何异常都转 res="failed"，绝不连坐整批。
    """
    wid, ep, apply_, force, no_mp4 = task
    # 2026-10-12 fix: 任务驱动设置 _WORKER_ID（池的 initializer 只能给所有 worker
    # 同一个值，无法按进程递增；worker 长驻且连收多个任务，故每次任务都重设）。
    global _WORKER_ID
    _WORKER_ID = str(wid)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            res = trim_one(ep, apply_, force, no_mp4)
    except Exception as e:
        res = "failed"
        buf.write("[FAILED] %s: %s: %s（worker w%s 捕获，继续下个 ep）\n"
                  % (ep, type(e).__name__, e, wid))
    return wid, ep, res, buf.getvalue()


def _run_parallel(targets, apply_, force, no_mp4, workers):
    """主进程调度：进程池并行裁剪，实时汇总进度。

    ⚠️ maxtasksperchild=8：h5py/cv2 长跑会累积句柄与内存，偶发段错误
       （faulthandler 已开）。定期回收 worker，避免 OOM / 句柄耗尽。
    """
    workers = max(2, min(int(workers), 8))       # 硬上限 8，防把 SMB 打死
    tasks = [(i % workers, ep, apply_, force, no_mp4) for i, ep in enumerate(targets)]
    total = len(tasks)
    print(f"[并行] 启动 {workers} 个 worker 进程，共 {total} 个 ep", flush=True)
    print("[并行] 提示：SMB 并发过高会触发 gvfs busy；若 ABORT 增多请调低 --workers",
          flush=True)

    t0 = time.time()
    n_ok = n_skip = n_fail = 0
    done = 0
    # imap_unordered：谁先裁完先输出，进度实时可见（ep 之间相互独立，顺序无所谓）
    with mp.Pool(processes=workers, maxtasksperchild=8) as pool:
        for wid, ep, res, text in pool.imap_unordered(_worker_trim, tasks, chunksize=1):
            done += 1
            for ln in text.rstrip("\n").split("\n"):
                if ln.strip():
                    print("[w%s] %s" % (wid, ln), flush=True)
            if res == "skip":
                n_skip += 1
            elif res in ("ok", "dry"):
                n_ok += 1
            elif res in ("abort", "failed"):
                n_fail += 1
            if done % 10 == 0 or done == total:
                el = time.time() - t0
                rate = done / el if el > 0 else 0
                eta = (total - done) / rate if rate > 0 else 0
                print("[并行进度] %d/%d | 处理=%d 跳过=%d 失败=%d | %.2f ep/s | "
                      "已用 %.1f 分 | ETA %.1f 分"
                      % (done, total, n_ok, n_skip, n_fail, rate,
                         el / 60, eta / 60), flush=True)

    print(f"[汇总] 目标={total} 处理={n_ok} 跳过={n_skip} 失败={n_fail} "
          f"（{workers} 进程并行，用时 {(time.time() - t0) / 60:.1f} 分）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", help="单个 episode_id")
    ap.add_argument("--doc", help="限定文档 doc_id")
    ap.add_argument("--all", action="store_true", help="处理所有 Keyframes 中 frac<1 的 ep")
    ap.add_argument("--apply", action="store_true", help="默认 dry-run")
    ap.add_argument("--force", action="store_true", help="忽略窗口时长异常")
    ap.add_argument("--no-mp4", action="store_true", help="不重建 mp4")
    ap.add_argument("--workers", type=int, default=1,
                    help="并行裁剪进程数（默认1=串行；>1 用进程池，建议<=4，"
                         "过高会加剧 gvfs busy）")
    ap.add_argument("--unblock-stale", action="store_true",
                    help="解锁被等大小伪 .bak 挡住的 ep：.bak 大小==源大小→改名 .bak.isolated 让出安全闸")
    args = ap.parse_args()

    if args.unblock_stale:
        if not args.doc:
            print("--unblock-stale 需配合 --doc <doc_id>")
            return
        _unblock_stale(args.doc, args.apply)
        return

    if args.ep:
        trim_one(args.ep, args.apply, args.force, args.no_mp4)
        return

    # --doc / --all 时构建一次 ep->h5 索引（O(1) 查表，避免每 ep 递归 glob gvfs 数小时）
    if args.doc:
        n = _build_index(args.doc)
        print(f"[index] 已为 doc={args.doc} 构建源索引，ep 数={len(n)}")
    elif args.all:
        n = _build_index(None)
        print(f"[index] 已构建全平台源索引，ep 数={len(n)}")

    targets = []
    for ff in KF.rglob("*.json"):
        try:
            d = json.loads(ff.read_text(encoding="utf-8"))
        except Exception:
            continue
        ep = d.get("episode_id")
        segs = segments(d)
        if not ep or not segs:
            continue
        if args.doc and d.get("doc_id") != args.doc:
            continue
        tf = d.get("total_frames") or 0
        kept = sum(max(0, e - s + 1) for (s, e) in segs)
        if tf and kept / tf >= 0.999:
            continue
        targets.append(ep)

    print(f"批量目标数={len(targets)}")

    # 2026-10-12 并行：--workers > 1 走进程池；=1（默认）走下方原串行循环
    if args.workers > 1:
        _run_parallel(targets, args.apply, args.force, args.no_mp4, args.workers)
        return

    n_ok = n_skip = n_fail = 0
    for ep in targets:
        try:
            res = trim_one(ep, args.apply, args.force, args.no_mp4)
            if res == "skip":
                n_skip += 1
            elif res in ("ok", "dry"):
                n_ok += 1
            elif res == "abort":
                n_fail += 1
        except Exception as e:
            # 单 ep 任何未捕获异常（gvfs I/O 抖断等）只跳过、不连坐整批
            print(f"[FAILED] {ep}: {type(e).__name__}: {e}（跳过，继续下个 ep）")
            n_fail += 1
            continue
    print(f"[汇总] 目标={len(targets)} 处理={n_ok} 跳过={n_skip} 失败={n_fail}")


if __name__ == "__main__":
    main()
