#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_label_bounds.py —— 校验「description(label) 段是否超出 valid_segment(有效片段)」

只读，不修改任何文件。判定规则（2026-10-12，大D 确认）：
  1. valid_segment 取并集 [vmin, vmax]（多段有效片段按并集边界判定）；
  2. 每个 label 段（带 description）：若 start < vmin 或 end > vmax → 超限，
     记录方向 + 超出帧数；
  3. 无 valid_segment 字段 / 空列表 / 非列表的旧格式 ep → 跳过并单独计数，
     不污染结果；
  4. JSON 解析失败的 ep → 列入「解析失败」计数，不影响其他 ep。

运行（服务器 cwd: ~/robot_qc/multi_user_qc，env 已配 SMB_QUALITY_CHECK）：
  python3 verify_label_bounds.py --doc <doc_id>      # 单文档
  python3 verify_label_bounds.py --all               # 遍历全部文档
  python3 verify_label_bounds.py --doc <doc_id> -v   # 连跳过的也打印

帧号按 C4 约定统一 0-based（frame_base:0），不做 +1 换算。
"""
import os, sys, json, glob, argparse

try:
    import config
    SMB = config.SMB_QUALITY_CHECK
except Exception:
    SMB = os.environ.get("SMB_QUALITY_CHECK", "")


def parse(data):
    """返回 (union, segs, skip_reason)
       union=(vmin,vmax) 或 None；segs=[(idx,start,end,description),...]；
       skip_reason 非空表示此 ep 应跳过。"""
    vs = data.get("valid_segment")
    if not isinstance(vs, list) or not vs:
        return None, [], "无 valid_segment 字段/为空"
    nums = []
    for s in vs:
        if isinstance(s, dict):
            a, b = s.get("start"), s.get("end")
            if a is not None and b is not None:
                nums.append((float(a), float(b)))
    if not nums:
        return None, [], "valid_segment 无可解析的起止帧"
    vmin, vmax = min(a for a, b in nums), max(b for a, b in nums)

    labs = data.get("label")
    segs = []
    if isinstance(labs, list):
        for idx, s in enumerate(labs, 1):
            if isinstance(s, dict):
                segs.append((idx, s.get("start"), s.get("end"), s.get("description", "")))
    return (vmin, vmax), segs, None


def check_doc(doc, args, out):
    d = os.path.join(SMB, "Keyframes", doc)
    if not os.path.isdir(d):
        out.append("[!] 目录不存在: %s" % d)
        return
    fs = sorted(glob.glob(os.path.join(d, "*.json")))
    out.append("=== doc=%s 文件数=%d ===" % (doc, len(fs)))
    total = over = skip = perr = 0
    for fp in fs:
        total += 1
        try:
            data = json.loads(open(fp, encoding="utf-8").read())
        except Exception as e:
            perr += 1
            out.append("  [解析失败] %s: %s" % (os.path.basename(fp), e))
            continue
        ep = data.get("episode_id", os.path.basename(fp))
        union, segs, reason = parse(data)
        if reason:
            skip += 1
            if args.verbose:
                out.append("  [跳过] %s: %s" % (ep, reason))
            continue
        vmin, vmax = union
        ep_over = []
        for (idx, a, b, desc) in segs:
            if a is None or b is None:
                continue
            a, b = float(a), float(b)
            if a < vmin:
                ep_over.append("段%d 开始 %g < 片段起始 %g（早 %.0f 帧）desc=%s"
                               % (idx, a, vmin, vmin - a, desc))
            if b > vmax:
                ep_over.append("段%d 结束 %g > 片段结束 %g（晚 %.0f 帧）desc=%s"
                               % (idx, b, vmax, b - vmax, desc))
        if ep_over:
            over += 1
            out.append("  [超限] %s  (片段并集 [%g, %g]):" % (ep, vmin, vmax))
            for m in ep_over:
                out.append("        - " + m)
    out.append("--- doc=%s 汇总: 检查 %d | 超限 %d | 跳过 %d | 解析失败 %d ---"
               % (doc, total, over, skip, perr))


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--doc", help="单个 doc_id")
    g.add_argument("--all", action="store_true", help="遍历全部文档")
    ap.add_argument("-v", "--verbose", action="store_true", help="同时打印跳过的 ep")
    args = ap.parse_args()
    if not SMB:
        print("[!] 未找到 SMB_QUALITY_CHECK（config 模块或环境变量）")
        sys.exit(1)
    out = []
    if args.all:
        d = os.path.join(SMB, "Keyframes")
        docs = sorted(os.listdir(d)) if os.path.isdir(d) else []
        for doc in docs:
            check_doc(doc, args, out)
    else:
        check_doc(args.doc, args, out)
    print("\n".join(out))


if __name__ == "__main__":
    main()
