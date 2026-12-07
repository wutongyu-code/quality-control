#!/usr/bin/env python3
# dedup_boxes.py — 清洗质检标注里的「同帧同视角同物多框」重复框
#
# 背景：
#   AI 预标注（YOLO/YOLOE，conf 低、iou=0.5）常在同一物品上留下「紧框 vs 松框」两框，
#   二者 IoU<0.5 逃过模型自带 NMS，导致一个物品被圈多次。
#   标注存两份：
#     · documents/<doc>/annotator/<ep>.json  （annotator.html 保存，payload["annotations"]）
#     · documents/<doc>/annotations.json      （主库，{ep: [anns]} 或 {ep: {annotations:[...]}}）
#   本脚本两种结构都认，dry-run 默认只读不改，apply 前自动备份。
#
# 去重规则：
#   · 只处理 type=='box' 且 source=='model'（或 model==True）的框；手动框(source=='manual')绝不删。
#   · 按 (frame, view) 分组（跨 class 也参与，因同物可能被标成不同 class）。
#   · 组内贪心 NMS：按 score 降序，保留第一个为 survivor；后续框若与任一 survivor
#     IoU>=iou 或 互相包含率(交/小面积)>=contain → 删除；否则成为新 survivor。
#   · 手动框始终保留；若某 model 框与手动框重叠(包含率>=contain)则删该 model 框。
#   · 真有多个物体（低重叠）→ 各自保留，不会误删。
#
# 用法（服务器端，DOCUMENTS_DIR 默认 ~/robot_qc/documents）：
#   # 全量只读报告（不改文件）——先看哪些 doc 重复最多
#   python3 dedup_boxes.py --all --dry-run
#   # 单 doc 明细（不改文件）
#   python3 dedup_boxes.py --doc <doc_id> --dry-run
#   # 单 doc 实跑（自动备份原文件到 .bak.<timestamp>）
#   python3 dedup_boxes.py --doc <doc_id>
#   # 自定义阈值
#   python3 dedup_boxes.py --doc <doc_id> --iou 0.45 --contain 0.6

import argparse
import datetime
import glob
import json
import os
import shutil
import sys
from collections import defaultdict


def box_area(b):
    return max(0.0, float(b[2]) - float(b[0])) * max(0.0, float(b[3]) - float(b[1]))


def box_iou(a, b):
    ax1, ay1, ax2, ay2 = (float(x) for x in a)
    bx1, by1, bx2, by2 = (float(x) for x in b)
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    ua = box_area(a) + box_area(b) - inter
    return inter / ua if ua > 0 else 0.0


def box_containment(a, b):
    # a 覆盖 b 的比例 = 交 / area(b)
    ax1, ay1, ax2, ay2 = (float(x) for x in a)
    bx1, by1, bx2, by2 = (float(x) for x in b)
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    ba = box_area(b)
    return inter / ba if ba > 0 else 0.0


def is_model(a):
    return a.get("source") == "model" or a.get("model") is True


def _score(a):
    s = a.get("score")
    return float(s) if isinstance(s, (int, float)) else 0.0


def dedup_list(anns, iou_thr, contain_thr):
    """对一份标注列表去重，返回 (new_anns, removed_anns)。"""
    boxes = [a for a in anns if a.get("type") == "box"]
    others = [a for a in anns if a.get("type") != "box"]
    groups = defaultdict(list)
    for a in boxes:
        groups[(a.get("frame"), a.get("view"))].append(a)
    kept = list(others)
    removed = []
    for _key, group in groups.items():
        models = [a for a in group if is_model(a)]
        mans = [a for a in group if not is_model(a)]
        kept.extend(mans)  # 手动框始终保留
        survivors = []
        for m in sorted(models, key=_score, reverse=True):
            bb = m.get("bbox")
            if not (isinstance(bb, list) and len(bb) == 4):
                survivors.append(m)
                kept.append(m)
                continue
            drop = False
            for man in mans:
                mb = man.get("bbox")
                if isinstance(mb, list) and len(mb) == 4:
                    if (box_iou(bb, mb) >= iou_thr or
                            box_containment(bb, mb) >= contain_thr or
                            box_containment(mb, bb) >= contain_thr):
                        drop = True
                        break
            if not drop:
                for s in survivors:
                    sb = s.get("bbox")
                    if isinstance(sb, list) and len(sb) == 4:
                        if (box_iou(bb, sb) >= iou_thr or
                                box_containment(bb, sb) >= contain_thr or
                                box_containment(sb, bb) >= contain_thr):
                            drop = True
                            break
            if drop:
                removed.append(m)
            else:
                survivors.append(m)
                kept.append(m)
    return kept, removed


def dedup_payload(data, iou_thr, contain_thr):
    """识别并去重任意已知结构，返回 (new_data, total_removed, report_lines)。"""
    report = []
    total = 0
    if isinstance(data, dict) and isinstance(data.get("annotations"), list):
        new_anns, removed = dedup_list(data["annotations"], iou_thr, contain_thr)
        data["annotations"] = new_anns
        total += len(removed)
        for r in removed:
            report.append("  - model box frame=%s view=%s class=%s score=%s"
                          % (r.get("frame"), r.get("view"), r.get("class"), r.get("score")))
    elif isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, list):
                new_anns, removed = dedup_list(v, iou_thr, contain_thr)
                data[k] = new_anns
                total += len(removed)
                for r in removed:
                    report.append("  - [%s] model box frame=%s view=%s class=%s score=%s"
                                  % (k, r.get("frame"), r.get("view"), r.get("class"), r.get("score")))
            elif isinstance(v, dict) and isinstance(v.get("annotations"), list):
                new_anns, removed = dedup_list(v["annotations"], iou_thr, contain_thr)
                v["annotations"] = new_anns
                total += len(removed)
                for r in removed:
                    report.append("  - [%s] model box frame=%s view=%s class=%s score=%s"
                                  % (k, r.get("frame"), r.get("view"), r.get("class"), r.get("score")))
    elif isinstance(data, list):
        new_anns, removed = dedup_list(data, iou_thr, contain_thr)
        data[:] = new_anns
        total += len(removed)
        for r in removed:
            report.append("  - model box frame=%s view=%s class=%s score=%s"
                          % (r.get("frame"), r.get("view"), r.get("class"), r.get("score")))
    return data, total, report


def process_file(path, iou_thr, contain_thr, dry_run):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return None, 0, ["  ! 读取失败: %s" % e]
    new_data, total, report = dedup_payload(data, iou_thr, contain_thr)
    if total == 0:
        return data, 0, []
    if not dry_run:
        bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        shutil.copy2(path, bak)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(new_data, f, ensure_ascii=False, indent=2)
        report.insert(0, "  (已备份 -> %s)" % os.path.basename(bak))
    return new_data, total, report


def main():
    ap = argparse.ArgumentParser(description="清洗标注中的重复框（同帧同视角同物多框）")
    ap.add_argument("--doc", help="指定 doc_id（处理该 doc 的 annotations.json + annotator/*.json）")
    ap.add_argument("--all", action="store_true", help="处理 DOCUMENTS_DIR 下所有 doc")
    ap.add_argument("--documents-dir", default=os.path.expanduser("~/robot_qc/documents"),
                    help="DOCUMENTS_DIR（默认 ~/robot_qc/documents）")
    ap.add_argument("--dry-run", action="store_true", help="只读报告，不改文件")
    ap.add_argument("--iou", type=float, default=0.45, help="IoU 去重阈值（默认 0.45）")
    ap.add_argument("--contain", type=float, default=0.6, help="包含率去重阈值（默认 0.6）")
    args = ap.parse_args()

    if not args.doc and not args.all:
        ap.error("必须指定 --doc <id> 或 --all")
    if args.doc and args.all:
        ap.error("--doc 与 --all 二选一")

    base = args.documents_dir
    if args.doc:
        docs = [args.doc]
    else:
        docs = sorted([d for d in os.listdir(base)
                       if os.path.isdir(os.path.join(base, d)) and not d.startswith(".")])

    grand = 0
    for doc in docs:
        ddir = os.path.join(base, doc)
        if not os.path.isdir(ddir):
            print("[跳过] 不存在的 doc: %s" % doc)
            continue
        files = []
        ann_json = os.path.join(ddir, "annotations.json")
        if os.path.exists(ann_json):
            files.append(ann_json)
        files.extend(sorted(glob.glob(os.path.join(ddir, "annotator", "*.json"))))
        if not files:
            continue
        doc_total = 0
        doc_report = []
        for fp in files:
            _d, t, rep = process_file(fp, args.iou, args.contain, args.dry_run)
            if t:
                doc_total += t
                doc_report.append("  · %s" % os.path.relpath(fp, ddir))
                doc_report.extend(rep)
        grand += doc_total
        if doc_total:
            tag = "DRY-RUN" if args.dry_run else "APPLIED"
            print("[%s] doc=%s 删除 %d 个重复框" % (tag, doc, doc_total))
            print("\n".join(doc_report))
        else:
            print("[clean] doc=%s 无重复框" % doc)

    print("=" * 60)
    if args.dry_run:
        print("DRY-RUN 完成：共将删除 %d 个重复框（未改动任何文件）" % grand)
    else:
        print("APPLY 完成：共删除 %d 个重复框（原文件已备份为 .bak.<timestamp>）" % grand)


if __name__ == "__main__":
    main()
