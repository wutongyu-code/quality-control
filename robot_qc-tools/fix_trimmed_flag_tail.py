#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fix_trimmed_flag_tail.py —— 一次性补齐：已裁 ep 的 flag 末帧归一为 2（上司决定：原 2/3 一律写成 2）。

背景（2026-09-20 大D 要求）：裁剪后新末帧的 flag 应保留原文件录制结束标记(2/3)，
但 trim 脚本的安全闸(bak.exists()→skip)使【已裁】ep 重跑 trim 不会修复，
其 flag 末帧停留在 1。本脚本读 .qc_trim_backup 备份的 flag[-1]，写回裁后文件末帧。

行为：
  - 只动 flag[-1] 一个标量，绝不碰任何帧数据；
  - 默认 --dry-run（只打印计划），--apply 才写盘；
  - 覆盖前先把当前裁后文件备份到 origin/.flagfix_backup/（可恢复）；
  - 写盘走【本地临时副本 → gio copy 覆盖 gvfs】（gvfs 直接 h5py 写会被 ENOTSUP 拒）；
  - 仅处理「有备份 且 备份末帧∈{2,3}（原结束标记）且 当前末帧≠2」的 ep，其余 skip。

用法：
  python3 fix_trimmed_flag_tail.py --doc 20260916_26AF3B060004_pazhou_1          # dry-run 看计划
  python3 fix_trimmed_flag_tail.py --doc 20260916_26AF3B060004_pazhou_1 --apply   # 真正写
  python3 fix_trimmed_flag_tail.py --ep robot_data_20260916_172231 --apply        # 单 ep
  python3 fix_trimmed_flag_tail.py --all --apply                                  # 全平台已裁 ep
"""
import os, sys, json, argparse, subprocess, time, shutil
from pathlib import Path

import numpy as np
import h5py

HERE = Path(__file__).resolve().parent
RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"
BACKUP_ROOT = GVFS / "origin" / ".qc_trim_backup"
FIXBACKUP_ROOT = GVFS / "origin" / ".flagfix_backup"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


_INDEX = None  # ep_id -> (src_root, h5_path)，--doc 时一次性构建


def _build_index(doc):
    """已知 doc 时，仅浅遍历 4 个源根下 <root>/<doc>/hdf5/*.hdf5 建一次索引。
    避免原 find_hdf5 每 ep 在 4 根各做一次递归 glob（gvfs 上 824 次网络遍历→数小时）。
    路径布局由备份命名规律反推确认：嵌套 <root>/<doc>/hdf5/<ep>.hdf5；
    ⚠️ 2026-10-20 补：还有【平铺】布局 <root>/<doc>/<ep>.hdf5（如
    20261019_pazhou_closedoor_darklight），只扫嵌套会建出空索引 → 整 doc 全跳过。"""
    global _INDEX
    _INDEX = {}
    for r in SOURCE_ROOTS:
        for d in (GVFS / r / doc / "hdf5", GVFS / r / doc):
            if not d.is_dir():
                continue
            try:
                for p in d.glob("*.hdf5"):
                    ep = p.stem
                    if ep not in _INDEX:
                        _INDEX[ep] = (GVFS / r, p)
            except OSError:
                continue
    return _INDEX


def find_hdf5(ep):
    if _INDEX is not None:
        return _INDEX.get(ep, (None, None))
    # 兜底（仅 --ep 且无 --doc 时）：递归 glob
    for r in SOURCE_ROOTS:
        try:
            hits = list((GVFS / r).glob(f"**/{ep}.hdf5"))
        except OSError:
            continue
        if hits:
            return (GVFS / r), hits[0]
    return None, None


def backup_path(h5):
    return BACKUP_ROOT / (h5.relative_to(GVFS).as_posix().replace("/", "_") + ".bak")


def _gio_size(p):
    """取文件大小：本地路径用 os.path.getsize；gvfs 路径用 gio info（FUSE 属性有缓存，ls 不可信）。"""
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
    """覆盖写被 SMB oplock 挡住时的绕法（2026-09-30 实证唯一可靠路线，与 trim 同源）。

    ① gio move <dst> → <dst><suffix>   （原名让位；同盘 rename 不触发 oplock）
    ② gio copy <src> → <dst>           （路径已空 → 不触发"覆盖已存在文件"的 busy）
    ③ gio info 校验 dst 大小 == src 大小；任一步失败 → 把让位文件改回原名（回滚）

    ⚠️ 为什么不用「copy 成 .qcnew 再 gio move 覆盖」：实测 gio move 到【已存在】的目标
       会 rc=1 "文件已存在"(G_IO_ERROR_EXISTS)（161114/162756/164717 三集全中）。
    ⚠️ 让位文件 <dst><suffix> 就是原稿；脚本不自动删（.flagfix_backup 里另有一份 .bak，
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
    """gvfs 安全拷贝：一律 gio copy（gvfs-aware，覆盖已有文件）。

    ⚠️ busy（设备或资源忙）是 gvfsd-smb 瞬时争用，属【可重试瞬态】，指数退避重试；
       持续 busy（8 次仍 busy）根因是【覆盖已存在文件】被 SMB oplock 挡住（与并发读无关，
       杀 worker/停 gunicorn 都无效）→ 改走【让位(.pretrim)+copy】绕法（见 _gio_move_overwrite）。
    ⚠️ 绝不因 busy 回退 shutil.copyfile——直写 FUSE 挂载点会命中陈旧读缓存，静默读到错数据。
    ⚠️ 覆盖后校验一律用 gio info，禁用 ls（FUSE 属性缓存会显示旧值）。"""
    for attempt in range(8):
        try:
            r = subprocess.run(["gio", "copy", str(src), str(dst)],
                               capture_output=True, text=True)
        except FileNotFoundError:
            print("[warn] 无 gio 命令，回退 shutil.copyfile（仅限 gio 缺失场景）")
            shutil.copyfile(src, dst)  # 只拷数据，跳过 chmod(gvfs 上 ENOTSUP)
            return
        if r.returncode == 0:
            return
        s = (r.stderr or "").lower()
        if ("busy" in s or "忙" in s) and attempt < 7:
            wait = 2.0 * (attempt + 1)
            print(f"[warn] gio copy busy(尝试{attempt + 1}/8)，{wait:.0f}s 后重试", flush=True)
            time.sleep(wait)
            continue
        if "busy" in s or "忙" in s:
            print("[warn] gio copy 持续 busy → 改用 让位(.pretrim)+copy 绕法", flush=True)
            _gio_move_overwrite(src, dst)
            return
        raise RuntimeError(
            f"gio copy 失败(rc={r.returncode}): {(r.stderr or '').strip()}；"
            f"为免陈旧缓存毒化产物，拒绝回退 shutil 直写 gvfs")


def find_flag_key(f):
    """返回数据集中 basename 为 flag 的键（顶层或任意组下）。"""
    key = None
    def _vis(name, obj):
        nonlocal key
        if key is None and isinstance(obj, h5py.Dataset) and name.split("/")[-1] == "flag":
            key = name
    f.visititems(_vis)
    return key


def read_tail(h5):
    try:
        with h5py.File(h5, "r") as f:
            fk = find_flag_key(f)
            if fk is None:
                return None
            return int(f[fk][-1])
    except Exception:
        return None


def fix_one(ep, apply):
    src_root, h5 = find_hdf5(ep)
    if not h5:
        print(f"[skip] {ep}: 未找到源 HDF5"); return "skip"
    bak = backup_path(h5)
    if not bak.exists():
        print(f"[skip] {ep}: 无备份(未裁过)，跳过"); return "skip"
    ct = read_tail(h5)
    bt = read_tail(bak)
    if bt is None:
        print(f"[skip] {ep}: 备份无 flag，跳过"); return "skip"
    if bt not in (2, 3):
        print(f"[skip] {ep}: 备份末帧 flag={bt} 非结束标记(2/3)，跳过"); return "skip"
    if ct == 2:
        print(f"[skip] {ep}: 当前末帧已=2，无需改"); return "skip"
    print(f"[plan] {ep}: 当前末帧 flag={ct} -> 改为 2（归一，原结束标记 {bt}）")
    if not apply:
        return "dry"

    # 1) 当前裁后文件 → 本地临时副本（gvfs→本地）
    LOCAL_TMP = HERE / (ep + ".flagfix.tmp.hdf5")
    if LOCAL_TMP.exists():
        LOCAL_TMP.unlink()
    gvfs_copy(h5, LOCAL_TMP)
    # 2) 本地副本 r+ 改 flag[-1]
    with h5py.File(LOCAL_TMP, "r+") as g:
        fk = find_flag_key(g)
        if fk is None:
            LOCAL_TMP.unlink(missing_ok=True)
            print(f"[ERR] {ep}: 本地副本无 flag 数据集"); return "fail"
        g[fk][-1] = 2
    # 3) 覆盖前备份当前裁后文件（可恢复）
    FIXBACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    fixbak = FIXBACKUP_ROOT / (h5.relative_to(GVFS).as_posix().replace("/", "_") + ".bak")
    gvfs_copy(h5, fixbak)
    # 4) 本地 → gvfs 覆盖
    gvfs_copy(LOCAL_TMP, h5)
    LOCAL_TMP.unlink(missing_ok=True)

    # 5) 校验
    new = read_tail(h5)
    if new == 2:
        print(f"[done] {ep}: 末帧 flag 已改为 2（归一）"); return "ok"
    print(f"[ERR] {ep}: 校验失败 末帧={new} 期望={bt}"); return "fail"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", help="单个 episode_id")
    ap.add_argument("--doc", help="限定文档 doc_id")
    ap.add_argument("--all", action="store_true", help="处理所有 Keyframes 中的 ep")
    ap.add_argument("--apply", action="store_true", help="默认 dry-run")
    args = ap.parse_args()

    if args.ep:
        fix_one(args.ep, args.apply)
        return

    targets = []
    if args.doc:
        d = KF / args.doc
        if not d.is_dir():
            print(f"无 Keyframes/<doc> 目录: {d}"); return
        for f in sorted(d.glob("*.json")):
            try:
                dd = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            ep = dd.get("episode_id")
            if ep:
                targets.append(ep)
    elif args.all:
        for f in sorted(KF.rglob("*.json")):
            try:
                dd = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            ep = dd.get("episode_id")
            if ep:
                targets.append(ep)
    else:
        print("需指定 --ep / --doc / --all"); return

    if args.doc:
        _build_index(args.doc)
    n_ok = n_skip = n_fail = 0
    for ep in targets:
        try:
            res = fix_one(ep, args.apply)
        except Exception as e:
            print(f"[FAILED] {ep}: {type(e).__name__}: {e}"); n_fail += 1
            continue
        if res == "skip":
            n_skip += 1
        elif res in ("ok", "dry"):
            n_ok += 1
        elif res == "fail":
            n_fail += 1
    print(f"[汇总] 处理={n_ok} 跳过={n_skip} 失败={n_fail}")


if __name__ == "__main__":
    main()
