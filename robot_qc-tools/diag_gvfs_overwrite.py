#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
diag_gvfs_overwrite.py v2 —— 在真实 SMB/gvfs 后端上实测「覆盖写」到底哪种写法有效。

v2 修正：上一版用 `gio info -a size` 探测，但该 gio 版本不支持该属性名，全部返回 None。
本版改用 `gio cat <uri>` 直接读后端内容并用 len(stdout) 数真实字节数（绕开 FUSE 缓存与
属性解析），结论可靠。

背景：robot_qc 的 _gvfs_copy 用 gio copy 写 SMB，实测 gio copy 对【已存在】文件会
「returncode=0 但不真正覆盖」，且 gvfs-fuse 的 os.unlink 是「假成功」（FUSE 层返回成功但
SMB 后端文件未删）。本脚本在目标 ep 产品目录里放测试文件，依次尝试 4 种覆盖写法，每次用
gio cat 数真实字节数，输出哪种写法能真正替换文件。

用法（服务器 SSH，cwd 任意）：
  python3 diag_gvfs_overwrite.py "<ep 产品目录的 gvfs 路径>"
例：
  python3 diag_gvfs_overwrite.py "/run/user/1017/gvfs/smb-share:server=data.local,share=data/embodiment_data/quality_check/episodes/20260908_AF3A-5_open_door_with_chassis_move/hdf5/robot_data_20260908_115506"

注意：会在该目录里创建/删除 _ovw_A.bin / _ovw_B.bin 测试文件，跑完自动清理，不动任何真实视频。
"""
import os
import re
import subprocess
import sys
import tempfile
import shutil


def gio_cat_size(uri):
    """用 gio cat 直接读后端内容，返回真实字节数（文件不存在/出错返回 0）。"""
    try:
        r = subprocess.run(["gio", "cat", uri],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
        if r.returncode != 0:
            return 0
        return len(r.stdout)
    except Exception:
        return 0


def main():
    if len(sys.argv) < 2:
        print("用法: python3 diag_gvfs_overwrite.py \"<ep 产品目录 gvfs 路径>\"", file=sys.stderr)
        sys.exit(2)
    ep_dir = sys.argv[1].rstrip("/")
    m = re.match(r".*/gvfs/smb-share:server=([^,]+),share=([^/]+)/(.*)$", ep_dir)
    if not m:
        print("错误：传入的路径不是 gvfs/smb-share 路径，无法构造 smb:// URI", file=sys.stderr)
        sys.exit(2)
    base_uri = "smb://%s/%s/%s" % (m.group(1), m.group(2), m.group(3))

    tmp = tempfile.mkdtemp(prefix="ovwdiag_")
    a_local = os.path.join(tmp, "A.bin")
    b_local = os.path.join(tmp, "B.bin")
    with open(a_local, "wb") as f:
        f.write(b"A" * 100)
    with open(b_local, "wb") as f:
        f.write(b"B" * 250)

    a_uri = base_uri + "/_ovw_A.bin"
    a_path = ep_dir + "/_ovw_A.bin"

    results = {}

    def ensure_a():
        subprocess.run(["gio", "remove", a_uri], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30)
        subprocess.run(["gio", "copy", a_local, a_uri],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        return gio_cat_size(a_uri)

    try:
        base = ensure_a()
        print("[基线] 初始 _ovw_A.bin gio 后端字节数 = %d (期望 100；若非 100 说明 gio copy 新建都失败)" % base)

        # M1：gio copy 不带 -f（已知会静默不覆盖）
        ensure_a()
        subprocess.run(["gio", "copy", b_local, a_uri],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        results["M1 gio copy(无-f)"] = gio_cat_size(a_uri)

        # M2：gio copy -f（上一版已发现 rc=1 不支持，这里仅记录）
        ensure_a()
        r2 = subprocess.run(["gio", "copy", "-f", b_local, a_uri],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        results["M2 gio copy -f"] = (gio_cat_size(a_uri), "rc=%d" % r2.returncode)

        # M3：gio remove(后端删) + gio copy(新建)
        ensure_a()
        rm = subprocess.run(["gio", "remove", a_uri],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        after_rm = gio_cat_size(a_uri)
        subprocess.run(["gio", "copy", b_local, a_uri],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        results["M3 gio remove+copy"] = (gio_cat_size(a_uri), "rm_rc=%d rm后字节=%d" % (rm.returncode, after_rm))

        # M4：fuse unlink(假成功？) + gio copy
        ensure_a()
        try:
            os.unlink(a_path)
            unlink_ok = True
        except Exception as e:
            unlink_ok = False
        after_ul = gio_cat_size(a_uri)
        subprocess.run(["gio", "copy", b_local, a_uri],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        results["M4 fuse unlink+copy"] = (gio_cat_size(a_uri), "unlink_ok=%s ul后字节=%d" % (unlink_ok, after_ul))

        print("\n===== 覆盖写实测结果（gio 后端真实字节数；期望 250=成功覆盖，100=没覆盖，0=文件没了）=====")
        for k, v in results.items():
            print("  %-26s -> %s" % (k, v))
        print("\n结论：能稳定给出 250 的方法才是可用写法。")
    finally:
        for u in (a_uri,):
            subprocess.run(["gio", "remove", u], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=30)
        shutil.rmtree(tmp, ignore_errors=True)
        print("[清理] 测试文件已删除。")


if __name__ == "__main__":
    main()
