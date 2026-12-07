#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""clean_orphan_episodes.py
──────────────────────────────────────────────────────────────────────────
清理「源 HDF5 已不在、但索引/Keyframes/json 镜像仍残留」的孤儿 episode，
使四数（源 == json标注 == Keyframes == 索引）重新对齐。

典型场景：平台 Cleanup 删了源 HDF5（进了 .qc_trash），但 episodes.json 条目、
Keyframes/<doc>/<ep>.json、json/<doc>/<ep>.json 没联动清理 → verify 四数 ❌。

做法（可逆，绝不 rm）：
  · Keyframes / json 镜像 的孤儿 json → 移到 <SMB_QUALITY_CHECK>/.qc_trash_orphans/<doc>/（可恢复）
  · episodes.json → 先 .bak 备份，再删该 ep 条目后写回
    （兼容 episodes 是 dict{ep_id:...} 或 list[dict] 两种格式）
  · 产物目录 <EPISODES_ROOT>/<doc>/hdf5/<ep>（若存在）→ 一并移到 trash
默认 dry-run 预览；--apply 才真执行。

孤儿 ep 必须取自 verify 输出的「索引-源 不对称」清单，不要自己猜。
用法（服务器，任意 cwd；脚本放 robot_qc-tools/ 下）：
  python3 clean_orphan_episodes.py --doc <doc> --ep robot_data_YYYYMMDD_HHMMSS
  python3 clean_orphan_episodes.py --doc <doc> --ep <ep1> --ep <ep2> --apply
──────────────────────────────────────────────────────────────────────────
"""
import argparse
import json
import shutil
import sys
import qc_paths
from pathlib import Path


def load_config():
    qc_paths.ensure_qc_on_path()  # F9 修复：健壮解析 multi_user_qc，不再硬编码 ~/robot_qc
    import config
    return config


def locate(episodes, ep):
    """返回 ('dict', key) / ('list', idx) / None。兼容 dict 与 list[dict] 两种格式。"""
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


def main():
    ap = argparse.ArgumentParser(description="清理孤儿 episode，使四数对齐（可逆，移入 trash）")
    ap.add_argument("--doc", required=True)
    ap.add_argument("--ep", action="append", required=True, help="孤儿 episode id（可多次，取自 verify 输出）")
    ap.add_argument("--qc", default=None, help="覆盖 SMB_QUALITY_CHECK")
    ap.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    a = ap.parse_args()

    try:
        cfg = load_config()
    except Exception as e:
        sys.exit("✗ 读 config 失败: %s" % e)

    base = Path(a.qc) if a.qc else Path(cfg.SMB_QUALITY_CHECK)
    docs_dir = getattr(cfg, "DOCUMENTS_DIR", None) or (Path.home() / "robot_qc/documents")
    ep_root = Path(getattr(cfg, "EPISODES_ROOT", base / "episodes"))

    kf_dir = base / "Keyframes" / a.doc
    json_dir = base / "json" / a.doc
    ep_json = Path(docs_dir) / a.doc / "episodes.json"
    trash = base / ".qc_trash_orphans" / a.doc

    print("episodes.json =", ep_json)
    print("Keyframes    =", kf_dir)
    print("json 镜像    =", json_dir)
    print("产物根       =", Path(ep_root) / a.doc / "hdf5")
    print("trash        =", trash)
    print("=" * 60)

    ep_data = json.loads(ep_json.read_text(encoding="utf-8")) if ep_json.exists() else None
    episodes = ep_data.get("episodes") if isinstance(ep_data, dict) else None

    plan = []
    for ep in a.ep:
        kf = kf_dir / (ep + ".json") if (kf_dir / (ep + ".json")).exists() else None
        jf = json_dir / (ep + ".json") if (json_dir / (ep + ".json")).exists() else None
        prod = Path(ep_root) / a.doc / "hdf5" / ep
        prod = prod if prod.exists() else None
        loc = locate(episodes, ep) if episodes is not None else None
        plan.append((ep, kf, jf, prod, loc))

    for ep, kf, jf, prod, loc in plan:
        print(f"~ {ep}:")
        print(f"    Keyframes json: {'存在' if kf else '无'}")
        print(f"    json 镜像     : {'存在' if jf else '无'}")
        print(f"    产物目录      : {'存在' if prod else '无'}")
        fmt = "dict" if (loc and loc[0] == "dict") else ("list[#%d]" % loc[1] if loc else "无")
        print(f"    episodes 条目 : {'存在(' + fmt + ',将删除)' if loc else '无'}")

    if not a.apply:
        print("\n[dry-run] 以上为待清理项。加 --apply 真正执行（JSON 移到 trash，episodes.json 先 .bak 再删条目）。")
        return

    trash.mkdir(parents=True, exist_ok=True)
    for ep, kf, jf, prod, loc in plan:
        if kf:
            shutil.move(str(kf), str(trash / (ep + ".json")))
            print(f"  [ok] 已移 Keyframes json → trash: {ep}.json")
        if jf:
            shutil.move(str(jf), str(trash / (ep + ".kf.json")))  # 避免同名冲突
            print(f"  [ok] 已移 json 镜像 → trash: {ep}.kf.json")
        if prod:
            shutil.move(str(prod), str(trash / ("hdf5_" + ep)))
            print(f"  [ok] 已移产物目录 → trash: hdf5_{ep}")
        # 重新按 id 定位：list 格式删除后索引会整体偏移，必须用当前 ep_data 重算，
        # 不能复用 plan 阶段预存的旧 idx（否则多 ep 连删会指错条目）。dict 格式按 key 不受影响。
        cur_loc = locate(ep_data["episodes"], ep) if (isinstance(ep_data, dict) and isinstance(ep_data.get("episodes"), (dict, list))) else None
        if cur_loc:
            bak = ep_json.with_suffix(".json.bak")
            if not bak.exists():
                shutil.copy(str(ep_json), str(bak))
            if cur_loc[0] == "dict":
                del ep_data["episodes"][cur_loc[1]]
            else:
                ep_data["episodes"].pop(cur_loc[1])
            ep_json.write_text(json.dumps(ep_data, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  [ok] 已从 episodes.json 删除条目 {ep}（.bak 已备份）")
        else:
            print(f"  [warn] episodes.json 中找不到 {ep}，跳过条目删除（其余清理照常）")

    print("\n[apply] 清理完成。请重跑 verify_doc.sh 确认四数对齐（应 50/50/50/50）。")
    print("  ⚠ 若平台界面还显示旧条目，重启 gunicorn 让它重读 episodes.json。")


if __name__ == "__main__":
    main()
