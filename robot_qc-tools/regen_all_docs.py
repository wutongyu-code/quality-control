#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""裁剪后的收尾流水线：推进标注 json 坐标（20261009_AF3A-5 系列 8 个文档）。

为什么必须做：trim 只裁 HDF5，**不改任何 json**。裁剪后 HDF5 帧数变了，
而 quality_check/json/<doc>/ 与 quality_check/Keyframes/<doc>/ 里的帧号还是
【裁剪前旧坐标】—— 直接交 label_inject 会让下游帧号整体错位。

步骤（对应 run_doc_pipeline.py 的第 1/4/5/6 步，跳过已完成的第 3 步 trim）：
  stage   : regen_keyframes_json.py --doc D --stage-only
            读 Keyframes 旧 json 的 valid_segment 算新坐标 → 写暂存 quality_check/json/<doc>/
            （compute_new 是纯 json 计算，不读 HDF5；闸 A 对 --stage-only 例外）
  push    : regen_keyframes_json.py --doc D --apply-staged
            暂存件推进前端位 Keyframes/<doc>/（旧 json 备份为 <ep>.prettrim.json.bak）
            ⚠️ 闸 B：已有 .prettrim.json.bak 的 ep 会 [skip]，绝不会二次平移
  refresh : refresh_episodes_meta.py --doc D --allow-untrimmed   （刷 episodes.json 底栏元数据）
  drop    : drop_missing_episodes.py --doc D --trash-keyframes    （清幽灵索引+回收无源标注，只搬不删）

用法（不加 --apply 即各脚本的 dry-run，只打印不写盘）：
  python3 regen_all_docs.py --steps stage                # 预览新坐标
  python3 regen_all_docs.py --steps stage --apply        # 写暂存
  python3 regen_all_docs.py --steps push --apply         # 推进 Keyframes
  python3 regen_all_docs.py --steps stage,push,refresh,drop --apply
后台：
  nohup python3 regen_all_docs.py --steps stage,push --apply > /tmp/regen_all8.log 2>&1 &
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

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

STEP_CMD = {
    "stage": ["regen_keyframes_json.py", "--doc", "{doc}", "--stage-only"],
    "push": ["regen_keyframes_json.py", "--doc", "{doc}", "--apply-staged"],
    "refresh": ["refresh_episodes_meta.py", "--doc", "{doc}", "--allow-untrimmed"],
    "drop": ["drop_missing_episodes.py", "--doc", "{doc}", "--trash-keyframes"],
}

ap = argparse.ArgumentParser()
ap.add_argument("--steps", default="stage",
                help="逗号分隔：stage,push,refresh,drop（默认 stage）")
ap.add_argument("--apply", action="store_true", help="写盘开关；不加即 dry-run")
ap.add_argument("docs", nargs="*", help="要处理的 doc，默认全部 8 个")
args = ap.parse_args()

steps = [s.strip() for s in args.steps.split(",") if s.strip()]
bad = [s for s in steps if s not in STEP_CMD]
if bad:
    sys.exit(f"[ERR] 未知步骤 {bad}，可选：{list(STEP_CMD)}")
DOCS = args.docs or DEFAULT_DOCS

for i, step in enumerate(steps, 1):
    print(f"\n{'#' * 62}\n##### STEP {i}/{len(steps)}: {step} "
          f"{'(--apply 写盘)' if args.apply else '(dry-run 仅预览)'}\n{'#' * 62}", flush=True)
    for doc in DOCS:
        cmd = [sys.executable, "-u", os.path.join(HERE, STEP_CMD[step][0])]
        cmd += [x.replace("{doc}", doc) for x in STEP_CMD[step][1:]]
        if args.apply:
            cmd.append("--apply")
        print(f"\n$ {' '.join(cmd)}", flush=True)
        rc = subprocess.run(cmd).returncode
        print(f"--- [{step}] {doc} rc={rc} ---", flush=True)

print("\n" + "=" * 62, flush=True)
print("===== PIPELINE FINISHED =====", flush=True)
print("下一步：四数对账（源HDF5 == json标注 == Keyframes == 索引）后再 copy 到 label_inject", flush=True)
