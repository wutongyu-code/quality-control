#!/bin/bash
# 后台启动服务（不依赖 tmux/root，使用 nohup）
set -e

cd "$(dirname "$0")"
mkdir -p logs
PIDFILE="logs/qc_api.pid"

# 关键：先清理可能占用端口的旧 gunicorn（普通用户可杀自己的进程，无需 root）
# 用 "app:app" 而非 "gunicorn.*app:app"，确保连 gevent worker 进程一起杀掉
pkill -9 -f "app:app" 2>/dev/null || true
sleep 2

# 若 pid 文件存在且进程还活着，也一并清理
if [ -f "$PIDFILE" ]; then
    OLD_PID=$(cat "$PIDFILE")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        kill -9 "$OLD_PID" 2>/dev/null || true
        sleep 1
    fi
    rm -f "$PIDFILE"
fi

echo "[daemon] 正在后台启动服务..."
# nohup 忽略 SIGHUP，SSH 断开后服务继续运行
nohup bash run.sh > logs/qc_api.log 2>&1 &
echo $! > "$PIDFILE"
sleep 3

PID=$(cat "$PIDFILE")
if kill -0 "$PID" 2>/dev/null; then
    echo "[daemon] 启动成功 PID=$PID"
    echo "[daemon] 访问: http://$(hostname -I | awk '{print $1}'):${API_PORT:-8000}/"
    echo "[daemon] 看日志: tail -f logs/qc_api.log"
    echo "[daemon] 停服务:  bash stop_daemon.sh"
else
    echo "[daemon] 启动失败，请查看日志:"
    tail -n 50 logs/qc_api.log || true
    rm -f "$PIDFILE"
    exit 1
fi
