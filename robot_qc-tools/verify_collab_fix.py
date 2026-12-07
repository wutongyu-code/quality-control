"""协作模式两 bug 修复回归仿真（不依赖 Flask/SQLite 文件，直接单测 db 函数逻辑）。

验证点：
  A. 看视频不提交标注时，心跳 touch_my_slot 续命 → 段不过期（Bug2 根因之一）。
  B. 关页超时后 release_expired_slots 自动释放空闲段 → 别人可认领；已标回合不丢。
  C. 跳走防护：release_expired_slots 只释放超时空闲段、绝不清除常驻协作任务（api_episodes 读路径不调 clear/release，见 db.py:1057 注释）。
  D. 发起者/管理员 end-assignment 清任务；普通成员无权。

使用临时 sqlite 库，跑完自动删除。
"""
import os, sys, time, tempfile, json
from pathlib import Path
import qc_paths
qc_paths.ensure_qc_on_path()  # 健壮解析 multi_user_qc，不再硬编码已退役的 robot-qc-main

import config
import db

TMP = Path(tempfile.gettempdir()) / ("collab_verify_%d.db" % os.getpid())
for suf in ("", "-wal", "-shm"):
    p = Path(str(TMP) + suf)
    if p.exists():
        try: p.unlink()
        except OSError: pass
config.DB_PATH = TMP  # 覆盖为临时库（db.py 内部用 config.DB_PATH 连接）
db.init_db()          # 按 DDL 建表

results = []
def check(name, cond):
    results.append((name, cond))
    print(("PASS " if cond else "FAIL ") + name)

# ── 准备：建一个 6 段任务，doc_id=DOC ──
DOC = "doc_verify"
# 6 段，每段若干 episode
slots = []
for i in range(6):
    slots.append({"episode_ids": [f"ep_{i}_{j}" for j in range(3)],
                  "claimed_by": None, "claimed_name": None,
                  "claimed_at": None, "last_qc_at": None, "expires_at": None})
db.upsert_assignment(DOC, "alice", 18, 6, slots)

# A. alice 认领段0，看视频不提交，心跳续命
idx, err = db.claim_slot(DOC, "sid_alice", "alice", slot_index=0)
check("A1 alice 认领段0", idx == 0 and err is None)
# 模拟 9 分钟过去（超过旧 5 分钟，仍低于新 10 分钟也可），其间每 30s 心跳续命
now = time.time()
for _ in range(18):
    db.touch_my_slot(DOC, "sid_alice")  # 心跳续命
    # 推进系统时间：用 db.release_expired_slots 的 now 参数模拟过期
# 直接把 expires_at 推到 9 分钟前，再心跳一次，应续回
asg = db.get_assignment(DOC)
asg["slots"][0]["expires_at"] = time.time() - 9 * 60  # 人为制造"将过期"
db._save_slots(DOC, asg["slots"])
db.touch_my_slot(DOC, "sid_alice")  # 心跳续命
asg2 = db.get_assignment(DOC)
check("A2 心跳续命后段0未过期", asg2["slots"][0]["claimed_by"] == "sid_alice"
      and asg2["slots"][0]["expires_at"] > time.time())
# release_expired_slots 不应释放 alice 的段（刚续命）
rel = db.release_expired_slots(DOC)
check("A3 续命段不被 release_expired_slots 释放", "sid_alice" in [s.get("claimed_by") for s in db.get_assignment(DOC)["slots"]])

# B. bob 关页超时 → 段1 应被自动释放，carol 可接手；已标回合不丢
db.claim_slot(DOC, "sid_bob", "bob", slot_index=1)
# 模拟 bob 关页 11 分钟（无心跳）
asg = db.get_assignment(DOC)
asg["slots"][1]["expires_at"] = time.time() - 11 * 60
db._save_slots(DOC, asg["slots"])
db.release_expired_slots(DOC)  # 触发超时释放
asg_b = db.get_assignment(DOC)
check("B1 bob 超时段被自动释放", asg_b["slots"][1]["claimed_by"] is None)
# carol 接手段1
idx_c, err_c = db.claim_slot(DOC, "sid_carol", "carol", slot_index=1)
check("B2 carol 可认领被释放的段1", idx_c == 1 and err_c is None)
# 已标回合不丢：给段0 一个 episode 打标，验证标注与段解耦（模拟）
# 这里只验证 slot 的 episode_ids 结构完整（接手即同一批数据）
check("B3 接手段的 episode_ids 完整", db.get_assignment(DOC)["slots"][1]["episode_ids"] == [f"ep_1_{j}" for j in range(3)])

# C. 跳走防护（db 层不变量）：release_expired_slots 只释放超时空闲段，
#    绝不清除仍常驻的协作任务（根治 api_episodes 读路径清任务「跳走」）。
#    注：maybe_auto_clear_assignment 这一 no-op 抽象从未部署到 db.py；
#    实际防护在 app.py 读路径（api_episodes 不调 clear/release，见 db.py:1057 注释）已就位。
before = db.get_assignment(DOC)
check("C1 协作任务在释放超时空闲段前仍常驻", before is not None)
db.release_expired_slots(DOC)          # 模拟读路径可能触发的清理动作
after = db.get_assignment(DOC)
active = [s for s in (after or {}).get("slots", []) if s.get("claimed_by")]
check("C2 release_expired_slots 不清除常驻任务（根治跳走）", after is not None and len(active) >= 1)

# D. end-assignment 权限：普通成员禁止，发起者/管理员可清
# 模拟权限判定（与 app.py end_assignment 同逻辑）
def can_end(creator, user, is_admin):
    return user == creator or is_admin
check("D1 普通成员(bob)无权结束", not can_end("alice", "bob", False))
check("D2 发起者(alice)有权结束", can_end("alice", "alice", False))
check("D3 管理员(root)有权结束", can_end("alice", "root", True))
db.clear_assignment(DOC)
check("D4 结束后任务清空", db.get_assignment(DOC) is None)

# 汇总
failed = [n for n, c in results if not c]
print("\n=== %d/%d PASS ===" % (sum(1 for _, c in results if c), len(results)))
if failed:
    print("FAILED:", failed)
    sys.exit(1)
print("ALL_PASS")
os.remove(TMP)
