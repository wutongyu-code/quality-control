#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把裁剪+推进坐标后的标注 json 复制到 label_inject 交差落点（20261009_AF3A-5 系列 8 doc）。

  SRC = <SMB>/quality_check/json/<doc>/*.json      ← regen --stage-only --apply 写的新坐标暂存件
  DST = <SMB>/label_inject/<doc>/label/*.json

流程（沿用大D 既定做法）：
  ① 清场：先删 DST 下旧 *.json（防孤儿残留：源已删、dst 还留着）
  ② 复制：逐文件 copyfile（⚠️ 不用 copy2 —— 末尾 copystat 会 chmod，gvfs 上 ENOTSUP）
  ③ 核验闭环：src 数 == dst 数，并列出 dst 里的孤儿

安全：
  · 不加 --apply 即 dry-run，只打印将删除/将复制的清单，不动任何文件
  · 删除对象仅限 label_inject/<doc>/label/ 下的 *.json（交差落点，非源数据）
  · 删除失败不会中断，最后汇总报告

用法：
  python3 copy_to_label_inject.py                 # dry-run
  python3 copy_to_label_inject.py --apply         # 真正清场+复制
  python3 copy_to_label_inject.py --apply --no-prune   # 只复制不清场
"""
import argparse
# 2026-10-13 修复 P1-7
import subprocess


def gio_json_list(uri):
    """用 gio list 枚举目录下的 .json。

    FUSE glob 在 gvfs 上会拿到陈旧/空集（regen 是用 gio copy 刚写进去的，
    gio 走 gvfsd、glob 走 FUSE 内核，两边缓存不共享）。失败即抛 RuntimeError ——
    绝不静默返回空列表：那会让调用方以为「没有源文件」而跳过，
    进而在下游清场时把目标清空。
    """
    try:
        r = subprocess.run(["gio", "list", uri], capture_output=True,
                           text=True, timeout=300)
    except Exception as e:
        raise RuntimeError("gio list 调用失败 %s: %s" % (uri, e))
    if r.returncode != 0:
        raise RuntimeError("gio list 失败 %s: %s"
                           % (uri, (r.stderr or r.stdout or "").strip()[:120]))
    return [x.strip() for x in (r.stdout or "").splitlines()
            if x.strip().endswith(".json")]
import glob
import os
import shutil
import sys

BASE = ("/run/user/1017/gvfs/smb-share:server=data.local,"
        "share=data/embodiment_data")
SRC_ROOT = os.path.join(BASE, "quality_check", "json")
DST_ROOT = os.path.join(BASE, "label_inject")

DEFAULT_DOCS = [
    "20261009_AF3A-5_approach_cart",
    "20261009_AF3A-5_approach_shelf",
    "20261009_AF3A-5_approach_shelf_bucai",
    "20261009_AF3A-5_pickup_goods",
    "20261009_AF3A-5_place_goods",
    "20261009_AF3A-5_retreat",
    "20261009_AF3A-5_standby",
    "20261009_AF3A-5_turn_left",
]

ap = argparse.ArgumentParser()
ap.add_argument("--apply", action="store_true", help="真正执行；不加即 dry-run")
ap.add_argument("--no-prune", action="store_true", help="只复制，不清场删旧 json")
ap.add_argument("docs", nargs="*", help="要复制的 doc，默认全部 8 个")
args = ap.parse_args()

DOCS = args.docs or DEFAULT_DOCS
print(f"[模式] {'APPLY 写盘' if args.apply else 'DRY-RUN 仅预览'}"
      f"{'（不清场）' if args.no_prune else '（先清场）'}")

total_ok = total_bad = 0
for doc in DOCS:
    src_dir = os.path.join(SRC_ROOT, doc)
    dst_dir = os.path.join(DST_ROOT, doc, "label")
    try:
        srcs = [os.path.join(src_dir, n) for n in gio_json_list(src_dir)]
    except RuntimeError as e:
        print(f"  [fail] {e}")
        total_bad += 1
        continue
    srcs.sort()
    print(f"\n===== {doc} =====")
    print(f"  SRC={src_dir}  源 json 数={len(srcs)}")
    if not srcs:
        print("  [fail] 源目录存在但 0 个 json —— 判为异常（没跑 regen --stage-only "
              "或路径写错），拒绝继续以免清空 DST")
        total_bad += 1
        continue

    try:
        olds = [os.path.join(dst_dir, n) for n in gio_json_list(dst_dir)]
    except RuntimeError:
        olds = []          # DST 还不存在属正常
    olds.sort()
    print(f"  DST={dst_dir}  现有 json 数={len(olds)}")

    if not args.apply:
        if olds and not args.no_prune:
            print(f"  将删除 {len(olds)} 个旧 json（前 3："
                  f"{[os.path.basename(x) for x in olds[:3]]}）")
        print(f"  将复制 {len(srcs)} 个新坐标 json")
        continue

    os.makedirs(dst_dir, exist_ok=True)

    src_names = {os.path.basename(x) for x in srcs}

    if not args.no_prune:
        # ── 两段式：先全部拷进 <dst>.new 暂存目录 ──
        # DST 在核对通过前【一个字节都没动】，杜绝「清场成功 + 复制失败 → DST 空目录」。
        stage = dst_dir + ".new"
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage, exist_ok=True)
        ncopy = nerr = 0
        for f in srcs:
            try:
                shutil.copyfile(f, os.path.join(stage, os.path.basename(f)))
                ncopy += 1
            except Exception as e:
                nerr += 1
                print(f"  [ERR] 复制到暂存失败 {os.path.basename(f)}: "
                      f"{type(e).__name__}: {e}")
        print(f"  暂存：成功 {ncopy} 个，失败 {nerr} 个")

        # 核对暂存目录：数量与名字必须完全一致，否则放弃切换
        try:
            staged = [os.path.join(stage, n) for n in gio_json_list(stage)]
        except RuntimeError as e:
            shutil.rmtree(stage, ignore_errors=True)
            print(f"  [fail] 暂存目录核对失败（DST 未改动）: {e}")
            total_bad += 1
            continue
        staged_names = {os.path.basename(x) for x in staged}
        if nerr or len(staged) != len(srcs) or staged_names != src_names:
            print(f"  [fail] 暂存核对不过（暂存 {len(staged)} / 源 {len(srcs)}），"
                  f"放弃切换 —— DST 保持原样")
            shutil.rmtree(stage, ignore_errors=True)
            total_bad += 1
            continue

        # 核对通过：切掉不再存在的旧文件（同名待替换的不必先删）+ 从暂存搬入
        ndel = nfail = 0
        for f in olds:
            if os.path.basename(f) in staged_names:
                continue
            try:
                os.remove(f)
                ndel += 1
            except Exception as e:
                nfail += 1
                print(f"  [warn] 删除失败 {os.path.basename(f)}: "
                      f"{type(e).__name__}: {e}")
        print(f"  清场：删除 {ndel} 个（同名待替换的不动），失败 {nfail} 个")

        nput = 0
        for f in staged:
            try:
                shutil.copyfile(f, os.path.join(dst_dir, os.path.basename(f)))
                nput += 1
            except Exception as e:
                print(f"  [ERR] 落入 DST 失败 {os.path.basename(f)}: "
                      f"{type(e).__name__}: {e}")
        shutil.rmtree(stage, ignore_errors=True)
        print(f"  复制：成功 {nput} 个")
    else:
        ncopy = nerr = 0
        for f in srcs:
            try:
                shutil.copyfile(f, os.path.join(dst_dir, os.path.basename(f)))
                ncopy += 1
            except Exception as e:
                nerr += 1
                print(f"  [ERR] 复制失败 {os.path.basename(f)}: "
                      f"{type(e).__name__}: {e}")
        print(f"  复制（不清场）：成功 {ncopy} 个，失败 {nerr} 个")

    # ③ 核验闭环
    got = [os.path.join(dst_dir, n) for n in gio_json_list(dst_dir)]
    src_names = {os.path.basename(x) for x in srcs}
    got_names = {os.path.basename(x) for x in got}
    orphans = sorted(got_names - src_names)
    missing = sorted(src_names - got_names)
    ok = (len(got) == len(srcs)) and not orphans and not missing
    print(f"  [核验] src={len(srcs)} dst={len(got)} "
          f"{'一致 ✅' if ok else '不一致 ❌'}")
    if orphans:
        print(f"     孤儿（dst 有、src 无）：{orphans[:5]}{' ...' if len(orphans) > 5 else ''}")
    if missing:
        print(f"     缺失（src 有、dst 无）：{missing[:5]}{' ...' if len(missing) > 5 else ''}")
    total_ok += 1 if ok else 0
    total_bad += 0 if ok else 1

print("\n" + "=" * 56)
print(f"[总核验] 一致 {total_ok} 个 doc，不一致 {total_bad} 个 doc")
if not args.apply:
    print("（dry-run，未做任何改动；确认无误加 --apply）")
# 2026-10-13 修复 P1-2：失败必须能被编排/CI 检出（原来恒 0）
sys.exit(1 if total_bad else 0)
