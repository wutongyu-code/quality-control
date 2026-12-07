#!/bin/bash
# 自动进入 tmux 启动服务；如果已经在 tmux 里就直接启动
set -e

cd "$(dirname "$0")"

if ! command -v tmux &>/dev/null; then
    echo "[tmux] 当前服务器未安装 tmux，且你没有 root 权限安装。"
    echo "[tmux] 已自动改用不依赖 tmux 的后台启动方案："
    echo ""
    bash start_daemon.sh
    exit 0
fi

if [ -z "$TMUX" ]; then
    echo "[tmux] 新建会话 qc_api 并启动服务..."
    echo "[tmux] 启动后按 Ctrl+B, 再按 D 可退出并保持后台运行"
    echo "[tmux] 之后重新连上：tmux attach -t qc_api"
    exec tmux new-session -s qc_api "bash run.sh"
else
    echo "[tmux] 已在 tmux 会话中，直接启动服务..."
    bash run.sh
fi
