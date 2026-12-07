#!/usr/bin/env python3
"""trim 完成后补跑 mp4 / 关节重建（读取已裁好的 hdf5，重建 episode 视频）。

设计要点：
- 从 NAS(gvfs) 用 `gio copy` 把【已裁好】的 hdf5 拉到本地临时目录。
  gio 走 GIO 后端、绕过 kernel FUSE 读缓存，保证拉到的是最新(已裁)内容，
  不会踩到「刚覆盖的源在 FUSE 读缓存里是陈旧页」这个坑。
- 再 build_one(root_path=本地目录) 重建 mp4 到 EPISODES_ROOT。
  build_one 只【读】本地镜像、【写】EPISODES_ROOT，绝不回写源 hdf5 → 零覆盖风险。
- 源根自动探测：先 home_sampled，再 origin（pickup_goods 实测在 home_sampled）。

用法（服务器 cwd 任意，脚本自行把 backend/ 加入 sys.path）：
    python3 rebuild_mp4_after_trim.py
可选环境变量：
    DOC=20261009_AF3A-5_pickup_goods
    EPS=robot_data_20261009_104834,robot_data_20261009_110616,robot_data_20261009_110658
"""
import os
import sys
import subprocess
import tempfile
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 与 trim_hdf5_by_keyframes.py 同法：把 multi_user_qc 应用根加入 sys.path。
# 服务器上 config.py / build_episodes.py 平铺在 multi_user_qc/ 下（非 backend/ 子目录），
# 故指向应用根而非 backend/，否则 import config 会 ModuleNotFoundError。
MUQC = HERE / "multi_user_qc" if (HERE / "multi_user_qc").is_dir() else (HERE.parent / "multi_user_qc")
sys.path.insert(0, str(MUQC))

import config                      # noqa: E402
import build_episodes             # noqa: E402

DOC = os.environ.get("DOC", "20261009_AF3A-5_pickup_goods")

# Keyframes 路径（与 trim 脚本同法），用于按 DOC 自动发现该 doc 下所有 ep，
# 免去手敲 ep 编号（避免猜日期前缀）。
RUN_USER = os.environ.get("RUN_USER_DIR", f"/run/user/{os.getuid()}")
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
KF = GVFS / "quality_check" / "Keyframes"


def _list_doc_keyframes(doc):
    """从 KF/<doc>/*.json 列出 ep（与 trim 脚本同法）。"""
    out = []
    if not KF.exists():
        return out
    for p in sorted(KF.glob(f"{doc}/*.json")):
        out.append(p.stem)
    return out


# EPS：显式 env 优先；否则从该 doc 的 Keyframes 自动发现全部 ep
_env_eps = os.environ.get("EPS")
if _env_eps:
    EPS = [e.strip() for e in _env_eps.split(",") if e.strip()]
else:
    EPS = _list_doc_keyframes(DOC)
LOCAL_ROOT = Path(tempfile.gettempdir()) / "trim_rebuild"


def find_src_root(rel: str):
    """探测哪个源根下存在该 hdf5（home_sampled 优先，回退 origin）。"""
    for root in (config.SMB_SAMPLED, config.SMB_ORIGIN):
        if (root / rel).exists():
            return root
    return None


def gio_copy(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["gio", "copy", str(src), str(dst)],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        raise RuntimeError(f"gio copy 失败(rc={r.returncode}): {r.stderr.strip()}")


def main():
    print(f"[cfg] DOC={DOC}")
    print(f"[cfg] SMB_SAMPLED={config.SMB_SAMPLED}")
    print(f"[cfg] SMB_ORIGIN ={config.SMB_ORIGIN}")
    print(f"[cfg] EPISODES_ROOT={build_episodes.EPISODES_ROOT}")
    if not EPS:
        print(f"[ERR] 未设 EPS 且 Keyframes/{DOC} 下未发现任何 .json；"
              f"请检查 DOC 是否正确，或手动设 EPS=ep1,ep2", file=sys.stderr)
        return
    LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
    ok = skip = fail = 0
    for ep in EPS:
        ep = ep.strip()
        if not ep:
            continue
        rel = f"{DOC}/hdf5/{ep}.hdf5"
        print(f"\n=== {ep} ===")
        src_root = find_src_root(rel)
        if src_root is None:
            print(f"  [SKIP] 两个源根都找不到 {rel}")
            skip += 1
            continue
        print(f"  源根={src_root}")
        nas = src_root / rel
        local = LOCAL_ROOT / rel
        # 1) 拉取（gio 绕过 FUSE 缓存，保证新鲜）
        try:
            gio_copy(nas, local)
        except RuntimeError as e:
            print(f"  [ERR] 拉取失败: {e}")
            fail += 1
            continue
        print(f"  本地镜像大小={local.stat().st_size}")
        # 2) 重建 mp4（从本地读，force 覆盖旧 mp4）
        r = build_episodes.build_one(rel, force=True, root_path=LOCAL_ROOT)
        print(f"  build_one 返回={r}")
        # 3) 解码成功则清陈旧 no_recording.txt（旧 run 可能写过）
        ep_dir = build_episodes.EPISODES_ROOT / DOC / "hdf5" / ep
        nrf = ep_dir / "no_recording.txt"
        if r == "ok" and nrf.exists():
            nrf.unlink()
            print(f"  已清陈旧 no_recording.txt")
        if r == "ok":
            ok += 1
        else:
            fail += 1
    shutil.rmtree(LOCAL_ROOT, ignore_errors=True)
    print(f"\n[汇总] 成功={ok} 跳过={skip} 失败={fail}")


if __name__ == "__main__":
    main()
