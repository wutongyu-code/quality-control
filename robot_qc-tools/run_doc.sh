#!/bin/bash
# ============================================================
# 一键裁剪流水线（apply 版）—— pazhou_pushdoor
# 用法：
#   bash run_pushdoor.sh                         # 默认跑 pazhou_pushdoor
#   bash run_pushdoor.sh <其它doc_id>            # 也可指定别的文档
# 适用前提：已确认 dry-run 干净、无不合格 HDF5 需人工清理
# 关键点：
#   --skip-manual : 跳过「第2步人工清理」暂停（无需清理时用）
#   --no-survey   : 跳过第0步重复体检（已核验过，省一遍 gvfs 读取耗时）
#   --keep-going  : 某步失败也继续且不弹交互询问（真正无人值守）
#   --log         : 显式指定日志，便于末尾自动补建 mp4 时 grep
# 收尾：自动检测第3步 mp4 假失败（gvfs 瞬时读），有则幂等补建
# ============================================================
DOC=${1:-20260905_26AF3B060004_pazhou_pushdoor}
LOG=/tmp/pipeline_${DOC}_$(date +%Y%m%d_%H%M%S).log

cd ~/robot_qc/robot_qc-tools || exit 1
conda deactivate 2>/dev/null || true   # 避开 conda base 缺 numpy/h5py

echo ">>> [$(date +%H:%M:%S)] 开始裁剪：$DOC"
python3 run_doc_pipeline.py --doc "$DOC" --apply --skip-manual --no-survey --keep-going --log "$LOG"
echo ">>> [$(date +%H:%M:%S)] 流水线主体结束，日志：$LOG"

# —— 坑13：第3步 mp4 重建可能因 gvfs 瞬时读假失败，HDF5 已裁好，补建即可 ——
if grep -q "build_one 返回 failed" "$LOG"; then
  echo ">>> 检测到 mp4 重建失败，自动幂等补建..."
  python3 rebuild_mp4.py --doc "$DOC"
else
  echo ">>> 第3步 mp4 全部成功，无需补建"
fi

echo ">>> 完成。请到 8000 站 Ctrl+F5 强刷，并跑 verify_pushdoor.sh 核验"
