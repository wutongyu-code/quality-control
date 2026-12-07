"""回归测试：同一人用多个浏览器标签（各自独立 session、sid 不同）能否重复认领多段。

直接打 db 层，不依赖 Flask/WAL。跑法（在任一能 import config/db 的环境）：
    python test_dup_claim.py
退出码 0=全部通过；非 0=有断言失败。
"""
import sys
import json
import time
import tempfile
import pathlib

import qc_paths
qc_paths.ensure_qc_on_path()  # 健壮解析 multi_user_qc，不再硬编码已退役的 D:\Clone\robot-qc-main

import config
config.DB_PATH = pathlib.Path(tempfile.mktemp(suffix=".db"))  # 临时库，不碰真实数据

import db
db.init_db()

DOC = "TESTDOC"
slots = [{"episode_ids": [f"ep{i}"], "claimed_by": None, "claimed_name": None,
          "claimed_at": None, "last_qc_at": None, "expires_at": None}
         for i in range(4)]
with db.get_conn() as conn:
    conn.execute(
        "INSERT INTO task_assignments(doc_id,created_at,creator,n_allocated,k_slots,slots,active)"
        " VALUES(?,?,?,?,?,?,?)",
        (DOC, time.time(), "creator", 4, 4, json.dumps(slots, ensure_ascii=False), 1))
    conn.commit()


def show():
    return [s.get("claimed_name") for s in db.get_assignment(DOC)["slots"]]


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        raise SystemExit("断言失败: " + name)


print("初始 slots:", show())

# 1) 用户 g 在标签A(sidA) 认领 slot0
i1, e1 = db.claim_slot(DOC, "sidA", "g", slot_index=0)
check("g/sidA 认领 slot0 成功", i1 == 0 and e1 is None)
print("    ->", show())

# 2) 关键回归：同一用户 g 在标签B(sidB, 不同 session) 试图认领 slot1
i2, e2 = db.claim_slot(DOC, "sidB", "g", slot_index=1)
check("g/sidB 重复认领被拒 (already_claimed)", e2 == "already_claimed" and i2 == 0)
print("    ->", show())

# 3) 同一用户 g 不指定 slot 再认领 -> 仍应命中已持有的段
i3, e3 = db.claim_slot(DOC, "sidC", "g")
check("g/sidC 不指定段仍 already_claimed", e3 == "already_claimed" and i3 == 0)

# 4) 不同用户 h 可正常认领一个空闲段
i4, e4 = db.claim_slot(DOC, "sidD", "h")
check("h/sidD 认领空闲段成功", i4 is not None and e4 is None and i4 != 0)
print("    ->", show())

# 5) g 在标签B 释放（按 user_name 命中）应能释放自己持有的 slot0
r = db.release_user_slot(DOC, "sidB", "g")
check("g 跨标签释放命中 slot0", r == 0)
print("    ->", show())

# 6) 释放后 g 可重新认领任意空闲段
i5, e5 = db.claim_slot(DOC, "sidE", "g")
check("g 释放后可重新认领", e5 is None and i5 == 0)
print("最终:", show())

print("\n全部通过 ✅  多人并发下『同一人不可双占』")
