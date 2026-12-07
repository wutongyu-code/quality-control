#!/bin/bash
# backup_tc_tags.sh — 典型案例标签 tags.json 的定时备份（防误删 / 损坏 / 误清空）
#
# 背景（2026-10-28 事故复盘）：
#   典型案例页的标签曾整体丢失，根因有二：
#     ① 前端第二版把服务端持久化整段删掉，只剩浏览器 localStorage；
#     ② 后端 _tc_tags_read() 把「读失败/JSON 损坏」静默吞成 {}，
#        下一次 read-modify-write 就把全部标签覆盖成空。
#   两者修复后，tags.json 成了【唯一副本】——必须有独立备份。
#
# 做法：
#   · 源：SMB 上的 quality_check/Typical_case/tags.json
#   · 备份落【服务器本地盘】~/robot_qc/backups/tc_tags/（不落 SMB！
#     备份和数据源必须不同故障域，否则源一坏备份跟着坏）
#   · 内容哈希比对：只有内容变了才新增一份带时间戳的快照
#   · 保留最近 200 份；额外维护 latest.json（当前快照）与 latest.md5
#   · 源内容不是合法 JSON dict 时【拒绝备份】（不把损坏文件存成"备份"）
#   · flock 防 cron 重入并发
#
# 部署（服务器 SSH，普通用户，无 sudo）：
#   scp backup_tc_tags.sh lijingjun@192.168.20.62:~/robot_qc/
#   ssh lijingjun@192.168.20.62 'chmod +x ~/robot_qc/backup_tc_tags.sh'
#   # 装 cron（每 10 分钟一次）
#   ssh lijingjun@192.168.20.62 'crontab -l | { cat; echo "*/10 * * * * bash /home/lijingjun/robot_qc/backup_tc_tags.sh"; } | crontab -'
#
# 手工执行 / 立即备份：
#   bash ~/robot_qc/backup_tc_tags.sh
#
# 恢复（万一 tags.json 被清空/损坏）：
#   ls -lt ~/robot_qc/backups/tc_tags/ | head
#   cp ~/robot_qc/backups/tc_tags/tags_20261028_163000.json \
#      "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/Typical_case/tags.json"
#   # 或用 gio（更稳，走后端不受 FUSE 缓存影响）：
#   gio copy ~/robot_qc/backups/tc_tags/tags_20261028_163000.json \
#     "smb://data.local/data/embodiment_data/quality_check/Typical_case/tags.json"
#   # 恢复后 8000 站无需重启（每次请求都实时读文件），前端 Ctrl+F5 即可
set -u

# cron 的 PATH 极简（默认只有 /usr/bin:/bin），gio 属于 glib2 包虽通常在 /usr/bin，
# 但仍显式兜一层，避免 PATH 差异导致"gio 找不到 → 脚本静默不备份"。
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH

SRC_URI="smb://data.local/data/embodiment_data/quality_check/Typical_case/tags.json"
SRC_PATH="/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/Typical_case/tags.json"
BACKUP_DIR="${HOME}/robot_qc/backups/tc_tags"
KEEP=200
LOG=/tmp/qc-tc-tags-backup.log
LOCK=/tmp/qc-tc-tags-backup.lock
TMP=/tmp/tc_tags_now.json

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

# ── flock 防并发（cron 上一轮没跑完时本轮静默退出）────────────────
# ⚠️ 必须做存在性检测：flock 缺失时 `flock -n 200` 返回 127，
#    配合 `|| exit 0` 会让脚本【静默什么都不做】——比不加锁更危险。
if command -v flock >/dev/null 2>&1; then
    exec 200>"$LOCK"
    flock -n 200 || exit 0
else
    log "flock 不可用 —— 跳过并发锁（cron 串行场景可接受）"
fi

mkdir -p "$BACKUP_DIR" || { log "创建备份目录失败: $BACKUP_DIR"; exit 1; }

# ── 读源：优先 gio cat（走 SMB 后端，避开 gvfs FUSE 属性缓存）；
#    gio 缺失/失败则降级 cat gvfs 路径；两者都不行才放弃 ────────────
if command -v gio >/dev/null 2>&1; then
    gio cat "$SRC_URI" > "$TMP" 2>/dev/null || rm -f "$TMP"
else
    log "gio 不可用 —— 降级用 cat 读 gvfs 路径"
fi
if [ ! -s "$TMP" ] && [ -r "$SRC_PATH" ]; then
    cat "$SRC_PATH" > "$TMP" 2>/dev/null || rm -f "$TMP"
fi
if [ ! -s "$TMP" ]; then
    log "读取源失败（gio 与 gvfs 路径均不可读 / 源尚未创建）—— 跳过"
    rm -f "$TMP"
    exit 0
fi

# ── 校验：必须是合法 JSON 且顶层为 dict（损坏文件不配当备份）──────
if ! python3 -c "import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if isinstance(d,dict) else 1)" "$TMP" 2>/dev/null; then
    log "源内容不是合法 JSON dict —— 拒绝备份（疑似损坏）"
    rm -f "$TMP"
    exit 0
fi

NEW_HASH=$(md5sum "$TMP" | awk '{print $1}')
LAST_HASH=""
[ -f "$BACKUP_DIR/latest.md5" ] && LAST_HASH=$(cat "$BACKUP_DIR/latest.md5" 2>/dev/null)

if [ "$NEW_HASH" = "$LAST_HASH" ]; then
    log "内容未变化（hash=$NEW_HASH）—— 不新增快照"
    rm -f "$TMP"
    exit 0
fi

STAMP=$(date '+%Y%m%d_%H%M%S')
SNAP="$BACKUP_DIR/tags_$STAMP.json"
if ! cp "$TMP" "$SNAP"; then
    log "写入快照失败: $SNAP"
    rm -f "$TMP"
    exit 1
fi
cp "$TMP" "$BACKUP_DIR/latest.json" 2>/dev/null
echo "$NEW_HASH" > "$BACKUP_DIR/latest.md5"

# ── 轮转：只保留最近 KEEP 份快照 ────────────────────────────────
ls -1t "$BACKUP_DIR"/tags_*.json 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r f; do
    rm -f "$f" 2>/dev/null
done

N=$(python3 -c "import json,sys;print(len(json.load(open(sys.argv[1]))))" "$TMP" 2>/dev/null || echo "?")
rm -f "$TMP"
log "已备份 tags.json → $(basename "$SNAP")（hash=$NEW_HASH，条目=$N）"
exit 0
