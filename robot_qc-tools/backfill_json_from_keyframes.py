#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 quality_check/json/<doc>/ 补齐成 Keyframes/<doc>/ 的完整镜像（补缺文件 + 镜像内容）。

背景（2026-09-21 pushdoor 实证）：
  - Keyframes/<doc>/ = 真标注源（pushdoor 206 份，标注齐全）；
    quality_check/json/<doc>/ 是遗留镜像目录，后端无任何代码写它（inspect_json_dir.py 实证），
    只有 verify_doc_complete.py L1 拿来数「json标注」。
  - pushdoor 走「平台直接标注」路径（未过 trim pipeline），json/ 只剩 1 份 →
    verify 四数 ❌（206/1/206/206）。
  - 早期镜像脚本只镜像「两目录都有」的 ep、不补缺文件（其输出提示
    "另有 N 个 json 缺文件未处理（如需补建请说）"）；本脚本就是那个"补建"：
    ① Keyframes 有而 json 缺的 ep → 用 Keyframes payload 补建；
    ② 两目录都有但「有意义字段」不同 → .bak 备份后用 Keyframes 覆盖（与 sync 脚本同规则）；
    ③ 仅 json 有而 Keyframes 没有 → 不动（只报告）。

安全：默认 dry-run 只列计划；--apply 才写；覆盖已有 json 前自动 .bak 兜底、写完即清。
用法（服务器，任意 cwd）：
    python3 backfill_json_from_keyframes.py --doc 20260905_26AF3B060004_pazhou_pushdoor           # 先 dry-run
    python3 backfill_json_from_keyframes.py --doc 20260905_26AF3B060004_pazhou_pushdoor --apply   # 确认后写
"""
import argparse
import glob
import json
import sys
import qc_paths
from pathlib import Path

# 与 sync_description_keyframes_to_mirror.py 同一判定：created_at 是导出时间戳必然不同，排除
MEANINGFUL = ("doc_id", "episode_id", "total_frames", "fps", "frame_base",
              "theme", "valid_segment", "label")


def norm(d):
    return {k: d.get(k) for k in MEANINGFUL}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--apply", action="store_true", help="写盘（默认仅 dry-run）")
    ap.add_argument("--qc", default=None, help="覆盖 SMB_QUALITY_CHECK（默认读 config）")
    a = ap.parse_args()

    qc_paths.ensure_qc_on_path()  # F9 修复：健壮解析 multi_user_qc，不再硬编码 ~/robot_qc
    base = Path(a.qc) if a.qc else __import__("config").SMB_QUALITY_CHECK
    base = Path(base)

    kf_dir = base / "Keyframes" / a.doc
    json_dir = base / "json" / a.doc
    print("Keyframes dir =", kf_dir)
    print("json dir      =", json_dir)
    print("=" * 64)
    if not kf_dir.is_dir():
        print("[FAIL] Keyframes 目录不存在: %s" % kf_dir); sys.exit(1)
    if not json_dir.is_dir():
        print("[FAIL] json 目录不存在: %s" % json_dir); sys.exit(1)

    kf_map, j_map = {}, {}
    for f in glob.glob(str(kf_dir / "*.json")):
        try:
            kf_map[Path(f).stem] = json.loads(Path(f).read_text(encoding="utf-8"))
        except Exception as e:
            print("  [warn] Keyframes 解析失败 %s: %s" % (Path(f).name, e))
    for f in glob.glob(str(json_dir / "*.json")):
        p = Path(f)
        try:
            j_map[p.stem] = (p, json.loads(p.read_text(encoding="utf-8")))
        except Exception as e:
            print("  [warn] json 解析失败 %s: %s" % (p.name, e))

    print("Keyframes ep 数 = %d | json ep 数 = %d" % (len(kf_map), len(j_map)))

    to_create = sorted(set(kf_map) - set(j_map))    # json 缺文件 → 补建
    only_j = sorted(set(j_map) - set(kf_map))       # 仅 json 有 → 不动
    to_mirror = []                                   # 两边都有但内容不同 → .bak 后覆盖
    for eid in sorted(set(kf_map) & set(j_map)):
        if norm(kf_map[eid]) != norm(j_map[eid][1]):
            to_mirror.append(eid)

    print("\n[计划] 将补建（Keyframes 有、json 缺）= %d 个" % len(to_create))
    for eid in to_create[:10]:
        print("    + %s" % eid)
    if len(to_create) > 10:
        print("    ... 其余 %d 个略" % (len(to_create) - 10))
    print("[计划] 内容不同、需镜像覆盖 = %d 个" % len(to_mirror))
    for eid in to_mirror:
        kf, (jp, jd) = kf_map[eid], j_map[eid]
        note = []
        if kf.get("theme") != jd.get("theme"):
            note.append("theme %r→%r" % (jd.get("theme"), kf.get("theme")))
        if kf.get("valid_segment") != jd.get("valid_segment"):
            note.append("valid_segment 不同")
        kl = {x.get("description") for x in kf.get("label") or []}
        jl = {x.get("description") for x in jd.get("label") or []}
        if kl != jl:
            note.append("label描述集不同")
        print("    ~ %s  (%s)" % (eid, "; ".join(note) if note else "字段微调"))
    print("[计划] 仅 json 有（Keyframes 无，不动）= %d 个 %s" % (len(only_j), only_j or ""))

    if not a.apply:
        print("\n[dry-run] 补建 %d + 镜像 %d。加 --apply 才写（覆盖前 .bak 兜底、写完即清）。" % (len(to_create), len(to_mirror)))
        sys.exit(0)

    # ---- apply ----
    created = mirrored = 0
    for eid in to_create:
        out = json_dir / (eid + ".json")
        out.write_text(json.dumps(kf_map[eid], ensure_ascii=False, indent=2), encoding="utf-8")
        created += 1
    for eid in to_mirror:
        jp, _ = j_map[eid]
        bak = Path(str(jp) + ".bak")
        if not bak.exists():
            Path(jp).rename(bak)          # 写前兜底：旧 json 先 rename 成 .bak
        jp.write_text(json.dumps(kf_map[eid], ensure_ascii=False, indent=2), encoding="utf-8")
        if bak.exists():
            bak.unlink()                  # 写完即清：Keyframes 恒为权威源，随时可重镜像
        mirrored += 1
        print("  [ok] 已镜像 %s（.bak 已清）" % eid)
    print("\n[apply] 补建 %d 个、镜像覆盖 %d 个；写前 .bak 兜底、写完即清，无遗留。" % (created, mirrored))

    # 复核：json 真实 .json 数应 == Keyframes .json 数
    n_json = len([f for f in glob.glob(str(json_dir / "*.json")) if f.endswith(".json")])
    n_kf = len([f for f in glob.glob(str(kf_dir / "*.json")) if f.endswith(".json")])
    print("[复核] json/.json = %d | Keyframes/.json = %d → %s"
          % (n_json, n_kf, "对齐 ✅" if n_json == n_kf else "仍不齐 ❌"))
    if only_j:
        print("  [提示] 另有 %d 个仅 json 有的 ep 未动（verify L1 只数 .json 数量，不影响四数）。" % len(only_j))


if __name__ == "__main__":
    main()
