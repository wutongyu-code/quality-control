"""auto_judge.py — 自动判定规则：对明显不合格的 episode 自动标 fail。

只动「待判定」的 episode（label 为空），已有人工标注的不覆盖。
判定结果写入 annotations.json（user=auto-judge）+ 同步导出到 SMB outcome。

规则（优先级从高到低，命中即停）：
  R1 空数据     duration_s==0 或 num_frames==0          → fail
  R2 帧数过少   num_frames < AUTO_MIN_FRAMES(60)         → fail
  R3 采样率过低 hz < AUTO_MIN_HZ(20.0)                   → fail
  R4 时长不足   duration_s < 剔除异常长值后平均 × RATIO(0.5) → fail
  R6 时长过长   duration_s > MAX_DURATION_S(600)         → fail
  R5 无相机录像 预处理产物有 no_recording.txt             → fail

用法（服务器 SSH，cd ~/robot_qc/multi_user_qc）：
  python3 auto_judge.py --doc 20260821_AF3A-5_xxx        # 单文档
  python3 auto_judge.py --all                           # 全量
  python3 auto_judge.py --doc xxx --dry-run             # 预览不执行
"""
import sys, os, json, argparse, statistics
from pathlib import Path
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
from app import load_doc_episodes, load_annotations, save_annotations, _do_export, _episode_assets_dir


MIN_FRAMES = getattr(config, "AUTO_MIN_FRAMES", 60)
MIN_HZ = getattr(config, "AUTO_MIN_HZ", 20.0)
DURATION_RATIO = getattr(config, "AUTO_DURATION_RATIO", 0.5)
MAX_DURATION_S = getattr(config, "AUTO_MAX_DURATION_S", 600)


def _robust_avg_duration(eps):
    """剔除异常长的 episode 后算平均时长，供 R4 作基准。

    问题：个别 episode 时长异常大（如 7447s≈2小时，时间戳错误或录制未停），
    会把算术平均大幅拉高，导致 R4「时长 < 平均×0.5」阈值虚高，
    把正常短 episode（如 10s）全判 fail。

    解法：Tukey's fences（IQR 法）——upper = Q3 + 1.5*IQR，
    超过 upper 的视为异常长值剔除，再对剩余算均值。
    统计标准做法，自适应数据分布，无需手设阈值。
    """
    durs = sorted(e.get("duration_s", 0) or 0 for e in eps if e.get("duration_s", 0))
    if not durs:
        return 0.0
    n = len(durs)
    if n < 4:
        return float(statistics.mean(durs))
    q1 = durs[n // 4]
    q3 = durs[(3 * n) // 4]
    iqr = q3 - q1
    upper = q3 + 1.5 * iqr
    cleaned = [d for d in durs if d <= upper]
    return float(statistics.mean(cleaned)) if cleaned else float(statistics.median(durs))


def _judge_one(ep, avg_duration):
    """对单个 episode 跑规则，返回 (label, note) 或 None。命中即停。"""
    dur = ep.get("duration_s", 0) or 0
    nframes = ep.get("num_frames", 0) or 0
    hz = ep.get("hz", 0) or 0

    # R1 空数据
    if dur == 0 or nframes == 0:
        return ("fail", f"[R1]空数据: duration={dur}s, frames={nframes}")

    # R2 帧数过少
    if MIN_FRAMES > 0 and nframes < MIN_FRAMES:
        return ("fail", f"[R2]帧数过少: {nframes}帧 < 阈值{MIN_FRAMES}")

    # R3 采样率过低
    if MIN_HZ > 0 and hz < MIN_HZ:
        return ("fail", f"[R3]采样率过低: hz={hz} < 阈值{MIN_HZ}")

    # R4 时长不足（同文档平均的 ratio 以下）
    if DURATION_RATIO > 0 and avg_duration > 0 \
            and dur < avg_duration * DURATION_RATIO:
        pct = round(dur / avg_duration * 100, 1)
        return ("fail", f"[R4]时长不足: {round(dur,1)}s vs 平均{round(avg_duration,1)}s({pct}%)")

    # R6 时长过长（异常长，录制未停/时间戳错误，曾出现 7447s≈2h）
    if MAX_DURATION_S > 0 and dur > MAX_DURATION_S:
        return ("fail", f"[R6]时长过长: {round(dur,1)}s > 阈值{MAX_DURATION_S}s({round(MAX_DURATION_S/60,1)}min)")

    # R5 无相机录像（预处理产物有 no_recording.txt = 0 帧解码）
    ep_dir = _episode_assets_dir(ep)
    if ep_dir and ep_dir.exists():
        if (ep_dir / "no_recording.txt").exists():
            return ("fail", "[R5]无相机录像(0帧)")

    return None


def judge_doc(doc_id, dry_run=False):
    """对单个文档跑自动判定。

    返回 {"auto_failed":N, "skipped":N, "details":[...], "avg_duration":float, ...}
    """
    eps = load_doc_episodes(doc_id)
    if not eps:
        return {"auto_failed": 0, "skipped": 0, "details": [],
                "avg_duration": 0, "total_episodes": 0, "doc_id": doc_id,
                "dry_run": dry_run}

    # 算平均时长（IQR 剔除异常长值后再平均，避免个别 7000s 异常 episode 拉高均值）
    avg_duration = _robust_avg_duration(eps)

    store = {} if dry_run else load_annotations(doc_id)

    auto_failed = 0
    skipped = 0
    details = []
    export_ok = 0
    export_fail = 0

    for ep in eps:
        ep_id = ep.get("episode_id")
        if not ep_id:
            continue

        cur = store.get(ep_id, {})
        if cur.get("label"):
            skipped += 1
            continue

        result = _judge_one(ep, avg_duration)
        if not result:
            skipped += 1
            continue

        label, note = result

        if not dry_run:
            new_version = cur.get("version", 0) + 1
            store[ep_id] = {
                "label": label,
                "note": note,
                "version": new_version,
                "user": "auto-judge",
                "tagged_at": datetime.now().isoformat(),
            }
            # 同步导出到 SMB outcome（与人工标注同一函数，确保格式一致）
            try:
                _do_export(doc_id, ep_id, label, note, new_version, dict(ep, tagged_by="auto-judge"))
                export_ok += 1
            except Exception as e:
                export_fail += 1
                details.append({"episode_id": ep_id, "rule": note,
                                 "error": f"导出失败: {e}"})

        auto_failed += 1
        details.append({
            "episode_id": ep_id,
            "rule": note,
            "duration_s": round(ep.get("duration_s", 0) or 0, 3),
            "num_frames": ep.get("num_frames", 0),
            "hz": ep.get("hz", 0),
        })

    if not dry_run:
        save_annotations(doc_id, store)

    return {
        "auto_failed": auto_failed,
        "skipped": skipped,
        "details": details,
        "avg_duration": round(avg_duration, 3),
        "total_episodes": len(eps),
        "doc_id": doc_id,
        "dry_run": dry_run,
        "export_ok": export_ok,
        "export_fail": export_fail,
    }


def judge_all(dry_run=False):
    """遍历所有文档跑自动判定。"""
    docs_dir = config.DOCUMENTS_DIR
    if not docs_dir.exists():
        return {"docs_processed": 0, "total_auto_failed": 0,
                "details": {}, "dry_run": dry_run}

    total_failed = 0
    details = {}
    n_docs = 0

    for doc_dir in sorted(p for p in docs_dir.iterdir() if p.is_dir()):
        if not (doc_dir / "episodes.json").exists():
            continue
        n_docs += 1
        result = judge_doc(doc_dir.name, dry_run=dry_run)
        if result["auto_failed"]:
            details[doc_dir.name] = result
        total_failed += result["auto_failed"]

    return {
        "docs_processed": n_docs,
        "total_auto_failed": total_failed,
        "details": details,
        "dry_run": dry_run,
    }


def main():
    parser = argparse.ArgumentParser(description="自动判定不合格 episode")
    parser.add_argument("--doc", help="指定文档 ID")
    parser.add_argument("--all", action="store_true", help="全量处理所有文档")
    parser.add_argument("--dry-run", action="store_true", help="只预览不执行")
    args = parser.parse_args()

    if not args.doc and not args.all:
        parser.print_help()
        sys.exit(1)

    print(f"=== 自动判定规则 (dry_run={args.dry_run}) ===")
    print(f"  R1 空数据:     duration_s==0 或 num_frames==0")
    print(f"  R2 帧数过少:   num_frames < {MIN_FRAMES}")
    print(f"  R3 采样率过低: hz < {MIN_HZ}")
    print(f"  R4 时长不足:   duration_s < 平均 × {DURATION_RATIO}")
    print(f"  R6 时长过长:   duration_s > {MAX_DURATION_S}s({MAX_DURATION_S/60}min)")
    print(f"  R5 无相机录像: no_recording.txt 存在")
    print()

    if args.doc:
        result = judge_doc(args.doc, dry_run=args.dry_run)
        print(f"文档: {result['doc_id']}")
        print(f"  总 episode:  {result['total_episodes']}")
        print(f"  平均时长:    {result['avg_duration']}s")
        print(f"  自动 fail:   {result['auto_failed']}")
        print(f"  跳过(已标/不触发): {result['skipped']}")
        if not args.dry_run:
            print(f"  导出成功/失败: {result['export_ok']}/{result['export_fail']}")
        for d in result["details"][:30]:
            ep = d.get("episode_id", "?")
            rule = d.get("rule", d.get("error", "?"))
            print(f"    X  {ep}: {rule}")
        if len(result["details"]) > 30:
            print(f"    ... 还有 {len(result['details'])-30} 条")
    else:
        result = judge_all(dry_run=args.dry_run)
        print(f"文档总数:       {result['docs_processed']}")
        print(f"自动 fail 总数: {result['total_auto_failed']}")
        for doc_id, r in sorted(result["details"].items()):
            print(f"  {doc_id}: fail={r['auto_failed']}/{r['total_episodes']}"
                  f", avg={r['avg_duration']}s")

    print("\n完成。")


if __name__ == "__main__":
    main()
