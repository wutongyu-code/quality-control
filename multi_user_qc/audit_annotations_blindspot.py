#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Task#7 历史标注审计（只读，绝不修改任何文件）。

目标：扫 documents/<doc>/annotations.json（哪些 episode 有人工标注）
     + Keyframes/<doc>/<ep>.json（每篇的 valid_segment 原始帧区间），
     把 valid_segment 落在「相机覆盖边界之外」的片段标为「关节盲区标注」——
     即标注声称有效的片段，其帧区间超出了相机实际拍到的范围
     （视频没拍到，标注无法用画面核验，属盲区）。

为何不用原假设的 jstart_cam 字段？
  --inspect 实测证明 episodes.json 里根本不存在 jstart_cam / cstart_joint /
     camera_start / cam_offset / start_offset / camera_start_frame 任何一个
     候选字段（全部 False）。原 Task#7 设想的字段从未被持久化。
     另外 Keyframes JSON 里的 frame_base 只是「帧编号基」(0=0-based)，
     不是相机偏移（见 app.py:1752、trim_hdf5_by_keyframes.py:139），恒为 0，
     不能当阈值。

证据驱动的边界（C4 约定：视频作主时钟，valid_segment 存关节 0-based 帧）：
  camera_num_frames = 相机帧数（0-based 索引 0 .. camera_num_frames-1）
  => 相机覆盖边界 cam_count = camera_num_frames
  盲区判定：
    valid_segment.end   >= cam_count  -> 段尾超出相机覆盖  (疑似盲区)
    valid_segment.start >= cam_count  -> 整段在相机之外    (盲区)
  若 episode 缺 camera_num_frames，则用 camera_duration_s * hz 估算边界。
  --jstart-field <字段名> 仍可作为手动覆盖：若该字段存在于 episode，
     直接取其值作为相机覆盖边界（原始帧号），优先级高于自动推导。

设计原则（取证不猜）：
  - 目录走 config（SMB_QUALITY_CHECK / DOCUMENTS_DIR），与现有脚本同一把尺子；
  - 所有字段缺失时只列出真实字段并跳过，绝不猜测数值、绝不误标；
  - --inspect 模式只读 dump 真实结构，用于上线前确认 schema。

用法：
  python3 audit_annotations_blindspot.py --inspect                 # 只读：dump 首个含标注 doc 的结构
  python3 audit_annotations_blindspot.py --inspect --doc <doc_id>  # 只读：指定 doc
  python3 audit_annotations_blindspot.py                           # 审计全部含 annotations.json 的 doc
  python3 audit_annotations_blindspot.py --doc <doc_id>            # 只审计某 doc
  python3 audit_annotations_blindspot.py --jstart-field <字段名>  # 手动指定相机边界字段（若存在）
"""
import sys, os, json, glob, argparse

# 注入后端 config（提供 DOCUMENTS_DIR / SMB_QUALITY_CHECK 真实路径）。
# 不硬依赖 qc_paths（该模块仅本地 scripts/ 有、服务器 multi_user_qc/ 平铺部署里不存在）：
# 优先在脚本同目录/已知部署位置里找含 config.py 的目录；找不到再回退 qc_paths；
# 再不行用默认路径（~/robot_qc/documents）。config 拿到后路径即与现有脚本同一把尺子。
HERE = os.path.dirname(os.path.abspath(__file__))


def _resolve_muqc():
    cands = [
        HERE,
        os.path.expanduser("~/robot_qc/multi_user_qc"),
        os.path.expanduser("~/lzh/quality_control/multi_user_qc"),
    ]
    for c in cands:
        if os.path.isfile(os.path.join(c, "config.py")):
            return c
    try:
        import qc_paths
        return str(qc_paths.resolve_multi_user_qc())
    except Exception:
        return HERE


MUQC = _resolve_muqc()
if MUQC and os.path.isdir(MUQC):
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


def derive_cam_count(ep):
    """返回相机覆盖边界（关节 0-based 帧数，即索引 0..cam_count-1 为相机覆盖）。
    优先用 camera_num_frames；缺失则用 camera_duration_s * hz 估算。
    返回 (cam_count, source_str) 或 (None, reason)。"""
    if not isinstance(ep, dict):
        return None, "episode 非 dict"
    if "camera_num_frames" in ep and ep["camera_num_frames"] is not None:
        try:
            return int(ep["camera_num_frames"]), "camera_num_frames"
        except Exception:
            pass
    dur = ep.get("camera_duration_s")
    hz = ep.get("hz")
    if dur is not None and hz is not None:
        try:
            return int(round(float(dur) * float(hz))), "camera_duration_s*hz"
        except Exception:
            pass
    return None, "缺 camera_num_frames 且无法用 camera_duration_s*hz 估算"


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
                print("      frame_base = %r (注：仅为帧编号基 0=0-based，非相机偏移)"
                      % kfj.get("frame_base"))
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
                e0 = arr[0]
                print("  episode[0] keys: %s" % list(e0.keys()))
                # 原假设的 jstart_cam 候选字段全部核查（应全 False）
                for cand in ("jstart_cam", "cstart_joint", "camera_start", "joint_start",
                             "cam_offset", "start_offset", "camera_start_frame"):
                    print("    contains '%s': %s" % (cand, cand in json.dumps(e0)))
                # 真实存在的边界相关字段
                nf = e0.get("num_frames")
                cnf = e0.get("camera_num_frames")
                dur = e0.get("camera_duration_s")
                hz = e0.get("hz")
                print("    num_frames=%s  camera_num_frames=%s  camera_duration_s=%s  hz=%s"
                      % (nf, cnf, dur, hz))
                cam_count, src = derive_cam_count(e0)
                print("    => 相机覆盖边界 cam_count=%s (来源=%s)" % (cam_count, src))
                print("  episode[0] = %s" % json.dumps(e0, ensure_ascii=False)[:500])


def audit(doc_id, cfg, docs_dir, override_field):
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
    missing_boundary = set()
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

        # 相机覆盖边界
        cam_count = None
        if override_field and isinstance(em, dict) and override_field in em and em[override_field] is not None:
            try:
                cam_count = int(em[override_field])
            except Exception:
                cam_count = None
        if cam_count is None:
            cam_count, _src = derive_cam_count(em)
        if cam_count is None:
            missing_boundary.add(ep_id)
            continue

        for seg in vs:
            s = seg.get("start")
            e = seg.get("end")
            if s is None or e is None:
                continue
            if s >= cam_count:
                flagged += 1
                print("  [盲区] %s valid_segment start=%s >= cam_count=%s (end=%s) — 整段在相机覆盖之外"
                      % (ep_id, s, cam_count, e))
            elif e >= cam_count:
                flagged += 1
                print("  [疑似盲区] %s valid_segment end=%s >= cam_count=%s (start=%s) — 段尾超出相机覆盖范围"
                      % (ep_id, e, cam_count, s))
    if missing_boundary:
        sample = sorted(missing_boundary)[:3]
        ep0 = ep_map.get(sample[0], {}) if sample else {}
        print("  [warn] %d 个 episode 无法推导相机覆盖边界（如 %s 的真实字段: %s）——检查 camera_num_frames/camera_duration_s"
              % (len(missing_boundary), sample[0], list(ep0.keys())[:12]))
    if flagged == 0 and not missing_boundary:
        print("  -> 无关节盲区标注（所有有人工标注的 valid_segment 均在相机覆盖范围内）")


def main():
    ap = argparse.ArgumentParser(description="Task#7 只读标注审计：valid_segment 落在相机覆盖边界之外的标注")
    ap.add_argument("--doc", help="只审计/检视某个 doc_id")
    ap.add_argument("--inspect", action="store_true", help="只读 dump 结构，不审计")
    ap.add_argument("--jstart-field", default=None,
                    help="可选：episode 中直接作为相机覆盖边界(关节0-based帧数)的字段名；"
                         "若存在则优先使用，否则自动由 camera_num_frames / camera_duration_s*hz 推导")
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
