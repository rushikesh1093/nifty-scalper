"""Pre-registered screen of four strategy ideas on real NIFTY 1-min spot (7 Sep-22 Oct 2026).
Outcome per trade in R, after FRICTION spot points; stop-first inside a bar."""
import sqlite3, sys, statistics as st, math, random
from collections import defaultdict
from datetime import datetime, timedelta, timezone, time as T, date
IST = timezone(timedelta(hours=5, minutes=30))
FRICTION = 4.0
SPLIT = date(2026, 10, 3)

days = defaultdict(dict)
for t, o, h, l, c in sqlite3.connect(sys.argv[1]).execute(
        "select timestamp, open, high, low, close from ohlc where token='26000' and interval='ONE_MINUTE'"):
    d = datetime.fromisoformat(t[:19]).replace(tzinfo=timezone.utc).astimezone(IST)
    if T(9, 15) <= d.time() < T(15, 30):
        days[d.date()][d.time()] = (o, h, l, c)
order = sorted(days)

def mins(day, a, b):
    out, t = [], datetime.combine(day, a)
    while t.time() < b:
        if t.time() in days[day]: out.append((t.time(), days[day][t.time()]))
        t += timedelta(minutes=1)
    return out

def bars5(day, a=T(9, 15), b=T(15, 30)):
    out, t = [], datetime.combine(day, a)
    while t.time() < b:
        ks = [(t + timedelta(minutes=i)).time() for i in range(5)]
        if all(k in days[day] for k in ks):
            v = [days[day][k] for k in ks]
            out.append(dict(start=t.time(), end=(t + timedelta(minutes=5)).time(), o=v[0][0],
                            h=max(x[1] for x in v), l=min(x[2] for x in v), c=v[-1][3]))
        t += timedelta(minutes=5)
    return out

def simulate(day, entry_t, side, entry, stop, target, exit_t):
    """walk 1-min bars after entry; stop first. R net of friction."""
    risk = abs(entry - stop)
    if risk <= 0: return None
    px = None
    for t, (o, h, l, c) in mins(day, entry_t, exit_t):
        if side > 0:
            if l <= stop: px = stop; break
            if h >= target: px = target; break
        else:
            if h >= stop: px = stop; break
            if l <= target: px = target; break
        px_last = c
    if px is None:
        m = mins(day, entry_t, exit_t)
        if not m: return None
        px = m[-1][1][3]
    return ((px - entry) * side - FRICTION) / risk

def prev_day(i):
    d = order[i - 1]; v = days[d].values()
    return max(x[1] for x in v), min(x[2] for x in v), days[d][max(days[d])][3]

def A_gap_fade(i, day):
    if i == 0: return []
    _, _, pc = prev_day(i)
    b = bars5(day, T(9, 15), T(9, 20))
    if not b: return []
    b0 = b[0]; gap = b0["o"] - pc
    if gap >= 40 and b0["c"] < b0["o"]:
        e = b0["c"]; return [(T(9, 20), -1, e, b0["h"] + 5, pc + gap / 2, T(11, 0))]
    if gap <= -40 and b0["c"] > b0["o"]:
        e = b0["c"]; return [(T(9, 20), 1, e, b0["l"] - 5, pc + gap / 2, T(11, 0))]
    return []

def B_failed_breakout(i, day):
    bs = bars5(day, T(9, 15), T(11, 0))
    if len(bs) < 3: return []
    hi, lo = bs[0]["h"], bs[0]["l"]
    for k in range(1, len(bs)):
        b = bs[k]
        for side, broke in ((1, b["c"] > hi + 10), (-1, b["c"] < lo - 10)):
            if not broke: continue
            ext = b["h"] if side > 0 else b["l"]
            for j in range(k + 1, min(k + 4, len(bs))):
                bj = bs[j]; ext = max(ext, bj["h"]) if side > 0 else min(ext, bj["l"])
                back = bj["c"] < hi if side > 0 else bj["c"] > lo
                if back:
                    e = bj["c"]
                    return [(bj["end"], -side, e, ext + 5 * side, lo if side > 0 else hi, T(12, 0))]
            return []          # first breakout did not fail: no trade today
    return []

def C_lunch_breakout(i, day):
    m = mins(day, T(11, 30), T(13, 15))
    if len(m) < 90: return []
    rh = max(x[1][1] for x in m); rl = min(x[1][2] for x in m); rng = rh - rl
    if rng <= 0: return []
    for b in bars5(day, T(13, 15), T(14, 30)):
        if b["c"] > rh + 5:
            e = b["c"]; stop = max((rh + rl) / 2, e - 40); return [(b["end"], 1, e, stop, e + 1.5 * rng, T(15, 0))]
        if b["c"] < rl - 5:
            e = b["c"]; stop = min((rh + rl) / 2, e + 40); return [(b["end"], -1, e, stop, e - 1.5 * rng, T(15, 0))]
    return []

def D_pdh_pdl(i, day):
    if i == 0: return []
    pdh, pdl, _ = prev_day(i)
    bs = bars5(day, T(9, 15), T(13, 0))
    for k in range(1, len(bs)):
        b, p = bs[k], bs[k - 1]
        if b["start"] < T(9, 45): continue
        if b["c"] > pdh + 5 and p["c"] <= pdh + 5:
            e = b["c"]; stop = pdh - 15; return [(b["end"], 1, e, stop, e + 2 * (e - stop), T(14, 45))]
        if b["c"] < pdl - 5 and p["c"] >= pdl - 5:
            e = b["c"]; stop = pdl + 15; return [(b["end"], -1, e, stop, e - 2 * (stop - e), T(14, 45))]
    return []

def stats(rs):
    if not rs: return "n=0"
    n = len(rs); m = st.mean(rs); sd = st.stdev(rs) if n > 1 else 0
    t = m / (sd / math.sqrt(n)) if sd else 0
    return f"n={n:2} win={sum(r > 0 for r in rs)/n:4.0%} avgR={m:+.2f} sumR={sum(rs):+6.2f} t={t:+.2f}"

for name, fn in (("A gap fade", A_gap_fade), ("B failed breakout", B_failed_breakout),
                 ("C lunch-range breakout", C_lunch_breakout), ("D PDH/PDL break", D_pdh_pdl)):
    tr, te, detail = [], [], []
    for i, day in enumerate(order):
        for (et, side, e, stop, tgt, xt) in fn(i, day):
            r = simulate(day, et, side, e, stop, tgt, xt)
            if r is None: continue
            (tr if day < SPLIT else te).append(r); detail.append((day, et, side, round(abs(e - stop), 1), round(r, 2)))
    ok = len(tr) >= 8 and tr and st.mean(tr) > 0.10 and te and st.mean(te) > 0
    print(f"{name:24} TUNE {stats(tr):48} | HELD-OUT {stats(te):48} | {'PASS' if ok else 'fail'}")
    if "-v" in sys.argv:
        for x in detail: print("     ", x)
