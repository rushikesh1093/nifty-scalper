"""Runs the six rules of PROTOCOL_2026-10-30.md on NIFTY 1-min spot.
usage: python protocol_screen.py nifty_history.db [-v]
Prints each rule on the SEEN year and the FRESH two years, with the pass check."""
import math
import random
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import date, datetime, time as T, timedelta

SPREAD_PTS, DECAY_PTS_PER_H = 4.0, 4.0
FRESH_END = date(2025, 10, 22)            # fresh: <= this; seen: after

days = defaultdict(dict)
for ts, o, h, l, c in sqlite3.connect(sys.argv[1]).execute(
        "select ts, open, high, low, close from candles where token='99926000'"):
    d = datetime.fromisoformat(ts)
    if T(9, 15) <= d.time().replace(tzinfo=None) < T(15, 30):
        days[d.date()][d.time().replace(tzinfo=None)] = (o, h, l, c)
order = sorted(d for d in days if len(days[d]) >= 300)


def mins(day, a, b):
    return [(t, v) for t, v in sorted(days[day].items()) if a <= t < b]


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


def simulate(day, et, side, entry, stop, target, exit_t, be_at=None, max_min=None):
    """1-min walk after entry, stop before target in a bar. R net of the cost model."""
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    if max_min:
        exit_t = min(exit_t, (datetime.combine(day, et) + timedelta(minutes=max_min)).time())
    path = mins(day, et, exit_t)
    if not path:
        return None
    px, t_out = path[-1][1][3], path[-1][0]
    for t, (o, h, l, c) in path:
        adverse, fav = (l, h) if side > 0 else (h, l)
        if side * (adverse - stop) <= 0:
            px, t_out = stop, t
            break
        if side * (fav - target) >= 0:
            px, t_out = target, t
            break
        if be_at is not None and side * (fav - be_at) >= 0 and side * (stop - entry) < 0:
            stop = entry
    held_h = (datetime.combine(day, t_out) - datetime.combine(day, et)).seconds / 3600
    return ((px - entry) * side - SPREAD_PTS - DECAY_PTS_PER_H * held_h) / risk


def prev_day(i):
    v = days[order[i - 1]]
    return max(x[1] for x in v.values()), min(x[2] for x in v.values()), v[max(v)][3]


def five_day_move(i):
    if i < 6:
        return None
    c_now = days[order[i - 1]][max(days[order[i - 1]])][3]
    c_then = days[order[i - 6]][max(days[order[i - 6]])][3]
    return abs(c_now / c_then - 1) * 100


def fcb(i, day, quiet=False):
    if quiet and (five_day_move(i) is None or five_day_move(i) > 0.8):
        return []
    bs = bars5(day, T(9, 15), T(10, 0))
    if len(bs) < 2 or bs[0]["start"] != T(9, 15):
        return []
    hi, lo = bs[0]["h"], bs[0]["l"]
    rng = hi - lo
    for b in bs[1:]:
        if b["c"] > hi + 10:
            e = b["c"]; return [dict(et=b["end"], side=1, entry=e, stop=max(lo, e - 50), target=e + 1.5 * rng, exit_t=T(14, 45))]
        if b["c"] < lo - 10:
            e = b["c"]; return [dict(et=b["end"], side=-1, entry=e, stop=min(hi, e + 50), target=e - 1.5 * rng, exit_t=T(14, 45))]
    return []


def orb(i, day, last_entry=T(11, 0)):
    m = mins(day, T(9, 15), T(9, 30))
    if len(m) < 15:
        return []
    hi, lo = max(x[1][1] for x in m), min(x[1][2] for x in m)
    w = hi - lo
    if not 40 <= w <= 120:
        return []
    bs = [b for b in bars5(day, T(9, 15), T(11, 0))]
    for k in range(1, len(bs)):
        b, p = bs[k], bs[k - 1]
        if b["start"] < T(9, 30) or b["end"] > last_entry:
            continue
        if b["c"] > hi and p["c"] <= hi:
            e, tgt = b["c"], hi + w
            return [dict(et=b["end"], side=1, entry=e, stop=hi - w / 4, target=tgt,
                         exit_t=T(15, 15), be_at=e + 0.5 * (tgt - e), max_min=90)]
        if b["c"] < lo and p["c"] >= lo:
            e, tgt = b["c"], lo - w
            return [dict(et=b["end"], side=-1, entry=e, stop=lo + w / 4, target=tgt,
                         exit_t=T(15, 15), be_at=e - 0.5 * (e - tgt), max_min=90)]
    return []


def pdh_pdl(i, day, trend=False):
    if i == 0:
        return []
    pdh, pdl, _ = prev_day(i)
    bs = bars5(day, T(9, 15), T(13, 0))
    if not bs:
        return []
    day_open = bs[0]["o"]
    for k in range(1, len(bs)):
        b, p = bs[k], bs[k - 1]
        if b["start"] < T(9, 45):
            continue
        if b["c"] > pdh + 5 and p["c"] <= pdh + 5 and (not trend or b["c"] > day_open):
            e, s = b["c"], pdh - 15
            return [dict(et=b["end"], side=1, entry=e, stop=s, target=e + 2 * (e - s), exit_t=T(14, 45))]
        if b["c"] < pdl - 5 and p["c"] >= pdl - 5 and (not trend or b["c"] < day_open):
            e, s = b["c"], pdl + 15
            return [dict(et=b["end"], side=-1, entry=e, stop=s, target=e - 2 * (s - e), exit_t=T(14, 45))]
    return []


RULES = {
    "LIVE_FCB": lambda i, d: fcb(i, d),
    "FCB_QUIET": lambda i, d: fcb(i, d, quiet=True),
    "LIVE_ORB": lambda i, d: orb(i, d),
    "ORB_EARLY": lambda i, d: orb(i, d, last_entry=T(10, 0)),
    "PDH_PDL": lambda i, d: pdh_pdl(i, d),
    "PDH_PDL_TREND": lambda i, d: pdh_pdl(i, d, trend=True),
}


def ci(rs, n=4000):
    if len(rs) < 3:
        return float("nan"), float("nan")
    rnd = random.Random(7)
    ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


def summary(rs):
    if not rs:
        return "n=0", float("nan")
    m = st.mean(rs); lo, hi = ci(rs)
    return f"n={len(rs):3} win={sum(r > 0 for r in rs) / len(rs):4.0%} avgR={m:+.3f} CI[{lo:+.2f},{hi:+.2f}]", lo


fresh_n = sum(d <= FRESH_END for d in order)
print(f"{len(order)} sessions {order[0]}..{order[-1]} | fresh {fresh_n} (<= {FRESH_END}), "
      f"seen {len(order) - fresh_n} | costs {SPREAD_PTS} pts + {DECAY_PTS_PER_H} pts/h\n")
for name, fn in RULES.items():
    seen, fresh, by_q = [], [], defaultdict(list)
    for i, day in enumerate(order):
        for tr in fn(i, day):
            r = simulate(day, tr["et"], tr["side"], tr["entry"], tr["stop"], tr["target"],
                         tr["exit_t"], tr.get("be_at"), tr.get("max_min"))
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
    print(f"{name:14} SEEN  {s_seen}")
    print(f"{'':14} FRESH {s_fresh}  quarters+ {qpos}/{len(by_q)}  -> {'PASS' if ok else 'fail'}")
    if "-v" in sys.argv:
        print(f"{'':14}       " + "  ".join(f"{q} {st.mean(v):+.2f}({len(v)})" for q, v in sorted(by_q.items())))
