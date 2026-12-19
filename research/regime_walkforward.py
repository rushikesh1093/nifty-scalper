"""
What was different in Sep-Oct 2026, and does a market-condition filter survive
walk-forward? (24 Oct 2026, research only.)

Outcome: the live 09:15 breakout, simulated on real NIFTY 1-min spot exactly as in
screen.py (4 pts friction, stop-first), one result per day it fires.

Features, all known when the trade is taken (prior days, the open, the 09:15 candle):
  gap_pct, abs_gap_pct       open vs previous close (%)
  prev_range_pct             previous day's high-low (% of close)
  atr14_pct                  14-day average daily true range (% of close)
  rv5_pct                    stdev of the last 5 daily returns (%)
  trend20_pct, abs_trend20   previous close vs its 20-day average (%)
  mom5_pct, abs_mom5         5-day return (%)
  first_range, first_rel     the 09:15 candle's range (pts) and as a fraction of ATR14 (pts)
  vix_open, vix_chg          India VIX at 09:15-09:20 and its change from the previous close
  with_trend / with_gap / with_mom   +1 if the breakout goes the same way, else -1

Walk-forward (pre-registered): for each month from Feb 2026, choose on all EARLIER
months the single rule "feature >= q" or "feature <= q" (q = in-sample 20/40/60/80th
percentile; aligned features: == +1 or == -1) with the highest mean R, keeping at
least max(15, 30%) of in-sample trades; apply it to the month. PASS if the pooled
out-of-sample filtered mean R > 0, beats the unfiltered out-of-sample mean, n >= 20.

usage: python regime_walkforward.py nifty_history.db
"""
import math
import random
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime, time as T
from pathlib import Path

HERE = Path(__file__).resolve().parent
src = (HERE / "screen.py").read_text(encoding="utf-8")
g = {}
exec(src.split("days = defaultdict(dict)")[0] + "\n" +
     src.split("order = sorted(days)")[1].split("for name, fn in")[0], g)

con = sqlite3.connect(sys.argv[1])
days = g["days"] = defaultdict(dict)
vix = defaultdict(dict)
for tok, store in (("99926000", days), ("99926017", vix)):
    for ts, o, h, l, c in con.execute("select ts, open, high, low, close from candles where token=?", (tok,)):
        d = datetime.fromisoformat(ts)
        if T(9, 15) <= d.time() < T(15, 30):
            store[d.date()][d.time().replace(tzinfo=None)] = (o, h, l, c)
order = g["order"] = sorted(d for d in days if len(days[d]) >= 300)
for k in list(days):
    if k not in order:
        del days[k]


def E_first_candle(day):
    bs = g["bars5"](day, T(9, 15), T(10, 0))
    if len(bs) < 2:
        return None
    hi, lo = bs[0]["h"], bs[0]["l"]; rng = hi - lo
    for b in bs[1:]:
        if b["c"] > hi + 10:
            e = b["c"]; return b["end"], 1, e, max(lo, e - 50), e + 1.5 * rng, T(14, 45), rng
        if b["c"] < lo - 10:
            e = b["c"]; return b["end"], -1, e, min(hi, e + 50), e - 1.5 * rng, T(14, 45), rng
    return None


daily = {}
for d in order:
    v = days[d]; ks = sorted(v)
    daily[d] = dict(o=v[ks[0]][0], h=max(x[1] for x in v.values()), l=min(x[2] for x in v.values()),
                    c=v[ks[-1]][3])
rows = []
for i, d in enumerate(order):
    if i < 21:
        continue
    prev = [daily[order[j]] for j in range(i - 21, i)]
    p = prev[-1]
    trs = [max(x["h"] - x["l"], abs(x["h"] - y["c"]), abs(x["l"] - y["c"])) for y, x in zip(prev[-15:-1], prev[-14:])]
    atr = st.mean(trs)
    rets = [(prev[j]["c"] / prev[j - 1]["c"] - 1) * 100 for j in range(len(prev) - 5, len(prev))]
    sma20 = st.mean(x["c"] for x in prev[-20:])
    sig = E_first_candle(d)
    if sig is None:
        continue
    et, side, e, stop, tgt, xt, first_range = sig
    r = g["simulate"](d, et, side, e, stop, tgt, xt)
    if r is None:
        continue
    vk = sorted(vix.get(d, {}))
    pv = sorted(vix.get(order[i - 1], {}))
    vo = vix[d][min(vk, key=lambda t: abs((t.hour * 60 + t.minute) - 559))][3] if vk else float("nan")
    vpc = vix[order[i - 1]][pv[-1]][3] if pv else float("nan")
    gap = (daily[d]["o"] / p["c"] - 1) * 100
    trend = (p["c"] / sma20 - 1) * 100
    mom = (p["c"] / prev[-6]["c"] - 1) * 100
    rows.append(dict(day=d, side=side, R=r, gap_pct=gap, abs_gap_pct=abs(gap),
                     prev_range_pct=(p["h"] - p["l"]) / p["c"] * 100, atr14_pct=atr / p["c"] * 100,
                     rv5_pct=st.pstdev(rets), trend20_pct=trend, abs_trend20=abs(trend), mom5_pct=mom,
                     abs_mom5=abs(mom), first_range=first_range, first_rel=first_range / atr,
                     vix_open=vo, vix_chg=vo - vpc,
                     with_trend=1 if side * trend > 0 else -1, with_gap=1 if side * gap > 0 else -1,
                     with_mom=1 if side * mom > 0 else -1))

CONT = ["gap_pct", "abs_gap_pct", "prev_range_pct", "atr14_pct", "rv5_pct", "trend20_pct", "abs_trend20",
        "mom5_pct", "abs_mom5", "first_range", "first_rel", "vix_open", "vix_chg"]
ALIGN = ["with_trend", "with_gap", "with_mom"]


def mean(x):
    return st.mean(x) if x else float("nan")


def ci(rs, n=4000):
    if len(rs) < 3:
        return float("nan"), float("nan")
    rnd = random.Random(5); ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


# ── 1. Sep-Oct 2026 vs the rest ───────────────────────────────────────────────
good = [r for r in rows if r["day"] >= datetime(2026, 9, 1).date()]
rest = [r for r in rows if r["day"] < datetime(2026, 9, 1).date()]
print(f"09:15 breakout days: {len(rows)} ({rows[0]['day']} .. {rows[-1]['day']}); "
      f"Sep-Oct 2026 {len(good)} days mean R {mean([r['R'] for r in good]):+.2f}, "
      f"rest {len(rest)} days mean R {mean([r['R'] for r in rest]):+.2f}\n")
print(f"{'feature':16} {'Sep-Oct 26':>11} {'rest':>9}   corr with R (whole year)")
for f in CONT + ALIGN:
    xs = [r[f] for r in rows if not math.isnan(r[f])]
    ys = [r["R"] for r in rows if not math.isnan(r[f])]
    mx, my = st.mean(xs), st.mean(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    corr = cov / math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    print(f"{f:16} {mean([r[f] for r in good]):>11.2f} {mean([r[f] for r in rest]):>9.2f}   {corr:+.2f}")


# ── 2. walk-forward ──────────────────────────────────────────────────────────
def rules(train):
    for f in CONT:
        vals = sorted(r[f] for r in train if not math.isnan(r[f]))
        for qq in (.2, .4, .6, .8):
            q = vals[int(qq * (len(vals) - 1))]
            yield f"{f} >= {q:.2f}", (lambda r, f=f, q=q: r[f] >= q)
            yield f"{f} <= {q:.2f}", (lambda r, f=f, q=q: r[f] <= q)
    for f in ALIGN:
        yield f"{f} == +1", (lambda r, f=f: r[f] == 1)
        yield f"{f} == -1", (lambda r, f=f: r[f] == -1)


import os
MIN_FRAC = float(os.environ.get("MIN_FRAC", "0.3"))                 # sensitivity knobs; defaults =
START = tuple(int(x) for x in os.environ.get("START", "2026-2").split("-"))   # the pre-registered run
months = sorted({(r["day"].year, r["day"].month) for r in rows})
oos_all, oos_kept, log = [], [], []
for (y, m) in months:
    if (y, m) < START:
        continue
    train = [r for r in rows if (r["day"].year, r["day"].month) < (y, m)]
    test = [r for r in rows if (r["day"].year, r["day"].month) == (y, m)]
    need = max(15, int(MIN_FRAC * len(train)))
    best = max(((mean([r["R"] for r in train if fn(r)]), name, fn) for name, fn in rules(train)
                if sum(1 for r in train if fn(r)) >= need), key=lambda t: t[0])
    kept = [r for r in test if best[2](r)]
    oos_all += [r["R"] for r in test]; oos_kept += [r["R"] for r in kept]
    log.append(f"  {y}-{m:02d}: rule [{best[1]:24}] in-sample {best[0]:+.2f} | month all {len(test):2} "
               f"{mean([r['R'] for r in test]):+.2f} -> kept {len(kept):2} {mean([r['R'] for r in kept]):+.2f}")
print("\nwalk-forward (rule fitted on earlier months only):")
print("\n".join(log))
lo, hi = ci(oos_kept)
lo2, hi2 = ci(oos_all)
ok = len(oos_kept) >= 20 and mean(oos_kept) > 0 and mean(oos_kept) > mean(oos_all)
print(f"\nout-of-sample, unfiltered: n={len(oos_all)} mean R {mean(oos_all):+.3f} CI [{lo2:+.2f},{hi2:+.2f}]")
print(f"out-of-sample, filtered:   n={len(oos_kept)} mean R {mean(oos_kept):+.3f} CI [{lo:+.2f},{hi:+.2f}]"
      f"  -> {'PASS' if ok else 'FAIL'}")
