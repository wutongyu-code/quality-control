#!/bin/bash
# cron_self_heal.sh — 分钟级自愈（无 root 常驻方案的第二层兜底）
#
# 作用：确保 multi_user_qc/watchdog.sh 始终在运行。
#   · 若 watchdog 被误杀（人工 pkill 后忘了重启、或异常退出），
#     cron 最多 1 分钟内自动拉回，gunicorn 随之恢复。
#   · 若 watchdog 仍在运行，本脚本直接退出，绝不双活抢端口。
#
# 由 crontab 触发（见 install_cron.sh）：
#   * * * * *            bash <dir>/cron_self_heal.sh >> /tmp/qc-cron.log 2>&1
#   @reboot sleep 10 &&  bash <dir>/cron_self_heal.sh >> /tmp/qc-cron.log 2>&1
#
# watchdog.sh 内部已有 flock 单例守卫，本脚本的 pgrep 检查是额外一层快速短路，
# 二者叠加确保任何情况下都不会出现双活。
#
# ⚠️ 历史 bug（2026-08 旧版，绝不可回退）：旧版在「8000 /api/health 健康时 exit 0」。
#   这会让 watchdog 死后只剩孤儿 gunicorn 继续服务，脚本误判「一切正常」永不拉 watchdog，
#   守护层名存实亡。当前版本只判 watchdog 自身是否在跑，与 8000 健康与否无关。

export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOCK=/tmp/qc-selfheal.lock
LOG=/tmp/qc-cron.log

# 自身并发锁：避免 cron 同一分钟重入叠加
exec 200>"$LOCK"
if ! flock -n 200; then
    # 上一次还没退出（极少见，多为脚本卡住），记录一次后让位，不阻断本分钟。
    echo "[selfheal $(date '+%F %T')] flock 被占用，跳过（疑似上轮未退出）" >> "$LOG"
    exit 0
fi

# ── 维护模式（2026-10-19 新增，与 watchdog.sh 的 /tmp/qc-maintenance 同一个文件）──
#   批量写 documents/ / SMB 前需要真正停站，否则本脚本每分钟把 watchdog 拉回来，
#   配合 watchdog 内部自愈 → pkill 永远白杀（2026-10-19 实证）。
#   开启：touch /tmp/qc-maintenance    关闭：rm -f /tmp/qc-maintenance
#   注意：维护期间【备份守护也一并暂停】（它同样在跑 git 读写 documents/ 之外的仓库，
#   批量大写入时并行 git 操作无意义且徒增 I/O）。若只想停服务不停备份，
#   改用下方注释掉备份拉起那几行即可。
if [ -e /tmp/qc-maintenance ]; then
  echo "[selfheal $(date '+%F %T')] 维护模式，跳过（备份守护与 watchdog 均不再拉起）" >> "$LOG"
  exit 0
fi

# ── 备份守护单例守卫（与 watchdog 同源，堵静默停摆缺口）──
#   robot_qc_auto_backup.sh 是常驻循环守护（每 300s 提交+推送一次），此前靠手动
#   setsid 起、且未进 @reboot/cron，崩了或重启后静默停摆（曾停摆 6 天未发现）。
#   这里每分钟兜底：不在跑就拉起，与 watchdog 共用 cron（含 @reboot）触发。
#   pgrep 只匹配脚本自身 cmdline，不会误命中其 git 子进程。
BACKUP_SH="$HOME/robot_qc/robot_qc_auto_backup.sh"
if ! pgrep -f 'robot_qc_auto_backup\.sh' >/dev/null 2>&1; then
    echo "[selfheal $(date '+%F %T')] 备份守护未运行，自动拉起" >> "$LOG"
    setsid bash "$BACKUP_SH" >> /tmp/qc-backup.log 2>&1 200>&- &
    echo "[selfheal $(date '+%F %T')] 已发起 setsid 拉起备份守护（PID=$!）" >> "$LOG"
fi

# 单例判定只看【8000 的 watchdog.sh】是否在跑。
# ⚠️ 关键（2026-11-03 修复）：原 pattern 'watchdog\.sh' 会同时命中 caddy_watchdog.sh /
# annotator_watchdog.sh（文件名都含 watchdog.sh），导致 8000 watchdog 死了却被误判为
# "watchdog 还活着" 而不拉起 → 8000 守护名存实亡。改为 '/watchdog\.sh'（带前导斜杠），
# 只匹配路径以 /watchdog.sh 结尾的进程（caddy_watchdog.sh / annotator_watchdog.sh 结尾是
# /caddy_watchdog.sh / /annotator_watchdog.sh，不含 '/watchdog.sh' 子串），精准排除。
echo "[selfheal $(date '+%F %T')] 判活：pgrep /watchdog.sh" >> "$LOG"
PIDS="$(pgrep -f '/watchdog\.sh' || true)"
if [ -n "$PIDS" ]; then
    echo "[selfheal $(date '+%F %T')] 命中 watchdog 进程 [$PIDS]，跳过拉起" >> "$LOG"
    exit 0
fi

echo "[selfheal $(date '+%F %T')] 检测到 watchdog 未运行，自动拉起" >> "$LOG"
# ⚠️ 防御（2026-10-18 事故根因）：启动 watchdog 前先 `200>&-` 关掉本脚本的锁 fd。
#   否则 watchdog 会继承 fd 200（/tmp/qc-selfheal.lock 的 flock）并随 while 循环长期
#   持有 → 锁永不释放 → 之后每分钟 cron 调用全卡在 flock 静默 exit 0，自愈彻底失效。
#   即便 watchdog.sh 自身有 `exec 200>"/tmp/qc-watchdog.lock"` 重置，这里也再关一次双保险。
setsid bash "$SCRIPT_DIR/watchdog.sh" >> "$LOG" 2>&1 200>&- &
echo "[selfheal $(date '+%F %T')] 已发起 setsid 拉起 watchdog（拉起进程 PID=$!）" >> "$LOG"
