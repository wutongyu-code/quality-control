#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""串行跑 20261009_AF3A-5 系列文档的 trim（先 unblock-stale 清伪备份，再裁剪）。

⚠️ 必须串行：并发跑会写同一个 /tmp/trim_tmp/<ep>.trim.tmp.hdf5（同名竞争），
   且 gvfs/SMB 写压力翻倍。脚本启动时会自动检测并拒绝与其它 trim 进程并发。

每个 doc 两步：
  ① --unblock-stale --apply   把上一轮 ABORT 留下的 .bak（bak_sz==src_sz）隔离，
                             已真裁的（src_sz != bak_sz）自动 keep，不会误伤；
  ② --apply --no-mp4          正式裁剪（mp4 之后用 rebuild_mp4_after_trim.py 统一重建）。

用法：
  python3 trim_all_docs.py                      # 跑全部 8 个文档
  python3 trim_all_docs.py <doc1> <doc2> ...    # 只跑指定的文档
后台：
  nohup python3 trim_all_docs.py > /tmp/trim_all8.log 2>&1 &
进度（注意 [done]/[汇总]/[plan] 未带 flush，进程结束才落盘；用带 flush 的行计数）：
  grep -c '临时文件校验通过' /tmp/trim_all8.log
"""
import subprocess
import sys
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "trim_hdf5_by_keyframes.py")

DEFAULT_DOCS = [
    "20261009_AF3A-5_approach_cart",
    "20261009_AF3A-5_approach_shelf",
    "20261009_AF3A-5_approach_shelf_bucai",
    "20261009_AF3A-5_pickup_goods",
    "20261009_AF3A-5_place_goods",
    "20261009_AF3A-5_retreat",
    "20261009_AF3A-5_standby",
    "20261009_AF3A-5_turn_left",
]
# 命令行参数可覆盖要跑的 doc 列表（默认全部 8 个）
DOCS = sys.argv[1:] or DEFAULT_DOCS


def run(args):
    """调用 trim_hdf5_by_keyframes.py（⚠️ 必须带上 SCRIPT 路径）。"""
    print(f"\n$ python3 trim_hdf5_by_keyframes.py {' '.join(args)}", flush=True)
    return subprocess.run([sys.executable, SCRIPT] + args).returncode


# 防呆：不允许与其它 trim 进程并发
out = subprocess.run(["pgrep", "-af", "trim_hdf5_by_keyframes"],
                     capture_output=True, text=True).stdout.strip()
others = [l for l in out.splitlines() if "trim_all_docs" not in l]
if others:
    sys.exit(f"[ABORT] 检测到其它 trim 进程仍在跑，先等它结束"
             f"（避免 /tmp/trim_tmp 同名竞争）：\n{others}")

for i, doc in enumerate(DOCS, 1):
    print(f"\n{'=' * 60}\n===== [{i}/{len(DOCS)}] DOC {doc} =====\n{'=' * 60}", flush=True)
    run(["--doc", doc, "--unblock-stale", "--apply"])
    rc = run(["--doc", doc, "--apply", "--no-mp4"])
    print(f"----- [{i}/{len(DOCS)}] {doc} 结束，rc={rc} -----", flush=True)

print("\n" + "=" * 60, flush=True)
print("===== ALL DOCS FINISHED =====", flush=True)
