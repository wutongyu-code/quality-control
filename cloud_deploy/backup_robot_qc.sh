#!/usr/bin/env bash
# =============================================================================
# backup_robot_qc.sh — robot_qc 运行时生产数据定时备份
#
# 备份内容（质检生产数据，丢失不可恢复）：
#   state.json   所有采集/导入回合元数据 + 完整关节时间线
#   pass.h5      标"顺畅✓"回合归档
#   fail.h5      标"不可用✗"回合归档
#   imports/     导入的视频 + JointStatus.txt + 时间戳文件（回放视频源）
#
# 特性：
#   - 打包到 ~/robot_qc/backups/robot_qc_backup_<时间戳>.tar.gz
#   - 自动轮转，默认只保留最近 7 份（ROBOT_QC_BACKUP_KEEP 可调）
#   - 可选镜像到共享盘（ROBOT_QC_MIRROR_DIR 存在才复制，gvfs 挂了才有用）
#   - listener 运行中直接执行即可；state.json 每 60s 重写，
#     tar 提示 "file changed as we read it" 属正常（快照差一点，不影响恢复）
#
# 手动执行一次：
#   bash ~/robot_qc/cloud_deploy/backup_robot_qc.sh
#
# 配置定时（用户级 crontab，无需 sudo）：
#   crontab -e
#   加入下行（每 6 小时一次；日志追加到 backup.log）：
#   0 */6 * * * bash ~/robot_qc/cloud_deploy/backup_robot_qc.sh >> ~/robot_qc/logs/backup.log 2>&1
#
# 恢复方法：
#   bash stop_robot_qc.sh
#   tar xzf ~/robot_qc/backups/robot_qc_backup_<时间戳>.tar.gz -C ~/robot_qc/cloud_deploy/
#   bash start_robot_qc.sh
# =============================================================================
set -u

DEPLOY_DIR="${ROBOT_QC_HOME:-$HOME/robot_qc/cloud_deploy}"
BACKUP_DIR="${ROBOT_QC_BACKUP_DIR:-$HOME/robot_qc/backups}"
MIRROR_DIR="${ROBOT_QC_MIRROR_DIR:-}"      # 可选：共享盘镜像目录（如 gvfs 挂载点下路径）
KEEP="${ROBOT_QC_BACKUP_KEEP:-30}"          # 保留最近 N 份
STAMP="$(date +%Y%m%d_%H%M%S)"
ARCHIVE="$BACKUP_DIR/robot_qc_backup_$STAMP.tar.gz"

echo "[$(date '+%F %T')] 开始备份 $DEPLOY_DIR -> $ARCHIVE"

if [ ! -d "$DEPLOY_DIR" ]; then
    echo "[FAIL] 部署目录不存在: $DEPLOY_DIR" >&2
    exit 1
fi
mkdir -p "$BACKUP_DIR" "$HOME/robot_qc/logs"

# 打包（--ignore-failed-read 容忍运行中文件变化；缺失的可选文件不致命）
tar --ignore-failed-read -czf "$ARCHIVE" -C "$DEPLOY_DIR" \
    state.json pass.h5 fail.h5 imports 2>/dev/null
rc=$?
# tar 退出码: 0=正常, 1=部分文件读取中变化(可接受), 其他=失败
if [ $rc -gt 1 ] || [ ! -s "$ARCHIVE" ]; then
    echo "[FAIL] 打包失败 (tar rc=$rc)" >&2
    rm -f "$ARCHIVE"
    exit 1
fi

SIZE="$(du -h "$ARCHIVE" | cut -f1)"
echo "[OK] 备份完成: $ARCHIVE ($SIZE)"

# 可选镜像到共享盘（目录当前存在才复制；gvfs 掉线时自动跳过）
if [ -n "$MIRROR_DIR" ]; then
    if [ -d "$MIRROR_DIR" ]; then
        cp "$ARCHIVE" "$MIRROR_DIR/" && echo "[OK] 已镜像到 $MIRROR_DIR"
    else
        echo "[WARN] 镜像目录不存在(共享盘未挂载?): $MIRROR_DIR — 跳过镜像"
    fi
fi

# 轮转：只保留最近 KEEP 份
cd "$BACKUP_DIR" || exit 0
ls -1t robot_qc_backup_*.tar.gz 2>/dev/null | tail -n "+$((KEEP + 1))" | while read -r old; do
    rm -f "$old" && echo "[OK] 轮转删除旧备份: $old"
done

echo "[$(date '+%F %T')] 备份流程结束"
