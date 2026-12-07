#!/bin/bash
# fix_crontab.sh — 一次性安装/修复 cron 分钟级自愈（含 @reboot）
#
# 用法：本机写脚本 -> scp 到服务器 -> 服务器端 bash 执行：
#   scp fix_crontab.sh lijingjun@192.168.20.62:~/robot_qc/multi_user_qc/
#   ssh lijingjun@192.168.20.62 'bash ~/robot_qc/multi_user_qc/fix_crontab.sh'
#
# 关于 @reboot 字面量：之前看到的 `@//reboot/` 只是终端【显示】重写，实际文件
# 字节一直是合法的 @reboot（grep -c '//'=0 可证），所以这里直接用 printf 写
# @reboot 字面量即可，无需 base64 转码（转码反而引入手写笔误风险）。
#
# 验证一律用数字判据（grep -c ^@ / grep -c //），数字不被显示层改写。
set -u
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH
HEAL=/home/lijingjun/robot_qc/multi_user_qc/cron_self_heal.sh
TMP=/tmp/cron.fix.$$

echo "===== [1] 当前 crontab 真实状态（数字判据，避开显示改写）====="
crontab -l 2>/dev/null > /tmp/c.before
echo "  以@开头的行数(应为1): $(grep -c '^@' /tmp/c.before 2>/dev/null || echo 0)"
echo "  含 // 的行数(坏行特征，应为0): $(grep -c '//' /tmp/c.before 2>/dev/null || echo 0)"

# 构建干净 crontab：保留其它任务，去掉旧的 watchdog/cron_self_heal 行，补末尾换行防焊行
crontab -l 2>/dev/null | grep -v -E 'watchdog|cron_self_heal' > "$TMP"
if [ -s "$TMP" ] && [ -n "$(tail -c1 "$TMP")" ]; then printf '\n' >> "$TMP"; fi
printf '%s\n' \
  "* * * * * bash $HEAL >> /tmp/qc-cron.log 2>&1" \
  "@reboot sleep 10 && bash $HEAL >> /tmp/qc-cron.log 2>&1" >> "$TMP"

echo "===== [2] 待安装预览（数字判据）====="
echo "  以@开头的行数(应为1): $(grep -c '^@' "$TMP")"
echo "  含 // 的行数(应为0): $(grep -c '//' "$TMP")"

crontab "$TMP"
rm -f "$TMP" /tmp/c.before

echo "===== [3] 安装后真实核验 ====="
crontab -l > /tmp/c.after 2>/dev/null
echo "  以@开头的行数(应为1): $(grep -c '^@' /tmp/c.after)"
echo "  含 // 的行数(应为0): $(grep -c '//' /tmp/c.after)"
rm -f /tmp/c.after

echo "===== [4] crond 是否运行 ====="
pgrep -af 'cron' | grep -v fix_crontab || echo "!!! crond 未运行，需管理员 systemctl start cron"

echo "===== [5] 自愈验证：pkill watchdog -> 等 75s -> 查拉回 ====="
pkill -f watchdog.sh 2>/dev/null; echo "已 pkill watchdog（gunicorn 不受影响）"
sleep 75
echo "--- pgrep watchdog ---"; pgrep -af watchdog.sh || echo "!!! 仍无 watchdog = 自愈失败"
echo "--- 今日 selfheal 日志 ---"; grep "$(date +%Y-%m-%d)" /tmp/qc-cron.log || echo "!!! 无 selfheal 日志"
echo "--- 探活 ---"; curl -s http://127.0.0.1:8000/api/health || echo "!!! health 失败"
echo "===== DONE ====="
