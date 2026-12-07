#!/bin/bash
# 停止后台服务

cd "$(dirname "$0")"
PIDFILE="logs/qc_api.pid"

if [ -f "$PIDFILE" ]; then
    PID=$(cat "$PIDFILE")
    if kill -0 "$PID" 2>/dev/null; then
        echo "[daemon] 停止服务 PID=$PID"
        kill "$PID"
        # 等待进程退出
        for i in 1 2 3 4 5; do
            if ! kill -0 "$PID" 2>/dev/null; then
                break
            fi
            sleep 1
        done
        if kill -0 "$PID" 2>/dev/null; then
            echo "[daemon] 进程未退出，强制 kill -9"
            kill -9 "$PID"
        fi
    else
        echo "[daemon] 服务已不在运行"
    fi
    rm -f "$PIDFILE"
else
    echo "[daemon] 未找到 pid 文件，尝试查找并停止 gunicorn..."
    pkill -f "gunicorn.*app:app" || true
fi
