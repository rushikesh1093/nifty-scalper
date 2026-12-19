"""Runs PROTOCOL3_2026-10-30.md: hedged intraday option selling, priced by a VIX
Black-Scholes model calibrated on real option prices.
usage: python protocol3_screen.py nifty_history.db live_options.db [-v]"""
import math
import random
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import date, datetime, time as T, timedelta

LOT, HAIRCUT, SLIP = 65, 0.03, 0.50
FRESH_END = date(2025, 10, 22)
TUESDAY_FROM = date(2025, 9, 1)
ENTRY, EXIT = T(9, 30), T(15, 0)

src = open(__file__.replace("protocol3_screen.py", "option_model_check.py"), encoding="utf-8").read()
g = {}
exec(src.split("con = sqlite3.connect")[0] + src.split("vix = dict(con.execute(\"select minute, ltp from vix_min\"))")[1]
     .split("ratio, spread")[0], g)
bs = g["bs"]

# ── calibration from the live ticks ────────────────────────────────────────────
live = sqlite3.connect(sys.argv[2])
lspot = dict(live.execute("select minute, ltp from spot_min where substr(minute,12) between '09:20' and '15:25'"))
lvix = dict(live.execute("select minute, ltp from vix_min"))
atm_by_hour, by_step = defaultdict(list), defaultdict(list)
for minute, expiry, K, opt, bid, ask in live.execute(
        "select minute, expiry, strike, opt, bid, ask from opt_min where bid > 0 and ask > bid"):
    S, v = lspot.get(minute), lvix.get(minute)
    if S is None or v is None or expiry < minute[:10]:
        continue
    dte = (date.fromisoformat(expiry) - date.fromisoformat(minute[:10])).days
    if dte > 8:
        continue
    Tm = g["years_to_expiry"](minute, expiry)
    m = bs(S, K, Tm, v / 100, opt == "CE")
    if m < 2:
        continue
    b = "0" if dte == 0 else "1-8"
    steps = round(((K - S) if opt == "CE" else (S - K)) / 50)
    r = (bid + ask) / 2 / m
    if steps == 0:
        atm_by_hour[(b, int(minute[11:13]))].append(r)
    if 0 <= steps <= 8:
        by_step[(b, steps)].append(r)
ATM = {k: st.median(v) for k, v in atm_by_hour.items() if len(v) >= 30}
STEP = {(b, s): st.median(v) / st.median(by_step[(b, 0)]) for (b, s), v in by_step.items() if len(v) >= 30}


def calib(bucket, hour, steps):
    a = ATM.get((bucket, hour)) or st.median([v for (b, _), v in ATM.items() if b == bucket])
    return a * STEP.get((bucket, min(max(steps, 0), 8)), 1.0)


# ── history ────────────────────────────────────────────────────────────────────
hist = sqlite3.connect(sys.argv[1])
spot, vix = defaultdict(dict), defaultdict(dict)
for tok, store in (("99926000", spot), ("99926017", vix)):
    for ts, c in hist.execute("select ts, close from candles where token=?", (tok,)):
        d = datetime.fromisoformat(ts)
        store[d.date()][d.time().replace(tzinfo=None)] = c
order = sorted(d for d in spot if len(spot[d]) >= 300 and len(vix[d]) >= 300)
sessions = set(order)


def expiry_for(day):
    wd = 1 if day >= TUESDAY_FROM else 3                      # Tue / Thu
    d = day + timedelta(days=(wd - day.weekday()) % 7)
    while d not in sessions and d > day:                     # holiday: previous session
        d -= timedelta(days=1)
    if d < day:                                              # expiry moved before today
        d = day + timedelta(days=7 + (wd - day.weekday()) % 7)
    return d


def ttm(day, t, exp):
    left = (datetime.combine(day, T(15, 30)) - datetime.combine(day, t)).seconds / 22500
    n = sessions_between(day, exp)
    return (left + n) / 252


def price(day, t, exp, K, call, S, v, side):
    """Calibrated price of one leg; side +1 = we buy it, -1 = we sell it."""
    bucket = "0" if exp == day else "1-8"
    steps = round(((K - S) if call else (S - K)) / 50)
    intrinsic = max(0.0, (S - K) if call else (K - S))
    # the ratio was measured on whole prices of near-ATM options; scale time value only,
    # so an in-the-money leg never trades below or far above its intrinsic value
    p = intrinsic + (bs(S, K, ttm(day, t, exp), v / 100, call) - intrinsic) * calib(bucket, t.hour, steps)
    return max(0.05, p * (1 + side * HAIRCUT) + side * SLIP)


def costs(premium_sold, premium_bought, orders=8):
    brok = 20 * orders
    stt = 0.001 * premium_sold * LOT
    exch = 0.000355 * (premium_sold + premium_bought) * LOT
    return brok + stt + exch + 0.18 * (brok + exch)


def at(store, day, t):
    v = store[day].get(t)
    if v is not None:
        return v
    ks = [k for k in store[day] if k <= t]
    return store[day][max(ks)] if ks else None


_n_after = {}


def sessions_between(day, exp):
    if (day, exp) not in _n_after:
        _n_after[(day, exp)] = sum(1 for s in order if day < s <= exp)
    return _n_after[(day, exp)]


def trade(day, short_off, wing, stop_frac=None):
    exp = expiry_for(day)
    S0, v0 = at(spot, day, ENTRY), at(vix, day, ENTRY)
    if S0 is None or v0 is None:
        return None
    atm = round(S0 / 50) * 50
    legs = [(atm + short_off, True, -1), (atm - short_off, False, -1),
            (atm + wing, True, +1), (atm - wing, False, +1)]          # (strike, call, our side)
    open_px = [price(day, ENTRY, exp, K, c, S0, v0, s) for K, c, s in legs]
    credit = sum(-s * p for (K, c, s), p in zip(legs, open_px))
    max_loss = (wing - short_off) * LOT - credit * LOT
    if credit <= 0 or max_loss <= 0:
        return None

    def mtm(t):
        S, v = at(spot, day, t), at(vix, day, t)
        close_px = [price(day, t, exp, K, c, S, v, -s) for K, c, s in legs]   # closing: opposite side
        return sum(s * (cp - op) for (K, c, s), op, cp in zip(legs, open_px, close_px)) * LOT, close_px

    t_exit = EXIT
    if stop_frac is not None:
        t = datetime.combine(day, ENTRY)
        while t.time() < EXIT:
            t += timedelta(minutes=5)
            if mtm(t.time())[0] <= -stop_frac * max_loss:
                t_exit = t.time()
                break
    pnl, close_px = mtm(t_exit)
    sold = sum(op for (K, c, s), op in zip(legs, open_px) if s < 0) + \
        sum(cp for (K, c, s), cp in zip(legs, close_px) if s > 0)
    bought = sum(op for (K, c, s), op in zip(legs, open_px) if s > 0) + \
        sum(cp for (K, c, s), cp in zip(legs, close_px) if s < 0)
    pnl -= costs(sold, bought)
    return pnl / max_loss, pnl, max_loss, credit


RULES = {
    "IF_200": lambda d: trade(d, 0, 200),
    "IF_200_STOP": lambda d: trade(d, 0, 200, stop_frac=0.5),
    "IC_100_300": lambda d: trade(d, 100, 300),
    "IF_200_0DTE": lambda d: trade(d, 0, 200) if expiry_for(d) == d else None,
}


def ci(rs, n=4000):
    rnd = random.Random(7)
    ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


def dd(rs):
    peak = cum = worst = 0.0
    for r in rs:
        cum += r; peak = max(peak, cum); worst = min(worst, cum - peak)
    return worst


print("calibration ATM by hour:", {k: round(v, 2) for k, v in sorted(ATM.items())})
print(f"{len(order)} sessions; fresh <= {FRESH_END}\n")
for name, fn in RULES.items():
    out = {"seen": [], "fresh": []}
    by_q, credits, maxl, inr = defaultdict(list), [], [], []
    for day in order:
        res = fn(day)
        if res is None:
            continue
        r, pnl, ml, cr = res
        k = "fresh" if day <= FRESH_END else "seen"
        out[k].append(r)
        if k == "fresh":
            by_q[f"{day.year}Q{(day.month - 1) // 3 + 1}"].append(r); credits.append(cr); maxl.append(ml); inr.append(pnl)
    for k in ("seen", "fresh"):
        rs = out[k]
        lo, hi = ci(rs)
        line = (f"n={len(rs):3} win={sum(x > 0 for x in rs) / len(rs):4.0%} avgR={st.mean(rs):+.3f} "
                f"CI[{lo:+.3f},{hi:+.3f}] worst={min(rs):+.2f} maxDD={dd(rs):+.2f}R")
        if k == "fresh":
            qpos = sum(st.mean(v) > 0 for v in by_q.values())
            ok = len(rs) >= 40 and st.mean(rs) > 0 and lo > -0.05 and qpos >= 5
            line += f" q+ {qpos}/{len(by_q)} -> {'PASS' if ok else 'fail'}"
        print(f"{name:12} {k.upper():5} {line}")
    print(f"{'':12} fresh: credit {st.mean(credits):.1f} pts, max loss Rs{st.mean(maxl):,.0f}/lot, "
          f"avg P&L Rs{st.mean(inr):+,.0f}/lot/trade")
    if "-v" in sys.argv:
        print(f"{'':12} " + "  ".join(f"{q} {st.mean(v):+.3f}({len(v)})" for q, v in sorted(by_q.items())))
