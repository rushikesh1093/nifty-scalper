"""Runs PROTOCOL5_2026-10-30.md (ChatGPT's entry redesigns) on NIFTY 1-min spot, with the
pre-registered costs and with zero costs. Reuses protocol4_screen.py's data and walker.
usage (from try12/backend): python -B ../../research/protocol5_screen.py ../../research/nifty_history.db

Fixed details not spelt out in the protocol table: ST_PULLBACK has no 2R target (ChatGPT:
trail on Supertrend, exit on reversal) and at least 15 bars between its entries; a stop-entry
that gaps past its level fills at the bar's open."""
import random
import statistics as st
from collections import defaultdict
from datetime import time as T, timedelta

import numpy as np

src = open(__file__.replace("protocol5_screen.py", "protocol4_screen.py"), encoding="utf-8").read()
g = {"__name__": "lib", "__file__": __file__}
exec(src.split("def ci(rs")[0], g)
bars, per_day, order, resample, walk = g["bars"], g["per_day"], g["order"], g["resample"], g["walk"]
B5_by_day, FRESH_END, ema, rsi, supertrend = g["B5_by_day"], g["FRESH_END"], g["ema"], g["rsi"], g["supertrend"]


def manage(i0, side, entry, stop, exit_t=T(14, 45), target_r=2.0, **kw):
    """ChatGPT's common management: stop to entry at +1R, target +target_r R (None = no target)."""
    risk = side * (entry - stop)
    if risk <= 0:
        return None
    tgt = entry + side * target_r * risk if target_r else None
    return walk(i0, side, entry, stop, exit_t, target=tgt, be_at=entry + side * risk, **kw)


def strong(b):
    rng = b["h"] - b["l"]
    return rng > 0 and abs(b["c"] - b["o"]) >= 0.6 * rng


def breakout_retest(bs, hi, lo, last_entry, max_min=None):
    """First strong-body breakout close beyond hi/lo, then a bar that trades back to the
    level and closes beyond it again. A close back inside before that cancels."""
    for k, b in enumerate(bs):
        if b["end"].time() > last_entry:
            return None
        side = 1 if (b["c"] > hi and strong(b) and b["c"] > b["o"]) else \
            -1 if (b["c"] < lo and strong(b) and b["c"] < b["o"]) else 0
        if not side:
            continue
        lvl = hi if side > 0 else lo
        for r in bs[k + 1:]:
            if r["end"].time() > last_entry:
                return None
            if side * (r["c"] - lvl) <= 0:
                return None                                   # closed back inside: failed
            touched = r["l"] <= lvl if side > 0 else r["h"] >= lvl
            if touched:
                stop = r["l"] if side > 0 else r["h"]
                return manage(r["last"], side, r["c"], stop, max_min=max_min)
        return None
    return None


def fcb_retest():
    out = []
    for d in order:
        bs = B5_by_day[d]
        if len(bs) < 3 or bs[0]["start"].time() != T(9, 15):
            continue
        out.append((d, breakout_retest(bs[1:], bs[0]["h"], bs[0]["l"], T(10, 30))))
    return out


def orb_retest():
    out = []
    for d in order:
        rng = [bars[i] for i in per_day[d] if bars[i][0].time() < T(9, 30)]
        if len(rng) < 15:
            continue
        hi, lo = max(b[2] for b in rng), min(b[3] for b in rng)
        if not 40 <= hi - lo <= 120:
            continue
        bs = [b for b in B5_by_day[d] if b["start"].time() >= T(9, 30)]
        out.append((d, breakout_retest(bs, hi, lo, T(11, 0), max_min=90)))
    return out


def fcb_15():
    out = []
    for d in order:
        bs = B5_by_day[d]
        if len(bs) < 2 or bs[0]["start"].time() != T(9, 15):
            continue
        hi, lo = bs[0]["h"], bs[0]["l"]; rng = hi - lo
        for b in bs[1:]:
            if b["end"].time() > T(10, 0):
                break
            side = 1 if b["c"] > hi + 15 else -1 if b["c"] < lo - 15 else 0
            if side:
                e = b["c"]; s = max(lo, e - 50) if side > 0 else min(hi, e + 50)
                out.append((d, walk(b["last"], side, e, s, T(14, 45), target=e + side * 1.5 * rng)))
                break
    return out


def st_pullback():
    h = np.array([b[2] for b in bars]); l = np.array([b[3] for b in bars]); c = np.array([b[4] for b in bars])
    stv = supertrend(h, l, c, 10, 2.0)
    dirn, line = stv.direction, stv.supertrend
    e9, e21, adx = ema(c, 9), ema(c, 21), g["_adx_series"](h, l, c)
    out, per, last_i = [], defaultdict(int), -10**9
    for t in range(40, len(bars)):
        d, tm = bars[t][0].date(), bars[t][0].time()
        if not T(9, 30) <= tm <= T(14, 40) or bars[t - 1][0].date() != d or per[d] >= 6 or t - last_i < 15:
            continue
        if np.isnan(adx[t]) or adx[t] <= 20 or np.isnan(line[t]):
            continue
        for sgn in (1, -1):
            if dirn[t] != sgn or dirn[t - 1] != sgn or sgn * (e9[t - 1] - e21[t - 1]) <= 0:
                continue
            touch = l[t - 1] <= e9[t - 1] if sgn > 0 else h[t - 1] >= e9[t - 1]
            held = sgn * (c[t - 1] - e21[t - 1]) > 0
            trig = c[t] > h[t - 1] if sgn > 0 else c[t] < l[t - 1]
            if not (touch and held and trig):
                continue
            stop = min(l[t - 2:t + 1]) if sgn > 0 else max(h[t - 2:t + 1])
            trail, flip = {}, set()
            for j in range(t + 1, min(t + 400, len(bars))):
                if bars[j][0].date() != d:
                    break
                if dirn[j] != sgn:
                    flip.add(j); break
                trail[j] = line[j]
            out.append((d, manage(t, sgn, c[t], stop, target_r=None, trail=trail, flip_at=flip)))
            per[d] += 1; last_i = t
            break
    return out


def er_3m():
    b15, b3 = resample(15), resample(3)
    c15 = np.array([b["c"] for b in b15]); e9_15, e21_15 = ema(c15, 9), ema(c15, 21)
    c3 = np.array([b["c"] for b in b3]); r3, e21_3 = rsi(c3, 14), ema(c3, 21)
    k, out, taken = 0, [], set()
    for t in range(30, len(b3)):
        b = b3[t]; d = b["day"]
        while k + 1 < len(b15) and b15[k + 1]["end"] <= b["end"]:
            k += 1
        if d in taken or not T(9, 30) <= b["end"].time() <= T(13, 0) or b15[k]["end"] > b["end"] or k < 21:
            continue
        for sgn, band in ((1, (40, 50)), (-1, (50, 60))):
            if sgn * (e9_15[k] - e21_15[k]) <= 0:
                continue
            if not any(band[0] <= r3[i] <= band[1] for i in range(t - 3, t)):
                continue
            prev = b3[t - 1]
            if not (b["c"] > prev["h"] if sgn > 0 else b["c"] < prev["l"]) or abs(b["c"] - e21_3[t]) > 40:
                continue
            stop = min(x["l"] for x in b3[t - 2:t + 1]) if sgn > 0 else max(x["h"] for x in b3[t - 2:t + 1])
            out.append((d, manage(b["last"], sgn, b["c"], stop, exit_t=T(14, 45))))
            taken.add(d)
            break
    return out


def pv_sweep(at_close=False):
    by_day = defaultdict(list)
    for b in resample(3):
        by_day[b["day"]].append(b)
    out = []
    for n, d in enumerate(order[1:], start=1):
        pidx = per_day[order[n - 1]]
        H, L, C = max(bars[i][2] for i in pidx), min(bars[i][3] for i in pidx), bars[pidx[-1]][4]
        pp = (H + L + C) / 3
        lad = {"S1": 2 * pp - H, "PP": pp, "R1": 2 * pp - L}
        nxt = {("B", "S1"): lad["PP"], ("B", "PP"): lad["R1"], ("S", "R1"): lad["PP"], ("S", "PP"): lad["S1"]}
        used, bs = set(), by_day[d]
        for j in range(1, len(bs) - 1):
            p, b, nb = bs[j - 1], bs[j], bs[j + 1]
            if not T(9, 30) <= b["end"].time() <= T(14, 0):
                continue
            for (sd, name), tgt in nxt.items():
                lvl, side = lad[name], (1 if sd == "B" else -1)
                if (sd, name) in used:
                    continue
                swept = (p["c"] > lvl and b["l"] < lvl < b["c"]) if side > 0 else (p["c"] < lvl and b["h"] > lvl > b["c"])
                if not swept:
                    continue
                stop = b["l"] if side > 0 else b["h"]
                if at_close:
                    entry, i0 = b["c"], b["last"]
                else:
                    trig = b["h"] if side > 0 else b["l"]
                    if not (nb["h"] > trig if side > 0 else nb["l"] < trig):
                        continue
                    entry = max(trig, nb["o"]) if side > 0 else min(trig, nb["o"])
                    i0 = nb["last"]
                if side * (tgt - entry) <= 0:
                    continue
                used.add((sd, name))
                risk = side * (entry - stop)
                out.append((d, walk(i0, side, entry, stop, T(14, 45), target=tgt,
                                    be_at=entry + side * risk) if risk > 0 else None))
    return out


RULES = [("FCB_15", fcb_15), ("FCB_RETEST", fcb_retest), ("ORB_RETEST", orb_retest),
         ("ST_PULLBACK", st_pullback), ("ER_3M", er_3m),
         ("PV_SWEEP", pv_sweep), ("PV_SWEEP_CLOSE", lambda: pv_sweep(at_close=True))]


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
        if len(fresh) < 3:
            print(f"{name:15} fresh n={len(fresh)}"); continue
        lo, hi = ci(fresh)
        qpos = sum(st.mean(v) > 0 for v in by_q.values())
        ok = len(fresh) >= 40 and st.mean(fresh) > 0 and lo > -0.05 and qpos >= 5
        print(f"{name:15} seen n={len(seen):4} avgR={st.mean(seen) if seen else float('nan'):+.3f} | FRESH n={len(fresh):4} "
              f"win={sum(r > 0 for r in fresh) / len(fresh):4.0%} avgR={st.mean(fresh):+.3f} "
              f"CI[{lo:+.2f},{hi:+.2f}] q+ {qpos}/{len(by_q)} -> {'PASS' if ok else 'fail'}")
