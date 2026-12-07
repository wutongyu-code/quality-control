#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""删除 label_inject 下指定 episode 的 JSON（可恢复：移动到本地回收站，非物理 rm）。

背景（2026-10-20）：大D 在网站上删掉了这些 episode 的「有效片段」+ 源 HDF5，
对应的 Keyframes JSON 已随之删除；但 label_inject 里的副本还在，需要一并清掉。

安全设计：
  - 默认 dry-run，只列清单不写盘；必须显式 --apply 才执行。
  - 删除方式 = shutil.move 到【本地盘】 ~/robot_qc/.qc_trash_label_inject/<时间戳>/<doc>/<子目录>/
    （不放在 label_inject 内，避免污染 NAS 那棵树；结构保留，可原样还原）。
  - 每个文件 move 后立即校验源已消失、目标已存在。
  - 路径守卫：只允许删 GV 之下、且解析后仍在 GV 内的真实文件（挡 ../ 与软链逃逸）。
  - 找不到的条目照实报告，不静默跳过。

用法：
  python3 delete_label_inject_json.py                    # dry-run（默认）
  python3 delete_label_inject_json.py --apply             # 真正执行（移动到回收站）
  python3 delete_label_inject_json.py --apply --trash-dir /some/other/dir
"""
import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

# label_inject 根：与 embodiment_data 同级（config.SMB_ORIGIN.parent / "label_inject"）
GV = Path("/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/label_inject")

# 本地回收站（本地盘，可恢复；不污染 NAS）
TRASH_ROOT = Path.home() / "robot_qc" / ".qc_trash_label_inject"

TARGET = {
    "20261014_pazhou_buchong_samples_1": [
        "robot_data_20261014_180440", "robot_data_20261014_180612",
        "robot_data_20261014_180738", "robot_data_20261014_191418",
        "robot_data_20261014_190252", "robot_data_20261014_181155",
        "robot_data_20261014_180954", "robot_data_20261014_180914",
    ],
    "20261014_pazhou_buchong_samples_2": [
        "robot_data_20261014_191418", "robot_data_20261014_191522",
        "robot_data_20261014_192456", "robot_data_20261014_192550",
    ],
    "20260924_26AF3B060004_pull_door": [
        "robot_data_20260924_170901",
    ],
    "20260916_26AF3B060004_pazhou_2": [
        "robot_data_20260916_171314", "robot_data_20260916_171152",
        "robot_data_20260916_170736", "robot_data_20260916_170711",
        "robot_data_20260916_170643", "robot_data_20260916_170331",
        "robot_data_20260916_165817", "robot_data_20260916_165755",
        "robot_data_20260916_165207", "robot_data_20260916_164917",
        "robot_data_20260916_164901", "robot_data_20260916_164825",
        "robot_data_20260916_164552", "robot_data_20260916_164514",
        "robot_data_20260916_164344", "robot_data_20260916_164056",
        "robot_data_20260916_163948", "robot_data_20260916_163914",
        "robot_data_20260916_163748", "robot_data_20260916_163556",
        "robot_data_20260916_163427", "robot_data_20260916_163103",
    ],
    # 2026-10-21：大D 网页删 14 条（源 HDF5 + Keyframes json 已删），同步清 label_inject 副本
    "20261020_pazhou_push_to_open_3rddoor": [
        "robot_data_20261020_195200", "robot_data_20261020_195906",
        "robot_data_20261020_200422", "robot_data_20261020_200521",
        "robot_data_20261020_200611", "robot_data_20261020_200930",
        "robot_data_20261020_201251", "robot_data_20261020_202104",
        "robot_data_20261020_202831", "robot_data_20261020_202857",
        "robot_data_20261020_203716", "robot_data_20261020_203901",
        "robot_data_20261020_204529", "robot_data_20261020_204859",
    ],
}

# label_inject 下约定存在的子目录（label=管线产物；yolo=2026-10-19 annotator 同步新增）
SUBDIRS = ("label", "yolo")


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f%s" % (n, u)
        n /= 1024.0
    return "%.1fTB" % n


def safe_inside(p: Path, root: Path):
    """确认 p 解析后仍在 root 之内，且是真实文件（非软链）。"""
    try:
        rp = p.resolve(strict=True)
    except Exception:
        return False, "resolve 失败（不存在或不可读）"
    try:
        rp.relative_to(root.resolve(strict=True))
    except ValueError:
        return False, "解析后越界（软链逃逸？）"
    if p.is_symlink():
        return False, "是软链，拒绝"
    if not p.is_file():
        return False, "不是普通文件"
    return True, ""


def collect():
    """扫出所有命中目标的实际文件。返回 (hits, missing)。"""
    hits, missing = [], []
    for doc, eps in TARGET.items():
        doc_dir = GV / doc
        if not doc_dir.is_dir():
            missing.append((doc, "-", "文档目录不存在: %s" % doc_dir))
            continue
        # 先把该文档下实际存在的子目录与文件名列出来（看清命名实况，不靠猜）
        subdirs_present = [s for s in SUBDIRS if (doc_dir / s).is_dir()]
        for ep in eps:
            found = False
            for sd in (subdirs_present or list(SUBDIRS)):
                p = doc_dir / sd / (ep + ".json")
                if p.is_file():
                    ok, why = safe_inside(p, GV)
                    if ok:
                        st = p.stat()
                        hits.append({"doc": doc, "sub": sd, "ep": ep, "path": p,
                                     "size": st.st_size,
                                     "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")})
                        found = True
                    else:
                        hits.append({"doc": doc, "sub": sd, "ep": ep, "path": p,
                                     "size": -1, "mtime": "拒绝:" + why, "bad": True})
                        found = True
            if not found:
                missing.append((doc, "-", "%s.json 未找到" % ep))
    return hits, missing


def dump_structure():
    print("=== label_inject 实际结构（只看这 4 个文档）===")
    if not GV.is_dir():
        print("!! label_inject 根不存在: %s  （SMB 是否挂上？）" % GV)
        return
    for doc in TARGET:
        d = GV / doc
        print("\n[%s]" % doc)
        if not d.is_dir():
            print("  (不存在)")
            continue
        for sd in sorted([x.name for x in d.iterdir() if x.is_dir()]):
            files = sorted(x.name for x in (d / sd).iterdir() if x.is_file())
            print("  %s/  共 %d 个文件" % (sd, len(files)))
            for fn in files[:6]:
                print("      - %s" % fn)
            if len(files) > 6:
                print("      ... 其余 %d 个" % (len(files) - 6))


def main():
    ap = argparse.ArgumentParser(description="删除 label_inject 下指定 episode 的 JSON（可恢复）")
    ap.add_argument("--apply", action="store_true", help="真正执行（移动到本地回收站）；默认 dry-run")
    ap.add_argument("--trash-dir", default="", help="自定义回收站目录（默认 ~/robot_qc/.qc_trash_label_inject/<时间戳>）")
    ap.add_argument("--no-struct", action="store_true", help="跳过结构打印")
    args = ap.parse_args()

    if not args.no_struct:
        dump_structure()

    hits, missing = collect()
    bad = [h for h in hits if h.get("bad")]

    print("\n=== 命中清单（将被处理）===")
    if not hits:
        print("  （无命中：这些 episode 在 label_inject 下没有对应 json）")
    for h in sorted(hits, key=lambda x: (x["doc"], x["sub"], x["ep"])):
        if h.get("bad"):
            print("  [拒绝] %s" % h["path"])
            continue
        print("  %s/%s/%s.json  %8s  %s" % (h["doc"], h["sub"], h["ep"], human(h["size"]), h["mtime"]))

    print("\n=== 未找到（%d 条，这些本来就没有 json，无需处理）===" % len(missing))
    for doc, sub, why in missing:
        print("  %s / %s" % (doc, why))

    total = sum(h["size"] for h in hits if not h.get("bad"))
    print("\n>>> 命中 %d 个文件（其中拒绝 %d），合计 %s" % (len(hits), len(bad), human(total)))

    if not args.apply:
        print("\nDRY-RUN：未移动任何文件。确认无误后加 --apply 执行。")
        return 0

    if bad:
        print("\n!! 存在被拒绝的条目（软链/越界），为安全中止，请人工处理。")
        return 2
    if not hits:
        print("\n无命中可执行，退出。")
        return 0

    trash = Path(args.trash_dir) if args.trash_dir else (
        TRASH_ROOT / datetime.now().strftime("%Y%m%d_%H%M%S"))
    trash.mkdir(parents=True, exist_ok=True)
    print("\n=== 回收站：%s ===" % trash)

    ok = fail = 0
    for h in sorted(hits, key=lambda x: (x["doc"], x["sub"], x["ep"])):
        src = h["path"]
        dst = trash / h["doc"] / h["sub"] / (h["ep"] + ".json")
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            if src.exists():
                print("  [失败-源仍在] %s" % src)
                fail += 1
                continue
            if not dst.is_file():
                print("  [失败-目标缺失] %s" % dst)
                fail += 1
                continue
            ok += 1
            print("  [已移出] %s  ->  %s" % (src, dst))
        except Exception as e:
            print("  [异常] %s : %s" % (src, e))
            fail += 1

    print("\n>>> 完成：成功 %d，失败 %d" % (ok, fail))
    print(">>> 全部可从回收站原样还原：%s" % trash)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())