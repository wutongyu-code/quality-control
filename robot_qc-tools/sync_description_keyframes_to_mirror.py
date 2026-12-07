#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sync_description_keyframes_to_mirror.py
──────────────────────────────────────────────────────────────────────────
场景（2026-09-21 pazhou_1 实证）：前端改了「有效片段」的 description，写入权威源
Keyframes/<doc>/<ep>.json；但遗留镜像 quality_check/json/<doc>/<ep>.json
（verify 数「json标注」数的是它）还停在旧状态。

实证发现：镜像与 Keyframes 的 label 子段【边界常差几帧】（尤其「底盘移动」段 end 帧，
如 357 vs 364），但 description 文字往往已一致 / 或正是要同步的目标。
valid_segment（真正的「有效片段」区）两边一致。

因此本脚本：
  · 配对按【序号 index】而非 (start,end) 精确匹配（段数相同即按位置对齐），
    避免边界差几帧就把整篇跳过；
  · 默认只同步 description 文字（尊重「有效片段没变、只改 description」）；
  · 边界差异照样【报告】出来，但默认不动；加 --bounds 才把 label 的 start/end
    也对齐成 Keyframes 版（让镜像成为 Keyframes 的忠实副本）。

安全：默认 dry-run 预览；--apply 才写；写前自动 .bak 兜底、写完即清。
──────────────────────────────────────────────────────────────────────────
用法（服务器，任意 cwd；脚本放 robot_qc-tools/ 下）：
    python3 sync_description_keyframes_to_mirror.py --doc <doc_id>            # 预览
    python3 sync_description_keyframes_to_mirror.py --doc <doc_id> --apply    # 只同步 description
    python3 sync_description_keyframes_to_mirror.py --doc <doc_id> --apply --bounds  # 连段边界也对齐
"""
import argparse
import glob
import json
import sys
from pathlib import Path


def load(p):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  ⚠ 解析失败 {Path(p).name}: {e}")
        return None


def labels_of(d):
    """返回 label 列表；兼容 C4 label / 旧 C3 ranges。"""
    if isinstance(d.get("label"), list):
        return d["label"]
    if isinstance(d.get("ranges"), list):
        return d["ranges"]
    return None


def desc_of(seg):
    return str(seg.get("description") if "description" in seg else seg.get("label") or "").strip()


def main():
    ap = argparse.ArgumentParser(description="按序号配对，把 description（可选段边界）从 Keyframes 同步进 json 镜像")
    ap.add_argument("--doc", required=True)
    ap.add_argument("--qc", default=None, help="覆盖 SMB_QUALITY_CHECK（默认读 config）")
    ap.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    ap.add_argument("--bounds", action="store_true", help="连 label 的 start/end 也对齐成 Keyframes 版")
    a = ap.parse_args()

    if a.qc:
        base = Path(a.qc)
    else:
        qc_home = Path.home() / "robot_qc/multi_user_qc"
        if qc_home.is_dir():
            sys.path.insert(0, str(qc_home))
        try:
            import config
            base = Path(config.SMB_QUALITY_CHECK)
        except Exception as e:
            sys.exit("✗ 无法从 config 读 SMB_QUALITY_CHECK，请加 --qc <绝对路径>。详情: %s" % e)

    kf_dir = base / "Keyframes" / a.doc
    json_dir = base / "json" / a.doc
    print("Keyframes 源 =", kf_dir)
    print("json 镜像   =", json_dir)
    if not kf_dir.is_dir():
        sys.exit("✗ Keyframes 目录不存在: %s" % kf_dir)
    if not json_dir.is_dir():
        sys.exit("✗ json 镜像目录不存在: %s" % json_dir)

    kf_files = {Path(f).stem: f for f in glob.glob(str(kf_dir / "*.json"))}
    json_files = sorted(glob.glob(str(json_dir / "*.json")))
    print("Keyframes ep 数 = %d | json ep 数 = %d" % (len(kf_files), len(json_files)))
    print("=" * 64)

    n_desc = n_bound = n_identical = n_skipped = 0
    for jf in json_files:
        jp = Path(jf)
        stem = jp.stem
        kf_path = kf_files.get(stem)
        if not kf_path:
            print(f"  ⚠ {jp.name}: Keyframes 中无同名文件，跳过")
            n_skipped += 1
            continue
        kd = load(kf_path)
        jd = load(jp)
        if kd is None or jd is None:
            n_skipped += 1
            continue
        kl = labels_of(kd)
        jl = labels_of(jd)
        if kl is None or jl is None:
            print(f"  ⚠ {jp.name}: 任一侧无 label/ranges，跳过")
            n_skipped += 1
            continue
        if len(kl) != len(jl):
            print(f"  ⚠ {jp.name}: 段数不同 (Keyframes={len(kl)} json={len(jl)})，跳过防错位")
            n_skipped += 1
            continue

        desc_changes = []   # (i, old, new)
        bound_diffs = []    # (i, (js,je), (ks,ke))
        for i in range(len(kl)):
            ks, ke = kl[i].get("start"), kl[i].get("end")
            js, je = jl[i].get("start"), jl[i].get("end")
            if (ks, ke) != (js, je):
                bound_diffs.append((i, (js, je), (ks, ke)))
            if desc_of(kl[i]) != desc_of(jl[i]):
                desc_changes.append((i, desc_of(jl[i]), desc_of(kl[i])))

        if not desc_changes and not bound_diffs:
            n_identical += 1
            continue

        print(f"  ~ {jp.name}:")
        if desc_changes:
            print(f"      将更新 description {len(desc_changes)} 处:")
            for i, old, new in desc_changes:
                print(f"        [{i}] {old!r} → {new!r}")
        if bound_diffs:
            tag = "（将一并对齐）" if a.bounds else "（默认不动，加 --bounds 对齐）"
            print(f"      段边界差异 {len(bound_diffs)} 处 {tag}:")
            for i, (js, je), (ks, ke) in bound_diffs:
                print(f"        [{i}] 镜像({js},{je}) → Keyframes({ks},{ke})")

        if a.apply:
            for i, _, new in desc_changes:
                jl[i]["description"] = new
            if a.bounds:
                for i, _, (ks, ke) in bound_diffs:
                    jl[i]["start"] = ks
                    jl[i]["end"] = ke
            bak = jp.with_suffix(".json.bak")
            if not bak.exists():
                jp.rename(bak)  # 写前兜底
            jp.write_text(json.dumps(jd, ensure_ascii=False, indent=2), encoding="utf-8")
            if bak.exists():
                bak.unlink()     # 写完即清
        n_desc += len(desc_changes)
        n_bound += len(bound_diffs)

    mode = "写盘" if a.apply else "预览(dry-run)"
    print(f"\n[{mode}] 更新 description 字段数 = {n_desc} | 段边界差异处 = {n_bound} | "
          f"完全一致跳过 = {n_identical} | 跳过(段数/缺文件) = {n_skipped}")
    if not a.apply:
        print("（未加 --apply，仅预览。确认无误后加 --apply 写回；要连段边界对齐加 --bounds）")


if __name__ == "__main__":
    main()
