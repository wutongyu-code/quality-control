#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填 outcome JSON 的 tagged_by 字段（从 annotations.json 的权威 user 字段回源）。

场景：2026-10-09 上线 tagged_by 前，export_tasks 里已入队的任务其 meta_json 在入队时
就被冻结为「无 tagged_by」，重启后的新 worker 写出 outcome 时也就缺字段。本脚本直接
修补【已写出】的 outcome JSON：仅补充缺失/为空的项，不覆盖已存在的值。幂等。

用法（服务器 SSH，cwd 任意，脚本随 deploy 落 ~/robot_qc/multi_user_qc/）：
    python3 backfill_tagged_by.py                 # 回填全部文档
    python3 backfill_tagged_by.py <doc_id> [...]  # 只回填指定文档
    python3 backfill_tagged_by.py --dry           # 只统计、不写盘
"""
import json
import sys
from pathlib import Path

import config


def _load_annotations(doc_id):
    p = Path(config.DOCUMENTS_DIR) / doc_id / "annotations.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def backfill_doc(doc_id, dry):
    ann = _load_annotations(doc_id)
    doc_dir = Path(config.SMB_QUALITY_CHECK) / "outcome" / doc_id
    if not doc_dir.exists():
        print(f"[skip] {doc_id}: 无 outcome 目录 ({doc_dir})")
        return 0
    n = 0
    for sub in ("合格", "不合格"):
        sub_dir = doc_dir / sub
        if not sub_dir.is_dir():
            continue
        for f in sorted(sub_dir.glob("*.json")):
            if f.name == "summary.csv":
                continue
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                print(f"[err] 读取失败 {f}: {e}")
                continue
            ep = rec.get("episode_id")
            existing = rec.get("tagged_by")
            if existing:
                continue  # 已有，跳过
            user = (ann.get(ep) or {}).get("user", "") if ep else ""
            if not user:
                continue  # 无权威来源，不动
            if dry:
                print(f"[dry] {doc_id}/{sub}/{f.name} -> user={user}")
                n += 1
                continue
            rec["tagged_by"] = user
            f.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
            n += 1
    verb = "将回填" if dry else "已回填"
    print(f"[{'dry' if dry else 'ok'}] {doc_id}: {verb} {n} 个")
    return n


def main():
    args = [a for a in sys.argv[1:] if a != "--dry"]
    dry = "--dry" in sys.argv[1:]
    base = Path(config.SMB_QUALITY_CHECK) / "outcome"
    if not base.exists():
        print(f"[fatal] outcome 基目录不存在: {base}")
        sys.exit(1)
    docs = args if args else [d.name for d in sorted(base.iterdir()) if d.is_dir()]
    total = 0
    for d in docs:
        total += backfill_doc(d, dry)
    print(f"[done] 总计{'待' if dry else '已'}回填: {total}")


if __name__ == "__main__":
    main()
