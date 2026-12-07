#!/usr/bin/env bash
# build_video_all.sh — 串行视频编码全部 home_sampled 文档（低优先级，不卡同事）
# 用法：
#   bash build_video_all.sh            # 前台跑（SSH 断开即停）
#   setsid bash build_video_all.sh >/dev/null 2>&1 &   # 后台跑（断 SSH 也继续）
# 监控： tail -f /tmp/build_video_all.log
# 停止： pkill -f build_episodes
set -u

REPO="$HOME/robot_qc"
MULTI="$REPO/multi_user_qc"
# uid 动态获取：换机器/换账号时自动适配（旧环境 1017 已废弃）
SMB="/run/user/$(id - u)/gvfs/smb-share:server=data.local,share=data/embodiment_data"
LOG="/tmp/build_video_all.log"

# 安全校验：SMB 必须已挂载，否则 build 会扫到 0 文档
if [ ! -d "$SMB/origin" ]; then
  echo "ERROR: SMB 未挂载，先执行: gio mount smb://data.local/data" | tee -a "$LOG"
  exit 1
fi

# 待编码文档（grasp_bottle 已跑完，不含；如需全部重跑加回去即可）
DOCS=(
  20260804_AF3A-5_lift_bottle
  20260804_AF3A-5_open_door_without_going_inside
  20260805_AF3A-5_grasp_bottle_and_handover
  20260806_AF3A-5_takeover_gadgets
  20260810_AF3A-5_open_door_extra
  20260810_AF3A-5_push_door
  20260810_AF3A-5_takeover_gadgets
  20260803_AF3A-5
  20260804_AF3A-5
)

cd "$MULTI" || { echo "ERROR: 找不到 $MULTI" | tee -a "$LOG"; exit 1; }

echo "===== 视频编码开始 $(date) | 共 ${#DOCS[@]} 个文档 =====" | tee -a "$LOG"
for doc in "${DOCS[@]}"; do
  echo "===== START $doc $(date) =====" | tee -a "$LOG"
  # nice -n 19：CPU 低优先级（机器忙时让给同事）
  # ionice -c 3：IO 最低优先级（读 HDF5/写 mp4 不抢 SMB 带宽）
  # 串行逐个跑，避免 ffmpeg 多进程叠满核
  nice -n 19 ionice -c 3 python3 build_episodes.py --all --doc "$doc" 2>&1 | tee -a "$LOG"
  echo "===== DONE  $doc $(date) =====" | tee -a "$LOG"
done
echo "===== 全部完成 $(date) =====" | tee -a "$LOG"
