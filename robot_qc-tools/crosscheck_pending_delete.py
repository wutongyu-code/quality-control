# -*- coding: utf-8 -*-
"""裁删除前交叉对账：把「无标注集」和「不合格(待删)清单」摆在一起，防止误删/漏删。

输入：
  --vd   /tmp/vd.log               verify_doc_complete.py 的输出（取 [L2] 缺Keyframes 清单）
  --fail /tmp/fail.txt             不合格清单（每行一个文件名，如 robot_data_xxx.json）
                                   来源：gio list "<outcome>/<doc>/不合格" > /tmp/fail.txt
输出四组：
  C = 无标注 ∩ 不合格      → 两边都认定，可删（源删掉后四数才会降下来）
  A = 无标注 - 不合格      → ⚠️ 没标注也没判不合格 = 漏判/未 QC，**绝不能删**
  B = 不合格 - 无标注      → ⚠️ 判了不合格但仍有 Keyframes/json = 删源会留孤儿标注，需先处理标注
  D = 有标注 - 不合格      → 正常合格集，不动

只读脚本，不写盘、不删任何东西。
"""
import argparse
import json
import os
import re
import subprocess
import sys


def gio_list_dir(path):
    """直接对 gvfs 目录跑 gio list，返回文件名列表。

    ⚠️ 为什么不让调用方先 `gio list > /tmp/x.txt`：实测中转文件会被意外截断成 0 行
    （重定向先清空文件、gio 失败时 stderr 又被 2>/dev/null 吞掉），导致对账拿到空清单、
    得出完全相反的结论（曾出现 A=82 的假结果）。这里直接在进程内拿 stdout，不落中转文件。
    """
    r = subprocess.run(["gio", "list", str(path)], capture_output=True, text=True)
    if r.returncode != 0:
        print("[FAIL] gio list 失败(rc=%d): %s\n  %s" % (r.returncode, path, (r.stderr or "").strip()))
        sys.exit(1)
    return r.stdout.splitlines()


def parse_vd_missing(path):
    """从 verify_doc_complete 输出里抠 [L2] 缺Keyframes 清单。"""
    txt = open(path, encoding="utf-8", errors="ignore").read()
    m = re.search(r"缺Keyframes\s*:\s*\[(.*?)\]", txt, re.S)
    if not m:
        # 兼容：整行在同一行、用单引号包裹
        m2 = re.search(r"缺Keyframes\s*:\s*(\[.*\])", txt)
        if not m2:
            print("[FAIL] 在 %s 里找不到「缺Keyframes」清单" % path)
            sys.exit(1)
        body = m2.group(1)
    else:
        body = m.group(1)
    eps = re.findall(r"robot_data_\d+_\d+", body)
    return set(eps)


def parse_fail_list(path):
    eps = set()
    for line in open(path, encoding="utf-8", errors="ignore"):
        line = line.strip()
        if not line:
            continue
        m = re.search(r"robot_data_\d+_\d+", line)
        if m:
            eps.add(m.group(0))
    return eps


def parse_index_episodes(path):
    """可选：直接从 episodes.json 取全部 ep（用于算「有标注集」）。"""
    try:
        d = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        print("[warn] episodes.json 读取失败：%s" % e)
        return set()
    eps = d.get("episodes")
    if isinstance(eps, dict):
        return set(eps.keys())
    if isinstance(eps, list):
        out = set()
        for it in eps:
            if isinstance(it, dict):
                for k in ("episode_id", "ep", "id", "name"):
                    if k in it:
                        out.add(str(it[k]))
                        break
            elif isinstance(it, str):
                out.add(it)
        return out
    return set()


def show(title, s):
    print("\n%s  (%d)" % (title, len(s)))
    if not s:
        print("  (空)")
        return
    for e in sorted(s):
        print("  " + e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vd", required=True, help="verify_doc_complete.py 的输出日志")
    ap.add_argument("--fail", default=None, help="不合格清单文件（每行一个文件名）")
    ap.add_argument("--fail-dir", default=None, help="直接给 outcome/<doc>/不合格 目录（推荐，内部跑 gio list）")
    ap.add_argument("--index", default=None, help="可选 episodes.json 路径，用于算有标注集")
    ap.add_argument("--kf", default=None, help="可选：Keyframes 目录文件名清单（=有标注集）")
    ap.add_argument("--pass", dest="pass_list", default=None,
                    help="可选：合格清单文件（用于识别「先判不合格、后改合格」的 ep）")
    ap.add_argument("--pass-dir", default=None, help="直接给 outcome/<doc>/合格 目录（推荐）")
    ap.add_argument("--out", default=None, help="可选：把四组结果写成 json")
    a = ap.parse_args()

    missing = parse_vd_missing(a.vd)          # 无 Keyframes（= 无标注）

    # 不合格清单：优先 --fail-dir（内部 gio list，不落中转文件）
    if a.fail_dir:
        fail = set()
        for line in gio_list_dir(a.fail_dir):
            m = re.search(r"robot_data_\d+_\d+", line)
            if m:
                fail.add(m.group(0))
    elif a.fail:
        fail = parse_fail_list(a.fail)
    else:
        print("[FAIL] 必须给 --fail-dir 或 --fail"); sys.exit(1)

    passed = set()
    if a.pass_dir:
        for line in gio_list_dir(a.pass_dir):
            m = re.search(r"robot_data_\d+_\d+", line)
            if m:
                passed.add(m.group(0))
    elif a.pass_list:
        passed = parse_fail_list(a.pass_list)

    # 🔴 安全阀：清单为空必然是取数失败，绝不能据此下结论
    if not missing:
        print("[FAIL] 无标注清单为空（--vd 日志解析失败），拒绝对账"); sys.exit(1)
    if not fail:
        print("[FAIL] 不合格清单为空（取数失败），拒绝对账 —— 空清单会得出完全相反的结论"); sys.exit(1)

    print("=" * 64)
    print("无标注(缺Keyframes) = %d" % len(missing))
    print("不合格清单         = %d" % len(fail))
    print("合格清单           = %d" % len(passed))
    if a.index:
        idx = parse_index_episodes(a.index)
        print("索引 episodes      = %d" % len(idx))

    C = missing & fail     # 可删
    A = missing - fail     # 危险：无标注也没判不合格
    B = fail - missing     # 判不合格但仍有标注
    print("=" * 64)
    print("C 可删(无标注∩不合格)      = %d" % len(C))
    print("A 危险(无标注-不合格)      = %d   ← 这些绝不能删" % len(A))
    print("B 待处理(不合格-无标注)    = %d   ← 有孤儿标注，删源前先处理" % len(B))

    show("A 危险：无标注且未判不合格（必须先补判，禁止删除）", A)
    show("B 待处理：判了不合格但仍有 Keyframes/json", B)

    # 可选补充：B 组里哪些后来又判了「合格」→ 属"先 fail 后 pass"，绝不能删源
    if passed:
        b_pass = B & passed
        b_still = B - passed
        print("\nB 组细分：")
        print("  B1 判不合格后又判合格（先fail后pass） = %d  ← 不能删源" % len(b_pass))
        for e in sorted(b_pass):
            print("    " + e)
        print("  B2 判不合格、且仍无合格记录             = %d  ← 真正的孤儿标注" % len(b_still))
        for e in sorted(b_still):
            print("    " + e)

    # 可选补充：有标注集 vs 合格/不合格 的覆盖情况
    if a.kf:
        annotated = parse_fail_list(a.kf)
        print("\n有标注集(Keyframes) = %d" % len(annotated))
        if passed:
            both = annotated & passed & fail
            only_pass = annotated & passed - fail
            neither = annotated - passed - fail
            print("  有标注∩合格∩不合格(两目录都有) = %d" % len(both))
            print("  有标注∩合格-不合格             = %d" % len(only_pass))
            print("  有标注-合格-不合格(未提交结果) = %d" % len(neither))
            if neither:
                print("  未提交结果的 ep（需在平台重新保存一次标注）：")
                for e in sorted(neither)[:30]:
                    print("    " + e)
    if len(C) <= 30:
        show("C 可删（两边都认定）", C)
    else:
        print("\nC 可删清单过长(%d)，仅展示前 10：" % len(C))
        for e in sorted(C)[:10]:
            print("  " + e)

    if a.out:
        json.dump({"A_danger": sorted(A), "B_orphan": sorted(B), "C_delete": sorted(C)},
                  open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print("\n已写出: %s" % a.out)

    print("\n[结论] %s" % ("可以对账后删除 C 组" if not A and not B
                           else "存在 A/B 组异常 → 先处理异常再谈删除"))


if __name__ == "__main__":
    main()
