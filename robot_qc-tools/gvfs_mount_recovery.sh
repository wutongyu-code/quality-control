#!/usr/bin/env bash
# ============================================================================
# gvfs / SMB 挂载掉线 · 自查 + 恢复 一键脚本（robot_qc 8000 质检站）
# ----------------------------------------------------------------------------
# 运行位置：服务器 lijingjun@192.168.20.62（无 sudo），SSH 进去直接跑。
# 背景：数据在 NAS(data.local = 192.168.20.137)，经 gvfs 用户态挂载到
#       /run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/
#   gvfs 是【会话级】挂载 —— 服务器重启 / 桌面会话注销 / 网络抖动 / NAS 重启，
#   都会让它「掉」或变成「僵尸(stale)」。这正是视频 500、joint 全平、health 变慢的根因之一。
# 关键点：纯挂载层问题，恢复后浏览器 Ctrl+F5 即可，【无需重启 gunicorn】。
# 本脚本只做三件事：① 自查现在是什么状态 ② 按铁律恢复 ③ 验证。
# ============================================================================
set -u

# —— 0. 常量（gvfs 路径里硬编码了 uid，换机若 uid 变必须改这里）——
UID_=$(id -u)
GVFS_ROOT="/run/user/${UID_}/gvfs"
SMB_SHARE="smb://data.local/data"
MOUNT_DIR="${GVFS_ROOT}/smb-share:server=data.local,share=data"
EMB="${MOUNT_DIR}/embodiment_data"          # 真正要读的数据根

echo "===== [0] 环境 ====="
echo "uid        = ${UID_}   (gvfs 路径依赖此 uid，必须和【运行 gunicorn 的会话】一致)"
echo "gvfs 根     = ${GVFS_ROOT}"
echo "SMB 后端    = ${SMB_SHARE}"

# ----------------------------------------------------------------------------
# 1. 自查：先搞清楚挂载现在是三种状态里的哪一种，再决定怎么修。
#    A. 活着(alive)  : gio 有条目 + ls 挂载点能正常列出目录
#    B. 僵尸(stale)  : gio 显示「已挂载」，但 ls 挂载点报「输入/输出错误」
#                       （后端 SMB 会话已断、挂载项残留。此时 gio mount 只会回
#                        「位置已挂载」而【不肯重连】，必须先卸载再挂）
#    C. 掉了(gone)   : gio 表里没有条目 / 挂载点目录都不存在
# ----------------------------------------------------------------------------
echo
echo "===== [1] 自查挂载状态 ====="

# 1a. gio 挂载表里还有没有 data.local 这条
if gio mount -l 2>/dev/null | grep -qi "data.local"; then
  GIO_HAS=1
  echo "[gio ] 条目存在：smb://data.local/data 在 gio 挂载表内"
else
  GIO_HAS=0
  echo "[gio ] 条目缺失：gio 挂载表里没有 data.local（→ 状态 C：整挂载掉了）"
fi

# 1b. FUSE 挂载点目录本身在不在
if [ -d "${MOUNT_DIR}" ]; then
  FUSE_DIR=1
  echo "[fuse] 挂载点目录存在：${MOUNT_DIR}"
else
  FUSE_DIR=0
  echo "[fuse] 挂载点目录不存在（→ 状态 C：挂载完全掉了）"
fi

# 1c. 真正去读一下后端：能列目录=活着/后端在线；I/O 错误=僵尸
#     优先用 ls 测 FUSE 路径；若 headless 下 FUSE 桥还没接（ls 也会失败），
#     改用 `gio list` 走 SMB 后端直连来绕过 FUSE 判活。
if [ "${FUSE_DIR}" = "1" ]; then
  if ls "${EMB}" >/dev/null 2>&1; then
    IO_OK=1
    echo "[io  ] ls ${EMB} 正常 → 挂载【活着】"
  else
    IO_OK=0
    echo "[io  ] ls ${EMB} 失败(输入/输出错误) → 挂载【僵尸 stale】"
  fi
else
  if gio list "${SMB_SHARE}/embodiment_data" >/dev/null 2>&1; then
    IO_OK=1
    echo "[io  ] gio list 后端可读 → 后端在线，仅 FUSE 桥未接（服务走 gio 后端照样能读）"
  else
    IO_OK=0
    echo "[io  ] gio list 后端也失败 → 后端不可达"
  fi
fi

# 1d. 顺手打一眼 health（服务在跑的话）：
#     smb_origin_exists:false / smb_qc_exists:false = 挂载从应用视角不可见；
#     整体耗时 >2s = 僵尸挂载上 stat 被阻塞（服务其实还活着，仍返 200）。
HEALTH=$(curl -s -m 15 http://127.0.0.1:8000/api/health 2>/dev/null)
if [ -n "${HEALTH}" ]; then
  echo "[health] ${HEALTH}" | head -c 500
  echo
else
  echo "[health] 服务无响应（可略过，本脚本只管挂载，不依赖服务）"
fi

# ----------------------------------------------------------------------------
# 2. 状态判定：活着就直接结束；否则进入恢复。
# ----------------------------------------------------------------------------
echo
echo "===== [2] 状态判定 ====="
if [ "${GIO_HAS}" = "1" ] && [ "${IO_OK}" = "1" ]; then
  echo "✅ 挂载正常，无需处理。脚本结束。"
  exit 0
fi
echo "⚠️ 挂载异常（GIO_HAS=${GIO_HAS} IO_OK=${IO_OK}），进入恢复流程。"

# ----------------------------------------------------------------------------
# 3. 恢复（铁律，全部来自 2026-09-22 实战，勿自作主张改顺序）：
#    · stale ≠ gone：gio 显示已挂载但 ls I/O 错 → gio mount 不会重连，
#      必须【先 gio mount -u 卸载，再 gio mount 重挂】。
#    · 禁用 `killall gvfsd-smb`：会撕掉整个 gvfs 挂载（曾出过重大事故）。
#    · 禁用 `dbus-run-session -- gio mount`：新开孤立 bus，碰不到原
#      /run/user/1017/gvfs，且连 share 超时。
#    · 如确需重建 daemon，只杀自己的：`kill $(pgrep -u $UID gvfsd)`。
# ----------------------------------------------------------------------------
echo
echo "===== [3] 执行恢复 ====="

echo ">> 3a. 卸载旧挂载（僵尸必须这步才能真正重连；若本来就没挂，报错忽略即可）"
gio mount -u "${SMB_SHARE}" 2>&1 | sed 's/^/      /' || true

echo ">> 3b. 重新挂载（SSH 直连通常无需凭据；要凭据按提示输入）"
gio mount "${SMB_SHARE}" 2>&1 | sed 's/^/      /' || true

echo ">> 3c. 等 2 秒让 FUSE 桥接"
sleep 2

echo ">> 3d. 验证挂载点可读"
if ls "${EMB}" >/dev/null 2>&1; then
  echo "      ✅ ls ${EMB} 正常，挂载已恢复"
elif gio list "${SMB_SHARE}/embodiment_data" >/dev/null 2>&1; then
  echo "      ✅ gio list 后端可读，挂载已恢复（FUSE 桥未接也不影响服务，服务走 gio 后端）"
else
  echo "      ❌ 重挂后仍不可读 → 极可能是 NAS 侧问题（data.local=192.168.20.137 磁盘错 / SMB 会话崩）"
  echo "         非服务器可修，转查 NAS / 管理员。脚本结束。"
  exit 2
fi

# ----------------------------------------------------------------------------
# 4. 收尾
#    纯挂载层问题 → 浏览器 Ctrl+F5 强刷即可，【无需重启 gunicorn】。
#    仅当 health 仍 smb_*_exists:false 或视频仍 500，才考虑重启服务。
# ----------------------------------------------------------------------------
echo
echo "===== [4] 收尾 ====="
echo "✅ 挂载已恢复。纯挂载层问题 → 浏览器 Ctrl+F5 强刷即可，无需重启 gunicorn。"
echo "   若强刷后仍有问题，再考虑重启服务（在 gunicorn 所在会话跑）："
echo "     pkill -f gunicorn; sleep 2; cd ~/robot_qc/multi_user_qc && setsid bash run.sh"
echo "   若重挂仍 I/O 错 → 是 NAS 侧问题，找管理员，别在服务器上折腾挂载了。"
