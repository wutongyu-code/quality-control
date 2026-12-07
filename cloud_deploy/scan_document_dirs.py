# -*- coding: utf-8 -*-
"""
scan_document_dirs.py — 扫描并生成每文档的 episodes 索引

背景：
  state.json 里 216 个 collection 的 key 是【回合级 ID】（如 AF2A-11_data_1_episode120），
  每个 collection 含 1 条 episode。文档（20260724_AF2A-11 等）是更上层的组织单位。
  本脚本把 collection 归到对应文档，写出：
    documents/<doc_id>/episodes.json   —— 该文档所有 episode（含 joints）
    documents/index.json               —— 文档清单（含 n_episodes）

归属规则（可扩展）：
  1) 优先：扫描 SMB origin/<doc_id>/ 下的子目录名，作为该文档的 collection_id 集合；
  2) 兜底：任何没被归属到具体文档的 collection，统一归入 PRIMARY_DOC_ID
     （默认 20260724_AF2A-11，即当前唯一有数据的文档）。
  这样即使 SMB 未挂载/子目录不明，216 条也不会丢；后续其它文档导入后，按 origin 子目录自动归位。

用法：
  cd ~/robot_qc/cloud_deploy
  python3 scan_document_dirs.py
"""
import os
import json
import shutil
from pathlib import Path
from datetime import datetime

HERE = Path(__file__).parent

# ── 路径配置（可用环境变量覆盖） ──────────────────────────────────────────────
STATE_FILE = Path(os.environ.get("QC_STATE_FILE", str(HERE / "state.json")))
DOCUMENTS_DIR = Path(os.environ.get("DOCUMENTS_DIR", str(HERE / "documents")))

# SMB origin 根（文档按目录组织）。未挂载时跳过 origin 归属，走兜底。
_RUN_USER_DIR = f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else "/run/user/1017"
ORIGIN_BASE = Path(os.environ.get(
    "ORIGIN_BASE",
    f"{_RUN_USER_DIR}/gvfs/smb-share:server=data.local,share=data/embodiment_data/origin",
))

# 已知文档清单（origin 不可用时也至少列出这些，便于前端选择）
KNOWN_DOCS = [
    "20260721_AF2A-11",
    "20260722_AF2A-11",
    "20260723_AF2A-11",
    "20260724_AF2A-11",
    "20260727_AF2A-11",
    "20260729_AF3A-5",
]

# 兜底归属文档（当前唯一有数据的）
PRIMARY_DOC_ID = os.environ.get("PRIMARY_DOC_ID", "20260724_AF2A-11")


def _load_state():
    if not STATE_FILE.exists():
        raise SystemExit(f"[ERR] state.json 不存在: {STATE_FILE}")
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    cols = data.get("collections", {})
    print(f"已加载原系统状态文件 {STATE_FILE}，含 {len(cols)} 个 collection")
    return cols


def _episode_record(col_id, col, ep):
    """拼装一条 episode 记录（含前端所需字段 + joints）。"""
    return {
        "collection_id": col_id,
        "episode_id": ep.get("episode_id"),
        "collection_type": col.get("collection_type"),
        "collection_type_zh": col.get("collection_type_zh"),
        "device_id": col.get("device_id"),
        "device_name": col.get("device_name"),
        "collector": col.get("collector"),
        "start_time": col.get("start_time"),
        "end_time": col.get("end_time"),
        "num_frames": ep.get("num_frames"),
        "duration_s": ep.get("duration_s"),
        "hz": ep.get("hz"),
        "label": ep.get("label", ""),
        "note": ep.get("note", ""),
        "_manual_label": ep.get("_manual_label", False),
        "_imported": ep.get("_imported", False),
        # 视频：交由后端 /api/video 按需解析（import_offline.get_video_path），
        # 这里保留离线导入时可能写入的 _video_* 作为提示。
        "_video_merged": ep.get("_video_merged"),
        "_video_left": ep.get("_video_left"),
        "_video_right": ep.get("_video_right"),
        "joints": ep.get("joints", []),
    }


def _detect_docs_from_origin():
    """从 SMB origin 目录探测文档清单。"""
    docs = []
    if ORIGIN_BASE.exists():
        for p in sorted(ORIGIN_BASE.iterdir()):
            if p.is_dir():
                docs.append(p.name)
    return docs


def main():
    cols = _load_state()

    # 1) 文档清单：origin 探测优先，否则用已知清单
    docs = _detect_docs_from_origin()
    if not docs:
        docs = list(KNOWN_DOCS)
        print(f"[INFO] SMB origin 未挂载或为空，使用已知文档清单（{len(docs)} 个）")
    else:
        print(f"[INFO] 从 SMB origin 探测到 {len(docs)} 个文档")

    # 2) 各文档的 collection_id 集合（来自 origin 子目录名）
    doc_collections = {d: set() for d in docs}
    for d in docs:
        op = ORIGIN_BASE / d
        if op.exists():
            for sub in op.iterdir():
                if sub.is_dir():
                    doc_collections[d].add(sub.name)

    # 3) 归属：先按 origin 子目录；剩余未归属的 → PRIMARY_DOC_ID
    assigned = set()
    docs_episodes = {d: [] for d in docs}
    for d in docs:
        cids = doc_collections[d]
        for cid in cids:
            if cid in cols and cid not in assigned:
                col = cols[cid]
                for ep in col.get("episodes", []):
                    docs_episodes[d].append(_episode_record(cid, col, ep))
                assigned.add(cid)

    unassigned = [c for c in cols if c not in assigned]
    if unassigned:
        print(f"[INFO] {len(unassigned)} 个 collection 未按 origin 归属，归入兜底文档 {PRIMARY_DOC_ID}")
        target = docs_episodes.setdefault(PRIMARY_DOC_ID, [])
        if PRIMARY_DOC_ID not in docs:
            docs.append(PRIMARY_DOC_ID)
        for cid in unassigned:
            col = cols[cid]
            for ep in col.get("episodes", []):
                target.append(_episode_record(cid, col, ep))
            assigned.add(cid)

    # 4) 写出
    DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
    index_docs = []
    for d in docs:
        eps = docs_episodes.get(d, [])
        ddir = DOCUMENTS_DIR / d
        ddir.mkdir(parents=True, exist_ok=True)
        (ddir / "episodes.json").write_text(
            json.dumps({"doc_id": d, "episodes": eps}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        # 统计各 type 数量（供列表展示）
        type_count = {}
        for ep in eps:
            t = ep.get("collection_type_zh") or ep.get("collection_type") or "未知"
            type_count[t] = type_count.get(t, 0) + 1
        index_docs.append({
            "doc_id": d,
            "origin_path": str(ORIGIN_BASE / d),
            "n_episodes": len(eps),
            "by_type": type_count,
        })
        if eps:
            print(f"  文档 {d}: {len(eps)} 条 episode")

    (DOCUMENTS_DIR / "index.json").write_text(
        json.dumps({
            "scanned_at": datetime.now().isoformat(timespec="seconds"),
            "documents": index_docs,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    total = sum(d["n_episodes"] for d in index_docs)
    n_with = sum(1 for d in index_docs if d["n_episodes"] > 0)
    print(f"扫描完成：共 {len(index_docs)} 个文档，{total} 条 episodes（其中有数据 {n_with} 个）")
    print(f"索引已写入 {DOCUMENTS_DIR / 'index.json'}")


if __name__ == "__main__":
    main()
