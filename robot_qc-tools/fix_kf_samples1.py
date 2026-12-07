#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fix_kf_samples1.py —— 仅补修 samples_1 下两 ep 的 Keyframes 段平移。

背景：restore_full_rebuild.py 二跑时 shift_keyframes 在 gvfs 上 shutil.copy2 崩于
chmod(Errno 95)，但 copy2 已先把【未平移的原始】samples_1 json 内容写成了 .prerestore，
于是三跑的「.prerestore 存在即跳过」误判 samples_1 已平移而跳过 → samples_1 段仍停在
裁剪空间（偏移未加）。samples_2 三跑已正确平移（[28,528]/[55,372]），本脚本只动 samples_1。

做法（每条 ep）：
  1) 删除 run2 崩留的伪 .prerestore（它是不含平移的原始副本，会骗过 skip 检查）
  2) shutil.copyfile 正规备份未平移原始（gvfs 安全，不碰 chmod）
  3) valid_segment 各段 +offset（offset 与 restore_full_rebuild 完全一致：191418→24 / 191632→53）
  4) 写回 json

⚠️ 写 SMB 前须停站（关 8000 + watchdog）+ 禁 cron 自愈。
⚠️ 默认 dry-run，加 --apply 才写盘。

服务器运行（停站后）：
  python3 ~/fix_kf_samples1.py
  python3 ~/fix_kf_samples1.py --apply
"""
import os
import sys
import json
import shutil

KF = "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/Keyframes"
DOC = "20261014_pazhou_buchong_samples_1"
OFF = {"robot_data_20261014_191418": 24, "robot_data_20261014_191632": 53}


def process(ep, off, apply):
    f = os.path.join(KF, DOC, f"{ep}.json")
    print("\n" + "-" * 64)
    print(f"EP: {ep}  doc={DOC}  offset=+{off}")
    print("-" * 64)
    if not os.path.exists(f):
        print(f"  [skip] 不存在: {f}")
        return
    pre = f + ".prerestore"
    d = json.loads(open(f, encoding="utf-8").read())
    vs = d.get("valid_segment")
    print(f"  [当前] valid_segment = {vs}")

    if not apply:
        print("  （dry-run，未写盘。加 --apply 执行）")
        return

    # 1) 清掉 run2 崩留的伪 .prerestore（未平移原始副本，会骗 skip）
    if os.path.exists(pre):
        os.remove(pre)
        print(f"  [1] 已删除 run2 崩留的伪 .prerestore")
    # 2) 正规备份（未平移原始，gvfs 安全用 copyfile）
    shutil.copyfile(f, pre)
    print(f"  [2] 已备份未平移原始 -> {pre}")
    # 3) 平移
    if isinstance(vs, list) and vs:
        for s in vs:
            s["start"] = int(s["start"]) + off
            s["end"] = int(s["end"]) + off
        tmp = f + ".writing"
        json.dump(d, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        os.replace(tmp, f)
        print(f"  [3] 段已平移 +{off} -> {vs}")
        print(f"  [done] {ep} samples_1 已平移至原始空间")
    else:
        print(f"  [warn] 无 valid_segment，未改动")


def main():
    args = sys.argv[1:]
    apply = "--apply" in args
    print("=" * 64)
    print(f"补修 samples_1 Keyframes 段  apply={apply}")
    print("=" * 64)
    if apply:
        print("⚠️ --apply：请确保 8000 站已停（含 watchdog）且 cron 自愈已禁用！")
    for ep, off in OFF.items():
        process(ep, off, apply)


if __name__ == "__main__":
    main()
