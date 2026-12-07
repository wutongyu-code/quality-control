#!/usr/bin/env bash
# 停止 robot_qc listener
# 用法：bash stop_robot_qc.sh

set -euo pipefail

PID_FILE="$HOME/robot_qc/run/robot_qc_listener.pid"

PID=$(pgrep -f "mqtt_listener.py" || true)

if [ -z "$PID" ]; then
    echo "[INFO] 没有运行中的 mqtt_listener.py 进程"
    exit 0
fi

echo "[INFO] 正在停止 mqtt_listener.py (PID=$PID)..."
kill "$PID" 2>/dev/null || true
sleep 1

# 若还没停掉，强制
if pgrep -f "mqtt_listener.py" >/dev/null 2>&1; then
    echo "[WARN] 进程未响应，强制停止..."
    pkill -9 -f "mqtt_listener.py" || true
fi

rm -f "$PID_FILE"
echo "[OK] 已停止"
