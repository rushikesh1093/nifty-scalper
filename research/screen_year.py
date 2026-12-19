"""The same pre-registered screen (screen.py rules, unchanged) on a year of NIFTY spot.
usage: python screen_year.py RESEARCH_DB"""
import sqlite3, sys, random, math, statistics as st
from collections import defaultdict
from datetime import datetime, time as T, date
src = open(__file__.replace("screen_year.py", "screen.py"), encoding="utf-8").read()
defs = src.split("days = defaultdict(dict)")[0] + "\n" + src.split("order = sorted(days)")[1].split("for name, fn in")[0]
g = {}
exec(defs, g)                                     # simulate/bars5/mins/stats + strategy functions
import os
if os.environ.get("FRICTION"): g["FRICTION"] = float(os.environ["FRICTION"])   # cost sensitivity
days = g["days"] = defaultdict(dict)
for ts, o, h, l, c in sqlite3.connect(sys.argv[1]).execute(
        "select ts, open, high, low, close from candles where token='99926000'"):
    d = datetime.fromisoformat(ts)
    if T(9, 15) <= d.time() < T(15, 30):
        days[d.date()][d.time().replace(tzinfo=None)] = (o, h, l, c)
order = g["order"] = sorted(d for d in days if len(days[d]) >= 300)
for k in list(days):
    if k not in order: del days[k]
SPLIT = order[int(len(order) * 2 / 3)]
print(f"{len(order)} sessions {order[0]} .. {order[-1]} | tune < {SPLIT} <= held-out | friction {g['FRICTION']} pts\n")

def E_first_candle(i, day):
    bs = g["bars5"](day, T(9, 15), T(10, 0))
    if len(bs) < 2: return []
    hi, lo = bs[0]["h"], bs[0]["l"]; rng = hi - lo
    for b in bs[1:]:
        if b["c"] > hi + 10: e = b["c"]; return [(b["end"], 1, e, max(lo, e - 50), e + 1.5 * rng, T(14, 45))]
        if b["c"] < lo - 10: e = b["c"]; return [(b["end"], -1, e, min(hi, e + 50), e - 1.5 * rng, T(14, 45))]
    return []

def boot_ci(rs, n=4000, seed=7):
    if len(rs) < 3: return (float("nan"), float("nan"))
    rnd = random.Random(seed); ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]

ideas = (("A gap fade", g["A_gap_fade"]), ("B failed-breakout fade", g["B_failed_breakout"]),
         ("C midday-range breakout", g["C_lunch_breakout"]), ("D PDH/PDL break", g["D_pdh_pdl"]),
         ("E 09:15 breakout (live)", E_first_candle))
for name, fn in ideas:
    tr, te, by_q = [], [], defaultdict(list)
    for i, day in enumerate(order):
        for (et, side, e, stop, tgt, xt) in fn(i, day):
            r = g["simulate"](day, et, side, e, stop, tgt, xt)
            if r is None: continue
            (tr if day < SPLIT else te).append(r)
            by_q[f"{day.year}Q{(day.month - 1)//3 + 1}"].append(r)
    allr = tr + te
    ok = len(tr) >= 8 and st.mean(tr) > 0.10 and te and st.mean(te) > 0
    lo, hi = boot_ci(allr)
    print(f"{name:26} TUNE {g['stats'](tr):46} | HELD-OUT {g['stats'](te):46} | {'PASS' if ok else 'fail'}")
    print(f"{'':26} year: {g['stats'](allr)}  95% CI [{lo:+.2f}, {hi:+.2f}]   by quarter: " +
          "  ".join(f"{q} {st.mean(v):+.2f}({len(v)})" for q, v in sorted(by_q.items())))
