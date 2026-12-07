import sys, os, json, shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import config
import app as qcapp

DOC = "20260825_26AF3B060004"
base = Path(config.SMB_QUALITY_CHECK)

# 幂等清理：只动本 doc 的 outcome / raw（当前为空，清空无害；重跑不重复）
for sub in ("outcome", "raw"):
    d = base / sub / DOC
    if d.exists():
        shutil.rmtree(d)
        print(f"清空旧 {sub}/{DOC}")

store = qcapp.load_annotations(DOC)
eps = {e.get("episode_id"): e for e in qcapp.load_doc_episodes(DOC)}

ok = fail = skip = 0
for ep_id, ann in store.items():
    label = ann.get("label")
    if not label:
        skip += 1
        continue
    meta = eps.get(ep_id, {})
    try:
        r = qcapp._do_export(DOC, ep_id, label, ann.get("note", ""), ann.get("version", 1), meta)
        if r:
            ok += 1
        else:
            fail += 1
            print(f"  FAIL {ep_id}: _do_export 返回 False（SMB 不可达？）")
    except Exception as e:
        fail += 1
        print(f"  EXC {ep_id}: {e}")

print(f"重导出完成：ok={ok} fail={fail} skip(未标注)={skip}")
out_root = base / "outcome" / DOC
for sub in ("合格", "不合格"):
    p = out_root / sub
    n = len(list(p.glob("*.json"))) if p.exists() else 0
    print(f"  outcome/{DOC}/{sub}: {n} 个 json")
