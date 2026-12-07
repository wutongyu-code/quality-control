# -*- coding: utf-8 -*-
"""统一路径解析，消除各脚本硬编码 ~/robot_qc/multi_user_qc 的脆弱性（F9 修复）。

背景：robot_qc 已从 ~/robot_qc 迁徙到 ~/lzh/quality_control，旧路径靠软链存活；
一旦软链被清，硬编码脚本即 import 失败。本模块提供健壮级联解析 + 环境变量覆盖，
作为 multi_user_qc / documents 目录的唯一真相来源。

用法（在脚本顶部）：
    import qc_paths
    qc_dir = qc_paths.ensure_qc_on_path()          # 解析并加入 sys.path，返回路径
    import config                                  # 现在可正常 import
    docs = qc_paths.resolve_documents_dir()         # episodes.json 所在目录
"""
import os
import sys
from pathlib import Path


def _muqc_candidates(here):
    """multi_user_qc 候选位置（第一个存在的为准）。"""
    env = os.environ.get("QC_MULTI_USER_QC")
    if env:
        yield Path(env)
    # 脚本部署位置有两种：<muqc>/scripts（here.parent）或 <muqc> 根（here 自身）
    yield here.parent / "multi_user_qc"
    yield here / "multi_user_qc"
    # 旧 robot_qc 布局（软链，向下兼容）
    yield Path.home() / "robot_qc" / "multi_user_qc"
    # 迁徙后的真实布局
    yield Path.home() / "lzh" / "quality_control" / "multi_user_qc"


def resolve_multi_user_qc(here=None):
    here = here or Path(__file__).resolve().parent
    for c in _muqc_candidates(here):
        if c.is_dir():
            return c
    # 都不存在：回退旧默认，保持原 import 失败报错信息不变
    return Path.home() / "robot_qc" / "multi_user_qc"


def resolve_documents_dir(here=None):
    """documents 目录（含各 doc/episodes.json）。"""
    muqc = resolve_multi_user_qc(here)
    env = os.environ.get("QC_DOCUMENTS_DIR")
    cand = []
    if env:
        cand.append(Path(env))
    cand += [
        muqc / "documents",
        Path.home() / "robot_qc" / "documents",
        Path.home() / "lzh" / "quality_control" / "multi_user_qc" / "documents",
    ]
    for c in cand:
        if c.is_dir():
            return c
    return Path.home() / "robot_qc" / "documents"


def ensure_qc_on_path(here=None):
    """把 multi_user_qc 加入 sys.path（去重）并返回其路径。"""
    p = resolve_multi_user_qc(here)
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)
    return p
