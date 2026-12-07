#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fix_kf_double_shift.py —— 修正 samples_1 被双平移（apply 跑两次）的段。

背景：fix_kf_samples1.py 的 --apply 被误执行两次，导致 samples_1 两 ep 的
valid_segment 被 +offset 加了两次（191418: [0,504]→[24,528]→[48,552]；
191632: [0,319]→[53,372]→[106,425]）。samples_2 不受影响（它只由 restore_full_rebuild 平移一次）。

本脚本用【第一次 --apply 的确定正确值】直接写回：
  191418 -> [{'start':24,'end':528}]
  191632 -> [{'start':53,'end':372}]
当前（错误）json 先备份为 .doublebad，再覆盖写回正确值。不动 samples_2/视频/源。

⚠️ 写 SMB 前须停站（关 8000 + watchdog）+ 禁 cron 自愈。
⚠️ 默认 dry-run，加 --apply 才写盘。

服务器运行（停站后）：
  python3 ~/fix_kf_double_shift.py
  python3 ~/fix_kf_double_shift.py --apply
"""
import os
import sys
import json
import shutil

KF = "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/Keyframes"
DOC = "20261014_pazhou_buchong_samples_1"
# 第一次 --apply 的确定正确值（单平移结果）
CORRECT = {
    "robot_data_20261014_191418": [{"start": 24, "end": 528}],
    "robot_data_20261014_191632": [{"start": 53, "end": 372}],
}


def process(ep, seg, apply):
    f = os.path.join(KF, DOC, f"{ep}.json")
    print("\n" + "-" * 64)
    print(f"EP: {ep}  doc={DOC}")
    print("-" * 64)
    if not os.path.exists(f):
        print(f"  [skip] 不存在: {f}")
        return
    d = json.loads(open(f, encoding="utf-8").read())
    cur = d.get("valid_segment")
    print(f"  [当前] valid_segment = {cur}")
    print(f"  [目标] valid_segment = {seg}")
    if not apply:
        print("  （dry-run，未写盘。加 --apply 执行）")
        return
    # 备份当前（错误）json
    bad = f + ".doublebad"
    shutil.copyfile(f, bad)
    print(f"  [1] 当前错误值已备份 -> {bad}")
    d["valid_segment"] = seg
    tmp = f + ".writing"
    json.dump(d, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, f)
    print(f"  [2] 已写回正确值 {seg}")
    print(f"  [done] {ep} samples_1 已修正为单平移正确值")


def main():
    args = sys.argv[1:]
    apply = "--apply" in args
    print("=" * 64)
    print(f"修正 samples_1 双平移  apply={apply}")
    print("=" * 64)
    if apply:
        print("⚠️ --apply：请确保 8000 站已停（含 watchdog）且 cron 自愈已禁用！")
    for ep, seg in CORRECT.items():
        process(ep, seg, apply)


if __name__ == "__main__":
    main()
