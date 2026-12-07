#!/usr/bin/env python3
# clean_json_keyframes_bak.py
# 清理 Keyframes/<doc>/*.json.bak 备份文件
# （sync_description_keyframes_to_mirror.py / backfill 写盘前自动生成）。
# 默认 dry-run 仅列出；--apply 才删除。只匹配 *.json.bak，绝不碰真 .json。
import argparse
import os
import sys

DEFAULT_QC = "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--qc", default=DEFAULT_QC, help="SMB_QUALITY_CHECK 根目录")
    ap.add_argument("--apply", action="store_true", help="实际删除（默认仅预览）")
    args = ap.parse_args()

    kf = os.path.join(args.qc, "Keyframes")
    if not os.path.isdir(kf):
        print(f"[err] 找不到 Keyframes 目录: {kf}")
        sys.exit(1)

    found = []
    for doc in sorted(os.listdir(kf)):
        d = os.path.join(kf, doc)
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if fn.endswith(".json.bak"):
                found.append(os.path.join(d, fn))

    if not found:
        print("[ok] 未发现任何 .json.bak，无需清理")
        return

    print(f"[预览] 共发现 {len(found)} 个 .json.bak")
    for p in found:
        print("  " + p)

    if not args.apply:
        print("\n这是 dry-run，未删除任何文件。确认无误后加 --apply 执行。")
        return

    n = 0
    for p in found:
        try:
            os.remove(p)
            n += 1
        except Exception as e:
            print(f"[warn] 删除失败 {p}: {e}")
    print(f"\n[done] 已删除 {n}/{len(found)} 个 .json.bak")


if __name__ == "__main__":
    main()
