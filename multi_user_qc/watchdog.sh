#!/bin/bash
# 开机自启 + 崩溃自愈守护（普通用户空间，无需 sudo）
# 由 crontab @reboot 触发（见文件底部注释）。
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
# 视频本地缓存 LRU 上限（GB）：与 run.sh 保持一致，使经本脚本拉起的
# video_encode_worker / gunicorn 继承同一值（默认 30，根盘仅 51G 可用防撑爆）。
export VIDEO_CACHE_MAX_GB=4   # 与 run.sh 同源（2026-11-03 由 8→4：根盘曾跌至 ~10G 可用，压低缓存上限留余量）；勿改回 :-30，否则回退 30GB 撑爆磁盘
# SECRET_KEY 持久化（与 run.sh 保持一致）：env 未显式设置时，从 run.sh 写入的文件读取，
# 避免 watchdog.sh 直起 gunicorn 时漏掉密钥、落到默认弱密钥 "dev-secret-change-me"
# （默认密钥可被伪造管理员会话；若被随机生成则每次重启即掉登录）。config.py 也会自行读
# 该文件兜底，这里 export 只是让 env 与文件一致、便于外部复验 key 复用。
if [ -z "${SECRET_KEY:-}" ] && [ -s "${HOME:-/home/lijingjun}/.robot_qc_secret_key" ]; then
  export SECRET_KEY="$(cat "${HOME:-/home/lijingjun}/.robot_qc_secret_key")"
fi
cd "$(dirname "$0")"
# 部署环境变量（① 反代端口 / ③ 缓存目录 / Caddy 路径），集中管理、便于回滚。
# deploy.env 不存在则跳过（旧部署行为不变）。
set -a
[ -f "$(dirname "$0")/deploy.env" ] && . "$(dirname "$0")/deploy.env"
set +a
LOG=/tmp/qc-watchdog.log

# 0) 维护模式开关（2026-10-19 新增）
#    存在该文件 = 暂停自愈（不拉 gunicorn、不起 video worker）。
#    用途：批量写 documents/ / SMB 前需要真正停站，否则 cron 每分钟拉回 watchdog，
#    pkill 永远白杀（2026-10-19 实证）。改 crontab 是重手笔且易漏复原，
#    故改为一个开关文件：
#      开启维护：touch /tmp/qc-maintenance      （或 qc_maintenance on）
#      关闭维护：rm -f /tmp/qc-maintenance     （或 qc_maintenance off / status）
#    ⚠️ 必须放在 flock 守卫【之前】：cron 每分钟拉起的新实例也要看到开关才静默退出，
#       否则会绕过本检查重启 gunicorn。
MAINT_FLAG=/tmp/qc-maintenance
if [ -e "$MAINT_FLAG" ]; then
  echo "[watchdog $(date)] 检测到维护模式($MAINT_FLAG)，本次启动跳过（不拉 gunicorn）" >> "$LOG"
  exit 0
fi

# 0.1) 单例守卫：用 flock 防止 cron 与手动启动造成"双活"抢 8000 端口。
#    若已有实例持有锁，本进程静默退出（不写日志，便于 cron 每分钟安全重入自愈）。
LOCK="/tmp/qc-watchdog.lock"
exec 200>"$LOCK"
flock -n 200 || exit 0

echo "[watchdog $(date)] 启动" >> "$LOG"

# 1) 依赖与文档工作区初始化（仅一次；失败不阻塞）
python3 -m pip install -r requirements.txt --user >> "$LOG" 2>&1 || true
python3 scan_document_dirs.py >> "$LOG" 2>&1 || true

# 2) 尝试确保 SMB(GVfs) 挂载（best effort；无头 SSH 下 gio 可能无效）
#    ⚠️ 关键（2026-09-02 事故）：绝不【阻塞】 gunicorn 启动去等 SMB 就绪。
#    原脚本在 gvfs 死时轮询 `for i in $(seq 1 60)`（最多 5 分钟）等 SMB，期间
#    gunicorn 一直起不来 → 服务长时间 000（用户看到的就是「一直崩溃」）。
#    gunicorn 只直读本地 episodes.json，不需要 gvfs；视频/导出才碰 gvfs，而那
#    些路径本身已对「gvfs 不可达」做了优雅降级。所以：gio mount 尽力一试（加
#    timeout 防止无头环境挂住），然后【立刻】起 gunicorn，SMB 就绪与否不阻塞。
SMB_SERVER=data.local
SMB_SHARE=data
GVFS_BASE="/run/user/$(id -u)/gvfs/smb-share:server=${SMB_SERVER},share=${SMB_SHARE}"
if command -v gio >/dev/null 2>&1; then
  timeout 10 gio mount "smb://${SMB_SERVER}/${SMB_SHARE}" >> "$LOG" 2>&1 || \
    echo "[watchdog] gio mount 失败（可忽略，gunicorn 仍立即启动；SMB 缺失时导出/视频会优雅降级）" >> "$LOG"
fi
if [ -d "$GVFS_BASE" ]; then
  echo "[watchdog] SMB 挂载就绪 (${GVFS_BASE})" >> "$LOG"
else
  echo "[watchdog] SMB 挂载未就绪（${GVFS_BASE} 不存在）；gunicorn 照常启动，用到 gvfs 的功能会降级" >> "$LOG"
fi

# 2.5) 视频后台编码 worker（与 gunicorn 解耦，单并发；崩溃 5s 自愈）
#      /api/video 命中未预处理 episode 时只入队，worker 异步调 build_episodes 编码。
#
#      ⚠️ `200>&-` 必须加（2026-09-02 事故）：子 shell 会继承 fd 200（本脚本的
#      flock 单例锁），它 fork 出的 python3 video_encode_worker.py 同样继承。
#      watchdog 被 pkill 时，这个 python 进程 cmdline 不含 "watchdog.sh"，杀不掉，
#      于是它一直攥着 /tmp/qc-watchdog.lock —— 之后 cron 每分钟拉起的每个
#      watchdog 都撞 `flock -n 200` 立刻 exit 0，守护层彻底失效，服务再也
#      无法自愈（表现为「反复崩溃」，实际是守护层被一把孤儿锁锁死）。
( while true; do
    python3 video_encode_worker.py >> /tmp/qc-video-worker.log 2>&1
    echo "[watchdog] video_encode_worker 退出，5s 后重启" >> "$LOG"
    sleep 5
  done ) 200>&- &

# 3) 崩溃自愈循环：gunicorn 退出则 10s 后自动重启
while true; do
  # 维护模式：开关存在则进入休眠，每 15s 复查一次。
  # 不直接 exit（那会让 cron 每分钟重跑本脚本、反复走前面的依赖安装与 scan），
  # 而是在循环内静默等待；关掉开关后自动接管，无需人工再拉。
  if [ -e "$MAINT_FLAG" ]; then
    sleep 15
    continue
  fi
  # 端口守卫（2026-09-02 事故）：8000 若已被【别的启动器】在提供服务（手动
  # `setsid bash run.sh` 起的孤儿 gunicorn 等），本循环不该去抢端口 —— 否则
  # 每 10s 起一次 gunicorn、bind 失败退出、再起，日志被 "Connection in use"
  # 刷满，还白白消耗资源。探活成功即让位，等对方退出后再接管。
  if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:${API_PORT:-8000}/api/health"; then
    sleep 10
    continue
  fi
  echo "[watchdog $(date)] 启动 gunicorn" >> "$LOG"
  # 注意 `200>&-`：关闭 gunicorn 子进程继承的锁 fd。否则 watchdog 被 pkill 而
  # gunicorn 存活时，残留 worker 仍攥着 /tmp/qc-watchdog.lock，cron 拉起的新实例
  # 会被 flock 永久挡住，分钟级自愈失效。
  APP_VERSION="$(cd "$(dirname "$0")/.." && git rev-parse --short HEAD 2>/dev/null || echo dev)" \
  python3 -m gunicorn -k gevent -w 8 --worker-connections 1000 \
    --keep-alive 5 --backlog 4096 \
    -b 0.0.0.0:${API_PORT:-8000} app:app >> "$LOG" 2>&1 200>&-
  echo "[watchdog $(date)] gunicorn 退出($?)，10s 后重启" >> "$LOG"
  sleep 10
done

# ───────────────────────────────────────────────────────────────────────────
# 开机自启 + 分钟级自愈注册（在服务器上手动执行一次）：
#   crontab -e
#   加入下面两行（路径按实际 HOME 调整）：
#   @reboot sleep 10 && setsid bash /home/lijingjun/robot_qc/multi_user_qc/watchdog.sh > /tmp/qc-cron.log 2>&1 &
#   * * * * * setsid bash /home/lijingjun/robot_qc/multi_user_qc/watchdog.sh > /tmp/qc-cron.log 2>&1
#
#   第二行是「分钟级自愈」：守护若被误杀（如人工 pkill 后忘了重启），最多 1 分钟内
#   由 cron 自动拉回。因有 flock 单例守卫，守护活着时 cron 拉起的实例会静默退出，
#   不会双活抢端口、也不会刷日志。
#
# 说明：
#   · 纯用户级，无需 sudo。系统重启后 cron @reboot 自动拉起本脚本。
#   · 脚本内部先 best-effort gio mount SMB，再轮询等挂载就绪（最多 5 分钟），
#     超时也继续起服务（SMB 缺失时仅导出队列记失败，API 本身不受影响）。
#   · gunicorn 意外退出会被 while 循环 10s 后自愈重启，无需人工介入。
#   · 日常手动重启仍可用原命令：pkill -f gunicorn; setsid bash multi_user_qc/run.sh ...
# ───────────────────────────────────────────────────────────────────────────
