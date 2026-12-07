#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rebuild_mp4_local.py —— 从【已裁好的源 HDF5】经 gvfs daemon 新鲜读 → 本地 → build_one
重建 mp4 + 关节/时间戳 txt。

用途：trim 已裁但 build_one 因 gvfs/FUSE 读缓存读到陈旧相机数据导致 left=0（解码失败 /
no_recording.txt）的 ep。与 trim 不同：本脚本【不裁剪】，只重建产物，因此源可以是
已裁（或任意合法）状态的 HDF5——专门解决"已裁后不能再用 trim 重裁"的 ep。

核心：gio cat 走 gvfs daemon（绕过 FUSE 读缓存）得到新鲜本地副本，再让 build_one 读本地
副本，彻底避开陈旧读（trim 同款毒缓存的根因）。

用法（服务器任意 cwd，脚本自动定位 multi_user_qc 并 import build_episodes）：
  python3 rebuild_mp4_local.py --ep robot_data_20260909_182304 --doc 20260909_AF3A-5_store_duty --src-root home_sampled
  python3 rebuild_mp4_local.py --doc 20260909_AF3A-5_store_duty --src-root home_sampled   # 整 doc 全部 ep
"""
import os, sys, json, argparse, subprocess, shutil, tempfile, io, re, contextlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
if not MUQC.is_dir():
    MUQC = Path.home() / "robot_qc" / "multi_user_qc"
sys.path.insert(0, str(MUQC))
import config  # noqa: E402
import build_episodes  # noqa: E402  (引入即确定 EPISODES_ROOT 等全局)

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]


def rebuild(ep, doc, src_root, ep_dir=None):
    rel = f"{doc}/hdf5/{ep}.hdf5"
    _local_root = Path(tempfile.gettempdir()) / "trim_ep_local"
    _local_full = _local_root / rel
    _local_full.parent.mkdir(parents=True, exist_ok=True)

    # 1) 经 gvfs daemon 新鲜读源（绕过 FUSE 读缓存）→ 本地副本
    if src_root not in SOURCE_ROOTS:
        print(f"[skip] {ep}: src-root {src_root} 非法"); return
    src = GVFS / src_root / doc / "hdf5" / (ep + ".hdf5")
    try:
        r = subprocess.run(["gio", "cat", str(src)], stdout=open(str(_local_full), "wb"),
                           stderr=subprocess.DEVNULL, timeout=300)
    except FileNotFoundError:
        try:
            shutil.copyfile(str(src), str(_local_full))
        except Exception as e:
            print(f"[skip] {ep}: 无 gio 且复制失败 {e}"); return
        r = subprocess.CompletedProcess(["cp"], 0)
    if r.returncode != 0 or _local_full.stat().st_size == 0:
        print(f"[skip] {ep}: gio cat 失败(rc={r.returncode}) 或空文件"); return

    # 2) 本地副本 → build_one（不裁剪，仅重建产物）
    buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(buf):
            res = build_episodes.build_one(rel, force=True, root_path=_local_root)
    except Exception as e:
        print(f"[FAILED] {ep}: build_one 异常 {e}")
        shutil.rmtree(_local_root, ignore_errors=True)
        return
    print(f"[mp4] {ep}: build_one 返回 {res}")

    # 3) 解析 left/right 解码帧数：成功才清 no_recording.txt
    m = re.search(r"left=(\d+)\s+right=(\d+)", buf.getvalue())
    nl = int(m.group(1)) if m else 0
    nr = int(m.group(2)) if m else 0
    if ep_dir is None:
        ep_dir = build_episodes.EPISODES_ROOT / doc / "hdf5" / ep
    nrf = ep_dir / "no_recording.txt"
    if nl > 0 or nr > 0:
        if nrf.exists():
            nrf.unlink()
            print(f"[ok] {ep}: 视频已重建(left={nl} right={nr})，已删 no_recording.txt")
    else:
        print(f"[warn] {ep}: 左右相机均 0 帧(解码失败)，保留 no_recording.txt；"
              f"源相机数据本身可能异常，需另查")

    shutil.rmtree(_local_root, ignore_errors=True)
    print(f"[done] {ep}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", help="单个 episode_id（不含 .hdf5）")
    ap.add_argument("--doc", help="限定文档 doc_id（--ep 时一并给出以定位源根）")
    ap.add_argument("--src-root", default="home_sampled",
                    help="源根 origin/home_sampled/pazhou/data_1；--ep 时必填")
    args = ap.parse_args()

    if args.ep:
        if not args.doc:
            print("--ep 需配合 --doc"); return
        rebuild(args.ep, args.doc, args.src_root)
        return

    if args.doc:
        doc_dir = build_episodes.EPISODES_ROOT / args.doc / "hdf5"
        if not doc_dir.is_dir():
            print(f"无产物目录: {doc_dir}"); return
        for ep_dir in sorted(doc_dir.iterdir()):
            if not ep_dir.is_dir():
                continue
            rebuild(ep_dir.name, args.doc, args.src_root, ep_dir)
        return
    print("需指定 --ep 或 --doc")


if __name__ == "__main__":
    main()
