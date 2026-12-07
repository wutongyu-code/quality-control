#!/usr/bin/env bash
# 公司服务器一键部署 (Ubuntu 22.04, 用户 lijingjun, 无 sudo 版)
# 用法:
#   bash deploy_company.sh          # 默认装 SIM 模式(自含模拟数据, 不需要 broker)
#   bash deploy_company.sh real     # 装真实 broker 模式(需先填好 .broker.env 的 BROKER)
set -e

SRC="$(cd "$(dirname "$0")" && pwd)"   # 本脚本所在目录 = cloud_deploy
APP=/home/lijingjun/robot_qc
DEPLOY=$APP/cloud_deploy
VENV=$APP/venv
MODE="${1:-sim}"

# 判断 sudo 是否可用
if sudo -n true 2>/dev/null; then
  SUDO="sudo"
  echo "==> 检测到 sudo, 使用系统级 systemd"
else
  SUDO=""
  echo "==> 未检测到 sudo, 使用用户级 systemd (--user)"
  export SYSTEMD_USER=1
fi

echo "==> [1/4] 确认 python3-venv 可用"
if ! python3 -m venv --help >/dev/null 2>&1; then
  echo "ERROR: python3-venv 未安装。请让管理员执行: sudo apt-get install -y python3-venv"
  exit 1
fi

echo "==> [2/4] 建虚拟环境并装依赖"
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip
"$VENV/bin/python" -m pip install paho-mqtt amqtt h5py numpy

echo "==> [3/4] 准备 .broker.env"
mkdir -p "$APP/logs"
if [ ! -f "$DEPLOY/.broker.env" ]; then
  cp "$DEPLOY/.broker.env.example" "$DEPLOY/.broker.env"
  echo "    已生成 .broker.env (SIM 模式不需要, 真实模式请先填写 BROKER)"
fi

echo "==> [4/4] 安装 systemd 服务文件"
if [ -n "$SUDO" ]; then
  # 有 sudo: 系统级服务
  $SUDO cp "$DEPLOY/robot-qc-listener.sim.service"  /etc/systemd/system/
  $SUDO cp "$DEPLOY/robot-qc-listener.real.service" /etc/systemd/system/
  $SUDO systemctl daemon-reload
  if [ "$MODE" = "real" ]; then
    $SUDO systemctl enable --now robot-qc-listener-real
    echo "==> REAL 模式已启动: http://$(hostname -I | awk '{print $1}'):8090"
  else
    $SUDO systemctl enable --now robot-qc-listener-sim
    echo "==> SIM 模式已启动:  http://$(hostname -I | awk '{print $1}'):8090"
    echo "    接真实 broker 后切换:"
    echo "      sudo systemctl disable --now robot-qc-listener-sim"
    echo "      sudo systemctl enable --now robot-qc-listener-real"
  fi
else
  # 无 sudo: 用户级服务
  mkdir -p ~/.config/systemd/user
  cp "$DEPLOY/robot-qc-listener.sim.service"  ~/.config/systemd/user/
  cp "$DEPLOY/robot-qc-listener.real.service" ~/.config/systemd/user/
  systemctl --user daemon-reload
  if [ "$MODE" = "real" ]; then
    systemctl --user enable --now robot-qc-listener-real
    echo "==> REAL 模式已启动: http://$(hostname -I | awk '{print $1}'):8090"
  else
    systemctl --user enable --now robot-qc-listener-sim
    echo "==> SIM 模式已启动:  http://$(hostname -I | awk '{print $1}'):8090"
    echo "    接真实 broker 后切换:"
    echo "      systemctl --user disable --now robot-qc-listener-sim"
    echo "      systemctl --user enable --now robot-qc-listener-real"
  fi
fi

echo "==> 完成. 查看日志:"
if [ -n "$SUDO" ]; then
  echo "  sudo journalctl -u robot-qc-listener-$MODE -f"
else
  echo "  journalctl --user -u robot-qc-listener-$MODE -f"
fi
