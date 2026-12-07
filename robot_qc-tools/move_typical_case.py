#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""move_typical_case.py — 把清理队列「待删除」ep 的源 HDF5 + Keyframes label + 视频产物
归档到 SMB 的 quality_check/Typical_case/{hdf5,label,mp4}/<doc>/<ep>（shutil.move 可逆，移回即还原），
并联动清理平台侧残留（episodes.json 条目 + json 镜像），使四数可重新对齐。

目录结构（大D 2026-10-16 拍板）：
  Typical_case/
    hdf5/<doc>/<ep>.hdf5          ← 源 HDF5（4 根浅扫定位）
    label/<doc>/<ep>.json         ← Keyframes 标注
    mp4/<doc>/<ep>/               ← 视频产物整目录（CameraVideo*Merged.mp4 + JointStatus.txt）
    .qc_trash_orphans/<doc>/      ← json 镜像去处（可逆）

⚠ 批量写 SMB：开工前必须停 8000 + watchdog（铁律）。
⚠ 搬视频后 typical_cases.html 的 /api/video 路由目前指向 EPISODES_ROOT，要播 Typical_case 里的视频需另改页面路径（本脚本不管）。

每条 ep 处理（4 件）：
  1) 源 HDF5    <源根>/<doc>/hdf5/<ep>.hdf5        → Typical_case/hdf5/<doc>/<ep>.hdf5
  2) Keyframes  Keyframes/<doc>/<ep>.json          → Typical_case/label/<doc>/<ep>.json
  3) 视频产物   EPISODES_ROOT/<doc>/hdf5/<ep>/     → Typical_case/mp4/<doc>/<ep>/（整目录）
  4) json 镜像  json/<doc>/<ep>.json               → .qc_trash_orphans/<doc>/<ep>.kf.json
  5) episodes.json（DOCUMENTS_DIR/<doc>/episodes.json）删除该 ep 条目（首次 .bak 备份）

名单：--list 指向两列制表符文件 doc<TAB>ep（由 cleanup_export.txt 过滤「待删除」生成）。
用法（服务器 robot_qc-tools/ 下）：
  python3 move_typical_case.py --list typical_case_list.txt --verify             # dry-run + 对齐体检
  python3 move_typical_case.py --list typical_case_list.txt --apply              # 真搬
  python3 move_typical_case.py --list typical_case_list.txt --apply --verify     # 搬完即验收
"""
import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))
import config  # noqa: E402

RUN_USER = os.environ.get("RUN_USER_DIR", "/run/user/%d" % os.getuid())
GVFS = Path(RUN_USER) / "gvfs/smb-share:server=data.local,share=data/embodiment_data"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]
QC = Path(config.SMB_QUALITY_CHECK)
BASE = QC / "Typical_case"
ORPHAN = QC / ".qc_trash_orphans"
KF_ROOT = QC / "Keyframes"
MIRROR_ROOT = QC / "json"
EP_ROOT = Path(getattr(config, "EPISODES_ROOT", str(QC / "episodes")))
DOCS_DIR = Path(getattr(config, "DOCUMENTS_DIR", None) or (Path.home() / "robot_qc/documents"))


def _move_retry(src, dst, tries=3):
    """gvfs 偶发 busy 重试；目标已存在视为已搬过（幂等，可重跑）。源为目录时整目录 rename。"""
    last = None
    for i in range(tries):
        try:
            if not src.exists():
                return False, "源不存在"
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                return True, "目标已存在(视为已搬)"
            if src.is_dir():
                shutil.move(str(src), str(dst))
            else:
                shutil.move(str(src), str(dst))
            return True, None
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(2)
    return False, str(last)


def build_doc_index(doc):
    """ep_id -> 源 h5 绝对路径。浅遍历 4 源根下 <root>/<doc>/hdf5/*.hdf5（与 trim 同法）。"""
    idx = {}
    for r in SOURCE_ROOTS:
        base = GVFS / r / doc / "hdf5"
        try:
            if base.is_dir():
                for p in base.glob("*.hdf5"):
                    idx.setdefault(p.stem, p)
        except OSError:
            continue
    return idx


def locate(episodes, ep):
    """兼容 episodes.json['episodes'] 为 dict 或 list 两种格式。"""
    if isinstance(episodes, dict):
        return ("dict", ep) if ep in episodes else None
    if isinstance(episodes, list):
        for i, item in enumerate(episodes):
            if isinstance(item, dict):
                if item.get("episode_id") == ep or item.get("ep_id") == ep:
                    return ("list", i)
            elif item == ep:
                return ("list", i)
    return None


def load_list(path):
    docs, order = {}, []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            parts = line.split()
        doc, ep = parts[0], parts[1]
        if doc not in docs:
            docs[doc] = []
            order.append(doc)
        if ep not in docs[doc]:
            docs[doc].append(ep)
    return docs, order


def four_numbers(doc):
    """四数：源HDF5 / Keyframes / json镜像 / episodes.json 条目数。"""
    src = 0
    for r in SOURCE_ROOTS:
        base = GVFS / r / doc / "hdf5"
        try:
            if base.is_dir():
                src += sum(1 for _ in base.glob("*.hdf5"))
        except OSError:
            pass
    try:
        kf = sum(1 for _ in (KF_ROOT / doc).glob("*.json"))
    except OSError:
        kf = -1
    try:
        js = sum(1 for _ in (MIRROR_ROOT / doc).glob("*.json"))
    except OSError:
        js = -1
    ep_json = DOCS_DIR / doc / "episodes.json"
    eps = -1
    if ep_json.exists():
        try:
            d = json.loads(ep_json.read_text(encoding="utf-8"))
            e = d.get("episodes") if isinstance(d, dict) else d
            eps = len(e) if e is not None else -1
        except Exception:
            pass
    return src, kf, js, eps


def main():
    ap = argparse.ArgumentParser(description="待删 ep 源+label+视频 归档到 Typical_case/（可逆）")
    ap.add_argument("--list", required=True, help="doc<TAB>ep 名单文件")
    ap.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    ap.add_argument("--verify", action="store_true", help="末尾打印各 doc 四数对齐体检")
    ap.add_argument("--no-video", action="store_true", help="跳过视频产物搬移（仅源+label+镜像+索引）")
    a = ap.parse_args()

    docs, order = load_list(a.list)
    total = sum(len(v) for v in docs.values())
    print("=" * 70)
    print("名单: %s | %d doc / %d ep | apply=%s | 视频=%s"
          % (a.list, len(order), total, a.apply, "否(--no-video)" if a.no_video else "是"))
    print("源HDF5  -> %s/hdf5/<doc>/" % BASE)
    print("label   -> %s/label/<doc>/" % BASE)
    print("视频    -> %s/mp4/<doc>/<ep>/（整目录）" % BASE)
    print("json镜像 -> %s/<doc>/" % ORPHAN)
    print("episodes.json: %s/<doc>/episodes.json 删条目(.bak 备份)" % DOCS_DIR)
    print("=" * 70)

    grand = {"h5": 0, "lbl": 0, "vid": 0, "mir": 0, "eps": 0, "warn": 0}
    missing = []

    for doc in order:
        eps_list = docs[doc]
        idx = build_doc_index(doc)
        ep_json = DOCS_DIR / doc / "episodes.json"
        ep_data = None
        episodes = None
        if ep_json.exists():
            try:
                ep_data = json.loads(ep_json.read_text(encoding="utf-8"))
                episodes = ep_data.get("episodes") if isinstance(ep_data, dict) else ep_data
            except Exception as e:
                print("[warn] %s episodes.json 解析失败: %s" % (doc, e))
        else:
            print("[warn] %s 无 episodes.json（跳过条目删除）" % doc)

        cnt = {"h5": 0, "lbl": 0, "vid": 0, "mir": 0, "eps": 0, "warn": 0}
        ep_data_dirty = False
        for ep in eps_list:
            # 1) 源 HDF5
            h5src = idx.get(ep)
            if h5src is None:
                print("  [warn] %s / %s : 源 HDF5 找不到（4 根浅扫无）" % (doc, ep))
                cnt["warn"] += 1
                missing.append((doc, ep, "源HDF5"))
            elif a.apply:
                ok, err = _move_retry(h5src, BASE / "hdf5" / doc / (ep + ".hdf5"))
                if ok:
                    cnt["h5"] += 1
                    if err:
                        print("  [note] %s : %s" % (ep, err))
                else:
                    print("  [error] %s 搬源失败: %s" % (ep, err))
                    cnt["warn"] += 1
            else:
                cnt["h5"] += 1
            # 2) Keyframes label
            kf = KF_ROOT / doc / (ep + ".json")
            if kf.exists():
                if a.apply:
                    ok, err = _move_retry(kf, BASE / "label" / doc / (ep + ".json"))
                    if ok:
                        cnt["lbl"] += 1
                    else:
                        print("  [error] %s label 搬移失败: %s" % (ep, err))
                        cnt["warn"] += 1
                else:
                    cnt["lbl"] += 1
            else:
                print("  [warn] %s / %s : Keyframes label 不存在" % (doc, ep))
                cnt["warn"] += 1
                missing.append((doc, ep, "label"))
            # 3) 视频产物整目录
            if not a.no_video:
                vidsrc = EP_ROOT / doc / "hdf5" / ep
                if vidsrc.is_dir():
                    if a.apply:
                        ok, err = _move_retry(vidsrc, BASE / "mp4" / doc / ep)
                        if ok:
                            cnt["vid"] += 1
                            if err:
                                print("  [note] %s : %s" % (ep, err))
                        else:
                            print("  [error] %s 视频搬移失败: %s" % (ep, err))
                            cnt["warn"] += 1
                    else:
                        cnt["vid"] += 1
                else:
                    print("  [warn] %s / %s : 视频产物目录不存在（可能从未建视频）" % (doc, ep))
                    cnt["warn"] += 1
                    missing.append((doc, ep, "视频"))
            # 4) json 镜像 → orphans
            mir = MIRROR_ROOT / doc / (ep + ".json")
            if mir.exists():
                if a.apply:
                    ok, err = _move_retry(mir, ORPHAN / doc / (ep + ".kf.json"))
                    if ok:
                        cnt["mir"] += 1
                    else:
                        print("  [error] %s json 镜像搬移失败: %s" % (ep, err))
                        cnt["warn"] += 1
                else:
                    cnt["mir"] += 1
            # 5) episodes.json 条目（dry-run 也计数，只报告）
            loc = locate(episodes, ep) if episodes is not None else None
            if loc:
                if a.apply:
                    bak = ep_json.with_suffix(".json.bak")
                    if not bak.exists():
                        shutil.copy(str(ep_json), str(bak))
                    if loc[0] == "dict":
                        del ep_data["episodes"][loc[1]]
                    else:
                        ep_data["episodes"].pop(loc[1])
                    ep_data_dirty = True
                cnt["eps"] += 1
            else:
                print("  [warn] %s / %s : episodes.json 无此条目" % (doc, ep))
        # episodes.json 写回（该 doc 条目删完后一次性写）
        if a.apply and ep_data_dirty and ep_json.exists():
            ep_json.write_text(json.dumps(ep_data, ensure_ascii=False, indent=2), encoding="utf-8")

        print("[doc] %s : ep=%d 源=%d label=%d 视频=%d 镜像=%d 条目=%d warn=%d"
              % (doc, len(eps_list), cnt["h5"], cnt["lbl"], cnt["vid"], cnt["mir"], cnt["eps"], cnt["warn"]))
        for k in grand:
            grand[k] += cnt[k]

    print("=" * 70)
    print("[合计] ep=%d 源=%d label=%d 视频=%d 镜像=%d 条目删除=%d warn=%d"
          % (total, grand["h5"], grand["lbl"], grand["vid"], grand["mir"], grand["eps"], grand["warn"]))
    if missing:
        print("[缺件清单] %d 项（需人工核对）:" % len(missing))
        for doc, ep, what in missing:
            print("  %s / %s : 缺 %s" % (doc, ep, what))
    if not a.apply:
        print("\n[dry-run] 未写盘。确认无误后加 --apply 执行。")

    if a.verify:
        print("\n===== 四数对齐体检（源 / Keyframes / json镜像 / episodes.json）=====")
        bad = 0
        for doc in order:
            s, k, j, e = four_numbers(doc)
            ok = (s == k == j == e)
            if not ok:
                bad += 1
            print("[%s] %s : 源=%d KF=%d json=%d eps=%d"
                  % ("OK " if ok else "XX", doc, s, k, j, e))
        print("不对齐 doc 数 = %d / %d" % (bad, len(order)))


if __name__ == "__main__":
    main()
