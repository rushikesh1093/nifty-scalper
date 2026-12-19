"""Runs PROTOCOL2_2026-10-30.md on NIFTY 1-min spot and VIX.
usage: python protocol2_screen.py nifty_history.db [-v]
Reuses protocol_screen.py's data loading, simulator and pass check."""
import math
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime, time as T

src = open(__file__.replace("protocol2_screen.py", "protocol_screen.py"), encoding="utf-8").read()
g = {"__name__": "lib"}
exec(src.split("fresh_n = ")[0], g)        # days, order, mins, bars5, simulate, summary, ...
days, order, simulate, summary = g["days"], g["order"], g["simulate"], g["summary"]
FRESH_END = g["FRESH_END"]

vix = defaultdict(dict)
for ts, c in sqlite3.connect(sys.argv[1]).execute(
        "select ts, close from candles where token='99926017'"):
    d = datetime.fromisoformat(ts)
    vix[d.date()][d.time().replace(tzinfo=None)] = c


def px(day, t):
    """Close of the 1-min candle starting at t (or the last one before it)."""
    ks = [k for k in days[day] if k <= t]
    return days[day][max(ks)][3] if ks else None


def prev_close(i):
    d = order[i - 1]
    return days[d][max(days[d])][3]


def stop_pct(e, side, pct=0.25):
    return e - side * e * pct / 100


def im_last30(i, day, confirm=False):
    if i == 0:
        return []
    p0, p945, p14, p15 = prev_close(i), px(day, T(9, 44)), px(day, T(13, 59)), px(day, T(14, 59))
    if None in (p945, p14, p15) or p945 == p0:
        return []
    side = 1 if p945 > p0 else -1
    if confirm and (p15 - p14) * side <= 0:
        return []
    return [dict(et=T(15, 0), side=side, entry=p15, stop=stop_pct(p15, side), target=p15 + side * 1e6,
                 exit_t=T(15, 25))]


def late_fade(i, day):
    o, p = days[day][min(days[day])][0], px(day, T(14, 29))
    if p is None:
        return []
    move = (p / o - 1) * 100
    if abs(move) <= 1.0:
        return []
    side = -1 if move > 0 else 1
    return [dict(et=T(14, 30), side=side, entry=p, stop=stop_pct(p, side), target=p + side * 1e6,
                 exit_t=T(15, 25))]


def vwap_trend_hold(i, day):
    m = g["mins"](day, T(9, 15), T(10, 15))
    if len(m) < 55:
        return []
    # spot has no volume: equal-weight typical price (the live VWAP uses futures volume)
    vw = st.mean((h + l + c) / 3 for _, (o, h, l, c) in m)
    hi, lo, p = max(x[1][1] for x in m), min(x[1][2] for x in m), m[-1][1][3]
    if p > vw * 1.003 and p > hi - 10:
        return [dict(et=T(10, 15), side=1, entry=p, stop=min(vw, p - 20), target=p + 1e6, exit_t=T(14, 45))]
    if p < vw * 0.997 and p < lo + 10:
        return [dict(et=T(10, 15), side=-1, entry=p, stop=max(vw, p + 20), target=p - 1e6, exit_t=T(14, 45))]
    return []


RULES = {
    "IM_LAST30": lambda i, d: im_last30(i, d),
    "IM_LAST30_CONFIRM": lambda i, d: im_last30(i, d, confirm=True),
    "LATE_FADE": late_fade,
    "VWAP_TREND_HOLD": vwap_trend_hold,
}

print(f"{len(order)} sessions, fresh <= {FRESH_END}\n")
for name, fn in RULES.items():
    seen, fresh, by_q = [], [], defaultdict(list)
    for i, day in enumerate(order):
        for tr in fn(i, day):
            r = simulate(day, tr["et"], tr["side"], tr["entry"], tr["stop"], tr["target"], tr["exit_t"])
            if r is None:
                continue
            if day <= FRESH_END:
                fresh.append(r); by_q[f"{day.year}Q{(day.month - 1) // 3 + 1}"].append(r)
            else:
                seen.append(r)
    s_seen, _ = summary(seen)
    s_fresh, lo = summary(fresh)
    qpos = sum(st.mean(v) > 0 for v in by_q.values())
    ok = len(fresh) >= 40 and st.mean(fresh) > 0 and lo > -0.05 and qpos >= 5
    print(f"{name:18} SEEN  {s_seen}")
    print(f"{'':18} FRESH {s_fresh}  quarters+ {qpos}/{len(by_q)}  -> {'PASS' if ok else 'fail'}")
    if "-v" in sys.argv:
        print(f"{'':18}       " + "  ".join(f"{q} {st.mean(v):+.2f}({len(v)})" for q, v in sorted(by_q.items())))

# VRP: implied vs realised open-to-close move
for label, sel in (("fresh", lambda d: d <= FRESH_END), ("seen", lambda d: d > FRESH_END)):
    ratios, imp, real = [], [], []
    for day in order:
        if not sel(day) or not vix[day]:
            continue
        v0 = vix[day][min(vix[day])]
        o, c = days[day][min(days[day])][0], days[day][max(days[day])][3]
        sd = o * v0 / 100 / math.sqrt(252)
        imp.append(sd * math.sqrt(2 / math.pi)); real.append(abs(c - o))
    print(f"\nVRP {label}: {len(imp)} days | implied mean |move| {st.mean(imp):.0f} pts | "
          f"realised {st.mean(real):.0f} pts | realised/implied {st.mean(real) / st.mean(imp):.2f}")
