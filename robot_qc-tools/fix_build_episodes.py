#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Surgically repair the broken _find_hdf5_files block in server build_episodes.py.

The server file was corrupted: the `if not candidates:` (布局3) fallback block
lost its indentation (terminal stripped leading spaces during a heredoc paste),
causing IndentationError. This script replaces the whole broken region
[first occurrence of the good candidate line ... `for p in candidates:`]
with a correctly-indented 4-line block. No other logic is touched.

Usage:
    python3 fix_build_episodes.py                # repair the real server file
    python3 fix_build_episodes.py /path/to/test  # repair a synthetic test file
"""
import sys
import ast

DEFAULT_PATH = '/home/lijingjun/robot_qc/multi_user_qc/build_episodes.py'
P = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PATH

# Correct block (4 lines). Indentation is encoded INSIDE the string literals via
# explicit \n so it survives any whitespace-stripping on transit (scp keeps bytes
# exactly; only interactive paste mangles leading spaces, which we avoid entirely).
GOOD = (
    '    candidates = sorted(h5dir.rglob("*.hdf5")) if h5dir.is_dir() else sorted(doc_dir.glob("*.hdf5"))\n'
    '    if not candidates:\n'
    '        # 布局3：hdf5 目录被再套一层（如 <doc>/gq/hdf5/*.hdf5、<doc>/1812/hdf5/*.hdf5）\n'
    '        candidates = sorted(doc_dir.rglob("*.hdf5"))\n'
)

with open(P, encoding='utf-8') as f:
    s = f.read()

start_anchor = 'candidates = sorted(h5dir.rglob("*.hdf5")) if h5dir.is_dir() else sorted(doc_dir.glob("*.hdf5"))'
end_anchor = 'for p in candidates:'

i = s.find(start_anchor)
if i == -1:
    print("ERROR: start_anchor not found. File may already be fixed or damaged differently.")
    print("Please paste: sed -n '200,215p' " + P)
    sys.exit(2)

region_start = s.rfind('\n', 0, i) + 1

j = s.find(end_anchor, i)
if j == -1:
    print("ERROR: end_anchor 'for p in candidates:' not found after start_anchor.")
    sys.exit(3)
end_line_start = s.rfind('\n', 0, j) + 1

new_s = s[:region_start] + GOOD + s[end_line_start:]

# Validate BEFORE writing — never leave the file half-broken.
try:
    ast.parse(new_s)
except SyntaxError as e:
    print("ERROR: would-be-fixed content still has a syntax error:", e)
    sys.exit(4)

with open(P, 'w', encoding='utf-8') as f:
    f.write(new_s)

print("OK: repaired build_episodes.py; new bytes =", len(new_s))
