# -*- coding: utf-8 -*-
"""
=============================================================================
import_batch.py — 批量导入 analyzer 提取的 raw 数据包到 robot_qc(经 HTTP API)
=============================================================================
analyzer 把 hdf5 提取到 <extracted_raw>/data_N/episodeM/(6个文件)。
本脚本遍历这些 episode 目录, 逐个通过 **listener 的 HTTP API**
(POST /api/import/offline) 导入, 使数据进入【正在运行的 listener 进程】的
STATE —— 网页立即可见, 且 listener 会自动生成 H.264 合成视频(回放可播)。

注意: 必须经 HTTP API 导入, 不能直接 import import_offline_package ——
后者只写入本脚本自己进程的内存, 与 listener 进程的 STATE 不共享,
网页上看不到。所以跑本脚本前请确保 listener 已启动(bash start_robot_qc.sh)。

设备名恢复: analyzer 把批次目录重命名为 data_N(丢失原批次名)。若提供
origin 根目录, 按 analyzer 的 sorted 顺序把 data_N 映射回批次目录名,
从批次名(如 20260721_AF2A-11)提取 device_id(AF2A-11)。

用法:
    python import_batch.py <extracted_raw> [origin_root] [collector] [collection_type] [base_url]

    extracted_raw   analyzer 的输出根目录(含 data_1/data_2/...)
    origin_root     可选, 批次目录所在根(含 20260721_AF2A-11/...), 用于恢复设备名
    collector       可选, 采集员, 默认 batch
    collection_type 可选, 任务类型英文键(move_box/open_door/pick_place_bottle), 默认 unknown
    base_url        可选, listener 地址, 默认 http://127.0.0.1:8090

示例(服务器):
    cd ~/robot_qc/cloud_deploy && bash start_robot_qc.sh   # 先确保 listener 在跑
    ~/robot_qc/venv/bin/python import_batch.py ~/robot_qc/extracted_raw \
        "/run/user/$(id - u)/gvfs/smb-share:server=data.local,share=data/embodiment_data/origin" \
        lijingjun move_box

已导入过的回合(collection_id 已存在)API 会返回错误, 本脚本计为跳过, 可安全重复执行(幂等)。
=============================================================================
"""

import json
import sys
import urllib.request
from pathlib import Path


def device_from_batch(batch_name: str) -> str:
    """从批次目录名提取设备名: 20260721_AF2A-11 -> AF2A-11; 无下划线则原样返回。"""
    parts = batch_name.split("_", 1)
    return parts[1] if len(parts) > 1 else batch_name


def _sort_key_data(p: Path):
    try:
        return int(p.name.split("_")[1])
    except Exception:
        return 0


def _sort_key_ep(p: Path):
    try:
        return int(p.name.replace("episode", ""))
    except Exception:
        return 0


def import_via_api(base_url: str, ep_dir: Path, device: str, collector: str,
                   collection_type: str, cid: str, eid: str) -> dict:
    body = json.dumps({
        "base_path": str(ep_dir),
        "device_id": device,
        "collector": collector,
        "collection_type": collection_type,
        "device_name": device,
        "collection_id": cid,
        "episode_id": eid,
    }).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/import/offline", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    extracted_root = Path(sys.argv[1])
    origin_root = Path(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].strip() else None
    collector = sys.argv[3] if len(sys.argv) > 3 else "batch"
    collection_type = sys.argv[4] if len(sys.argv) > 4 else "unknown"
    base_url = sys.argv[5] if len(sys.argv) > 5 else "http://127.0.0.1:8090"

    if not extracted_root.exists():
        print(f"[ERR] extracted_raw 不存在: {extracted_root}")
        return 1

    # 确认 listener 在线
    try:
        urllib.request.urlopen(base_url.rstrip("/") + "/api/stats", timeout=5)
    except Exception:
        print(f"[ERR] 连不上 listener ({base_url})。请先 bash start_robot_qc.sh 启动。")
        return 1

    # data_N -> 批次名 映射(按 analyzer 处理的 sorted 顺序)
    batch_names = []
    if origin_root and origin_root.exists():
        batch_names = sorted([d.name for d in origin_root.iterdir() if d.is_dir()])

    ok = skip = fail = 0
    data_dirs = sorted(extracted_root.glob("data_*"), key=_sort_key_data)
    if not data_dirs:
        print(f"[ERR] {extracted_root} 下没有 data_* 目录")
        return 1

    for data_dir in data_dirs:
        batch_idx = _sort_key_data(data_dir)
        batch_name = batch_names[batch_idx - 1] if 0 < batch_idx <= len(batch_names) else data_dir.name
        device = device_from_batch(batch_name)
        for ep_dir in sorted(data_dir.glob("episode*"), key=_sort_key_ep):
            cid = f"{device}_{data_dir.name}_{ep_dir.name}"
            eid = f"{cid}_e001"
            res = import_via_api(base_url, ep_dir, device, collector,
                                 collection_type, cid, eid)
            if res.get("ok"):
                ok += 1
                print(f"[OK] {batch_name}/{ep_dir.name} -> {cid} "
                      f"({res.get('num_frames')}帧 {res.get('hz')}Hz)")
            elif "已存在" in str(res.get("error", "")):
                skip += 1
                print(f"[SKIP] {cid} 已存在")
            else:
                fail += 1
                print(f"[FAIL] {batch_name}/{ep_dir.name}: {res.get('error')}")

    print(f"\nDone: 成功={ok} 跳过(已存在)={skip} 失败={fail}")
    print(f"数据已进 listener, 网页刷新可见: {base_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
