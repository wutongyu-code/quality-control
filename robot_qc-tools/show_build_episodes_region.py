from pathlib import Path

p = Path("/home/lijingjun/robot_qc/multi_user_qc/build_episodes.py")
lines = p.read_text().splitlines()
lo, hi = 194, 222
for n in range(lo, min(hi, len(lines))):
    ln = lines[n]
    lead = len(ln) - len(ln.lstrip(" "))
    tab = " [TAB]" if "\t" in ln[:lead] else ""
    print("%d  lead=%d%s | %s" % (n + 1, lead, tab, ln[lead:]))
