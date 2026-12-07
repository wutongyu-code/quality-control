#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检视 pazhou_1 的「底盘移动」标签是否已同步进 quality_check/json/<doc>/ 遗留目录。

背景（已查源码确认）：
  - 平台「导出json」→ POST /api/frame/export → 写 quality_check/Keyframes/<doc>/<ep>.json
    （C4：theme+valid_segment+label[]）。底盘移动段标签就在这份，verify_doc_labels.py 已确认 46/51 含底盘移动。
  - quality_check/json/<doc>/ 仅在 verify_doc_complete.py 被数文件（L1「json标注」），当前后端无任何代码写它
    → 疑为 C3 遗留目录。
  - 本脚本一次性回答两件事：
      ① json 目录是否存在 / 多少文件 / 多少含关键词（底盘移动）；
      ② 抽一份 json 目录文件的完整内容看其真实 schema（决定要不要、怎么同步）。

用法（服务器，任意 cwd 均可——脚本内部 import config 取 SMB_QUALITY_CHECK）：
    python3 inspect_json_dir.py --doc 20260916_26AF3B060004_pazhou_1
    python3 inspect_json_dir.py --doc <doc> --keyword 底盘移动
纯标准库（import config，不依赖 numpy）。
"""
import argparse
import glob
import json
import sys
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--keyword", default="底盘移动")
    ap.add_argument("--qc", default=None, help="覆盖 SMB_QUALITY_CHECK（默认读 config）")
    a = ap.parse_args()

    qc_home = Path.home() / "robot_qc/multi_user_qc"
    sys.path.insert(0, str(qc_home))
    if a.qc:
        base = Path(a.qc)
    else:
        import config  # noqa: E402  仅取 SMB_QUALITY_CHECK，不依赖 numpy
        base = Path(config.SMB_QUALITY_CHECK)

    kf_dir = base / "Keyframes" / a.doc
    json_dir = base / "json" / a.doc
    print("SMB_QUALITY_CHECK =", base)
    print("Keyframes dir     =", kf_dir)
    print("json dir          =", json_dir)
    print("=" * 64)

    kf_files = sorted(glob.glob(str(kf_dir / "*.json")))
    print("[1] Keyframes 文件数 = %d" % len(kf_files))

    print("[2] json 目录是否存在 : %s" % ("YES" if json_dir.is_dir() else "NO"))
    if not json_dir.is_dir():
        print("    → json 目录不存在：底盘移动标签只存在于 Keyframes（C4 导出落盘处）。")
        print("      若「新版 json 目录」指的就是 Keyframes，则已同步（46/51 含底盘移动，见 verify_doc_labels 输出）。")
        print("      若老板要的目录是别处，请把实际路径告诉我，我再判断。")
        return

    j_files = sorted(glob.glob(str(json_dir / "*.json")))
    print("    json 文件数        = %d" % len(j_files))
    # 关键词命中（整文件文本检索，兼容 C4 label[] / 旧 ranges[] / 任意 schema）
    hit = [f for f in j_files if a.keyword in Path(f).read_text(encoding="utf-8", errors="ignore")]
    print("    json 含「%s」数 = %d" % (a.keyword, len(hit)))
    if len(hit) == 0:
        print("    → json 目录 0 个含关键词：陈旧，未同步。")
    elif len(hit) == len(j_files):
        print("    → json 目录全部含关键词：已同步。")
    else:
        print("    → 部分同步，缺的见下方 [4]。")

    print("\n[3] json 目录样本 schema（第一份完整内容，截断 2000 字）：")
    if j_files:
        sample = j_files[0]
        try:
            d = json.loads(Path(sample).read_text(encoding="utf-8"))
            print("    文件      =", Path(sample).name)
            print("    顶层 key  =", list(d.keys()))
            print(json.dumps(d, ensure_ascii=False, indent=2)[:2000])
        except Exception as e:
            print("    解析失败:", e)

    # 比对：Keyframes 含关键词但 json 不含的 ep（需要同步的清单）
    if kf_files and j_files:
        def has_kw(p):
            return a.keyword in Path(p).read_text(encoding="utf-8", errors="ignore")
        kf_hit = {Path(f).stem for f in kf_files if has_kw(f)}
        j_hit = {Path(f).stem for f in j_files if has_kw(f)}
        need = sorted(kf_hit - j_hit)
        print("\n[4] Keyframes 有「%s」但 json 没有的 ep（需补同步）= %d 个：" % (a.keyword, len(need)))
        for eid in need[:80]:
            print("    ", eid)


if __name__ == "__main__":
    main()
