"""Checks a VIX-based Black-Scholes model against real NIFTY option prices recorded live
(live_options.db, 13-30 Oct 2026, market hours only).
Reports, per moneyness: real mid / model price, and the real bid-ask spread in rupees.
usage: python option_model_check.py live_options.db"""
import math
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime, date

con = sqlite3.connect(sys.argv[1])
spot = dict(con.execute("select minute, ltp from spot_min where substr(minute,12) between '09:20' and '15:25'"))
vix = dict(con.execute("select minute, ltp from vix_min"))


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S, K, T, sig, call):
    if T <= 0:
        return max(0.0, (S - K) if call else (K - S))
    d1 = (math.log(S / K) + 0.5 * sig * sig * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    return S * ncdf(d1) - K * ncdf(d2) if call else K * ncdf(-d2) - S * ncdf(-d1)


def years_to_expiry(minute, expiry):
    """Trading time to 15:30 on expiry: whole sessions left + the rest of today, / 252."""
    now = datetime.fromisoformat(minute)
    exp = date.fromisoformat(expiry)
    left_today = max(0.0, (datetime.combine(now.date(), datetime.min.time()).replace(hour=15, minute=30) - now).seconds / 22500)
    sessions = sum(1 for k in range((exp - now.date()).days) if (now.date().toordinal() + k + 1) % 7 not in (6, 0))
    return (left_today + sessions) / 252


ratio, spread = defaultdict(list), defaultdict(list)
rows = con.execute("select minute, expiry, strike, opt, bid, ask from opt_min where bid > 0 and ask > bid")
for minute, expiry, K, opt, bid, ask in rows:
    S, v = spot.get(minute), vix.get(minute)
    if S is None or v is None or expiry < minute[:10]:
        continue
    T = years_to_expiry(minute, expiry)
    dte = (date.fromisoformat(expiry) - date.fromisoformat(minute[:10])).days
    if T <= 0 or dte > 8:
        continue
    otm_steps = round(((K - S) if opt == "CE" else (S - K)) / 50)
    if not -1 <= otm_steps <= 8:
        continue
    model = bs(S, K, T, v / 100, opt == "CE")
    mid = (bid + ask) / 2
    if model < 2:
        continue
    key = ("0DTE" if dte == 0 else "1-3DTE" if dte <= 3 else "4-8DTE", otm_steps)
    ratio[key].append(mid / model)
    spread[key].append(ask - bid)

print("bucket          otm_steps(50pt)   n    real/model (median)   spread Rs (median)")
for k in sorted(ratio):
    if len(ratio[k]) >= 30:
        print(f"{k[0]:8} {k[1]:+3}            {len(ratio[k]):6}   {st.median(ratio[k]):6.2f}               {st.median(spread[k]):6.2f}")
