# -*- coding: utf-8 -*-
"""
clean_my_data.py — 机器人质检数据(pass.h5 / fail.h5)一键清洗脚本（小白友好）

你要做的只有三步：
  1) 双击 setup_env.bat        （第一次用，装好 Python 依赖，只需一次）
  2) 把要清洗的 .h5 放进 real/ 目录（已放好 recovered 的 fail.h5 / pass.h5）
  3) 双击 run_clean.bat        或命令行跑: python clean_my_data.py

脚本流程：校验 → 重采样50Hz → 越界裁剪 → 异常检测 → 双写 HDF5/Parquet
          → 报告 → 周报 → 可视化看板 → 训练集分层抽样
清洗结果全部输出到 real/cleaned/ 目录。
"""

import os
import sys

# ── 让脚本能找到清洗工具包 robot_qc_cleaning（无需手动设 PYTHONPATH）──
PROJ = r"D:\robot_qc_cleaning"
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

from robot_qc_cleaning import (
    run_pipeline, write_outputs, write_reports,
    write_weekly, write_dashboard, write_splits, load_config,
)

# ── 输入 / 输出路径（按你的实际目录改这里即可）──
BASE = r"C:\Users\继续努力加油\WorkBuddy\2026-07-21-11-32-18\robot_qc\cloud_deploy\data_clean_method"
REAL = os.path.join(BASE, "real")
OUT = os.path.join(REAL, "cleaned")
os.makedirs(OUT, exist_ok=True)

# 只使用真实存在且非空的 .h5（空桩/损坏文件会自动跳过）
CANDIDATES = [os.path.join(REAL, "pass.h5"), os.path.join(REAL, "fail.h5")]
INPUTS = []
for p in CANDIDATES:
    if os.path.exists(p) and os.path.getsize(p) > 0:
        INPUTS.append(p)

if not INPUTS:
    print("没有可清洗的 .h5 文件，请把数据放到:", REAL)
    sys.exit(1)

print("待清洗文件:")
for p in INPUTS:
    print("  -", p, f"({os.path.getsize(p)} bytes)")

# ── 1) 跑清洗流水线（默认阈值：重采样50Hz + 越界裁剪 + 双写）──
cfg = load_config()                 # 默认 sane defaults；要改阈值见文末说明
res = run_pipeline(INPUTS, cfg)

# ── 2) 写出全部产物 ──
write_outputs(res, OUT, cfg)        # cleaned.h5 / episodes.parquet / frames.parquet / issues.*
write_reports(res, OUT, cfg)        # report.json / summary.json / issues.csv
write_weekly(res, OUT, cfg)         # weekly_report.md / .json
write_dashboard(res, OUT, cfg)      # dashboard.html / cleaned_state.json
write_splits(res, OUT, cfg)         # splits.* / frames_train|val|test.parquet

# ── 3) 打印汇总 ──
s = res.summary()
print("=" * 60)
print("清洗完成！")
print(f"  回合总数      : {s['n_episodes']}")
print(f"  文件级问题    : {s['n_file_issues']}")
print(f"  问题总数      : {s['total_issues']}")
print("  按清洗结论    :", s["by_status"])
print("  按最高严重度  :", s["by_max_severity"])
if s["by_issue_code"]:
    top = sorted(s["by_issue_code"].items(), key=lambda x: -x[1])[:8]
    print("  TOP 问题码    :", ", ".join(f"{k}={v}" for k, v in top))
print("=" * 60)
print("产物目录:", OUT)

# ── 想调阈值？把下面几行取消注释，或写 config.yaml 用 -c 传入 ──
# cfg.resample = True; cfg.target_hz = 50.0
# cfg.clip_mode = "clip"        # none=不处理 / clip=裁剪 / flag=只标记
# cfg.repair_spikes = False     # True=自动修复尖刺
# cfg.nan_max_frac = 0.50
