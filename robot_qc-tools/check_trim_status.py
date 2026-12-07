#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_trim_status.py —— 比对当前 HDF5 相机帧数 vs 新 valid_segment 长度，
判断 HDF5 是否已被裁到新有效段（只读，不写盘）。

背景：trim_hdf5_by_keyframes.py 有 .bak 安全闸，已裁 ep 直接 [skip]、看不到 frac；
而「重新处理」可能已把源 HDF5 重裁成新 valid_segment，也可能仍是旧裁。
本脚本逐 ep 读 HDF5 的 camera 帧数(n_cam，仅读 HDF5 头，不读像素) 与 Keyframes 的
新 valid_segment 长度，直接比对：
  · n_cam ≈ 新 valid_segment 长度（±TOL）→ 已裁到新有效段（无需重裁）
  · n_cam > 新 valid_segment 长度（超出容差）→ HDF5 仍含有效段外帧 → 需重裁
  · n_cam < 新 valid_segment 长度（超出容差）→ HDF5 比新有效段还短 → 需核对（可能旧裁到更小范围）

用法（服务器，cwd=robot_qc-tools）：
  python3 check_trim_status.py --doc <doc>
  python3 check_trim_status.py --doc <doc> --ep <ep>
  python3 check_trim_status.py --doc <doc> --sample 15   # 只抽查前 15 个 ep 加速
退出码：0 = 全部已裁到新有效段；1 = 有 ep 未裁到（需重裁）。
"""
import argparse
import json
import os
import sys
from pathlib import Path

import qc_paths
qc_paths.ensure_qc_on_path()
import config  # noqa: E402
import h5py

RUN_USER = os.environ.get("RUN_USER_DIR", "/run/user/%d" % os.getuid())
GVFS = Path("%s/gvfs/smb-share:server=data.local,share=data/embodiment_data" % RUN_USER)
KF = Path(config.SMB_QUALITY_CHECK) / "Keyframes"
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]
TOL = 3  # 帧数容差（flag 末帧/边界处理允许少量偏差）


def merge_intervals(segs):
    out = []
    for s in sorted((int(x["start"]), int(x["end"])) for x in segs):
        if out and s[0] <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], s[1]))
        else:
            out.append(s)
    return out


def new_keep(kf):
    """新 valid_segment 的保留帧数（多段求和）。"""
    vs = kf.get("valid_segment")
    if not isinstance(vs, list) or not vs:  # 旧格式回退
        vs = list(kf.get("label") or [])
        if kf.get("start") is not None and kf.get("end") is not None:
            vs.append({"start": kf["start"], "end": kf["end"]})
    merged = merge_intervals(vs)
    return sum((b - a + 1) for a, b in merged)


def find_hdf5(ep, doc):
    for r in SOURCE_ROOTS:
        p = GVFS / r / doc / "hdf5" / ("%s.hdf5" % ep)
        if p.is_file():
            return p
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--ep", help="只看单个 episode_id")
    ap.add_argument("--sample", type=int, default=0, help="只抽查前 N 个 ep（加速）")
    a = ap.parse_args()

    kf_dir = KF / a.doc
    if not kf_dir.is_dir():
        print("[FAIL] Keyframes 目录不存在"); sys.exit(1)
    files = sorted(f for f in kf_dir.iterdir() if f.name.endswith(".json"))
    if a.ep:
        files = [f for f in files if f.stem == a.ep]

    n_ok = n_need = n_short = n_err = 0
    checked = 0
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception as ex:
            print("    [跳过] %s 解析失败: %s" % (f.stem, ex)); n_err += 1; continue
        ep = d.get("episode_id") or f.stem
        keep = new_keep(d)
        h5 = find_hdf5(ep, a.doc)
        if not h5:
            print("    [warn] %s 未找到源 HDF5" % ep); n_err += 1; continue
        try:
            with h5py.File(h5, "r") as fh:
                n_cam = fh["camera/timestamp_ns"].shape[0]  # 仅读头，不读像素
        except Exception as ex:
            print("    [warn] %s 读 HDF5 失败: %s" % (ep, ex)); n_err += 1; continue
        diff = n_cam - keep
        if abs(diff) <= TOL:
            n_ok += 1
        elif diff > TOL:
            n_need += 1
            print("    [需重裁] %s: HDF5帧=%d  新有效段帧=%d  多出%d帧(有效段外)"
                  % (ep, n_cam, keep, diff))
        else:
            n_short += 1
            print("    [偏短] %s: HDF5帧=%d < 新有效段帧=%d (少%d帧，旧裁到更小范围?)"
                  % (ep, n_cam, keep, -diff))
        checked += 1
        if a.sample and checked >= a.sample:
            break

    print("\n" + "=" * 64)
    print("[汇总] doc=%s  检查=%d  已裁到新有效段=%d  需重裁=%d  偏短=%d  异常=%d"
          % (a.doc, checked, n_ok, n_need, n_short, n_err))
    if n_need == 0 and n_short == 0:
        print("  → ✅ HDF5 已全部裁到新 valid_segment，无需重裁")
    else:
        print("  → ❌ 有 %d 个 ep 未裁到新有效段（需重裁），%d 个偏短（需核对）"
              % (n_need, n_short))
    sys.exit(0 if (n_need == 0 and n_short == 0) else 1)


if __name__ == "__main__":
    main()
