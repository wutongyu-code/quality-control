#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cleanup_doc_episodes.py — 按显式 episode 清单，彻底清理某文档的标注产物 + 源 HDF5。

背景：
  robot_qc 现有的 /api/admin/cleanup/delete 只把「源 HDF5 + 视频目录」移入 .qc_trash，
  并不删除 Keyframes / json / label_inject / outcome不合格标记 这四类 json 产物，
  也不会移除 ~/robot_qc/documents/<doc>/episodes.json 里的索引条目。
  本脚本在 qc_cleanup.delete_items 之上补齐上述四类产物 + episodes.json 条目，
  实现「整 episode 全清」。

运行环境：服务器 ~/robot_qc/multi_user_qc/（backend 目录，含 config.py / qc_cleanup.py）
用法：
  python3 cleanup_doc_episodes.py --dry-run
        # 仅分析+列将要删除的索引条目与 json，不落盘（DRY-RUN，只读）
  python3 cleanup_doc_episodes.py --apply
        # 用脚本内 EPISODES 清单真删（先停 8000 站再跑！）
  python3 cleanup_doc_episodes.py --apply --ids "id1 id2 ... id15"
        # 用命令行传入的 id 集合真删（覆盖/补充 EPISODES，避免脚本内 id 抄错）
  python3 cleanup_doc_episodes.py --apply --ids-file /tmp/ids.txt
        # 从文件读取 id（每行一个，推荐：避免命令行转义问题）

铁律：批量写/删 SMB 前必须先停 8000（含 watchdog），否则 gunicorn 并发读会把
gvfs 会话顶 wedged，表现为持续 busy、整批 ABORT。

第 3 步判据（最终版，不再猜格式）：
  直接用「目标 id 集合」对 episodes.json 做精确相等匹配删除，外加删这些 id 名下的
  4 类 json。目标 id 来源于脚本内 EPISODES 或 --ids/--ids-file（由你提供真实 id）。
  不再依赖任何 id 格式假设、不再看回收站集合、不再看源缺失——那些都因早前 cleanup
  用了一套与 json 对不上的 id 而全部失效。由你给真实 id，脚本只精确删。
"""

import argparse
import json
import re
import sys
from pathlib import Path

import config
import qc_cleanup

DOC = "20261010_AF3A-5_approach_shelf"

# 脚本内参考清单（66 个）。注意：若其中某些 id 与 episodes.json 真实 id 对不上，
# 请用 --ids / --ids-file 传入正确 id 覆盖。本批里 51 个"待删除"已在校验中确认正确，
# 15 个"已删除（可还原）"若对不上，必须以 --ids 传入真实 id。
EPISODES = [
    "robot_data_20261010_113100", "robot_data_20261010_114234", "robot_data_20261010_114541",
    "robot_data_20261010_114744", "robot_data_20261010_115331", "robot_data_20261010_115415",
    "robot_data_20261010_115740", "robot_data_20261010_115752", "robot_data_20261010_142313",
    "robot_data_20261010_150438", "robot_data_20261010_150501", "robot_data_20261010_154207",
    "robot_data_20261010_160648", "robot_data_20261010_164012", "robot_data_20261010_175849",
    "robot_data_20261010_170253", "robot_data_20261010_170313", "robot_data_20261010_170332",
    "robot_data_20261010_170436", "robot_data_20261010_180828", "robot_data_20261010_182510",
    "robot_data_20261010_182619", "robot_data_20261010_182641", "robot_data_20261010_182700",
    "robot_data_20261010_182740", "robot_data_20261010_182759", "robot_data_20261010_182835",
    "robot_data_20261010_182854", "robot_data_20261010_182914", "robot_data_20261010_182934",
    "robot_data_20261010_182952", "robot_data_20261010_183011", "robot_data_20261010_183031",
    "robot_data_20261010_183050", "robot_data_20261010_183109", "robot_data_20261010_183130",
    "robot_data_20261010_183147", "robot_data_20261010_183210", "robot_data_20261010_183234",
    "robot_data_20261010_183257", "robot_data_20261010_183318", "robot_data_20261010_183337",
    "robot_data_20261010_183356", "robot_data_20261010_183419", "robot_data_20261010_183439",
    "robot_data_20261010_183501", "robot_data_20261010_183520", "robot_data_20261010_183540",
    "robot_data_20261010_183559", "robot_data_20261010_183620", "robot_data_20261010_183638",
    "robot_data_20261010_183715", "robot_data_20261010_183733", "robot_data_20261010_183810",
    "robot_data_20261010_183831", "robot_data_20261010_183851", "robot_data_20261010_183911",
    "robot_data_20261010_183931", "robot_data_20261010_183949", "robot_data_20261010_184008",
    "robot_data_20261010_184046", "robot_data_20261010_184107", "robot_data_20261010_184125",
    "robot_data_20261010_194919", "robot_data_20261010_195042", "robot_data_20261010_195224",
]


def locate_source(doc_id, ep_id):
    """定位源 HDF5（兼容 origin/home_sampled 双根 + hdf5/ 子目录 + 双 .hdf5.hdf5 后缀）。"""
    roots = [Path(p) / doc_id for _, p in config.DOC_SOURCE_ROOTS]
    for root in roots:
        for sub in ("hdf5", ""):
            d = root / sub if sub else root
            if not d.exists():
                continue
            for name in (f"{ep_id}.hdf5.hdf5", f"{ep_id}.hdf5", f"{ep_id}.HDF5", f"{ep_id}.h5"):
                p = d / name
                if p.exists():
                    return p
            hits = [p for p in d.glob(f"{ep_id}.*") if p.is_file()]
            if hits:
                return hits[0]
    h = qc_cleanup.locate_hdf5(doc_id, ep_id)
    return Path(h) if h else None


def _eid_of(it):
    """从 episodes.json 的元素里取 episode_id 字符串（兼容 dict/list/各类字段名）。"""
    if isinstance(it, dict):
        return it.get("episode_id") or it.get("id") or it.get("episode_id_str") or ""
    return str(it)


def _build_target(args):
    """构建目标 id 集合：EPISODES ∪ --ids ∪ --ids-file。"""
    target = set(EPISODES)
    if args.ids:
        for x in re.split(r"[,\s]+", args.ids.strip()):
            if x:
                target.add(x)
    if args.ids_file:
        fp = Path(args.ids_file)
        if fp.exists():
            for line in fp.read_text(encoding="utf-8").splitlines():
                x = line.strip()
                if x and not x.startswith("#"):
                    target.add(x)
    return target


def _analyze_index(episodes_json, keyframes_dir, json_dir, label_inject_dir, outcome_fail_dir, target, apply):
    """分析并（apply 时）删除 episodes.json 里「episode_id ∈ target」的索引条目 + 其残留 4 类 json。

    返回删除的条目数；dry-run 仅计数+打印，不落盘。
    """
    if not episodes_json.exists():
        print("    [跳过] episodes.json 不存在")
        return 0
    d = json.loads(episodes_json.read_text(encoding="utf-8"))
    eps = d.get("episodes", [])
    if not isinstance(eps, list):
        print(f"    [跳过] episodes 字段类型异常: {type(eps).__name__}（非 list）")
        return 0

    before = len(eps)
    keep = []
    removed = []  # (item, eid)
    for it in eps:
        eid = _eid_of(it)
        if eid in target:
            removed.append((it, eid))
        else:
            keep.append(it)

    n = len(removed)
    # target 命中对账：哪些 target id 在索引里根本找不到（应 = 已清 51）
    found_eids = {_eid_of(it) for it in eps}
    missing = sorted(target - found_eids)
    if len(missing) == 51:
        print(f"    [对账] target 未命中 = {len(missing)}（= 已清 51，符合预期）")
    else:
        print(f"    [异常] target 未命中 = {len(missing)}（预期 51）")
        for m in missing:
            print(f"       (missing) {m}")
    # 关联 4 类 json（按真实 episode_id 命名）
    jrem = 0
    for it, eid in removed:
        for dd in (keyframes_dir, json_dir, label_inject_dir, outcome_fail_dir):
            p = dd / f"{eid}.json"
            if p.exists():
                jrem += 1
                if apply:
                    p.unlink()

    print(f"    命中索引条目（episode_id ∈ target）= {n}（预期 15）")
    for it, eid in removed:
        print(f"       - {eid}")
    print(f"    关联 4 类 json 文件 = {jrem} 个"
          + ("" if apply else "（DRY-RUN 仅计数，不删）"))

    if apply:
        d["episodes"] = keep
        episodes_json.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"    episodes 类型=list；条目 {before} → {before - n}（删 {n}）")
    else:
        print(f"    [DRY-RUN] 将删除 {n} 条索引 + {jrem} 个 json；确认无误后加 --apply")

    target_final = before - n
    print(f"    [对账] 目标：最终 {target_final} 条（原 {before} − 已清 {n}）")
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="真正删除/移动；默认 DRY-RUN 只分析+列绝对路径，不落盘")
    ap.add_argument("--ids", type=str, default="",
                    help="空格/逗号分隔的额外 episode_id（覆盖/补充 EPISODES）")
    ap.add_argument("--ids-file", type=str, default="",
                    help="每行一个 episode_id 的文件路径")
    args = ap.parse_args()
    apply = args.apply
    target = _build_target(args)

    qc = Path(config.SMB_QUALITY_CHECK)
    inj_base = Path(config.SMB_ORIGIN).parent          # embodiment_data
    label_inject_dir = inj_base / "label_inject" / DOC / "label"
    keyframes_dir = qc / "Keyframes" / DOC
    json_dir = qc / "json" / DOC
    outcome_fail_dir = qc / "outcome" / DOC / "不合格"
    episodes_json = Path(config.DOCUMENTS_DIR) / DOC / "episodes.json"

    print(f"=== 文档 {DOC} | 目标 id 集合大小 = {len(target)} ===")
    print(f"[源根] DOC_SOURCE_ROOTS={[p for _, p in config.DOC_SOURCE_ROOTS]}")
    print(f"[索引] {episodes_json}")
    print(f"[json] {json_dir}")
    print(f"[Keyframes] {keyframes_dir}")
    print(f"[label_inject] {label_inject_dir}")
    print(f"[outcome不合格] {outcome_fail_dir}")

    print("\n>>> [3/3] 分析 episodes.json 索引条目（episode_id ∈ target 精确匹配）")
    n = _analyze_index(episodes_json, keyframes_dir, json_dir,
                       label_inject_dir, outcome_fail_dir, target, apply=apply)

    if not apply:
        print("\n[DRY-RUN] 未落盘。请确认上面「命中索引条目」= 15 后，再加 --apply 执行。")
        print("  注意：--apply 会真正删索引+json，且批量删/移 SMB 前必须先停 8000 站（含 watchdog）！")
        return

    # ============ APPLY 专属：源 HDF5 + 视频目录移入 .qc_trash ============
    print("\n>>> [1/3] 源 HDF5 + 视频目录 移入 .qc_trash（复用 qc_cleanup，可还原）")
    ids = [(DOC, ep) for ep in target]
    rep = qc_cleanup.delete_items(ids, also_episodes=True)
    print(f"    delete_items: deleted={rep['deleted']} dirs={rep.get('deleted_dirs',0)}"
          f" skipped={rep['skipped']} errors={len(rep['errors'])}")
    for it in rep["items"]:
        if it.get("status") != "deleted":
            print(f"    [!] {it['episode_id']}: {it.get('status')} {it.get('error','')}")

    print("\n>>> [2/3] 删除四类 json 产物（Keyframes / json / label_inject / outcome不合格）")
    removed = 0
    for ep in target:
        for d in (keyframes_dir, json_dir, label_inject_dir, outcome_fail_dir):
            p = d / f"{ep}.json"
            if p.exists():
                p.unlink()
                removed += 1
    print(f"    已删 json 产物 {removed} 个")

    print("\n完成。收工核验建议（四数对账）：")
    print("  源HDF5数 == quality_check/json 标注数 == Keyframes 数 == episodes.json['episodes'] 数")
    print("  本文档清理后应均为 616 条（原 682 − 66）。")


if __name__ == "__main__":
    main()
