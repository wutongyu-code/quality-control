# 腾讯云部署指南（公网可访问 · 先跑 Mock 数据）

> 适用场景：你已在腾讯云开好 CVM（有公网 IP）。本包现在用**模拟数据**让所有人随时打开页面看到实时效果（策略 B）。  
> 等服务器 / broker 账号下来后，只需改一个参数就能接真实数据（策略 A，见文末）。

---

## 一、包里有什么

```
cloud_deploy/
├─ mqtt_listener.py       监听端：订阅 MQTT + 打时间戳 + 算频率 + 提供网页(8090)
├─ mqtt_common.py         通信契约(topic/JSON字段) + 统计逻辑
├─ dashboard.html          监控网页(多机器 / 按类型下钻 / 会话明细 / 实时呼吸高亮 / 三机关节可视化 / 逐回合曲线)
├─ mqtt_simulator.py      采集端模拟器：持续推送"新采集"(公网演示用)
├─ requirements.txt        依赖
├─ start.sh / stop.sh      一键启动 / 停止(不用 systemd 也能跑)
├─ robot-qc-listener.service   systemd 单元(监听端, 开机自启)
├─ robot-qc-sim.service        systemd 单元(演示模拟器, 开机自启)
└─ TENCENT_DEPLOY.md      本文件
```



---

## 二、上传到云服务器

在本机（或任意能连上 CVM 的机器）执行，把整个 `cloud_deploy/` 传上去：

```bash
# 假设你的 CVM 公网 IP 是 1.2.3.4, 用户 ubuntu
scp -r cloud_deploy/ ubuntu@1.2.3.4:/opt/robot_qc
```



> 没有 `scp` 也可在腾讯云控制台用「在线命令行 / VNC」直接把文件粘贴上去，或用 git 拉取。

SSH 登录服务器：

```bash
ssh ubuntu@1.2.3.4
cd /opt/robot_qc
```

---

## 三、装依赖、运行

### 方式 A（推荐）：systemd 开机自启、崩溃自动重启

```bash
# 1) 建一个专用运行用户(也可跳过, 把 .service 里的 User=robotqc 改成 root)
sudo useradd -r -s /bin/false robotqc
sudo mkdir -p /opt/robot_qc/logs && sudo chown -R robotqc:robotqc /opt/robot_qc

# 2) 装 Python 依赖(用系统 python3, 或你自己的 venv)
sudo apt update && sudo apt install -y python3 python3-pip
sudo pip3 install -r requirements.txt

# 3) 注册并启动 (自动探测 venv 的 python, 避免依赖装在虚拟环境里却用系统 python 启动)
#    若你用虚拟环境(终端显示 (venv)), 下面会自动取到 venv 的 python 路径
VENVPY=$(python -c "import sys; print(sys.executable)")
echo "将使用 python: $VENVPY"

# 若之前是手动跑的, 先释放 8090 端口, 否则新服务会因端口被占而启动失败
sudo pkill -f mqtt_listener.py 2>/dev/null || true
sudo pkill -f mqtt_simulator.py 2>/dev/null || true

# 直接把单元写到 systemd 目录(路径/venv python 已对齐; 用 root 跑, 免去建 robotqc 用户)
sudo mkdir -p /opt/robot_qc/logs
sudo tee /etc/systemd/system/robot-qc-listener.service >/dev/null <<EOF
[Unit]
Description=Robot QC MQTT Listener
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/robot_qc/cloud_deploy
ExecStart=$VENVPY /opt/robot_qc/cloud_deploy/mqtt_listener.py --sim --no-demo --host 0.0.0.0 --port 8090
Restart=always
RestartSec=3
User=root
StandardOutput=append:/opt/robot_qc/logs/listener.log
StandardError=append:/opt/robot_qc/logs/listener.log

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/robot-qc-sim.service >/dev/null <<EOF
[Unit]
Description=Robot QC Demo Simulator
After=robot-qc-listener.service

[Service]
Type=simple
WorkingDirectory=/opt/robot_qc/cloud_deploy
ExecStart=$VENVPY /opt/robot_qc/cloud_deploy/mqtt_simulator.py --forever --broker 127.0.0.1:1883
Restart=always
RestartSec=3
User=root
StandardOutput=append:/opt/robot_qc/logs/sim.log
StandardError=append:/opt/robot_qc/logs/sim.log

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now robot-qc-listener
sudo systemctl enable --now robot-qc-sim

# 看状态 / 日志
systemctl status robot-qc-listener robot-qc-sim --no-pager
journalctl -u robot-qc-listener -f
```

### 方式 B：不用 systemd，手动后台跑

```bash
pip3 install -r requirements.txt
bash start.sh      # 启动
bash stop.sh       # 停止
tail -f logs/listener.log logs/sim.log
```

---

## 四、放开腾讯云安全组（关键！否则外网打不开）

1. 登录 **腾讯云控制台 → 云服务器 CVM → 安全组**。
2. 找到你这台 CVM 绑定的安全组，点「入站规则 → 添加规则」。
3. 规则：
   - 类型：自定义
   - 协议端口：**TCP:8090**
   - 来源：**0.0.0.0/0**（所有人可访问）
   - 策略：允许
4. 如果你在 CVM 里还开了 `ufw` 之类的系统防火墙，也要放行：
   ```bash
   sudo ufw allow 8090/tcp
   ```

> 注意：MQTT 用的 1883 端口**不要**对公网开放（那是演示用的本地 broker，只在云服务器本机 127.0.0.1 通信用）。

---

## 五、访问

浏览器打开：**<http://你的公网IP:8090>**

任何人、任何地点（手机流量也行）都能看到实时数据流。页面会自动每 1 秒刷新，正在接收的采集会**呼吸高亮**。

---

## 五·五、状态自动保存与每日清零

监听端现在会把网页看到的所有数据**落盘**到脚本同目录下的 `state.json`，并按「业务日」自动管理：

- **关页面不丢**：数据存在服务器进程内存 + 磁盘 `state.json`，关掉浏览器标签再打开照常显示。
- **重启不丢（当天内）**：服务进程重启 / CVM 重启后，会自动从 `state.json` 恢复**当天**的数据；只有跨过凌晨 **04:00** 后，磁盘快照才被视为「昨天」而丢弃，重新打开就是空的，需重新采集才有数据。
- **落盘节奏**：后台每 **60 秒**自动保存一次，进程正常退出时也会保存一次（Ctrl+C 也算）。
- **手动清空**：随时 `curl http://127.0.0.1:8090/api/reset` 立即清空（网页端「重置」按钮同理），清空后磁盘也同步为空。
- **改清零时间**：默认 04:00，想改成别的钟点，编辑 `mqtt_common.py` 顶部的 `DAY_ROLLOVER_HOUR`（0~23 整数）即可。

> 注意：`state.json` 是自动生成/更新的，别手动编辑它。重新上传新版脚本时，若想保留旧数据可保留此文件；想彻底重来就一并删掉它。

---

## 五·六、关节可视化与逐回合曲线（前端已就绪）

网页现已集成**机器人手臂关节可视化**：
- **三机实时**：在「机器监管」卡片下，每台设备一个小标题，含 摄像头预览(待接入) + 手臂关节骨架 + 手部九宫格滚动曲线（实时）。
- **逐回合曲线**：在「采集会话明细」展开某会话后，每个回合行有「关节曲线」按钮；点击才渲染该回合的**静态九宫格折线**（已跑完的回合不做动画），收起即销毁，不占内存。

### 后端已实现（本包自带，无需你再写）

关节数据由本包**后端自动生成并存储**，前端零改动即可显示真实（模拟）关节数据：

- `mqtt_simulator.py`：每个回合在发布 `episode` 摘要后，会按 `t=0→duration` 生成一条平滑的 9 关节角度时间线，并以一批 `frame` 消息发出（模拟实时帧流）。
- `mqtt_common.py`：新增 MQTT 事件 **`frame`**，监听端收到后：
  - 把**最新一帧**写入 `machines[dev].joints`（三机实时姿态）；
  - 把整条时间线按 `episode_id` 归并进 `collections[i].episodes[j].joints`（逐回合曲线）；
  - 单回合关节点超过 `MAX_JOINT_POINTS`(120) 自动减半降采样，防止内存膨胀；
  - `frame` 与 `episode` 到达顺序不限（帧可先于或后于摘要），按 `episode_id` 自动归并，不会重复。

`frame` 消息格式（topic：`factory/robots/{device_id}/collection/frame`，qos 可 0/1）：

```json
{
  "collection_id": "col_0001",
  "episode_id":    "col_0001_e012",
  "t": 3.45,
  "shoulder": 95.2, "elbow": 70.1, "forearm": 120.0, "wrist": 45.0,
  "thumb": 30.0, "index": 25.0, "middle": 22.0, "ring": 18.0, "pinky": 15.0
}
```

`/api/stats` 透传的两个字段（前端已按此读取，无需改动）：

1. **三机实时** —— `machines[i].joints`（最新一帧姿态，单位：度）：
   ```json
   "joints": {"shoulder":90,"elbow":70,"forearm":90,"wrist":48,"thumb":38,"index":30,"middle":28,"ring":26,"pinky":20}
   ```
2. **逐回合曲线** —— `collections[i].episodes[j].joints`（该回合关节时间线，降采样 20~120 点，`t` 为回合内相对秒）：
   ```json
   [ {"t":0.0,"shoulder":80,"elbow":60,"forearm":90,"wrist":40,"thumb":30,"index":20,"middle":20,"ring":20,"pinky":15},
     {"t":1.0,"shoulder":120,"elbow":80,"forearm":120,"wrist":60,"thumb":50,"index":40,"middle":40,"ring":40,"pinky":35} ]
   ```

> 你后续接真实采集端时，只要让采集端按同样的 `frame` topic + 上述字段发消息即可，监听端 / 网页逻辑都不变。字段名、单位完全一致即可，多一个少一个不影响其它功能。

### 性能提示
三机实时九宫格约 **12fps** 滚动更新（三机 × 9 图）。若在低配机器/手机上卡顿，可改小 `dashboard.html` 顶部 `MAX_POINTS`（默认 140）或把 `tick()` 里的 80ms 阈值调大（降帧率）。

---

## 六、以后接真实数据（策略 A，broker 账号下来后）

1. 停掉演示模拟器（不再需要假数据）：
   ```bash
   sudo systemctl disable --now robot-qc-sim
   ```
2. 改监听端，让它连你的真实 broker（改 `robot-qc-listener.service` 的 `ExecStart`）：
   ```
   ExecStart=/usr/bin/python3 /opt/robot_qc/mqtt_listener.py \
       --broker tcp://你的BROKER地址:1883 --user 账号 --pw 密码 \
       --host 0.0.0.0 --port 8090
   ```
   > 真实 broker 可以是腾讯云上另起的 Mosquitto，或机器人团队提供的地址。
3. 重启：
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl restart robot-qc-listener
   ```
4. 真实采集端（手机 App / 4080）按 `mqtt_common.py` 顶部的 topic + JSON 字段发消息即可，**网页逻辑零改动**。

---

## 七、说明与注意事项

- **公网可达的前提**：服务跑在「有公网 IP 的机器」上。WorkBuddy 沙箱做不到，所以这部分必须在你的 CVM 上运行。
- **数据累积与每日清零**：网页状态已落盘到 `state.json`，不会因关页面 / 进程重启而丢失；但演示模式持续推送，状态会在**当天内**持续增长。到凌晨 **04:00（业务日翻日）** 后自动清空重新开始。如需手动清，见「五·五」。真实数据接入后停掉模拟器即可避免无谓增长。
- **HTTPS / 域名（可选）**：用 nginx 反代 8090 并配 Let's Encrypt，就能用 `https://qc.你的域名.com` 访问，更安全专业。
- **老板要的关节可视化 / 手部曲线**：已整合进 `dashboard.html`（三机实时 + 逐回合曲线），并由本包后端（`mqtt_simulator.py` + `mqtt_common.py` 的 `frame` 事件）自动供给关节数据。
