#!/usr/bin/env bash
# 停止 web_qc（gunicorn）与旧的 mqtt_listener.py
pkill -9 -f "web_qc:app" 2>/dev/null || true
pkill -9 -f "mqtt_listener.py" 2>/dev/null || true
echo "[OK] 已停止 web_qc / mqtt_listener"
echo "     如需回退到原系统: bash $HOME/robot_qc/cloud_deploy/start_robot_qc.sh"
