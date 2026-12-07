#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fix_labels_to_valid.py —— 把越界 label 钳制进 valid_segment（标签一致性修复）。

背景：verify_doc_labels.py 的 C3 检查发现，重新处理数据后部分 ep 的 label[start,end]
超出 valid_segment（valid_segment 被重新推导、范围变化，旧 label 仍指向旧范围）。
label 不参与裁剪（裁剪以 valid_segment 为保留集），但越界 label 属标注不一致，
本脚本按规则修复到 valid_segment 内：

  · label 起点 < valid_start（向前越界）→ 起点改为 valid_start（有效段首帧）
  · label 终点 > valid_end（向后越界）→ 终点改为 valid_end（有效段尾帧）
  · label 与 valid_segment 完全无重叠（整段在有效段之前或之后）→ 整条删除
  · label 已在 valid_segment 内 → 不动

支持 valid_segment 为多段：合并后逐 label 找最佳重叠段钳制（落单段内即通过 C3）。
删除/改写前对原文件做 .fix_labels.bak 备份（gio copy，可还原）。

用法（服务器，cwd=robot_qc-tools）：
  python3 fix_labels_to_valid.py --doc <doc>            # 演练：打印每处变更，不写盘
  python3 fix_labels_to_valid.py --doc <doc> --apply    # 真实写回 Keyframes JSON
  python3 fix_labels_to_valid.py --doc <doc> --ep <ep>  # 只看/改单个 ep
退出码：0 = 正常完成（无论有无变更）；1 = 硬错误（目录缺失/写盘失败）。
"""
import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import qc_paths
qc_paths.ensure_qc_on_path()
import config  # noqa: E402

HERE = Path(__file__).resolve().parent


def merge_intervals(segs):
    """合并重叠/相邻区间 → [(a,b), ...] 升序（与 verify_doc_labels.py 同口径）。"""
    out = []
    for s in sorted((int(x["start"]), int(x["end"])) for x in segs):
        if out and s[0] <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], s[1]))
        else:
            out.append(s)
    return out


def overlap_len(s, e, a, b):
    return max(0, min(e, b) - max(s, a) + 1)


def fix_label(s, e, merged):
    """返回 (new_s, new_e, action)；action ∈ {ok, clamp, delete}。

    merged：合并后的 valid_segment 区间列表 [(a,b), ...]（raw 帧空间，与 label 同空间）。
      · 无重叠 → delete（整段在有效段外）
      · 部分/完全重叠 → clamp 到最佳重叠段（起点/终点各向段内收）
      · 已在段内 → ok（不变）
    """
    if not merged:
        return s, e, "ok"  # 无 valid_segment（旧格式）不处理
    best, best_ov = None, 0
    for a, b in merged:
        ov = overlap_len(s, e, a, b)
        if ov > best_ov:
            best_ov, best = ov, (a, b)
    if best is None or best_ov == 0:
        return s, e, "delete"
    a, b = best
    ns, ne = max(s, a), min(e, b)
    return (s, e, "ok") if (ns == s and ne == e) else (ns, ne, "clamp")


def gio(args):
    r = subprocess.run(["gio"] + args, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def gvfs_write(text, target: Path):
    """gvfs-safe 写：先删后拷（绕开 replace 死锁），从源头本地临时文件拷到 gvfs。"""
    tmp = Path(tempfile.gettempdir()) / ("fix_labels_%s.json" % target.stem)
    tmp.write_text(text, encoding="utf-8")
    gio(["remove", str(target)])
    ok, msg = gio(["copy", str(tmp), str(target)])
    try:
        tmp.unlink()
    except OSError:
        pass
    return ok, msg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--ep", help="只看/改单个 episode_id")
    ap.add_argument("--apply", action="store_true", help="默认演练不写盘；加了才写回")
    a = ap.parse_args()

    kf_dir = Path(config.SMB_QUALITY_CHECK) / "Keyframes" / a.doc
    print("Keyframes dir =", kf_dir)
    if not kf_dir.is_dir():
        print("[FAIL] Keyframes 目录不存在"); sys.exit(1)

    files = sorted(f for f in kf_dir.iterdir() if f.name.endswith(".json"))
    if a.ep:
        files = [f for f in files if f.stem == a.ep]
    print("json 文件数 = %d%s" % (len(files), " (仅 %s)" % a.ep if a.ep else ""))

    total_clamp = total_delete = total_ok = 0
    n_change_ep = 0
    write_err = 0

    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception as ex:
            print("    [跳过] %s 解析失败: %s" % (f.stem, ex)); continue
        labels = d.get("label") or []
        valid = d.get("valid_segment") or []
        if not valid:  # 旧格式：valid 由 label/theme 推导，label 即参考，不钳制
            total_ok += 1
            continue
        merged = merge_intervals(valid)
        if not labels:
            total_ok += 1
            continue

        changed = False
        new_labels = []
        ep_clamp = ep_delete = 0
        for seg in labels:
            try:
                s, e = int(seg["start"]), int(seg["end"])
            except Exception:
                new_labels.append(seg); continue
            ns, ne, act = fix_label(s, e, merged)
            if act == "delete":
                ep_delete += 1; total_delete += 1; changed = True
                print("    [删] %s: label [%d-%d] 与 valid_segment %s 无重叠 → 整条删除"
                      % (f.stem, s, e, merged))
                continue
            if act == "clamp":
                ep_clamp += 1; total_clamp += 1; changed = True
                print("    [钳] %s: label [%d-%d] → [%d-%d]  (valid_segment %s)"
                      % (f.stem, s, e, ns, ne, merged))
                seg = dict(seg); seg["start"] = ns; seg["end"] = ne
            new_labels.append(seg)

        if changed:
            n_change_ep += 1
            d["label"] = new_labels
            if a.apply:
                bak = Path(str(f) + ".fix_labels.bak")
                if not bak.exists():
                    ok, msg = gio(["copy", str(f), str(bak)])
                    if not ok:
                        print("    [warn] %s 备份失败：%s（仍继续写回）" % (f.stem, msg.strip()))
                ok, msg = gvfs_write(json.dumps(d, ensure_ascii=False, indent=2), f)
                if ok:
                    print("    [写] %s 已写回（钳%d 删%d）" % (f.stem, ep_clamp, ep_delete))
                else:
                    write_err += 1
                    print("    [ERR] %s 写回失败：%s" % (f.stem, msg.strip()))
            else:
                print("    [演练] %s 拟变更：钳%d 删%d（加 --apply 写回）" % (f.stem, ep_clamp, ep_delete))
        else:
            total_ok += 1

    print("\n" + "=" * 64)
    print("[汇总] doc=%s  变更ep=%d  钳制label=%d  删除label=%d  无变更ep=%d"
          % (a.doc, n_change_ep, total_clamp, total_delete, total_ok))
    print("       模式=%s%s" % ("真实写回" if a.apply else "演练（未写盘）",
                                "  ⚠️写盘失败%d处" % write_err if write_err else ""))
    sys.exit(1 if write_err else 0)


if __name__ == "__main__":
    main()
