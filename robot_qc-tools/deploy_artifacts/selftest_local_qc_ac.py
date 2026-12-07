# -*- coding: utf-8 -*-
"""沙箱自测：对测试副本跑补丁，核验 ① 替换成功 ② removed chars==0 ③ JS 语法(node --check)"""
import sys, pathlib, subprocess, tempfile, os, shutil

HERE = pathlib.Path(__file__).parent
SRC  = pathlib.Path(r"D:\quality_control\frontend\local_qc.html")
TEST = HERE / "_test_local_qc.html"
PATCH = HERE / "patch_local_qc_ac.py"
NODE = r"C:\Users\lenovo\.workbuddy\binaries\node\versions\22.22.2-3\node.exe"

def run(cmd):
    print("+", " ".join(map(str, cmd)))
    r = subprocess.run(cmd, capture_output=True, text=True)
    print(r.stdout)
    if r.stderr: print(r.stderr)
    return r

# 1) 复制只读原文件 -> 可写测试副本
shutil.copy2(SRC, TEST)
print("copied original ->", TEST)

# 2) 跑补丁（argv[1] = 测试副本）
r = run([sys.executable, str(PATCH), str(TEST)])
assert r.returncode == 0, "patch 返回非0"

# 3) diff 验无删除：比对 TEST 与 TEST.bak
import difflib
before = (TEST.with_suffix(TEST.suffix + ".bak")).read_text(encoding="utf-8")
after  = TEST.read_text(encoding="utf-8")
diff = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="")
removed = sum(1 for l in diff if l.startswith("-") and not l.startswith("---"))
print("removed lines:", removed)
assert removed == 0, "存在删除行，补丁非纯增量！"

# 4) 提取 <script> 块拼合，node --check
html = after
import re
blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
js = "\n;\n".join(blocks)
tmp = HERE / "_extracted.js"
tmp.write_text(js, encoding="utf-8")
r2 = run([NODE, "--check", str(tmp)])
assert r2.returncode == 0, "node --check 失败"
print("node --check: PASS")

# 5) 关键新增点 grep 核验
checks = {
    "renderCollabPanel 定义": html.count("async function renderCollabPanel()"),
    "collabPanel DOM":       html.count('id="collabPanel"'),
    "A 跳页 goPage(S.page+1)": html.count("goPage(S.page + 1);"),
    "C 调用 renderCollabPanel": html.count("renderCollabPanel();"),
    "旧 A 行为仍在(via S.exported)": html.count("S.exported=true;"),
}
for k, v in checks.items():
    print(f"  [check] {k} = {v}")
assert checks["renderCollabPanel 定义"] == 1
assert checks["collabPanel DOM"] >= 1
assert checks["A 跳页 goPage(S.page+1)"] == 1
assert checks["C 调用 renderCollabPanel"] >= 2   # loadEpisodes + openDocument

print("\n=== SELFTEST PASS ===")
