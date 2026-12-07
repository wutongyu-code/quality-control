#!/usr/bin/env bash
# 修正离线导入的 quality_status(待判定) 与 task_type(开关门/搬箱子/检放瓶子)
# 用途：导入已完成但标签默认值不对时，不重导、直接改 state.json 收口（1-2 分钟）
# 用法：把本文件传到服务器后 bash fix_qc_labels.sh
set -e

BASE=/home/lijingjun/robot_qc/cloud_deploy
TASK="/run/user/$(id - u)/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/raw/data_1/task_type.txt"

# 1. 停 listener（改 state 必须在停服后，防 60s saver 用内存旧值覆盖）
pkill -f mqtt_listener.py || true
sleep 3

# 2. 填 task_type（默认开关门=0；如本批次不是开关门，先改这个值再跑：0=开关门 1=搬箱子 2=检放瓶子）
[ -f "$TASK" ] || echo "0" > "$TASK"

# 3. 改 state.json：质量状态->待判定；任务类型按 task_type.txt 映射；每条 episode 补 _imported 标记
cd "$BASE"
~/robot_qc/venv/bin/python - <<'PY'
import json, os
BASE = "/home/lijingjun/robot_qc/cloud_deploy"
STATE = os.path.join(BASE, "state.json")
TASK = "/run/user/$(id - u)/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/raw/data_1/task_type.txt"
tt = "0"
try:
    tt = open(TASK).read().strip() or "0"
except Exception:
    pass
M = {"0": ("open_door", "开关门"), "1": ("move_box", "搬箱子"), "2": ("pick_place_bottle", "检放瓶子")}
ct, cz = M.get(tt, ("open_door", "开关门"))
d = json.load(open(STATE, encoding="utf-8"))
cols = d.get("collections", [])
for c in cols:
    c["quality_status"] = "待判定"
    c["collection_type"] = ct
    c["collection_type_zh"] = cz
    for e in c.get("episodes", []):
        e["_imported"] = True
json.dump(d, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("已修正 %d 条 collection; task_type=%s -> %s" % (len(cols), tt, cz))
PY

# 4. 重启 listener（会加载改后的 state.json）
nohup ~/robot_qc/venv/bin/python mqtt_listener.py --broker tcp://127.0.0.1:1883 --host 0.0.0.0 --port 8090 > /tmp/listener.log 2>&1 &
sleep 5

# 5. 验证
curl -s "http://127.0.0.1:8090/api/stats" | python3 -c "import sys,json;d=json.load(sys.stdin);c=d['collections'][0];print('quality_status=',c['quality_status'],'| type=',c['collection_type_zh'])"
