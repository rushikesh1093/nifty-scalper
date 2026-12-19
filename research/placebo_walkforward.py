"""Placebo for regime_walkforward.py: shuffle R across days (features fixed), rerun the
same walk-forward N times; p = share of shuffles whose filtered OOS mean >= the real one."""
import os, random, sys, io, contextlib, statistics as st
N = int(os.environ.get("N", "300"))
src = open("regime_walkforward.py", encoding="utf-8").read()
head, wf = src.split("# ── 2. walk-forward"); wf = "#" + wf
g = {"__file__": os.path.abspath("regime_walkforward.py")}
sys.argv = ["regime_walkforward.py", "nifty_history.db"]
with contextlib.redirect_stdout(io.StringIO()):
    exec(head, g)
real_R = [r["R"] for r in g["rows"]]

def run_wf():
    gg = dict(g)
    with contextlib.redirect_stdout(io.StringIO()):
        exec(wf, gg)
    return st.mean(gg["oos_kept"]) if gg["oos_kept"] else float("-inf"), st.mean(gg["oos_all"])

real_kept, real_all = run_wf()
rnd = random.Random(2026); beats = 0; vals = []
for i in range(N):
    sh = real_R[:]; rnd.shuffle(sh)
    for r, x in zip(g["rows"], sh): r["R"] = x
    k, a = run_wf(); vals.append(k - a)
    if k - a >= real_kept - real_all: beats += 1
for r, x in zip(g["rows"], real_R): r["R"] = x
vals.sort()
print(f"real: filtered {real_kept:+.3f} vs unfiltered {real_all:+.3f} (lift {real_kept - real_all:+.3f})")
print(f"placebo lift over {N} shuffles: median {vals[N//2]:+.3f}, 95th pct {vals[int(.95*N)]:+.3f}; "
      f"p = {beats / N:.3f} (share of shuffles with a lift >= the real one)")
