#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
patch_nested_hdf5_layout.py
-------------------------------------
目的：让 robot_qc 扫描器/构建器支持「hdf5 目录被再套一层」的新布局：
        <doc>/gq/hdf5/*.hdf5
        <doc>/1812/hdf5/*.hdf5
现有逻辑只认两种布局：
        布局1  <doc>/hdf5/*.hdf5   （h5dir.rglob）
        布局2  <doc>/*.hdf5        （doc_dir.glob）
对上面的「布局3」会扫到 0 个 episode → 整档被判空跳过 → 文档注册不进去。

改动两处（在既有两布局之外加第三布局兜底；仅当 <doc>/hdf5 不存在且 <doc>/*.hdf5 为空时才回退，
不改动既有两种布局的行为）：
  1) multi_user_qc/scan_document_dirs.py   find_hdf5_files()
  2) multi_user_qc/build_episodes.py        _find_hdf5_files()

安全：
  - 默认 dry-run，仅打印将做的改动；加 --apply 才写盘。
  - 写前把原文件备份到 /tmp/hdf5_layout_patch_bak/<名>.bak.<时间戳>（放 /tmp，避开家目录与 git 仓库，
    不会污染 auto-backup）。
  - 幂等：已打过（含 '布局3' 标记）则跳过。
  - 打完后自动 py_compile 两文件做语法校验。

鲁棒性：
  - --mu 可显式指定 multi_user_qc 目录；否则按候选列表 + 全盘搜索自动探测（优先名含 multi_user_qc 的那个）。
  - 补丁锚点用 `doc_dir.glob("*.hdf5")` 这一行（两种代码风格：单行 if/else 与多行 if/else 都命中），
    不必与本地逐字一致。

用法（服务器 SSH；脚本放哪都行，因目标目录自动探测）：
  python3 patch_nested_hdf5_layout.py                 # dry-run
  python3 patch_nested_hdf5_layout.py --apply         # 写入
  python3 patch_nested_hdf5_layout.py --mu /path/to/multi_user_qc   # 显式指定
"""
import argparse
import datetime
import os
import py_compile
import shutil
import sys
from pathlib import Path

MARKER = "布局3"
NOTE = "# 布局3：hdf5 目录被再套一层（如 <doc>/gq/hdf5/*.hdf5、<doc>/1812/hdf5/*.hdf5）"
ANCHOR = 'doc_dir.glob("*.hdf5")'          # 两文件 else 分支里都含这一行，作为插入点（容忍两种代码风格）

CANDIDATES = [
    "/home/lijingjun/robot_qc/multi_user_qc",
]


def resolve_mu(explicit=None):
    """返回含 scan_document_dirs.py + build_episodes.py 的 multi_user_qc 目录；找不到返回 None。"""
    if explicit:
        mu = Path(explicit)
        if (mu / "scan_document_dirs.py").is_file() and (mu / "build_episodes.py").is_file():
            return mu
        print(f"[FAIL] --mu 指定的目录里没有 scan_document_dirs.py/build_episodes.py: {mu}")
        return None
    for c in CANDIDATES:
        p = Path(c)
        if (p / "scan_document_dirs.py").is_file() and (p / "build_episodes.py").is_file():
            return p
    # 全盘搜索（深度受限，不跟随软链，命中即剪枝）
    base = len(Path("/home/lijingjun").parts)
    hits = []
    for dirpath, dirnames, filenames in os.walk("/home/lijingjun", followlinks=False):
        depth = len(Path(dirpath).parts) - base
        if depth > 5:
            dirnames[:] = []
            continue
        if "scan_document_dirs.py" in filenames and "build_episodes.py" in filenames:
            hits.append(Path(dirpath))
            dirnames[:] = []  # 不再下钻此子树
    if not hits:
        return None
    hits.sort(key=lambda p: 0 if "multi_user_qc" in str(p) else 1)
    return hits[0]


def _backup(path: Path):
    bak_dir = Path("/tmp/hdf5_layout_patch_bak")
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak = bak_dir / f"{path.name}.bak.{datetime.datetime.now():%Y%m%d_%H%M%S}"
    shutil.copyfile(path, bak)
    return bak


def patch_one(path: Path, apply: bool) -> bool:
    """在 `doc_dir.glob("*.hdf5")` 所在行之后插入第三布局兜底。返回 True=已处理/跳过, False=锚点未找到。"""
    text = path.read_text(encoding="utf-8")
    if MARKER in text:
        print(f"[skip] {path.name}: 已含『{MARKER}』标记，视为已打补丁")
        return True
    idx = text.find(ANCHOR)
    if idx == -1:
        print(f"[FAIL] {path.name}: 未找到锚点 {ANCHOR!r}（服务器代码风格可能差异过大，请把该文件对应函数贴我）")
        return False
    ls = text.rfind("\n", 0, idx) + 1
    indent = text[ls:idx]
    le = text.find("\n", idx)
    if le == -1:
        le = len(text)
    block = (f"\n{indent}if not candidates:"
             f"\n{indent}    {NOTE}"
             f"\n{indent}    candidates = sorted(doc_dir.rglob(\"*.hdf5\"))")
    new = text[:le] + block + text[le:]
    print(f"[ok] {path.name}: 在含 `{ANCHOR}` 的行后插入『布局3』兜底")
    print("     预览:")
    for l in (text[max(0, idx - 200):le] + block).splitlines():
        print("       " + l)
    if apply:
        bak = _backup(path)
        path.write_text(new, encoding="utf-8")
        print(f"     已写入（备份 {bak}）")
    return True


def main():
    ap = argparse.ArgumentParser(description="robot_qc 支持嵌套 hdf5 目录布局的最小补丁")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    ap.add_argument("--mu", help="显式指定 multi_user_qc 目录（默认自动探测）")
    a = ap.parse_args()

    mu = resolve_mu(a.mu)
    if mu is None:
        print("[FAIL] 找不到含 scan_document_dirs.py + build_episodes.py 的 multi_user_qc 目录；用 --mu 指定。")
        sys.exit(1)
    print(f"[ok] 目标 multi_user_qc: {mu}")

    scan = mu / "scan_document_dirs.py"
    build = mu / "build_episodes.py"
    ok1 = patch_one(scan, a.apply)
    ok2 = patch_one(build, a.apply)

    if a.apply and ok1 and ok2 and ok1 is not False and ok2 is not False:
        print("== 语法校验 (py_compile) ==")
        for f in (scan, build):
            try:
                py_compile.compile(str(f), doraise=True)
                print(f"[语法OK] {f.name}")
            except py_compile.PyCompileError as e:
                print(f"[语法FAIL] {f.name}: {e}")
                return
    print("完成。apply =", a.apply)


if __name__ == "__main__":
    main()
