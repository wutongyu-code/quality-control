#!/usr/bin/env bash
# 一键启动(无 systemd 时也能用): 后台拉起 监听端 + 持续演示模拟器
# 用法:  bash start.sh
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
mkdir -p logs
echo "[start] 启动监听端 (本地 broker + 网页 :8090) ..."
nohup "$PY" mqtt_listener.py --sim --no-demo --host 0.0.0.0 --port 8090 \
    > logs/listener.log 2>&1 &
echo $! > logs/listener.pid
sleep 3
echo "[start] 启动持续演示模拟器 (不断推送新采集, 让页面始终有实时数据) ..."
nohup "$PY" mqtt_simulator.py --forever --broker 127.0.0.1:1883 \
    > logs/sim.log 2>&1 &
echo $! > logs/sim.pid
echo "[start] 完成. 浏览器访问 http://<这台机器的公网IP>:8090"
