#!/bin/bash
# 磁盘水位告警（③）：根盘使用率超阈值则写日志 + touch 告警标记。
# 由 crontab 每 10 分钟触发。根盘写满会导致 8000 崩站 / video_cache 撑爆。
THRESH=85
LOG=/tmp/qc-disk-watch.log
MARK=/tmp/qc-disk-full
USED=$(df -P / | awk 'NR==2{gsub("%","");print $5}')
echo "[disk-watch $(date)] 根盘使用率 ${USED}%" >> "$LOG"
if [ "${USED:-0}" -ge "$THRESH" ]; then
  touch "$MARK"
  echo "[disk-watch $(date)] WARNING 根盘 ${USED}% >= ${THRESH}%，video_cache 可能撑爆根盘" >> "$LOG"
else
  rm -f "$MARK"
fi
