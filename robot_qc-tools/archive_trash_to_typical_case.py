#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""archive_trash_to_typical_case.py — 把回收站里被清理的 episode 归档到
quality_check/Typical_case/{hdf5,label,mp4}/<doc>/，归档成功后可清掉 trash 副本。

背景（2026-10-21 取证）：
  典型案例页 typical_cases.html 曾大量 ep 显示「无相机录像」。根因是
  move_typical_case.py 把源 HDF5 + 视频产物整目录搬去了 Typical_case/，
  同时删了 episodes.json 条目；而 /api/video 只按 episodes.json 定位产物 →
  查无条目 → legacy 分支 404。2026-10-22 后端已修好两件事：
    ① /api/video 在 episodes.json 查无条目时，回退读
       Typical_case/mp4/<doc>/<ep>/CameraVideo*.mp4
    ② 典型案例页改为动态扫描 Typical_case/hdf5/ 实际内容
       （新增 /api/typical_cases），不再依赖静态 typical_cases_data.js 快照

  本脚本负责「仍躺在 .qc_trash 里、尚未归档」的那批：
    源 HDF5   <root>/.qc_trash/hdf5/<时间戳>_<doc>_<ep>.hdf5
              → Typical_case/hdf5/<doc>/<ep>.hdf5
    视频产物  episodes/.qc_trash/<时间戳>_<doc>_<ep>/（整目录）
              → Typical_case/mp4/<doc>/<ep>/
    标 注     Keyframes/<doc>/<ep>.json（若还在）
              → Typical_case/label/<doc>/<ep>.json
  **doc 不存在就自动建**（hdf5 / label / mp4 三套目录一起建，避免页面又读不到）。

⚠ 批量写 SMB：开工前必须停服（touch /tmp/qc-maintenance + pkill gunicorn）。
⚠ 默认 dry-run，只打印计划；--apply 才真搬；--prune-trash 才清 trash 副本。
⚠ 全部用 shutil.move（同盘 rename，可逆）；清 trash 用 gio remove。

用法（服务器 robot_qc-tools/ 下）：
  python3 archive_trash_to_typical_case.py                        # dry-run
  python3 archive_trash_to_typical_case.py --apply                # 归档
  python3 archive_trash_to_typical_case.py --apply --prune-trash  # 归档并清 trash
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))
import config  # noqa: E402

RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(RUN_USER) / "gvfs/smb-share:server=data.local,share=data/embodiment_data"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]
QC = Path(getattr(config, "SMB_QUALITY_CHECK"))
EP_ROOT = Path(getattr(config, "EPISODES_ROOT", str(QC / "episodes")))
BASE = QC / "Typical_case"
KF_ROOT = QC / "Keyframes"

# <时间戳>_<doc>_<ep>.hdf5  例 20261020T070257Z_20261014_pazhou_buchong_samples_1_robot_data_20261014_180440.hdf5
RE_NAME = re.compile(r"^\d{8}T\d{6}Z_(?P<doc>.+)_(?P<ep>robot_data_\d{8}_\d{6})\.hdf5$")


def gio_remove(p: Path):
    """删 gvfs 上的文件/目录；失败返回错误信息（不抛）。"""
    try:
        r = subprocess.run(["gio", "remove", str(p)], capture_output=True,
                           text=True, timeout=60)
        if r.returncode == 0:
            return None
        return (r.stderr or r.stdout or "").strip()[:120]
    except Exception as e:
        return str(e)


def move_retry(src: Path, dst: Path, tries=3):
    """gvfs 偶发 busy 重试；目标已存在视为已搬（幂等）。源为目录时整目录 rename。"""
    last = None
    for i in range(tries):
        try:
            if not src.exists():
                return False, "源不存在"
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                return True, "目标已存在(视为已搬)"
            shutil.move(str(src), str(dst))
            return True, None
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(2)
    return False, str(last)


def load_manifest(root: Path):
    """读 <root>/.qc_trash/manifest.json → {(doc, ep): {hdf5, ep_dir}}。权威来源。"""
    mf = root / ".qc_trash" / "manifest.json"
    out = {}
    if not mf.exists():
        return out
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[warn] {mf} 解析失败: {e}（回退文件名解析）")
        return out
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = data.get("items") or data.get("entries") or []
    else:
        items = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("restored"):
            continue                      # 已还原的跳过
        doc, ep = it.get("doc_id"), it.get("episode_id")
        if not doc or not ep:
            continue
        out[(doc, ep)] = {
            "hdf5": Path(it["trashed_hdf5"]) if it.get("trashed_hdf5") else None,
            "ep_dir": Path(it["trashed_episodes_dir"]) if it.get("trashed_episodes_dir") else None,
        }
    return out


def scan_trash_files(root: Path):
    """列出 <root>/.qc_trash/hdf5/*.hdf5（文件名解析兜底用）。"""
    d = root / ".qc_trash" / "hdf5"
    if not d.is_dir():
        return []
    try:
        return sorted(p for p in d.glob("*.hdf5"))
    except OSError:
        return []


def main():
    ap = argparse.ArgumentParser(description="回收站 ep 归档到 Typical_case/（可逆，默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真正执行（默认只打印计划）")
    ap.add_argument("--prune-trash", action="store_true",
                    help="归档成功后删除 trash 副本（源 HDF5 + 产物目录）")
    a = ap.parse_args()

    print("=" * 72)
    print(f"目标根 BASE = {BASE}")
    print(f"模式: {'APPLY 真搬' if a.apply else 'DRY-RUN 仅预览'}"
          f"{' + 清 trash' if a.prune_trash else ''}")
    print("=" * 72)

    # 汇总所有源根的 trash 条目
    plan = {}          # (doc, ep) -> {"hdf5": Path|None, "ep_dir": Path|None}
    for r in SOURCE_ROOTS:
        root = GVFS / r
        mf = load_manifest(root)
        if mf:
            print(f"[源根 {r}] manifest 条目 {len(mf)} 条")
            for k, v in mf.items():
                plan.setdefault(k, v)
        files = scan_trash_files(root)
        if files:
            n = 0
            for f in files:
                m = RE_NAME.match(f.name)
                if not m:
                    print(f"  [warn] 文件名解析失败，跳过: {f.name}")
                    continue
                k = (m.group("doc"), m.group("ep"))
                info = plan.setdefault(k, {"hdf5": None, "ep_dir": None})
                if not info["hdf5"]:
                    info["hdf5"] = f
                    n += 1
            print(f"[源根 {r}] 文件名兜底命中 {n} 条")

    if not plan:
        print("[结果] 回收站里没有待归档的 episode（trash 为空）→ 无需处理。")
        return

    docs = {}
    for (doc, ep) in plan:
        docs.setdefault(doc, []).append(ep)
    print(f"[计划] {len(docs)} 个 doc / {len(plan)} 个 ep")

    stat = {"hdf5": 0, "mp4": 0, "label": 0, "warn": 0, "pruned": 0}
    trash_left = []

    for doc in sorted(docs):
        eps = sorted(docs[doc])
        # doc 不存在就建三套目录（避免页面读不到）
        for sub in ("hdf5", "label", "mp4"):
            d = BASE / sub / doc
            if a.apply:
                d.mkdir(parents=True, exist_ok=True)
        cnt = {"hdf5": 0, "mp4": 0, "label": 0, "warn": 0}
        for ep in eps:
            info = plan[(doc, ep)]
            # 1) 源 HDF5
            src = info.get("hdf5")
            if src is None or not src.exists():
                print(f"  [warn] {doc}/{ep}: trash 源 HDF5 缺失（{src}）")
                cnt["warn"] += 1
            else:
                dst = BASE / "hdf5" / doc / (ep + ".hdf5")
                if a.apply:
                    ok, err = move_retry(src, dst)
                    if ok:
                        cnt["hdf5"] += 1
                        if err:
                            print(f"  [note] {ep}: {err}")
                    else:
                        print(f"  [error] {ep} 源搬移失败: {err}")
                        cnt["warn"] += 1
                        trash_left.append(("hdf5", src))
                else:
                    cnt["hdf5"] += 1

            # 2) 视频产物整目录
            vsrc = info.get("ep_dir")
            if vsrc is None:
                # 兜底：episodes/.qc_trash/<同名目录>
                cand = EP_ROOT / ".qc_trash" / (src.name[:-5] if src else "")
                vsrc = cand if cand.is_dir() else None
            if vsrc is None or not vsrc.is_dir():
                print(f"  [warn] {doc}/{ep}: 视频产物目录不存在（可能从未建视频）")
                cnt["warn"] += 1
            else:
                vdst = BASE / "mp4" / doc / ep
                if a.apply:
                    ok, err = move_retry(vsrc, vdst)
                    if ok:
                        cnt["mp4"] += 1
                        if err:
                            print(f"  [note] {ep} 视频: {err}")
                    else:
                        print(f"  [error] {ep} 视频搬移失败: {err}")
                        cnt["warn"] += 1
                        trash_left.append(("mp4", vsrc))
                else:
                    cnt["mp4"] += 1

            # 3) Keyframes 标注（若还在原位）
            kf = KF_ROOT / doc / (ep + ".json")
            if kf.exists():
                kdst = BASE / "label" / doc / (ep + ".json")
                if a.apply:
                    ok, err = move_retry(kf, kdst)
                    if ok:
                        cnt["label"] += 1
                    else:
                        print(f"  [error] {ep} label 搬移失败: {err}")
                        cnt["warn"] += 1
                else:
                    cnt["label"] += 1

        for k in ("hdf5", "mp4", "label", "warn"):
            stat[k] += cnt[k]
        print(f"[doc] {doc}: ep={len(eps)} 源={cnt['hdf5']} 视频={cnt['mp4']} "
              f"label={cnt['label']} warn={cnt['warn']}")

    # 清 trash 副本（仅搬运成功的才清；失败项保留在 trash_left）
    if a.apply and a.prune_trash:
        for kind, p in trash_left:
            print(f"  [保留] 搬移失败，trash 副本保留: {kind} {p}")
        for (doc, ep), info in plan.items():
            for kind in ("hdf5", "ep_dir"):
                p = info.get(kind)
                if p is None or not p.exists():
                    continue
                if any(t[1] == p for t in trash_left):
                    continue
                err = gio_remove(p)
                if err:
                    print(f"  [warn] 清 trash 失败 {kind} {p.name}: {err}")
                else:
                    stat["pruned"] += 1

    print("=" * 72)
    print(f"[合计] ep={len(plan)} 源={stat['hdf5']} 视频={stat['mp4']} "
          f"label={stat['label']} warn={stat['warn']}"
          + (f" 清trash={stat['pruned']}" if a.prune_trash else ""))
    if not a.apply:
        print("\n[dry-run] 未写盘。确认无误后加 --apply 执行。")


if __name__ == "__main__":
    main()
