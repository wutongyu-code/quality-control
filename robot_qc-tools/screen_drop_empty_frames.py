#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""screen_drop_empty_frames.py —— 源头筛查并丢弃「相机时间轴异常」ep（大D 2026-10-13 定规则）。

背景（实测根因）
    采集端偶发相机丢帧：某 ep 的 `camera/timestamp_ns` 出现一串 **0**，
    对应 `camera/left_picture` / `right_picture` 也是 0 字节真空。
    实测样本 robot_data_20261010_160630：f30~f35 共 6 帧 ts=0（6/287 = 2.1%）。
    - 关节侧**完好**（timestamp_ns 严格递增、joint_data 连续）→ 是采集端相机单路失败；
    - 但 mp4 重建时 `build_one` 对解码失败帧 `continue` 跳过 → 帧数 287→281，
      fps 被反推成 29.47，**视频与关节从该点起渐进错位 ~200ms**。

判定（大D 定：一律丢弃，不设容忍阈值）
    满足任一条即判为「脏包」，一律丢弃：
      A. `camera/timestamp_ns == 0` 的帧数 > 0（采集端相机丢帧，图像为 0 字节真空）
      B. 【2026-10-13 大D 追加】`camera/timestamp_ns` 非递增处数 > 0（同值重复或倒序）
         —— 实证 20261010_AF3A-5_approach_shelf 全量体检：682 个里 25 个有非递增
            （多为 1~2 处），其中 141226 / 142001 各因此导致 1 帧关节找不到近邻相机帧
            （偏差 31.9~33.2ms，超出 16.7ms 半帧容差）。
         —— 该判据与 A 同源：都是采集端相机时间轴异常，故同一套丢弃口径。
         —— ⚠️ 2026-10-13 那批的两个已确认【保留不删】（大D 决定：0.29% 单帧偏差
            不值得丢数据，且裁剪本身已把偏差从 37~76ms 降到 4.6~11ms）；
            本判据从【下一批数据】起生效。
    理由：宁可少一条数据，也不让视觉侧时间轴有洞的数据进训练集。

为什么必须放在【流水线最前面】
    脏数据留着，后面的裁剪(mp4 重建)都会白跑一遍（6 帧白解码），标注还基于空洞。
    故本脚本要在 `run_doc_pipeline.py` 裁剪之前跑。

丢弃动作（五处全清，不留残留）
    ① 源 HDF5 → **gio remove 物理删**（大D 明确要求，不可还原）
    ② episodes.json 索引 → 移除条目（先备份 .drop_empty.bak）
    ③ Keyframes/<doc>/<ep>.json → gio move 搬进 .qc_trash（**可还原**，标注是人工成果）
    ④ quality_check/json/<doc>/<ep>.json（暂存件）→ 物理删
    ⑤ quality_check/episodes/<doc>/hdf5/<ep>/（mp4 等产物）→ 逐文件删 + 删空目录

⚠️ 为何不直接用 drop_missing_episodes.py
    实测 2026-10-13：它的 `hdf5_exists()` 被 gvfs FUSE 缓存骗到，报
    「源 HDF5 确认不存在=0」（明明刚 gio remove 掉），随后 `ensure_dir` 抛异常崩溃。
    本脚本改为【先全量筛查、列出清单、--apply 才动手】，且索引/标注/暂存/产物
    四处都不依赖那个不可靠的 exists 判定。

安全机制
    - 默认 dry-run：只打印筛查结果与将执行的删除清单，**不动任何文件**
    - --apply 才真正删；--keep-index 可只删源、保留索引（默认会清索引）
    - 删除对象按白名单精确构造路径，不做模糊匹配
    - 索引改动前强制备份；Keyframes 标注只搬不删

用法（服务器，cwd=~/robot_qc/robot_qc-tools）
    python3 -u screen_drop_empty_frames.py --doc <doc_id>                 # 筛查(只读)
    python3 -u screen_drop_empty_frames.py --doc <doc_id> --apply         # 丢弃
    python3 -u screen_drop_empty_frames.py --doc <doc_id> --apply --keep-index
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

RUN_USER = "/run/user/1017"
GVFS = Path(f"{RUN_USER}/gvfs/smb-share:server=data.local,share=data/embodiment_data")
SMB_BASE = "smb://data.local/data/embodiment_data"
DOCS_ROOT = Path("/home/lijingjun/robot_qc/documents")
SOURCE_ROOTS = ["origin", "home_sampled", "pazhou", "data_1"]

ap = argparse.ArgumentParser()
ap.add_argument("--doc", required=True, help="doc_id")
ap.add_argument("--apply", action="store_true", help="真正丢弃；不加即 dry-run")
ap.add_argument("--keep-index", action="store_true",
                help="只删源与产物，保留 episodes.json 索引条目与 Keyframes 标注")
ap.add_argument("--no-products", action="store_true", help="跳过 mp4 等产物目录清理")
args = ap.parse_args()

DOC = args.doc
_K = 0


def gio(argv, timeout=300):
    try:
        r = subprocess.run(["gio"] + argv, capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return False, str(e)


def gio_list(uri):
    ok, out = gio(["list", uri])
    if not ok:
        return None
    return [x.strip() for x in out.splitlines() if x.strip()]


# ══════════════════════ ① 筛查 ══════════════════════
print("[模式] %s" % ("APPLY 丢弃" if args.apply else "DRY-RUN 仅筛查"))
epi_path = DOCS_ROOT / DOC / "episodes.json"
if not epi_path.exists():
    sys.exit("[fail] 找不到索引 %s" % epi_path)
idx_doc = json.loads(epi_path.read_text(encoding="utf-8"))
eps = idx_doc["episodes"] if isinstance(idx_doc, dict) else idx_doc
print("[索引] episodes.json 条目数=%d" % len(eps))

# 用索引里的 _h5_root/_h5_rel 定位源（权威来源，不猜源根）
targets = []
for e in eps:
    ep = e.get("episode_id")
    root, rel = e.get("_h5_root"), e.get("_h5_rel")
    if ep and root and rel:
        targets.append((ep, root, rel))

    print("[筛查] 逐个检查 camera/timestamp_ns …")
    print("        判据A: 有 ts==0 的帧（相机丢帧/空帧）")
    print("        判据B: 有非递增处（同值重复或倒序）—— 2026-10-13 大D 追加")
    print("        （逐文件经 gvfs 打开，682 个约 5~10 分钟，耐心等）")
    bad = []          # [(ep, root, rel, 原因, n_zero, n_total)]
    errs = []
    t0 = time.time()
    n_checked = 0
    for ep, root, rel in targets:
        h5 = GVFS / root / rel
        try:
            import h5py
            import numpy as np
            with h5py.File(str(h5), "r") as f:
                ts = f["camera/timestamp_ns"][()].astype("int64")
            n_total = len(ts)
            z = int((ts == 0).sum())
            # 判据B：排除 0 值后再查非递增（0 值本身已由判据A 覆盖）
            good = ts[ts > 0]
            nb = int((np.diff(good) <= 0).sum()) if len(good) >= 2 else 0
            n_checked += 1
            if z or nb:
                reasons = []
                if z:
                    reasons.append("空帧=%d" % z)
                if nb:
                    reasons.append("非递增=%d" % nb)
                bad.append((ep, root, rel, "+".join(reasons), z, n_total))
                print("   [脏包] %s  %s / 共%d帧" % (ep, "+".join(reasons), n_total))
        except FileNotFoundError:
            errs.append((ep, "源不存在（可能已删）"))
        except Exception as e:
            errs.append((ep, "%s: %s" % (type(e).__name__, e)))

print("\n[筛查汇总] 检查=%d 脏包=%d 读取异常=%d  用时=%.1f 分"
      % (n_checked, len(bad), len(errs), (time.time() - t0) / 60))
for ep, msg in errs[:10]:
    print("   [ERR] %s  %s" % (ep, msg))
if not bad:
    print("→ 无脏包，无需丢弃。")
    sys.exit(0)

# ══════════════════════ ② 将执行的动作清单 ══════════════════════
KF = SMB_BASE + "/quality_check/Keyframes/" + DOC
TRASH = SMB_BASE + "/quality_check/.qc_trash/Keyframes_" + DOC
STAGE = GVFS / "quality_check" / "json" / DOC
EPISODES = SMB_BASE + "/quality_check/episodes/" + DOC + "/hdf5"

print("\n" + "=" * 62)
print("将丢弃 %d 个脏包 ep，五个动作：" % len(bad))
for ep, root, rel, reason, z, tot in bad:
    print("  · %s  %s（共%d帧）" % (ep, reason, tot))
print("  ① 源 HDF5           → gio remove（物理删，不可还原）")
print("  ② episodes.json 索引 → 移除条目（先备份 %s.drop_empty.bak）"
      % epi_path.name)
print("  ③ Keyframes 标注    → gio move 进 .qc_trash（可还原）")
print("  ④ 暂存 json          → gio remove（物理删）")
if not args.no_products:
    print("  ⑤ mp4 等产物目录    → 逐文件 gio remove + 删空目录")
print("=" * 62)

if not args.apply:
    print("（dry-run，未做任何改动；确认无误加 --apply）")
    sys.exit(0)

# ══════════════════════ ③ 执行丢弃 ══════════════════════
if args.keep_index:
    print("[模式] --keep-index：保留索引与标注，只删源与产物")

n_src = n_kf = n_st = n_pd = 0
fail = []

for ep, root, rel, reason, z, tot in bad:
    # ① 源 HDF5（物理删）
    ok, msg = gio(["remove", str(GVFS / root / rel)])
    if ok:
        n_src += 1
    else:
        fail.append("%s 源删除失败: %s" % (ep, msg.strip()[:60]))

    if args.keep_index:
        continue

    # ③ Keyframes 标注 → .qc_trash（可还原）
    gio(["mkdir", "-p", TRASH])
    ok, msg = gio(["move", "%s/%s.json" % (KF, ep), TRASH])
    if ok:
        n_kf += 1
    else:
        fail.append("%s 标注搬移失败: %s" % (ep, msg.strip()[:60]))

    # ④ 暂存 json（物理删）
    ok, _ = gio(["remove", "%s/%s.json" % (STAGE, ep)])
    if ok:
        n_st += 1

# ══════════════════════ ④ 改索引（备份后写回）══════════════════════
if not args.keep_index:
    bak = Path(str(epi_path) + ".drop_empty.bak")
    bak.write_text(epi_path.read_text(encoding="utf-8"), encoding="utf-8")
    drop_ids = {b[0] for b in bad}
    kept = [e for e in eps if e.get("episode_id") not in drop_ids]
    if isinstance(idx_doc, dict):
        idx_doc["episodes"] = kept
    else:
        idx_doc = kept
    epi_path.write_text(json.dumps(idx_doc, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print("\n[索引] %d -> %d（备份 %s）" % (len(eps), len(kept), bak.name))

# ══════════════════════ ⑤ 清 mp4 等产物 ══════════════════════
if not args.no_products:
    for ep, root, rel, reason, z, tot in bad:
        d = "%s/%s" % (EPISODES, ep)
        names = gio_list(d)
        if names is None:
            continue
        for nm in names:
            ok, _ = gio(["remove", "%s/%s" % (d, nm)])
            if ok:
                n_pd += 1
        ok, _ = gio(["remove", d])          # 删空目录（gio remove 不支持 -r）
        if ok:
            n_pd += 1

print("\n" + "=" * 62)
print("[丢弃汇总] 源删=%d 标注搬移=%d 暂存删=%d 产物清理=%d"
      % (n_src, n_kf, n_st, n_pd))
if fail:
    print("[失败 %d 条]" % len(fail))
    for x in fail:
        print("    - %s" % x)
else:
    print("✅ 全部成功")
print("=" * 62)
print("后续收尾（必须做，否则交差落点会留幽灵）：")
print("  cd ~/robot_qc/robot_qc-tools")
print("  python3 -u copy_to_label_inject.py %s --apply" % DOC)
print("  验证四数：源HDF5 == Keyframes == 索引条目 == 暂存json == label_inject")
