#!/usr/bin/env bash
# =============================================================================
# robot_qc_offline_import.sh — robot_qc 离线批次「提取 → 清态 → 导入」一键脚本
#
# 解决的历史坑（详见工作记忆 2026-07-29）：
#   - analyzer --output 硬编码 /run/user/1001/... 死路 → 必须用 -o 覆盖到当前 uid 的 gvfs 路径
#   - analyzer --input 必须是「批次父目录」(其下每个子目录=一个 batch，且含 hdf5/)
#   - import_batch.py 无 -h；第1参=批次父目录(含 data_*)，第2参 origin 必传(否则 device 退化成"1")
#   - 清导入态须先停 listener（防 60s saver 用内存复活旧数据）
#   - 校验含 [] 的字符串用 grep -qF（固定串），禁用 \[ \] 转义(会被 $$ 展开成 PID)
#
# 用法：
#   bash robot_qc_offline_import.sh                 # 默认: 20260724_AF2A-11，不重抽，仅清态+重导(快)
#   DO_EXTRACT=1 bash robot_qc_offline_import.sh    # 重跑 analyzer 提取(无视频，较快)
#   DO_EXTRACT=1 DO_VIDEO=1 bash ...                # 重跑 analyzer 并合成视频(慢，补上视频)
#
# 环境变量（均可覆盖）：
#   BATCH       批次名，默认 20260724_AF2A-11
#   DO_EXTRACT  =1 时先跑 analyzer（默认 0，直接用已有 SMB 提取产物）
#   DO_VIDEO    =1 时 analyzer 合成视频（默认 1；仅 DO_EXTRACT=1 时生效）
#   APPLY_FIX   =1 时先覆盖 server_update_0729 的新代码（默认 1，包不存在则跳过）
#   COLLECTOR   采集员，默认 lijingjun
#   TASK_TYPE   任务类型，默认 move_box；若源批次含 task_type.txt(0/1/2) 则自动识别：
#              0=开关门(open_door) / 1=搬箱子(move_box) / 2=检放瓶子(pick_place_bottle)
#   FIX_LABELS  =1 时导入后自动收口标签（默认 1）：quality_status=待判定、
#              collection_type_zh 按 TASK_TYPE 回写中文、episode 补 _imported=True
#   RESTORE_LABELS =1 时重导前备份网页已打的人工标签(pass/fail/note)，重导后自动回贴，
#              并重新触发 outcome/summary.csv 导出（默认 1，防重导丢失标注数据）
#   EXPORT_BASE 质检结果导出根目录；非空时写入 $DEPLOY/.export.env，
#              标签落库即归档到 <EXPORT_BASE>/outcome/可用|不可用/summary.csv
#              （默认空=不主动改 .export.env，沿用服务器现有配置）
# =============================================================================
set -u

ROBOT_QC="$HOME/robot_qc"
DEPLOY="$ROBOT_QC/cloud_deploy"
VENV_PY="$ROBOT_QC/venv/bin/python"
PY3="$(command -v python3 || true)"
ANALYZER="$ROBOT_QC/analyzer.py"
PORT=8090
UID_GVFS=$(id - u)   # 当前 gvfs 挂载 uid（旧环境 1001/1017 已废弃，动态获取）

# ---- 可覆盖参数 ----
BATCH="${BATCH:-20260724_AF2A-11}"
DO_EXTRACT="${DO_EXTRACT:-0}"
DO_VIDEO="${DO_VIDEO:-1}"
APPLY_FIX="${APPLY_FIX:-1}"
COLLECTOR="${COLLECTOR:-lijingjun}"
TASK_TYPE="${TASK_TYPE:-move_box}"
FIX_LABELS="${FIX_LABELS:-1}"
RESTORE_LABELS="${RESTORE_LABELS:-1}"
EXPORT_BASE="${EXPORT_BASE:-}"

GVFS="/run/user/$UID_GVFS/gvfs/smb-share:server=data.local,share=data"
ORIGIN="$GVFS/embodiment_data/origin"
SMB_RAW="$GVFS/embodiment_data/quality_check/raw"
STAGING="$ROBOT_QC/.import_staging"
STAMP="$(date +%Y%m%d_%H%M%S)"
LOG="/tmp/robot_qc_import_$STAMP.log"

step(){ echo; echo "===== [$1] $2 ====="; }
fail(){ echo "[FAIL] $1" >&2; exit 1; }

[ "${1:-}" = "help" ] && { sed -n '2,30p' "$0"; exit 0; }

# ---------- 0. 前置检查 ----------
step 0 "前置检查"
[ -d "$DEPLOY" ]    || fail "部署目录不存在: $DEPLOY"
[ -x "$VENV_PY" ]   || fail "venv 不存在: $VENV_PY"
[ -n "$PY3" ]       || fail "服务器无 python3"
[ -f "$ANALYZER" ]  || fail "analyzer.py 不存在: $ANALYZER"
[ -d "$GVFS" ]      || fail "gvfs 挂载不存在: $GVFS（请先在桌面环境打开共享盘挂载）"
[ -d "$ORIGIN" ]    || fail "origin 不存在: $ORIGIN"
echo "[OK] 环境检查通过 (BATCH=$BATCH DO_EXTRACT=$DO_EXTRACT DO_VIDEO=$DO_VIDEO)"

# ---------- 0.5 质检结果导出目录（EXPORT_BASE 非空才写 .export.env）----------
if [ -n "$EXPORT_BASE" ]; then
  echo "EXPORT_BASE=$EXPORT_BASE" > "$DEPLOY/.export.env"
  echo "[OK] 已写入 $DEPLOY/.export.env (EXPORT_BASE=$EXPORT_BASE)"
fi

# ---------- 1. 可选：应用 0728 代码修复 ----------
if [ "$APPLY_FIX" = "1" ]; then
  SRC="$DEPLOY/server_update_0729"
  step 1 "应用 0728 代码修复"
  if [ -d "$SRC" ]; then
    cp "$SRC/mqtt_common.py" "$SRC/import_offline.py" "$SRC/dashboard.html" \
       "$SRC/import_batch.py" "$SRC/backup_robot_qc.sh" "$DEPLOY/" || fail "复制失败"
    # 用 -F 固定串校验（避免 $$ 展开坑）
    grep -qF "_load_joints_from_imports" "$DEPLOY/mqtt_common.py" || fail "mqtt_common.py 非新版"
    grep -qF '"_source": "offline"'    "$DEPLOY/import_offline.py" || fail "import_offline.py 非新版"
    grep -qF "sys.argv[2].strip()"     "$DEPLOY/import_batch.py"   || fail "import_batch.py 非新版"
    $VENV_PY -m py_compile "$DEPLOY/mqtt_common.py" "$DEPLOY/import_offline.py" "$DEPLOY/import_batch.py" \
      || fail "语法校验失败"
    echo "[OK] 5 文件已覆盖并校验"
  else
    echo "[SKIP] $SRC 不存在，跳过代码修复（假设已是最新）"
  fi
fi

# ---------- 2. 可选：重跑 analyzer 提取 ----------
if [ "$DO_EXTRACT" = "1" ]; then
  step 2 "重跑 analyzer（DO_VIDEO=$DO_VIDEO）"
  # 视频开关：还原/跳过 export_videos 调用（line 212）
  if [ "$DO_VIDEO" = "1" ]; then
    grep -qF "pass  # video export skipped" "$ANALYZER" \
      && sed -i 's|^    pass  # video export skipped|    export_videos(h5f, episode_dir, align_len, image_size)|' "$ANALYZER" \
      && echo "[OK] 已还原 export_videos 调用（启用视频合成）"
  else
    grep -qF "export_videos(h5f, episode_dir, align_len, image_size)" "$ANALYZER" \
      && sed -i 's|^    export_videos(h5f, episode_dir, align_len, image_size).*|    pass  # video export skipped|' "$ANALYZER" \
      && echo "[OK] 已跳过 export_videos（仅关节，提速）"
  fi
  # 构造只含目标批次的 staging 父目录（analyzer 要求 batch 父目录 + 每 batch 含 hdf5/）
  rm -rf "$STAGING"; mkdir -p "$STAGING"
  ln -sfn "$ORIGIN/$BATCH" "$STAGING/$BATCH" || fail "软链批次失败"
  # 清空旧 data_1 产物（本批次固定映射到 data_1），避免混入历史
  rm -rf "$SMB_RAW/data_1"
  echo "[..] analyzer 提取中（合成视频时较久，日志: $LOG.analyzer）"
  $PY3 "$ANALYZER" --input "$STAGING" -o "$SMB_RAW" --image_size 640x480 > "$LOG.analyzer" 2>&1 \
    || { echo "[FAIL] analyzer 失败，尾部日志："; tail -20 "$LOG.analyzer"; exit 1; }
  echo "[OK] analyzer 提取完成"
  grep -E "Total valid episodes|Skipped" "$LOG.analyzer" | tail -3
fi

# ---------- 3. 备份 ----------
step 3 "全量备份"
bash "$DEPLOY/backup_robot_qc.sh" || echo "[WARN] 备份失败，继续"

# ---------- 4. 停服 + 清旧导入态 ----------
step 4 "停服并清旧导入态"
bash "$DEPLOY/stop_robot_qc.sh"; sleep 1
$VENV_PY - "$DEPLOY" <<'PY'
import json, os, shutil, sys
from datetime import datetime
deploy = sys.argv[1]
sf = os.path.join(deploy, "state.json")
if not os.path.exists(sf):
    print("[OK] 无 state.json，跳过"); raise SystemExit
st = json.load(open(sf, encoding="utf-8"))
# --- 备份人工标签，防重导丢失（仅记录非空 label）---
backup = []
for cid, c in st.get("collections", {}).items():
    for e in c.get("episodes", []):
        if e.get("label"):
            backup.append({"collection_id": cid, "episode_id": e.get("episode_id"),
                           "label": e.get("label"), "note": e.get("note", "")})
if backup:
    bp = os.path.join(deploy, "labels_backup_%s.json" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    json.dump(backup, open(bp, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"[OK] 已备份 {len(backup)} 条人工标签 -> {os.path.basename(bp)}")
removed = []
for cid, c in list(st.get("collections", {}).items()):
    eps = c.get("episodes", [])
    if eps and all(e.get("_imported") for e in eps):
        removed.append(cid); del st["collections"][cid]
json.dump(st, open(sf, "w", encoding="utf-8"), ensure_ascii=False)
for cid in removed:
    shutil.rmtree(os.path.join(deploy, "imports", cid), ignore_errors=True)
print(f"[OK] 清除导入态 collection {len(removed)} 个（实时数据未动）")
PY

# ---------- 5. 启服（健壮端口等待，最长 40s）----------
step 5 "启动 listener"
bash "$DEPLOY/start_robot_qc.sh"; sleep 2
up=0
for i in $(seq 1 40); do
  if curl -s --max-time 2 "http://127.0.0.1:$PORT/api/stats" | grep -q server_started; then up=1; break; fi
  sleep 1
done
[ "$up" = "1" ] || fail "服务 40s 内未起来，查看 $ROBOT_QC/logs/listener.log"
echo "[OK] 服务已启动"

# ---------- 5.5 解析任务类型（优先读源批次 task_type.txt；0/1/2 → 英文键）----------
# 老板约定: 0=开关门 1=搬箱子 2=检放瓶子；无有效文件则沿用 TASK_TYPE 默认值
NUM2TYPE=(open_door move_box pick_place_bottle)
TYPE_NUM=""
if [ -f "$ORIGIN/$BATCH/task_type.txt" ]; then
  TYPE_NUM="$(head -n1 "$ORIGIN/$BATCH/task_type.txt" 2>/dev/null | tr -cd '0-9')"
fi
if [[ "$TYPE_NUM" =~ ^[0-2]$ ]]; then
  TASK_TYPE="${NUM2TYPE[$TYPE_NUM]}"
  echo "[OK] 任务类型: task_type.txt=$TYPE_NUM → $TASK_TYPE"
else
  echo "[INFO] 未读到有效 task_type.txt（值='${TYPE_NUM:-空}'），沿用 TASK_TYPE=$TASK_TYPE"
fi

# ---------- 6. 导入（用只含本批次的 staging origin，保证命名正确）----------
step 6 "导入批次 ($BATCH)"
[ -d "$SMB_RAW/data_1" ] || fail "SMB_RAW/data_1 不存在，请先 DO_EXTRACT=1 提取"
ORIGIN_IMPORT="$STAGING/origin_import"
rm -rf "$ORIGIN_IMPORT"; mkdir -p "$ORIGIN_IMPORT"
ln -sfn "$ORIGIN/$BATCH" "$ORIGIN_IMPORT/$BATCH" || fail "软链导入用 origin 失败"
$VENV_PY "$DEPLOY/import_batch.py" "$SMB_RAW" "$ORIGIN_IMPORT" "$COLLECTOR" "$TASK_TYPE" \
  || fail "导入失败"

# ---------- 7. 标签收口（quality_status=待判定 + 任务类型中文 + _imported 标记）----------
if [ "$FIX_LABELS" = "1" ]; then
  step 7 "标签收口"
  bash "$DEPLOY/stop_robot_qc.sh"; sleep 1
  $VENV_PY - "$DEPLOY" "$TASK_TYPE" <<'PY'
import json, os, sys
deploy, task_type = sys.argv[1], sys.argv[2]
sf = os.path.join(deploy, "state.json")
if not os.path.exists(sf):
    print("[SKIP] 无 state.json"); raise SystemExit
ZH = {"open_door":"开关门", "move_box":"搬箱子", "pick_place_bottle":"检放瓶子"}
ct_zh = ZH.get(task_type, task_type)
st = json.load(open(sf, encoding="utf-8"))
cols = st.get("collections", {})
n = 0
for c in cols.values():
    c["quality_status"] = "待判定"
    c["collection_type"] = task_type
    c["collection_type_zh"] = ct_zh
    for ep in c.get("episodes", []):
        ep["_imported"] = True
    n += 1
json.dump(st, open(sf, "w", encoding="utf-8"), ensure_ascii=False)
print(f"[OK] 已修正 {n} 条 collection: quality_status=待判定, type={task_type}({ct_zh}), _imported=True")
PY
  bash "$DEPLOY/start_robot_qc.sh"; sleep 2
  up=0
  for i in $(seq 1 40); do
    if curl -s --max-time 2 "http://127.0.0.1:$PORT/api/stats" | grep -q server_started; then up=1; break; fi
    sleep 1
  done
  [ "$up" = "1" ] || fail "标签收口后服务 40s 内未起来"
  echo "[OK] 标签收口完成，服务已重启"
fi

# ---------- 7.5 恢复人工标签（重导前已备份，回贴后重新触发 outcome/summary.csv 导出）----------
if [ "$RESTORE_LABELS" = "1" ]; then
  BACKUP=$(ls -t "$DEPLOY"/labels_backup_*.json 2>/dev/null | head -1)
  if [ -n "$BACKUP" ]; then
    step 7.5 "恢复人工标签"
    $VENV_PY - "$BACKUP" "$PORT" <<'PY'
import json, sys, urllib.request
backup, port = sys.argv[1], sys.argv[2]
data = json.load(open(backup, encoding="utf-8"))
ok = fail = skip = 0
for it in data:
    cid, eid, label = it["collection_id"], it["episode_id"], it.get("label")
    if not label:
        skip += 1; continue
    body = json.dumps({"collection_id": cid, "episode_id": eid,
                       "label": label, "note": it.get("note", "")}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/episode/meta", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=10); ok += 1
    except Exception as ex:
        print(f"[WARN] 恢复失败 {cid}/{eid}: {ex}"); fail += 1
# 用掉后归档备份，避免下次误用旧标签
import os, shutil
dst = os.path.join(os.path.dirname(backup), "labels_applied_" + os.path.basename(backup)[len("labels_backup_"):])
shutil.move(backup, dst)
print(f"[OK] 人工标签恢复: 成功 {ok}, 失败 {fail}, 跳过空 {skip}（已归档备份）")
PY
  else
    echo "[INFO] 无 labels_backup，跳过标签恢复"
  fi
fi

# ---------- 8. 验证 ----------
step 8 "验证"
VERIFY_TYPE=$(curl -s --max-time 5 "http://127.0.0.1:$PORT/api/stats" | python3 -c "import sys,json;d=json.load(sys.stdin);c=d['collections'][0];print(c['quality_status']+'|'+c['collection_type_zh'])" 2>/dev/null || echo "未知")
echo "验证抽样: quality_status=${VERIFY_TYPE%%|*} | type=${VERIFY_TYPE##*|}"
curl -s --max-time 5 "http://127.0.0.1:$PORT/api/stats" | head -c 400; echo
echo
echo "[完成] 打开 http://192.168.20.62:$PORT 抽查：历史回放满帧、关节折线完整、翻页视频应正常。"
echo "提示：离线导入的 quality_status 默认='待判定'，网页人工打标 pass→可用 / fail→不可用。"
