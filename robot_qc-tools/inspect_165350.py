import h5py
from pathlib import Path

GVFS = Path("/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data")
base = GVFS / "home_sampled" / "20260916_26AF3B060004_pazhou_2" / "hdf5"
hits = list(base.glob("robot_data_20260916_165350.hdf5"))
print("found:", hits)
if not hits:
    print("文件不存在")
else:
    p = hits[0]
    try:
        with h5py.File(p, "r") as f:
            print("open OK; top keys:", list(f.keys())[:10])
            flag_keys = []

            def _vis(n, o):
                if isinstance(o, h5py.Dataset) and n.split("/")[-1] == "flag":
                    flag_keys.append(n)

            f.visititems(_vis)
            print("flag keys:", flag_keys)
            if flag_keys:
                fk = flag_keys[0]
                print("flag shape:", f[fk].shape, "tail:", int(f[fk][-1]))
            else:
                print("无 flag 数据集")
    except Exception as e:
        print("OPEN FAILED:", type(e).__name__, e)
