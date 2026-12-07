#!/usr/bin/env python3
"""reset_annotations.py — 标注状态重置工具（草稿，待大D 在服务器执行）。

背景（已读代码确认）：
  · 标注有两套存储：
      1) 本地：multi_user_qc/documents/<doc>/annotations.json
         → 标注 UI 读它；label 空 = 「待判定/待标注」。
      2) SMB 导出：SMB_QUALITY_CHECK/outcome/<doc>/合格|不合格/<ep>.json
                    + summary.csv + raw/<doc>/*.csv
         → 「清理不合格 HDF5」管理页(qc_cleanup.list_bad)读它。
  · 压测脚本 locustfile.py 自动提交 note="locust压测自动标注"、user="locust_*"，
    同时污染上述两套存储。

两种模式：
  --mode full         清空所有 annotations.json（全部回到「待标注/待判定」），
                      压测自动标注随之被清。
  --mode strip-locust 仅移除压测自动标注，保留人工真实标注。

可选附加（默认 dry-run，需 --apply 才真执行）：
  --clean-smb   清空 SMB 导出目录 outcome/<doc>/合格|不合格/ 与 raw/<doc>/，
                并删除清理页缓存 /tmp/qc_failed_cache.json，
                使「清理不合格」页与本地标注同步归零。
                （注意：这会清掉老板 Excel 的数据源，请确认确需重标再开。）

安全：默认只打印将要做什么（dry-run），加 --apply 才落盘。
"""
import argparse
import json
import shutil
from pathlib import Path

import config


def is_locust(entry: dict) -> bool:
    if not isinstance(entry, dict):
        return False
    user = entry.get("user") or ""
    note = entry.get("note") or ""
    return user.startswith("locust") or "locust压测自动标注" in note


def main():
    ap = argparse.ArgumentParser(description="标注状态重置（dry-run 默认）")
    ap.add_argument("--mode", choices=["full", "strip-locust"], default="full",
                    help="full=全部待标注; strip-locust=仅删压测标注")
    ap.add_argument("--clean-smb", action="store_true",
                    help="同时清空 SMB 导出目录（使清理页归零）")
    ap.add_argument("--apply", action="store_true",
                    help="真正落盘（默认只打印预览）")
    args = ap.parse_args()

    docs_dir = config.DOCUMENTS_DIR
    print(f"[reset] DOCUMENTS_DIR = {docs_dir}")
    changed_docs = 0
    total_removed = 0

    for anno in sorted(docs_dir.rglob("annotations.json")):
        doc_id = anno.parent.name
        try:
            data = json.loads(anno.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if not isinstance(data, dict):
            continue

        if args.mode == "full":
            removed = list(data.keys())
            new_data = {}
        else:  # strip-locust
            removed = [k for k, v in data.items() if is_locust(v)]
            new_data = {k: v for k, v in data.items() if not is_locust(v)}

        if removed:
            changed_docs += 1
            total_removed += len(removed)
            tag = "全部" if args.mode == "full" else "压测"
            print(f"  {doc_id}: 将移除 {len(removed)} 条（{tag}标注）")
            if args.apply:
                anno.write_text(json.dumps(new_data, ensure_ascii=False, indent=2),
                                encoding="utf-8")
                print(f"    -> 已写入（剩 {len(new_data)} 条）")
        else:
            print(f"  {doc_id}: 无相关标注，跳过")

    print(f"[reset] 涉及改动文档数: {changed_docs}，共移除标注 {total_removed} 条")

    if args.clean_smb:
        smb_root = Path(config.SMB_QUALITY_CHECK)
        outcome_root = smb_root / "outcome"
        raw_root = smb_root / "raw"
        cache = Path("/tmp/qc_failed_cache.json")
        dirs_to_rm = []
        if outcome_root.exists():
            for doc_dir in outcome_root.iterdir():
                if not doc_dir.is_dir():
                    continue
                for sub in ("合格", "不合格"):
                    d = doc_dir / sub
                    if d.is_dir():
                        dirs_to_rm.append(d)
                rdoc = raw_root / doc_dir.name
                if rdoc.is_dir():
                    dirs_to_rm.append(rdoc)
        if cache.exists():
            dirs_to_rm.append(cache)

        print(f"[reset] SMB 导出将清除 {len(dirs_to_rm)} 个目录/缓存"
              + ("" if args.apply else "  [dry-run]"))
        for d in dirs_to_rm:
            print(f"    - {d}")
        if args.apply:
            for d in dirs_to_rm:
                try:
                    if d.is_dir():
                        shutil.rmtree(d)
                    else:
                        d.unlink()
                except Exception as e:
                    print(f"    删除失败 {d}: {e}")
            print("  -> SMB 导出已清空；清理页将重新扫描（重启 gunicorn 可立即生效，"
                  "否则最多等 5 分钟缓存过期）")

    if not args.apply:
        print("\n[reset] 以上为 dry-run 预览。确认无误后加 --apply 真正执行。")


if __name__ == "__main__":
    main()
