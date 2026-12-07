#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""regen_keyframes_json.py —— 裁剪后把 Keyframes JSON 的标注坐标
从【裁剪前·原始帧空间】平移到【裁剪后·新帧空间】。

背景（2026-09-18 大D 定）：
  trim_hdf5_by_keyframes.py 只裁 HDF5 + 重建视频，【不动标注 JSON】，导致前端面板
  仍按裁剪前坐标显示（例：165350 裁后视频 13s，面板却写 18.85s/959帧）。
  本脚本在裁剪【之后】运行，用 UI「导出json」拿到的旧 json（原始帧空间，权威）生成新 json，
  使前端面板与裁剪后的视频对齐。

算法（大D 2026-09-18 确认，两处关键修正）：
  ① 有效片段 end 为【闭区间】（含首尾）→ 每段帧数 L_i = end_i - start_i + 1
     新 valid_segment : new_start_i = 前面段累计长度, new_end_i = new_start_i + L_i - 1
     新 total_frames  = sum(L_i) = 末段 end + 1
     ⚠️ 单段时 = end-start+1，不是 end-start。
        实证：165350 旧 json total_frames=959 而 end=958（959=958+1）；
              裁后实际 394 帧 = 958-565+1（394/30.03=13.12s，与"13秒"目检吻合）。
  ② 坐标平移减的是【该段的 start 偏移】，不是段长 vary=end-start：
     new = old - seg_start_i + new_start_i   （valid_segment 与 label 的 start/end 都用它）
     实证：vs=[400,541]、label[400,450] → 减 offset(400) 得 [0,50] ✓；
           若减 vary(141) 得 [259,309] ✗ 越界（新文件只有 0~141）。

⚠️ 顺序铁律：裁剪必须读【旧 json】。
   若在裁剪前就把 Keyframes 覆盖成裁剪后坐标（[0,393]），trim 会拿它去裁未裁剪的文件
   → 保留第 0~393 帧（本该删的），真正该留的 565~958 被删掉。

三种动作模式（--apply 是全局"真写盘"开关，不加即 dry-run 只打印）：
  A. --apply                 计算 + 写【两边】（Keyframes 前端位 + 暂存/打包目录）—— 一步到位
  B. --stage-only --apply    只计算 + 写【暂存区】quality_check/json/<doc>/，**不碰 Keyframes**
                             → 供人工核对坐标；之后再 trim；最后 --apply-staged 推进
  C. --apply-staged --apply  把已核对的暂存件【推进 Keyframes】（先备份旧 json）

输出落点：
  1) 前端读取位：quality_check/Keyframes/<doc_id>/<ep>.json
  2) 暂存/打包目录：quality_check/<doc_id>/<ep>.json（以文档命名，整文档集中归档核对）

⚠️ 安全闸：
   A. 已裁剪闸：.qc_trim_backup 无该 ep 的 .bak → 视为【未裁剪】→ 跳过（--allow-untrimmed 可绕过）。
      （--stage-only 例外：暂存是裁剪前的预演，不做此闸）
   B. 二次平移闸：已存在 <ep>.prettrim.json.bak → 绝不再平移/推进（做两次彻底错位）。
   C. 备份后缀必须是 .prettrim.json.bak（**绝不能以 .json 结尾**）：
      后端 /api/frame/exported 与 trim 的 load_ranges 都 glob("*.json") 且取首个命中，
      备份以 .json 结尾会被误读成正式数据（2026-09-18 实锤：面板显示旧值 566~959 的根因）。

用法（【服务器 SSH】，cwd=~/robot_qc/robot_qc-tools；⚠️ 跑前先 conda deactivate）：
  python3 regen_keyframes_json.py --doc <DOC> --ep <EP>                        # dry-run 打印对比
  python3 regen_keyframes_json.py --doc <DOC> --apply                          # 一步到位（两边都写）
  python3 regen_keyframes_json.py --doc <DOC> --stage-only                     # 预览将暂存的内容
  python3 regen_keyframes_json.py --doc <DOC> --stage-only --apply             # 写暂存区
  python3 regen_keyframes_json.py --doc <DOC> --apply-staged --apply           # 暂存件推进前端位
⚠️ 本脚本【没有 --dry-run 参数】：不加 --apply 即 dry-run（与 trim 脚本同约定）。
"""

import argparse
import json
import os
import subprocess
import tempfile
import time

SMB_BASE = "smb://data.local/data/embodiment_data"
SMB_KF = SMB_BASE + "/quality_check/Keyframes"          # 前端读取位（勿动）
# 暂存/打包落点根目录：大D 2026-09-18 定 —— 新 json 统一放 quality_check/json/<doc>/
# （不是 quality_check/<doc>/，后者太乱，已迁移）
SMB_OUT = SMB_BASE + "/quality_check/json"
SMB_BAK = SMB_BASE + "/origin/.qc_trim_backup"
BAK_SUFFIX = ".prettrim.json.bak"


def gio_list(uri):
    try:
        r = subprocess.run(["gio", "list", uri], capture_output=True,
                           text=True, timeout=120)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    return [x.strip() for x in r.stdout.splitlines() if x.strip()]


def gio_cat(uri):
    try:
        r = subprocess.run(["gio", "cat", uri], capture_output=True,
                           text=True, timeout=60)
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None


def gio_copy(src, dst):
    for attempt in range(5):
        try:
            r = subprocess.run(["gio", "copy", src, dst], capture_output=True,
                               text=True, timeout=120)
        except FileNotFoundError:
            print("[warn] 无 gio 命令")
            return False
        if r.returncode == 0:
            return True
        if "busy" in (r.stderr or "").lower() and attempt < 4:
            time.sleep(1.5 * (attempt + 1))
            continue
        print("[warn] gio copy 失败(rc=%d): %s" % (r.returncode,
                                                   (r.stderr or "").strip()))
        return False
    print("[warn] gio copy 连续 busy，放弃")
    return False


def ensure_dir(parent_uri, name):
    for x in gio_list(parent_uri):
        if x.rstrip("/") == name:
            return "%s/%s" % (parent_uri, name)
    try:
        # 2026-10-13 修复 P1-3：原先漏 -p，父目录不存在时静默降级 →
        # 暂存件一个没写却报 [done]/ok，下游会拷到上一批的旧坐标。
        r = subprocess.run(["gio", "mkdir", "-p", "%s/%s" % (parent_uri, name)],
                           capture_output=True, text=True, timeout=60)
    except Exception as e:
        print("[warn] 建目录异常 %s/%s: %s" % (parent_uri, name, e))
        return None
    if r.returncode == 0:
        print("[dir] 已创建 %s/%s" % (parent_uri, name))
        return "%s/%s" % (parent_uri, name)
    print("[warn] 目录创建失败 %s/%s: %s" % (parent_uri, name,
                                             (r.stderr or "").strip()))
    return None


def compute_new(old):
    """按确认算法把旧 json 换算成裁剪后坐标。返回 (new_dict, warns) 或 (None, [原因])。"""
    vs_raw = old.get("valid_segment") or []
    if not vs_raw:
        return None, ["旧 json 无 valid_segment，无法换算"]
    try:
        vs = sorted(({"start": int(s["start"]), "end": int(s["end"])}
                     for s in vs_raw), key=lambda d: d["start"])
    except (KeyError, TypeError, ValueError) as e:
        return None, ["valid_segment 解析失败: %s" % e]

    segs, cum = [], 0
    for s in vs:
        L = s["end"] - s["start"] + 1          # 闭区间：含首尾
        if L <= 0:
            return None, ["非法段 [%d,%d]（长度<=0）" % (s["start"], s["end"])]
        segs.append({"os": s["start"], "oe": s["end"],
                     "ns": cum, "ne": cum + L - 1, "len": L})
        cum += L
    new_total = cum

    def map_idx(x):
        for sg in segs:
            if sg["os"] <= x <= sg["oe"]:
                return x - sg["os"] + sg["ns"]
        return None

    warns = []
    new_vs = [{"start": sg["ns"], "end": sg["ne"]} for sg in segs]
    new_label = []
    for lb in old.get("label") or []:
        try:
            ls, le = int(lb["start"]), int(lb["end"])
        except (KeyError, TypeError, ValueError):
            warns.append("label 字段异常，跳过: %s" % lb)
            continue
        desc = lb.get("description", "")
        ns, ne = map_idx(ls), map_idx(le)
        if ns is None and ne is None:
            warns.append("label [%d,%d](%s) 完全在有效片段外 → 随裁剪移除" % (ls, le, desc))
            continue
        if ns is None or ne is None:
            for sg in segs:
                if (ns is None and sg["os"] <= le <= sg["oe"]) or \
                   (ne is None and sg["os"] <= ls <= sg["oe"]):
                    ns = sg["ns"] if ns is None else ns
                    ne = sg["ne"] if ne is None else ne
                    break
            warns.append("label [%d,%d](%s) 部分越界 → 夹到 [%s,%s]" % (ls, le, desc, ns, ne))
        new_label.append({"start": ns, "end": ne, "description": desc})

    new = dict(old)
    new["total_frames"] = new_total
    new["valid_segment"] = new_vs
    if "label" in old:
        new["label"] = new_label
    if new_vs and new_total != new_vs[-1]["end"] + 1:
        warns.append("自检失败 total=%d != 末段end+1=%d" % (new_total, new_vs[-1]["end"] + 1))
    return new, warns


def has_trim_backup(ep, bak_names):
    return any(ep in n for n in bak_names)


# 2026-10-13 修复 P1-2
def _name_in(name, names):
    """名字是否在【gio list 列举结果】里。names 为 None = 列举失败（故障），
    一律返回 False —— 宁可判成「不存在」也不做二次平移（后者会丢原始备份）。"""
    if not names:
        return False
    return name in names


def process(ep, doc, apply, bak_names, allow_untrimmed, out_dir_uri,
            stage_only=False, apply_staged=False, kf_names=None, stage_names=None):
    uri_dir = "%s/%s" % (SMB_KF, doc)
    uri = "%s/%s.json" % (uri_dir, ep)
    uri_bak = "%s/%s%s" % (uri_dir, ep, BAK_SUFFIX)
    uri_staged = ("%s/%s.json" % (out_dir_uri, ep)) if out_dir_uri else None
    # 2026-10-13 修复 P1-2：存在性判断改用目录列举（gio_cat 拉全文、timeout=60s，
    # SMB 一抖就超时→None→被当「不存在」→二次平移，多段 ep 静默错位且丢原始 .bak）。
    if kf_names is None:
        kf_names = set(gio_list(uri_dir) or [])
    if stage_names is None and out_dir_uri:
        stage_names = set(gio_list(out_dir_uri) or [])
    if not kf_names:
        print("[fail] %s: Keyframes 目录列举为空（SMB 故障或目录不存在）→ 不做任何平移，避免丢原始 json" % ep)
        return "fail"

    # ── 模式 C：把暂存件推进前端位 ────────────────────────────────
    if apply_staged:
        if _name_in(ep + BAK_SUFFIX, kf_names):
            print("[skip] %s: 已存在备份 %s%s → 视为已重生成，跳过" % (ep, ep, BAK_SUFFIX))
            return "skip"
        if not allow_untrimmed and not has_trim_backup(ep, bak_names):
            print("[skip] %s: .qc_trim_backup 无 .bak → 该 ep【未裁剪】，不推进"
                  "（先 trim；确知已裁可加 --allow-untrimmed）" % ep)
            return "skip"
        if uri_staged is None or not _name_in(ep + ".json", stage_names):
            print("[skip] %s: 暂存区无该文件 → 请先跑 --stage-only --apply" % ep)
            return "skip"
        print("[push] %s: 暂存件 → Keyframes/%s/%s.json" % (ep, doc, ep))
        if not apply:
            print("       （dry-run，未写盘。加 --apply 执行）")
            return "dry"
        if not gio_copy(uri, uri_bak):
            print("[fail] %s: 备份旧 json 失败，中止（原 json 未改动）" % ep)
            return "fail"
        if not gio_copy(uri_staged, uri):
            print("[fail] %s: 推进失败（原 json 已备份为 %s%s，可还原）" % (ep, ep, BAK_SUFFIX))
            return "fail"
        print("[done] %s: 暂存件已推进前端位，旧 json 备份 → %s%s" % (ep, ep, BAK_SUFFIX))
        return "ok"

    # ── 闸 B（其余模式通用）：已重生成过 → 不再平移 ────────────────
    if _name_in(ep + BAK_SUFFIX, kf_names):
        # 已重生成：绝不二次平移；仅 mode A 下补拷暂存件
        if apply and not stage_only and uri_staged and not _name_in(ep + ".json", stage_names):
            if gio_copy(uri, uri_staged):
                print("[补拷] %s: 暂存件已补齐（沿用已重生成的 json，未二次平移）" % ep)
                return "ok"
            print("[warn] %s: 暂存件补拷失败" % ep)
            return "fail"
        print("[skip] %s: 已存在备份 %s%s → 视为已重生成，跳过（重来请先还原备份）"
              % (ep, ep, BAK_SUFFIX))
        return "skip"

    # ── 闸 A：未裁剪（--stage-only 例外：暂存是裁剪前预演）────────
    if not stage_only and not allow_untrimmed and not has_trim_backup(ep, bak_names):
        print("[skip] %s: .qc_trim_backup 无对应 .bak → 该 ep【未裁剪】，"
              "跳过 regen（先 trim 再来；确知已裁可加 --allow-untrimmed）" % ep)
        return "skip"

    txt = gio_cat(uri)
    if txt is None:
        print("[skip] %s: 读不到 %s" % (ep, uri))
        return "fail"
    try:
        old = json.loads(txt)
    except Exception as e:
        print("[skip] %s: JSON 解析失败 %s" % (ep, e))
        return "fail"

    new, warns = compute_new(old)
    if new is None:
        print("[skip] %s: %s" % (ep, "; ".join(warns)))
        return "fail"

    print("[ep] %s" % ep)
    print("     旧 total=%s vs=%s" % (old.get("total_frames"), old.get("valid_segment")))
    print("     新 total=%s vs=%s" % (new["total_frames"], new["valid_segment"]))
    for w in warns:
        print("     [warn] %s" % w)
    if stage_only:
        print("     暂存 → quality_check/%s/%s.json（**不碰 Keyframes**）" % (doc, ep))
    else:
        print("     落点1(前端) Keyframes/%s/%s.json" % (doc, ep))
        if uri_staged:
            print("     落点2(暂存) quality_check/%s/%s.json" % (doc, ep))

    if not apply:
        print("     （dry-run，未写盘。加 --apply 执行）")
        return "dry"

    if stage_only:
        if uri_staged is None:
            print("[fail] %s: 暂存目录不可用" % ep)
            return "fail"
        tmp = os.path.join(tempfile.gettempdir(), "%s.regen.json" % ep)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=2)
        ok = gio_copy(tmp, uri_staged)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if not ok:
            # 2026-10-13 修复 P1-4 原先只 [warn] 然后 return ok，
            # 下游会从空的/旧的暂存区拷到交差落点 → 整批坐标错位且无报错。
            return "fail"
        print("[done] %s: 已暂存（Keyframes 未改动，等 trim 后可 --apply-staged）" % ep)
        return "ok"

    # 模式 A：两边都写
    tmp = os.path.join(tempfile.gettempdir(), "%s.regen.json" % ep)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(new, f, ensure_ascii=False, indent=2)
    if not gio_copy(uri, uri_bak):
        print("[fail] %s: 备份失败，中止（原 json 未改动）" % ep)
        os.unlink(tmp)
        return "fail"
    if not gio_copy(tmp, uri):
        print("[fail] %s: 写回 Keyframes 失败（原 json 已备份为 %s%s，可还原）"
              % (ep, ep, BAK_SUFFIX))
        os.unlink(tmp)
        return "fail"
    if uri_staged:
        if not gio_copy(tmp, uri_staged):
            print("[warn] %s: 暂存写入失败（落点1 已成功）" % ep)
        else:
            print("[done] %s: 已写回，旧 json 备份 → %s%s；暂存件 → quality_check/%s/%s.json"
                  % (ep, ep, BAK_SUFFIX, doc, ep))
    else:
        print("[done] %s: 已写回，旧 json 备份 → %s%s（暂存跳过）" % (ep, ep, BAK_SUFFIX))
    os.unlink(tmp)
    return "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ep", help="单个 episode_id")
    ap.add_argument("--doc", help="doc_id（整 doc 批量，或与 --ep 配合指定单 ep）")
    ap.add_argument("--apply", action="store_true",
                    help="全局写盘开关；不加即 dry-run 只打印")
    ap.add_argument("--stage-only", action="store_true",
                    help="只计算并把新 json 写入暂存区 quality_check/json/<doc>/，不碰 Keyframes")
    ap.add_argument("--apply-staged", action="store_true",
                    help="把暂存件推进前端读取位 Keyframes/<doc>/（先备份旧 json）")
    ap.add_argument("--allow-untrimmed", action="store_true",
                    help="绕过『已裁剪闸』（危险：对未裁剪文件平移坐标会错位）")
    args = ap.parse_args()

    if args.stage_only and args.apply_staged:
        ap.error("--stage-only 与 --apply-staged 不能同时用")
    if not args.ep and not args.doc:
        ap.error("需要 --ep 或 --doc")

    bak_names = gio_list(SMB_BAK)
    print(".qc_trim_backup 备份数=%d" % len(bak_names))

    if args.ep and args.doc:
        doc, eps = args.doc, [args.ep]
    elif args.doc:
        doc = args.doc
        names = gio_list("%s/%s" % (SMB_KF, doc))
        eps = [n[:-5] for n in names if n.endswith(".json")]
        print("doc %s 下 json 数=%d" % (doc, len(eps)))
    else:
        doc = None
        for d in gio_list(SMB_KF):
            d = d.rstrip("/")
            if not d:
                continue
            if "%s.json" % args.ep in gio_list("%s/%s" % (SMB_KF, d)):
                doc = d
                break
        if doc is None:
            print("[fail] 未在 Keyframes 下找到 %s.json" % args.ep)
            return
        eps = [args.ep]
        print("定位到 doc=%s" % doc)

    out_dir_uri = None
    if args.apply:
        out_dir_uri = ensure_dir(SMB_OUT, doc)
        if out_dir_uri is None:
            print("[warn] 暂存目录不可用")
    else:
        print("（dry-run：暂存目录将在 --apply 时创建：quality_check/%s/）" % doc)

    n_ok = n_skip = n_fail = 0
    for ep in eps:
        res = process(ep, doc, args.apply, bak_names, args.allow_untrimmed,
                      out_dir_uri, args.stage_only, args.apply_staged)
        if res in ("ok", "dry"):
            n_ok += 1
        elif res == "skip":
            n_skip += 1
        else:
            n_fail += 1
    mode = ("stage-only" if args.stage_only else
            "apply-staged" if args.apply_staged else "both")
    print("[汇总] 模式=%s 目标=%d 处理=%d 跳过=%d 失败=%d"
          % (mode, len(eps), n_ok, n_skip, n_fail))


if __name__ == "__main__":
    main()
