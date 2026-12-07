#!/usr/bin/env bash
# ============================================================================
# 部署回归测试脚本 + qc_paths.py + 两修复脚本 到 8000 站服务器
#
# ⚠️ 本脚本在【本地 MobaXterm / Git Bash】执行，绝不在 SSH 会话内跑 scp
#    （服务器 shell 里 scp 会自我覆盖 + 问密码 → 跑错环境 Ctrl+C）
# ⚠️ scp 后必须 md5 闭环校验（别只看传输百分比）
#
# 基线 md5（本地 D:\quality_control\scripts，2026-10-09 起）：
#   test_dup_claim.py           32ae2c4ce501c5430a9037910e338955
#   verify_collab_fix.py        0c0ef1ecfd99dc3581c9e24fd49b78b9
#   qc_paths.py                 cf367ef7bac163233f06e50ac921203d
#   import_one_doc.py           d288293aec4932d9d12210ec42266837
#   patch_local_qc_float_v2.py  ece773988aed5f4c87ece9a3bc5411e3
#
# 落点：lijingjun@192.168.20.62:~/robot_qc/robot_qc-tools/
#   - 该目录是服务器脚本根；qc_paths.ensure_qc_on_path() 解析 here.parent/multi_user_qc
#     = ~/robot_qc/multi_user_qc（后端 config.py/db.py 所在），两测试脚本 import 正常。
#   - qc_paths.py 此前已在服务器（P1 部署过），本次重传为幂等覆盖，无害。
#   - import_one_doc.py 新 fallback（HERE/multi_user_qc 不存在 → HERE.parent/multi_user_qc）
#     使脚本在该子目录下也能解析 config；patch_local_qc_float_v2.py 仅 frontend 补丁工具，位置无依赖。
# ============================================================================
set -e
cd /d/quality_control/scripts || { echo "无法 cd 到脚本目录"; exit 1; }

echo "==> [1/2] 本地 md5 基线"
md5sum test_dup_claim.py verify_collab_fix.py qc_paths.py import_one_doc.py patch_local_qc_float_v2.py

echo "==> [2/2] scp 五文件 → lijingjun@192.168.20.62:~/robot_qc/robot_qc-tools/"
scp test_dup_claim.py verify_collab_fix.py qc_paths.py import_one_doc.py patch_local_qc_float_v2.py lijingjun@192.168.20.62:~/robot_qc/robot_qc-tools/

echo "==> scp 完成（传输百分比不可信，请按下方在 SSH 内做 md5 闭环）"
cat <<'EOF'

==================== 服务器侧（另开 SSH 执行） ====================
cd ~/robot_qc/robot_qc-tools

# ① md5 闭环：应与本地基线逐字节一致
md5sum test_dup_claim.py verify_collab_fix.py qc_paths.py import_one_doc.py patch_local_qc_float_v2.py

# ② 编译核验：五文件均须 COMPILE_OK
python3 -m py_compile test_dup_claim.py verify_collab_fix.py qc_paths.py import_one_doc.py patch_local_qc_float_v2.py && echo COMPILE_OK

# ③ 确认后端 config/db 存在（qc_paths 会解析 ~/robot_qc/multi_user_qc）
ls -l ~/robot_qc/multi_user_qc/config.py ~/robot_qc/multi_user_qc/db.py

# ④ 跑回归（两脚本均用临时 db，不会碰真实数据）
python3 test_dup_claim.py     # 预期：全部通过 ✅ 多人并发下『同一人不可双占』
python3 verify_collab_fix.py  # 预期：=== N/N PASS === / ALL_PASS
===================================================================
EOF
