#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_doc_pipeline.py —— 单文档「裁剪→坐标平移→前端对齐」一键流水线。

把 2026-09-18 pazhou_2 实战固化下来的顺序编成一条命令，含人工清理 HDF5 的交互点。

流水线（顺序即正确性，勿调）：
  负0 源头筛查空帧    screen_drop_empty_frames.py（--apply 才丢）
                    ← 必须在体检之前：相机丢帧的 ep 若留着，裁剪与 mp4 重建都会
                      白跑一遍（build_one 对解码失败帧 continue 跳过 → 帧数变少 →
                      fps 被反推错 → 视频与关节渐进错位 ~200ms）
  0. 体检 dry-run        regen --stage-only（不写盘） + trim（不写盘）  → 先看分类再动手
  1. 预演写暂存          regen --stage-only --apply   → 按【旧 json】算裁剪后坐标，
                                                        写进 quality_check/json/<doc>/，**不碰 Keyframes**
                                                        （先改 Keyframes 会让 trim 按新坐标裁未裁文件 → 裁错帧）
  2. ★人工★ 去 8000 站清理不合格 HDF5（脚本在此暂停等回车）
                        ← 放在【裁剪之前】：不合格的就不用白裁、白重建 mp4
  3. 裁剪 + 重建 mp4     trim --apply                 → 用旧 json 的原始坐标裁，已清理的自动跳过
     3b. flag 末帧补齐    fix_trimmed_flag_tail --apply → 已裁 ep 的 flag 末帧从备份写回 2/3（trim 安全闸跳过已裁，此步补）
  4. 暂存件推进前端位    regen --apply-staged --apply → 推进 Keyframes/<doc>/（旧 json 备份 .prettrim.json.bak）
  5. 刷新底栏元数据      refresh --apply --allow-untrimmed → 修 episodes.json 帧数/时长/hz
                                                        （第 2 步已删的会报 [fail] 找不到 HDF5，属正常）
  6. 清幽灵索引 + 回收无源标注
                        drop_missing --apply --trash-keyframes
  7. 收尾               提示强刷浏览器 + 核验清单
                        7b 四数对账（源HDF5 == json标注 == Keyframes == 索引）
                        7c 产物一致性核验（JSON 元数据 vs 裁后 HDF5 + 视频帧数 ffprobe，
                           需 --apply；verify_doc_consistency.py）

用法（服务器，cwd=~/robot_qc/robot_qc-tools）：
  conda deactivate 2>/dev/null
  python3 run_doc_pipeline.py --doc <doc_id>                 # 只体检（全程 dry-run，不写盘）
  python3 run_doc_pipeline.py --doc <doc_id> --apply         # 正式跑（含第 2 步人工暂停）
  python3 run_doc_pipeline.py --doc <doc_id> --apply --skip-manual   # 无人值守（跳过人工清理）
  python3 run_doc_pipeline.py --doc <doc_id> --apply --from 4        # 从第 4 步续跑（断点续跑）
  python3 run_doc_pipeline.py --doc <doc_id> --only 3                # 只跑第 3 步

其它参数：
  --no-survey   跳过第 0 步体检（对已摸清的文档省时间）
  --keep-going  某步失败也继续（默认会停下来问你）
  --log <path>  同时把输出写进日志文件（默认 /tmp/pipeline_<doc>_<时间戳>.log）
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = "python3"  # 实际解释器（main 里按 conda 情况重选，见 _pick_python）


def sh(cmd, logf=None):
    """流式执行：逐行转发子脚本输出。

    ⚠️ 别改回 subprocess.run(PIPE) —— 那样要等子脚本【整个跑完】才拿得到输出，
    长任务（trim 几十分钟）期间日志会一直停在上一行，看起来像卡死
    （2026-09-18 pazhou_1 实证）。逐行读 + bufsize=1 才是真·实时。
    """
    cmd = [PY if c == "python3" else c for c in cmd]  # 用重选后的解释器（避开 conda base 缺 numpy/h5py）
    print("\n$ " + " ".join(cmd))
    print("-" * 70)
    if logf:
        logf.write("\n$ %s\n" % " ".join(cmd))
        logf.flush()
    buf = []
    p = subprocess.Popen(cmd, cwd=str(HERE), text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         bufsize=1)
    for line in p.stdout:
        print(line, end="")
        buf.append(line)
        if logf:
            logf.write(line)
            logf.flush()
    p.wait()
    return p.returncode, "".join(buf)


def stat(out, keys):
    """打印输出里若干关键行的计数。"""
    lines = out.splitlines()
    for k in keys:
        n = sum(1 for ln in lines if k in ln)
        print("    · 含「%s」的行数 = %d" % (k, n))
    for ln in lines:
        if ln.startswith("[汇总]"):
            print("    · %s" % ln)


def ask(prompt, default_yes=True):
    try:
        s = input(prompt).strip().lower()
    except EOFError:
        return default_yes
    if s == "":
        return default_yes
    return s in ("y", "yes")


_GIO_TIMEOUT = 120


def gio(args, timeout=_GIO_TIMEOUT):
    """薄封装 gio，返回 (ok, msg)。与 drop_missing_episodes.py 同款。"""
    try:
        r = subprocess.run(["gio"] + args, capture_output=True,
                          text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return False, str(e)


def _gio_count(uri, suffix):
    """gio list 数某 smb 目录下以 suffix 结尾的条目数；失败返回 None。"""
    ok, out = gio(["list", uri])
    if not ok:
        return None
    return sum(1 for x in out.splitlines() if x.strip().endswith(suffix))


def _pick_python():
    """选一个能 import numpy/h5py 的解释器；当前是 conda 且缺依赖则换系统 python。"""
    def can_import(py):
        if not py:
            return False
        try:
            r = subprocess.run([py, "-c", "import numpy, h5py"],
                              capture_output=True, text=True, timeout=30)
            return r.returncode == 0
        except Exception:
            return False
    cur = sys.executable
    if can_import(cur):
        return cur
    for cand in ("/usr/bin/python3", "/usr/local/bin/python3",
                "/usr/bin/python", shutil.which("python3")):
        if cand and cand != cur and can_import(cand):
            return cand
    return None


def four_way_check(DOC):
    """收工四数对账（自动版）：源HDF5 == json标注 == Keyframes == 索引。"""
    SMB = "smb://data.local/data/embodiment_data"
    epi = HERE.parent / "documents" / DOC / "episodes.json"
    if not epi.exists():
        print("    [对账] 找不到索引 %s" % epi)
        return
    d = json.loads(epi.read_text(encoding="utf-8"))
    eps = d["episodes"] if isinstance(d, dict) else d
    idx = len(eps)
    jc = _gio_count("%s/quality_check/json/%s" % (SMB, DOC), ".json")
    kc = _gio_count("%s/quality_check/Keyframes/%s" % (SMB, DOC), ".json")
    src = None
    try:
        roots = {e.get("_h5_root") for e in eps if e.get("_h5_root")}
        rel0 = next((e.get("_h5_rel") for e in eps if e.get("_h5_rel")), None)
        if roots and rel0:
            # 源 HDF5 全路径 = SMB_BASE / _h5_root / _h5_rel，故父目录 = SMB/_h5_root/(h5_rel 的父)
            h5dir = "%s/%s/%s" % (SMB, list(roots)[0], Path(rel0).parent)
            src = _gio_count(h5dir, ".hdf5")
    except Exception:
        src = None
    print("    源HDF5  = %s" % ("?" if src is None else src))
    print("    json标注= %s" % ("?" if jc is None else jc))
    print("    Keyframes=%s" % ("?" if kc is None else kc))
    print("    索引条目= %d   (episodes.json 是 dict，条目数取 len(d['episodes']))" % idx)
    ok = (src == jc == kc == idx) if src is not None else (jc == kc == idx)
    suffix = "" if src is not None else "（源HDF5 未自动判定，请手动核对）"
    print("    → %s%s" % ("✅ 四数对齐" if ok else "❌ 不齐（需查差集找孤儿）", suffix))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--apply", action="store_true",
                    help="不加=全程 dry-run 演练；加了才真正写盘")
    ap.add_argument("--skip-manual", action="store_true",
                    help="跳过第 2 步人工清理 HDF5 的暂停")
    ap.add_argument("--no-survey", action="store_true", help="跳过第 0 步体检")
    ap.add_argument("--from", dest="from_step", type=int, default=0,
                    help="从第 N 步开始（断点续跑，0=体检）")
    # 2026-10-14 大D 要求：--ep 单条模式（改单个 ep 的标注是日常操作，
    # 原脚本只能整 doc 跑 → 48 个 ep 逐个过 SMB 要 5~8 分钟，日志还被 [skip] 淹没）
    ap.add_argument("--ep", help="只处理这一个 episode_id（透传给各子脚本）；不给则整 doc。可与 --only N 组合")

    ap.add_argument("--only", type=int, default=None, help="只跑第 N 步")
    ap.add_argument("--keep-going", action="store_true", help="失败也继续")
    ap.add_argument("--log", default=None)
    args = ap.parse_args()

    # 2026-10-14 大D 要求：--ep 单条模式
    # 透传片段：非空则各步骤只处理这一个 ep。
    # 例外：负0筛查(screen_drop) 与第6步(drop_missing) 本就是整 doc 语义且开销小，不透传。
    EP = ["--ep", args.ep] if args.ep else []
    if EP:
        print("[单条模式] --ep %s：只处理该 ep；仅第6步(清幽灵索引)仍按整 doc" % args.ep)

    DOC = args.doc
    A = ["--apply"] if args.apply else []

    # ── 解释器自检（避开 conda base 缺 numpy/h5py）──────────────
    global PY
    chosen = _pick_python()
    if chosen is None:
        print("⚠️ 警告：当前解释器及候选（/usr/bin/python3 等）都 import 不了 numpy/h5py。")
        print("   后续 trim/refresh 等步骤可能报 ModuleNotFoundError。")
        print("   建议：先 `conda deactivate` 再跑，或装好依赖后重跑。")
    else:
        PY = chosen
        if chosen != "python3":
            print("✓ 已选用解释器：%s（避开 conda base 缺依赖，子脚本将统一用它）" % chosen)

    log_path = args.log or ("/tmp/pipeline_%s_%s.log"
                            % (DOC, time.strftime("%Y%m%d_%H%M%S")))
    logf = open(log_path, "w", encoding="utf-8")
    print("日志文件 → %s" % log_path)

    if not args.apply:
        print("=" * 70)
        print("DRY-RUN 模式：所有子脚本都不加 --apply，只打印不写盘。")
        print("确认流程无误后加 --apply 正式执行。")
        print("=" * 70)

    def want(n):
        if args.only is not None:
            return n == args.only
        return n >= args.from_step

    # ── 负 0 步：源头筛查「相机时间轴异常」并丢弃（2026-10-13 大D 规则）────────
    # 必须在第 0 步体检【之前】：脏数据留着的话，裁剪与 mp4 重建都会白跑一遍
    # （build_one 对解码失败帧 continue 跳过 → 帧数变少 → fps 被反推错 →
    #   视频与关节从该点起渐进错位 ~200ms），标注还基于空洞。
    if want(0) and not args.no_survey:
        print("\n【负 0 步】源头筛查相机时间轴异常（大D 规则：脏包即丢弃）")
        # 2026-10-15：screen_drop 已支持 --ep（单条筛查）→ 接上，
        # 否则 --ep 模式下负0步仍整 doc 逐个开 HDF5（实测占 2~4 分钟）。
        rc0, out0 = sh(["python3", "-u", "screen_drop_empty_frames.py",
                        "--doc", DOC] + A + EP, logf)
        stat(out0, ["[脏包]", "无脏包", "[ERR]", "读取异常"])
        for _ln in out0.splitlines():
            if "脏包=" in _ln or "无脏包" in _ln:
                print("    · %s" % _ln.strip())
        n_err = sum(1 for ln in out0.splitlines()
                    if "读取异常=" in ln and "读取异常=0" not in ln)
        if n_err and rc0 != 0:
            print("  ⚠️ 筛查有读取异常条目（多半是源尚未进 SMB），不阻断，继续后续体检")

    # ── 第 0 步：体检 ──────────────────────────────────────────
    if want(0) and not args.no_survey:
        print("\n【第 0 步】体检（dry-run，不写盘）")
        rc, out = sh(["python3", "-u", "regen_keyframes_json.py", "--doc", DOC,
                      "--stage-only"] + EP, logf)
        print("  regen 预演分类：")
        stat(out, ["[ep] ", "[skip]", "[fail]"])
        rc2, out2 = sh(["python3", "-u", "trim_hdf5_by_keyframes.py", "--doc", DOC] + EP, logf)
        print("  trim 裁剪分类：")
        stat(out2, ["[skip]", "未找到源 HDF5", "[FAILED]"])
        rc3, out3 = sh(["python3", "-u", "fix_trimmed_flag_tail.py", "--doc", DOC] + EP, logf)
        print("  flag 末帧补齐计划：")
        stat(out3, ["[plan]", "无需改", "无备份"])
        print("\n  判读：[ep]=有标注能算新坐标；trim 的『批量目标数』= 真需要裁的（frac<99.9%）。")
        if not args.apply and args.only is None:
            # 后续 1~6 步同样是 dry-run，再跑一遍只是重复输出，到此为止
            print("\n（演练到此结束 —— 不加 --apply 时后面几步也是同样的 dry-run，没必要重复。）")
            print("（看清分类后加 --apply 正式执行；只想单独演练某一步用 --only N。）")
            logf.close()
            return
        if args.apply and not args.keep_going:
            if not ask("\n继续正式执行？(Y/n) "):
                print("已取消。")
                return

    # ── 第 1 步：预演写暂存 ────────────────────────────────────
    if want(1):
        print("\n【第 1 步】按旧 json 算新坐标 → 写暂存 quality_check/json/%s/（不碰 Keyframes）" % DOC)
        rc, out = sh(["python3", "-u", "regen_keyframes_json.py", "--doc", DOC,
                      "--stage-only"] + A + EP, logf)
        stat(out, ["[done]", "[skip]", "[fail]"])
        if rc != 0 and not args.keep_going:
            if not ask("  本步返回码非 0，仍继续？(Y/n) "):
                return

    # ── 第 2 步：人工清理不合格 HDF5 ───────────────────────────
    if want(2):
        print("\n" + "=" * 70)
        print("【第 2 步】★人工★ 去 8000 站清理不合格 HDF5")
        print("  为什么在裁剪【之前】：不合格的反正要删，先删掉就不用白裁、白重建 mp4。")
        print("  操作：浏览器打开质检站 → 找到不合格 ep → 平台清理（HDF5 会进 .qc_trash，可还原）")
        print("  清理完回到这个终端按回车继续；没东西要清就直接回车。")
        print("=" * 70)
        if not args.skip_manual:
            try:
                input("  >>> 清理完毕请按回车继续...")
            except EOFError:
                print("  （非交互环境，自动继续）")
        else:
            print("  （--skip-manual，已跳过）")

    # ── 第 3 步：裁剪 + 重建 mp4 + flag 末帧补齐 ───────────────
    if want(3):
        print("\n【第 3 步】裁剪 HDF5 + 重建 mp4（用旧 json 的原始坐标）")
        rc, out = sh(["python3", "-u", "trim_hdf5_by_keyframes.py", "--doc", DOC] + A + EP, logf)
        stat(out, ["[FAILED]", "ABORT", "build_one 返回 failed", "[mp4]", "[汇总]"])
        mp4_fail = sum(1 for ln in out.splitlines() if "build_one 返回 failed" in ln)
        if mp4_fail:
            print("\n  ⚠️ 第3步检测到 %d 个 mp4 重建失败（gvfs 瞬时读假失败，HDF5 已裁好，可放心补建）" % mp4_fail)
            print("     补建命令（cwd=~/robot_qc/multi_user_qc）：")
            print("       grep 'build_one 返回 failed' %s   # 取失败 ep 清单" % log_path)
            print("       python3 rebuild_mp4.py --doc %s   # 整 doc 幂等补建 mp4" % DOC)
        if rc != 0 and not args.keep_going:
            if not ask("  本步返回码非 0，仍继续？(Y/n) "):
                return
        # 3b) 已裁 ep 的 flag 末帧补齐（2026-09-20 大D 要求：保留原 HDF5 结束标记 2/3）
        #     trim 只处理未裁 ep（安全闸跳过已裁），此步把【已裁】ep 的 flag 末帧从
        #     备份写回 2/3，使整 doc 一致。fix_trimmed_flag_tail.py 自带 dry-run/
        #     可恢复备份，且与 trim 同 A（dry-run/--apply）对齐。
        print("\n【第 3 步·b】已裁 ep 的 flag 末帧补齐（备份末帧 2/3）")
        rc, out = sh(["python3", "-u", "fix_trimmed_flag_tail.py", "--doc", DOC] + A + EP, logf)
        stat(out, ["[FAILED]", "[ERR]", "[汇总]"])
        if rc != 0 and not args.keep_going:
            if not ask("  本步返回码非 0，仍继续？(Y/n) "):
                return

    # ── 第 4 步：暂存件推进前端位 ──────────────────────────────
    if want(4):
        print("\n【第 4 步】暂存件推进 Keyframes/%s/（旧 json 备份为 .prettrim.json.bak）" % DOC)
        rc, out = sh(["python3", "-u", "regen_keyframes_json.py", "--doc", DOC,
                      "--apply-staged"] + A + EP, logf)
        stat(out, ["[done]", "[skip] 已存在备份", "未裁剪", "[fail]"])
        if rc != 0 and not args.keep_going:
            if not ask("  本步返回码非 0，仍继续？(Y/n) "):
                return

    # ── 第 5 步：刷新底栏元数据 ────────────────────────────────
    if want(5):
        print("\n【第 5 步】刷新 episodes.json 底栏元数据（第 2 步已删的会 [fail] 找不到 HDF5，正常）")
        rc, out = sh(["python3", "-u", "refresh_episodes_meta.py", "--doc", DOC,
                      "--allow-untrimmed"] + A + EP, logf)
        stat(out, ["[done]", "[same]", "[fail]"])
        if rc != 0 and not args.keep_going:
            if not ask("  本步返回码非 0，仍继续？(Y/n) "):
                return

    # ── 第 6 步：清幽灵索引 + 回收无源标注 ─────────────────────
    if want(6):
        print("\n【第 6 步】清理源已删的幽灵索引 + 无源标注搬进 .qc_trash（只搬不删）")
        rc, out = sh(["python3", "-u", "drop_missing_episodes.py", "--doc", DOC,
                      "--trash-keyframes"] + A, logf)
        stat(out, ["将搬走", "[done]", "[move]", "[fail]"])
        if rc != 0 and not args.keep_going:
            if not ask("  本步返回码非 0，仍继续？(Y/n) "):
                return

    # ── 第 7 步：收尾 ──────────────────────────────────────────
    print("\n" + "=" * 70)
    print("【第 7 步】核验清单")
    print("  1) 浏览器 Ctrl+F5 强刷（旧数字常是缓存；还不对就重启 gunicorn）")
    print("  2) 抽查 2~3 个被裁的 ep：底栏「N帧·M秒」是否与视频时长吻合")
    print("  3) 片段面板首尾帧是否落在视频时间轴内")
    print("  4) 文档条目数是否与 quality_check/episodes/<doc>/hdf5 下的产物数一致")
    print("=" * 70)
    print("【第 7 步·b】自动四数对账（源HDF5 == json标注 == Keyframes == 索引）")
    four_way_check(DOC)
    # ── 第 7 步·c：产物一致性核验（JSON 元数据 vs 裁后 HDF5 + 视频帧数 ffprobe）──
    # 2026-10-28 接入：审计发现 episodes.json 同时存 num_frames(关节空间) 与
    # camera_num_frames(相机空间)，四数对账查不出「元数据与裁后 HDF5 不符」与
    # 「视频是旧版/没重建成功」两类问题——本步用 verify_doc_consistency.py 兜住。
    # 只读操作（不改任何数据），但要开 61 个 HDF5 + 61 次 ffprobe，dry-run 下跳过。
    if args.apply:
        print("【第 7 步·c】产物一致性核验（JSON 元数据 vs 裁后 HDF5 + 视频帧数 ffprobe）")
        rc, outc = sh(["python3", "-u", "verify_doc_consistency.py", "--doc", DOC], logf)
        stat(outc, ["[JSON不一致]", "[视频不一致]"])
        for _ln in outc.splitlines():
            _s = _ln.strip()
            if _s.startswith("汇总:") or _s.startswith("✅") or _s.startswith("❌"):
                print("    · %s" % _s)
        if rc != 0 and ("No such file" in outc or "not found" in outc):
            print("    · ⚠️ 服务器缺 verify_doc_consistency.py → 先 scp 到 robot_qc-tools/，本次未核验")
    else:
        print("【第 7 步·c】产物一致性核验 —— dry-run 模式跳过（加 --apply 才跑，约 1~3 分钟）")
    print("=" * 70)
    print("日志 → %s" % log_path)
    logf.close()


if __name__ == "__main__":
    main()
