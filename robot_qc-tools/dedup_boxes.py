#!/usr/bin/env python3
# dedup_boxes.py — 清洗质检标注里的「同帧同视角同物多框」重复框
#
# 背景：
#   AI 预标注（YOLO/YOLOE，conf 低、iou=0.5）常在同一物品上留下「紧框 vs 松框」两框，
#   二者 IoU<0.5 逃过模型自带 NMS，导致一个物品被圈多次。
#
# 标注存储：
#   documents/<doc>/annotator/<ep>.json   （annotator.html 保存；实际生效的那份）
#   documents/<doc>/annotations.json       （主库；结构可能是 {ep:[...]} / {ep:{annotations:[...]}}）
#
# ★ 坐标 schema（实测 2026-10-19，关键）：
#   框**没有** bbox 字段，坐标是平铺的 x1/y1/x2/y2；类别字段是 cls（不是 class）；
#   没有 source 字段，靠 model:true 区分 AI 框 vs 手动框。
#   样例：{"id":1227,"t":6.6413,"cls":"bottle","x1":393,"y1":219.3,"x2":424.1,"y2":290.7,
#          "view":"L","type":"box","score":0.775,"model":true}
#   → 早期版本按 a["bbox"] 取坐标永远拿到 None，导致「全 clean」的假象。
#   本版用 _get_bbox()/_get_cls() 兼容多套 schema（bbox 数组 / x1..y2 平铺 / cls|class / source|model）。
#
# 去重规则：
#   · 只处理 type=='box' 且判定为 AI 框（source=='model' 或 model is True）的框；手动框绝不删。
#   · 按 (frame, view) 分组（跨 class 也参与，因同物可能被标成不同 class）。
#   · 组内贪心 NMS：按 score 降序，保留第一个为 survivor；后续框若与任一 survivor
#     IoU>=iou 或 互相包含率(交/小面积)>=contain → 删除；否则成为新 survivor。
#   · 手动框始终保留；若某 AI 框与手动框重叠(包含率>=contain)则删该 AI 框。
#   · 真有多个物体（低重叠）→ 各自保留，不会误删。
#   · 坐标缺失的框「原样保留 + 计数上报」，绝不盲删。
#   · 输出保持原始顺序（按原索引剔除），避免打乱前端渲染顺序。
#
# 用法（服务器端，DOCUMENTS_DIR 默认 ~/robot_qc/documents）：
#   # 全量只读报告（不改文件）——先看哪些 doc 重复最多
#   python3 dedup_boxes.py --all --dry-run
#   # 单 doc 明细（不改文件）
#   python3 dedup_boxes.py --doc <doc_id> --dry-run
#   # 单 doc 实跑（自动备份原文件到 .bak.<timestamp>）
#   python3 dedup_boxes.py --doc <doc_id>
#   # 自定义阈值 / 顺带清低置信噪声框（默认不过滤）
#   python3 dedup_boxes.py --doc <doc_id> --iou 0.45 --contain 0.6 --min-score 0.25

import argparse
import datetime
import glob
import json
import os
import shutil
from collections import defaultdict

# 碎片保护阈值（可由 main 依 --guard-ratio 覆盖）
_GUARD_RATIO = 0.25


# ---------- schema 兼容层 ----------

def _get_bbox(a):
    """从标注里取 [x1,y1,x2,y2]；取不到返回 None。兼容多套 schema。"""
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
    # 实测 schema：坐标平铺在顶层
    try:
        return [float(a["x1"]), float(a["y1"]), float(a["x2"]), float(a["y2"])]
    except (KeyError, TypeError, ValueError):
        return None


def _get_cls(a):
    if not isinstance(a, dict):
        return None
    c = a.get("cls")
    return c if c is not None else a.get("class")


def _get_view(a):
    return a.get("view") if isinstance(a, dict) else None


def _get_frame(a):
    return a.get("frame") if isinstance(a, dict) else None


def is_model(a):
    """AI 框判定：显式 source=='model' 或 model is True；手动框（model False/缺）不删。"""
    if not isinstance(a, dict):
        return False
    if a.get("source") == "model":
        return True
    if a.get("source") == "manual":
        return False
    return a.get("model") is True


def _score(a):
    s = a.get("score") if isinstance(a, dict) else None
    return float(s) if isinstance(s, (int, float)) else 0.0


# ---------- 几何 ----------

def box_area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def box_iou(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    ua = box_area(a) + box_area(b) - inter
    return inter / ua if ua > 0 else 0.0


def box_containment(a, b):
    """a 覆盖 b 的比例 = 交 / area(b)"""
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    ba = box_area(b)
    return inter / ba if ba > 0 else 0.0


def _overlap(a, b, iou_thr, contain_thr):
    """两框是否算重复：IoU 达标，或互相包含率达标（紧框 vs 松框的主要形态）。"""
    return (box_iou(a, b) >= iou_thr
            or box_containment(a, b) >= contain_thr
            or box_containment(b, a) >= contain_thr)


def _sort_key(a, keep):
    """组内survivor 排序键（升序，最小者当 survivor）。

    keep='tight'（默认，留最紧）：面积小者优先；面积相同时取高分者。
    keep='score'（留最高分）：score 大者优先，score 相同取面积小者。
    """
    bb = _get_bbox(a)
    ar = box_area(bb) if bb else float("inf")
    sc = _score(a)
    if keep == "score":
        return (-sc, ar)
    return (ar, -sc)


def _pick_sorted(pool, keep, guard_ratio=None):
    """按 keep 策略排序（升序），并对 'tight' 加碎片保护。

    ⚠️ 不能只按面积：模型偶发极小噪声碎片（如 20x20 的 score=0.2 框）面积最小，
    让它当 survivor 会把真正的高分框删掉。故若最小面积 < 最大面积*guard_ratio，
    判定组内混入疑似碎片，退回纯score 排序（宁可留高分的松框也别留碎片）。
    """
    if guard_ratio is None:
        guard_ratio = _GUARD_RATIO
    anns = [pool] if isinstance(pool, dict) else list(pool)
    if not anns:
        return []
    ordered = sorted(anns, key=lambda a: _sort_key(a, keep))
    if keep == "tight" and len(anns) >= 2:
        areas = [box_area(_get_bbox(a)) for a in anns if _get_bbox(a)]
        if areas:
            lo, hi = min(areas), max(areas)
            if hi > 0 and lo < hi * guard_ratio:
                return sorted(anns, key=lambda a: _sort_key(a, "score"))
    return ordered


# ---------- 去重核心 ----------

def dedup_list(anns, iou_thr, contain_thr, min_score=None, keep="tight"):
    """对一份标注列表去重，返回 (new_anns, removed, stats, detail)。保持原始顺序。

    keep='tight'（默认）：留最紧的框（面积最小），带碎片保护。
    keep='score'：留置信度最高的框。
    """
    stats = {"scanned": 0, "ai": 0, "manual": 0, "nocoord": 0, "dropped": 0}
    if not isinstance(anns, list):
        return anns, [], stats, []

    groups = defaultdict(list)
    for i, a in enumerate(anns):
        if isinstance(a, dict) and a.get("type") == "box":
            stats["scanned"] += 1
            groups[(_get_frame(a), _get_view(a))].append(i)

    drop_idx = set()
    # drop_idx -> (loser_idx, winner_idx or None, iou, reason)
    #   loser  = 被删的框下标；winner = 幸存者下标（None 仅当被 min_score 过滤）
    #   iou/互含 = loser 与 winner 的实测重叠，供人工核对删除是否合理
    # ★ 必须定义在「分组循环之外」，否则每组进来就被重置，组内 winner 记录全丢
    drop_reason = {}
    for _key, idxs in groups.items():
        ai_idx, man_idx = [], []
        for i in idxs:
            if is_model(anns[i]):
                ai_idx.append(i)
            else:
                man_idx.append(i)
        stats["ai"] += len(ai_idx)
        stats["manual"] += len(man_idx)

        survivors = []
        # 手动框坐标缺失只计数，不参与几何
        mans = [i for i in man_idx if _get_bbox(anns[i]) is not None]
        stats["nocoord"] += sum(1 for i in idxs if _get_bbox(anns[i]) is None)

        # 低置信噪声框（可选，默认不过滤）
        pool = ai_idx
        if min_score is not None:
            low = [i for i in ai_idx if _score(anns[i]) < min_score]
            pool = [i for i in ai_idx if _score(anns[i]) >= min_score]
            for i in low:
                drop_idx.add(i)
                drop_reason[i] = (i, None, 0.0, "score<%.2f" % min_score)

        idx_by_id = {id(a): i for i, a in enumerate(anns)}
        for a in _pick_sorted([anns[j] for j in pool], keep):
            i = idx_by_id.get(id(a))
            if i is None:
                continue
            bb = _get_bbox(a)
            if bb is None:
                survivors.append(i)
                continue
            drop, winner, miou = False, None, 0.0
            for mj in mans:
                mb = _get_bbox(anns[mj])
                if _overlap(bb, mb, iou_thr, contain_thr):
                    drop, winner, miou = True, mj, box_iou(bb, mb)
                    break
            if not drop:
                for sj in survivors:
                    sb = _get_bbox(anns[sj])
                    if sb is not None and _overlap(bb, sb, iou_thr, contain_thr):
                        drop, winner, miou = True, sj, box_iou(bb, sb)
                        break
            if drop:
                drop_idx.add(i)
                drop_reason[i] = (i, winner, miou,
                                 "手动框重叠" if winner in mans else "AI框重叠")
            else:
                survivors.append(i)

    new_anns = [a for i, a in enumerate(anns) if i not in drop_idx]
    removed = [anns[i] for i in sorted(drop_idx)]
    stats["nocoord"] += sum(1 for i in drop_idx if _get_bbox(anns[i]) is None)
    stats["dropped"] = len(removed)
    # 明细：loser -> (winner_ann, iou, reason)
    detail = []
    for i in sorted(drop_idx):
        _loser, winner, miou, reason = drop_reason.get(i, (i, None, 0.0, "?"))
        wbb = _get_bbox(anns[winner]) if winner is not None else None
        c_ab = c_ba = 0.0
        lb = _get_bbox(anns[i])
        if lb and wbb:
            c_ab, c_ba = box_containment(lb, wbb), box_containment(wbb, lb)
        detail.append({
            "loser": anns[i], "winner": anns[winner] if winner is not None else None,
            "iou": miou, "c_loser_in_winner": c_ab, "c_winner_in_loser": c_ba,
            "reason": reason, "cross_view": False,
        })
    return new_anns, removed, stats, detail


def _where(a):
    """紧凑定位：frame/view/cls + 坐标"""
    bb = _get_bbox(a)
    return "f=%s/%s/%s%s" % (
        _get_frame(a), _get_view(a), _get_cls(a),
        (" [%.1f,%.1f,%.1f,%.1f]" % tuple(bb)) if bb else " <无坐标>")


def _desc(r):
    bb = _get_bbox(r)
    return "frame=%s view=%s cls=%s score=%s bbox=%s" % (
        _get_frame(r), _get_view(r), _get_cls(r),
        r.get("score") if isinstance(r, dict) else None,
        ("[%.1f,%.1f,%.1f,%.1f]" % tuple(bb)) if bb else "<无坐标>")


def dedup_payload(data, iou_thr, contain_thr, min_score=None, keep="tight"):
    """识别并去重任意已知结构，返回 (new_data, total_removed, report_lines, stats)。"""
    report = []
    total = 0
    stats = {"scanned": 0, "ai": 0, "manual": 0, "nocoord": 0, "dropped": 0}

    def _merge(s):
        for k in stats:
            stats[k] += s.get(k, 0)

    def _handle(lst, tag):
        nonlocal total
        new_anns, removed, s, detail = dedup_list(lst, iou_thr, contain_thr, min_score, keep)
        if isinstance(lst, list):
            lst[:] = new_anns
        _merge(s)
        if removed:
            total += len(removed)
            report.append("  · %s   ← 被删 %d 个" % (tag, len(removed)))
            for d in detail:
                los, win = d["loser"], d["winner"]
                la = box_area(_get_bbox(los)) if _get_bbox(los) else 0.0
                line = ("    ✂ 删 %s | score=%s 面积=%.0f" % (
                    _where(los), los.get("score") if isinstance(los, dict) else None, la))
                if win is None:
                    report.append(line + " | 原因=%s（无对手）" % d["reason"])
                else:
                    wa = box_area(_get_bbox(win)) if _get_bbox(win) else 0.0
                    tighter = "留更紧✓" if wa < la else ("留更松✗" if wa > la else "同面积")
                    report.append(line + " | 输给 %s score=%s 面积=%.0f(%s) | IoU=%.3f 互含=%.2f/%.2f | %s" % (
                        _where(win), win.get("score") if isinstance(win, dict) else None,
                        wa, tighter, d["iou"], d["c_loser_in_winner"],
                        d["c_winner_in_loser"], d["reason"]))
        return lst

    if isinstance(data, dict) and isinstance(data.get("annotations"), list):
        _handle(data["annotations"], "annotations[]")
    elif isinstance(data, dict):
        for k, v in list(data.items()):
            if isinstance(v, list) and v and isinstance(v[0], dict):
                _handle(v, "[%s]" % k)
            elif isinstance(v, dict) and isinstance(v.get("annotations"), list):
                v["annotations"] = _handle(v["annotations"], "[%s].annotations" % k)
    elif isinstance(data, list):
        _handle(data, "top.list")
    return data, total, report, stats


def process_file(path, iou_thr, contain_thr, dry_run, min_score=None, keep="tight"):
    empty = {"scanned": 0, "ai": 0, "manual": 0, "nocoord": 0, "dropped": 0}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return 0, ["  ! 读取失败: %s" % e], empty
    new_data, total, report, stats = dedup_payload(data, iou_thr, contain_thr, min_score, keep)
    if total == 0 or dry_run:
        return total, report, stats
    bak = path + ".bak." + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    shutil.copy2(path, bak)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(new_data, f, ensure_ascii=False, indent=2)
    report.insert(0, "  (已备份 -> %s)" % os.path.basename(bak))
    return total, report, stats


def main():
    ap = argparse.ArgumentParser(description="清洗标注中的重复框（同帧同视角同物多框）")
    ap.add_argument("--doc", help="指定 doc_id（处理该 doc 的 annotations.json + annotator/*.json）")
    ap.add_argument("--all", action="store_true", help="处理 DOCUMENTS_DIR 下所有 doc")
    ap.add_argument("--documents-dir", default=os.path.expanduser("~/robot_qc/documents"),
                    help="DOCUMENTS_DIR（默认 ~/robot_qc/documents）")
    ap.add_argument("--dry-run", action="store_true", help="只读报告，不改文件")
    ap.add_argument("--iou", type=float, default=0.45, help="IoU 去重阈值（默认 0.45）")
    ap.add_argument("--contain", type=float, default=0.6, help="包含率去重阈值（默认 0.6）")
    ap.add_argument("--min-score", type=float, default=None,
                    help="额外删除 score 低于此值的 AI 框（默认不过滤；如 0.25）")
    ap.add_argument("--keep", choices=("tight", "score"), default="tight",
                    help="去重后保留哪个：tight=留最紧(面积最小, 默认) / score=留置信度最高")
    ap.add_argument("--guard-ratio", type=float, default=0.25,
                    help="碎片保护：keep=tight 时若组内最小面积<最大面积*此值，"
                         "判定混入噪声碎片并回退按 score 留（默认 0.25）")
    args = ap.parse_args()

    if not args.doc and not args.all:
        ap.error("必须指定 --doc 或 --all")
    if args.doc and args.all:
        ap.error("--doc 与 --all 二选一")

    base = args.documents_dir
    docs = [args.doc] if args.doc else sorted(
        d for d in os.listdir(base)
        if os.path.isdir(os.path.join(base, d)) and not d.startswith("."))

    grand = 0
    global _GUARD_RATIO
    _GUARD_RATIO = args.guard_ratio
    print("阈值: iou>=%.2f 或 互包含>=%.2f 触发删除；min_score=%s；保留策略=%s%s"
          % (args.iou, args.contain,
             args.min_score if args.min_score is not None else "未设",
             "留最紧(面积最小)" if args.keep == "tight" else "留最高分",
             " +碎片保护%.2f" % args.guard_ratio if args.keep == "tight" else ""))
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
        agg = {"scanned": 0, "ai": 0, "manual": 0, "nocoord": 0, "dropped": 0}
        for fp in files:
            t, rep, s = process_file(fp, args.iou, args.contain, args.dry_run,
                                     args.min_score, args.keep)
            doc_total += t
            # 文件名放进每段报告头，避免多个 annotations[] 分不清来源
            doc_report.append("  ── 文件: %s ──" % os.path.relpath(fp, ddir))
            doc_report.extend(rep)
            for k in agg:
                agg[k] += s.get(k, 0)
        grand += doc_total
        stat = "扫描框=%d(AI %d/手动 %d) 无坐标=%d 删除=%d" % (
            agg["scanned"], agg["ai"], agg["manual"], agg["nocoord"], doc_total)
        if doc_total:
            tag = "DRY-RUN" if args.dry_run else "APPLIED"
            print("[%s] doc=%s %s" % (tag, doc, stat))
            print("\n".join(doc_report))
        else:
            print("[clean] doc=%s %s" % (doc, stat))

    print("=" * 70)
    if args.dry_run:
        print("DRY-RUN 完成：共将删除 %d 个框（未改动任何文件）" % grand)
    else:
        print("APPLY 完成：共删除 %d 个框（原文件已备份为 .bak.<timestamp>）" % grand)


if __name__ == "__main__":
    main()