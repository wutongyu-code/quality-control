import pathlib, ast, shutil, time

SRC = pathlib.Path("/home/lijingjun/robot_qc/multi_user_qc/build_episodes.py")
bak = pathlib.Path("/tmp/bak_build_episodes_%d.py" % int(time.time()))

src = SRC.read_text()
lines = src.splitlines(keepends=True)

# 1) locate function def _find_hdf5_files
start = None
for i, ln in enumerate(lines):
    if ln.strip().startswith("def _find_hdf5_files"):
        start = i
        break
assert start is not None, "function def _find_hdf5_files not found"

# 2) locate the candidates line inside the function
cand = None
for i in range(start, min(start + 40, len(lines))):
    if "candidates = sorted(h5dir.rglob" in lines[i]:
        cand = i
        break
assert cand is not None, "candidates line not found within function"

NL = chr(10)
before = [lines[cand].rstrip(NL), lines[cand + 1].rstrip(NL), lines[cand + 2].rstrip(NL), lines[cand + 3].rstrip(NL)]

# 3) re-indent the 4 lines to 4 / 4 / 8 / 4 (content unchanged)
lines[cand]     = "    " + lines[cand].strip() + NL
lines[cand + 1] = "    " + lines[cand + 1].strip() + NL
lines[cand + 2] = "        " + lines[cand + 2].strip() + NL
lines[cand + 3] = "    " + lines[cand + 3].strip() + NL

after = [lines[cand].rstrip(NL), lines[cand + 1].rstrip(NL), lines[cand + 2].rstrip(NL), lines[cand + 3].rstrip(NL)]

src2 = "".join(lines)
ast.parse(src2)  # syntax precheck BEFORE writing

shutil.copy(SRC, bak)
SRC.write_text(src2)

print("[ok] re-indented _find_hdf5_files tail; syntax precheck passed")
print("backup:", bak)
print("BEFORE:")
for b in before:
    print("   ", repr(b))
print("AFTER :")
for a in after:
    print("   ", repr(a))
