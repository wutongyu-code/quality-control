#!/usr/bin/env python3
# diag_frame.py — 探查某个 doc/ep/frame 的全部标注框明细
#
# 目的：定位「某帧框数异常」的真实性质（重复框 / 低分噪声框 / 跨视角真多物）。
#   · 列出该帧每个框的 view/cls/score/source/model + 完整坐标（防御式，不会因缺字段崩）
#   · 同时读取 annotations.json 与 annotator/<ep>.json 两个来源
#   · 计算同帧内两两 IoU + 互包含率，直接判定「是否真重复」
#
# ★ schema（实测 2026-10-19）：框无 bbox 字段，坐标平铺 x1/y1/x2/y2；类别字段是 cls；
#   无 source 字段，靠 model:true 区分 AI/手动框。
#
# 用法（服务器端）：
#   python3 diag_frame.py --doc <doc_id> --ep <ep_id> --frame 200
#
# 参数：
#   --doc           文档 id
#   --ep            episode id（不含 .hdf5）
#   --frame         要探查的帧号（默认 200）
#   --documents-dir 默认 ~/robot_qc/documents

import argparse
import glob
import json
import os
from collections import defaultdict


def _get_bbox(a):
    if not isinstance(a, dict):
        return None
    bb = a.get("bbox")
    if isinstance(bb, (list, tuple)) and len(bb) == 4:
        try:
            return [float(x) for x in bb]
        except (TypeError, ValueError):
            pass
    if isinstance(bb, dict):
        try:
            return [float(bb["x1"]), float(bb["y1"]), float(bb["x2"]), float(bb["y2"])]
        except (KeyError, TypeError, ValueError):
            pass
    try:
        return [float(a["x1"]), float(a["y1"]), float(a["x2"]), float(a["y2"])]
    except (KeyError, TypeError, ValueError):
        return None


def _area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _iou(a, b):
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    u = _area(a) + _area(b) - inter
    return inter / u if u > 0 else 0.0


def _contain(a, b):
    """a 覆盖 b 的比例 = 交 / area(b)"""
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    ba = _area(b)
    return inter / ba if ba > 0 else 0.0


def is_model(a):
    if a.get("source") == "model":
        return True
    if a.get("source") == "manual":
        return False
    return a.get("model") is True


def extract_list(data, ep):
    """从任意已知结构里抽出 ep 对应的标注列表。"""
    if isinstance(data, dict) and isinstance(data.get("annotations"), list):
        return data["annotations"], "top.annotations"
    if isinstance(data, list):
        return data, "top.list"
    if isinstance(data, dict):
        if ep in data:
            v = data[ep]
            if isinstance(v, list):
                return v, "dict[%s].list" % ep
            if isinstance(v, dict) and isinstance(v.get("annotations"), list):
                return v["annotations"], "dict[%s].annotations" % ep
        lists = [x for x in data.values() if isinstance(x, list) and x and isinstance(x[0], dict)]
        if lists:
            return lists[0], "dict.first-list"
    return [], "unknown"


def main():
    ap = argparse.ArgumentParser(description="探查某帧全部标注框明细")
    ap.add_argument("--doc", required=True)
    ap.add_argument("--ep", required=True)
    ap.add_argument("--frame", type=int, default=200)
    ap.add_argument("--documents-dir", default=os.path.expanduser("~/robot_qc/documents"))
    args = ap.parse_args()

    ddir = os.path.join(args.documents_dir, args.doc)
    sources = []
    ann_json = os.path.join(ddir, "annotations.json")
    if os.path.exists(ann_json):
        sources.append(("annotations.json", ann_json))
    apath = os.path.join(ddir, "annotator", args.ep + ".json")
    if os.path.exists(apath):
        sources.append(("annotator/%s.json" % args.ep, apath))
    if not sources:
        for p in sorted(glob.glob(os.path.join(ddir, "annotator", "*.json"))):
            if args.ep in os.path.basename(p):
                sources.append(("annotator/%s" % os.path.basename(p), p))

    if not sources:
        print("! 找不到任何标注文件：%s" % ddir)
        return

    for label, path in sources:
        print("=" * 72)
        print("来源: %s" % label)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print("  ! 读取失败: %s" % e)
            continue
        anns, where = extract_list(data, args.ep)
        print("  结构: %s   总条目数: %d" % (where, len(anns)))
        boxes = [a for a in anns if isinstance(a, dict) and a.get("type") == "box"]
        print("  总 box 数: %d" % len(boxes))

        per_frame = defaultdict(list)
        for a in boxes:
            per_frame[a.get("frame")].append(a)
        views = sorted({a.get("view") for a in boxes}, key=lambda x: str(x))
        nview = len(views)
        odd = {f: len(v) for f, v in per_frame.items() if len(v) != nview}
        print("  视角数=%d(%s)  帧数=%d" % (nview, ",".join(str(v) for v in views), len(per_frame)))
        print("  框数!=视角数的帧: %s"
              % (("%d 帧 -> %s" % (len(odd), sorted(odd.items())[:10])) if odd else "无"))
        nocoord = sum(1 for a in boxes if _get_bbox(a) is None)
        print("  坐标缺失的畸形框: %d" % nocoord)

        fb = per_frame.get(args.frame, [])
        print("  --- frame=%d 的 box 数: %d ---" % (args.frame, len(fb)))
        for i, a in enumerate(fb, 1):
            bb = _get_bbox(a)
            print("  框#%d  view=%s  cls=%s  score=%s  %s  model=%s  bbox=%s"
                  % (i, a.get("view"), a.get("cls") or a.get("class"), a.get("score"),
                     "手动" if not is_model(a) else "AI", a.get("model"),
                     ("[%.1f, %.1f, %.1f, %.1f]" % tuple(bb)) if bb else "<坐标缺失>"))

        ok = [(i, _get_bbox(a)) for i, a in enumerate(fb, 1)]
        ok = [(i, b) for i, b in ok if b]
        if len(ok) >= 2:
            print("  --- 同帧两两关系 ---")
            for x in range(len(ok)):
                for y in range(x + 1, len(ok)):
                    i1, b1 = ok[x]
                    i2, b2 = ok[y]
                    v1 = fb[i1 - 1].get("view")
                    v2 = fb[i2 - 1].get("view")
                    iou = _iou(b1, b2)
                    c12, c21 = _contain(b1, b2), _contain(b2, b1)
                    if v1 != v2:
                        verdict = "跨视角(本就不该合并)"
                    elif iou >= 0.45 or c12 >= 0.6 or c21 >= 0.6:
                        verdict = "★真重复(应只留高分)"
                    else:
                        verdict = "同视角但不重叠/低重叠"
                    print("    框#%d(%s) vs 框#%d(%s): IoU=%.4f  互含=%.3f/%.3f  -> %s"
                          % (i1, v1, i2, v2, iou, c12, c21, verdict))
    print("=" * 72)


if __name__ == "__main__":
    main()