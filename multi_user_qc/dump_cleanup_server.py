#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dump_cleanup_server.py — 服务器本地查「不合格清理队列」真实状态（含源/HDF5/视频存在性）。

为什么需要"真查"：
  list_bad(locate=False) 对不在回收站 manifest 的条目一律标 active（待删除），
  根本不验证源文件在不在。已被删（源移入 .qc_trash）但没写 manifest 的条目会被误标 active，
  形成"幽灵待删"。本脚本用 locate=True + fast=False 真去 origin 定位 HDF5 并查视频目录，
  把条目分成：
    · 真待删     = active 且 has_video=True（源+视频都在，确实能删）
    · 已删/源缺失 = trashed（在回收站） + not_found（HDF5 没了） + active&has_video=False（源在视频没了）
  后者就是你说的"看不到了、但其实已经删过"的那批。

用法（在服务器跑，不是本机）：
  1) scp 本文件到 ~/robot_qc/multi_user_qc/
  2) SSH 进去：
       cd ~/robot_qc/multi_user_qc
       python3 dump_cleanup_server.py
  3) 拉回本机：
       scp lijingjun@192.168.20.62:/tmp/cleanup_export_thorough.txt D:/Clone/cleanup_export_thorough.txt

输出：
  /tmp/cleanup_export_thorough.txt  每行：doc_id \t episode_id \t 真实状态 \t has_video \t 原因
  终端打印：分文档 + 全局「真待删 / 已删或源缺失」统计。
"""
import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import qc_cleanup  # noqa: E402

OUT = "/tmp/cleanup_export_thorough.txt"


def real_status(it):
    """把 API 原始状态 + has_video 归并成"真待删 / 已删或源缺失"两类。"""
    st = it.get("status", "")
    hv = it.get("has_video")
    if st == "trashed":
        return "已删(回收站)"
    if st == "not_found":
        return "源缺失(已删?)"
    # st == "active"
    if hv is True:
        return "真待删"
    if hv is False:
        return "源在视频缺(phantom?)"
    return "active(未查视频)"  # fast=True 时才会出现，本脚本 fast=False 不会


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--locate", action="store_true", default=True,
                    help="定位源 HDF5（默认开，关掉则退化为纯 outcome 扫描）")
    ap.add_argument("--fast", action="store_true", default=False,
                    help="跳过视频目录 exists+iterdir 检查（has_video=None，无法区分真待删/视频缺）")
    ap.add_argument("--with-video", action="store_true", default=False,
                    help="只保留有视频的条目（默认关：保留全部，含已删/缺失）")
    args = ap.parse_args()

    print(f"[加载] config 来自 {config.__file__}")
    items = qc_cleanup.list_bad(locate=args.locate, fast=args.fast,
                                with_video_only=args.with_video)
    print(f"[读取] 不合格条目 = {len(items)}（locate={args.locate} fast={args.fast}）")

    n = 0
    with open(OUT, "w", encoding="utf-8") as f:
        for it in items:
            doc = it.get("doc_id", "")
            ep = it.get("episode_id", "")
            rs = real_status(it)
            hv = it.get("has_video")
            note = (it.get("note") or "").replace("\t", " ").replace("\n", " ")
            f.write(f"{doc}\t{ep}\t{rs}\t{hv}\t{note}\n")
            n += 1
    print(f"[已写出] {n} 行 -> {OUT}")

    # 全局两类归集
    docs = defaultdict(lambda: {"real": set(), "ghost": set()})
    g_real = g_ghost = 0
    for it in items:
        doc = it.get("doc_id", "")
        ep = it.get("episode_id", "")
        rs = real_status(it)
        if rs == "真待删":
            docs[doc]["real"].add(ep); g_real += 1
        else:
            docs[doc]["ghost"].add(ep); g_ghost += 1

    print("=" * 72)
    print(f"{'文档':40} {'真待删':>8} {'已删/源缺失':>12} {'合计':>8}")
    print("=" * 72)
    for doc in sorted(docs):
        r = len(docs[doc]["real"]); g = len(docs[doc]["ghost"])
        print(f"{doc:40} {r:>8} {g:>12} {r + g:>8}")
    print("=" * 72)
    print(f"{'总计':40} {g_real:>8} {g_ghost:>12} {g_real + g_ghost:>8}")
    print(f"\n说明：真待删=源HDF5+视频都在、确实能删；已删/源缺失=回收站/源缺失/源在视频缺"
          f"（你看到的'播放不了、其实已删'那批）。")


if __name__ == "__main__":
    main()
