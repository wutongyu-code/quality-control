"""多用户标注平台配置。

所有并发上限、路径、端口均通过环境变量覆盖，默认不硬编码。
"""
import os
import sys
from pathlib import Path

HOME = Path(os.path.expanduser("~"))

# gvfs 挂载路径中的 /run/user/<uid>：服务器用真实 uid，Windows 本地无 os.getuid() 则回退 1017
_RUN_USER_DIR = f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else "/run/user/1017"

BASE_DIR = HOME / "robot_qc"
DOCUMENTS_DIR = BASE_DIR / "documents"
DB_PATH = BASE_DIR / "multi_user_qc.db"
LOG_DIR = BASE_DIR / "logs"

# 关节时间线最大点数（均匀降采样，防 JSON 过大 / 前端卡顿）
JOINT_DOWNSAMPLE = int(os.environ.get("JOINT_DOWNSAMPLE", "120"))

# SMB 挂载路径（GVfs）。必须是 Path：load_joints_from_h5 / scan 均用 `SMB_ORIGIN / rel`
SMB_ORIGIN = Path(os.environ.get(
    "SMB_ORIGIN",
    f"{_RUN_USER_DIR}/gvfs/smb-share:server=data.local,share=data/embodiment_data/origin",
))
# 第二个文档源根：采集端抽稀后的 home_sampled 目录（与 origin 同级的兄弟目录）。
# 可用环境变量 SMB_SAMPLED 覆盖；默认取 origin 的父目录下的 home_sampled。
SMB_SAMPLED = Path(os.environ.get(
    "SMB_SAMPLED",
    str(SMB_ORIGIN.parent / "home_sampled"),
))
# 多源根列表 [(名称, 路径)]：扫描器 / build_episodes 会从这些根下收集 HDF5 文档。
# 顺序即优先级（前者优先，后者若文档名重复则跳过，避免冲突）。
# 运行时（/api/joints、/api/video）只读预处理产物、按 doc_id 定位，与源根无关，无需改。
DOC_SOURCE_ROOTS = [("origin", SMB_ORIGIN)]
if SMB_SAMPLED and SMB_SAMPLED != SMB_ORIGIN:
    DOC_SOURCE_ROOTS.append(("home_sampled", SMB_SAMPLED))

# 强制帧率文档清单：{doc_id: fps}。命中后：
#   - scan_document_dirs 写 camera_duration_s = camera_num_frames / fps（绕过异常相机时间戳）
#   - build_episodes 视频编码直接用 fps（绕过相机时间戳反推 / ts-fix）
# 新增文档只需在此追加一行；留空 dict 即全走原逻辑（零影响其它文档）。
# 例：AF3A-5 相机时间戳异常（跨度 377s / 1000 帧 → 反推 2.65fps 慢放），统一 30fps 重导。
FORCED_FPS_DOCS = {
    "20260909_AF3A-5_store_duty": 30.0,
    "20261012_AF3A-5_approach_shelf_comparison": 30.0,
}
SMB_QUALITY_CHECK = os.environ.get(
    "SMB_QUALITY_CHECK",
    f"{_RUN_USER_DIR}/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check",
)
# 预处理产物（合成视频 / JointStatus.txt 等）落盘根目录。
# 默认取 SMB_QUALITY_CHECK 下的 episodes，与 raw / outcome 同级
# （老板要求：episode 产物统一放在 quality_check 下）。可用环境变量 EPISODES_ROOT 覆盖。
EPISODES_ROOT = Path(os.environ.get(
    "EPISODES_ROOT",
    str(Path(SMB_QUALITY_CHECK) / "episodes"),
))

# 原单用户采集系统状态文件（含 216 条 episode 数据）
LEGACY_STATE_FILE = Path(os.environ.get(
    "LEGACY_STATE_FILE",
    str(BASE_DIR / "cloud_deploy" / "state.json"),
))

# 原系统离线导入的视频存放目录
IMPORTS_DIR = Path(os.environ.get(
    "IMPORTS_DIR",
    str(BASE_DIR / "cloud_deploy" / "imports"),
))

# 并发上限（环境变量覆盖，不写死）
MAX_VIEWERS = int(os.environ.get("MAX_VIEWERS", "500"))
MAX_EDIT_DOCS = int(os.environ.get("MAX_EDIT_DOCS", "200"))
EDIT_IDLE_TIMEOUT_MIN = int(os.environ.get("EDIT_IDLE_TIMEOUT", "120"))   # 2026-10-12：10→120 分钟。
# 原 10 分钟会在「标注页被浏览器冻结/长时间无请求 → 心跳停 → 点返回列表落到首页触发 cleanup_stale」
# 时把会话行删掉，导致 /api/me 401 被大退到登录页。120 分钟对正常人机操作有充足余量。
EDIT_IDLE_TIMEOUT_SEC = EDIT_IDLE_TIMEOUT_MIN * 60

# 服务端口
API_PORT = int(os.environ.get("API_PORT", "8000"))
STATIC_PORT = int(os.environ.get("STATIC_PORT", "8001"))

# 安全（生产环境务必传入稳定密钥，否则 cookie/session 可被伪造、且重启即掉登录）
# 优先级：环境变量 SECRET_KEY > 文件 ~/.robot_qc_secret_key（run.sh/watchdog.sh 持久化写入）
#         > 默认弱密钥。直接从文件读保证 watchdog.sh 直起 gunicorn 也能复用同一把密钥，
#         不依赖某个启动器是否 export 过环境变量。
_SECRET_KEY_FILE = os.path.expanduser("~/.robot_qc_secret_key")
_SECRET_KEY_ENV = os.environ.get("SECRET_KEY")
if _SECRET_KEY_ENV:
    SECRET_KEY = _SECRET_KEY_ENV
elif os.path.exists(_SECRET_KEY_FILE) and os.path.getsize(_SECRET_KEY_FILE) > 0:
    with open(_SECRET_KEY_FILE) as _f:
        SECRET_KEY = _f.read().strip()
else:
    SECRET_KEY = "dev-secret-change-me"
    # 默认弱密钥兜底：生产必须设 env SECRET_KEY 或 ~/.robot_qc_secret_key，否则 session 可伪造
    sys.stderr.write(
        "[WARN] 使用默认弱密钥 SECRET_KEY，存在 session 伪造/重放风险；"
        "生产环境请设置环境变量 SECRET_KEY 或文件 ~/.robot_qc_secret_key\n"
    )

# ── 自动判定阈值（auto_judge.py 用，环境变量可覆盖）──
# R2: episode 帧数 < 此值 → fail；0 禁用此规则
AUTO_MIN_FRAMES = int(os.environ.get("AUTO_MIN_FRAMES", "60"))
# R3: episode 采样率 hz < 此值 → fail；0 禁用
AUTO_MIN_HZ = float(os.environ.get("AUTO_MIN_HZ", "20.0"))
# R4: episode 时长 < 同文档平均 × 此比例 → fail；0 禁用
AUTO_DURATION_RATIO = float(os.environ.get("AUTO_DURATION_RATIO", "0.5"))
# R6: episode 时长 > 此秒数（默认 600s=10min）→ fail；0 禁用
# 异常长 episode（录制未停 / 时间戳错误，曾出现 7447s≈2h）既无业务意义又污染 R4 平均
AUTO_MAX_DURATION_S = float(os.environ.get("AUTO_MAX_DURATION_S", "600"))

# 多标签是否启用 episode 级 CAS 二级防护（默认开启）
ENABLE_EPISODE_CAS = os.environ.get("ENABLE_EPISODE_CAS", "1") in ("1", "true", "True")

# ── 文档归属映射 ───────────────────────────────────────────────────────────
# state.json 的 collection key 是 episode 级（如 AF2A-11_data_1_episode120），
# 不含文档日期。这里把「设备型号 → 目标文档ID」映射出来。
# 用户已确认 216 条均来自 20260724_AF2A-11。
DEVICE_DOC_MAP = {}
DEFAULT_DOC_ID = os.environ.get("DEFAULT_DOC_ID", "20260724_AF2A-11")

# ── 网页隐藏文档 ───────────────────────────────────────────────────────────
# 已处理完毕的批次：doc_id 以这些前缀开头的文档不再出现在各页面文档列表
# （/api/documents 统一过滤；磁盘数据、按 doc_id 直访、导出/清理/裁剪均不受影响）。
# 逗号分隔前缀，环境变量 HIDDEN_DOC_PREFIXES 可覆盖；设为空串可全部恢复显示。
HIDDEN_DOC_PREFIXES = tuple(p for p in os.environ.get("HIDDEN_DOC_PREFIXES", "202607").split(",") if p)

# ── 管理员账号表 ───────────────────────────────────────────────────────────
# 用户名 -> 密码哈希（werkzeug 生成，绝不存明文）。
# 空字符串 "" 表示已预注册、待本人首次登录时自设密码（need_set_password 流程）。
# 哈希实际值持久化在 admins.secret.json（gitignore，不进版本库）；本文件只定义"谁是管理员"。
import json

ADMIN_ACCOUNTS = {
    "admin": "",        # 上司账号：首次登录自设密码
    "lijingjun": "",    # 大D 自己的管理员账号：首次登录自设密码
}

# 运行时设置的密码哈希落盘（gitignore），服务重启后仍生效
ADMINS_SECRET_FILE = BASE_DIR / "multi_user_qc" / "admins.secret.json"
if ADMINS_SECRET_FILE.exists():
    try:
        _secret = json.loads(ADMINS_SECRET_FILE.read_text(encoding="utf-8"))
        for _u, _h in _secret.items():
            if _u in ADMIN_ACCOUNTS:
                ADMIN_ACCOUNTS[_u] = _h
    except Exception:
        pass
