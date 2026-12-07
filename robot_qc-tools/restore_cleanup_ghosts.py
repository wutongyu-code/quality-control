#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""restore_cleanup_ghosts.py
──────────────────────────────────────────────────────────────────────────
clear_ghost_cleanup_entries.py --apply 的反向操作（可逆）：
  把 quality_check/.qc_trash_cleanup_ghosts/<doc>__<ep>.json
  移回 quality_check/outcome/<doc>/不合格/<ep>.json

只恢复「非典型 cases」文档（EXCLUDE 9 个），这 9 个文档的幽灵条目
（共 159 条）留在 .qc_trash_cleanup_ghosts/ 不动 —— 符合大D「除了那九个
进入典型案例页面的文档，其它的全部恢复原来样子」的指令。

默认 dry-run 预览；--apply 才真正移回。
路径硬编码自 config.SMB_QUALITY_CHECK（与 config.py:49-52 一致），
可用环境变量 SMB_QUALITY_CHECK 覆盖，因此可从服务器任意 cwd 运行。

用法（服务器，任意 cwd）：
  python3 restore_cleanup_ghosts.py            # dry-run 预览，确认数量
  python3 restore_cleanup_ghosts.py --apply    # 真正移回（移动=移回原路径，可逆）
──────────────────────────────────────────────────────────────────────────
"""
import os
import sys
import time
import shutil
from pathlib import Path

# 与 config.py:49-52 保持一致；允许 env 覆盖
QC = Path(os.environ.get(
    "SMB_QUALITY_CHECK",
    "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check",
))

# 9 个典型 cases 文档（逐字取自 frontend/typical_cases_data.js），其幽灵条目不恢复
EXCLUDE = {
    "20260924_26AF3B060004_close_door",
    "20260924_26AF3B060004_pull_door",
    "20260905_26AF3B060004_pazhou_pushdoor",
    "20260905_26AF3B060004_pazhou_slidedoor",
    "20260916_26AF3B060004_pazhou_1",
    "20260916_26AF3B060004_pazhou_2",
    "20261014_pazhou_buchong_samples_1",
    "20261014_pazhou_buchong_samples_2",
    "20261014_pazhou_buchong_samples_3",
}


def _move_with_retry(src, dst, tries=3):
    """gvfs/SMB 搬运可能遇 busy 瞬时失败，重试几次再放弃。"""
    last = None
    for i in range(tries):
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            return True, None
        except Exception as e:  # noqa: BLE001
            last = e
            if i < tries - 1:
                time.sleep(2)
    return False, str(last)


def main():
    apply = "--apply" in sys.argv
    ghosts = QC / ".qc_trash_cleanup_ghosts"
    outcome = QC / "outcome"

    if not ghosts.is_dir():
        print("[error] 幽灵目录不存在: %s" % ghosts)
        return

    files = sorted(ghosts.glob("*.json"))
    print("=" * 70)
    print(" ghosts 目录: %s" % ghosts)
    print(" outcome 根 : %s" % outcome)
    print(" EXCLUDE 文档数: %d（其条目留在 ghosts，不恢复）" % len(EXCLUDE))
    print(" ghost JSON 总数: %d | apply=%s" % (len(files), apply))
    print("=" * 70)

    excluded = 0          # 落在 9 个 EXCLUDE 文档 -> 跳过
    plan = []             # 拟移回 (src, dst, doc, ep)
    bad_name = 0
    for f in files:
        stem = f.stem
        if "__" not in stem:
            bad_name += 1
            print("  [warn] 文件名无 '__' 分隔，跳过: %s" % f.name)
            continue
        doc_id, ep = stem.split("__", 1)
        if doc_id in EXCLUDE:
            excluded += 1
            continue
        dst = outcome / doc_id / "不合格" / f.name
        plan.append((f, dst, doc_id, ep))

    print("[统计] 总数=%d  排除(典型cases)=%d  拟恢复=%d  坏名=%d"
          % (len(files), excluded, len(plan), bad_name))

    # 安全闸：拟恢复数必须 == 1064，否则强烈告警
    if len(plan) != 1064:
        print("  ⚠⚠⚠ 拟恢复数=%d 不等于预期的 1064！请先核对 EXCLUDE / ghosts 目录，"
              "确认无误再 --apply。" % len(plan))

    by_doc = {}
    for f, dst, doc_id, ep in plan:
        by_doc.setdefault(doc_id, 0)
        by_doc[doc_id] += 1

    if not apply:
        # dry-run：只打印分布 + 前几条 SRC/DST 样本
        print("\n[dry-run] 按 doc 分布（恢复目标数）：")
        for d in sorted(by_doc, key=lambda x: -by_doc[x]):
            print("   %-45s %d" % (d, by_doc[d]))
        print("\n[dry-run] SRC/DST 样本（前 3 条）：")
        for f, dst, doc_id, ep in plan[:3]:
            print("   SRC %s" % f)
            print("   DST %s" % dst)
        print("\n[dry-run] 预览完毕，共 %d 条将移回。加 --apply 执行（移动=移回原路径，可逆）。"
              % len(plan))
        return

    # ---- --apply ----
    moved = 0
    skip_exist = 0
    failed = 0
    for f, dst, doc_id, ep in plan:
        if dst.exists():
            # 目标已存在 -> 不覆盖，避免丢失重新生成的 outcome JSON
            print("  [skip-exist] 目标已存在，不覆盖: %s" % dst)
            skip_exist += 1
            continue
        ok, err = _move_with_retry(f, dst)
        if ok:
            moved += 1
        else:
            failed += 1
            print("  [error] 移动失败: %s -> %s : %s" % (f, dst, err))

    print("\n[apply] 已移回 %d 条  跳过(目标已存在)=%d  失败=%d"
          % (moved, skip_exist, failed))
    print("        保留在 ghosts 的: 排除=%d + 坏名=%d + 跳过=%d + 失败源=%d"
          % (excluded, bad_name, skip_exist, failed))

    # 清扫描缓存，使 cleanup 页下次重扫
    cache = Path("/tmp/qc_failed_cache.json")
    if cache.exists():
        try:
            cache.unlink()
            print("[cache] 已删除 /tmp/qc_failed_cache.json")
        except OSError as e:
            print("[warn] 删缓存失败: %s" % e)

    print("  ⚠ 必须重启 gunicorn 让所有 worker 清内存缓存，cleanup 页才会显示新数量（≈1064 待删除）。")


if __name__ == "__main__":
    main()
