#!/bin/bash
# 多用户标注平台启动脚本（普通用户空间）
set -e

cd "$(dirname "$0")"

# 部署环境变量（① 反代端口 / ③ 缓存目录 / Caddy 路径），与 watchdog.sh 保持一致。
# 关键：本脚本也必须读 deploy.env，否则手动 `bash run.sh` 会按默认 ${API_PORT:-8000}
# 直接绑 8000，与 Caddy（已占 8000 反代回 8800）抢端口导致整站崩。
# deploy.env 不存在则跳过（旧部署行为不变：gunicorn 仍绑 8000）。
set -a
[ -f "$(dirname "$0")/deploy.env" ] && . "$(dirname "$0")/deploy.env"
set +a

echo "[1/3] 安装依赖（如已安装会跳过，断网容错）"
python3 -m pip install -r requirements.txt --user || true

echo "[2/3] 初始化本地文档工作区（失败不阻塞启动）"
python3 scan_document_dirs.py || true

# 注：视频后台编码 worker 改由 watchdog.sh（cron 自愈合层）统一拉起与自愈，
#     本脚本不再重复拉起，避免与 watchdog.sh 双拉起触发 flock 单例守卫刷屏。
#     run.sh 仅负责 gunicorn + 依赖/文档初始化；worker 经 watchdog.sh 常驻保活。

echo "[3/3] 启动 API 服务（gevent worker，端口 8000）"
# 多 worker 模式（-w 8）：并行接纳连接；实测 RPS 21→77 @ -w4，但本服务瓶颈是
# 单 SMB/gvfs 挂载（1 个 FUSE 守护 + 1 个 SMB 会话），并非 CPU。worker 数超过
# SMB/本地盘能喂的上限只增内存与线程争用、不增吞吐，故从 16 回退到 8。
# 视频热路径已解耦 SMB（本地缓存 + 写即预热），SMB 仅缓存未命中时走一次，
# 且 video_cache 已用跨进程信号量限制并发 SMB 拷贝（VIDEO_CACHE_COPY_SLOTS，默认 4），
# 防冷缓存雷群打爆单挂载。（服务器内存吃紧可继续回调 -w 4）
# 并发写 annotations.json 已用 fcntl 文件锁（anno_file_lock）做跨进程串行保护，
# 按 doc_id 粒度，不同文档可并行写，不会重蹈 T1 的并发覆盖。
# C 阶段「连接队列调优」：
#   --keep-alive 5  → 客户端复用同一 TCP 连接发多个请求，从源头降低新建连接速率（10054 的对症药）
#   --backlog 4096  → 增大监听 accept 队列，缓解瞬时连接洪峰（受系统 somaxconn 限制，无 sudo 改不了系统级，但调大仍可能部分生效）
# 优先使用调用方已导出的 APP_VERSION；未导出再从 git 取（setsid 子 shell 常丢 PATH，
# 导致 git 找不到而回退 dev）。部署时建议显式 export APP_VERSION=<commit> 再启 run.sh。
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export APP_VERSION="${APP_VERSION:-$(cd "$REPO_DIR" >/dev/null 2>&1 && command -v git >/dev/null 2>&1 && git rev-parse --short HEAD 2>/dev/null || echo dev)}"
# 安全：SECRET_KEY 持久化到文件（首次启动生成，之后每次启动复用同一把）。
# Flask 用它签名 session cookie；默认值 "dev-secret-change-me" 可被攻击者伪造管理员会话。
# ⚠️ 不能每次启动随机生成：密钥一换，所有已签发的 session cookie 全部失效，
#    用户退出文档回到首页时会被踢回登录界面（管理员还要重输密码）。
_SECRET_KEY_FILE="${HOME:-/home/lijingjun}/.robot_qc_secret_key"
if [ -n "${SECRET_KEY:-}" ]; then
    export SECRET_KEY   # 调用方显式传入则尊重调用方
elif [ -s "${_SECRET_KEY_FILE}" ]; then
    export SECRET_KEY="$(cat "${_SECRET_KEY_FILE}")"
else
    export SECRET_KEY="$(python3 -c 'import secrets;print(secrets.token_hex(32))')"
    (umask 077 && printf '%s' "${SECRET_KEY}" > "${_SECRET_KEY_FILE}")
fi
# 视频本地缓存 LRU 上限（GB）：缓存超此值删最旧 mtime 文件防撑爆根盘。
# 默认 30；此前线上根盘曾跌至 ~10G 可用，先压到 8GB，现进一步压到 4GB 留足余量。
# video_encode_worker 经 watchdog.sh 继承同值（见 watchdog.sh 同源 export）。
export VIDEO_CACHE_MAX_GB=4
python3 -m gunicorn -k gevent -w 8 --worker-connections 1000 \
    --keep-alive 5 --backlog 4096 \
    -b 0.0.0.0:${API_PORT:-8000} app:app
