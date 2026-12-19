"""Runs PROTOCOL6_2026-10-30.md (SUPERTREND_EMA with a wider stop) on NIFTY 1-min spot,
with the pre-registered costs and with zero costs. Reuses protocol4_screen.py's data and walker.
usage (from try12/backend): python -B ../../research/protocol6_screen.py ../../research/nifty_history.db"""
import random
import statistics as st
from collections import defaultdict
from datetime import time as T, timedelta

import numpy as np

src = open(__file__.replace("protocol6_screen.py", "protocol4_screen.py"), encoding="utf-8").read()
g = {"__name__": "lib", "__file__": __file__}
exec(src.split("RULES = [")[0], g)
bars, walk, resample, ema, supertrend = g["bars"], g["walk"], g["resample"], g["ema"], g["supertrend"]
FRESH_END, adx_series = g["FRESH_END"], g["_adx_series"]
from app.strategies.indicators import atr       # noqa: E402  (sys.path set by protocol4's header)


def one_min():
    return [dict(day=b[0].date(), start=b[0], end=b[0] + timedelta(minutes=1),
                 o=b[1], h=b[2], l=b[3], c=b[4], last=i) for i, b in enumerate(bars)]


B5 = resample(5)
h5 = np.array([b["h"] for b in B5]); l5 = np.array([b["l"] for b in B5]); c5 = np.array([b["c"] for b in B5])
ST5 = supertrend(h5, l5, c5, 10, 3.0)
ATR5 = atr(h5, l5, c5, 14)
LAST5 = np.array([b["last"] for b in B5])


def signals(bs, mult):
    """The live SUPERTREND_EMA entry on bars bs: yields (t, sign, close, st line, st result)."""
    h = np.array([b["h"] for b in bs]); l = np.array([b["l"] for b in bs]); c = np.array([b["c"] for b in bs])
    stv = supertrend(h, l, c, 10, mult)
    line, dirn = stv.supertrend, stv.direction
    e5, e13, adx = ema(c, 5), ema(c, 13), adx_series(h, l, c)
    per, busy = defaultdict(int), None
    for t in range(40, len(bs)):
        b, d = bs[t], bs[t]["day"]
        if b["end"].time() > T(14, 45) or per[d] >= 6 or (busy and b["end"] < busy):
            continue
        if np.isnan(line[t]) or np.isnan(adx[t]) or adx[t] <= 20:
            continue
        for sgn in (1, -1):
            if dirn[t] != sgn or not sgn * (e5[t] - e13[t]) > 0:
                continue
            look = range(t - 4, t + 1)
            flips = [i for i in look if dirn[i] == sgn and dirn[i - 1] == -sgn]
            cross = [i for i in look if sgn * (e5[i] - e13[i]) > 0 and sgn * (e5[i - 1] - e13[i - 1]) <= 0]
            if not flips or not cross or abs(flips[-1] - cross[-1]) > 2 or max(flips[-1], cross[-1]) != t:
                continue
            yield t, sgn, c[t], line[t], stv
            per[d] += 1
            busy = b["end"] + timedelta(minutes=60)
            break


def st_wide(be):
    out = []
    for t, sgn, e, _, _ in signals(one_min(), 2.0):
        stop = e - sgn * 30
        if be:
            r = walk(t, sgn, e, stop, T(14, 45), target=e + sgn * 60, be_at=e + sgn * 30)
        else:
            r = walk(t, sgn, e, stop, T(14, 45), target=e + sgn * 60, max_min=60)
        out.append((bars[t][0].date(), r))
    return out


def st_atr5():
    out = []
    for t, sgn, e, _, _ in signals(one_min(), 2.0):
        k = int(np.searchsorted(LAST5, t, side="right")) - 1        # last 5-min bar closed by t
        if k < 20 or np.isnan(ATR5[k]):
            continue
        d = bars[t][0].date()
        stop = e - sgn * max(1.5 * ATR5[k], 20.0)
        trail, flip = {}, set()
        for j in range(k + 1, len(B5)):
            if B5[j]["day"] != d:
                break
            if ST5.direction[j] != sgn:
                flip.add(int(LAST5[j])); break
            if not np.isnan(ST5.supertrend[j]):
                trail[int(LAST5[j])] = ST5.supertrend[j]
        out.append((d, walk(t, sgn, e, stop, T(14, 45), trail=trail, flip_at=flip)))
    return out


def st_5m3():
    out = []
    for t, sgn, e, s, stv in signals(B5, 3.0):
        d = B5[t]["day"]
        trail, flip = {}, set()
        for j in range(t + 1, len(B5)):
            if B5[j]["day"] != d:
                break
            if stv.direction[j] != sgn:
                flip.add(B5[j]["last"]); break
            trail[B5[j]["last"]] = stv.supertrend[j]
        out.append((d, walk(B5[t]["last"], sgn, e, s, T(14, 45), trail=trail, flip_at=flip)))
    return out


RULES = [("ST_W30_H60", lambda: st_wide(False)), ("ST_W30_BE", lambda: st_wide(True)),
         ("ST_ATR5", st_atr5), ("ST_5M3", st_5m3)]


def ci(rs, n=4000):
    rnd = random.Random(7)
    ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


for label, spread, decay in (("COSTS 4+4/h", 4.0, 4.0), ("ZERO COST", 0.0, 0.0)):
    g["SPREAD"], g["DECAY_H"] = spread, decay
    print(f"\n== {label} ==  fresh <= {FRESH_END}")
    for name, fn in RULES:
        res = [(d, r) for d, r in fn() if r is not None]
        seen = [r for d, r in res if d > FRESH_END]
        fresh = [r for d, r in res if d <= FRESH_END]
        by_q = defaultdict(list)
        for d, r in res:
            if d <= FRESH_END:
                by_q[f"{d.year}Q{(d.month - 1) // 3 + 1}"].append(r)
        lo, hi = ci(fresh)
        qpos = sum(st.mean(v) > 0 for v in by_q.values())
        ok = len(fresh) >= 40 and st.mean(fresh) > 0 and lo > -0.05 and qpos >= 5
        print(f"{name:11} seen n={len(seen):4} avgR={st.mean(seen) if seen else float('nan'):+.3f} | FRESH n={len(fresh):4} "
              f"win={sum(r > 0 for r in fresh) / len(fresh):4.0%} avgR={st.mean(fresh):+.3f} "
              f"CI[{lo:+.2f},{hi:+.2f}] q+ {qpos}/{len(by_q)} -> {'PASS' if ok else 'fail'}")
        print("            " + "  ".join(f"{q} {st.mean(v):+.2f}({len(v)})" for q, v in sorted(by_q.items())))
