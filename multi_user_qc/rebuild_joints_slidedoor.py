"""rebuild JointStatus.txt 给 slidedoor 全部 ep（joint_only=True, force=True）。

问题背景：slidedoor 裁剪后 HDF5 帧数已缩到裁后值，但 JointStatus.txt 停在裁前帧数，
导致仪表盘 joint 曲线比视频长一截。本脚本从【当前已裁 HDF5】重新抽取 joint 数据写回
JointStatus.txt，对齐裁后真帧数。不碰视频、不重裁。

兼容 episodes.json 两种结构：
  - dict（slidedoor 实测）：{"_source","doc_id","episodes":{episode_id: meta}}
  - list（旧格式）：[{"episode_id":..., ...}, ...]

用法（服务器，cwd 必须在 multi_user_qc/，保证 import build_episodes 可行）:
    cd ~/robot_qc/multi_user_qc
    python3 rebuild_joints_slidedoor.py
依赖：cwd 在 multi_user_qc/（build_episodes.py / config.py 可 import）。
"""
import sys, json
try:
    import build_episodes
    import config
except Exception as e:
    print("IMPORT FAIL:", type(e).__name__, e)
    sys.exit(1)
from pathlib import Path
import numpy as np

DOC = "20260905_26AF3B060004_pazhou_slidedoor"
EP_JSON = Path("/home/lijingjun/robot_qc/documents/%s/episodes.json" % DOC)

EP = build_episodes.EPISODES_ROOT
print("EPISODES_ROOT =", EP)

# 源根探测：遍历 config.DOC_SOURCE_ROOTS，找出真正含本 doc 源 HDF5 的根（只测一次目录存在）
doc_root = None
for name, root in config.DOC_SOURCE_ROOTS:
    if (root / DOC / "hdf5").exists():
        doc_root = root
        print("doc source root = [%s] %s" % (name, root))
        break
if doc_root is None:
    print("NO SOURCE ROOT for doc %s (checked %d roots)" % (DOC, len(config.DOC_SOURCE_ROOTS)))
    sys.exit(1)

# episodes.json 结构兼容：dict / list 都展开成 (epid, meta)
d = json.loads(EP_JSON.read_text())
eps = d.get("episodes", d)
print("episodes type =", type(eps).__name__, "| count =", len(eps))
if isinstance(eps, dict):
    items = list(eps.items())                       # (epid, meta)
elif isinstance(eps, list):
    items = [(e["episode_id"], e) for e in eps]
else:
    print("UNKNOWN episodes structure"); sys.exit(1)

ok = bad = 0
zero_eps = []
for epid, e in items:
    rel = "%s/hdf5/%s.hdf5" % (DOC, epid)
    full = doc_root / rel
    if not full.exists():
        bad += 1
        print("MISSING SRC", epid)
        continue
    try:
        r = build_episodes.build_one(rel, force=True, joint_only=True, root_path=doc_root)
    except Exception as ex:
        bad += 1
        print("ERR", epid, type(ex).__name__, ex)
        continue
    if r != "ok":
        bad += 1
        print("NOT-OK", epid, r)
        continue
    # 诊断：读完 JointStatus 看 maxabs 与行数，立即暴露是否仍全 0 或行数不符
    js = EP / DOC / "hdf5" / epid / "JointStatus.txt"
    try:
        arr = np.loadtxt(str(js))
        mx = float(np.abs(arr).max()) if arr.size else 0.0
        nrows = arr.shape[0] if arr.ndim == 2 else (arr.size if arr.size else 0)
    except Exception as ex:
        mx = -1.0
        nrows = -1
    ok += 1
    if mx == 0.0:
        zero_eps.append(epid)
        print("ZERO   ", epid, "maxabs=0 rows=%d" % nrows)
    else:
        print("NONZERO", epid, "maxabs=%.3f rows=%d" % (mx, nrows))

print("done ok=%d bad=%d zero=%d" % (ok, bad, len(zero_eps)))
if zero_eps:
    print("STILL-ZERO:", zero_eps)
