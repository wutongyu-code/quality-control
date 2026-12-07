#!/bin/bash
# install_cron.sh — 把分钟级自愈注册进当前用户的 crontab（幂等，可重复执行）
#
# 行为：
#   1. 读取现有 crontab（若有），删掉所有引用 watchdog.sh / cron_self_heal.sh 的旧行
#      （含之前可能因 CRLF 崩掉的版本），保留 backup / weekly 等其他任务。
#   2. 追加两行自愈任务：
#        * * * * *           bash <dir>/cron_self_heal.sh >> /tmp/qc-cron.log 2>&1
#        @reboot sleep 10 && bash <dir>/cron_self_heal.sh >> /tmp/qc-cron.log 2>&1
#   3. 写回 crontab 并打印结果。
#
# 用法：把本目录 scp 到服务器后，在 multi_user_qc/ 下执行：
#   bash install_cron.sh

export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HEAL="$SCRIPT_DIR/cron_self_heal.sh"

# 合并：保留非自愈相关旧行 + 追加两行自愈（已用 grep -v 去重，可重复执行）
#
# ⚠️ 历史坑：早期版本用 `grep -v ... ; echo ; echo ) | crontab -`，
#    但 grep 输出末尾可能无换行，导致第一条 echo 被焊死成单行 → cron 整条拒收。
#    现改用临时文件 + 强制补换行，彻底杜绝焊行。
TMP="$(mktemp)"
crontab -l 2>/dev/null | grep -v -E "watchdog|cron_self_heal" > "$TMP"
# 若旧内容非空且末尾无换行，补一个换行，避免第一条自愈行被焊上
if [ -s "$TMP" ] && [ -n "$(tail -c1 "$TMP")" ]; then
    printf '\n' >> "$TMP"
fi
printf '%s\n' \
  "* * * * * bash $HEAL >> /tmp/qc-cron.log 2>&1" \
  "@reboot sleep 10 && bash $HEAL >> /tmp/qc-cron.log 2>&1" \
  >> "$TMP"
crontab "$TMP"
rm -f "$TMP"

echo "=== 已更新 crontab ==="
crontab -l
