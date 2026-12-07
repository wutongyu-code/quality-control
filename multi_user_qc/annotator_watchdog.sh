#!/bin/bash
# 8100 标注模型服务守护（普通用户空间，无需 sudo）。
# 解决 ②：8100(annotator_model.py/uvicorn) 原先无守护，停站铁律要手动 pkill 且不会自动拉起。
# flock 单例 + 10s 自愈：annotator_model.py 死则自动重启。由 crontab 分钟级拉起。
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
# 2026-11-26: 多卡推理开关；设 0 回滚到单卡
export QC_MULTIGPU=${QC_MULTIGPU:-1}
export QC_NGPU=${QC_NGPU:-4}
# ⚠️ annotator_model.py 实际在 backend/ 子目录（不在 multi_user_qc/ 根），必须 cd 进去再起，
#    否则 python3 找不到文件（2026-11-03 实证：日志报 can't open file .../multi_user_qc/annotator_model.py）。
#    annotator_model.py 内部用 _find_upwards 找 config/权重（与 cwd 解耦），cd 到 backend 与手工启动一致。
cd /home/lijingjun/lzh/annotator/backend
LOG=/tmp/qc-annotator.log
LOCK="/tmp/qc-annotator.lock"
exec 200>"$LOCK"
flock -n 200 || exit 0
echo "[annotator-watchdog $(date)] 启动" >> "$LOG"
while true; do
  # 用进程存在性判断，不靠 health（避免与 8000/gunicorn 健康混淆）
  if pgrep -f "annotator_model.py" >/dev/null 2>&1; then
    sleep 10
    continue
  fi
  echo "[annotator-watchdog $(date)] 启动 annotator_model.py (8100)" >> "$LOG"
  # setsid 脱离终端，SSH 断开不退出。
  setsid python3 -u annotator_model.py >> "$LOG" 2>&1 &
  sleep 5
done
