#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_trt_engine.py —— 为 annotator_model.py 的 yolo 检测路径构建 TensorRT 引擎。

设计要点（与 annotator_model._get_detect_model 对齐）：
  - 权重解析同 _weight_path：env YOLO_WEIGHTS > backend/ 及其上级目录找 yolo11n.pt > 默认名。
  - 引擎输出到与 .pt 同目录、同名换扩展名 .engine（加载器正是按这个规则找）。
  - export 参数：format="engine", half=True, imgsz=1280, dynamic=True, batch=16, device=0
    -> imgsz=1280 保小目标召回；half 走 FP16；dynamic+batch 让引擎兼容变尺寸输入。

前置依赖（服务器端，无 sudo 走 pip install --user）：
  pip install --user ultralytics tensorrt

用法（服务器，cwd 任意）：
  python3 build_trt_engine.py
"""
import os
import sys
from pathlib import Path

# 锚定到 backend/ 目录（与 annotator_model.py 同款解析起点）
_HERE = (Path(__file__).resolve().parent.parent / "backend").resolve()


def _find_upwards(name, max_up=4):
    d = _HERE
    for _ in range(max_up + 1):
        p = d / name
        if p.is_file():
            return p
        if d.parent == d:
            break
        d = d.parent
    return None


def _weight_path(env_name, default_name):
    env = os.getenv(env_name)
    if env and Path(env).is_file():
        return env
    p = _find_upwards(default_name)
    if p is not None:
        return str(p)
    return default_name


def main():
    w = _weight_path("YOLO_WEIGHTS", "yolo11n.pt")
    print("[build_trt] 解析到的权重路径 w = %r" % w, flush=True)
    if not (w.lower().endswith(".pt") and os.path.isfile(w)):
        print("[build_trt] 权重文件不存在或不是 .pt：%r" % w, flush=True)
        sys.exit(2)

    try:
        from ultralytics import YOLO
    except Exception as e:
        print("[build_trt] ultralytics 未安装（pip install --user ultralytics tensorrt）：%r" % (e,), flush=True)
        sys.exit(3)

    engine_path = os.path.splitext(os.path.abspath(w))[0] + ".engine"
    print("[build_trt] 目标引擎路径 = %r" % engine_path, flush=True)
    if os.path.isfile(engine_path):
        print("[build_trt] 已存在 .engine，先备份为 .engine.bak 再重建", flush=True)
        try:
            os.replace(engine_path, engine_path + ".bak")
        except Exception as e:
            print("[build_trt] 备份失败（可能被占用）：%r" % (e,), flush=True)
            sys.exit(4)

    print("[build_trt] 开始导出 TensorRT 引擎（imgsz=1280, half, dynamic, batch=16, device=0）...", flush=True)
    try:
        model = YOLO(w)
        out = model.export(format="engine", half=True, imgsz=1280,
                           dynamic=True, batch=16, device=0)
    except Exception as e:
        print("[build_trt] 导出失败：%r" % (e,), flush=True)
        sys.exit(5)

    out = str(out)
    if not os.path.isfile(out):
        print("[build_trt] 导出完成但找不到产物：%r" % out, flush=True)
        sys.exit(6)

    sz = os.path.getsize(out)
    print("[build_trt] 导出成功 -> %s (%.1f MB)" % (out, sz / 1024 / 1024), flush=True)
    print("[build_trt] 校验：加载器期望路径 = %s" % engine_path, flush=True)
    print("[build_trt] 路径一致 = %s" % (os.path.abspath(out) == os.path.abspath(engine_path)), flush=True)


if __name__ == "__main__":
    main()
