#!/usr/bin/env python3
"""reset_doc_annotations.py — 只打回【单个文档】的标注（返回未标注/待判定）。

用法（在服务器 multi_user_qc 目录执行，cwd = /home/lijingjun/robot_qc/multi_user_qc）：
  # 1) 预览（只读，看清会改什么）
  python3 reset_doc_annotations.py --doc 20260903_AF3A-5_open_door_dagger
  # 2) 确认无误后真正清空标注（UI 回到未标注）
  python3 reset_doc_annotations.py --doc 20260903_AF3A-5_open_door_dagger --apply
  # 3) 一并清掉 SMB 导出（清理页归零）+ sqlite 导出队列（防重启重放写回 outcome）
  python3 reset_doc_annotations.py --doc 20260903_AF3A-5_open_door_dagger --clean-smb --apply

打回 = 让这批数据全部回到「未标注」，由人工重新质检。具体动作：
  1) 本地 multi_user_qc/documents/<doc>/annotations.json -> 清空所有条目
     （label 空 = UI 显示「未标注」；sqlite 不存标注本身，只存导出任务队列）
  2) --clean-smb：删 SMB outcome/<doc>/合格|不合格/ 与 raw/<doc>/（清理页数据源归零）
  3) 清 sqlite export_tasks 中该 doc 的残留任务（防 gunicorn 重启后 reset_stale 重放把 outcome 又写回去）
  4) 删 /tmp/qc_failed_cache.json（清理页缓存，5 分钟内自愈，可删可不删）

可恢复性：源 HDF5 数据完全不动；仅 QC 判定结果被移除（正是打回目的），重新质检会重新生成
annotations.json / outcome / export_tasks。所以"打回"本身不丢源数据，但已写的判定会丢失（符合预期）。

默认 dry-run，加 --apply 才落盘。
"""
import argparse
import json
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config
import db


def _sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def main():
    ap = argparse.ArgumentParser(description="打回单个文档的标注（dry-run 默认）")
    ap.add_argument("--doc", required=True, help="文档名(精确，含日期前缀)")
    ap.add_argument("--clean-smb", action="store_true",
                    help="同时清空 SMB 导出目录（使清理页归零）+ sqlite 导出队列")
    ap.add_argument("--apply", action="store_true",
                    help="真正落盘（默认只打印预览）")
    args = ap.parse_args()

    doc_raw = args.doc
    doc_id = _sanitize(doc_raw)
    if doc_id != doc_raw:
        print(f"[warn] 文档名被 sanitize: {doc_raw!r} -> {doc_id!r}（请核对原文档名）")

    anno_path = config.DOCUMENTS_DIR / doc_id / "annotations.json"
    print(f"[doc] {doc_id}")
    print(f"[path] annotations.json = {anno_path}")

    # ---- 1. 读当前标注（证据） ----
    if not anno_path.exists():
        print("[info] 该文档没有 annotations.json（可能没标过 / 文档名不对）")
        store = {}
    else:
        try:
            store = json.loads(anno_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[error] 读取 annotations.json 失败: {e}")
            return
    if not isinstance(store, dict):
        print("[error] annotations.json 内容不是 dict，中止以免误删")
        return

    n = len(store)
    n_pass = sum(1 for v in store.values() if isinstance(v, dict) and v.get("label") == "pass")
    n_fail = sum(1 for v in store.values() if isinstance(v, dict) and v.get("label") == "fail")
    print(f"[current] 当前标注条数={n}（pass={n_pass}  fail={n_fail}）")

    if n == 0:
        print("[info] 无标注可打回，annotations.json 已是空。")
    else:
        print(f"[plan] 将清空 annotations.json（{n} 条 -> 0），UI 全部回到未标注")
        if args.apply:
            # 破坏性操作前先留备份（可恢复）
            ts = __import__("datetime").datetime.now().strftime("%Y%m%d-%H%M%S")
            bak = anno_path.with_name(f"annotations.json.bak.{ts}")
            try:
                shutil.copy2(anno_path, bak)
                print(f"  -> 已备份原标注到 {bak}")
            except Exception as e:
                print(f"  [warn] 备份失败（仍继续清空）: {e}")
            anno_path.write_text("{}", encoding="utf-8")
            print(f"  -> 已写入空 {{}}（移除 {n} 条）")

    # ---- 2. SMB outcome / raw ----
    if args.clean_smb:
        smb_root = Path(config.SMB_QUALITY_CHECK)
        to_rm = []
        for sub in ("outcome", "raw"):
            d = smb_root / sub / doc_id
            if d.exists():
                to_rm.append(d)
        cache = Path("/tmp/qc_failed_cache.json")
        if cache.exists():
            to_rm.append(cache)
        if to_rm:
            print(f"[plan] --clean-smb 将删除 {len(to_rm)} 个目录/缓存：")
            for d in to_rm:
                print(f"    - {d}")
            if args.apply:
                for d in to_rm:
                    try:
                        if d.is_dir():
                            shutil.rmtree(d)
                        else:
                            d.unlink()
                        print(f"  -> 已删 {d}")
                    except Exception as e:
                        print(f"  [warn] 删除失败 {d}: {e}")
        else:
            print("[info] --clean-smb：无 SMB 目录/缓存可清")
    else:
        print("[info] 未加 --clean-smb：SMB outcome/raw 保留（清理页仍会显示旧合格/不合格）")

    # ---- 3. sqlite export_tasks 残留（防重启重放写回 outcome） ----
    # dry-run 只统计不删除；--apply 才真正 DELETE。
    try:
        if args.apply:
            with db.get_conn() as conn:
                cur = conn.execute("DELETE FROM export_tasks WHERE doc_id=?", (doc_id,))
                deleted = cur.rowcount
                conn.commit()
            print(f"[plan] sqlite export_tasks 该 doc 残留任务={deleted}（已清，防重启重放写回 outcome）")
        else:
            with db.get_conn() as conn:
                deleted = conn.execute(
                    "SELECT COUNT(*) FROM export_tasks WHERE doc_id=?", (doc_id,)
                ).fetchone()[0]
            print(f"[plan] sqlite export_tasks 该 doc 残留任务={deleted}（dry-run 未删，--apply 时清）")
    except Exception as e:
        print(f"[warn] sqlite 清理失败（不影响标注本身）：{e}")

    if not args.apply:
        hint = "（建议同时加 --clean-smb 让清理页一并归零）" if not args.clean_smb else ""
        print(f"\n[dry-run] 以上为预览。确认无误后加 --apply 真正执行。{hint}")


if __name__ == "__main__":
    main()
