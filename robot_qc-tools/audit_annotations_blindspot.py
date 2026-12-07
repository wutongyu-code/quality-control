#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Task#7 历史标注审计（只读，绝不修改任何文件）。

目标：扫 documents/<doc>/annotations.json（哪些 episode 有人工标注）
     + Keyframes/<doc>/<ep>.json（每篇的 valid_segment 原始帧区间），
     把 valid_segment 中 start < jstart_cam 的片段标为「关节盲区标注」——
     即标注声称有效的片段，其起点落在相机首帧之前（相机没拍到，属盲区）。

设计原则（取证不猜）：
  - 目录走 config（SMB_QUALITY_CHECK / DOCUMENTS_DIR），与现有脚本同一把尺子；
  - jstart_cam 字段名可经 --jstart-field 覆盖；找不到时只列出该 episode 真实字段并跳过，
    绝不猜测数值、绝不误标；
  - --inspect 模式只读 dump 真实结构，用于上线前确认 schema。

用法：
  python3 audit_annotations_blindspot.py --inspect                 # 只读：dump 首个含标注 doc 的结构
  python3 audit_annotations_blindspot.py --inspect --doc <doc_id>  # 只读：指定 doc
  python3 audit_annotations_blindspot.py                           # 审计全部含 annotations.json 的 doc
  python3 audit_annotations_blindspot.py --doc <doc_id>            # 只审计某 doc
  python3 audit_annotations_blindspot.py --jstart-field <字段名>  # jstart_cam 字段名不同时手动指定
"""
import sys, os, json, glob, argparse

# 注入后端 config（提供 DOCUMENTS_DIR / SMB_QUALITY_CHECK 真实路径）
MUQC = os.path.expanduser("~/robot_qc/multi_user_qc")
if os.path.isdir(MUQC):
    sys.path.insert(0, MUQC)


def get_cfg():
    try:
        import config
        return config
    except Exception as e:
        print("[warn] import config 失败：%s（将回退到默认路径）" % e, file=sys.stderr)
        return None


def load_json(p):
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def find_keyframes_dir(cfg, doc_id):
    candidates = []
    if cfg and hasattr(cfg, "SMB_QUALITY_CHECK"):
        candidates.append(os.path.join(cfg.SMB_QUALITY_CHECK, "Keyframes", doc_id))
    if cfg and hasattr(cfg, "QUALITY_CHECK_ROOT"):
        candidates.append(os.path.join(cfg.QUALITY_CHECK_ROOT, "Keyframes", doc_id))
    candidates.append(os.path.join(os.path.expanduser("~/robot_qc"), "quality_check", "Keyframes", doc_id))
    for c in candidates:
        if os.path.isdir(c):
            return c
    return None


def find_docs_dir(cfg):
    if cfg and hasattr(cfg, "DOCUMENTS_DIR"):
        return cfg.DOCUMENTS_DIR
    return os.path.expanduser("~/robot_qc/documents")


def ann_keys(ann):
    """从 annotations.json 取出「被人工标注的 episode_id 集合」。"""
    if isinstance(ann, dict):
        return set(ann.keys())
    if isinstance(ann, list):
        return set(x.get("episode_id") for x in ann if isinstance(x, dict) and "episode_id" in x)
    return set()


def inspect(doc_id, cfg, docs_dir):
    print("\n########## INSPECT doc=%s ##########" % doc_id)
    if cfg:
        for a in ("DOCUMENTS_DIR", "SMB_QUALITY_CHECK", "QUALITY_CHECK_ROOT"):
            if hasattr(cfg, a):
                print("  config.%s = %r" % (a, getattr(cfg, a)))
    ann_path = os.path.join(docs_dir, doc_id, "annotations.json")
    print("=== annotations.json: %s (exists=%s)" % (ann_path, os.path.exists(ann_path)))
    if os.path.exists(ann_path):
        ann = load_json(ann_path)
        print("  type=%s" % type(ann).__name__)
        if isinstance(ann, dict):
            print("  keys(count=%d): %s" % (len(ann), list(ann.keys())[:5]))
            k0 = next(iter(ann))
            print("  sample[%s] = %s" % (k0, json.dumps(ann[k0], ensure_ascii=False)[:400]))
        elif isinstance(ann, list):
            print("  len=%d sample=%s" % (len(ann), json.dumps(ann[0], ensure_ascii=False)[:400]))

    kf = find_keyframes_dir(cfg, doc_id)
    print("=== Keyframes dir: %s (found=%s)" % (kf, kf is not None))
    if kf:
        eps = sorted(glob.glob(os.path.join(kf, "*.json")))[:2]
        for epf in eps:
            kfj = load_json(epf)
            print("  --- sample: %s" % os.path.basename(epf))
            print("      type=%s" % type(kfj).__name__)
            if isinstance(kfj, dict):
                print("      keys: %s" % list(kfj.keys()))
                if "valid_segment" in kfj:
                    print("      valid_segment = %s" % json.dumps(kfj["valid_segment"], ensure_ascii=False)[:400])
                else:
                    print("      (无 valid_segment；全量: %s)" % json.dumps(kfj, ensure_ascii=False)[:500])

    ep_path = os.path.join(docs_dir, doc_id, "episodes.json")
    print("=== episodes.json: %s (exists=%s)" % (ep_path, os.path.exists(ep_path)))
    if os.path.exists(ep_path):
        ep = load_json(ep_path)
        if isinstance(ep, dict):
            print("  top keys: %s" % list(ep.keys()))
            arr = ep.get("episodes") if isinstance(ep.get("episodes"), list) else None
            if arr:
                print("  episode[0] keys: %s" % list(arr[0].keys()))
                blob = json.dumps(arr[0])
                for cand in ("jstart_cam", "cstart_joint", "camera_start", "joint_start",
                             "cam_offset", "start_offset", "camera_start_frame"):
                    print("    contains '%s': %s" % (cand, cand in blob))
                print("  episode[0] = %s" % json.dumps(arr[0], ensure_ascii=False)[:500])


def audit(doc_id, cfg, docs_dir, jstart_field):
    ann_path = os.path.join(docs_dir, doc_id, "annotations.json")
    if not os.path.exists(ann_path):
        return  # 该 doc 无人工标注，跳过
    ann = load_json(ann_path)
    annotated = ann_keys(ann)
    if not annotated:
        print("  [skip] %s : annotations.json 无可用 episode_id" % doc_id)
        return

    ep_path = os.path.join(docs_dir, doc_id, "episodes.json")
    ep_map = {}
    if os.path.exists(ep_path):
        ep = load_json(ep_path)
        arr = ep.get("episodes") if isinstance(ep, dict) and isinstance(ep.get("episodes"), list) else \
              (ep if isinstance(ep, list) else [])
        for e in arr:
            if isinstance(e, dict) and "episode_id" in e:
                ep_map[e["episode_id"]] = e

    kf = find_keyframes_dir(cfg, doc_id)
    if not kf:
        print("[skip] %s : 找不到 Keyframes 目录" % doc_id)
        return
    kf_files = sorted(glob.glob(os.path.join(kf, "*.json")))
    print("\n### doc=%s : 标注 episode=%d 个, Keyframes=%d 个" % (doc_id, len(annotated), len(kf_files)))

    flagged = 0
    missing_field = set()
    for kfp in kf_files:
        ep_id = os.path.splitext(os.path.basename(kfp))[0]
        if ep_id not in annotated:
            continue  # 只审计有人工标注的 episode
        try:
            kfj = load_json(kfp)
        except Exception as e:
            print("  [err] %s : %s" % (ep_id, e))
            continue
        vs = kfj.get("valid_segment") if isinstance(kfj, dict) else None
        if not vs:
            continue
        em = ep_map.get(ep_id, {})
        jstart = em.get(jstart_field) if isinstance(em, dict) else None
        if jstart is None:
            missing_field.add(ep_id)
            continue
        for seg in vs:
            s = seg.get("start")
            e = seg.get("end")
            if s is None:
                continue
            if s < jstart:
                flagged += 1
                print("  [盲区] %s valid_segment start=%s < jstart_cam=%s (end=%s)" % (ep_id, s, jstart, e))
    if missing_field:
        sample = sorted(missing_field)[:3]
        ep0 = ep_map.get(sample[0], {}) if sample else {}
        print("  [warn] %d 个 episode 未找到字段 '%s'（如 %s 的真实字段: %s）——用 --jstart-field 指定，或确认该字段来源"
              % (len(missing_field), jstart_field, sample[0], list(ep0.keys())[:12]))
    if flagged == 0 and not missing_field:
        print("  -> 无关节盲区标注")


def main():
    ap = argparse.ArgumentParser(description="Task#7 只读标注审计：valid_segment 起点落在相机盲区的标注")
    ap.add_argument("--doc", help="只审计/检视某个 doc_id")
    ap.add_argument("--inspect", action="store_true", help="只读 dump 结构，不审计")
    ap.add_argument("--jstart-field", default="jstart_cam", help="episode 中相机起始帧字段名（默认 jstart_cam）")
    args = ap.parse_args()

    cfg = get_cfg()
    docs_dir = find_docs_dir(cfg)
    if not os.path.isdir(docs_dir):
        print("[fatal] documents 目录不存在: %s" % docs_dir)
        sys.exit(1)

    if args.doc:
        docs = [args.doc]
    else:
        docs = sorted(os.path.basename(os.path.dirname(p))
                      for p in glob.glob(os.path.join(docs_dir, "*", "annotations.json")))

    if not docs:
        print("[fatal] 未找到任何含 annotations.json 的 doc（documents 目录: %s）" % docs_dir)
        sys.exit(1)

    if args.inspect:
        for d in docs:
            inspect(d, cfg, docs_dir)
        return

    for d in docs:
        audit(d, cfg, docs_dir, args.jstart_field)


if __name__ == "__main__":
    main()
