#!/usr/bin/env bash
# 停止脚本
set -e
cd "$(dirname "$0")"
for f in logs/listener.pid logs/sim.pid; do
  if [ -f "$f" ]; then
    pid=$(cat "$f"); kill "$pid" 2>/dev/null && echo "stopped $f (pid $pid)"; rm -f "$f"
  fi
done
pkill -f mqtt_listener.py 2>/dev/null || true
pkill -f mqtt_simulator.py 2>/dev/null || true
echo "[stop] done"
