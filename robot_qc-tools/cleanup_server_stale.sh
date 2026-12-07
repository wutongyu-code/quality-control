#!/usr/bin/env bash
# ============================================================================
# 服务器侧清理残留脚本（本地写好 → scp 到服务器 → 服务器 SSH 内 bash 运行）
#
# 处理两项：
#   [1] P3 收尾：sync_keyframes_to_json.py 归档为 .superseded（可逆 mv）
#   [2] P1 收尾：删除服务器侧 3 个旧名副本（rebuild_joints_pazhou1/
#                rebuild_joints_slidedoor/ rebuild_slidedoor_stale_mp4）
#
# ⚠️ [2] 的 rm 不可逆！但本地 D:\quality_control\scripts\ 已留存同名 *.superseded
#    正本（与服务器副本逐字节等价，仅文档常量硬编码旧路径差异），故服务器删除
#    仅是清掉 stale 重复，数据正本在本地，删除安全。
#
# 脚本全程「先取证 ls → 存在才动作」，缺文件自动跳过，不会因 ls 失败误删。
# ============================================================================
set -e
cd ~/robot_qc/robot_qc-tools || { echo "无法 cd 到 ~/robot_qc/robot_qc-tools"; exit 1; }

echo "=== [取证] 当前残留文件 ==="
ls -l sync_keyframes_to_json.py 2>/dev/null || echo "P3: sync_keyframes_to_json.py 不存在（已归档或本就无）"
for f in rebuild_joints_pazhou1.py rebuild_joints_slidedoor.py rebuild_slidedoor_stale_mp4.py; do
  ls -l "$f" 2>/dev/null || echo "P1: $f 不存在（已清或本就无）"
done

echo
echo "=== [执行 1] P3 归档（可逆 mv → .superseded）==="
if [ -f sync_keyframes_to_json.py ]; then
  mv sync_keyframes_to_json.py sync_keyframes_to_json.py.superseded
  echo "P3: 已归档 -> sync_keyframes_to_json.py.superseded"
else
  echo "P3: 无残留，跳过"
fi

echo
echo "=== [执行 2] P1 删除服务器旧副本（⚠️ 不可逆；本地 *.superseded 已留正本）==="
for f in rebuild_joints_pazhou1.py rebuild_joints_slidedoor.py rebuild_slidedoor_stale_mp4.py; do
  if [ -f "$f" ]; then
    rm -f "$f"
    echo "P1: 已删除 $f"
  else
    echo "P1: $f 不存在，跳过"
  fi
done

echo
echo "=== [复核] 清理后相关文件 ==="
ls -l sync_keyframes_to_json.py* rebuild_joints_pazhou1.py* rebuild_joints_slidedoor.py* rebuild_slidedoor_stale_mp4.py* 2>/dev/null
echo "DONE"
