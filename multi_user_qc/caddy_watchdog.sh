#!/bin/bash
# Caddy 反代 + 静态卸载 守护（普通用户空间，无需 sudo）
# flock 单例 + 10s 自愈：Caddy 进程死则自动拉起。由 crontab 分钟级拉起。
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
cd "$(dirname "$0")"
LOG=/tmp/qc-caddy.log
# 部署环境变量（API_PORT / CADDY_BIN / CADDYFILE / VIDEO_CACHE_DIR）
set -a
[ -f "$(dirname "$0")/deploy.env" ] && . "$(dirname "$0")/deploy.env"
set +a
CADDY_BIN="${CADDY_BIN:-$HOME/lzh/quality_control/multi_user_qc/bin/caddy}"
CADDYFILE="${CADDYFILE:-$HOME/robot_qc/multi_user_qc/Caddyfile}"
LOCK="/tmp/qc-caddy.lock"
exec 200>"$LOCK"
flock -n 200 || exit 0
echo "[caddy-watchdog $(date)] 启动" >> "$LOG"
while true; do
  # 用【本实例的 Caddyfile 路径】判活，而非 "caddy run" —— 服务器上还有一台
  # /opt/caddy/caddy（appsmith 的，root 跑、配置在 /tmp/appsmith/Caddyfile，且为空）也匹配
  # "caddy run"，会误判本 Caddy 已启动而不拉起（2026-11-03 实证：8000 一直空，appsmith
  # caddy 空配置不听 8000，却让本守护误以为 Caddy 已起，全 000）。按 Caddyfile 路径精准匹配。
  if pgrep -f "multi_user_qc/Caddyfile" >/dev/null 2>&1; then
    sleep 10
    continue
  fi
  echo "[caddy-watchdog $(date)] 启动 caddy (config=$CADDYFILE)" >> "$LOG"
  setsid "$CADDY_BIN" run --config "$CADDYFILE" >> "$LOG" 2>&1 &
  sleep 5
done
