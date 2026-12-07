#!/usr/bin/env bash
set -uo pipefail
APP_DIR="$HOME/robot_qc"; DEPLOY_DIR="$APP_DIR/cloud_deploy"; LOG_DIR="$APP_DIR/logs"; PID_FILE="$APP_DIR/run/robot_qc_listener.pid"
mkdir -p "$LOG_DIR" "$APP_DIR/run"
echo "[$(date '+%F %T')] 每周清空开始（每周六 00:00）"
[ -f "$DEPLOY_DIR/backup_robot_qc.sh" ] && { bash "$DEPLOY_DIR/backup_robot_qc.sh" >> "$LOG_DIR/weekly_clear.log" 2>&1 && echo "[OK] 周清空前已备份" >> "$LOG_DIR/weekly_clear.log" || echo "[WARN] 周清空前备份失败" >> "$LOG_DIR/weekly_clear.log"; }
stop_listener() {
  [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null && kill "$(cat "$PID_FILE")" 2>/dev/null || true
  for _ in $(seq 1 20); do pgrep -f "mqtt_listener.py" >/dev/null || break; sleep 1; done
  pkill -f "mqtt_listener.py" 2>/dev/null || true
  for _ in $(seq 1 10); do pgrep -f "mqtt_listener.py" >/dev/null || break; sleep 1; done
}
stop_listener
python3 - "$DEPLOY_DIR/state.json" <<'PY'
import json, sys, datetime
p = sys.argv[1]
try: d = json.load(open(p, encoding="utf-8"))
except Exception: d = {}
d["collections"] = {}; d["machines"] = {}; d["day"] = datetime.date.today().isoformat()
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("[OK] state.json 已清空 collections/machines, day=", d["day"])
PY
rm -f "$DEPLOY_DIR/pass.h5" "$DEPLOY_DIR/fail.h5"; rm -rf "$DEPLOY_DIR/imports"; mkdir -p "$DEPLOY_DIR/imports"
echo "[OK] 已清空 pass.h5 / fail.h5 / imports/"
# 3.5) 清空本地 raw_export 中按日期分级的新导出(原料可从 imports 重建); 保留 legacy 历史
find "$APP_DIR/raw_export" -mindepth 1 -maxdepth 1 -type d ! -name legacy -exec rm -rf {} +
mkdir -p "$APP_DIR/raw_export"
echo "[OK] 已清空 raw_export(保留 legacy)"
nohup bash "$DEPLOY_DIR/start_robot_qc.sh" > /tmp/start_qc_$(date +%s).log 2>&1 &
echo "[$(date '+%F %T')] 每周清空完成，listener 已重启"
