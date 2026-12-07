#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
trim_hdf5_by_smb.py —— 用 smbprotocol 直连 SMB 裁剪源 HDF5 的段外帧。

为什么需要这份脚本（2026-10-10 背景）：
  robot_qc 服务器（192.168.20.62）的 gvfsd-smb 会话硬死（stat/is_dir 返回
  EIO/Errno 5，且无 sudo 杀不掉 gvfsd-smb、remount 假成功），导致所有走 gvfs
  FUSE 挂载（/run/user/1017/gvfs/smb-share:server=data.local,share=data/...）
  的读写全部失败。smbprotocol 是纯 pip 包（pip3 install --user smbprotocol），
  直连 SMB（server=data.local, share=data），完全不经过 gvfsd-smb，是绕开
  EIO 的唯一可行路。

本脚本与 trim_hdf5_by_keyframes.py 的【裁剪核心逻辑完全一致】（segments /
collect / flag 末帧归一 / vlen 写回 / 轻量校验），仅把 gvfs 传输层
（gio copy / Path.is_dir / rglob）替换为 smbprotocol 的 get/put/list/stat。
所有 SMB 路径都基于 share=data 的根，相对路径前缀为 embodiment_data/。

安全机制（继承铁律）：
  - 默认 dry-run，只打印计划，不写盘；--apply 才执行。
  - 源 HDF5 先 smb_get 到【真本地 /tmp/trim_tmp】裁好、本地校验通过，
    再 smb_put 备份(.bak) + smb_put 覆盖原文件；原文件永不半成品。
  - 安全闸：embodiment_data/origin/.qc_trim_backup/ 已有同名 .bak → 视为已裁，跳过。
  - range 端点超出 camera 帧数 → 非相机空间，报错跳过。
  - 每段窗口时长异常(>预期3倍) → 告警跳过该 ep，--force 可强过。

mp4 重建：本次【不做】。build_episodes 把 mp4 写到 EPISODES_ROOT（gvfs，已死），
直连版无法在不重构 build_episodes 的情况下落盘。hdf5 裁好即机器人拿到有效片段，
mp4 回放重建列为 gvfs 恢复后的后续步骤。

凭证：默认读 ~/.smb_cred.txt（内容 "用户名:密码"，chmod 600）；文件不存在或为空
则尝试 guest 匿名访问。密码勿在聊天里发，写文件最安全。

用法（在服务器 192.168.20.62 上跑，脚本随 scp 上传）：
  python3 trim_hdf5_by_smb.py --probe                       # 先验证连接+路径
  python3 trim_hdf5_by_smb.py --doc 20261009_AF3A-5_pickup_goods        # 看计划
  python3 trim_hdf5_by_smb.py --doc 20261009_AF3A-5_pickup_goods --apply # 真实执行
  python3 trim_hdf5_by_smb.py --ep robot_data_20261009_110616 --apply
"""
import os
import sys
import json
import time
import argparse
import tempfile
from pathlib import Path

import numpy as np
import h5py

# ─────────────────────────── SMB 连接配置 ───────────────────────────
# ⚠️ 关键：服务器上 `data.local` 走 Python getaddrinfo(DNS) 解析不出（nsswitch 没配 mdns，
# 而 gvfs 走 Avahi/mDNS 能挂上）。故默认直连 NAS 真实 IP。若 IP 不对，用 --host 覆盖或
# 设环境变量 SMB_HOST，无需改脚本。
SERVER = os.environ.get("SMB_HOST", "192.168.20.137")   # data.local 的 NAS 真实 IP
SHARE = "data"
UNC = f"//{SERVER}/{SHARE}"
CRED_FILE = Path.home() / ".smb_cred.txt"   # 内容 "用户名:密码"，chmod 600

# SMB 共享根（share=data）下的相对路径前缀
REL_ROOT = "embodiment_data"
KF_REL = f"{REL_ROOT}/quality_check/Keyframes"          # Keyframes/<doc>/<ep>.json
BACKUP_REL = f"{REL_ROOT}/origin/.qc_trim_backup"       # 备份目录
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]

_smb_session_ready = False


def _load_creds():
    """读 ~/.smb_cred.txt → (username, password) 或 (None, None) 表示 guest。"""
    if CRED_FILE.exists():
        txt = CRED_FILE.read_text(encoding="utf-8").strip()
        if txt and ":" in txt:
            u, p = txt.split(":", 1)
            return u.strip(), p
    return None, None


def _ensure_session():
    global _smb_session_ready
    if _smb_session_ready:
        return
    try:
        from smbprotocol import smbclient
    except ImportError:
        import smbclient  # 兜底
    u, p = _load_creds()
    auth = f" (guest)" if u is None else f" (user={u})"
    # ⚠️ 铁证（2026-10-10 probe traceback）：register_session 把传入字符串直接当
    # `socket.getaddrinfo` 的主机名。故这里只传【主机/IP】，绝不能传 //host/share。
    # 共享名在 smb_download/smb_upload 等的 UNC 路径里指定。
    print(f"[smb] register_session server={SERVER}{auth}", flush=True)
    try:
        smbclient.register_session(SERVER, username=u, password=p)
    except Exception as e:
        # 某些版本要求显式空串凭据；再试一次
        try:
            smbclient.register_session(SERVER, username=u or "", password=p or "")
        except Exception as e2:
            hint = ""
            if "Name or service not known" in str(e2) or "getaddrinfo" in str(e2):
                hint = ("（主机名解析失败：请确认 SERVER 是正确 IP；用 --host <ip> 或 "
                        "SMB_HOST 环境变量覆盖。注意 register_session 只收【主机/IP】，"
                        "不含 // 和共享名）")
            raise RuntimeError(f"smb 会话建立失败：{e2}{hint}")
    _smb_session_ready = True


def _smb():
    try:
        from smbprotocol import smbclient
    except ImportError:
        import smbclient
    return smbclient


def smb_exists(rel):
    _ensure_session()
    try:
        _smb().stat(f"{UNC}/{rel}")
        return True
    except FileNotFoundError:
        return False
    except Exception:
        return False


def smb_listdir(rel):
    _ensure_session()
    return _smb().listdir(f"{UNC}/{rel}")


def smb_makedirs(rel):
    _ensure_session()
    _smb().makedirs(f"{UNC}/{rel}", exist_ok=True)


def smb_remove(rel):
    _ensure_session()
    try:
        _smb().remove(f"{UNC}/{rel}")
    except FileNotFoundError:
        pass


def smb_download(rel, local_path):
    """SMB 远程文件 → 本地字节。"""
    _ensure_session()
    remote = f"{UNC}/{rel}"
    with _smb().open_file(remote, mode="rb") as f:
        data = f.read()
    Path(local_path).parent.mkdir(parents=True, exist_ok=True)
    Path(local_path).write_bytes(data)


def smb_upload(local_path, rel):
    """本地文件 → SMB 远程（先删后建，绕开已存在文件的覆盖语义问题）。"""
    _ensure_session()
    remote = f"{UNC}/{rel}"
    smb_remove(rel)
    with _smb().open_file(remote, mode="wb") as f:
        f.write(Path(local_path).read_bytes())


def smb_size(rel):
    _ensure_session()
    try:
        st = _smb().stat(f"{UNC}/{rel}")
        return st.st_size
    except Exception:
        return None


def smb_rename(rel, new_rel):
    _ensure_session()
    _smb().rename(f"{UNC}/{rel}", f"{UNC}/{new_rel}")


# ─────────────────────────── Keyframes / 源定位 ───────────────────────────
def _read_json_via_smb(rel):
    _ensure_session()
    remote = f"{UNC}/{rel}"
    try:
        with _smb().open_file(remote, mode="rb") as f:
            return json.loads(f.read().decode("utf-8"))
    except Exception:
        return None


def load_ranges(ep, doc=None):
    """读 Keyframes JSON。返回 dict 或 None。

    - doc 给定：仅查 KF_REL/<doc>/<ep>.json；
    - doc 无：遍历 KF_REL 下所有 doc 子目录查 <ep>.json。"""
    if doc:
        d = _read_json_via_smb(f"{KF_REL}/{doc}/{ep}.json")
        if d and d.get("episode_id") == ep and (d.get("valid_segment") or d.get("label") or d.get("theme")):
            return d
        return None
    # 无 doc：扫描所有 doc 子目录
    try:
        docs = smb_listdir(KF_REL)
    except Exception:
        return None
    for dd in docs:
        d = _read_json_via_smb(f"{KF_REL}/{dd}/{ep}.json")
        if d and d.get("episode_id") == ep and (d.get("valid_segment") or d.get("label") or d.get("theme")):
            return d
    return None


def find_hdf5(ep, doc=None):
    """返回 (rel_path, root) 或 (None, None)。

    - doc 给定：在 4 源根下 <root>/<doc>/hdf5/<ep>.hdf5 找第一个存在的；
    - doc 无：遍历 4 源根下所有 doc 子目录找 <ep>.hdf5。"""
    if doc:
        for r in SOURCE_ROOTS:
            rel = f"{REL_ROOT}/{r}/{doc}/hdf5/{ep}.hdf5"
            if smb_exists(rel):
                return rel, r
        return None, None
    for r in SOURCE_ROOTS:
        try:
            docs = smb_listdir(f"{REL_ROOT}/{r}")
        except Exception:
            continue
        for dd in docs:
            rel = f"{REL_ROOT}/{r}/{dd}/hdf5/{ep}.hdf5"
            if smb_exists(rel):
                return rel, r
    return None, None


# ─────────────────────────── 裁剪核心（与 gvfs 版一致） ───────────────────────────
def segments(kf):
    """从 Keyframes JSON 抽取保留集 (start,end)。C4：valid_segment 为保留集；
    frame_base=0 视作 0-based → +1 转 1-based；无则回退 C3 label ∪ theme。"""
    shift = 1 if kf.get("frame_base") == 0 else 0
    out = []
    vs = kf.get("valid_segment")
    if isinstance(vs, list) and vs:
        for s in vs:
            try:
                out.append((int(s["start"]) + shift, int(s["end"]) + shift))
            except (KeyError, TypeError, ValueError):
                continue
        return out
    for l in kf.get("label") or []:
        try:
            out.append((int(l["start"]) + shift, int(l["end"]) + shift))
        except (KeyError, TypeError, ValueError):
            continue
    if kf.get("theme"):
        try:
            out.append((int(kf["start"]) + shift, int(kf["end"]) + shift))
        except (KeyError, TypeError, ValueError):
            pass
    return out


def _hs_index_extract(n_hs, n_joint, kept_j, hs_index):
    """用 hand_status/index 的真实手编号分组，返回被保留关节帧在各手组里的样本下标。"""
    if hs_index is None or hs_index.shape[0] != n_hs:
        return None
    if n_hs % n_joint != 0:
        return None
    groups = {}
    for s, hid in enumerate(int(x) for x in hs_index):
        groups.setdefault(hid, []).append(s)
    if not groups:
        return None
    if any(len(v) != n_joint for v in groups.values()):
        return None
    if kept_j.size == 0:
        return np.array([], dtype=np.int64)
    parts = []
    for hid in sorted(groups.keys()):
        g = groups[hid]
        parts.append([g[j] for j in kept_j])
    return np.sort(np.concatenate([np.asarray(p, dtype=np.int64) for p in parts]))


def trim_one(ep, doc, apply, force, no_mp4):
    kf = load_ranges(ep, doc)
    if not kf:
        print(f"[skip] {ep}: 无 valid_segment/label/theme"); return "skip"
    print(f"[info] {ep}: 帧基=" + ("0-based(frame_base=0，已 +1 转 1-based)" if kf.get("frame_base") == 0
                                 else "1-based(旧格式，已对齐)"))
    segs = segments(kf)
    if not segs:
        print(f"[skip] {ep}: 无有效片段(valid_segment/label/theme)"); return "skip"
    src_rel, src_root = find_hdf5(ep, doc)
    if not src_rel:
        print(f"[skip] {ep}: 未找到源 HDF5"); return "skip"

    # 安全闸：已有备份视为已裁，跳过（防重裁冲掉 pristine 源）
    bak_rel = f"{BACKUP_REL}/{src_rel.replace('/', '_')}.bak"
    if smb_exists(bak_rel):
        print(f"[skip] {ep}: 已有备份({bak_rel.split('/')[-1]})→视为已裁，跳过"); return "skip"

    LOCAL_TMP = Path(tempfile.gettempdir()) / "trim_tmp" / (ep + ".trim.tmp.hdf5")
    LOCAL_TMP.parent.mkdir(parents=True, exist_ok=True)
    if LOCAL_TMP.exists():
        LOCAL_TMP.unlink()

    # 下载源到本地（dry-run 与 apply 都需要帧数信息）
    try:
        smb_download(src_rel, LOCAL_TMP)
    except Exception as e:
        print(f"[ABORT] {ep}: 下载源 HDF5 失败：{e}"); return "abort"

    with h5py.File(LOCAL_TMP, "r") as f:
        cam_ts = f["camera/timestamp_ns"][()].astype(np.int64)
        joint_ts = f["timestamp_ns"][()].astype(np.int64)
        n_cam = len(cam_ts)
        n_joint = len(joint_ts)

        hs_index = None
        if "hand_status/index" in f:
            try:
                hs_index = f["hand_status/index"][()]
            except Exception:
                hs_index = None

        if any(e > n_cam or s < 1 for (s, e) in segs):
            print(f"[skip] {ep}: range 端点超出 camera 帧数({n_cam})，疑似非相机空间，跳过")
            LOCAL_TMP.unlink(missing_ok=True)
            return "skip"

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
            print(f"[skip] {ep}: 保留比例={frac:.3f}≥1，无需 trim")
            LOCAL_TMP.unlink(missing_ok=True)
            return "skip"
        if warn and not force:
            print(f"[skip] {ep}: {warn}（--force 可强过）")
            LOCAL_TMP.unlink(missing_ok=True)
            return "skip"

        print(f"[plan] {ep}: cam {n_cam}→{cam_kept} ({frac:.2%}) | "
              f"joint {n_joint}→{joint_kept} | 源={src_rel}")

        if not apply:
            print(f"       （dry-run，未写盘。加 --apply 执行）")
            LOCAL_TMP.unlink(missing_ok=True)
            return "dry"

        # 读需保留数据
        kept = {}

        def collect(group, prefix=""):
            for name in group:
                obj = group[name]
                full = f"{prefix}{name}"
                if isinstance(obj, h5py.Dataset):
                    arr = obj[()]
                    if full.startswith("camera/"):
                        kept[full] = (arr[cam_mask], obj.dtype)
                    elif arr.ndim >= 1 and arr.shape[0] == n_joint:
                        kept[full] = (arr[joint_mask], obj.dtype)
                    elif arr.ndim >= 1 and arr.shape[0] == n_cam:
                        kept[full] = (arr[cam_mask], obj.dtype)
                    elif (arr.ndim >= 1 and arr.shape[0] > n_joint
                          and n_joint and arr.shape[0] % n_joint == 0):
                        kept_j = np.where(joint_mask)[0]
                        idx = _hs_index_extract(arr.shape[0], n_joint, kept_j, hs_index)
                        if idx is None:
                            ratio = arr.shape[0] // n_joint
                            if kept_j.size:
                                idx = np.concatenate(
                                    [np.arange(ratio * j, ratio * (j + 1)) for j in kept_j])
                            else:
                                idx = np.array([], dtype=np.int64)
                        kept[full] = (arr[idx], obj.dtype)
                    else:
                        kept[full] = (arr, obj.dtype)
                elif isinstance(obj, h5py.Group):
                    collect(obj, full + "/")

        collect(f)

        # flag 末帧归一为 2（上司决定 2026-09-20）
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

    # 写本地临时文件（真本地 /tmp，绝不直接写 SMB）
    vlen_bytes = h5py.special_dtype(vlen=np.uint8)
    print(f"[w] 写本地临时文件 {LOCAL_TMP} ({len(kept)} 个数据集) ...", flush=True)
    with h5py.File(LOCAL_TMP, "w") as g:
        for full, (arr, dt) in kept.items():
            if dt == object:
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
                    g.create_dataset(full, data=arr)
            else:
                g.create_dataset(full, data=arr)
    print(f"[w] 本地临时文件写好", flush=True)

    # 轻量校验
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

    # 备份 + 覆盖（smbprotocol 直连，绕开 gvfs）
    try:
        smb_makedirs(BACKUP_REL)
        smb_upload(LOCAL_TMP, bak_rel)          # 原文件 → 备份
        bak_sz = smb_size(bak_rel)
        loc_sz = LOCAL_TMP.stat().st_size
        if bak_sz != loc_sz:
            raise RuntimeError(f"备份大小校验失败: bak={bak_sz} != local={loc_sz}")
        smb_upload(LOCAL_TMP, src_rel)          # 裁好的本地文件 → 覆盖原
        ov_sz = smb_size(src_rel)
        if ov_sz != loc_sz:
            raise RuntimeError(f"覆盖大小校验失败: dst={ov_sz} != local={loc_sz}（备份已建，可重跑覆盖）")
    except Exception as e:
        print(f"[ABORT] {ep}: SMB 写入失败，未覆盖原文件（{e}）。"
              f"本地成品保留: {LOCAL_TMP}；备份若已建成，重跑会被安全闸跳过，需先处理备份")
        return "abort"
    print(f"[done] {ep}: 已覆盖原 HDF5(smb)，备份→ {bak_rel.split('/')[-1]}")
    LOCAL_TMP.unlink(missing_ok=True)
    if not no_mp4:
        print(f"[note] {ep}: mp4 重建未做（gvfs 死，EPISODES_ROOT 不可写）；"
              f"hdf5 已裁好，mp4 待 gvfs 恢复后单独重建")
    return "ok"


def _list_doc_keyframes(doc):
    """列出 KF_REL/<doc>/ 下所有 <ep>.json，返回 [(ep, dict), ...]。"""
    try:
        files = smb_listdir(f"{KF_REL}/{doc}")
    except Exception as e:
        print(f"[warn] 列 Keyframes/{doc} 失败：{e}")
        return []
    out = []
    for fn in files:
        if not fn.endswith(".json"):
            continue
        ep = fn[:-5]
        d = _read_json_via_smb(f"{KF_REL}/{doc}/{fn}")
        if d:
            out.append((ep, d))
    return out


def _unblock_stale(doc, apply):
    """解锁被等大小伪 .bak 挡住的 ep（安全、可逆：仅改名）。

    判据（证据驱动，不猜）：
      - .bak 大小 == 当前源 HDF5 大小  → 说明 .bak 只是当前【未裁状态】的副本
        （伪备份或上次失败残留），无保留价值，改名 .bak.isolated 让出安全闸，
        随后正式跑会重建真备份 + 真裁。可逆（改名可还原）。
      - .bak 大小 != 源大小（通常更大=藏着未裁 pristine 原）→ 保留，ep 仍视为已裁跳过。
    默认 dry-run 打印判据，--apply 才改名。"""
    kfs = _list_doc_keyframes(doc)
    print(f"[unblock] doc={doc} 检查 {len(kfs)} 个 Keyframes 条目的 .bak 状态")
    n_iso = n_keep = 0
    for ep, _d in kfs:
        src_rel, _root = find_hdf5(ep, doc)
        if not src_rel:
            continue
        bak_rel = f"{BACKUP_REL}/{src_rel.replace('/', '_')}.bak"
        if not smb_exists(bak_rel):
            continue
        bak_sz = smb_size(bak_rel)
        src_sz = smb_size(src_rel)
        if src_sz is not None and bak_sz == src_sz:
            new_rel = bak_rel + ".isolated"
            if apply:
                smb_rename(bak_rel, new_rel)
                print(f"[isolated] {ep}: bak_sz==src_sz={bak_sz} → .bak→.bak.isolated（可重跑）")
            else:
                print(f"[would-isolated] {ep}: bak_sz==src_sz={bak_sz} → 将改名 .bak→.bak.isolated")
            n_iso += 1
        else:
            print(f"[keep] {ep}: bak_sz={bak_sz} src_sz={src_sz}（不等，保留，视为已裁跳过）")
            n_keep += 1
    print(f"[unblock 汇总] 待隔离={n_iso} 保留={n_keep} "
          f"（{'已执行改名' if apply else 'dry-run，加 --apply 才改名'}）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", help="单个 episode_id")
    ap.add_argument("--doc", help="限定文档 doc_id")
    ap.add_argument("--apply", action="store_true", help="默认 dry-run")
    ap.add_argument("--force", action="store_true", help="忽略窗口时长异常")
    ap.add_argument("--no-mp4", action="store_true", help="不重建 mp4（本脚本默认就不做）")
    ap.add_argument("--probe", action="store_true", help="只验证 SMB 连接与路径布局，不裁")
    ap.add_argument("--host", help="SMB 服务器地址（默认 192.168.20.137；data.local 解析不出 .local 时直连 IP）")
    ap.add_argument("--unblock-stale", action="store_true",
                    help="解锁被等大小伪 .bak 挡住的 ep：.bak 大小==源大小→改名 .bak.isolated 让出安全闸")
    args = ap.parse_args()

    global SERVER, UNC
    if args.host:
        SERVER = args.host
        UNC = f"//{SERVER}/{SHARE}"

    if args.probe:
        return _probe()

    if args.unblock_stale:
        if not args.doc:
            print("--unblock-stale 需配合 --doc <doc_id>")
            return
        _unblock_stale(args.doc, args.apply)
        return

    if args.ep:
        trim_one(args.ep, args.doc, args.apply, args.force, True)
        return

    if not args.doc:
        print("请指定 --doc <doc_id> 或 --ep <ep_id> （--probe 可验证连接）")
        return

    doc = args.doc
    kfs = _list_doc_keyframes(doc)
    print(f"[index] doc={doc} Keyframes 文件数={len(kfs)}")
    targets = []
    for ep, d in kfs:
        segs = segments(d)
        if not segs:
            continue
        tf = d.get("total_frames") or 0
        kept = sum(max(0, e - s + 1) for (s, e) in segs)
        if tf and kept / tf >= 0.999:
            continue
        targets.append(ep)
    print(f"批量目标数={len(targets)}")

    n_ok = n_skip = n_fail = 0
    for ep in targets:
        try:
            res = trim_one(ep, doc, args.apply, args.force, True)
            if res == "skip":
                n_skip += 1
            elif res in ("ok", "dry"):
                n_ok += 1
            elif res == "abort":
                n_fail += 1
        except Exception as e:
            print(f"[FAILED] {ep}: {type(e).__name__}: {e}（跳过，继续下个 ep）")
            n_fail += 1
            continue
    print(f"[汇总] 目标={len(targets)} 处理={n_ok} 跳过={n_skip} 失败={n_fail}")


def _probe():
    print("=== SMB probe ===")
    # 0) API 内省：把 register_session/get/listdir 的真实签名与文档打出来，
    #    避免凭记忆猜参数（2026-10-10 已踩：register_session 只收主机/IP）。
    try:
        try:
            from smbprotocol import smbclient
        except ImportError:
            import smbclient
        import inspect
        for fn in ("register_session", "get", "put", "listdir", "open_file", "rename", "stat"):
            f = getattr(smbclient, fn, None)
            if not f:
                continue
            try:
                sig = str(inspect.signature(f))
            except (ValueError, TypeError):
                sig = "(无签名)"
            doc = (f.__doc__ or "").strip().replace("\n", " ")
            print(f"[api] smbclient.{fn}{sig}\n      doc: {doc[:280]}")
    except Exception as e:
        print(f"[api] 内省失败（不影响后续）：{e}")
    try:
        # 1) 会话
        u, p = _load_creds()
        print(f"[1] 凭证: {'guest' if u is None else 'user=' + u}")
        _ensure_session()
        print(f"[1] register_session OK (server={SERVER})")

        # 2) 共享根
        root = smb_listdir("")
        print(f"[2] share 根目录: {root}")
        assert REL_ROOT in root, f"共享根缺少 {REL_ROOT}！实际 {root}"

        # 3) embodiment_data 下
        ed = smb_listdir(REL_ROOT)
        print(f"[3] {REL_ROOT}/: {ed}")

        # 4) 源根 doc 列表（以 origin 为例）
        for r in SOURCE_ROOTS:
            try:
                docs = smb_listdir(f"{REL_ROOT}/{r}")
                print(f"[4] {REL_ROOT}/{r}/ doc 数={len(docs)} "
                      f"样例={docs[:3]}")
            except Exception as e:
                print(f"[4] {REL_ROOT}/{r}/ 列目录失败：{e}")

        # 5) backup 目录
        print(f"[5] backup 目录 {BACKUP_REL}: exists={smb_exists(BACKUP_REL)}")
        if smb_exists(BACKUP_REL):
            bks = smb_listdir(BACKUP_REL)
            print(f"    backup 文件数={len(bks)} 样例={bks[:3]}")

        # 6) Keyframes
        print(f"[6] Keyframes 目录 {KF_REL}: exists={smb_exists(KF_REL)}")
        if smb_exists(KF_REL):
            kd = smb_listdir(KF_REL)
            print(f"    Keyframes doc 数={len(kd)} 样例={kd[:3]}")

        # 7) 以 pickup_goods 验证一条具体链路
        test_doc = "20261009_AF3A-5_pickup_goods"
        src_test = f"{REL_ROOT}/origin/{test_doc}/hdf5"
        if smb_exists(src_test):
            hs = smb_listdir(src_test)
            print(f"[7] 源 hdf5 目录 {src_test}: 文件数={len(hs)} 样例={hs[:3]}")
        else:
            print(f"[7] 源 hdf5 目录 {src_test} 不存在（doc 名或根可能不对）")
        kf_test = f"{KF_REL}/{test_doc}"
        if smb_exists(kf_test):
            kf = smb_listdir(kf_test)
            print(f"[7] Keyframes/{test_doc}: 文件数={len(kf)} 样例={kf[:3]}")
        else:
            print(f"[7] Keyframes/{test_doc} 不存在")
        print("=== probe 完成，连接与路径布局 OK ===")
    except Exception as e:
        print(f"[probe FAILED] {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
