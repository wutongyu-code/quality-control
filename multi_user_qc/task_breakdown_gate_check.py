#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
task-breakdown 机械门禁的本地等价实现。

背景：marketplace 没有 task-breakdown 的配套门禁 skill（gate-switch /
scope-boundary-gate / expert-loop / sv-supervisor 全部搜不到、装不了），
而 task-breakdown 的 SKILL.md 规定「拆解输出禁止直接交付，交付前必须跑
gate_switch.py --spec task_breakdown.json，判 A 才允许移交；判 B 按 violations
修复（缺字段 / deps 悬空 / 成环）」。

本脚本用纯标准库复刻该硬门禁的三项判据，使拆解产物可本地自检、不必依赖
装不上的外部 skill。软层（规模定档合理性 sv-supervisor 终裁）仍属人工/软判断，
此处只覆盖可机械判定的硬违规。

用法：
  python3 task_breakdown_gate_check.py <breakdown.json>
  python3 task_breakdown_gate_check.py <breakdown.json> --strict   # 同时校验 size∈{S,M,L,XL}
退出码：全过=0；有违规=1。
"""
import sys, json, argparse

REQUIRED = ["id", "module", "description", "size", "estimate", "acceptance", "deps", "tech_stack"]
SIZES = {"S", "M", "L", "XL"}


def gate(tasks, strict):
    viol = []

    # 1) 缺字段
    ids = set()
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            viol.append("任务#%d 不是对象" % i)
            continue
        tid = t.get("id", "<无 id>")
        ids.add(tid)
        miss = [k for k in REQUIRED if k not in t]
        if miss:
            viol.append("[缺字段] %s 缺: %s" % (tid, ",".join(miss)))
        if strict and t.get("size") not in SIZES:
            viol.append("[规模非法] %s size=%r（须 ∈ %s）" % (tid, t.get("size"), "/".join(sorted(SIZES))))

    # 2) deps 悬空
    for t in tasks:
        if not isinstance(t, dict):
            continue
        tid = t.get("id", "?")
        for d in (t.get("deps") or []):
            if d not in ids:
                viol.append("[deps悬空] %s -> %s（不存在）" % (tid, d))

    # 3) 成环（拓扑排序，Kahn 算法）
    indeg = {t.get("id"): 0 for t in tasks if isinstance(t, dict)}
    adj = {t.get("id"): [] for t in tasks if isinstance(t, dict)}
    for t in tasks:
        if not isinstance(t, dict):
            continue
        tid = t.get("id")
        for d in (t.get("deps") or []):
            if d in adj:
                adj[d].append(tid)
                indeg[tid] = indeg.get(tid, 0) + 1
    from collections import deque
    q = deque([k for k, v in indeg.items() if v == 0])
    seen = 0
    while q:
        n = q.popleft()
        seen += 1
        for m in adj[n]:
            indeg[m] -= 1
            if indeg[m] == 0:
                q.append(m)
    if seen != len(indeg):
        viol.append("[成环] 存在依赖环，拓扑排序无法完成（涉及 %d/%d 个任务）" % (len(indeg) - seen, len(indeg)))

    return viol


def main():
    ap = argparse.ArgumentParser(description="task-breakdown 门禁本地等价检查")
    ap.add_argument("json_path", help="拆解产物 JSON 路径")
    ap.add_argument("--strict", action="store_true", help="同时校验 size ∈ {S,M,L,XL}")
    args = ap.parse_args()

    try:
        data = json.load(open(args.json_path, encoding="utf-8"))
    except Exception as e:
        print("[fatal] 读取失败：%s" % e)
        sys.exit(2)

    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or not tasks:
        print("[fatal] JSON 顶层须含非空 tasks 数组")
        sys.exit(2)

    scope = data.get("范围文件清单") or data.get("scope_files")
    print("任务数 = %d" % len(tasks))
    if scope:
        print("范围文件清单 = %s" % scope)

    viol = gate(tasks, args.strict)
    if not viol:
        print("\n✅ 门禁 PASSED（无缺字段 / deps 悬空 / 成环%s）" %
              ("，规模合法" if args.strict else ""))
        sys.exit(0)
    print("\n❌ 门禁 FAILED，%d 项违规：" % len(viol))
    for v in viol:
        print("  - " + v)
    sys.exit(1)


if __name__ == "__main__":
    main()
