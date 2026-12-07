# -*- coding: utf-8 -*-
"""
apply_backend_0730.py —— robot_qc 后台打标异步化 + CSV 列名改造一键补丁

用法（在服务器上执行）:
    python3 apply_backend_0730.py ~/robot_qc/cloud_deploy/mqtt_common.py

说明:
    1. 自动备份原文件为 mqtt_common.py.bak.<时间戳>
    2. 做 4 处精确替换（均带唯一性断言，不匹配会 FAIL 不修改）
    3. 语法检查 py_compile
    4. 成功后重启 listener 即可
"""
import sys, os, shutil, py_compile, time, re

TARGET = sys.argv[1] if len(sys.argv) > 1 else "mqtt_common.py"

def replace_once(text, old, new, name):
    if old not in text:
        print("FAIL: 未找到代码段 [" + name + "] —— 可能服务器文件已改过或行号不符")
        sys.exit(1)
    if text.count(old) != 1:
        print("FAIL: 代码段 [" + name + "] 出现 " + str(text.count(old)) + " 次（预期 1 次）")
        sys.exit(1)
    return text.replace(old, new)

with open(TARGET, "r", encoding="utf-8") as f:
    src = f.read()

# 备份
bak = TARGET + ".bak." + time.strftime("%Y%m%d_%H%M%S")
shutil.copy2(TARGET, bak)
print("已备份 -> " + bak)

# ── 1) import queue ──
src = replace_once(src,
    "import threading\n",
    "import threading\nimport queue\n",
    "import queue")

# ── 2) 后台导出队列 + worker 线程（放在 LOCK 与 STATE 之间）──
src = replace_once(src,
    'LOCK = threading.Lock()\nSTATE = {\n',
    'LOCK = threading.Lock()\n\n'
    '# ── 后台导出队列：打标提交不阻塞 API ──\n'
    '_EXPORT_QUEUE = queue.Queue()\n'
    '\n'
    'def _export_worker():\n'
    '    """后台单线程顺序执行归档/导出，避免阻塞 API。"""\n'
    '    while True:\n'
    '        item = _EXPORT_QUEUE.get()\n'
    '        if item is None:\n'
    '            break\n'
    '        col, ep, label = item\n'
    '        try:\n'
    '            _archive_label(col, ep, label)\n'
    '            _export_episode(col, ep)\n'
    '        except Exception as e:\n'
    '            logging.warning("后台导出任务失败: %s", e)\n'
    '        finally:\n'
    '            _EXPORT_QUEUE.task_done()\n'
    '\n'
    '_EXPORT_THREAD = threading.Thread(target=_export_worker, name="export-worker", daemon=True)\n'
    '_EXPORT_THREAD.start()\n\n'
    'STATE = {\n',
    "后台队列+worker")

# ── 3) set_episode_meta 改成异步提交 ──
# 用正则吸收行尾可能的注释差异（服务器版本注释可能不同）
new3 = '    _EXPORT_QUEUE.put((col, ep, arch_label))\n    return {"ok": True}\n'
pat3 = r'    _archive_label\(col, ep, arch_label\).*?\n    _export_episode\(col, ep\).*?\n    return \{"ok": True\}\n'
if re.search(pat3, src) is None:
    print("FAIL: 未找到代码段 [set_episode_meta 异步化]")
    sys.exit(1)
src = re.sub(pat3, new3, src, count=1)
print("OK: [set_episode_meta 异步化]")

# ── 4) summary.csv 列名改造（合格→详细任务描述 / 不合格→问题描述）──
src = replace_once(src,
    '        sfields = ["exported_at", "episode_id", "collection_id", "device_id",\n'
    '                   "device_name", "collector", "collection_type_zh", "label",\n'
    '                   "status", "hz", "duration_s", "num_frames", "note"]\n'
    '        row = [_csv_field(x) for x in [\n'
    '            now_iso(), ep_id, col.get("collection_id"), col.get("device_id"),\n'
    '            col.get("device_name"), col.get("collector"),\n'
    '            col.get("collection_type_zh"), ep.get("label", ""),\n'
    '            episode_status(ep), ep.get("hz"), ep.get("duration_s"),\n'
    '            ep.get("num_frames"), ep.get("note", ""),\n'
    '        ]]\n',
    '        label = ep.get("label", "")\n'
    '        note = ep.get("note", "")\n'
    '        标注结果 = "合格" if label == "pass" else "不合格" if label == "fail" else ""\n'
    '        详细任务描述 = note if label == "pass" else ""\n'
    '        问题描述 = note if label == "fail" else ""\n'
    '\n'
    '        sfields = ["exported_at", "episode_id", "collection_id", "device_id",\n'
    '                   "device_name", "collector", "collection_type_zh", "标注结果",\n'
    '                   "status", "hz", "duration_s", "num_frames",\n'
    '                   "详细任务描述", "问题描述"]\n'
    '        row = [_csv_field(x) for x in [\n'
    '            now_iso(), ep_id, col.get("collection_id"), col.get("device_id"),\n'
    '            col.get("device_name"), col.get("collector"),\n'
    '            col.get("collection_type_zh"), 标注结果,\n'
    '            episode_status(ep), ep.get("hz"), ep.get("duration_s"),\n'
    '            ep.get("num_frames"), 详细任务描述, 问题描述,\n'
    '        ]]\n',
    "summary.csv 列名改造")

with open(TARGET, "w", encoding="utf-8") as f:
    f.write(src)

try:
    py_compile.compile(TARGET, doraise=True)
    print("CHANGED ALL-OK: 4 处补丁已应用，语法检查通过")
except py_compile.PyCompileError as e:
    print("FAIL: 语法错误 - " + str(e))
    print("已恢复原文件: " + bak)
    shutil.copy2(bak, TARGET)
    sys.exit(1)
