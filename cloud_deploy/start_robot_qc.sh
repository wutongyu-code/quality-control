#!/usr/bin/env bash
# 幂等启动 robot_qc listener
# 用法：bash start_robot_qc.sh
# 说明：
#   - 若 8090 已被 mqtt_listener.py 占用，直接提示无需启动；
#   - 若 8090 被其他进程占用，报错退出；
#   - 若 .broker.env 中 BROKER 非空，则使用真实 broker 模式；
#   - 否则使用 --sim 模拟模式。
# 注意：本脚本不含 sudo，适用于 lijingjun 这类普通用户。

set -euo pipefail

APP_DIR="$HOME/robot_qc"
DEPLOY_DIR="$APP_DIR/cloud_deploy"
VENV_PYTHON="$APP_DIR/venv/bin/python"
LOG_DIR="$APP_DIR/logs"
PID_FILE="$APP_DIR/run/robot_qc_listener.pid"

HOST="0.0.0.0"
PORT="8090"

mkdir -p "$LOG_DIR" "$APP_DIR/run"

# ---------- 1. 幂等检查：已有 listener 是否在跑 ----------
EXISTING_PID=$(pgrep -f "mqtt_listener.py" || true)
PORT_LISTENING=$(ss -ltn 2>/dev/null | grep -E ":${PORT}\b" | grep LISTEN || true)

if [ -n "$EXISTING_PID" ] && [ -n "$PORT_LISTENING" ]; then
    echo "[OK] robot_qc listener 已在运行 (PID=$EXISTING_PID, 端口 $PORT 监听中)，无需启动"
    echo "$EXISTING_PID" > "$PID_FILE"
    exit 0
elif [ -n "$PORT_LISTENING" ] && [ -z "$EXISTING_PID" ]; then
    echo "[WARN] 端口 $PORT 已被其他进程占用，但找不到 mqtt_listener.py"
    exit 1
elif [ -n "$EXISTING_PID" ] && [ -z "$PORT_LISTENING" ]; then
    echo "[WARN] 找到 mqtt_listener.py 进程 PID=$EXISTING_PID，但未在端口 $PORT 监听（可能正在启动或已僵死）"
    exit 1
fi

# ---------- 2. 读取 broker 配置 ----------
ARGS="--sim"
BROKER_URL=""
if [ -f "$DEPLOY_DIR/.broker.env" ]; then
    set -a
    # shellcheck source=/dev/null
    source "$DEPLOY_DIR/.broker.env"
    set +a
    if [ -n "${BROKER:-}" ]; then
        BROKER_URL="$BROKER"
    fi
fi

# 若未配置 BROKER，但本地 1883 已有监听，则优先用真实 broker（避免 SIM 模式与公司 broker 抢端口）
if [ -z "$BROKER_URL" ] && ss -ltn 2>/dev/null | grep -qE "127\.0\.0\.1:1883\b.*LISTEN"; then
    BROKER_URL="tcp://127.0.0.1:1883"
    echo "[INFO] 检测到 127.0.0.1:1883 已有 broker，自动使用真实 broker 模式"
fi

if [ -n "$BROKER_URL" ]; then
    ARGS="--broker $BROKER_URL"
    [ -n "${BROKER_USER:-}" ] && ARGS="$ARGS --user $BROKER_USER"
    [ -n "${BROKER_PW:-}" ] && ARGS="$ARGS --pw $BROKER_PW"
    echo "[INFO] 真实 broker 模式: $BROKER_URL"
else
    echo "[INFO] 使用 SIM 模式（本地起 broker）"
fi

# ---------- 2.5 读取导出配置 ----------
if [ -f "$DEPLOY_DIR/.export.env" ]; then
    set -a
    # shellcheck source=/dev/null
    source "$DEPLOY_DIR/.export.env"
    set +a
    if [ -n "${EXPORT_BASE:-}" ]; then
        echo "[INFO] 导出目录 EXPORT_BASE=$EXPORT_BASE (raw/ + outcome/)"
    else
        echo "[INFO] .export.env 中 EXPORT_BASE 为空，不导出"
    fi
else
    echo "[INFO] 未找到 .export.env，不导出"
fi

# ---------- 3. 启动 ----------
LOG_FILE="$LOG_DIR/listener.log"
echo "[INFO] 启动: $VENV_PYTHON $DEPLOY_DIR/mqtt_listener.py $ARGS --host $HOST --port $PORT"
setsid "$VENV_PYTHON" "$DEPLOY_DIR/mqtt_listener.py" $ARGS --host "$HOST" --port "$PORT" >> "$LOG_FILE" 2>&1 &
NEW_PID=$!

# ---------- 4. 验证（轮询等待，避免 listener 启动慢被误判 FAIL）----------
OK=0
for i in $(seq 1 15); do
    if ss -ltn 2>/dev/null | grep -qE ":${PORT}\b.*LISTEN"; then
        OK=1
        break
    fi
    sleep 1
done

if [ "$OK" -eq 1 ]; then
    echo "$NEW_PID" > "$PID_FILE"
    echo "[OK] 启动成功 (PID=$NEW_PID)，看板 http://${HOST}:${PORT}"
else
    echo "[FAIL] 进程已启动但端口 $PORT 在 15s 内未监听，查看日志: $LOG_FILE"
    tail -n 20 "$LOG_FILE" 2>/dev/null || true
    exit 1
fi
