#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
robot_qc 新数据一键导入（自服务版，watchdog 友好）
===================================================
用途：把放在服务器 NAS 上的新采集数据，纳入 8000 质检平台并生成关节/视频产物。
      以后新增数据，自己跑这条脚本即可，不用每次问小y。

执行环境：服务器 SSH (lijingjun@192.168.20.62)
放置位置：/home/lijingjun/robot_qc/multi_user_qc/import_new_data.py
（脚本靠 HERE 定位，放哪都能跑；run.sh / build_episodes.py 在相邻目录）

────────────────────────────────────────────────────────
设计要点（为什么不用重启 gunicorn）：
  - /api/documents 每次请求都实时读 documents/index.json（app.py:537），
    不进内存缓存。所以「RESCAN=1 重扫」写完 index.json 后，浏览器刷新即见新文档。
  - 服务器由 watchdog.sh 守护 gunicorn：pkill 后它会在 ≤10s 自动拉起。
    本脚本【不自起 gunicorn】，避免与 watchdog 双活抢 8000 端口。
  - 生成产物（视频/关节）也是 Web 端按需从磁盘读，无需重启。

────────────────────────────────────────────────────────
常见三种情况：
────────────────────────────────────────────────────────
1) 新数据在【已登记源根】下（origin / home_sampled / pazhou …），只是多了新文档
   → 只需：生成产物 + 重扫注册
   python3 import_new_data.py --rescan

2) 新数据在一个【全新的源根目录】（如 embodiment_data/新目录）
   → 自动把该目录登记为源根，再生成产物 + 重扫注册：
   python3 import_new_data.py --new-root /run/user/$(id - u)/gvfs/smb-share:server=data.local,share=data/embodiment_data/新目录名

3) 只想生成关节+视频（数据已注册、服务在跑，之前没出视频）
   python3 import_new_data.py --build-only [--doc DOC_ID]

可选参数：
  --doc DOC_ID     只处理某文档（生成产物时限定，省时间）；省略=全量
  --joint-only     只产关节+时间戳 txt，跳过视频编解码（秒级，先看数据）
  --no-build       只做"注册"，暂不生成关节/视频（数据大、想稍后跑）
  --restart        注册完成后 pkill gunicorn，让 watchdog 立刻重载（可选；
                   因 index 实时读，通常不必加；加了这个就是强制刷新）
  --full           强制全量 RESCAN（扫描所有源根全部 HDF5，慢）；默认已改为
                   增量模式：只扫新增/变动文档，未变动文档跳过（省去全量重开 HDF5）
  -h / --help      看帮助

────────────────────────────────────────────────────────
安全说明：
  - 改 config.py（仅 --new-root 时）会先打印将要插入的内容，需你按 Enter 确认。
  - 生成产物在后台跑（nohup），跑完看日志尾部统计。
"""
import sys, os, subprocess, argparse, time, json
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import config  # 仅用于读 DOC_SOURCE_ROOTS（--new-root 时显示用）

REPO = HERE.parent  # /home/lijingjun/robot_qc
DOCS_DIR = config.DOCUMENTS_DIR
BUILD_LOG = "/tmp/build_import.log"
SCAN_LOG = "/tmp/scan_import.log"

# 大D 2026-10-09：origin 源根这批数据（20260721~20260729 等 7 个文档）已完成质检，
# 之后增量/全量导入均不再扫描该根，省去每次全量重开 HDF5 的开销。
# 若日后 origin 又有新数据要导入：把下面集合里的 "origin" 去掉即可恢复。
SKIP_SOURCE_ROOTS = {"origin"}


def current_roots():
    return [str(Path(p)) for _, p in config.DOC_SOURCE_ROOTS]


def patch_config(new_root: str):
    """把新源根加进 config.py（若尚未登记）。插在 SMB_QUALITY_CHECK 定义之前。"""
    p = HERE / "config.py"
    s = p.read_text(encoding="utf-8")
    if new_root in s:
        print("  config.py 已含该根，跳过补丁。")
        return
    # 稳定锚点：SMB_QUALITY_CHECK 定义行（全文件唯一，不受 pazhou 等插入影响）
    anchor = 'SMB_QUALITY_CHECK = os.environ.get('
    if anchor not in s:
        print("ERROR: config.py 锚点未找到，请手动加该源根。"); sys.exit(1)
    name = Path(new_root).name
    add = (f'\n'
           f'# 导入脚本追加的源根（{name}）\n'
           f'if Path(r"{new_root}") != SMB_ORIGIN and Path(r"{new_root}").exists():\n'
           f'    DOC_SOURCE_ROOTS.append(("{name}", Path(r"{new_root}")))\n')
    print("  将向 config.py 插入：")
    print("  " + add.strip())
    input("  按 Enter 确认写入（Ctrl-C 取消）: ")
    # 在锚点前插入（锚点行保留）
    s = s.replace(anchor, add + anchor, 1)
    p.write_text(s, encoding="utf-8")
    # 冒烟：新进程重新 import，确认能解析
    subprocess.run(
        [sys.executable, "-c",
         "import importlib,config; importlib.reload(config); "
         "print('OK DOC_SOURCE_ROOTS =', config.DOC_SOURCE_ROOTS)"],
        cwd=str(HERE), check=True)


def run_build(doc=None, joint_only=False, no_build=False):
    if no_build:
        print("== 跳过产物生成（--no-build）==")
        return
    cmd = [sys.executable, "build_episodes.py", "--all"]
    if joint_only:
        cmd.append("--joint-only")
    if doc:
        cmd += ["--doc", doc]
    log = BUILD_LOG
    print(f"== 后台生成关节+视频（日志 {log}）==")
    print("  命令: " + " ".join(cmd))
    # 列表式调用 + 文件重定向，避免 shell=True 带来的命令注入面（doc 等参数不再经 shell 解析）
    with open(log, "w", encoding="utf-8") as _lf:
        subprocess.Popen(
            cmd,
            cwd=str(HERE), stdout=_lf, stderr=subprocess.STDOUT,
        )
    print(f"  已启动；跑完看 `tail -n 5 {log}`，结尾应有 ok=N skipped=Y failed=Z")
    print("  若只想先验证数据通路，可加 --doc DOC_ID 只跑一个文档。")


def prewarm_doc_videos(doc_id):
    """导入后把该文档所有 episode 入队 worker 后台按序编译（与平台 prewarm_videos 端点同机制）。

    仅在 --no-build（只注册、不跑 build_episodes）时调用，避免与 build_episodes 双写同一 mp4 竞态；
    已 done 的 episode 入队为幂等 no-op。"""
    try:
        from app import load_doc_episodes
        import db
        eps = load_doc_episodes(doc_id)
        n = 0
        for ep in eps:
            db.enqueue_video_encode(doc_id, ep.get("episode_id"))
            n += 1
        print(f"  已为导入文档 {doc_id} 入队 {n} 条视频编码任务（worker 后台按序编译）")
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] 导入后预热情失败(忽略): {e}")


def run_register():
    """RESCAN=1 重扫全部源根，重写 index.json / episodes.json（前台，必须跑完）。"""
    print("== RESCAN=1 重扫注册（前台，写 index.json）==")
    env = {**os.environ, "RESCAN": "1"}
    if SKIP_SOURCE_ROOTS:
        env["QC_SKIP_SOURCE_ROOTS"] = ",".join(sorted(SKIP_SOURCE_ROOTS))
        print(f"  全量重扫将跳过源根: {', '.join(sorted(SKIP_SOURCE_ROOTS))}（数据已完成，不再扫描）")
    r = subprocess.run(
        [sys.executable, "scan_document_dirs.py"],
        cwd=str(HERE), env=env,
    )
    if r.returncode != 0:
        print("ERROR: 重扫失败，请检查上面日志。")
        sys.exit(1)
    print(f"  重扫完成，日志: {SCAN_LOG}（若另开终端可 tail -f {SCAN_LOG}）")


def run_register_incremental(doc=None):
    """增量注册（快）：只处理 index.json 中【不存在】或【HDF5 文件数变化】的文档，
    跳过未变动文档，避免逐个重开 HDF5 的全量开销（gvfs 上最慢的一步）。
    复用 scan_document_dirs 的逐文档函数：_iter_doc_dirs / find_hdf5_files /
    extract_episode_from_hdf5 / ensure_doc_workspace / _is_our_scan / _root_available。
    doc=DOC_ID 时只处理该文档（配合 --doc 限定，进一步省时间）。
    跳过判据用 HDF5 文件数 n_h5（不受本脚本写 episodes.json 改 mtime 的影响）；
    首跑对【已扫过】文档从既有 episodes.json 条数反推基准，免重开 HDF5。"""
    import scan_document_dirs as sd
    print("== 增量重扫注册（只扫新增/变动文档，跳过未变动）==")
    DOCS = config.DOCUMENTS_DIR
    idx_path = DOCS / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.exists() else {"documents": []}
    docs = idx.setdefault("documents", [])
    existing = {d.get("doc_id"): d for d in docs}

    raw_roots = [(name, Path(p)) for name, p in config.DOC_SOURCE_ROOTS]
    roots = [(n, p) for n, p in raw_roots
             if n not in SKIP_SOURCE_ROOTS and sd._root_available(p)]
    _skipped_roots = [n for n, _ in raw_roots if n in SKIP_SOURCE_ROOTS]
    if _skipped_roots:
        print(f"  已跳过源根: {', '.join(_skipped_roots)}（数据已完成，不再扫描）")
    if not roots:
        print("WARN: 所有源根均不可用（SMB 未挂载？），跳过增量注册。")
        return

    seen = set()
    changed = 0
    for root_name, root_path in roots:
        for p in sd._iter_doc_dirs(root_path):
            if p.name in seen:
                continue
            seen.add(p.name)
            if doc and p.name != doc:
                continue  # --doc 限定：只处理指定文档
            # AF2A-1 跳过（与 scanner 一致，按型号段精确匹配，避免误伤 AF2A-11）
            _parts = p.name.split("_")
            _model = _parts[1] if len(_parts) > 1 else ""
            if _model == "AF2A-1":
                continue
            # 廉价列目录数 HDF5（rglob 只枚举目录项，不打开文件）
            files = sd.find_hdf5_files(root_path, p)
            n_h5 = len(files)
            if not n_h5:
                continue
            prev = existing.get(p.name)
            ep_path = DOCS / p.name / "episodes.json"
            # legacy 保护：已有 episodes.json 且非本扫描器生成 → 保留，不重扫
            if ep_path.exists() and not sd._is_our_scan(ep_path):
                if prev is None:
                    # 异常态补登记：保留旧 episodes.json，仅登记到 index 避免文档消失
                    try:
                        ex = json.loads(ep_path.read_text(encoding="utf-8")).get("episodes", [])
                    except Exception:
                        ex = []
                    if ex:
                        docs.append({"doc_id": p.name, "n_episodes": len(ex),
                                     "origin_path": str(p), "updated_at": datetime.now().isoformat(),
                                     "source": "legacy"})
                        changed += 1
                continue
            # 判定是否未变动：当前 HDF5 数 == 上次记录的 HDF5 数
            prev_n_h5 = None
            if prev is not None and isinstance(prev.get("n_h5"), int):
                prev_n_h5 = prev["n_h5"]
            elif prev is not None and ep_path.exists() and sd._is_our_scan(ep_path):
                # 首次增量：从已有 episodes.json 条数反推基准（每条 episode 对应一个 hdf5）
                try:
                    prev_n_h5 = len(json.loads(ep_path.read_text(encoding="utf-8")).get("episodes", []))
                except Exception:
                    prev_n_h5 = None
            if (prev_n_h5 is not None and prev_n_h5 == n_h5
                    and ep_path.exists() and sd._is_our_scan(ep_path)):
                continue  # 未变动且 episodes.json 完好 → 跳过（省去全量 HDF5 重开）
            # 新增或 HDF5 数变化 → 抽元数据
            eps = []
            for epid, rel, _abs in files:
                rec = sd.extract_episode_from_hdf5(p.name, rel, root_name)
                if rec:
                    eps.append(rec)
            if not eps:
                continue
            eps.sort(key=lambda r: (r["start_time"] or "", r["episode_id"] or ""))
            sd.ensure_doc_workspace(p.name)
            ep_path.parent.mkdir(parents=True, exist_ok=True)
            ep_path.write_text(
                json.dumps({"_source": "hdf5_scan", "doc_id": p.name, "episodes": eps},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
            entry = {"doc_id": p.name, "n_episodes": len(eps), "n_h5": n_h5,
                     "origin_path": str(p), "updated_at": datetime.now().isoformat(), "source": "hdf5"}
            for d in docs:
                if d.get("doc_id") == p.name:
                    d.update(entry); break
            else:
                docs.append(entry)
            changed += 1
            print(f"  文档 {p.name}: 扫描 {len(eps)} 条 episode（{n_h5} 个 HDF5）")
    idx["scanned_at"] = datetime.now().isoformat()
    idx_path.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"增量注册完成：新增/更新 {changed} 个文档；未变动文档已跳过，省去全量 HDF5 重开。")
    print(f"  日志: {SCAN_LOG}")



def maybe_restart():
    """可选：pkill gunicorn，让 watchdog 在 ≤10s 内自动拉起（读最新 index.json）。"""
    print("== 通知 watchdog 重载（pkill gunicorn，watchdog 自愈）==")
    subprocess.run(["pkill", "-f", "gunicorn"])
    print("  已发信号；watchdog 会在 ≤10s 自动重启 gunicorn 并读最新 index.json。")
    print("  若 >30s 仍 curl 8000 返 000，手动：setsid bash multi_user_qc/run.sh > /tmp/qc.log 2>&1 &")


def show_status():
    print("\n===== 闭环核对 =====")
    print(f"  文档总数: python3 -c \"import json;d=json.load(open(r'{DOCS_DIR}/index.json'));print(len(d['documents']))\"")
    print(f"  健康检查: curl -s http://127.0.0.1:8000/api/health")
    print(f"  产物日志: tail -n 5 {BUILD_LOG}")
    print("  浏览器刷新 http://192.168.20.62:8000/ 核对文档是否齐全")


def main():
    ap = argparse.ArgumentParser(description="robot_qc 新数据一键导入（自服务版）")
    ap.add_argument("--rescan", action="store_true", help="重扫已登记源根下的新文档")
    ap.add_argument("--new-root", help="全新源根目录（如 embodiment_data/新目录），自动登记")
    ap.add_argument("--doc", help="只处理某文档（生成产物时限定）")
    ap.add_argument("--joint-only", action="store_true", help="只产关节+时间戳，跳过视频编解码")
    ap.add_argument("--no-build", action="store_true", help="只注册，暂不生成产物")
    ap.add_argument("--build-only", action="store_true", help="只生成产物（假设已注册）")
    ap.add_argument("--restart", action="store_true", help="注册后 pkill gunicorn 让 watchdog 重载")
    ap.add_argument("--full", action="store_true",
                    help="强制全量 RESCAN（旧行为，扫所有源根所有 HDF5；已停用根 origin 除外）；省略=默认增量（只扫新增/变动文档）")
    a = ap.parse_args()

    if a.build_only:
        run_build(a.doc, a.joint_only, a.no_build)
        show_status()
        return

    new_root = str(Path(a.new_root)) if a.new_root else None
    if new_root:
        if new_root not in current_roots():
            print(f"[新源根] {new_root}")
            patch_config(new_root)
        else:
            print("该根已登记，按 --rescan 处理新文档。")
    elif not a.rescan:
        print("未指定 --new-root 也未指定 --rescan → 默认走 --rescan（注册已存在根下的新文档）。")
        a.rescan = True

    # 1) 生成产物（后台，可与重扫并行；重扫不依赖产物）
    run_build(a.doc, a.joint_only, a.no_build)
    # 2) 注册（默认增量：只扫新增/变动文档，跳过未变动；--full 走旧全量 RESCAN）
    if a.full:
        run_register()
    else:
        run_register_incremental(doc=a.doc)
    # 2.5) 仅注册模式：交给 worker 后台按序补编视频（避免与 build_episodes 双写竞态）
    if a.no_build and a.doc:
        prewarm_doc_videos(a.doc)
    # 3) 可选强制重载
    if a.restart:
        maybe_restart()
    show_status()
    print("\n完成。如需把标注结果补进老板汇总(outcome)，见 robot-qc-reexport-outcome skill。")


if __name__ == "__main__":
    main()
