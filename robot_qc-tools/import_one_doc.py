#!/usr/bin/env python3
"""import_one_doc.py —— 单文档零扫描精准导入（不扫全盘）。

用法（服务器 SSH，cwd 任意，脚本随 deploy_regression_tests.sh 部署到 ~/robot_qc/robot_qc-tools/）：
  python3 import_one_doc.py --path "<文档 SMB 目录绝对路径>"
  python3 import_one_doc.py --path "..." --dry-run     # 只列出将导入的 episode，不写
  python3 import_one_doc.py --path "..." --register     # 导入并把源根登记进 config.py（将来 RESCAN 能找回）
  python3 import_one_doc.py --path "..." --force        # 强制导入 AF2A-1 测电流型号（默认跳过）

原理：
  - 复用 scan_document_dirs.extract_episode_from_hdf5 / find_hdf5_files / ensure_doc_workspace，
    只对该路径下的 HDF5 抽元数据，不碰其它源根。
  - 写 documents/<doc_id>/episodes.json（带 _source=hdf5_scan 标签，与 scanner 同 schema）。
  - 合并进现有 index.json（读→改该 doc_id 条目→写回），不重写整本，不动其它文档。
  - 不调用 scan_and_init，因此【不扫描任何其它源根】，秒级完成。

与全量 RESCAN 的区别：
  scan_document_dirs.py 的增量缓存键是「源根 mtime」（scan_and_init:283），任一源根变动即全量重扫
  所有根。本脚本绕开它做定点合并，导入单个文档时不会拖全库重扫。

⚠️ 重启：平台既有行为要求 RESCAN 后重启 gunicorn 才生效（app 可能把 index.json 缓存进内存）。
  本脚本同理，导入后请重启（见末尾命令）。
"""
import argparse
import ast
import json
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
if str(MUQC) not in sys.path:
    sys.path.insert(0, str(MUQC))

import config                     # noqa: E402
import scan_document_dirs as sd  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="单文档零扫描精准导入（合并进 index.json）")
    ap.add_argument("--path", required=True,
                    help="文档目录绝对路径，如 .../home_sampled/20260907_AF3A-5_open_door_and_push_in")
    ap.add_argument("--dry-run", action="store_true", help="只列出将导入的 episode，不写文件")
    ap.add_argument("--register", action="store_true",
                    help="把源根登记进 config.py（自定义路径时，将来 RESCAN 可找回）")
    ap.add_argument("--force", action="store_true", help="强制导入 AF2A-1 测电流型号（默认按规则跳过）")
    args = ap.parse_args()

    doc_path = Path(args.path).resolve()
    if not doc_path.is_dir():
        print(f"ERROR: 路径不是目录或不存在: {doc_path}", file=sys.stderr)
        return 2
    doc_id = doc_path.name
    if not sd.DOC_RE.match(doc_id):
        print(f"ERROR: 文档目录名不符合 YYYYMMDD_型号 规范: {doc_id}", file=sys.stderr)
        return 2

    # AF2A-1 规则（与 scanner 一致）：测电流/电量型号默认跳过
    _parts = doc_id.split("_")
    _model = _parts[1] if len(_parts) > 1 else ""
    if _model == "AF2A-1" and not args.force:
        print(f"SKIP: {doc_id} 型号段为 AF2A-1（测电流/电量数据），按规则跳过；如需导入加 --force",
              file=sys.stderr)
        return 3

    # 判定源根：若在已知 DOC_SOURCE_ROOTS 下，用真实 root_name（_h5_root 真实，离线可还原）；
    # 否则用合成根（doc 父目录），并提示 --register 以便将来 RESCAN 找回。
    root_name, root_path = None, None
    for name, p in config.DOC_SOURCE_ROOTS:
        try:
            doc_path.relative_to(p)
            root_name, root_path = name, Path(p)
            break
        except ValueError:
            continue
    if root_name is None:
        root_name = f"import_{doc_id}"
        root_path = doc_path.parent
        config.DOC_SOURCE_ROOTS = list(config.DOC_SOURCE_ROOTS) + [(root_name, root_path)]
        print(f"NOTE: 文档不在已知源根下，使用合成源根 {root_name} = {root_path}"
              f"（离线还原需 --register 登记该路径）", file=sys.stderr)

    # 抽元数据（仅该文档，含 hdf5/ 子目录递归）
    files = sd.find_hdf5_files(root_path, doc_path)
    eps = []
    for _epid, rel, _abs in files:
        rec = sd.extract_episode_from_hdf5(doc_id, rel, root_name)
        if rec:
            eps.append(rec)
    if not eps:
        print(f"ERROR: 在 {doc_path} 下（含 hdf5/ 子目录递归）未找到任何 .hdf5，请检查路径",
              file=sys.stderr)
        return 4
    eps.sort(key=lambda r: (r["start_time"] or "", r["episode_id"] or ""))

    print(f"将导入文档 {doc_id}：共 {len(eps)} 条 episode（源根 {root_name}）")
    for r in eps[:5]:
        print(f"  - {r['episode_id']}  {r['duration_s']}s  {r['num_frames']}f  "
              f"cam={r['camera_num_frames']}f  hz={r['hz']}  {r['status']}")
    if len(eps) > 5:
        print(f"  ... 其余 {len(eps) - 5} 条")

    if args.dry_run:
        print("DRY-RUN：未写入任何文件。", file=sys.stderr)
        return 0

    # 写 episodes.json（与 scanner 同 schema，带 _source=hdf5_scan 标签）
    sd.ensure_doc_workspace(doc_id)
    ep_path = config.DOCUMENTS_DIR / doc_id / "episodes.json"
    ep_path.write_text(
        json.dumps({"_source": "hdf5_scan", "doc_id": doc_id, "episodes": eps},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"已写 episodes.json: {ep_path} ({len(eps)} 条)")

    # 合并进 index.json（只改该 doc_id 条目，不重写整本）
    idx_path = config.DOCUMENTS_DIR / "index.json"
    idx = (json.loads(idx_path.read_text(encoding="utf-8"))
           if idx_path.exists() else {"scanned_at": "", "roots_mtime": {}, "documents": []})
    docs = idx.setdefault("documents", [])
    now = datetime.now().isoformat()
    entry = {"doc_id": doc_id, "n_episodes": len(eps),
             "origin_path": str(doc_path), "updated_at": now, "source": "hdf5"}
    for d in docs:
        if d.get("doc_id") == doc_id:
            d.update(entry)
            break
    else:
        docs.append(entry)
    idx["scanned_at"] = now
    # 保留既有 roots_mtime（不动 scanner 的增量缓存键）
    idx_path.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已合并进 index.json（共 {len(docs)} 个文档，本条目 n_episodes={len(eps)}）")

    # 可选：登记源根进 config.py（仅自定义路径需要）
    if args.register:
        if root_name == f"import_{doc_id}":
            _register_root(root_name, str(root_path))
        else:
            print(f"源根 {root_name} 已在 config.DOC_SOURCE_ROOTS，无需登记")
    elif root_name == f"import_{doc_id}":
        print("TIP: 文档不在已知源根下。若希望将来 RESCAN 仍能找回，重跑时加 --register"
              "（会把源根登记进 config.py）", file=sys.stderr)

    print("导入完成。若 app.py 把 index.json 缓存进内存，请重启 gunicorn 使其生效：")
    print("  pkill -f gunicorn; sleep 5; fuser -k 8000/tcp 2>/dev/null; sleep 1; "
          "setsid bash run.sh > /tmp/qc.log 2>&1 &")
    return 0


def _register_root(root_name: str, root_path_str: str):
    """把 root_path_str 作为新源根追加进 config.py（备份 + 幂等 + ast 校验）。"""
    cfg = MUQC / "config.py"
    text = cfg.read_text(encoding="utf-8")
    if root_path_str in text:
        print(f"源根已登记（config.py 含该路径），跳过写入: {root_path_str}", file=sys.stderr)
        return
    bak = cfg.with_suffix(".py.bak_import_one")
    bak.write_text(text, encoding="utf-8")
    new_line = f'\nDOC_SOURCE_ROOTS.append(("{root_name}", Path(r"{root_path_str}")))\n'
    new_text = text.rstrip() + new_line
    try:
        ast.parse(new_text)
    except SyntaxError as e:
        print(f"ERROR: 生成的 config.py 语法错误，已回滚: {e}", file=sys.stderr)
        return
    cfg.write_text(new_text, encoding="utf-8")
    print(f"已备份 config.py -> {bak.name}，并追加源根 {root_name} = {root_path_str}")
    print("注意：改完 config.py 后下次 RESCAN 会扫描该根；请把该根下只放本要导入的文档，避免误扫其它数据")


if __name__ == "__main__":
    sys.exit(main())
