"""rebuild JointStatus.txt 给 pazhou_1 全部 ep（joint_only=True, force=True）。

问题背景：产物目录 JointStatus.txt 是裁剪前旧 HDF5 那次生成就写成全 0 的残留，
平台折线图读它 → 关节曲线全平。修好 build_episodes.py 后跑本脚本即可统一刷成真值。

用法（服务器，cwd 必须在 multi_user_qc/，保证 import build_episodes 可行）:
    cd ~/robot_qc/multi_user_qc
    python3 rebuild_joints_pazhou1.py
依赖：cwd 在 multi_user_qc/（build_episodes.py / config.py 可 import）。
"""
import sys, json
try:
    import build_episodes
except Exception as e:
    print("IMPORT FAIL:", type(e).__name__, e)
    sys.exit(1)
from pathlib import Path
import numpy as np

DOC = "20260916_26AF3B060004_pazhou_1"

# root_path 从「用户 stat 验证存在」的源文件反推，不依赖 episodes.json schema 假设
confirmed_src = (
    "/run/user/1017/gvfs/smb-share:server=data.local,share=data"
    "/embodiment_data/home_sampled/%s/hdf5/robot_data_20260916_172420.hdf5" % DOC
)
root_path = Path(confirmed_src.replace("/%s/hdf5/robot_data_20260916_172420.hdf5" % DOC, ""))
print("root_path =", root_path)

EP = build_episodes.EPISODES_ROOT
print("EPISODES_ROOT =", EP)

ep_json = Path("/home/lijingjun/robot_qc/documents/%s/episodes.json" % DOC)
d = json.loads(ep_json.read_text())
eps = d["episodes"]
print("ep count =", len(eps))

ok = bad = 0
zero_eps = []
for e in eps:
    epid = e["episode_id"]
    rel = "%s/hdf5/%s.hdf5" % (DOC, epid)
    full = root_path / rel
    if not full.exists():
        bad += 1
        print("MISSING SRC", epid)
        continue
    try:
        r = build_episodes.build_one(rel, force=True, joint_only=True, root_path=root_path)
    except Exception as ex:
        bad += 1
        print("ERR", epid, type(ex).__name__, ex)
        continue
    if r != "ok":
        bad += 1
        print("NOT-OK", epid, r)
        continue
    # 诊断：读完 JointStatus 看 maxabs，立即暴露是否仍全 0
    js = EP / DOC / "hdf5" / epid / "JointStatus.txt"
    try:
        arr = np.loadtxt(str(js))
        mx = float(np.abs(arr).max()) if arr.size else 0.0
    except Exception as ex:
        mx = -1.0
    ok += 1
    if mx == 0.0:
        zero_eps.append(epid)
        print("ZERO   ", epid, "maxabs=0")
    else:
        print("NONZERO", epid, "maxabs=%.3f" % mx)

print("done ok=%d bad=%d zero=%d" % (ok, bad, len(zero_eps)))
if zero_eps:
    print("STILL-ZERO:", zero_eps)
