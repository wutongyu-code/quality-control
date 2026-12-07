#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""drop_missing_episodes.py —— 清理「源 HDF5 已被删除」的幽灵条目。

背景（2026-09-18，pazhou_2）：
  大D 手工删掉了 14 个不合格的源 HDF5，但 documents/<doc>/episodes.json 里
  仍留着这 14 个条目 → 前端质检列表照常列出，点进去没数据。
  refresh_episodes_meta.py 会对它们报 `[fail] 找不到 HDF5`，重跑无意义。

本脚本做的事（全部默认 dry-run，加 --apply 才写盘）：
  ① 逐条检查 episodes.json 里每个 ep 的源 HDF5 是否还在
     - 先用 FUSE 路径 `GVFS/<_h5_root>/<_h5_rel>` 判存在
     - FUSE 说不存在时【再用 gio cat 后端复核一次】，避免 FUSE 假阴性误删
       （记忆铁律：FUSE `ls` 常假阴性，gio 走 SMB 后端更可信）
  ② 把「双重确认都不存在」的 ep 从 episodes.json 移除（写盘前备份 .drop.bak）
  ③ 可选 --trash-keyframes：把这些 ep 在 Keyframes/<doc>/ 下的 json 与 *.bak
     搬进 quality_check/.qc_trash/Keyframes_<doc>/（**只搬不物理删**，可还原）

⚠️ 安全约束：
  - 只处理「源 HDF5 确认不存在」的 ep，绝不按名字黑名单删；
  - 搬进 Keyframes 目录的文件绝不能以 .json 结尾（glob 影子劫持，踩坑19）；
    搬走后源目录里就不再有该 ep 的任何文件，天然规避。
  - 不动 status/label/note/joints 等字段，只做整条移除。

用法（服务器，cwd=~/robot_qc/robot_qc-tools）：
  conda deactivate 2>/dev/null
  python3 drop_missing_episodes.py --doc <doc_id>                       # 体检（只读）
  python3 drop_missing_episodes.py --doc <doc_id> --apply               # 只清索引
  python3 drop_missing_episodes.py --doc <doc_id> --apply --trash-keyframes  # 索引+标注都清
"""

import argparse
import json
import shutil
import subprocess
import time          # 2026-10-13 修复：ensure_dir() 的退避重试用 time.sleep，
                     # 原先漏 import → gio mkdir 一失败就 NameError 崩，
                     # 且崩在「索引已写回、回收目录还没建」之间 → 索引删了标注没搬。
from pathlib import Path

GVFS = Path("/run/user/1017/gvfs/smb-share:server=data.local,"
            "share=data/embodiment_data")
DOCS_ROOT = Path("/home/lijingjun/robot_qc/documents")
SMB_BASE = "smb://data.local/data/embodiment_data"
SMB_KF = SMB_BASE + "/quality_check/Keyframes"
SMB_TRASH = SMB_BASE + "/quality_check/.qc_trash"


def gio(args, timeout=180):
    try:
        r = subprocess.run(["gio"] + args, capture_output=True,
                           text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return False, str(e)


def gio_list(uri):
    ok, out = gio(["list", uri])
    if not ok:
        return []
    return [x.strip() for x in out.splitlines() if x.strip()]


def hdf5_exists(root, rel):
    """FUSE 先看；FUSE 说没有 → gio cat 后端复核（防 FUSE 假阴性）。"""
    p = GVFS / root / rel
    try:
        if p.exists():
            return True, "fuse"
    except OSError:
        pass
    uri = "%s/%s/%s" % (SMB_BASE, root, rel)
    ok, _ = gio(["cat", uri], timeout=120)
    if ok:
        return True, "gio"
    return False, "both-miss"


def ensure_dir(uri, retries=3):
    """建回收目录：先 gio mkdir -p（带重试抗 gvfs/SMB 瞬时抖动），失败回退 FUSE 本地路径 os.makedirs。

    返回 (ok, msg)；失败时 msg 含真实错误，便于排查。
    旧实现 `ok, _ = gio(...)` 吞掉报错 + 失败即 return，导致 182953 那次「无法创建回收目录」
    看不到原因、Keyframes 没搬 → 四数对账差 1。
    """
    last_msg = ""
    for _ in range(retries):
        ok, msg = gio(["mkdir", "-p", uri])
        if ok:
            return True, ""
        last_msg = (msg or "").strip()
        time.sleep(1.0)  # 退避，等 gvfs 写落定
    # gio 全失败 → 回退 FUSE 本地路径（建目录不需要走 SMB 协议，本地 os.makedirs 更稳）
    try:
        rel = uri.replace(SMB_BASE, "").lstrip("/")
        fuse = GVFS / rel
        fuse.mkdir(parents=True, exist_ok=True)
        return True, ""
    except Exception as ex:
        return False, "gio:%s | fuse:%s" % (last_msg, ex)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True, help="doc_id")
    ap.add_argument("--apply", action="store_true",
                    help="默认 dry-run，加此参数才写盘")
    ap.add_argument("--trash-keyframes", action="store_true",
                    help="同时把无源 ep 的 Keyframes json/bak 搬进 .qc_trash（只搬不删）")
    ap.add_argument("--ep", action="append",
                    help="手工指定 episode_id（可多次）；用于索引已清理后再补搬 Keyframes")
    args = ap.parse_args()

    epi_path = DOCS_ROOT / args.doc / "episodes.json"
    if not epi_path.exists():
        print("[fail] 找不到 %s" % epi_path)
        return
    d = json.loads(epi_path.read_text(encoding="utf-8"))
    eps = d["episodes"] if isinstance(d, dict) else d
    print("episodes.json 条目数=%d" % len(eps))

    missing, no_field = [], []
    for e in eps:
        ep = e.get("episode_id")
        root, rel = e.get("_h5_root"), e.get("_h5_rel")
        if not root or not rel:
            no_field.append(ep)
            continue
        exists, how = hdf5_exists(root, rel)
        if not exists:
            missing.append(ep)

    print("缺 _h5_root/_h5_rel 的条目=%d" % len(no_field))
    print("源 HDF5 确认不存在（将移除）=%d" % len(missing))
    for ep in missing:
        print("    - %s" % ep)

    # ── 回收候选 ──────────────────────────────────────────────
    # 来源①：本次判定源缺失的 missing
    # 来源②（关键）：索引已清理过、本次 missing 为空时，用 episodes.json.drop.bak
    #                与当前 episodes.json 做差集，把上次删掉的条目捞回来当候选
    # 来源③：手工 --ep 指定
    trash_cands = list(missing)
    bakp = Path(str(epi_path) + ".drop.bak")
    if bakp.exists():
        try:
            bd = json.loads(bakp.read_text(encoding="utf-8"))
            beps = bd["episodes"] if isinstance(bd, dict) else bd
            cur = {e.get("episode_id") for e in eps}
            diff = [e.get("episode_id") for e in beps
                    if e.get("episode_id") and e.get("episode_id") not in cur]
            add = [x for x in diff if x not in trash_cands]
            trash_cands += add
            if add:
                print("（索引已清理过，从 %s 比对出 %d 个已删条目，纳入回收候选）"
                      % (bakp.name, len(add)))
        except Exception as ex:
            print("[warn] %s 解析失败：%s" % (bakp.name, ex))
    for x in (args.ep or []):
        if x not in trash_cands:
            trash_cands.append(x)

    if args.trash_keyframes and trash_cands:
        kf_names = gio_list("%s/%s" % (SMB_KF, args.doc))
        print("Keyframes 回收候选 %d 个：" % len(trash_cands))
        for ep in trash_cands:
            hit = [n for n in kf_names if ep in n]
            if hit:
                print("    将搬走 %s → %s" % (", ".join(hit), "Keyframes_%s" % args.doc))
            else:
                print("    （Keyframes 下无 %s 的文件）" % ep)

    if not missing and not (args.trash_keyframes and trash_cands):
        print("没有需要清理的条目，退出。")
        return

    if not args.apply:
        print("（dry-run，未写盘。加 --apply 执行）")
        return

    # ① 备份 + 移除索引条目
    if not missing:
        print("（索引无变化，仅处理 Keyframes 回收）")
    else:
        bak = str(epi_path) + ".drop.bak"
        if Path(bak).exists():
            # 绝不覆盖首次备份：二次运行时磁盘文件已被改过，覆盖就丢原始副本了
            print("[bak] %s 已存在，保留不覆盖（那是首次备份的原始副本）"
                  % Path(bak).name)
        else:
            shutil.copy2(str(epi_path), bak)
            print("[bak] 原始 episodes.json 已备份 → %s" % bak)

        drop = set(missing)
        if isinstance(d, dict):
            d["episodes"] = [e for e in eps if e.get("episode_id") not in drop]
            left = len(d["episodes"])
        else:
            d[:] = [e for e in eps if e.get("episode_id") not in drop]
            left = len(d)
        tmp = str(epi_path) + ".writing"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        Path(tmp).replace(epi_path)
        print("[done] episodes.json 已写回：%d → %d 条" % (len(eps), left))

    # ② 可选：搬走 Keyframes 下的标注（只搬不删）
    if not args.trash_keyframes:
        print("（Keyframes 未处理，需清理加 --trash-keyframes）")
        return
    trash_uri = "%s/Keyframes_%s" % (SMB_TRASH, args.doc)
    ok, msg = ensure_dir(trash_uri)
    if not ok:
        print("[fail] 无法创建回收目录 %s：%s" % (trash_uri, msg))
        return
    kf_uri = "%s/%s" % (SMB_KF, args.doc)
    names = gio_list(kf_uri)
    moved = 0
    for ep in trash_cands:
        for n in names:
            if ep not in n:
                continue
            src = "%s/%s" % (kf_uri, n)
            dst = "%s/%s" % (trash_uri, n)
            ok, msg = gio(["copy", src, dst], timeout=300)
            if not ok:
                print("[warn] 复制失败 %s：%s" % (n, msg.strip()[:120]))
                continue
            ok2, msg2 = gio(["remove", src], timeout=120)
            if not ok2:
                print("[warn] 已复制到回收站，但源删除失败（可手工删）：%s" % n)
            moved += 1
            print("[move] %s → %s" % (n, trash_uri.split("/")[-1]))
    print("[done] Keyframes 搬入回收站 %d 个文件（源目录已无该 ep 文件）" % moved)


if __name__ == "__main__":
    main()
