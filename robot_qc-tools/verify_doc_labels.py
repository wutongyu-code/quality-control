#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L5 内容级核验：核验完后 Keyframes JSON 被「追加标签」（如 底盘移动）后的逐 ep 内容对齐。

背景：verify_doc_complete.py 的 L1-L4 全部按【文件数/集合】比对——往已有 <ep>.json 里
追加一段 label 不会改变任何文件数，所以 L0-L4 PASS 不代表新标签内容已对齐。
本脚本补内容级检查（纯 JSON 读取，不碰 HDF5，gvfs 秒级完成）：

  C1  每个 <ep>.json 可解析，且内容 episode_id == 文件名 stem（后端按内容匹配，双保险）
  C2  label 段帧号合法：0 <= start <= end < total_frames
  C3  ★label ⊆ valid_segment（划定范围必须是有效片段的子集）
        —— 越界 => 该 ep 的裁剪保留集语义已被改动 => 需要单独重裁
        —— 全过 => 裁剪基准未变，HDF5/mp4 产物无需重裁，直接收工
  C4  列出含指定关键词（默认「底盘移动」）的 ep 及帧段清单 → 与上司给的清单人工对账
  C5  旧格式（无 valid_segment）计数：此类 C3 跳过并单独提示

用法（服务器，任意 cwd 均可——脚本内部自动 chdir multi_user_qc）：
    python3 verify_doc_labels.py --doc 20260916_26AF3B060004_pazhou_1
    python3 verify_doc_labels.py --doc <doc> --keyword 底盘移动
退出码：0 = C3 全过（无需重裁）；1 = 有越界/解析失败（需处置）。
"""
import argparse
import json
import sys
import qc_paths
from pathlib import Path


def merge_intervals(segs):
    """合并重叠区间 → [{start,end}] 升序。"""
    out = []
    for s in sorted((int(x["start"]), int(x["end"])) for x in segs):
        if out and s[0] <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], s[1]))
        else:
            out.append(s)
    return out


def contained(s, e, merged):
    """[s,e] 是否完整落在任一合并区间内。"""
    return any(a <= s and e <= b for a, b in merged)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--keyword", default="底盘移动", help="要在 label.description 里检索的关键词")
    a = ap.parse_args()

    qc_paths.ensure_qc_on_path()  # F9 修复：健壮解析 multi_user_qc，不再硬编码 ~/robot_qc
    import config  # noqa: E402  仅取 SMB_QUALITY_CHECK（config 不依赖 numpy）

    kf_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / a.doc
    print("Keyframes dir =", kf_dir)
    print("=" * 64)
    if not kf_dir.is_dir():
        print("[FAIL] Keyframes 目录不存在"); sys.exit(1)

    files = sorted(f for f in kf_dir.iterdir() if f.name.endswith(".json"))
    rows, c1_bad, c2_bad, c3_bad, c4_hits, c5_old = [], [], [], [], [], []

    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception as ex:
            c1_bad.append((f.name, "EXC:%s" % type(ex).__name__)); continue
        epid = d.get("episode_id") or f.name[:-5]
        if d.get("episode_id") and d.get("episode_id") != f.name[:-5]:
            c1_bad.append((f.name, "episode_id=%s 与文件名不一致" % d.get("episode_id")))
        total = d.get("total_frames")
        labels = d.get("label") or []
        valid = d.get("valid_segment") or []
        theme = d.get("theme") or ""

        # C2 帧号合法
        for seg in labels:
            try:
                s, e = int(seg["start"]), int(seg["end"])
            except Exception:
                c2_bad.append((epid, "label 段缺 start/end")); break
            if not (isinstance(total, int) and 0 <= s <= e < total):
                c2_bad.append((epid, "label [%d-%d] 越界 total_frames=%s" % (s, e, total)))

        # C3 label ⊆ valid（旧格式无 valid_segment → 以 label∪theme 推导，仅提示）
        old_fmt = not valid
        if old_fmt:
            valid = list(labels)
            if d.get("start") is not None and d.get("end") is not None:
                valid.append({"start": d["start"], "end": d["end"]})
            c5_old.append(epid)
        merged = merge_intervals(valid)
        for seg in labels:
            s, e = int(seg["start"]), int(seg["end"])
            if merged and not contained(s, e, merged):
                c3_bad.append((epid, "label [%d-%d] ∉ valid_segment %s" % (s, e, merged)))

        # C4 关键词命中
        hits = ["%d-%d" % (int(x["start"]), int(x["end"])) for x in labels
                if a.keyword in str(x.get("description", ""))]
        if hits:
            c4_hits.append((epid, hits))

        rows.append((epid, theme, len(labels), bool(old_fmt)))

    print("json 文件数 = %d" % len(files))
    print("\n[C1] 解析/命名一致: %s" % (c1_bad or "OK"))
    print("[C2] label 帧号合法: %s" % (c2_bad or "OK"))
    print("[C3] ★label ⊆ valid_segment: %s" % ("OK（裁剪基准未被改动，无需重裁）" if not c3_bad else "越界 → 需重裁"))
    for epid, r in c3_bad:
        print("     %s -> %s" % (epid, r))
    print("[C5] 旧格式(无 valid_segment, C3 已按推导放行): %d 个 %s"
          % (len(c5_old), c5_old[:5] if c5_old else ""))
    print("\n[C4] 含「%s」的 ep = %d 个（与上司清单对账）:" % (a.keyword, len(c4_hits)))
    for epid, hits in c4_hits:
        print("     %s  段=%s" % (epid, ",".join(hits)))

    print("\n" + "=" * 64)
    ok = not (c1_bad or c2_bad or c3_bad)
    print("[结论] %s" % ("PASS ✅ 内容级一一对应，无需重裁" if ok else "FAIL ❌ 见上方越界/异常清单"))
    if c3_bad:
        print("  处置：仅对越界 ep 重裁（trim_hdf5_by_keyframes + build_episodes.build_one(force=True)），其余不动。")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
