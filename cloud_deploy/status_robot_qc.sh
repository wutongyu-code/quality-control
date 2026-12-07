#!/usr/bin/env bash
# 查看 robot_qc listener 状态
# 用法：bash status_robot_qc.sh

set -euo pipefail

PID=$(pgrep -f "mqtt_listener.py" || true)
PORT="8090"

if [ -n "$PID" ]; then
    echo "[运行中] mqtt_listener.py PID=$PID"
    if ss -ltn 2>/dev/null | grep -E ":${PORT}\b" | grep -q LISTEN; then
        echo "[运行中] 端口 $PORT 正在监听"
        echo "看板地址: http://<服务器IP>:${PORT}  (本机可试 http://127.0.0.1:${PORT})"
    else
        echo "[异常] 进程存在但端口 $PORT 未监听"
    fi
    echo "日志: tail -f $HOME/robot_qc/logs/listener.log"
else
    echo "[未运行] mqtt_listener.py 没有运行"
fi
