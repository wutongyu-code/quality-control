#!/usr/bin/env bash
# =====================================================================
# 启动 / 重启 web_qc 看板后端 (Flask + gunicorn, 端口 8090)
# 用法:  bash start_web_qc.sh          (在服务器上运行)
# 说明:
#   - 先杀掉旧的 web_qc:app 进程, 再用 gevent 单 worker 重启;
#   - 日志写到 ~/robot_qc/logs/web_qc.log
#   - 可用环境变量覆盖路径:
#       APP_DIR / DEPLOY_DIR / VENV_PYTHON
# =====================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/robot_qc}"
DEPLOY_DIR="${DEPLOY_DIR:-$APP_DIR/cloud_deploy}"
VENV_PYTHON="${VENV_PYTHON:-$APP_DIR/venv/bin/python}"
LOG_DIR="$APP_DIR/logs"
LOG_FILE="$LOG_DIR/web_qc.log"

mkdir -p "$LOG_DIR"
cd "$DEPLOY_DIR"

# ---------- 1. 停掉旧实例 ----------
OLD_PID=$(pgrep -f "web_qc:app" || true)
if [ -n "$OLD_PID" ]; then
  echo "[INFO] 停止旧 web_qc 进程 PID=$OLD_PID"
  kill "$OLD_PID" 2>/dev/null || true
  sleep 1
  if pgrep -f "web_qc:app" >/dev/null 2>&1; then
    echo "[WARN] 进程未退出, 强制终止"
    pkill -9 -f "web_qc:app" || true
  fi
fi

# ---------- 2. 校验文件 ----------
if [ ! -f web_qc.py ]; then
  echo "[FAIL] 找不到 web_qc.py ($DEPLOY_DIR)"
  exit 1
fi

# ---------- 3. 启动 ----------
echo "[INFO] 启动: $VENV_PYTHON -m gunicorn -w 1 -k gevent --timeout 120 -b 0.0.0.0:8090 web_qc:app"
setsid "$VENV_PYTHON" -m gunicorn -w 1 -k gevent --timeout 120 -b 0.0.0.0:8090 web_qc:app >> "$LOG_FILE" 2>&1 &
NEW_PID=$!

# ---------- 4. 验证端口监听 ----------
OK=0
for i in $(seq 1 15); do
  if ss -ltn 2>/dev/null | grep -qE ":8090\b.*LISTEN"; then OK=1; break; fi
  sleep 1
done

if [ "$OK" -eq 1 ]; then
  echo "[OK] web_qc 已启动 (PID=$NEW_PID), 看板 http://0.0.0.0:8090"
  echo "--- 自检 /api/stats (注意: 不带 doc 会返回 400, 属正常, 说明服务已起来) ---"
  curl -s -o /dev/null -w "HTTP %{http_code}\n" "http://127.0.0.1:8090/api/stats"
else
  echo "[FAIL] 端口 8090 在 15s 内未监听, 查看日志: $LOG_FILE"
  tail -n 30 "$LOG_FILE" 2>/dev/null || true
  exit 1
fi
