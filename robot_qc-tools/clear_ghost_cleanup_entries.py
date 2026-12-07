#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""clear_ghost_cleanup_entries.py
──────────────────────────────────────────────────────────────────────────
清除清理队列中的「幽灵条目」：源 HDF5 已被删（进了 .qc_trash 或直接没了），
但 outcome/<doc>/不合格/<ep>.json 残留 → list_bad(locate=False) 仍标 active，
locate=True 才显 not_found。把这些残留 outcome JSON 移到 trash（可恢复，非 rm），
队列即不再显示它们。

只动 status=="not_found" 的条目；真待删(status=active,源还在) 与 已回收(trashed) 一律不动。

做法（可逆，移到 trash）：
  outcome/<doc>/不合格/<ep>.json  →  <SMB_QUALITY_CHECK>/.qc_trash_cleanup_ghosts/<doc>__<ep>.json

默认 dry-run 预览；--apply 才真移动。
依赖：qc_paths/config/qc_cleanup（与 trim/verify 同目录 robot_qc-tools 下运行）。

用法（服务器 robot_qc-tools 目录）：
  python3 clear_ghost_cleanup_entries.py              # dry-run 预览，确认数量
  python3 clear_ghost_cleanup_entries.py --apply      # 真正移动（移动=移到 trash，非 rm）
──────────────────────────────────────────────────────────────────────────
"""
import sys
import time
import shutil
from pathlib import Path

import qc_paths
qc_paths.ensure_qc_on_path()
import config
import qc_cleanup


def _move_with_retry(src, dst, tries=3):
    """gvfs/SMB 搬运可能遇 busy 瞬时失败，重试几次再放弃。"""
    last = None
    for i in range(tries):
        try:
            shutil.move(str(src), str(dst))
            return True
        except Exception as e:  # noqa: BLE001
            last = e
            if i < tries - 1:
                time.sleep(2)
    print("  [error] 移动失败（已重试%d次）: %s -> %s : %s" % (tries, src, dst, last))
    return False


def main():
    # 强制重扫，避免命中旧的内存/磁盘扫描缓存（/tmp/qc_failed_cache.json）
    qc_cleanup.invalidate_scan_cache()
    items = qc_cleanup.list_bad(locate=True, fast=False, with_video_only=False)
    ghosts = [it for it in items if it["status"] == "not_found"]

    print("[统计] 列表总数=%d  幽灵(not_found)=%d" % (len(items), len(ghosts)))
    print("        真待删(active,源还在) 与 已回收(trashed) 均不动")

    trash = Path(config.SMB_QUALITY_CHECK) / ".qc_trash_cleanup_ghosts"
    trash.mkdir(parents=True, exist_ok=True)

    apply = "--apply" in sys.argv
    moved = 0
    for it in ghosts:
        jp = Path(it["json_path"])
        if not jp.exists():
            print("  [skip] 源JSON已不在: %s/%s" % (it["doc_id"], it["episode_id"]))
            continue
        dest = trash / ("%s__%s.json" % (it["doc_id"], it["episode_id"]))
        if apply:
            if _move_with_retry(jp, dest):
                moved += 1
        else:
            print("  [dry] would move %s/%s  <-  %s" % (it["doc_id"], it["episode_id"], jp))

    if apply:
        qc_cleanup.invalidate_scan_cache()  # 数据变了，下次 list 重扫
        print("[apply] 已移动 %d 条幽灵 outcome JSON → %s（可恢复：移回原路径即可）"
              % (moved, trash))
        print("  ⚠ 重启 gunicorn 让所有 worker 清除扫描缓存，cleanup 页才会显示新数量（≈399）")
    else:
        print("\n[dry-run] 预览完毕，共 %d 条将移动。加 --apply 执行（移动=移到 trash，非 rm）。"
              % len(ghosts))


if __name__ == "__main__":
    main()
