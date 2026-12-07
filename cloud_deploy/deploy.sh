#!/usr/bin/env bash
# =====================================================================
# 机器人质检看板 - 服务器部署 / 更新脚本  (在 CVM 上运行)
# 用法:  bash deploy.sh
# 前置:  已用 scp / 宝塔 / WinSCP 把下列文件传到 $DEPLOY_DIR
#        mqtt_common.py  mqtt_listener.py  mqtt_simulator.py
#        dashboard.html  pass.h5  fail.h5
# =====================================================================
set -e

DEPLOY_DIR=/opt/robot_qc/cloud_deploy

echo "===== 0. 进入部署目录 ====="
cd "$DEPLOY_DIR"
pwd

echo "===== 1. 确认文件已就位 ====="
ls -l mqtt_common.py mqtt_listener.py mqtt_simulator.py dashboard.html pass.h5 fail.h5
# 顺手删掉旧版 jsonl 归档(新代码已不读它们)
rm -f "$DEPLOY_DIR/labels_pass.jsonl" "$DEPLOY_DIR/labels_fail.jsonl"

echo "===== 2. 安装 h5py (标签归档 HDF5 依赖, 必须!) ====="
# 从 systemd 单元里取 listener 服务实际用的 python 解释器
SVC=$(systemctl cat robot-qc-listener 2>/dev/null | grep -i 'ExecStart=' | head -1 || true)
PYBIN=$(echo "$SVC" | sed -E 's/.*ExecStart=["'\'']?([^ "'\'']+).*/\1/')
if [ -x "$PYBIN" ] && [ -n "$PYBIN" ]; then
  echo "检测到 listener 的 python: $PYBIN"
  "$PYBIN" -m pip install --upgrade pip
  "$PYBIN" -m pip install h5py numpy
else
  echo "未在 systemd 中找到 venv python, 回退到系统 python3"
  python3 -m pip install --upgrade pip
  python3 -m pip install h5py numpy
fi

echo "===== 3. 校验后端语法 ====="
"$PYBIN" -m py_compile mqtt_common.py mqtt_listener.py mqtt_simulator.py && echo "PY_COMPILE_OK"

echo "===== 4. 重启服务 ====="
sudo systemctl daemon-reload
sudo systemctl restart robot-qc-listener robot-qc-sim
sleep 3
sudo systemctl status robot-qc-listener --no-pager | head -6
sudo systemctl status robot-qc-sim --no-pager | head -6

echo "===== 5. 验证 h5py 可用 + 接口正常 ====="
"$PYBIN" -c "import h5py,numpy; print('h5py OK', h5py.__version__, '| numpy', numpy.__version__)"
echo "--- /api/stats 前 200 字节 ---"
curl -s http://127.0.0.1:8090/api/stats | head -c 200
echo

echo "===== DONE ====="
echo "浏览器打开 http://106.55.180.53:8090 并按 Ctrl+F5 强刷即可"
echo "标签归档将写入 $DEPLOY_DIR/pass.h5 与 $DEPLOY_DIR/fail.h5"
