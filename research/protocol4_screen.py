"""Runs PROTOCOL4_2026-10-30.md: the five live strategies and two fixes each, on NIFTY
1-min spot. usage (from try12/backend, for the app's indicators):
    python -B ../../research/protocol4_screen.py ../../research/nifty_history.db [-v]"""
import math
import random
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import date, datetime, time as T, timedelta

import numpy as np

sys.path.insert(0, ".")
from app.strategies.indicators import ema, rsi, supertrend          # noqa: E402
from app.services.trading.regime_indicators import compute_adx      # noqa: E402

SPREAD, DECAY_H = 4.0, 4.0
import os
SPREAD = float(os.environ.get("SPREAD", SPREAD)); DECAY_H = float(os.environ.get("DECAY_H", DECAY_H))   # cost sensitivity
FRESH_END = date(2025, 10, 22)

# ── data: one continuous 1-min series ────────────────────────────────────────
bars = []                                     # (datetime, o, h, l, c)
for ts, o, h, l, c in sqlite3.connect(sys.argv[1]).execute(
        "select ts, open, high, low, close from candles where token='99926000' order by ts"):
    d = datetime.fromisoformat(ts).replace(tzinfo=None)
    if T(9, 15) <= d.time() < T(15, 30):
        bars.append((d, o, h, l, c))
per_day = defaultdict(list)
for i, b in enumerate(bars):
    per_day[b[0].date()].append(i)
order = sorted(d for d in per_day if len(per_day[d]) >= 300)
day_idx = {d: k for k, d in enumerate(order)}


def resample(minutes):
    """Completed N-minute bars aligned to 09:15, all days: list of dicts with the
    index of their last 1-min bar."""
    out = []
    for d in order:
        groups = defaultdict(list)
        for i in per_day[d]:
            t = bars[i][0]
            k = ((t.hour * 60 + t.minute) - (9 * 60 + 15)) // minutes
            groups[k].append(i)
        for k in sorted(groups):
            g = groups[k]
            if len(g) < minutes:
                continue
            out.append(dict(day=d, start=bars[g[0]][0], end=bars[g[-1]][0] + timedelta(minutes=1),
                            o=bars[g[0]][1], h=max(bars[i][2] for i in g), l=min(bars[i][3] for i in g),
                            c=bars[g[-1]][4], last=g[-1]))
    return out


# ── the trade walker ─────────────────────────────────────────────────────────

def walk(i0, side, entry, stop, exit_t, target=None, be_at=None, t1=None, max_min=None,
         trail=None, flip_at=None):
    """Walk 1-min bars after bar index i0 (the signal bar). Stop before target in a bar.
    trail: {bar index: stop level} (tightens only); flip_at: set of bar indexes whose
    close exits. t1: book half there and move the stop to entry. R net of costs."""
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    day = bars[i0][0].date()
    t_entry = bars[i0][0] + timedelta(minutes=1)
    t_last = datetime.combine(day, exit_t)
    if max_min:
        t_last = min(t_last, t_entry + timedelta(minutes=max_min))
    booked, frac = 0.0, 1.0
    exit_px, t_out = None, t_entry
    for i in range(i0 + 1, len(bars)):
        t, o, h, l, c = bars[i]
        if t.date() != day or t >= t_last:
            break
        adverse, fav = (l, h) if side > 0 else (h, l)
        if side * (adverse - stop) <= 0:
            exit_px, t_out = stop, t
            break
        if target is not None and side * (fav - target) >= 0:
            exit_px, t_out = target, t
            break
        if t1 is not None and frac == 1.0 and side * (fav - t1) >= 0:
            booked, frac = 0.5 * side * (t1 - entry), 0.5
            stop = entry if side * (stop - entry) < 0 else stop
        if be_at is not None and side * (fav - be_at) >= 0 and side * (stop - entry) < 0:
            stop = entry
        if flip_at and i in flip_at:
            exit_px, t_out = c, t
            break
        if trail and i in trail and side * (trail[i] - stop) > 0:
            stop = trail[i]
        t_out = t
    if exit_px is None:
        prev = [j for j in per_day[day] if bars[j][0] < t_last]
        if not prev or prev[-1] <= i0:
            return None
        exit_px, t_out = bars[prev[-1]][4], bars[prev[-1]][0]
    held = (t_out - t_entry).total_seconds() / 3600
    pts = booked + frac * side * (exit_px - entry)
    extra = SPREAD * (0.25 if t1 is not None and frac < 1 else 0)
    return (pts - SPREAD - extra - DECAY_H * max(held, 0)) / risk


# ── strategies ───────────────────────────────────────────────────────────────

B5 = resample(5)
B5_by_day = defaultdict(list)
for b in B5:
    B5_by_day[b["day"]].append(b)


def fcb(target_mult=1.5, be=False):
    out = []
    for d in order:
        bs = B5_by_day[d]
        if len(bs) < 2 or bs[0]["start"].time() != T(9, 15):
            continue
        hi, lo = bs[0]["h"], bs[0]["l"]; rng = hi - lo
        for b in bs[1:]:
            if b["end"].time() > T(10, 0):
                break
            for side, hit in ((1, b["c"] > hi + 10), (-1, b["c"] < lo - 10)):
                if hit:
                    e = b["c"]
                    s = max(lo, e - 50) if side > 0 else min(hi, e + 50)
                    out.append((d, walk(b["last"], side, e, s, T(14, 45), target=e + side * target_mult * rng,
                                        be_at=(e + side * abs(e - s)) if be else None)))
                    break
            else:
                continue
            break
    return out


def orb(target_mult=1.0, time_stop=90, be=True):
    out = []
    for d in order:
        idx = per_day[d]
        rng = [bars[i] for i in idx if bars[i][0].time() < T(9, 30)]
        if len(rng) < 15:
            continue
        hi, lo = max(b[2] for b in rng), min(b[3] for b in rng); w = hi - lo
        if not 40 <= w <= 120:
            continue
        bs = [b for b in B5_by_day[d] if b["start"].time() >= T(9, 15)]
        for k in range(1, len(bs)):
            b, p = bs[k], bs[k - 1]
            if b["start"].time() < T(9, 30) or b["end"].time() > T(11, 0):
                continue
            side = 1 if (b["c"] > hi and p["c"] <= hi) else -1 if (b["c"] < lo and p["c"] >= lo) else 0
            if side:
                e = b["c"]; edge = hi if side > 0 else lo
                tgt = edge + side * target_mult * w
                s = edge - side * w / 4
                out.append((d, walk(b["last"], side, e, s, T(14, 45) if not time_stop else T(15, 15), target=tgt,
                                    be_at=(e + 0.5 * (tgt - e)) if be else None, max_min=time_stop)))
                break
    return out


def supertrend_rule(minutes=1, capped=True):
    bs = resample(minutes) if minutes > 1 else [dict(day=b[0].date(), start=b[0], end=b[0] + timedelta(minutes=1),
                                                     o=b[1], h=b[2], l=b[3], c=b[4], last=i) for i, b in enumerate(bars)]
    h = np.array([b["h"] for b in bs]); l = np.array([b["l"] for b in bs]); c = np.array([b["c"] for b in bs])
    stv = supertrend(h, l, c, 10, 2.0)
    line, dirn = stv.supertrend, stv.direction
    e5, e13 = ema(c, 5), ema(c, 13)
    out, per = [], defaultdict(int)
    busy_until = None
    # ADX over a rolling window is slow per bar; compute once on the whole series
    adx_series = _adx_series(h, l, c)
    for t in range(40, len(bs)):
        b = bs[t]
        d = b["day"]
        if b["end"].time() > T(14, 45) or per[d] >= 6 or (busy_until and b["end"] <= busy_until):
            continue
        if np.isnan(line[t]) or np.isnan(adx_series[t]) or adx_series[t] <= 20:
            continue
        for sgn in (1, -1):
            if dirn[t] != sgn or not sgn * (e5[t] - e13[t]) > 0:
                continue
            look = range(t - 4, t + 1)
            flips = [i for i in look if dirn[i] == sgn and dirn[i - 1] == -sgn]
            cross = [i for i in look if sgn * (e5[i] - e13[i]) > 0 and sgn * (e5[i - 1] - e13[i - 1]) <= 0]
            if not flips or not cross or abs(flips[-1] - cross[-1]) > 2 or max(flips[-1], cross[-1]) != t:
                continue
            e, s = c[t], line[t]
            trail, flip = {}, set()
            for j in range(t + 1, min(t + 400 // minutes, len(bs))):
                if bs[j]["day"] != d:
                    break
                if dirn[j] != sgn:
                    flip.add(bs[j]["last"]); break
                trail[bs[j]["last"]] = line[j]
            r = walk(b["last"], sgn, e, s, T(14, 45), target=(e + sgn * 16) if capped else None,
                     max_min=10 if capped else None, trail=trail, flip_at=flip)
            out.append((d, r))
            per[d] += 1
            busy_until = b["end"] + timedelta(minutes=(10 if capped else 60) + 3 * minutes)
            break
    return out


def _adx_series(h, l, c, n=14):
    """Wilder ADX for every bar (compute_adx returns only the last value)."""
    up, dn = np.diff(h, prepend=h[0]), -np.diff(l, prepend=l[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0); mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = np.maximum(h - l, np.maximum(abs(h - np.roll(c, 1)), abs(l - np.roll(c, 1)))); tr[0] = h[0] - l[0]
    def wilder(x):
        o = np.full_like(x, np.nan); o[n] = x[1:n + 1].sum()
        for i in range(n + 1, len(x)):
            o[i] = o[i - 1] - o[i - 1] / n + x[i]
        return o
    atr_, p, m = wilder(tr), wilder(pdm), wilder(mdm)
    pdi, mdi = 100 * p / atr_, 100 * m / atr_
    dx = 100 * abs(pdi - mdi) / (pdi + mdi)
    adx = np.full_like(dx, np.nan); start = 2 * n
    adx[start] = np.nanmean(dx[n + 1:start + 1])
    for i in range(start + 1, len(dx)):
        adx[i] = (adx[i - 1] * (n - 1) + dx[i]) / n
    return adx


def ema_rsi(mode="live"):
    bs = resample(15)
    c = np.array([b["c"] for b in bs])
    e9, e21, r = ema(c, 9), ema(c, 21), rsi(c, 14)
    out, taken = [], set()
    for t in range(30, len(bs)):
        b = bs[t]; d = b["day"]
        if not (T(9, 30) <= b["end"].time() <= T(13, 0)) or d in taken:
            continue
        for sgn, band in ((1, (40, 50)), (-1, (50, 60))):
            if not sgn * (e9[t] - e21[t]) > 0:
                continue
            hit = [i for i in range(max(1, t - 3), t) if band[0] <= r[i] <= band[1]]
            if not hit or not (sgn * (c[t] - e9[t]) > 0 and sgn * (c[t - 1] - e9[t - 1]) <= 0):
                continue
            k = hit[-1]; s = bs[k]["l"] if sgn > 0 else bs[k]["h"]; e = c[t]; risk = sgn * (e - s)
            if risk <= 0:
                continue
            if mode == "live":
                res = walk(b["last"], sgn, e, s, T(14, 45), target=e + sgn * 2 * risk, t1=e + sgn * risk)
            elif mode == "hold":
                res = walk(b["last"], sgn, e, s, T(14, 45), t1=e + sgn * risk)
            else:
                res = walk(b["last"], sgn, e, s, T(14, 45), target=e + sgn * 3 * risk, be_at=e + sgn * risk)
            out.append((d, res)); taken.add(d)
            break
    return out


def pivot(levels=("S1", "PP", "R1"), stop_pts=15):
    B3 = resample(3)
    by_day = defaultdict(list)
    for b in B3:
        by_day[b["day"]].append(b)
    out = []
    for k, d in enumerate(order[1:], start=1):
        pidx = per_day[order[k - 1]]
        H, L, C = max(bars[i][2] for i in pidx), min(bars[i][3] for i in pidx), bars[pidx[-1]][4]
        pp = (H + L + C) / 3
        lad = [("S1", 2 * pp - H), ("PP", pp), ("R1", 2 * pp - L)]
        used, bs = set(), by_day[d]
        for j in range(1, len(bs)):
            b, p = bs[j], bs[j - 1]
            if not (T(9, 30) <= b["end"].time() <= T(14, 0)):
                continue
            fired = False
            for n, (name, lvl) in enumerate(lad[:2]):
                if name in levels and ("B", name) not in used and p["c"] > lvl and b["l"] <= lvl < b["c"] and b["c"] > b["o"]:
                    used.add(("B", name))
                    out.append((d, walk(b["last"], 1, b["c"], lvl - stop_pts, T(14, 45), target=lad[n + 1][1])))
                    fired = True; break
            if fired:
                continue
            for n, (name, lvl) in ((2, lad[2]), (1, lad[1])):
                if name in levels and ("S", name) not in used and p["c"] < lvl and b["h"] >= lvl > b["c"] and b["c"] < b["o"]:
                    used.add(("S", name))
                    out.append((d, walk(b["last"], -1, b["c"], lvl + stop_pts, T(14, 45), target=lad[n - 1][1])))
                    break
    return out


RULES = [
    ("FCB live", lambda: fcb()), ("FCB_RUN", lambda: fcb(target_mult=3.0)), ("FCB_BE", lambda: fcb(be=True)),
    ("ORB live", lambda: orb()), ("ORB_HOLD", lambda: orb(time_stop=None)), ("ORB_TGT2", lambda: orb(target_mult=2.0, be=False)),
    ("ST live", lambda: supertrend_rule()), ("ST_NOCAP", lambda: supertrend_rule(capped=False)),
    ("ST_5M", lambda: supertrend_rule(minutes=5, capped=False)),
    ("ER live", lambda: ema_rsi()), ("ER_HOLD", lambda: ema_rsi("hold")), ("ER_FULL", lambda: ema_rsi("full")),
    ("PV live", lambda: pivot()), ("PV_S1R1", lambda: pivot(levels=("S1", "R1"))), ("PV_STOP30", lambda: pivot(stop_pts=30)),
]


def ci(rs, n=4000):
    rnd = random.Random(7)
    ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


print(f"{len(order)} sessions {order[0]}..{order[-1]}; fresh <= {FRESH_END}; costs {SPREAD} + {DECAY_H}/h\n")
for name, fn in RULES:
    res = [(d, r) for d, r in fn() if r is not None]
    seen = [r for d, r in res if d > FRESH_END]
    fresh = [r for d, r in res if d <= FRESH_END]
    by_q = defaultdict(list)
    for d, r in res:
        if d <= FRESH_END:
            by_q[f"{d.year}Q{(d.month - 1) // 3 + 1}"].append(r)
    lo, hi = ci(fresh) if len(fresh) > 2 else (float("nan"),) * 2
    qpos = sum(st.mean(v) > 0 for v in by_q.values())
    ok = len(fresh) >= 40 and st.mean(fresh) > 0 and lo > -0.05 and qpos >= 5
    print(f"{name:10} seen n={len(seen):3} avgR={st.mean(seen) if seen else float('nan'):+.3f} | "
          f"FRESH n={len(fresh):3} win={sum(r > 0 for r in fresh) / max(len(fresh), 1):4.0%} "
          f"avgR={st.mean(fresh):+.3f} CI[{lo:+.2f},{hi:+.2f}] q+ {qpos}/{len(by_q)} -> {'PASS' if ok else 'fail'}")
    if "-v" in sys.argv:
        print("           " + "  ".join(f"{q} {st.mean(v):+.2f}({len(v)})" for q, v in sorted(by_q.items())))
