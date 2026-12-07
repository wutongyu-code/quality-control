#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hide_documents.py —— 在 8000 平台文档列表隐藏/恢复指定 doc_id（只改 documents/index.json，不碰源/服务器文件）。

场景（大D 2026-09-28）：把若干已用完的 origin 文档从网站文档列表去掉，但源数据、服务器文件、
本地 documents/<doc_id>/ 目录一律不动，仅从 index.json 的 documents[] 移除对应条目。

机制：app.py list_documents() 每次请求实时读 documents/index.json（无缓存），改完即时生效，
无需重启 gunicorn。

安全（铁律）：
  - 默认 dry-run：只打印命中与将移除条数，不写盘；--apply 才执行。
  - 写盘前自动备份 index.json 为 index.json.bak.<时间戳>（同目录，可 --restore 回滚）。
  - 只移除 documents[] 中 doc_id 命中的条目，绝不碰其它字段 / 绝不碰源数据 / 绝不碰服务器文件。

用法（服务器 SSH，建议 cwd 在 quality_control/ 下；脚本内部 import config 取 DOCUMENTS_DIR）：
  python3 scripts/hide_documents.py --doc-ids "20260721_AF2A-11,20260722_AF2A-11"
  python3 scripts/hide_documents.py --from-file /tmp/rm_docs.txt          # 每行一个 doc_id
  python3 scripts/hide_documents.py --doc-ids "..." --apply                # 真正写回
  python3 scripts/hide_documents.py --restore documents/index.json.bak.20260928-182206   # 回滚
"""
import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

# 复用 config.DOCUMENTS_DIR，避免硬编码路径漂移。
# config 只做路径运算 + 按需读密钥文件，无副作用，可安全 import。
BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
try:
    sys.path.insert(0, str(BACKEND_DIR))
    from config import DOCUMENTS_DIR as _DOC
    DOCUMENTS_DIR = Path(str(_DOC))
except Exception:
    # 兜底：与 config 同表达式，确保服务器/本地都能定位
    DOCUMENTS_DIR = Path.home() / "robot_qc" / "documents"


def main():
    ap = argparse.ArgumentParser(
        description="按 doc_id 在 8000 文档列表隐藏/恢复文档（只改 index.json）")
    ap.add_argument("--doc-ids", help="逗号分隔的 doc_id 列表，如 'a,b,c'")
    ap.add_argument("--from-file", help="每行一个 doc_id 的文本文件")
    ap.add_argument("--restore", help="指定 index.json.bak.<时间戳> 文件，回滚到该备份")
    ap.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run 预览）")
    a = ap.parse_args()

    idx = DOCUMENTS_DIR / "index.json"
    if not idx.is_file():
        sys.exit("[FAIL] 找不到 index.json: %s（确认 cwd / DOCUMENTS_DIR 正确）" % idx)

    if a.restore:
        shutil.copy2(a.restore, idx)
        data = json.loads(idx.read_text(encoding="utf-8"))
        print("[restore] 已从 %s 还原；当前文档总数 = %d" % (a.restore, len(data.get("documents", []))))
        return

    rm = set()
    if a.doc_ids:
        rm |= {x.strip() for x in a.doc_ids.split(",") if x.strip()}
    if a.from_file:
        rm |= {l.strip() for l in Path(a.from_file).read_text(encoding="utf-8").splitlines() if l.strip()}
    if not rm:
        sys.exit("[FAIL] 必须给 --doc-ids 或 --from-file（或 --restore）")

    data = json.loads(idx.read_text(encoding="utf-8"))
    docs = data.get("documents", [])
    hit = [d.get("doc_id") for d in docs if d.get("doc_id") in rm]
    print("[current] 文档总数 = %d；将移除命中 = %d" % (len(docs), len(hit)))
    print("  命中 doc_id:", hit)

    if not a.apply:
        print("[dry-run] 未写回。确认无误后加 --apply 真正执行；可 --restore 任意 .bak 回滚。")
        return

    # 写盘前备份（可恢复）
    bak = idx.with_name("index.json.bak.%s" % datetime.now().strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(idx, bak)
    kept = [d for d in docs if d.get("doc_id") not in rm]
    data["documents"] = kept
    idx.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    residual = [d.get("doc_id") for d in kept if d.get("doc_id") in rm]
    print("[apply] 已备份 %s" % bak)
    print("  移除 %d 条 → 剩余 %d 条；残留(应为空) = %s" % (len(docs) - len(kept), len(kept), residual))


if __name__ == "__main__":
    main()
