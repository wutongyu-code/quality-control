# -*- coding: utf-8 -*-
"""
导出模块自测：不依赖真实 broker / 网页，直接调用 mqtt_common.apply_event
模拟一次完整采集(start→episode→frame×N→end)，验证 EXPORT_BASE 下的
raw/ 与 outcome/ 正确生成；并验证 EXPORT_BASE 为空时不导出。
"""
import os
import sys
import json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 优先用环境变量里的 EXPORT_BASE（便于指向 gvfs 共享盘做端到端验证），否则默认本地 export_selftest
EXPORT_DIR = os.environ.get("EXPORT_BASE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "export_selftest")
os.environ["EXPORT_BASE"] = EXPORT_DIR

import mqtt_common as mc  # noqa: E402

JOINT_KEYS = ["left_j1", "right_j1", "left_j2", "right_j2",
              "left_j3", "right_j3", "chassis_linear_velocity",
              "head_neck", "knee"]


def mk_frames(cid, eid, n):
    out = []
    for i in range(n):
        f = {"collection_id": cid, "episode_id": eid, "t": round(i * 0.02, 3)}
        for k in JOINT_KEYS:
            f[k] = round(10 + i * 0.5, 2)
        out.append(f)
    return out


def run():
    cid = "col_test_001"
    eid = "col_test_001_e001"
    dev = "robot_01"

    assert mc.apply_event(
        {"collection_id": cid, "collector": "tester", "collection_type": "move_box",
         "device_id": dev, "device_name": "Robot Wifi"},
        device_id=dev, event="start")["ok"]
    assert mc.apply_event(
        {"collection_id": cid, "episode_id": eid, "num_frames": 50, "duration_s": 1.0},
        device_id=dev, event="episode")["ok"]
    for f in mk_frames(cid, eid, 50):
        assert mc.apply_event(f, device_id=dev, event="frame")["ok"]

    # end → 触发锁外导出
    assert mc.apply_event({"collection_id": cid}, device_id=dev, event="end")["ok"]

    raw = os.path.join(EXPORT_DIR, "raw", f"{mc._sanitize(eid)}.csv")
    # 实时采集 hz=49 ≥ 45 → auto_label=pass → 导出到 outcome/可用/
    out_json = os.path.join(EXPORT_DIR, "outcome", "可用", f"{mc._sanitize(eid)}.json")
    summary = os.path.join(EXPORT_DIR, "outcome", "可用", "summary.csv")

    assert os.path.exists(raw), "raw CSV 未生成"
    assert os.path.exists(out_json), "outcome JSON 未生成"
    assert os.path.exists(summary), "summary CSV 未生成"

    with open(raw, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    print("[OK] raw:", raw)
    print("     header:", lines[0])
    print("     数据行数:", len(lines) - 1)

    with open(out_json, encoding="utf-8") as fh:
        rec = json.load(fh)
    print("[OK] outcome json: label=%s hz=%s status=%s device=%s" % (
        rec["label"], rec["hz"], rec["status"], rec["device_id"]))

    with open(summary, encoding="utf-8") as fh:
        slines = fh.read().splitlines()
    print("[OK] summary.csv header:", slines[0])
    print("     summary 数据行数:", len(slines) - 1)

    # 验证空 EXPORT_BASE 不导出
    os.environ["EXPORT_BASE"] = ""
    eid2 = "col_test_001_e002"
    assert mc.apply_event(
        {"collection_id": cid, "episode_id": eid2, "num_frames": 50, "duration_s": 1.0},
        device_id=dev, event="episode")["ok"]
    for f in mk_frames(cid, eid2, 50):
        mc.apply_event(f, device_id=dev, event="frame")
    mc.apply_event({"collection_id": cid}, device_id=dev, event="end")
    raw2 = os.path.join(EXPORT_DIR, "raw", f"{mc._sanitize(eid2)}.csv")
    assert not os.path.exists(raw2), "EXPORT_BASE 为空时不应导出"
    print("[OK] EXPORT_BASE 为空时不导出（符合预期，向后兼容）")


if __name__ == "__main__":
    run()
    print("\n全部自测通过 ✅")
